from collections import defaultdict

from django.contrib.auth.decorators import login_required, permission_required
from django.core.paginator import Paginator
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from core import sangfor_console
from core.cache_helpers import cache_add, cache_get
from core.internet_forms import AppRankForm, ConsoleOnlineForm, DirectoryForm, OnlineForm, OverviewForm, PolicyForm, RankForm
from core.sangfor import ACClient, ACError, STATUS, has_extended_api


TABS = {
    "overview": ("设备概览", OverviewForm),
    "online": ("在线用户", OnlineForm),
    "user-rank": ("用户流量排行", RankForm),
    "app-rank": ("应用流量排行", AppRankForm),
    "directory": ("用户与组", DirectoryForm),
    "network": ("上网策略", PolicyForm),
    "flow": ("流控策略", PolicyForm),
}
LABELS = {**STATUS, "account": "用户详情", "user-net": "用户上网策略", "user-flow": "用户流控策略"}
SCOPE = {
    "local": "适用用户", "ou": "在线用户", "aduser": "域用户", "adgroup": "域安全组",
    "exc_aduser": "排除域用户", "attribute": "域属性", "user_attr_grp": "用户与组属性",
    "sourceip": "源 IP", "location": "位置", "terminal": "终端", "target_area": "目标区域",
}


def _overview(data, errors, ctx):
    usage = []
    for key in ("cpu-usage", "mem-usage", "disk-usage", "bandwidth-usage"):
        value = data.get(key)
        try:
            percent = float(str(value).rstrip("%"))
            if not 0 <= percent <= 100:
                raise ValueError
        except ValueError:
            percent = None
            if key in data:
                errors[key] = "使用率数据异常。"
        level = "neutral" if percent is None else "high" if percent >= 90 else "warn" if percent >= 75 else "ok"
        usage.append((STATUS[key], percent, level))
    units = data.get("flux-units", {})
    speed = data.get("throughput", {})
    ctx.update(
        extended=has_extended_api(data.get("version")),
        version=data.get("version"), system_time=data.get("sys-time"), units=units, usage=usage,
        online=data.get("online-user"), sessions=data.get("session-num"), logs=data.get("log", {}),
        speed=speed, speed_unit=speed.get("unit", ctx["form"].data.get("unit")), prefix=units.get("flux_prefix", 1024),
        libraries=data.get("insidelib"), errors=errors,
    )


def _channels(channels, parents=()):
    for channel in channels:
        if not isinstance(channel, dict):
            raise ACError("设备返回的流控通道格式异常。")
        children = channel.get("children") or channel.get("childrens") or []
        if not isinstance(children, list):
            raise ACError("设备返回的子通道格式异常。")
        details = {k: v for k, v in channel.items() if k not in ("children", "childrens")}
        yield {**details, "parents": parents, "children_count": len(children),
               "target_group": channel.get("targetip_group") or channel.get("ip_group")}
        if children:
            yield from _channels(children, (*parents, channel.get("name", "—")))


def _matches(value, q):
    if isinstance(value, dict):
        return any(_matches(v, q) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_matches(v, q) for v in value)
    return q in str(value).casefold()


def _policies(rows, fields, tab):
    status = fields["status"]
    q = fields["q"].casefold()
    if tab == "flow":
        rows = _channels(rows)
    result = []
    for row in rows:
        if q and not _matches(row, q):
            continue
        if tab == "network":
            info, scope = row.get("policy_info") or {}, row.get("user_info") or {}
            if not isinstance(info, dict) or not isinstance(scope, dict):
                raise ACError("设备返回的上网策略格式异常。")
            enabled = info.get("status")
            row = {**info, "scope": [(label, scope.get(k)) for k, label in SCOPE.items()],
                   "target": scope.get("local") or scope.get("ou") or scope.get("aduser")}
        else:
            enabled = row.get("policy_enable")
        if status != "all" and enabled != (status == "enabled"):
            continue
        result.append(row)
    return result


def _directory(client, form, ctx):
    fields = form.cleaned_data
    kind, q = fields["kind"], fields["q"]
    if not q:
        ctx["lookup"] = True
        return []
    if kind == "group":
        ctx["group_policies"], ctx["updated"] = client.query("group", {"path": q})
        return []
    if kind == "account":
        queries = {"account": {"name": q}, "user-net": {"user": q}}
        if ctx["extended"]:
            queries["user-flow"] = {"user": q}
        data, ctx["errors"], ctx["updated"] = client.collect(queries)
        ctx.update(account=True, net_names=data.get("user-net"), flow_names=data.get("user-flow"))
        return data.get("account", [])
    rows, ctx["updated"] = client.query("search", form.payload())
    return rows


def _terminal_kind(value):
    if value.startswith("PC"):
        return "pc"
    if value.startswith(("移动", "手机", "平板", "Android", "iOS")):
        return "mobile"
    if value in ("正在识别", "未识别", ""):
        return "unknown"
    return "other"


def _console_users(ctx, refresh):
    key = sangfor_console.snapshot_key()
    snapshot = cache_get(key)
    error = cache_get(key + ":error")
    if refresh and not cache_get(key + ":busy") and cache_add(key + ":throttle", True, timeout=15):
        cache_add(key + ":request", True, timeout=25)
    ctx["sync_pending"] = cache_get(key + ":request") or cache_get(key + ":busy")
    if not snapshot:
        raise ACError(error or "正在等待首次完整同步。若长时间没有结果，请检查在线用户采集进程。")
    ctx["updated"] = snapshot["updated"]
    if error or (timezone.now() - ctx["updated"]).total_seconds() > sangfor_console.SYNC_INTERVAL + 90:
        ctx["sync_warning"] = (error or "同步已延迟。") + " 当前显示上次完整同步的记录。"
    fields = ctx["form"].cleaned_data
    q = fields["q"].casefold()
    status, terminal = fields["status"], fields["terminal"]
    return [
        row for row in snapshot["rows"]
        if (status == "all" or row["frozen"] == (status == "frozen"))
        and (terminal == "all" or _terminal_kind(row["terminal"]) == terminal)
        and (not q or any(q in row[k].casefold() for k in ("name", "show_name", "father_path", "ip", "authway", "terminal")))
    ]


def _ranked_rows(rows, form, tab):
    direction = form.cleaned_data["sort"]

    def byte_count(row):
        try:
            return int(row.get(direction))
        except (TypeError, ValueError, OverflowError):
            return -1

    ranked = sorted(rows, key=byte_count, reverse=True)[:form.cleaned_data["top"]]
    detail_key = "detail" if tab == "user-rank" else "user_data"
    result = []
    for row in ranked:
        detail = row.get(detail_key)
        items = detail.get("data") if isinstance(detail, dict) else None
        details = [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []
        result.append({**row, "rank_details": sorted(details, key=byte_count, reverse=True)})
    return result


def _load(client, ctx, refresh):
    tab, form = ctx["tab"], ctx["form"]
    if tab == "overview":
        queries = dict.fromkeys(STATUS)
        queries["throughput"] = form.payload()
        data, errors, ctx["updated"] = client.collect(queries, refresh=refresh)
        _overview(data, errors, ctx)
        return
    if tab == "online" and ctx["console_online"]:
        rows = _console_users(ctx, refresh)
    elif tab == "directory":
        rows = _directory(client, form, ctx)
    elif tab in ("network", "flow"):
        rows, ctx["updated"] = client.query(tab)
        rows = _policies(rows, form.cleaned_data, tab)
    else:
        rows, ctx["updated"] = client.query(tab, form.payload(), refresh=refresh)
        if tab == "online":
            ctx["total"] = rows.get("count")
            rows = rows["users"]
            ctx["limited"] = str(ctx["total"]) != str(len(rows)) and ctx["total"] is not None
        elif isinstance(form, RankForm):
            ctx["rank_limit"] = form.fields["top"].max_value
            ctx["rank_capped"] = len(rows) >= ctx["rank_limit"]
            rows = _ranked_rows(rows, form, tab)
    ctx["page"] = Paginator(rows, ctx["size"]).get_page(form.data.get("page"))


def _tab_available(tab, ctx):
    if tab == "online":
        return ctx["console_online"] or ctx["extended"]
    return tab != "flow" or ctx["extended"]


@login_required
@permission_required("core.view_internetaccess", raise_exception=True)
@never_cache
@require_GET
def internet_view(request):
    tab = request.GET.get("tab", "overview")
    if tab not in TABS:
        tab = "overview"
    title, form_class = TABS[tab]
    console_online = sangfor_console.configured()
    if tab == "online" and console_online:
        form_class = ConsoleOnlineForm
    params = request.GET.copy()
    for key in set(params) - set(form_class.base_fields) - {"tab", "size", "page"}:
        params.pop(key)
    params["tab"] = tab
    bound = params.copy()
    for name, field in form_class.base_fields.items():
        if field.initial is not None:
            bound.setdefault(name, field.initial)
    form = form_class(bound, label_suffix="")
    size = params.get("size", "20")
    ctx = {
        "page_title": "上网管理", "title": title, "tab": tab,
        "extended": False, "console_online": console_online,
        "form": form, "errors": {}, "refresh_url": "?" + params.urlencode() + "&refresh=1",
        "size": int(size) if size in ("10", "20", "50", "100") else 20,
        "sizes": (10, 20, 50, 100),
        "advanced": any(params.get(k) for k in ("father_path", "public", "start", "end", "attribute", "value"))
                    or params.get("user_status", "all") != "all",
    }
    if tab == "online" and console_online:
        ctx["online_interval_minutes"] = sangfor_console.SYNC_INTERVAL // 60
    params.pop("page", None)
    ctx["pager_query"] = params.urlencode()
    if isinstance(form, RankForm):
        rank_params = params.copy()
        ctx["rank_columns"] = []
        for direction, label in form.fields["sort"].choices:
            rank_params["sort"] = direction
            ctx["rank_columns"].append((direction, label, "?" + rank_params.urlencode()))
    params.pop("size", None)
    ctx["page_fields"] = params.items()
    try:
        client = ACClient()
        ctx["device"] = client.name
        valid = form.is_valid()
        if tab != "overview":
            cached_only = (not valid or (tab == "online" and console_online)
                           or (tab == "directory" and not form.cleaned_data["q"]))
            ctx["extended"] = has_extended_api(client.device_version(cached_only=cached_only))
        if valid and _tab_available(tab, ctx):
            _load(client, ctx, request.GET.get("refresh") == "1")
    except ACError as exc:
        ctx["error"] = str(exc)
    if tab == "overview" and "usage" not in ctx:
        _overview({}, {}, ctx)
    ctx["online_available"] = _tab_available("online", ctx)
    if not _tab_available(tab, ctx):
        return redirect("core:internet")
    ctx["tabs"] = [(name, value[0]) for name, value in TABS.items() if _tab_available(name, ctx)]
    grouped = defaultdict(list)
    for key, error in ctx["errors"].items():
        grouped[error].append(LABELS[key])
    ctx["warnings"] = [(error, "、".join(labels)) for error, labels in grouped.items()]
    return render(request, "core/internet.html", ctx)
