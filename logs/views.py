from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.contrib.sessions.models import Session
from django.db.models import Count
from django.utils import timezone
from django.views.generic import ListView, TemplateView

from accounts.models import SessionRecord
from core.security import is_sensitive_field, redact_mapping
from logs.labels import (ACTION_LABELS, CHANGE_BADGE_LABELS, FIELD_LABELS, MODULE_LABELS,
                         PATH_LABELS, RESOURCE_MENU_LABELS, RESOURCE_TYPE_LABELS, RESULT_LABELS)
from logs.models import AppLogIndex, LoginLog, OperationAuditLog, ResourceChangeLog, SecurityEventLog, TaskExecutionLog
from logs.search import search_logs


def _module_label(module):
    return MODULE_LABELS.get(module, module or "未知模块")


def _path_label(path):
    if not path:
        return ""
    for prefix, label in PATH_LABELS.items():
        if path.startswith(prefix):
            return label
    return path


def _resource_type_label(resource_type):
    return RESOURCE_TYPE_LABELS.get(resource_type, resource_type or "资源对象")


def _resource_menu_label(resource_type):
    return RESOURCE_MENU_LABELS.get(resource_type, _resource_type_label(resource_type))


def _action_label(action):
    return ACTION_LABELS.get(action, action or "执行了操作")


def _result_label(result):
    return RESULT_LABELS.get((result or "").lower(), result or "-")


def _tone_from_result(result):
    value = (result or "").lower()
    if value in {"success", "resolved", "active"}:
        return "success"
    if value in {"warning", "medium", "in_progress"}:
        return "warning"
    if value in {"error", "failed", "failure", "critical", "high", "open"}:
        return "danger"
    return "neutral"


def _safe_actor(user, fallback="系统"):
    if user:
        return getattr(user, "full_name", "") or getattr(user, "username", "") or str(user)
    return fallback


def _field_label(name):
    return FIELD_LABELS.get(name, name)


def _format_value(value):
    if value in (None, "", [], {}):
        return "-"
    if isinstance(value, list):
        return "、".join(str(item) for item in value) or "-"
    if isinstance(value, dict):
        return " / ".join(f"{key}: {val}" for key, val in value.items()) or "-"
    return str(value)


def _format_snapshot_target(snapshot, fallback=""):
    if not snapshot:
        return fallback or "-"

    if all(key in snapshot for key in ("public_ip", "public_port", "private_ip", "private_port")):
        return (
            f"{snapshot.get('public_ip')}:{snapshot.get('public_port')} -> "
            f"{snapshot.get('private_ip')}:{snapshot.get('private_port')}"
        )

    if snapshot.get("domain") and snapshot.get("target"):
        return f"{snapshot.get('domain')} -> {snapshot.get('target')}"

    if snapshot.get("username"):
        return snapshot.get("username")

    for key in ("name", "title", "domain"):
        if snapshot.get(key):
            return str(snapshot.get(key))

    return fallback or "-"


def _build_detail(label, value):
    return {"label": label, "value": value}


def _format_occurred_at(value):
    if not value:
        return "-"
    return timezone.localtime(value).strftime("%Y-%m-%d %H:%M:%S")


def _simplify_user_agent(user_agent):
    ua = (user_agent or "").lower()
    if not ua:
        return "-"

    os_name = "未知系统"
    browser_name = "未知浏览器"

    if "windows nt 10.0" in ua:
        os_name = "Windows 10"
    elif "windows nt 11.0" in ua:
        os_name = "Windows 11"
    elif "windows" in ua:
        os_name = "Windows"
    elif "mac os x" in ua or "macintosh" in ua:
        os_name = "macOS"
    elif "android" in ua:
        os_name = "Android"
    elif "iphone" in ua or "ipad" in ua or "ios" in ua:
        os_name = "iOS"
    elif "linux" in ua:
        os_name = "Linux"

    if "edg/" in ua:
        browser_name = "Edge"
    elif "chrome/" in ua and "edg/" not in ua:
        browser_name = "Chrome"
    elif "firefox/" in ua:
        browser_name = "Firefox"
    elif "safari/" in ua and "chrome/" not in ua:
        browser_name = "Safari"

    return f"{os_name} / {browser_name}"


def build_operation_audit_entry(obj):
    area = _path_label(obj.request_path) or _module_label(obj.module)
    action_text = _action_label(obj.action)
    target_text = obj.target_display or _format_snapshot_target(obj.request_snapshot, obj.target_id or "目标对象")

    audit = obj.request_snapshot.get("_audit", {})
    if not isinstance(audit, dict):
        audit = {}
    actor = audit.get("actor") or _safe_actor(obj.user)
    if obj.result in ("failed", "failure", "error"):
        summary = f"{actor} · {audit.get('route') or obj.action} · 操作失败"
    elif obj.action in ("login", "logout", "change_password"):
        summary = f"{actor} {action_text}。"
    else:
        summary = f"{actor} · {action_text} {obj.target_display or obj.target_id or audit.get('route') or target_text}"

    details = [
        _build_detail("操作人", actor),
        _build_detail("所属菜单", area),
        _build_detail("请求方式", obj.method or "-"),
        _build_detail("请求路径", obj.request_path or "-"),
        _build_detail("处理结果", _result_label(obj.result)),
    ]
    if obj.target_type:
        details.append(_build_detail("对象类型", _resource_type_label(obj.target_type)))
    if obj.target_id:
        details.append(_build_detail("对象 ID", obj.target_id))
    fields = audit.get("fields", [] if audit else list(obj.request_snapshot))
    if fields:
        details.append(_build_detail("提交字段", "、".join(_field_label(key) for key in fields)))
    for key, label in (("actor_id", "操作人 ID"), ("ip", "来源 IP"), ("route", "接口"),
                       ("target", "操作对象"), ("http_status", "HTTP 状态"), ("duration_ms", "耗时 (ms)"),
                       ("invalid_fields", "校验失败字段"), ("exception", "异常类型"), ("filters", "筛选字段"),
                       ("session_record_id", "会话记录 ID"), ("client", "客户端")):
        if audit.get(key) not in (None, "", []):
            value = _simplify_user_agent(audit[key]) if key == "client" else _format_value(audit[key])
            details.append(_build_detail(label, value))
    if obj.trace_id:
        details.append(_build_detail("追踪 ID", obj.trace_id))

    return {
        "category": "操作审计日志",
        "title": area,
        "summary": summary,
        "meta": f"{_format_occurred_at(obj.occurred_at)} · {actor}",
        "badge": _result_label(obj.result),
        "tone": _tone_from_result(obj.result),
        "details": details,
    }


def build_login_entry(obj, session=None, active=False):
    summary = f"{obj.username} · {obj.ip_address or '-'}"
    details = [
        _build_detail("账号", obj.username or "-"),
        _build_detail("登录时间" if obj.success else "尝试时间", _format_occurred_at(obj.occurred_at)),
        _build_detail("来源 IP", obj.ip_address or "-"),
        _build_detail("服务端内网 IP", obj.private_ip or "-"),
        _build_detail("服务端出口 IP", obj.public_ip or "-"),
    ]
    if session and session.user_id == obj.user_id:
        details.append(_build_detail("会话记录 ID", session.pk))
        if session.logout_at:
            details.append(_build_detail("退出时间", _format_occurred_at(session.logout_at)))
            details.append(_build_detail("会话时长", str(session.logout_at - session.login_at).split(".")[0]))
        else:
            details.append(_build_detail("会话状态", "会话有效" if active else "已失效，未记录主动退出"))
    elif obj.success:
        details.append(_build_detail("退出时间", "无关联会话记录"))
    if obj.failure_reason:
        details.append(_build_detail("失败原因", obj.failure_reason))
    if obj.user_agent:
        details.append(_build_detail("客户端", _simplify_user_agent(obj.user_agent)))
    if obj.trace_id:
        details.append(_build_detail("追踪 ID", obj.trace_id))

    return {
        "category": "登录日志",
        "title": "登录成功" if obj.success else "登录失败",
        "summary": summary,
        "meta": f"{_format_occurred_at(obj.occurred_at)} · {obj.username or '-'}",
        "badge": "成功" if obj.success else "失败",
        "tone": "success" if obj.success else "danger",
        "details": details,
    }


def build_app_log_entry(obj):
    details = [
        _build_detail("日志级别", obj.get_level_display()),
        _build_detail("所属模块", _module_label(obj.module)),
    ]
    if obj.details:
        details.append(_build_detail("详细信息", obj.details))
    if obj.trace_id:
        details.append(_build_detail("追踪 ID", obj.trace_id))

    return {
        "category": "应用日志",
        "title": f"{obj.get_level_display()} · {_module_label(obj.module)}",
        "summary": obj.summary,
        "meta": _format_occurred_at(obj.occurred_at),
        "badge": obj.get_level_display(),
        "tone": _tone_from_result(obj.level),
        "details": details,
    }


def build_task_entry(obj):
    summary = f"任务“{obj.task_name}”执行{_result_label(obj.result)}，耗时 {obj.duration_ms} ms。"
    if obj.error_summary:
        summary += f" 错误摘要：{obj.error_summary}"

    details = [
        _build_detail("任务名称", obj.task_name),
        _build_detail("所属模块", _module_label(obj.module) if obj.module else "-"),
        _build_detail("执行结果", _result_label(obj.result)),
        _build_detail("耗时", f"{obj.duration_ms} ms"),
    ]
    if obj.parameters:
        details.append(_build_detail("任务参数", _format_value(obj.parameters)))
    if obj.trace_id:
        details.append(_build_detail("追踪 ID", obj.trace_id))

    return {
        "category": "任务执行日志",
        "title": obj.task_name,
        "summary": summary,
        "meta": _format_occurred_at(obj.occurred_at),
        "badge": _result_label(obj.result),
        "tone": _tone_from_result(obj.result),
        "details": details,
    }


def _changes(obj, prefix=""):
    def value(snapshot, name):
        if name not in snapshot:
            return "不存在"
        item = snapshot[name]
        if item is None:
            return "NULL"
        if item == "":
            return "空字符串"
        if item == []:
            return "无"
        return _format_value(redact_mapping(item))

    rows = []
    for field in obj.changed_fields:
        label = prefix + _field_label(field)
        if is_sensitive_field(field):
            rows.append({"label": label, "private": True, "value": "已变更（内容保密）"})
            continue
        before = value(obj.before_snapshot, field)
        after = value(obj.after_snapshot, field)
        rows.append({"label": label, "before": before, "after": after, "value": f"{before} → {after}"})
    return rows


def build_resource_change_entry(obj):
    area = _resource_menu_label(obj.resource_type)
    resource_label = _resource_type_label(obj.resource_type)
    after_target = _format_snapshot_target(obj.after_snapshot)
    before_target = _format_snapshot_target(obj.before_snapshot)
    target_text = after_target if after_target != "-" else before_target
    action_text = _action_label(obj.action)

    summary = f"{_safe_actor(obj.actor)} 在“{area}”中{action_text}“{target_text}”。"
    if obj.changed_fields:
        summary += f" 变更字段：{'、'.join(_field_label(field) for field in obj.changed_fields)}。"

    details = [
        _build_detail("操作人", _safe_actor(obj.actor)),
        _build_detail("所属菜单", area),
        _build_detail("资源类型", resource_label),
        _build_detail("资源 ID", obj.resource_id),
    ]
    if obj.changed_fields:
        details.append(_build_detail("变更字段", "、".join(_field_label(field) for field in obj.changed_fields)))

    change_rows = _changes(obj)

    if obj.trace_id:
        details.append(_build_detail("追踪 ID", obj.trace_id))

    return {
        "category": "资源变更日志",
        "title": f"{resource_label} · {_action_label(obj.action)}",
        "summary": summary,
        "meta": f"{_format_occurred_at(obj.occurred_at)} · {_safe_actor(obj.actor)}",
        "badge": CHANGE_BADGE_LABELS.get(obj.action, obj.action),
        "tone": "success" if obj.action in {"created", "create"} else "warning" if obj.action in {"updated", "update"} else "danger" if obj.action in {"deleted", "delete"} else "neutral",
        "details": details,
        "change_rows": change_rows,
    }


def build_security_entry(obj):
    details = [
        _build_detail("安全时间", _format_occurred_at(obj.occurred_at)),
        _build_detail("账号", obj.username or _safe_actor(obj.user, "匿名")),
        _build_detail("事件级别", obj.get_severity_display()),
        _build_detail("来源 IP", obj.ip_address or "-"),
    ]
    if obj.trace_id:
        details.append(_build_detail("追踪 ID", obj.trace_id))

    return {
        "category": "安全事件日志",
        "title": obj.get_event_type_display(),
        "summary": obj.description,
        "meta": f"{_format_occurred_at(obj.occurred_at)} · {obj.username or _safe_actor(obj.user, '匿名')}",
        "badge": obj.get_status_display(),
        "tone": _tone_from_result(obj.severity),
        "details": details,
    }


class LogsDashboardView(LoginRequiredMixin, PermissionRequiredMixin, TemplateView):
    template_name = "logs/dashboard.html"
    permission_required = "logs.view_operationauditlog"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["cards"] = [
            {"label": "登录日志", "value": LoginLog.objects.count()},
            {"label": "操作审计", "value": OperationAuditLog.objects.count()},
            {"label": "应用日志", "value": AppLogIndex.objects.count()},
            {"label": "任务日志", "value": TaskExecutionLog.objects.count()},
            {"label": "资源变更", "value": ResourceChangeLog.objects.count()},
            {"label": "安全事件", "value": SecurityEventLog.objects.count()},
        ]
        severity_label_map = dict(SecurityEventLog.SeverityChoices.choices)
        severity_order = [
            SecurityEventLog.SeverityChoices.CRITICAL,
            SecurityEventLog.SeverityChoices.HIGH,
            SecurityEventLog.SeverityChoices.MEDIUM,
            SecurityEventLog.SeverityChoices.LOW,
        ]
        severity_tone_map = {
            SecurityEventLog.SeverityChoices.CRITICAL: "critical",
            SecurityEventLog.SeverityChoices.HIGH: "high",
            SecurityEventLog.SeverityChoices.MEDIUM: "medium",
            SecurityEventLog.SeverityChoices.LOW: "low",
        }
        severity_counts = {
            item["severity"]: item["total"]
            for item in SecurityEventLog.objects.values("severity").annotate(total=Count("id"))
        }
        security_total = sum(severity_counts.values())
        dominant_severity = None
        if security_total:
            dominant_severity = max(severity_order, key=lambda severity: severity_counts.get(severity, 0))
        context["security_breakdown_total"] = security_total
        context["security_breakdown_dominant"] = severity_label_map.get(dominant_severity, "")
        context["security_breakdown"] = [
            {
                "key": severity,
                "severity": severity_label_map.get(severity, severity),
                "tone": severity_tone_map.get(severity, "medium"),
                "total": severity_counts.get(severity, 0),
                "percentage": (severity_counts.get(severity, 0) / security_total * 100) if security_total else 0,
            }
            for severity in severity_order
        ]
        offset = 0
        for item in context["security_breakdown"]:
            item["offset"] = offset
            offset += item["total"]
        recent_audits = OperationAuditLog.objects.select_related("user")[:6]
        context["recent_audit_entries"] = [build_operation_audit_entry(log) for log in recent_audits]
        return context


class BaseLogListView(LoginRequiredMixin, PermissionRequiredMixin, ListView):
    template_name = "logs/list.html"
    paginate_by = 15
    page_title = ""
    page_description = ""
    permission_required = ""
    category_label = ""
    search_placeholder = "搜索日志关键字"
    filter_name = ""
    filter_options = []

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.model in (OperationAuditLog, SecurityEventLog):
            queryset = queryset.select_related("user")
        elif self.model is ResourceChangeLog:
            queryset = queryset.select_related("actor")
        if self.filter_name:
            value = self.request.GET.get(self.filter_name, "").strip()
            if value:
                queryset = queryset.filter(**{self.filter_name: value})
        return search_logs(queryset, self.request.GET.get("q", ""), self.request.user)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        query_params = self.request.GET.copy()
        query_params.pop("page", None)
        context["page_title"] = self.page_title
        context["page_description"] = self.page_description
        context["category_label"] = self.category_label
        context["query"] = self.request.GET.get("q", "")
        context["search_placeholder"] = self.search_placeholder + " / 追踪 ID"
        context["filter_name"] = self.filter_name
        context["filter_options"] = self.filter_options
        context["current_filter"] = self.request.GET.get(self.filter_name, "") if self.filter_name else ""
        context["entries"] = self.build_entries(context["object_list"])
        context["pagination_query"] = query_params.urlencode()
        context["total_count"] = context["page_obj"].paginator.count if context.get("page_obj") else len(context["entries"])
        return context

    def build_entries(self, object_list):
        return []


class LoginLogListView(BaseLogListView):
    model = LoginLog
    permission_required = "logs.view_loginlog"
    page_title = "登录日志"
    page_description = "按时间查看账号登录成功、失败、来源 IP 以及失败原因。"
    category_label = "登录日志中心"
    search_placeholder = "搜索账号、IP、登录失败"

    def build_entries(self, object_list):
        traces = [obj.trace_id for obj in object_list if obj.success and obj.trace_id]
        links = {trace: snapshot["_audit"].get("session_record_id")
                 for trace, snapshot in OperationAuditLog.objects.filter(action="login", trace_id__in=traces)
                 .values_list("trace_id", "request_snapshot") if isinstance(snapshot.get("_audit"), dict)}
        sessions = SessionRecord.objects.in_bulk([pk for pk in links.values() if isinstance(pk, int)])
        active = set(Session.objects.filter(session_key__in=[item.session_key for item in sessions.values()],
                                            expire_date__gt=timezone.now()).values_list("session_key", flat=True))
        entries = []
        for obj in object_list:
            session = sessions.get(links.get(obj.trace_id))
            entries.append(build_login_entry(obj, session, session and session.session_key in active))
        return entries


class OperationAuditLogListView(BaseLogListView):
    model = OperationAuditLog
    permission_required = "logs.view_operationauditlog"
    page_title = "操作审计日志"
    page_description = "记录用户在哪个菜单中对什么对象执行了什么操作，以及最终处理结果。"
    category_label = "审计追踪"
    search_placeholder = "如：虚机 修改、VM 失败"

    def build_entries(self, object_list):
        changes = {}
        if self.request.user.has_perm("logs.view_resourcechangelog"):
            traces = [obj.trace_id for obj in object_list if obj.trace_id and obj.method != "GET"]
            for change in ResourceChangeLog.objects.filter(trace_id__in=traces).order_by("pk"):
                prefix = f"{_resource_type_label(change.resource_type)} #{change.resource_id} · "
                changes.setdefault(change.trace_id, []).extend(_changes(change, prefix))
        return [dict(build_operation_audit_entry(obj), change_rows=changes.get(obj.trace_id, [])) for obj in object_list]


class AppLogListView(BaseLogListView):
    model = AppLogIndex
    permission_required = "logs.view_applogindex"
    page_title = "应用日志"
    page_description = "查看应用运行摘要、告警信息和异常追踪。"
    category_label = "应用运行"
    search_placeholder = "搜索模块或摘要"
    filter_name = "level"
    filter_options = [
        ("info", "信息"),
        ("warning", "警告"),
        ("error", "错误"),
        ("critical", "严重"),
    ]

    def build_entries(self, object_list):
        return [build_app_log_entry(obj) for obj in object_list]


class TaskExecutionLogListView(BaseLogListView):
    model = TaskExecutionLog
    permission_required = "logs.view_taskexecutionlog"
    page_title = "任务执行日志"
    page_description = "查看定时任务和后台任务的执行结果、参数与耗时。"
    category_label = "任务执行"
    search_placeholder = "搜索任务、模块、结果"

    def build_entries(self, object_list):
        return [build_task_entry(obj) for obj in object_list]


class ResourceChangeLogListView(BaseLogListView):
    model = ResourceChangeLog
    permission_required = "logs.view_resourcechangelog"
    page_title = "资源变更日志"
    page_description = "逐条记录资源对象的创建、修改、删除，以及变更字段的前后差异。"
    category_label = "资源变更"
    search_placeholder = "如：虚拟机 内存、域名"

    def build_entries(self, object_list):
        return [build_resource_change_entry(obj) for obj in object_list]


class SecurityEventLogListView(BaseLogListView):
    model = SecurityEventLog
    permission_required = "logs.view_securityeventlog"
    page_title = "安全事件日志"
    page_description = "查看异常登录、越权访问和敏感操作等安全事件及处置状态。"
    category_label = "安全事件"
    search_placeholder = "搜索账号、事件、处置状态"
    filter_name = "severity"
    filter_options = [
        ("low", "低"),
        ("medium", "中"),
        ("high", "高"),
        ("critical", "严重"),
    ]

    def build_entries(self, object_list):
        return [build_security_entry(obj) for obj in object_list]
