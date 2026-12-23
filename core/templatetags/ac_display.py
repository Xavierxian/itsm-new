from datetime import datetime, timezone
from math import isfinite

from django import template
from django.utils.timezone import localtime

from core.security import is_sensitive_field


register = template.Library()


@register.filter
def display(value):
    if isinstance(value, (list, tuple)):
        return "、".join(display(v) for v in value) or "—"
    if isinstance(value, dict):
        return "、".join(f"{k} {display(v)}" for k, v in value.items() if not is_sensitive_field(k)) or "—"
    if isinstance(value, bool):
        return "是" if value else "否"
    return str(value).strip() if value is not None and str(value).strip() else "—"


@register.filter
def traffic(value, prefix=1024):
    try:
        amount = float(value)
        if not isfinite(amount) or amount < 0:
            return "—"
    except (ValueError, TypeError):
        return "—"
    base = 1000 if str(prefix) == "1000" else 1024
    for suffix in ("", "K", "M", "G", "T", "P"):
        if amount < base or suffix == "P":
            return f"{amount:.2f}".rstrip("0").rstrip(".") + " " + suffix
        amount /= base


@register.filter
def byte_size(value):
    amount = traffic(value)
    return amount + "B" if amount != "—" else amount


@register.filter
def bandwidth(value):
    if not isinstance(value, (tuple, list)) or len(value) < 2:
        return "—"
    def format_limit(v):
        if str(v) == "-1":
            return "不限"
        if str(v).isascii() and str(v).isdigit() and len(str(v)) < 20:
            return f"{int(v):,}"
        return display(v)

    return " / ".join(format_limit(v) for v in value[:2])


@register.filter
def login_stamp(value):
    try:
        return localtime(datetime.fromtimestamp(int(value), tz=timezone.utc)).strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, OverflowError, OSError, TypeError):
        return "—"


@register.filter
def duration(value):
    try:
        minutes, seconds = divmod(max(0, int(value)), 60)
    except (ValueError, TypeError):
        return "—"
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    return (f"{days} 天 " if days else "") + f"{hours:02}:{minutes:02}:{seconds:02}"


@register.filter
def terminal_name(value):
    return {"0": "未识别", "1": "移动终端", "2": "PC", "3": "多终端"}.get(str(value), display(value))


@register.filter
def auth_name(value):
    return {"0": "无需认证", "1": "密码认证", "2": "短信认证", "3": "单点登录", "4": "免认证"}.get(str(value), display(value))


@register.filter
def custom_attrs(attrs):
    if isinstance(attrs, list):
        return display({a["name"]: a.get("value") for a in attrs if isinstance(a, dict) and a.get("name")})
    return display(attrs)
