"""Read only the visible online-user grid in an isolated AC web console session."""
import base64
import hashlib
import os
import re
import socket
import ssl
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import serialization

from core.sangfor import ACClient, ACError


SYNC_INTERVAL = 5 * 60


def configured():
    return all(os.getenv("SANGFOR_AC_WEB_" + key) for key in ("URL", "USERNAME", "PASSWORD"))


def snapshot_key():
    identity = os.getenv("SANGFOR_AC_WEB_URL", "") + "\0" + os.getenv("SANGFOR_AC_WEB_USERNAME", "")
    return "network:ac:online:v1:" + hashlib.sha256(identity.encode()).hexdigest()


def console_url():
    url = os.getenv("SANGFOR_AC_WEB_URL", "").strip()
    try:
        parts = urlsplit(url)
        if (parts.scheme != "https" or not parts.hostname or parts.port == 0 or parts.username is not None
                or parts.query or parts.fragment or "\\" in url
                or parts.hostname != urlsplit(os.getenv("SANGFOR_AC_URL", "")).hostname):
            raise ValueError
    except ValueError:
        raise ACError("请配置与 AC 开放接口同一主机的 HTTPS 控制台地址。") from None
    return url


def verified_key(parts):
    """Trust a private appliance key only after verifying the configured leaf certificate."""
    fingerprint = os.getenv("SANGFOR_AC_WEB_CERT_SHA256", "").replace(":", "").strip().lower()
    if not fingerprint:
        return None  # Normal browser certificate validation.
    if not re.fullmatch("[a-f0-9]{64}", fingerprint):
        raise ACError("AC 控制台证书指纹格式不正确。")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with socket.create_connection((parts.hostname, parts.port or 443), timeout=6) as sock:
        with context.wrap_socket(sock, server_hostname=parts.hostname) as conn:
            der = conn.getpeercert(binary_form=True)
    if hashlib.sha256(der).hexdigest() != fingerprint:
        raise ACError("AC 控制台证书已变更，请核对设备证书指纹。")
    cert = x509.load_der_x509_certificate(der)
    if not cert.not_valid_before_utc <= datetime.now(timezone.utc) <= cert.not_valid_after_utc:
        raise ACError("AC 控制台证书不在有效期内。")
    key = cert.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return base64.b64encode(hashlib.sha256(key).digest()).decode()


@contextmanager
def console_page():
    from playwright.sync_api import sync_playwright

    url = console_url()
    parts = urlsplit(url)
    key = verified_key(parts)
    args = ["--no-proxy-server", "--disable-background-networking"]
    if key:
        args.append("--ignore-certificate-errors-spki-list=" + key)
    with sync_playwright() as driver:
        channel = None
        if os.name == "nt" and not Path(driver.chromium.executable_path).exists():
            channel = "chrome"
        browser = driver.chromium.launch(
            headless=True, args=args, channel=channel,
            env={k: v for k, v in os.environ.items() if not re.search("PASSWORD|TOKEN|SECRET|CREDENTIAL|_KEY|SANGFOR", k, re.I)},
        )
        try:
            context = browser.new_context(accept_downloads=False, service_workers="block", locale="zh-CN",
                                          viewport={"width": 1920, "height": 1080})

            def same_origin(route):
                target = urlsplit(route.request.url)
                if target.scheme == "https" and target.netloc == parts.netloc:
                    route.continue_()
                else:
                    route.abort()

            context.route("**/*", same_origin)
            page = context.new_page()
            page.set_default_timeout(10000)
            page.goto(url, wait_until="domcontentloaded", timeout=20000)
            yield page
        finally:
            browser.close()


class LoginError(ACError):
    """Do not repeatedly submit credentials when the appliance denies access."""


def login(page):
    from playwright.sync_api import TimeoutError

    if not configured():
        raise ACError("请先配置 AC 控制台只读账号。")
    page.wait_for_load_state("load")
    page.locator("input#user:visible").wait_for()
    # The legacy login page attaches its click handler after rendering the controls.
    page.wait_for_timeout(800)
    if urlsplit(page.url).netloc != urlsplit(console_url()).netloc:
        raise ACError("AC 控制台登录地址异常。")
    page.locator("input#user").fill(os.environ["SANGFOR_AC_WEB_USERNAME"])
    page.locator("input#password").fill(os.environ["SANGFOR_AC_WEB_PASSWORD"])
    menu = page.get_by_text("在线用户管理", exact=True).filter(visible=True).first
    try:
        page.locator("input#button").click()
        menu.wait_for(timeout=18000)
    except TimeoutError:
        raise LoginError("未能打开在线用户管理。请检查只读账号、验证码及菜单权限，确认后重启采集进程。") from None
    menu.click()
    page.get_by_text("在线时长", exact=True).first.wait_for(timeout=12000)


# Read visible cells (including full text from tooltips) in a single DOM pass.
# The console uses an old Ext JS which replaces Array.from.
GRID = r"""
grid => {
    const headers = [...grid.querySelectorAll('.x-grid3-hd-inner')].map(e => e.textContent.replace(/\s/g, ''));
    return [...grid.querySelectorAll('.x-grid3-row')].map(row => {
        const result = {};
        const cells = [...row.querySelectorAll('.x-grid3-cell-inner')];
        cells.forEach((cell, i) => {
            const header = headers[i];
            if (header && header !== '操作' && header !== '序号') {
                const value = cell.querySelector('span[title]')?.title || cell.textContent;
                result[header] = value.trim();
            }
        });
        return result;
    });
}
"""


def parse_row(record):
    try:
        label = record["登录名(显示名)"]
        name, _, display = label.partition("(") if label.endswith(")") else (label, "", "")
        stamp = record["登录时间/冻结时间"]
        ip = str(ip_address(record["IP地址"]))
        if not name or not stamp:
            raise ValueError
        return {
            "name": name.strip(), "show_name": display[:-1].strip(), "ip": ip,
            "father_path": record["所属组"], "terminal": record["终端类型"],
            "authway": record["认证方式"], "time_text": stamp,
            "duration_text": record["在线时长"], "frozen": "冻结" in stamp,
        }
    except (KeyError, ValueError):
        raise ACError("在线用户表格字段异常，未替换上次完整列表。") from None


def assemble_pages(pages):
    rows, seen, total = [], set(), None
    for start, end, count, records in pages:
        if total is None:
            total = count
        if count != total or start != len(rows) + 1 or end > total or end - start + 1 != len(records):
            raise ACError("翻页期间在线人数或记录范围变化，未替换上次完整列表。")
        for record in records:
            row = parse_row(record)
            identity = row["name"], row["ip"], row["time_text"]
            if identity in seen:
                raise ACError("翻页期间在线记录发生重复，未替换上次完整列表。")
            seen.add(identity)
            rows.append(row)
    if total != len(rows):
        raise ACError("在线列表未读取完整。")
    return rows


def read_pages(page, *, refresh=False):
    from playwright.sync_api import TimeoutError

    grid = page.locator(".x-grid3:visible").filter(has=page.get_by_text("在线时长", exact=True))
    toolbar = page.locator(".x-toolbar:visible").filter(has=page.locator("input.x-tbar-page-number"))
    footer = toolbar.locator(".xtb-text").filter(has_text="当前显示")
    if refresh:
        first = toolbar.locator("input.x-tbar-page-number").input_value() == "1"
        old_row = None
        if grid.locator(".x-grid3-row").count():
            old_row = grid.locator(".x-grid3-row").first.element_handle(timeout=3000)
        toolbar.locator("button.x-tbar-loading" if first else "button.x-tbar-page-first").click()
        if old_row:
            old_row.wait_for_element_state("hidden", timeout=12000)

    deadline = time.monotonic() + 90
    start = 1
    while time.monotonic() < deadline:
        pattern = re.compile(rf"当前显示\s*{start}\s*-\s*(\d+)\s*条\s*共\s*(\d+)\s*条")
        current = footer.filter(has_text=pattern)
        try:
            current.wait_for(timeout=12000)
        except TimeoutError:
            # An empty Ext grid has no range label. Independently confirm zero before clearing a snapshot.
            if start == 1 and not grid.locator(".x-grid3-row").count() and ACClient().query(
                "online-user", refresh=True
            )[0] in (0, "0"):
                yield 1, 0, 0, []
                return
            raise
        match = pattern.search(current.inner_text())
        if not match:
            raise ACError("在线用户分页格式异常。")
        end, total = map(int, match.groups())
        if end < start or end > total:
            raise ACError("在线用户分页范围异常。")
        yield start, end, total, grid.evaluate(GRID)
        if end == total:
            return
        start = end + 1
        toolbar.locator("button.x-tbar-page-next").click()
    raise ACError("读取在线用户列表超时。")
