import os
import re
import telnetlib
import time

from django.contrib.auth.decorators import login_required, permission_required
from django.core.cache import cache
from django.shortcuts import redirect, render
from redis.exceptions import RedisError
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from mappings.services.h3c_nat_sync import (
    H3CNatSyncError, _decode_bytes, _expect_prompt, _normalize_cli_text,
    _run_command_capture, _write_line,
)


class ArpError(Exception):
    pass


def read_arp():
    host = os.getenv("ARP_HOST")
    user = os.getenv("ARP_USERNAME")
    password = os.getenv("ARP_PASSWORD")
    if not all((host, user, password)):
        raise ArpError("请先配置 ARP 设备地址和登录凭据。")
    try:
        with telnetlib.Telnet(host, int(os.getenv("ARP_PORT", "23")), 5) as tn:
            for marker, value in ((br"(?i)(?:username|login)\s*:", user),
                                  (br"(?i)password\s*:", password)):
                if tn.expect([marker], 5)[0] < 0:
                    raise ArpError("未收到登录提示，请核对设备类型和认证方式。")
                _write_line(tn, value)
            try:
                prompt = _expect_prompt(tn, 6)
            except H3CNatSyncError:
                raise ArpError("设备未确认登录，请核对账号和权限。") from None
            raw = _run_command_capture(tn, "display arp", prompt, 30)
            return _normalize_cli_text(_decode_bytes(raw))
    except H3CNatSyncError:
        raise ArpError("未收到完整的 ARP 表，请稍后重试。") from None
    except (OSError, EOFError, ValueError, OverflowError):
        raise ArpError("设备连接失败或已断开，请检查网络、端口及 Telnet 配置。") from None


def parse_arp(text):
    if not re.search(r"IP Address\s+MAC Address", text, re.I):
        raise ArpError("设备未返回 ARP 表，请检查命令权限或设备型号。")
    rows = []
    for line in text.splitlines():
        if not re.match(r"^\s*\d{1,3}(?:\.\d{1,3}){3}\s", line):
            continue
        fields = line.split(maxsplit=5)
        if len(fields) != 6:
            raise ArpError("部分 ARP 记录格式异常，无法展示完整结果。")
        rows.append(fields)
    return rows


INTERVAL = 600


def arp_key():
    return f"network:arp:v1:{os.getenv('ARP_HOST')}:{os.getenv('ARP_PORT', '23')}"


def refresh_arp(*, scheduled=False):
    key = arp_key()
    next_run = None
    # The bounded Telnet session normally completes well before this lease expires.
    if not cache.add(key + ":busy", 1, timeout=90):
        raise ArpError("正在读取设备，请稍后查看。")
    try:
        if scheduled:
            # A manual refresh may have moved the deadline while the worker slept.
            if (cache.get(key + ":next") or 0) > time.time():
                return
            next_run = time.time() + INTERVAL
        snapshot = cache.get(key) or {}
        try:
            rows = parse_arp(read_arp())
        except ArpError as exc:
            snapshot["error"] = str(exc)
            cache.set(key, snapshot, timeout=None)
            raise
        cache.set(key, {"rows": rows, "updated": timezone.now()}, timeout=None)
        if not scheduled:
            next_run = time.time() + INTERVAL
    finally:
        if next_run is not None:
            cache.set(key + ":next", next_run, timeout=None)
        cache.delete(key + ":busy")


@login_required
@permission_required("core.view_arpconnection", raise_exception=True)
@never_cache
@require_http_methods(["GET", "POST"])
def arp_view(request):
    context = {"page_title": "ARP连接", "host": os.getenv("ARP_HOST", "未配置"),
               "port": os.getenv("ARP_PORT", "23")}
    try:
        if request.method == "POST":
            try:
                refresh_arp()
            except ArpError as exc:
                context["error"] = str(exc)
            else:
                return redirect("core:arp")
        snapshot = cache.get(arp_key()) or {}
        deadline = cache.get(arp_key() + ":next")
        if deadline:
            context["remaining_ms"] = round((deadline - time.time()) * 1000)
        context = {**snapshot, **context}
        if context.get("updated"):
            context["stale"] = (timezone.now() - context["updated"]).total_seconds() > INTERVAL + 90
    except RedisError:
        context["error"] = "Redis 暂时不可用，请稍后重试。"
    return render(request, "core/arp.html", context)
