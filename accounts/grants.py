"""Permissions enforced by the console views. Shared checks appear only once."""
from django import forms
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.db.models import Q

from accounts.models import Role


ACTIONS = (("view", "查看"), ("add", "新增"), ("change", "编辑"), ("delete", "删除"))
CRUD = ("view", "add", "change", "delete")
READ = ("view",)
MODULES = (
    ("映射管理", "端口映射", "mappings.portmapping", CRUD),
    ("映射管理", "域名映射 / 域名扫描", "mappings.domainmapping", READ),
    ("网络管理", "ARP连接", "core.arpconnection", READ),
    ("网络管理", "上网管理", "core.internetaccess", READ),
    ("资产管理", "虚拟机", "assets.virtualmachine", CRUD),
    ("资产管理", "服务扫描（编辑可采集）", "assets.serviceinventoryjob", ("view", "change")),
    ("资产管理", "物理机", "assets.physicalhost", CRUD),
    ("资产管理", "云主机", "assets.cloudhost", READ),
    ("资产管理", "云主机续费询价", "assets.cloudhostprice", READ),
    ("资产管理", "虚拟机开关机", "assets.xenpower", ("change",)),
    ("资产管理", "命名空间", "assets.namespace", CRUD),
    ("资产管理", "资质管理", "assets.qualificationmanagement", CRUD),
    ("资产管理", "采购明细", "assets.purchasedetail", CRUD[1:]),
    ("BSECP", "Module 管理", "bsecp.module", CRUD[:3]),
    ("BSECP", "授权查询 / 授权详情", "bsecp.authorizationrecord", READ),
    ("行云管家", "堡垒机清单 / 免登录", "cloudops.bastionhost", ("view", "change", "delete")),
    ("运维监控", "主机资源 / K8S 资源", "monitoring.monitoringtarget", READ),
    ("运维监控", "定时任务", "monitoring.scheduledtaskrecord", READ),
    ("系统管理", "用户管理", "accounts.user", CRUD),
    ("系统管理", "角色管理", "accounts.role", CRUD[:3]),
    ("日志管理", "日志主页 / 操作审计", "logs.operationauditlog", READ),
    ("日志管理", "登录日志", "logs.loginlog", READ),
    ("日志管理", "应用日志", "logs.applogindex", READ),
    ("日志管理", "任务日志", "logs.taskexecutionlog", READ),
    ("日志管理", "资源变更", "logs.resourcechangelog", READ),
    ("日志管理", "安全事件", "logs.securityeventlog", READ),
)


def setup_grants(form, operator):
    target = form.instance
    can_manage = operator.is_superuser or (
        operator.pk != target.pk and not target.is_superuser and operator.has_perm("accounts.change_role")
    )
    submitted = "direct_permissions" in form.data or "grants_present" in form.data
    if not can_manage:
        if submitted:
            raise PermissionDenied
        return
    allowed = operator.get_all_permissions() if not operator.is_superuser else None
    criteria = Q(pk__in=[])
    for _, _, model, actions in MODULES:
        app, resource = model.split(".")
        codes = [f"{action}_{resource}" for action in actions
                 if allowed is None or f"{app}.{action}_{resource}" in allowed]
        criteria |= Q(content_type__app_label=app, content_type__model=resource, codename__in=codes)
    options = Permission.objects.filter(criteria).select_related("content_type")
    form.fields["direct_permissions"] = forms.ModelMultipleChoiceField(queryset=options, required=False)
    form.initial["direct_permissions"] = list(target.user_permissions.values_list("pk", flat=True))
    form.save_grants = submitted


def grant_rows(form):
    field = form["direct_permissions"]
    selected = {str(pk) for pk in field.value() or []}
    options = {(p.content_type.app_label, p.codename): p for p in field.field.queryset}
    group_ids = set(Permission.objects.filter(group__user=form.instance).values_list("pk", flat=True))
    role_ids = {}
    for role, permission in Role.objects.values_list("pk", "permissions"):
        role_ids.setdefault(permission, []).append(str(role))
    selected_roles = {str(pk) for pk in form["roles"].value() or []}
    rows = []
    for group, label, model, actions in MODULES:
        app, resource = model.split(".")
        cells = []
        for action, title in ACTIONS:
            perm = options.get((app, f"{action}_{resource}"))
            if not perm or action not in actions:
                cells.append(None)
                continue
            roles = role_ids.get(perm.pk, [])
            fixed = "超级管理员" if form.instance.is_superuser else "用户组" if perm.pk in group_ids else ""
            cells.append({"id": perm.pk, "title": title, "checked": str(perm.pk) in selected,
                          "roles": ",".join(roles), "fixed": fixed,
                          "source": fixed or ("角色继承" if selected_roles.intersection(roles) else "")})
        if any(cells):
            rows.append({"group": group, "label": label, "cells": cells})
    return rows


def apply_grants(form):
    if not getattr(form, "save_grants", False):
        return
    # Preserve grants outside this operator's matrix, including custom permissions.
    direct = form.instance.user_permissions
    editable = form.fields["direct_permissions"].queryset
    current = set(direct.filter(pk__in=editable).values_list("pk", flat=True))
    desired = {p.pk for p in form.cleaned_data["direct_permissions"]}
    if current - desired:
        direct.remove(*(current - desired))
    if desired - current:
        direct.add(*(desired - current))
