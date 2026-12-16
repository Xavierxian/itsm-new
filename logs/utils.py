from datetime import date, datetime
from decimal import Decimal
from ipaddress import ip_address
from uuid import uuid4

from django.conf import settings

from core.middleware import get_current_user, get_request_trace_id
from core.network import get_access_ips
from core.security import is_sensitive_field, redact_mapping, redact_text
from logs.models import AppLogIndex, LoginLog, OperationAuditLog, ResourceChangeLog, SecurityEventLog, TaskExecutionLog

AUDIT_FIELD_WHITELIST = {
    "assets.VirtualMachine": {
        "id",
        "host_ip",
        "vm_ip",
        "os_name",
        "os_version",
        "login_name",
        "remote_port",
        "cpu",
        "memory",
        "disk",
        "applicant",
        "department",
        "purpose",
        "environment",
        "open_date",
        "in_use",
        "end_date",
    },
    "assets.PhysicalHost": {
        "id",
        "server_ip",
        "model_name",
        "purchase_channel",
        "purchase_date",
        "port",
        "memory",
        "disk",
        "disk_type",
        "memory_used",
        "disk_used",
        "memory_remaining",
        "disk_remaining",
        "remaining_capacity",
        "department",
        "purpose",
    },
    "assets.QualificationManagement": {
        "id",
        "qualification_category",
        "belong_entity",
        "belong_department",
        "qualification_name",
        "manager",
        "usage",
        "cost",
        "account",
        "status",
        "expire_date",
        "remark",
        "supplier_name",
        "last_update_time",
        "create_time",
    },
}


def get_client_ip(request):
    # Only explicitly configured reverse proxies can supply a client address.
    trusted = getattr(settings, "AUDIT_TRUSTED_PROXIES", ())
    try:
        address = str(ip_address(request.META.get("REMOTE_ADDR")))
        for hop in reversed(request.META.get("HTTP_X_FORWARDED_FOR", "").split(",")):
            if address not in trusted or not hop.strip():
                break
            address = str(ip_address(hop.strip()))
        return address
    except ValueError:
        return None


def serialize_instance(instance):
    data = {}
    whitelist = AUDIT_FIELD_WHITELIST.get(instance._meta.label)
    for field in instance._meta.fields:
        if whitelist is not None and field.name not in whitelist:
            continue
        if instance._meta.label == "core.SystemSetting" and field.name == "value":
            continue
        if is_sensitive_field(field.name) or field.name == "last_login":
            continue
        value = getattr(instance, field.attname)
        if isinstance(value, (datetime, date)):
            data[field.name] = value.isoformat()
        elif isinstance(value, Decimal):
            data[field.name] = str(value)
        else:
            data[field.name] = redact_mapping(value)
    return data


def log_login_attempt(request, success, user=None, username="", failure_reason=""):
    request._login_failed = not success
    request._login_account = (username or getattr(user, "username", ""))[:150]
    try:
        private_ip, public_ip, _ = get_access_ips()
    except Exception:
        private_ip = public_ip = None
    LoginLog.objects.create(
        user=user,
        username=(username or getattr(user, "username", ""))[:150],
        success=success,
        ip_address=get_client_ip(request),
        private_ip=private_ip if private_ip != "-" else None,
        public_ip=public_ip if public_ip != "-" else None,
        user_agent=redact_text(request.META.get("HTTP_USER_AGENT", ""))[:255],
        failure_reason=failure_reason,
        trace_id=getattr(request, "trace_id", get_request_trace_id()),
    )


def log_operation(user=None, module="", action="", target=None, request=None, result="success", *, persist=True):
    match = getattr(request, "resolver_match", None)
    kwargs = getattr(match, "kwargs", {})
    audit = {
        "actor": getattr(user, "username", "") or "匿名",
        "actor_id": getattr(user, "pk", None),
        "route": getattr(match, "view_name", ""),
    }
    if request is not None:
        if getattr(request, "_login_failed", False):
            audit["target"] = request._login_account
        audit["ip"] = get_client_ip(request)
        audit["client"] = redact_text(request.META.get("HTTP_USER_AGENT", ""))[:255]
        audit["session_record_id"] = getattr(request, "session", {}).get("session_record_id")
        # Never persist raw form/query values, request bodies or authentication headers.
        fields = getattr(request, "_post", {}) or {}
        audit["fields"] = [k[:80] for k in fields if k != "csrfmiddlewaretoken"][:100]
        audit["filters"] = [k[:80] for k in getattr(request, "GET", {}) if not is_sensitive_field(k)][:40]
    target_id = next((kwargs[k] for k in ("pk", "host_id", "account", "object_id") if k in kwargs), "")
    if target is not None:
        target_id = target.pk if target.pk is not None else getattr(target, "_audit_pk", "")
    row = OperationAuditLog(
        user=user,
        module=module[:50],
        action=action[:50],
        target_type=target._meta.label if target is not None else "",
        target_id=str(target_id)[:50],
        target_display=redact_text(str(target))[:255] if target is not None else "",
        request_path=(getattr(match, "route", "") if "reset" in audit["route"] else getattr(request, "path", ""))[:255],
        method=getattr(request, "method", "")[:10],
        request_snapshot={"_audit": audit},
        result=result,
        trace_id=getattr(request, "trace_id", get_request_trace_id()),
    )
    if persist:
        row.save(force_insert=True)
    if request is not None:
        request._audit_operation = row
    return row


def log_resource_change_by_type(
    resource_type,
    resource_id,
    action,
    before_snapshot=None,
    after_snapshot=None,
    changed_fields=None,
):
    ResourceChangeLog.objects.create(
        actor=get_current_user() if getattr(get_current_user(), "is_authenticated", False) else None,
        resource_type=resource_type,
        resource_id=str(resource_id),
        action=action,
        changed_fields=changed_fields or [],
        before_snapshot=redact_mapping(before_snapshot or {}),
        after_snapshot=redact_mapping(after_snapshot or {}),
        trace_id=get_request_trace_id(),
    )


def log_resource_change(instance, action, before_snapshot=None, after_snapshot=None, changed_fields=None):
    log_resource_change_by_type(
        resource_type=instance._meta.label,
        resource_id=instance.pk,
        action=action,
        before_snapshot=before_snapshot,
        after_snapshot=after_snapshot,
        changed_fields=changed_fields,
    )


def log_security_event(event_type, severity, description, request=None, user=None, username=""):
    if request is not None:
        request._audit_security_logged = True
    SecurityEventLog.objects.create(
        user=user,
        username=(username or getattr(user, "username", ""))[:150],
        event_type=event_type,
        severity=severity,
        ip_address=get_client_ip(request) if request else None,
        description=redact_text(description)[:255],
        status=SecurityEventLog.ProcessStatusChoices.OPEN,
        trace_id=getattr(request, "trace_id", get_request_trace_id()) if request else get_request_trace_id(),
    )


def log_application_event(module, summary, level=AppLogIndex.LevelChoices.INFO, details="", trace_id=""):
    AppLogIndex.objects.create(
        module=module,
        level=level,
        summary=redact_text(summary)[:255],
        details=redact_text(details),
        trace_id=trace_id or get_request_trace_id(),
    )


def log_task_execution(task_name, module="", parameters=None, result="success", error_summary="", duration_ms=0):
    from celery import current_task
    task_id = getattr(getattr(current_task, "request", None), "id", None)
    parameters = dict(parameters or {})
    if task_id:
        parameters["task_id"] = task_id
    TaskExecutionLog.objects.create(
        task_name=task_name,
        module=module,
        parameters=redact_mapping(parameters or {}),
        result=result,
        error_summary=redact_text(error_summary)[:255],
        duration_ms=duration_ms,
        trace_id=get_request_trace_id() or (task_id or uuid4().hex).replace("-", "")[:32],
    )
