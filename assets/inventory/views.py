from functools import wraps
from uuid import UUID

from django.contrib.auth.decorators import login_required, permission_required
from django.core import signing
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from core.locks import cache_lock
from . import jobs, host_history
from .rows import filter_rows
from .schemas import BatchInventoryRow
from .ssh_inventory import HostKeyCheck, InventoryError
from assets.models import InventoryHostKey
from logs.utils import log_security_event, log_resource_change

VIEW = "assets.view_serviceinventoryjob"
SCAN = "assets.change_serviceinventoryjob"


@login_required
@permission_required(VIEW, raise_exception=True)
@never_cache
def dashboard(request):
    return render(request, "assets/service_inventory.html", {
        "page_title": "服务扫描", "can_scan": request.user.has_perm(SCAN),
        "can_use_history": request.user.has_perm(SCAN) and host_history.available(request.user),
        "systems": jobs.machines().order_by("os_name").values_list("os_name", flat=True).distinct(),
    })


def problem(message, status=400):
    return JsonResponse({"detail": message}, status=status)


def api(view):
    @never_cache
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return problem("登录已过期，请刷新页面", 401)
        if not request.user.has_perm(VIEW) or (request.method == "POST" and not request.user.has_perm(SCAN)):
            return problem("没有服务扫描操作权限", 403)
        try:
            return view(request, *args, **kwargs)
        except jobs.Job.DoesNotExist:
            return problem("任务不存在或已过期", 404)
        except InventoryError as exc:
            return problem(str(exc), 502)
    return wrapped


def page(query, items, records=None, metadata=None):
    try:
        limit = min(200, max(1, int(query.get("limit", 10))))
        offset = min(10000000, max(0, int(query.get("offset", 0))))
    except ValueError:
        return problem("分页参数无效")
    if records is not None:
        # Locate the requested slice using small host counts before fetching JSON.
        total, ids = 0, []
        for pk, counts in records.values_list("pk", "counts"):
            end = total + counts["total"]
            if end > offset and total < offset + limit:
                if not ids:
                    skip = offset - total
                ids.append(pk)
            total = end
        items = []
        for payload in records.filter(pk__in=ids).values_list("payload", flat=True):
            items.extend(payload)
        selected = items[skip:skip+limit] if ids else []
    else:
        selected, total = [], 0
        for item in items:
            if offset <= total < offset + limit:
                selected.append(item.model_dump(mode="json") if isinstance(item, BatchInventoryRow) else item)
            total += 1
    return JsonResponse(dict(items=selected, total=total, limit=limit, offset=offset, **(metadata or {})))


@require_GET
@api
def assets(request):
    params = request.GET
    qs = jobs.machines().defer("boot_password")
    term = params.get("search", "").strip()
    if term:
        qs = qs.filter(Q(vm_ip__icontains=term) | Q(host_ip__icontains=term)
                       | Q(applicant__icontains=term) | Q(department__icontains=term))
    if params.get("operating_system"):
        qs = qs.filter(os_name=params["operating_system"])
    state = params.get("usage_status")
    return page(params, [jobs.describe(vm).model_dump(mode="json") for vm in qs
                         if not state or state == vm.in_use_label])


@require_POST
@api
def single(request, pk, kind):
    vm = jobs.machines().filter(pk=pk).first()
    if not vm:
        return problem("未找到 Linux 资产", 404)
    request._audit_target = f"{vm.pk} · {vm.vm_ip}"
    try:
        data = jobs.collect(vm, kind)
    except HostKeyCheck as check:
        return host_challenge(request, pk, check)
    return JsonResponse(data if kind == "connection" else data.model_dump(mode="json"))


def host_challenge(request, pk, check):
    if check.previous:
        log_security_event("sensitive_action", "high", f"SSH 主机指纹变化，已阻止登录 {check.endpoint}",
                           request, request.user)
    if not request.user.has_perm("assets.change_virtualmachine"):
        return problem(f"{check}，请联系虚拟机管理员", 409)
    payload = [request.user.pk, pk, check.endpoint, check.fingerprint, check.previous, check.algorithm]
    return problem(dict(message=str(check), endpoint=check.endpoint, fingerprint=check.fingerprint,
                        previous=check.previous, challenge=signing.dumps(payload, salt="inventory-host")), 409)


def get_job(kind, key):
    qs = jobs.Job.objects.filter(kind=kind)
    if key == "latest":
        job = qs.first()
        if not job:
            raise jobs.Job.DoesNotExist
        return job
    try:
        return qs.get(pk=UUID(key))
    except ValueError:
        raise jobs.Job.DoesNotExist from None


def report(job):
    data = jobs.summary(job).model_dump(mode="json")
    data["interrupted"] = job.interrupted
    return data


@require_POST
@api
def create(request, kind):
    use_history = request.POST.get("use_history") == "1"
    if use_history and (kind != "connection" or not host_history.available(request.user)):
        return problem("当前不可使用 Xshell 主机公钥记录", 403)
    job, created = jobs.start(kind, request.user, use_history)
    if not created:
        return problem({"message": "已有采集任务进行中或暂时无法启动",
                        "job_id": job.pk.hex if job and job.kind == kind else None}, 409)
    request._audit_target = f"{kind} · {job.pk.hex} · {job.total_hosts} 台"
    return JsonResponse(report(job), status=202)


@require_GET
@api
def status(request, kind, key):
    if key == "latest":
        job = jobs.Job.objects.filter(kind=kind).first()
        return JsonResponse(report(job) if job else None, safe=False)
    return JsonResponse(report(get_job(kind, key)))


def inventory(job, query):
    filters = {k: query.get(k) or None for k in ("search", "runtime_status", "scan_status", "risk_level")}
    filters["auto_start"] = {"true": True, "false": False}.get(query.get("auto_start"))
    records = job.results.all()
    if filters["scan_status"]:
        records = records.filter(successful=filters["scan_status"] == "success")
    for payload in records.values_list("payload", flat=True).iterator(chunk_size=10):
        yield from filter_rows([BatchInventoryRow.model_validate(row) for row in payload], **filters)


@require_GET
@api
def rows(request, kind, key):
    job = get_job(kind, key)
    if kind == "connection":
        results = job.results.all()
        if request.GET.get("status"):
            results = results.filter(successful=request.GET["status"] == "success")
        items = [item[0] for item in results.values_list("payload", flat=True)]
        for item in items:
            # Also classify jobs saved before the inline verification workflow.
            item["needs_verification"] = item.get("error") in {
                "请先在单机查看中核验主机指纹", "主机指纹已变化，请单机核验",
            }
        pending = sum(item["needs_verification"] for item in items)
        items.sort(key=lambda row: row["needs_verification"])
        return page(request.GET, items, metadata={"pending_hosts": pending})
    if not any(request.GET.get(k) for k in ("search", "runtime_status", "scan_status", "risk_level", "auto_start")):
        return page(request.GET, None, records=job.results.all())
    return page(request.GET, inventory(job, request.GET))


@require_GET
@api
def export(request, key):
    from .excel_export import build_inventory_workbook
    job = get_job("inventory", key)
    if not job.completed_at or job.interrupted:
        return problem("任务未完整结束，暂不能导出", 409)
    rows = list(inventory(job, request.GET))
    owners = dict(jobs.machines().values_list("pk", "applicant"))
    filters = {label: request.GET.get(key, "") for key, label in (
        ("search", "搜索"), ("runtime_status", "运行状态"), ("scan_status", "扫描结果"),
        ("auto_start", "自启动"), ("risk_level", "智能风险"))}
    content = build_inventory_workbook(jobs.summary(job), rows, filters=filters, applicants=owners)
    response = HttpResponse(content, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    response["Content-Disposition"] = f'attachment; filename="services-{job.pk.hex[:8]}.xlsx"'
    return response


@require_POST
@api
def retry(request, key, pk, kind="inventory"):
    job = get_job(kind, key)
    with cache_lock(f"services:retry:{job.pk}:{pk}", timeout=600) as acquired:
        if not acquired or not job.completed_at or not job.results.filter(asset_id=pk, successful=False).exists():
            return problem("仅可重试已结束任务中的失败主机", 409)
        request._audit_target = f"{kind} · {job.pk.hex} · 资产 #{pk}"
        try:
            ok = jobs.save_result(job, pk, interactive=True)
        except HostKeyCheck as check:
            return host_challenge(request, pk, check)
        request._audit_failed = not ok
        return JsonResponse(dict(asset_id=pk, successful=ok, job=report(job)))


@require_POST
@api
@transaction.atomic
def approve_host(request, pk):
    if not request.user.has_perm("assets.change_virtualmachine"):
        return problem("需同时具备虚拟机编辑权限", 403)
    try:
        user, asset, endpoint, fingerprint, previous, algorithm = signing.loads(
            request.POST.get("challenge", ""), salt="inventory-host", max_age=300)
    except (signing.BadSignature, ValueError):
        return problem("核验请求无效或已过期，请重新测试连接", 400)
    vm = jobs.machines().filter(pk=pk).first()
    if user != request.user.pk or asset != pk or not vm:
        return problem("核验请求与当前用户或资产不符", 403)
    ip = (vm.vm_ip or "").strip()
    if endpoint != (ip if vm.remote_port == 22 else f"[{ip}]:{vm.remote_port}"):
        return problem("资产地址已变更，请重新测试连接", 409)
    values = dict(fingerprint=fingerprint, key_algorithm=algorithm, approved_by=request.user.get_username())
    if previous is None:
        record, created = InventoryHostKey.objects.get_or_create(pk=endpoint, defaults=values)
        if not created:
            return problem("主机指纹已登记，请重新测试连接", 409)
    else:
        record = InventoryHostKey.objects.select_for_update().filter(pk=endpoint, fingerprint=previous).first()
        if not record:
            return problem("主机指纹已更新，请重新测试连接", 409)
        record.fingerprint = fingerprint
        record.key_algorithm = algorithm
        record.approved_by = values["approved_by"]
        record.save()
    request._audit_target = endpoint
    log_resource_change(record, "updated" if previous else "created", {"fingerprint": previous},
                        values, ["fingerprint", "approved_by"])
    log_security_event("sensitive_action", "high" if previous else "medium",
                       f"核验 SSH 主机指纹 {endpoint}", request, request.user)
    return JsonResponse({"approved": True})
