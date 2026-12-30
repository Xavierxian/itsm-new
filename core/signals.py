from django.contrib.auth.models import Group, Permission
from django.contrib.auth.signals import user_logged_in, user_logged_out, user_login_failed
from django.db.models.signals import post_delete, post_save, pre_save, m2m_changed
from django.dispatch import receiver
from django.utils import timezone

from accounts.models import Role, SessionRecord, User
from assets.models import CloudProduct, CloudRenewal, Namespace, PhysicalHost, PurchaseDetail, QualificationManagement, VirtualMachine
from bsecp.models import AuthorizationRecord, AuthorizationScope, Module
from core.models import Notification, SystemSetting, EncryptedSecret
from cloudops.models import BastionHost
from monitoring.models import MonitoringTarget, ScheduledTaskRecord
from core.middleware import get_current_request, get_current_user
from core.security import redact_text
from logs.utils import (get_client_ip, log_login_attempt, log_operation, log_resource_change,
                        log_security_event, serialize_instance)
from mappings.models import DomainMapping, PortMapping

TRACKED_MODELS = (Notification, SystemSetting, MonitoringTarget, ScheduledTaskRecord, BastionHost,
                  User, Role, Group, PurchaseDetail, VirtualMachine, PhysicalHost, Namespace, CloudProduct, CloudRenewal,
                  QualificationManagement, PortMapping, DomainMapping, Module, AuthorizationRecord, AuthorizationScope)


def privilege_event(instance, field):
    actor = get_current_user()
    log_security_event("sensitive_action", "high", f"{instance._meta.label} #{instance.pk} 权限或安全配置变动：{field}",
                       request=get_current_request(), user=actor if getattr(actor, "is_authenticated", False) else None)


@receiver(pre_save)
def store_previous_snapshot(sender, instance, raw=False, update_fields=None, **kwargs):
    if raw or sender not in TRACKED_MODELS or update_fields == {"last_login"}:
        return
    previous = sender.objects.filter(pk=instance.pk).first() if instance.pk else None
    instance._audit_before = serialize_instance(previous) if previous else {}
    instance._audit_credentials = [
        name for name in (("value",) if sender is SystemSetting else ("password", "boot_password", "login_password"))
        if (update_fields is None or name in update_fields)
        and getattr(instance, name, None) != "[ENCRYPTED]"
        and getattr(previous, name, None) != getattr(instance, name, None)
        and (previous or getattr(instance, name, None))
    ]


@receiver(post_save)
def create_change_log(sender, instance, created, raw=False, update_fields=None, **kwargs):
    if raw or sender not in TRACKED_MODELS or update_fields == {"last_login"}:
        return
    before = getattr(instance, "_audit_before", {})
    after = serialize_instance(instance)
    if update_fields and not created:
        for field in sender._meta.fields:
            if field.name in before and {field.name, field.attname}.isdisjoint(update_fields):
                after[field.name] = before[field.name]
    changed = [key for key in after if created or before.get(key) != after[key]]
    for field in getattr(instance, "_audit_credentials", []):
        changed.append("secret_value" if sender is SystemSetting else field)
    if changed:
        log_resource_change(instance, "created" if created else "updated", before, after, changed)
        security = set(changed) & {"is_staff", "is_superuser", "is_active", "status", "data_scope", "password"}
        if sender is SystemSetting:
            privilege_event(instance, "系统参数")
        elif sender in (User, Role) and security and (
            not created or getattr(instance, "is_staff", False) or getattr(instance, "is_superuser", False)
        ):
            privilege_event(instance, ", ".join(sorted(security)))


@receiver(post_delete)
def create_delete_log(sender, instance, **kwargs):
    if sender not in TRACKED_MODELS:
        return
    instance._audit_pk = instance.pk
    before = serialize_instance(instance)
    log_resource_change(instance, "deleted", before, {}, list(before))
    if sender in (User, Role, Group, SystemSetting):
        privilege_event(instance, "删除")


RELATIONS = {field.remote_field.through: field for model in (User, Role, Group)
             for field in model._meta.local_many_to_many}


@receiver(m2m_changed)
def audit_grants(sender, instance, action, reverse, **kwargs):
    field = RELATIONS.get(sender)
    if not field:
        return
    name = field.remote_field.get_accessor_name() if reverse else field.name
    related = getattr(instance, name).all().order_by("pk")
    if related.model is Permission:
        related = related.select_related("content_type")
    values = [f"{item.pk} · {item.content_type.app_label}.{item.codename}" if isinstance(item, Permission)
              else f"{item.pk} · {item}" for item in related]
    if action.startswith("pre_"):
        instance._audit_relation = values
    elif instance._audit_relation != values:
        log_resource_change(instance, "updated", {name: instance._audit_relation}, {name: values}, [name])
        privilege_event(instance, f"{name} {action[5:]}")


@receiver(user_logged_in)
def record_login(request, user, **kwargs):
    if request is None or not hasattr(request, "trace_id"):
        return
    record = SessionRecord.objects.create(user=user, session_key=request.session.session_key or "",
        ip_address=get_client_ip(request), user_agent=redact_text(request.META.get("HTTP_USER_AGENT", ""))[:255])
    request.session["session_record_id"] = record.pk
    log_login_attempt(request, True, user=user)
    log_operation(user=user, module="accounts", action="login", request=request)


@receiver(user_logged_out)
def record_logout(request, user, **kwargs):
    if user is None or request is None or not hasattr(request, "trace_id"):
        return
    SessionRecord.objects.filter(pk=request.session.get("session_record_id"), user=user, logout_at=None).update(
        logout_at=timezone.now(), status=SessionRecord.SessionStatusChoices.LOGGED_OUT)
    log_operation(user=user, module="accounts", action="logout", request=request)


@receiver(user_login_failed)
def record_auth_failure(request, credentials, **kwargs):
    # The main login view already records lockout / rate-limit reasons.
    if request is None or not hasattr(request, "trace_id") or getattr(request.resolver_match, "view_name", "") == "accounts:login":
        return
    log_login_attempt(request, False, username=credentials.get("username", ""), failure_reason="身份验证失败")


@receiver(post_save, sender=EncryptedSecret)
@receiver(post_delete, sender=EncryptedSecret)
def record_secret_write(instance, raw=False, **kwargs):
    if raw:
        return
    from logs.utils import log_resource_change_by_type
    log_resource_change_by_type(instance.namespace, instance.object_id, "updated",
                                changed_fields=[instance.field_name])
