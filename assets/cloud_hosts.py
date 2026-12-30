import os
from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required, permission_required
from django.core.paginator import Paginator
from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from assets.huawei_ecs import CloudError, inventory
from assets.huawei_pricing import PERIODS, batch_renewal_quote, renewal_quote


SIZES = (10, 20, 50, 100)
CARDS = (
    ("all", "云主机总数", ""),
    ("running", "运行中", "is-success"),
    ("stopped", "已关机", "is-info"),
    ("other", "其他状态", "is-warning"),
    ("expiry", "到期提醒", "is-warning"),
)


def _region():
    return os.getenv("HUAWEICLOUD_REGION", "").strip() or "cn-east-3"


def _matches(row, query):
    fields = (row["name"], row["id"], row["zone"], row["state"], row["status"], row["system"],
              row["image"], row["flavor"], row["billing"], row["description"], *row["tags"],
              *row["private"], *row["public"], *row["other_ips"])
    return any(query in value.casefold() for value in fields if value)


def _lists(rows, now):
    lists = {key: [] for key, _, _ in CARDS}
    for row in rows:
        expires = row["expires"]
        if expires:
            days = (timezone.localdate(expires) - timezone.localdate(now)).days
            row["due"] = days <= 30
            row["expired"] = expires <= now
            row["expiry_text"] = "已到期" if row["expired"] else (f"{days} 天后到期" if days else "今天到期")
            if row["due"]:
                lists["expiry"].append(row)
        lists["all"].append(row)
        group = {"ACTIVE": "running", "SHUTOFF": "stopped"}.get(row["status"], "other")
        lists[group].append(row)
    lists["expiry"].sort(key=lambda row: row["expires"])
    return lists


@login_required
@permission_required("assets.view_cloudhost", raise_exception=True)
@never_cache
@require_GET
def cloud_host_list(request):
    region = _region()
    query = request.GET.get("q", "").strip()[:120]
    size = request.GET.get("per_page")
    per_page = int(size) if size in {str(n) for n in SIZES} else 20
    selected = request.GET.get("filter", "all")
    if selected not in {key for key, _, _ in CARDS}:
        selected = "all"
    params = {"per_page": per_page, "filter": selected}
    if query:
        params["q"] = query
    ctx = {
        "page_title": "云主机", "region": "华东-上海一" if region == "cn-east-3" else region,
        "region_id": region, "query": query, "selected": selected, "per_page": per_page,
        "sizes": SIZES, "pagination_query": urlencode(params),
        "can_quote": request.user.has_perm("assets.view_cloudhostprice"),
        "quote_months": range(1, 12), "quote_years": range(1, 6),
    }
    try:
        snapshot = inventory(region, refresh=request.GET.get("refresh") == "1")
    except CloudError as exc:
        ctx["error"] = str(exc)
        rows = []
    else:
        ctx["updated"] = snapshot["updated"]
        ctx["warning"] = snapshot.get("warning")
        rows = snapshot["rows"]

    folded = query.casefold()
    lists = _lists([row for row in rows if not folded or _matches(row, folded)], timezone.now())
    page = Paginator(lists[selected], per_page).get_page(request.GET.get("page"))
    ctx["page_obj"] = page
    if ctx["can_quote"] and not ctx.get("warning"):
        ctx["batch_hosts"] = [host for host in lists[selected] if host["billing"] == "包年/包月"]
    ctx["refresh_url"] = "?" + urlencode({**params, "page": page.number, "refresh": 1})
    ctx["cards"] = [
        {"key": key, "label": label, "accent": accent, "value": len(lists[key]),
         "url": "?" + urlencode({**params, "filter": key})}
        for key, label, accent in CARDS
    ]
    return render(request, "assets/cloud_list.html", ctx)


@login_required
@permission_required(("assets.view_cloudhost", "assets.view_cloudhostprice"), raise_exception=True)
@never_cache
@require_GET
def cloud_batch_quote(request):
    params = request.GET
    if set(params) != {"ids", "period", "related"} or any(len(params.getlist(key)) != 1 for key in params):
        return JsonResponse({"error": "批量询价参数无效。"}, status=400)
    ids = params["ids"].split(",")
    selection = set(ids)
    if (not all(ids) or len(ids) != len(selection) or params["period"] not in PERIODS
            or params["related"] not in {"0", "1"}):
        return JsonResponse({"error": "请核对所选实例和询价时长。"}, status=400)
    try:
        snapshot = inventory(_region())
        if snapshot.get("warning"):
            return JsonResponse({"error": "无法核对最新云主机列表，请稍后重试。"}, status=503)
        eligible = {row["id"]: row for row in snapshot["rows"] if row["billing"] == "包年/包月"}
        if not selection.issubset(eligible):
            return JsonResponse({"error": "部分实例不在当前项目或不是包年包月实例，请刷新列表。"}, status=400)
        return JsonResponse(batch_renewal_quote(
            [eligible[key] for key in ids], params["period"], params["related"] == "1",
        ))
    except CloudError as exc:
        return JsonResponse({"error": str(exc)}, status=502)


@login_required
@permission_required(("assets.view_cloudhost", "assets.view_cloudhostprice"), raise_exception=True)
@never_cache
@require_GET
def cloud_host_quote(request, host_id):
    period = request.GET.get("period")
    if set(request.GET) != {"period"} or len(request.GET.getlist("period")) != 1 or period not in PERIODS:
        return JsonResponse({"error": "请选择 1 至 11 个月或 1 至 5 年。"}, status=400)
    try:
        # The global billing service must never be used to query arbitrary resource IDs.
        snapshot = inventory(_region())
        if snapshot.get("warning"):
            return JsonResponse({"error": "无法核对最新云主机列表，请稍后重试。"}, status=503)
        host = next((row for row in snapshot["rows"] if row["id"] == str(host_id)), None)
        if not host:
            return JsonResponse({"error": "当前项目中未找到此实例，请刷新列表。"}, status=404)
        if host["billing"] != "包年/包月":
            return JsonResponse({"error": "仅包年/包月实例支持续费询价。"}, status=400)
        return JsonResponse(renewal_quote(host["id"], period))
    except CloudError as exc:
        return JsonResponse({"error": str(exc)}, status=502)
