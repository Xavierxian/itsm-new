"""Read-only, project-scoped Huawei Cloud ECS inventory."""

import hashlib
import os
import re
from datetime import timezone as dt_timezone

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from core.cache_helpers import cache_delete, cache_get, cache_set


PAGE_SIZE = 100
CACHE_SECONDS = 60
FIELDS = (
    "addresses", "metadata", "image", "market_info", "security_groups", "volumes_attached",
    "tags", "enterprise_project_id", "launched_at",
)
BILLING = {"prepaid": "包年/包月", "postpaid": "按需计费", "spot": "竞价计费",
           "1": "包年/包月", "0": "按需计费", "2": "竞价计费"}
STATES = {
    "ACTIVE": "运行中", "SHUTOFF": "已关机", "BUILD": "创建中", "ERROR": "异常",
    "REBOOT": "重启中", "HARD_REBOOT": "强制重启中", "MIGRATING": "迁移中", "REBUILD": "重建中",
    "RESIZE": "变更规格中", "REVERT_RESIZE": "回退规格中", "VERIFY_RESIZE": "待确认规格",
    "SHELVED": "已搁置", "SHELVED_OFFLOADED": "已卸载", "UNKNOWN": "未知",
}


class CloudError(Exception):
    """Safe to display. Never forward SDK exception strings or raw response bodies."""


class TemporaryCloudError(CloudError):
    pass


def _timestamp(value):
    if not value:
        return None
    try:
        parsed = parse_datetime(value)
    except (TypeError, ValueError):
        return None
    if parsed and timezone.is_naive(parsed):
        return parsed.replace(tzinfo=dt_timezone.utc)
    return parsed


def _server_row(server):
    # Whitelist display fields. Metadata may also contain user-provided secrets.
    meta = server.metadata or {}
    flavor = server.flavor
    market = server.market_info
    mode = (market and market.charge_mode) or meta.get("charging_mode", "")
    prepaid = market and market.prepaid_info
    ips = {"fixed": [], "floating": [], "other": []}
    for addresses in (server.addresses or {}).values():
        for address in addresses or []:
            kind = address.os_ext_ip_stype
            bucket = ips.get(kind, ips["other"])
            if address.addr and address.addr not in bucket:
                bucket.append(address.addr)
    status = server.status or "UNKNOWN"
    return {
        "id": server.id, "name": server.name or server.id,
        "status": status, "state": STATES.get(status, status), "zone": server.availability_zone,
        "cpu": flavor and flavor.vcpus,
        "memory": flavor.ram / 1024 if flavor and flavor.ram else None,
        "flavor": flavor and (flavor.name or flavor.id),
        "system": meta.get("os_type") or meta.get("__os_type"),
        "image": meta.get("image_name") or meta.get("__image_name"),
        "image_id": server.image and server.image.id,
        "private": ips["fixed"], "public": ips["floating"], "other_ips": ips["other"],
        "networks": list(server.addresses or {}),
        "billing": BILLING.get(mode, mode), "expires": _timestamp(prepaid and prepaid.expired_time),
        "created": _timestamp(server.created), "launched": _timestamp(server.launched_at),
        "enterprise": server.enterprise_project_id, "description": server.description,
        "tags": server.tags or [],
        "groups": [group.name or group.id for group in server.security_groups or []],
        "volumes": [{"id": disk.id, "device": disk.device, "size": disk.size, "system": disk.boot_index == "0"}
                    for disk in server.volumes_attached or []],
    }


def _read_pages(client, enterprise):
    from huaweicloudsdkecs.v2 import ListCloudServersRequest

    rows, seen = [], set()
    marker = None
    while True:
        request = ListCloudServersRequest(
            limit=PAGE_SIZE, marker=marker, in_recycle_bin=False,
            # The service expects one CSV parameter. SDK core serializes lists as repeated keys.
            enterprise_project_id=enterprise or None, expect_fields=[",".join(FIELDS)],
        )
        servers = client.list_cloud_servers(request).servers
        if not isinstance(servers, list):
            raise TemporaryCloudError("华为云返回的实例列表格式异常，请稍后刷新。")
        for server in servers:
            if not server.id or server.id in seen:
                raise TemporaryCloudError("云主机分页数据不完整，请稍后刷新。")
            seen.add(server.id)
            if not server.in_recycle_bin and server.status != "DELETED":
                rows.append(_server_row(server))
        if len(servers) < PAGE_SIZE:
            return rows
        marker = servers[-1].id


def _fetch(region, project, ak, sk, token, enterprise):
    try:
        from huaweicloudsdkcore.auth.credentials import BasicCredentials
        from huaweicloudsdkcore.exceptions import exceptions
        from huaweicloudsdkcore.http.http_config import HttpConfig
        from huaweicloudsdkecs.v2 import EcsClient
        from huaweicloudsdkecs.v2.region.ecs_region import EcsRegion
    except ImportError:
        raise CloudError("华为云 SDK 未安装或版本不兼容，请按 requirements.txt 安装依赖。") from None

    try:
        endpoint = EcsRegion.value_of(region)
    except KeyError:
        raise CloudError("华为云区域无法识别，请核对 HUAWEICLOUD_REGION。") from None
    try:
        credentials = BasicCredentials(ak, sk, project)
        if token:
            credentials.with_security_token(token)
        client = (EcsClient.new_builder().with_credentials(credentials).with_region(endpoint)
                  .with_http_config(HttpConfig(timeout=(4, 12))).build())
        try:
            return _read_pages(client, enterprise)
        finally:
            client.close()
    except exceptions.ServiceResponseException as exc:
        if exc.status_code in (401, 403):
            raise CloudError("华为云鉴权失败或无查询权限，请检查访问密钥、项目范围和 ECS 只读权限。") from None
        if exc.status_code == 429 or exc.status_code >= 500:
            raise TemporaryCloudError("华为云服务繁忙，请稍后刷新。") from None
        raise CloudError("华为云拒绝了查询，请核对区域、项目 ID 和企业项目设置。") from None
    except (exceptions.SdkException, OSError):
        raise TemporaryCloudError("暂时无法连接华为云 ECS，请检查网络或稍后刷新。") from None
    except (ValueError, TypeError, KeyError, AttributeError):
        raise TemporaryCloudError("华为云返回的实例信息无法解析，请检查配置或稍后刷新。") from None


def cloud_credentials():
    project, ak, sk, token = (os.getenv("HUAWEICLOUD_SDK_" + field, "").strip()
                              for field in ("PROJECT_ID", "AK", "SK", "SECURITY_TOKEN"))
    enterprise = os.getenv("HUAWEICLOUD_ENTERPRISE_PROJECT_ID", "").strip()
    if not (project and ak and sk):
        raise CloudError("尚未配置华为云。请在服务器 .env 填写 HUAWEICLOUD_SDK_PROJECT_ID、"
                         "HUAWEICLOUD_SDK_AK 和 HUAWEICLOUD_SDK_SK，保存后重启 Web 服务。")
    if not re.fullmatch(r"[0-9a-fA-F]{32}", project):
        raise CloudError("请填写所选区域的 32 位项目 ID。可在华为云「我的凭证 → API 凭证」中查看。")
    return project, ak, sk, token, enterprise


def inventory(region, refresh=False):
    config = (region, *cloud_credentials())
    key = "ecs:inventory:v1:" + hashlib.sha256("\0".join(config).encode()).hexdigest()
    cached = cache_get(key)
    if cached and (timezone.now() - cached["updated"]).total_seconds() < (5 if refresh else CACHE_SECONDS):
        return cached
    try:
        rows = _fetch(*config)
    except TemporaryCloudError as exc:
        if cached:
            return {**cached, "warning": f"{exc} 当前展示上次成功获取的数据。"}
        raise
    except CloudError:
        cache_delete(key)
        raise
    snapshot = {"rows": rows, "updated": timezone.now()}
    cache_set(key, snapshot, timeout=600)
    return snapshot
