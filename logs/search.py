"""Search display labels and stored identifiers without exposing raw request bodies."""
import re
import unicodedata

from django.db.models import Q

from logs.labels import (ACTION_LABELS, FIELD_LABELS, MODULE_LABELS, PATH_LABELS,
                         RESOURCE_MENU_LABELS, RESOURCE_TYPE_LABELS, RESULT_LABELS)
from logs.models import (AppLogIndex, LoginLog, OperationAuditLog, ResourceChangeLog,
                         SecurityEventLog, TaskExecutionLog)


# Keys are phrases in the same labels used for rendering. Match a specific menu
# without expanding it to all records of the parent module.
ALIASES = {
    "虚拟机": ("虚机", "虚拟", "虚机资产", "虚拟机资产", "vm", "vms", "virtualmachine", "virtual-machine"),
    "云主机": ("云服务器", "华为云", "ecs", "cloudhost"),
    "云服务续费": ("云服务产品", "续费预算", "阿里云", "华为云", "cloudrenewal", "cloudproduct"),
    "物理机": ("物理主机", "物理服务器", "物理机资产", "physicalhost"),
    "namespace": ("命名空间", "ns"),
    "域名映射": ("dns", "域名解析", "解析记录"),
    "端口映射": ("nat", "端口转发"),
    "堡垒机": ("跳板机", "jumpserver", "bastion"),
    "资质": ("资质卡片", "资质管理"),
    "采购明细": ("采购记录", "采购"),
    "k8s": ("kubernetes", "k8s监控", "容器监控"),
    "主机资源监控": ("主机监控", "服务器监控"),
    "用户": ("账号管理", "用户管理"),
    "角色": ("角色管理",),
    "授权管理": ("授权查询",),
    "资产管理": ("资产",),
    "映射管理": ("映射",),
    "运维监控": ("监控",),
}
ACTIONS = {
    "新增": ("create", "created", "add"),
    "修改": ("update", "updated", "change_password", "modify_credential_password"),
    "删除": ("delete", "deleted", "delete_host"),
    "退出": ("logout",),
    "查看": ("view",),
}
VERBS = {"新建": "新增", "创建": "新增", "添加": "新增", "编辑": "修改", "更新": "修改",
         "变更": "修改", "移除": "删除", "注销": "退出", "登出": "退出", "访问": "查看"}
RESULTS = {**RESULT_LABELS, "partial": "部分成功", "critical": "严重"}
TEXT_FIELDS = {
    OperationAuditLog: ("module", "action", "target_type", "target_id", "target_display", "request_path",
                        "user__username", "user__full_name", "request_snapshot___audit__actor",
                        "request_snapshot___audit__ip", "request_snapshot___audit__route", "request_snapshot___audit__target"),
    ResourceChangeLog: ("resource_type", "resource_id", "actor__username", "actor__full_name", "action", "changed_fields"),
    LoginLog: ("username", "ip_address", "private_ip", "public_ip", "failure_reason", "user_agent"),
    SecurityEventLog: ("username", "ip_address", "description", "event_type", "status", "severity"),
    AppLogIndex: ("module", "summary", "details", "level"),
    TaskExecutionLog: ("module", "task_name", "error_summary", "result"),
}


def _terms(query):
    # Keep IP addresses, account names, trace IDs and paths intact.
    parts = re.split(r"[\s,、]+", unicodedata.normalize("NFKC", query).strip().casefold(), maxsplit=7)
    for word in dict.fromkeys(parts):
        if not word:
            continue
        if word == "登陆":
            word = "登录"
        if word in ("登录成功", "登录失败", "登陆成功", "登陆失败"):
            yield "登录"
            yield word[-2:]
            continue
        for verb in (*ACTIONS, *VERBS):
            if word != verb and (word.startswith(verb) or word.endswith(verb)):
                rest = word.removeprefix(verb).removesuffix(verb)
                if any(rest == key or rest in names for key, names in ALIASES.items()):
                    yield rest
                    yield VERBS.get(verb, verb)
                    break
        else:
            yield VERBS.get(word, word)


def _matches(label, term):
    label = label.casefold().replace(" ", "")
    return term in label or any(term in aliases and key in label for key, aliases in ALIASES.items())


ROUTE_HINTS = {
    "虚拟机": "assets:vm-", "物理机": "assets:host-", "资质": "assets:qualification-",
    "namespace": "assets:namespace-", "堡垒机": "cloudops:bastion-",
    "域名映射": "mappings:domain-", "端口映射": "mappings:port-",
    "主机资源监控": "monitoring:host-resource-", "k8s": "monitoring:k8s-",
    "用户管理": "accounts:user-", "角色管理": "accounts:role-",
    "授权详情": "bsecp:authorization-detail", "授权管理": "bsecp:authorization-list",
}


def _menu(term, model):
    query = Q()
    modules = [key for key, label in MODULE_LABELS.items() if _matches(label, term)]
    if model in (OperationAuditLog, AppLogIndex, TaskExecutionLog):
        if modules:
            query |= Q(module__in=modules)
    if model is ResourceChangeLog:
        for module in modules:
            query |= Q(resource_type__istartswith=module + ".")
    for key, label in RESOURCE_TYPE_LABELS.items():
        if not (_matches(label, term) or _matches(RESOURCE_MENU_LABELS.get(key, ""), term)):
            continue
        if model is OperationAuditLog:
            query |= Q(target_type__iexact=key)
        elif model is ResourceChangeLog:
            query |= Q(resource_type__iexact=key)
        elif model is SecurityEventLog:
            query |= Q(description__icontains=key)
    for label, route in ROUTE_HINTS.items():
        if not _matches(label, term):
            continue
        if model is OperationAuditLog:
            query |= Q(request_snapshot___audit__route__istartswith=route)
        elif model is AppLogIndex:
            query |= Q(summary__icontains=route)
        elif model is SecurityEventLog:
            query |= Q(description__icontains=route)
    for path, label in PATH_LABELS.items():
        if not _matches(label, term):
            continue
        if model is OperationAuditLog:
            query |= Q(request_path__istartswith=path)
        elif model is AppLogIndex:
            query |= Q(summary__icontains=path)
    return query


def _field_query(term):
    query = Q()
    for key, label in FIELD_LABELS.items():
        if term == label.casefold() or term == key:
            query |= Q(changed_fields__icontains=f'"{key}"')
    return query


def search_logs(queryset, query, user):
    model = queryset.model
    for term in _terms(query):
        match = Q(trace_id__icontains=term)
        for field in TEXT_FIELDS[model]:
            match |= Q(**{field + "__icontains": term})
        if model is ResourceChangeLog and re.fullmatch(r"[0-9]+(?:[.][0-9]+){1,3}", term):
            for snapshot in ("before_snapshot", "after_snapshot"):
                for key in ("vm_ip", "host_ip", "server_ip", "public_ip", "private_ip"):
                    match |= Q(**{f"{snapshot}__{key}__icontains": term})
        if model is not LoginLog:
            match |= _menu(term, model)
        if model in (OperationAuditLog, ResourceChangeLog):
            codes = set(ACTIONS.get(term, ()))
            codes.update(key for key, label in ACTION_LABELS.items() if term in label)
            if codes:
                match |= Q(action__in=codes)
            fields = _field_query(term)
            if model is ResourceChangeLog:
                match |= fields
            elif fields and user.has_perm("logs.view_resourcechangelog"):
                traces = ResourceChangeLog.objects.filter(fields).exclude(trace_id="").order_by().values("trace_id")
                match |= Q(trace_id__in=traces)
        if model in (OperationAuditLog, TaskExecutionLog, AppLogIndex):
            codes = [key for key, label in RESULTS.items() if term == key or term == label]
            if codes:
                match |= Q(level__in=codes) if model is AppLogIndex else Q(result__in=codes)
        if model is LoginLog:
            if term in ("登录", "登陆", "登录日志"):
                continue
            if term in ("成功", "失败", "success", "failed"):
                match = Q(success=term in ("成功", "success"))
        if model is SecurityEventLog:
            for field in ("severity", "status", "event_type"):
                for key, label in model._meta.get_field(field).choices:
                    if term in label:
                        match |= Q(**{field: key})
        queryset = queryset.filter(match)
    return queryset
