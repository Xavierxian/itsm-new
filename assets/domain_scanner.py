import csv
import io
import re
import socket
import ssl
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta, timezone
from typing import Iterable, List, Tuple
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener, HTTPSHandler, HTTPRedirectHandler

from cryptography import x509


CN_TZ = timezone(timedelta(hours=8))

DEFAULT_DOMAIN_ASSETS = [
    {"domain": "bsgwtest.baison.com.cn", "remark": "测试网关", "service_type": "系统"},
    {"domain": "gateway-sg.adaptoron.com", "remark": "新加坡网关", "service_type": "API网关"},
    {"domain": "bsitsm.baison.net", "remark": "ITSM", "service_type": "系统"},
    {"domain": "baisonerp.baison.net", "remark": "ERP", "service_type": "系统"},
    {"domain": "open-admin.adaptoron.com", "remark": "Open Admin", "service_type": "系统"},
]

DNS_TIMEOUT = 5
TCP_TIMEOUT = 5
SSL_TIMEOUT = 8
HTTP_TIMEOUT = 8
SSL_WARN_DAYS = 30
SSL_DANGER_DAYS = 7


@dataclass
class ScanResult:
    domain: str
    remark: str = ""
    dns_ok: bool = False
    ip_list: str = "解析失败"
    dns_error: str = ""
    tcp_443_ok: bool = False
    tcp_443_error: str = ""
    http_ok: bool = False
    http_status: str = "未检测"
    http_error: str = ""
    service_type: str = "未知"
    service_type_reason: str = ""
    ssl_ok: bool = False
    ssl_issue_date: str = "N/A"
    ssl_expire_date: str = "N/A"
    ssl_days_left: int = -1
    ssl_subject: str = ""
    ssl_issuer: str = ""
    ssl_error: str = ""
    risk_level: str = "UNKNOWN"
    risk_reason: str = ""
    scan_time: str = ""

    @property
    def risk_label(self):
        return {"OK": "正常", "WARN": "预警", "ERROR": "异常"}.get(self.risk_level, "未知")

    @property
    def risk_tone(self):
        return {"OK": "success", "WARN": "warning", "ERROR": "danger"}.get(self.risk_level, "neutral")


def now_str() -> str:
    return datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")


def short_error(exc: Exception) -> str:
    return f"{type(exc).__name__}: {str(exc)[:180]}"


def cert_name_to_string(name) -> str:
    try:
        return ", ".join(f"{attr.oid._name}={attr.value}" for attr in name)
    except Exception:
        return str(name)


def cert_datetime(cert, utc_attr: str, legacy_attr: str) -> datetime:
    try:
        return getattr(cert, utc_attr)
    except AttributeError:
        return getattr(cert, legacy_attr)


def ensure_cn_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(CN_TZ)


def parse_domain_input(raw_text: str) -> List[dict]:
    assets = []
    for line in (raw_text or "").splitlines():
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        parts = [part.strip() for part in re.split(r"[,，|]", text)]
        domain = parts[0] if parts else ""
        if not domain:
            continue
        assets.append(
            {
                "domain": domain,
                "remark": parts[1] if len(parts) > 1 else "",
                "service_type": parts[2] if len(parts) > 2 else "",
            }
        )
    return assets


def serialize_domain_input(assets: Iterable[dict]) -> str:
    lines = []
    for asset in assets:
        lines.append(
            " | ".join(
                [
                    (asset.get("domain") or "").strip(),
                    (asset.get("remark") or "").strip(),
                    (asset.get("service_type") or "").strip(),
                ]
            ).rstrip(" |")
        )
    return "\n".join(lines)


def resolve_domain(domain: str) -> Tuple[bool, str, str]:
    old_timeout = socket.getdefaulttimeout()
    socket.setdefaulttimeout(DNS_TIMEOUT)
    try:
        infos = socket.getaddrinfo(domain, None, family=socket.AF_INET, type=socket.SOCK_STREAM)
        ips = sorted({info[4][0] for info in infos})
        if not ips:
            return False, "解析失败", "未获取到 IP"
        return True, ", ".join(ips), ""
    except Exception as exc:
        return False, "解析失败", short_error(exc)
    finally:
        socket.setdefaulttimeout(old_timeout)


def check_tcp_443(domain: str) -> Tuple[bool, str]:
    try:
        with socket.create_connection((domain, 443), timeout=TCP_TIMEOUT):
            return True, ""
    except Exception as exc:
        return False, short_error(exc)


def get_ssl_cert_info(domain: str) -> Tuple[bool, str, str, int, str, str, str]:
    contexts = []
    for protocol in (ssl.PROTOCOL_TLS_CLIENT,):
        context = ssl.SSLContext(protocol)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        try:
            context.set_ciphers("ALL:@SECLEVEL=0")
        except Exception:
            pass
        contexts.append(context)

    try:
        default_context = ssl.create_default_context()
        default_context.check_hostname = False
        default_context.verify_mode = ssl.CERT_NONE
        contexts.append(default_context)
    except Exception:
        pass

    last_error = ""
    for context in contexts:
        try:
            with socket.create_connection((domain, 443), timeout=SSL_TIMEOUT) as sock:
                with context.wrap_socket(sock, server_hostname=domain) as tls_sock:
                    cert_bin = tls_sock.getpeercert(binary_form=True)
            if not cert_bin:
                last_error = "未获取到证书"
                continue
            cert = x509.load_der_x509_certificate(cert_bin)
            issue_time = ensure_cn_datetime(cert_datetime(cert, "not_valid_before_utc", "not_valid_before"))
            expire_time = ensure_cn_datetime(cert_datetime(cert, "not_valid_after_utc", "not_valid_after"))
            days_left = (expire_time - datetime.now(CN_TZ)).days
            return (
                True,
                issue_time.strftime("%Y-%m-%d %H:%M:%S"),
                expire_time.strftime("%Y-%m-%d %H:%M:%S"),
                days_left,
                cert_name_to_string(cert.subject),
                cert_name_to_string(cert.issuer),
                "",
            )
        except Exception as exc:
            last_error = short_error(exc)
    return False, "N/A", "N/A", -1, "", "", last_error


def guess_service_type(domain: str, content_type: str = "", body: str = "", status_code: int = 0, configured_type: str = "") -> Tuple[str, str]:
    domain_l = domain.lower()
    reasons = []
    if configured_type:
        reasons.append("配置指定")
        base_type = configured_type
    elif any(key in domain_l for key in ["admin", "portal", "erp", "itsm", "console", "login"]):
        reasons.append("域名命中系统关键词")
        base_type = "系统"
    elif re.search(r"(^|[-.])(gateway|api-gateway)([-.]|$)", domain_l):
        reasons.append("域名命中网关关键词")
        base_type = "API网关"
    elif re.search(r"(^|[-.])api([-.]|$)", domain_l):
        reasons.append("域名命中 API 关键词")
        base_type = "API接口"
    else:
        base_type = "网站"

    body_l = (body or "")[:5000].lower()
    if "application/json" in (content_type or "").lower():
        return configured_type or "API接口", "；".join(reasons + ["Content-Type 为 JSON"])
    if any(key in body_l for key in ["swagger-ui", "openapi", "api-docs", "knife4j"]):
        return configured_type or "API文档", "；".join(reasons + ["页面包含接口文档特征"])
    if any(key in body_l for key in ["请输入账号", "请输入密码", "登录", "login", "用户名", "密码"]):
        return configured_type or "系统", "；".join(reasons + ["页面包含登录特征"])
    if status_code in {401, 403} and base_type in {"API网关", "API接口"}:
        reasons.append(f"HTTP {status_code} 受限")
    return base_type, "；".join(reasons)


class NoVerifyHTTPSHandler(HTTPSHandler):
    def __init__(self):
        context = ssl._create_unverified_context()
        super().__init__(context=context)


def check_http_status(domain: str, configured_type: str = "") -> Tuple[bool, str, str, str, str]:
    opener = build_opener(HTTPRedirectHandler, NoVerifyHTTPSHandler)
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) ITSM-DomainScanner/1.0",
        "Accept": "text/html,application/xhtml+xml,application/json,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    last_error = ""
    for url in (f"https://{domain}", f"http://{domain}"):
        try:
            request = Request(url, headers=headers)
            with opener.open(request, timeout=HTTP_TIMEOUT) as response:
                status_code = response.getcode()
                content_type = response.headers.get("content-type", "")
                raw_body = response.read(65536)
            body = raw_body.decode("utf-8", errors="ignore")
            service_type, service_reason = guess_service_type(domain, content_type, body, status_code, configured_type)
            if 200 <= status_code <= 399:
                return True, str(status_code), "", service_type, service_reason
            if status_code in {401, 403, 404}:
                return True, f"{status_code}(在线)", "站点在线，但当前路径受限或不存在", service_type, service_reason
            return False, str(status_code), f"{url} 返回状态码 {status_code}", service_type, service_reason
        except HTTPError as exc:
            service_type, service_reason = guess_service_type(domain, status_code=exc.code, configured_type=configured_type)
            if exc.code in {401, 403, 404}:
                return True, f"{exc.code}(在线)", "站点在线，但当前路径受限或不存在", service_type, service_reason
            last_error = f"{url} {short_error(exc)}"
        except (URLError, TimeoutError, OSError, ssl.SSLError) as exc:
            last_error = f"{url} {short_error(exc)}"
    service_type, service_reason = guess_service_type(domain, configured_type=configured_type)
    return False, "无法连接", last_error, service_type, service_reason


def build_risk(result: ScanResult) -> ScanResult:
    reasons = []
    if not result.dns_ok:
        reasons.append("DNS解析失败")
    if not result.tcp_443_ok:
        reasons.append("TCP 443连接失败")
    if not result.http_ok:
        reasons.append("HTTP访问异常")
    if not result.ssl_ok:
        reasons.append("SSL证书探测失败")
    elif result.ssl_days_left <= SSL_DANGER_DAYS:
        reasons.append(f"SSL证书即将过期，剩余 {result.ssl_days_left} 天")
    elif result.ssl_days_left <= SSL_WARN_DAYS:
        reasons.append(f"SSL证书进入预警期，剩余 {result.ssl_days_left} 天")

    if not reasons:
        result.risk_level = "OK"
        result.risk_reason = "正常"
    elif any("失败" in item or "异常" in item or "即将过期" in item for item in reasons):
        result.risk_level = "ERROR"
        result.risk_reason = "；".join(reasons)
    else:
        result.risk_level = "WARN"
        result.risk_reason = "；".join(reasons)
    return result


def timeout_result(asset: dict, reason: str = "扫描超时") -> ScanResult:
    domain = (asset.get("domain") or "").strip()
    result = ScanResult(
        domain=domain,
        remark=(asset.get("remark") or "").strip(),
        service_type=(asset.get("service_type") or "").strip() or "未知",
        scan_time=now_str(),
        risk_level="ERROR",
        risk_reason=reason,
        dns_error=reason,
        tcp_443_error=reason,
        http_error=reason,
        ssl_error=reason,
    )
    return result


def scan_one(asset: dict) -> ScanResult:
    domain = (asset.get("domain") or "").strip()
    result = ScanResult(
        domain=domain,
        remark=(asset.get("remark") or "").strip(),
        scan_time=now_str(),
    )
    configured_service_type = (asset.get("service_type") or "").strip()
    if not domain:
        result.risk_level = "ERROR"
        result.risk_reason = "域名为空"
        return result

    result.dns_ok, result.ip_list, result.dns_error = resolve_domain(domain)
    result.tcp_443_ok, result.tcp_443_error = check_tcp_443(domain)
    (
        result.http_ok,
        result.http_status,
        result.http_error,
        result.service_type,
        result.service_type_reason,
    ) = check_http_status(domain, configured_service_type)
    (
        result.ssl_ok,
        result.ssl_issue_date,
        result.ssl_expire_date,
        result.ssl_days_left,
        result.ssl_subject,
        result.ssl_issuer,
        result.ssl_error,
    ) = get_ssl_cert_info(domain)
    return build_risk(result)


def scan_domains(assets: Iterable[dict], max_workers: int = 12) -> List[ScanResult]:
    clean_assets = [asset for asset in assets if (asset.get("domain") or "").strip()]
    results = []
    if not clean_assets:
        return results
    with ThreadPoolExecutor(max_workers=min(max_workers, len(clean_assets))) as executor:
        futures = [executor.submit(scan_one, asset) for asset in clean_assets]
        for future in as_completed(futures):
            results.append(future.result())
    risk_order = {"ERROR": 0, "WARN": 1, "OK": 2, "UNKNOWN": 3}
    return sorted(results, key=lambda item: (risk_order.get(item.risk_level, 9), item.ssl_days_left if item.ssl_days_left >= 0 else -1))


def scan_result_to_dict(result: ScanResult) -> dict:
    return asdict(result)


def scan_result_from_dict(payload: dict) -> ScanResult:
    valid_fields = {field.name for field in fields(ScanResult)}
    return ScanResult(**{key: value for key, value in (payload or {}).items() if key in valid_fields})


def build_summary(results: Iterable[ScanResult]) -> dict:
    rows = list(results)
    return {
        "total": len(rows),
        "ok": sum(1 for item in rows if item.risk_level == "OK"),
        "warn": sum(1 for item in rows if item.risk_level == "WARN"),
        "error": sum(1 for item in rows if item.risk_level == "ERROR"),
        "ssl_warning": sum(1 for item in rows if 0 <= item.ssl_days_left < SSL_WARN_DAYS),
    }


def build_csv(results: Iterable[ScanResult]) -> str:
    output = io.StringIO()
    fieldnames = list(asdict(ScanResult(domain="")).keys())
    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()
    for result in results:
        writer.writerow(asdict(result))
    return output.getvalue()
