"""Read-only Sangfor AC v1 client. Only the device URL and shared key come from the environment."""
import hashlib
import json
import os
import re
import secrets
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

import requests
from django.conf import settings
from django.utils import timezone

from core.cache_helpers import cache_get, cache_set


class ACError(Exception):
    """Safe to display. Never include signed URLs, response text or request exceptions."""


STATUS = {
    "version": "设备版本", "sys-time": "系统时间", "online-user": "在线用户",
    "session-num": "会话数", "log": "行为日志", "insidelib": "内置库",
    "cpu-usage": "CPU", "mem-usage": "内存", "disk-usage": "磁盘",
    "bandwidth-usage": "带宽", "flux-units": "流量单位", "throughput": "吞吐量",
}
# The appliance uses a POST with a fixed GET override for structured searches.
SEARCH = {
    "throughput": "status/throughput", "user-rank": "status/user-rank",
    "app-rank": "status/app-rank", "online": "online-users", "search": "user",
}
READ = {
    **{key: "status/" + key for key in STATUS if key not in SEARCH},
    "account": "user", "user-net": "user/netpolicy", "user-flow": "user/fluxpolicy",
    "group": "group/netpolicy", "network": "policy/netpolicy", "flow": "policy/fluxpolicy",
}
PARAMS = {"account": "name", "user-net": "user", "user-flow": "user", "group": "path"}
LISTS = {"insidelib", "user-rank", "app-rank", "account", "search", "network", "flow"}
OBJECTS = {"throughput", "log", "flux-units", "online"}


def has_extended_api(version):
    # AC 12.0.14 reports online totals but has no online list or flow policy endpoints.
    return bool(version) and not re.match(r"^(?:AC\s*)?12\.0\.14(?!\d)", str(version).strip(), re.I)


def _device_error(message):
    text = str(message).lower()
    if "接口不存在" in text:
        return "设备未提供此查询接口，请核对当前版本的开放接口文档。"
    if "用户不存在" in text or "user does not exist" in text:
        return "设备未找到该用户，请确认账号是否在 AC 本地用户目录中。"
    if "white list" in text or "whitelist" in text or "白名单" in text:
        return "请将 ITSM 服务器的出口 IP 加入设备开放接口白名单。"
    if "permission" in text or "权限" in text:
        return "设备鉴权失败，请检查共享密钥和接口权限。"
    if "enabled" in text or "未启用" in text:
        return "请在设备上启用开放接口。"
    return "设备拒绝查询，请检查接口版本、权限及筛选条件。"


def _validate(key, data):
    # AC 12.0.14 returns an empty object for a successful search without matches.
    if key == "search" and data == {}:
        return []
    if key in LISTS:
        valid = isinstance(data, list) and all(isinstance(row, dict) for row in data)
    elif key in ("user-net", "user-flow", "group"):
        valid = isinstance(data, list) and all(isinstance(item, str) for item in data)
    elif key in OBJECTS:
        valid = isinstance(data, dict)
        if key == "online" and valid:
            valid = isinstance(data.get("users"), list) and all(isinstance(r, dict) for r in data["users"])
    else:
        valid = isinstance(data, (str, int, float)) and not isinstance(data, bool)
    if not valid:
        raise ACError("设备返回的数据格式与接口文档不符。")
    return data


class ACClient:
    def __init__(self):
        self.secret = os.getenv("SANGFOR_AC_SECRET", "")
        url = os.getenv("SANGFOR_AC_URL", "").strip().rstrip("/")
        if not url or not self.secret:
            raise ACError("尚未连接深信服 AC，请管理员在 .env 中配置 SANGFOR_AC_URL 和 SANGFOR_AC_SECRET。")
        try:
            parts = urlsplit(url)
            if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
                    or parts.query or parts.fragment or parts.path not in ("", "/v1") or parts.port == 0):
                raise ValueError
        except ValueError:
            raise ACError("设备地址格式有误，请填写协议、设备地址及端口。") from None
        if parts.scheme == "http" and not settings.ALLOW_INSECURE_UPSTREAM_HTTP:
            raise ACError("平台未允许 HTTP 上游连接，请配置 HTTPS 地址或检查内网 HTTP 设置。")
        self.name = parts.netloc
        self.base = f"{parts.scheme}://{parts.netloc}/v1/"
        self.namespace = hashlib.sha256((self.base + "\0" + self.secret).encode()).hexdigest()

    def _read(self, key, payload):
        nonce = secrets.token_hex(16)
        auth = {"random": nonce, "md5": hashlib.md5((self.secret + nonce).encode()).hexdigest()}
        if key in SEARCH:
            method, path = "POST", SEARCH[key]
            params, body = {"_method": "GET"}, {**payload, **auth}
        else:
            method, path = "GET", READ[key]
            params, body = auth, None
            if key in PARAMS:
                params[PARAMS[key]] = payload[PARAMS[key]]
        try:
            with requests.Session() as session:
                session.trust_env = False
                response = session.request(
                    method, self.base + path, params=params, json=body, headers={"Accept-Language": "zh-CN"},
                    timeout=(2.5, 15 if key in ("user-rank", "app-rank") else 5), allow_redirects=False,
                )
                if response.status_code == 404:
                    raise ACError(f"设备未提供 /v1/{path} 查询接口（HTTP 404），请核对当前版本的开放接口文档。")
                if response.status_code != 200:
                    raise ACError(f"设备返回 HTTP {response.status_code}，请检查接口地址和访问权限。")
                result = response.json()
        except requests.Timeout:
            raise ACError("设备响应超时，请稍后重试。") from None
        except ValueError:
            raise ACError("设备未返回有效的 JSON 数据。") from None
        except requests.RequestException:
            raise ACError("无法读取设备，请检查网络、端口、证书和开放接口设置。") from None
        if not isinstance(result, dict) or str(result.get("code")) != "0":
            raise ACError(_device_error(result.get("message") if isinstance(result, dict) else ""))
        return _validate(key, result.get("data"))

    def _cache_key(self, key, payload):
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        return f"network:ac:v1:{self.namespace}:{key}:{digest}"

    def query(self, key, payload=None, *, refresh=False):
        payload = payload or {}
        # Account, policy and live session details are not retained in the shared cache.
        if key not in STATUS and key not in ("user-rank", "app-rank"):
            return self._read(key, payload), timezone.now()
        cache_key = self._cache_key(key, payload)
        cached = cache_get(cache_key)
        if cached and (not refresh or (timezone.now() - cached[1]).total_seconds() < 5):
            return cached
        result = self._read(key, payload), timezone.now()
        cache_set(cache_key, result, timeout=30)
        return result

    def device_version(self, *, cached_only=False):
        if cached_only:
            cached = cache_get(self._cache_key("version", {}))
            return cached[0] if cached else None
        try:
            return self.query("version")[0]
        except ACError:
            # Leave the common queries usable when the version endpoint is down.
            return None

    def collect(self, queries, *, refresh=False):
        """Isolate errors per widget. Bound parallelism and never reuse a signature."""
        data, errors, times = {}, {}, []
        with ThreadPoolExecutor(max_workers=4) as pool:
            tasks = {key: pool.submit(self.query, key, payload, refresh=refresh)
                     for key, payload in queries.items()}
            for key, task in tasks.items():
                try:
                    data[key], when = task.result()
                    times.append(when)
                except ACError as exc:
                    errors[key] = str(exc)
        return data, errors, min(times, default=None)
