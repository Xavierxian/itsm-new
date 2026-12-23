import json
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from functools import cached_property
from ipaddress import IPv4Address

from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q
from django.core.cache import cache
from django.db.models.functions import Trim
from django.http import HttpResponse, JsonResponse
from django.template.loader import render_to_string
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse, reverse_lazy
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views import View
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_POST
from django.views.generic import TemplateView

from assets.domain_scanner import (
    build_csv,
)
from assets.domain_scan_jobs import (
    JOB_STATUS_DONE,
    create_job,
    ensure_job_running,
    job_backend_label,
    job_progress_percent,
    job_results,
    job_summary,
    latest_job,
    read_job,
)
from assets.forms import (
    NamespaceForm,
    PhysicalHostForm,
    PurchaseDetailFormSet,
    PurchaseDetailManageForm,
    QualificationManagementForm,
    VirtualMachineForm,
)
from assets.models import Namespace, PhysicalHost, PurchaseDetail, QualificationManagement, VirtualMachine
from core.secret_store import MASKED_SECRET_PLACEHOLDER
from core.views import ManagedCreateView, ManagedUpdateView, SearchableListView
from logs.utils import log_operation
from mappings.models import DNSRecord, PortMapping


DOMAIN_SCAN_LIMIT_WARNING_THRESHOLD = 500


def _normalize_cost_amount_for_parent(value):
    if value is None:
        return None
    try:
        decimal_value = Decimal(value)
    except (InvalidOperation, TypeError, ValueError):
        text_value = str(value).strip()
        return text_value or None

    text_value = format(decimal_value, "f")
    if "." in text_value:
        text_value = text_value.rstrip("0").rstrip(".")
    return text_value or "0"


def sync_qualification_snapshot_from_latest_detail(qualification):
    latest_detail = (
        PurchaseDetail.objects.filter(parent_id=qualification.pk)
        .order_by("-create_time", "-id")
        .first()
    )
    if not latest_detail:
        return

    qualification.cost = _normalize_cost_amount_for_parent(latest_detail.cost_amount)
    qualification.expire_date = latest_detail.expire_date.date() if latest_detail.expire_date else None
    qualification.last_update_time = timezone.now()
    qualification.save(update_fields=["cost", "expire_date", "last_update_time"])


class VirtualMachineListView(SearchableListView):
    template_name = "assets/vm_list.html"
    model = VirtualMachine
    permission_required = "assets.view_virtualmachine"
    page_title = "虚拟机资产"
    page_description = "以卡片方式展示 assets 表中的虚拟机资产信息。"
    search_fields = ["host_ip", "vm_ip", "os_name", "os_version", "login_name", "applicant", "department", "purpose", "environment", "in_use"]
    columns = [
        ("主机IP", "host_ip"),
        ("虚拟机IP", "vm_ip"),
        ("系统", "os_summary"),
        ("登录", "login_name"),
        ("端口", "remote_port"),
        ("规格", "spec_summary"),
        ("归属", "owner_summary"),
        ("用途", "purpose"),
        ("环境", "environment"),
        ("周期", "period_summary"),
        ("状态", "in_use_label"),
    ]
    create_url_name = "assets:vm-create"
    edit_url_name = "assets:vm-edit"
    panel_css_class = "list-panel-v4-assetsvm"
    color_result_field = "in_use_label"
    result_success_values = ("在用",)
    result_failure_values = ("停用",)

    def _base_queryset(self):
        return super().get_queryset()

    @staticmethod
    def _mapped_machines(queryset):
        mapped_ips = PortMapping.objects.exclude(private_ip="").order_by().values("private_ip")
        return queryset.alias(guest_ip=Trim("vm_ip")).filter(guest_ip__in=mapped_ips)

    def get_search_filter(self, query):
        term = query.casefold()
        if term in {"开机", "运行", "running", "on"}:
            wanted = "开机"
        elif term in {"关机", "停止", "已停止", "stopped", "halted", "off"}:
            wanted = "关机"
        else:
            return super().get_search_filter(query)
        return Q(pk__in=[pk for pk, state in self._guest_states.items()
                         if self._power_label(state) == wanted])

    def get_queryset(self):
        queryset = self._base_queryset()
        if self.request.GET.get("mapped") == "1":
            return self._mapped_machines(queryset)
        os_filter = self.request.GET.get("os", "").strip()
        if os_filter == "__empty__":
            queryset = queryset.filter(Q(os_name__isnull=True) | Q(os_name__exact=""))
        elif os_filter:
            queryset = queryset.filter(os_name__iexact=os_filter)
        sync_filter = self.request.GET.get("sync", "").strip().lower()
        if sync_filter in {"normal", "missing"}:
            queryset = queryset.filter(pk__in=self._sync_status_ids(queryset, sync_filter))
        return queryset

    @staticmethod
    def _power_label(state):
        return "开机" if state == "running" else "关机" if state else ""

    @cached_property
    def _guest_states(self):
        """Use the same one-to-one matching rules as the collector."""
        from assets.inventory.xen import xen_key
        from assets.inventory.vm_sync import match_guests
        machines = {}
        for asset in self.model.objects.select_related("xenguestlink").only(
            "pk", "host_ip", "vm_ip", "xenguestlink"
        ):
            machines.setdefault((asset.host_ip or "").strip(), []).append(asset)
        hosts = {
            ip.strip(): xen_key(pk)
            for pk, ip in PhysicalHost.objects.filter(
                purpose=PhysicalHost.XEN_PURPOSE, server_ip__in=list(machines)
            ).values_list("pk", "server_ip") if ip
        }
        snapshots = cache.get_many(list(hosts.values()))
        result = {}
        self.pending_assets = set()
        for host, key in hosts.items():
            guests = (snapshots.get(key) or {}).get("guests")
            if guests is None:
                self.pending_assets.update(asset.pk for asset in machines[host])
                continue
            for index, asset in match_guests(machines[host], guests).items():
                result[asset.pk] = guests[index].get("power_state", "")
        return result

    def _sync_status_ids(self, queryset, wanted):
        states = self._guest_states
        return [pk for pk in queryset.values_list("pk", flat=True)
                if pk not in self.pending_assets and (pk in states) == (wanted == "normal")]

    def _attach_mappings(self, machines, *, interface=None):
        can_view = self.request.user.has_perm("mappings.view_portmapping")
        ips = {(vm.vm_ip or "").strip() for vm in machines}
        ips.discard("")
        records = PortMapping.objects.filter(private_ip__in=ips)
        if interface:
            records = records.filter(interface=interface)
        if can_view:
            records = records.values("private_ip", "private_port", "public_ip", "public_port", "protocol", "interface")
        else:
            records = records.order_by().values("private_ip").distinct()
        by_ip = {}
        for record in records:
            by_ip.setdefault(record["private_ip"], []).append(record)
        for vm in machines:
            matches = by_ip.get((vm.vm_ip or "").strip(), [])
            vm.has_external_mapping = bool(matches)
            vm.external_mappings = matches if can_view else []

    def get(self, request, *args, **kwargs):
        if request.GET.get("export") != "xlsx":
            return super().get(request, *args, **kwargs)
        from assets.vm_export import EXPORT_INTERFACE, VM_FIELDS, export_workbook

        request._audit_action = "export"
        machines = list(self.get_queryset().only(*VM_FIELDS))
        self._attach_mappings(machines, interface=EXPORT_INTERFACE)
        request._audit_target = {"asset_count": len(machines), "interface": EXPORT_INTERFACE}
        return export_workbook(machines, request.user.has_perm("mappings.view_portmapping"))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        self._attach_mappings(context["object_list"])
        from django.db.models import prefetch_related_objects
        prefetch_related_objects(context["object_list"], "xenguestlink")
        for vm in context["object_list"]:
            vm.resource_sync_status = "normal" if vm.pk in self._guest_states else "missing"
            if vm.pk in self.pending_assets:
                vm.resource_sync_status = "pending"
            vm.synced_power_state = self._guest_states.get(vm.pk, "")
            vm.synced_power_label = self._power_label(vm.synced_power_state)
            vm.synced_power_tone = "success" if vm.synced_power_state == "running" else "danger" if vm.synced_power_state else "neutral"
        base_queryset = self._base_queryset()
        total_count = base_queryset.count()
        mapped_only = self.request.GET.get("mapped") == "1"
        active_os_filter = "" if mapped_only else self.request.GET.get("os", "").strip().casefold()

        os_counter = {}
        os_label_map = {}
        preferred_labels = {
            "windows": "Windows",
            "centos": "CentOS",
            "ubuntu": "Ubuntu",
            "xenserver": "XenServer",
        }
        for os_name in base_queryset.values_list("os_name", flat=True):
            raw_label = " ".join(((os_name or "").strip()).split()) or "未填写"
            normalized_key = raw_label.casefold()
            os_counter[normalized_key] = os_counter.get(normalized_key, 0) + 1
            if normalized_key not in os_label_map:
                os_label_map[normalized_key] = preferred_labels.get(normalized_key, raw_label)

        sorted_os_stats = sorted(
            ((key, os_label_map[key], count) for key, count in os_counter.items()),
            key=lambda item: (-item[2], item[1].casefold()),
        )
        accent_cycle = ["is-primary", "is-success", "is-warning", "is-info"]
        os_icon_map = {
            "windows": "os-windows",
            "centos": "os-penguin",
            "ubuntu": "os-ubuntu",
            "xenserver": "network",
        }
        missing_count = len(self._sync_status_ids(base_queryset, "missing"))
        active_sync_filter = self.request.GET.get("sync", "").strip().lower()
        context["summary_cards"] = [
            {
                "value": total_count,
                "label": "Total",
                "accent_class": "is-primary",
                "icon": "stack",
                "filter_url": self.build_list_url(os="", mapped="", sync=""),
                "is_active": not active_os_filter and not mapped_only and not active_sync_filter,
            },
            {
                "value": missing_count,
                "label": "异常待确认",
                "accent_class": "is-warning",
                "icon": "warning",
                "filter_url": self.build_list_url(os="", mapped="", sync="missing"),
                "is_active": active_sync_filter == "missing",
            },
            {
                "value": self._mapped_machines(base_queryset).count(),
                "label": "有外网映射",
                "accent_class": "is-info",
                "icon": "globe",
                "filter_url": self.build_list_url(os="", mapped="1", sync=""),
                "is_active": mapped_only and not active_sync_filter,
            },
        ] + [
            {
                "value": count,
                "label": os_label,
                "accent_class": accent_cycle[(index + 1) % len(accent_cycle)],
                "icon": os_icon_map.get(os_key, "network"),
                "filter_url": self.build_list_url(mapped="", os="__empty__" if os_label == "未填写" else os_label, sync=""),
                "is_active": (active_os_filter == "__empty__" if os_label == "未填写" else active_os_filter == os_label.casefold()),
            }
            for index, (os_key, os_label, count) in enumerate(sorted_os_stats)
        ]
        return context


class VirtualMachineCreateView(ManagedCreateView):
    model = VirtualMachine
    form_class = VirtualMachineForm
    permission_required = "assets.add_virtualmachine"
    page_title = "新增虚拟机资产"
    success_url = reverse_lazy("assets:vm-list")


class VirtualMachineUpdateView(ManagedUpdateView):
    model = VirtualMachine
    form_class = VirtualMachineForm
    permission_required = "assets.change_virtualmachine"
    page_title = "编辑虚拟机资产"
    success_url = reverse_lazy("assets:vm-list")

    def get_success_url(self):
        next_url = self.request.POST.get("next") or self.request.GET.get("next") or self.request.META.get("HTTP_REFERER")
        if next_url and url_has_allowed_host_and_scheme(next_url, {self.request.get_host()}, require_https=self.request.is_secure()):
            if next_url.startswith("http://") or next_url.startswith("https://"):
                from urllib.parse import urlsplit
                next_url = urlsplit(next_url).path + (("?" + urlsplit(next_url).query) if urlsplit(next_url).query else "")
            return next_url
        return super().get_success_url()

    def post(self, request, *args, **kwargs):
        if request.POST.get("_action") == "delete":
            return self._delete_asset(request)
        return super().post(request, *args, **kwargs)

    def _delete_asset(self, request):
        if not request.user.has_perm("assets.delete_virtualmachine"):
            raise PermissionDenied

        target = self.get_object()
        try:
            target.delete()
        except Exception:
            log_operation(
                user=request.user,
                module=self.model._meta.app_label,
                action="delete",
                target=target,
                request=request,
                result="failed",
            )
            raise

        log_operation(
            user=request.user,
            module=self.model._meta.app_label,
            action="delete",
            target=target,
            request=request,
            result="success",
        )
        messages.success(request, "虚拟机资产已删除。")
        return redirect(self.get_success_url())

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["show_delete_button"] = False
        context["next_url"] = self.request.GET.get("next", "")
        return context


class PhysicalHostListView(SearchableListView):
    template_name = "assets/host_list.html"
    model = PhysicalHost
    permission_required = "assets.view_physicalhost"
    page_title = "物理机"
    page_description = "展示 xenserver 表中的物理机资产信息。"
    search_fields = [
        "server_ip",
        "model_name",
        "purchase_channel",
        "department",
        "purpose",
    ]
    columns = [
        ("服务器IP", "server_ip"),
        ("型号", "model_name"),
        ("购买途径", "purchase_channel"),
        ("购买日期", "purchase_date"),
        ("端口", "port"),
        ("内存", "memory"),
        ("磁盘", "disk"),
        ("部门", "department"),
        ("用途", "purpose"),
    ]
    create_url_name = "assets:host-create"
    edit_url_name = "assets:host-edit"

    @cached_property
    def _host_guests(self):
        from assets.inventory.xen import xen_key

        keys = {pk: xen_key(pk) for pk in PhysicalHost.objects.filter(
            purpose=PhysicalHost.XEN_PURPOSE
        ).values_list("pk", flat=True)}
        snapshots = cache.get_many(keys.values())
        return {pk: (snapshots.get(key) or {}).get("guests") for pk, key in keys.items()}

    @cached_property
    def _guest_matches(self):
        query = self.request.GET.get("q", "").strip()
        if "." not in query or not query.replace(".", "").isdigit():
            return {}
        try:
            IPv4Address(query)
            exact = True
        except ValueError:
            exact = False
        matches = {}
        for pk, guests in self._host_guests.items():
            ips = {ip for guest in guests or [] for ip in guest.get("ips", [])
                   if (ip == query if exact else query in ip)}
            if ips:
                matches[pk] = sorted(ips)
        return matches

    def get_search_filter(self, query):
        filters = super().get_search_filter(query)
        if self._guest_matches:
            if any(query in ips for ips in self._guest_matches.values()):
                return Q(pk__in=list(self._guest_matches)) | Q(server_ip=query)
            filters |= Q(pk__in=list(self._guest_matches))
        return filters

    def _base_queryset(self):
        return super().get_queryset()

    def get_queryset(self):
        queryset = self._base_queryset()
        channel_filter = self.request.GET.get("channel", "").strip()
        if channel_filter == "__empty__":
            queryset = queryset.filter(Q(purchase_channel__isnull=True) | Q(purchase_channel__exact=""))
        elif channel_filter:
            queryset = queryset.filter(purchase_channel__iexact=channel_filter)
        purpose_filter = self.request.GET.get("purpose", "").strip()
        if purpose_filter:
            queryset = queryset.filter(purpose__iexact=purpose_filter)
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        active_channel_filter = (self.request.GET.get("channel", "").strip()).casefold()
        active_purpose_filter = self.request.GET.get("purpose", "").strip().casefold()
        from assets.inventory.xen import xen_key
        # Each host snapshot already groups network interfaces by VM UUID.
        guest_lists = [guests for guests in self._host_guests.values() if isinstance(guests, list)]
        missing_hosts = len(self._host_guests) - len(guest_lists)
        base_queryset = self._base_queryset()
        total_count = base_queryset.count()
        channel_rows = (
            base_queryset.values("purchase_channel")
            .annotate(total=Count("id"))
            .order_by("-total", "purchase_channel")
        )
        accent_cycle = ["is-primary", "is-success", "is-warning", "is-info"]
        icon_cycle = ["network", "success", "warning", "stack"]
        context["summary_cards"] = [
            {
                "value": total_count,
                "label": "Total",
                "accent_class": "is-primary",
                "icon": "network",
                "filter_url": self.build_list_url(channel=""),
                "is_active": not active_channel_filter and not active_purpose_filter,
            }
        ] + [{
            "value": base_queryset.filter(purpose=PhysicalHost.XEN_PURPOSE).count(),
            "label": "虚拟化主机",
            "accent_class": "is-success",
            "icon": "stack",
            "filter_url": self.build_list_url(purpose=PhysicalHost.XEN_PURPOSE),
            "is_active": active_purpose_filter == PhysicalHost.XEN_PURPOSE.casefold(),
        }, {
            "value": sum(map(len, guest_lists)) if guest_lists or not self._host_guests else "—",
            "label": "虚拟机总数" if not missing_hosts else f"虚拟机总数（{missing_hosts} 台主机待采集）",
            "accent_class": "is-info",
            "icon": "network",
        }] + [
            {
                "value": row["total"],
                "label": (row["purchase_channel"] or "未填写"),
                "accent_class": accent_cycle[(index + 1) % len(accent_cycle)],
                "icon": icon_cycle[(index + 1) % len(icon_cycle)],
                "filter_url": self.build_list_url(channel="__empty__" if not row["purchase_channel"] else row["purchase_channel"]),
                "is_active": (
                    active_channel_filter == "__empty__"
                    if not row["purchase_channel"]
                    else active_channel_filter == row["purchase_channel"].casefold()
                ),
            }
            for index, row in enumerate(channel_rows)
        ]
        for host in context.get("object_list", []):
            host.matched_guest_ips = self._guest_matches.get(host.pk, [])
            host.resource_refresh_status = {} if host.collection_disabled else (cache.get(xen_key(host.pk) + ":resource") or {})
            if not host.disk and host.resource_refresh_status.get("state") == "success":
                host.resource_refresh_status = {"state": "unmeasured"}
            try:
                host.memory_remaining_low = float(host.memory_remaining) < 20
            except (TypeError, ValueError):
                host.memory_remaining_low = False
            try:
                host.disk_remaining_low = float(host.disk_remaining) < 200
            except (TypeError, ValueError):
                host.disk_remaining_low = False
        return context


@login_required
@permission_required(("assets.view_physicalhost", "assets.change_physicalhost"), raise_exception=True)
@require_POST
@never_cache
@sensitive_variables("password")
def copy_host_password(request, pk):
    host = get_object_or_404(PhysicalHost, pk=pk)
    password = host.login_password_plaintext
    if not password and host.login_password and not host.login_password.startswith("enc:"):
        # Older records can still have a password in the original column.
        password = host.login_password
    available = bool(password and password.strip() and password.strip() != MASKED_SECRET_PLACEHOLDER)
    log_operation(user=request.user, module="assets", action="copy_host_password",
                  target=host, request=request, result="success" if available else "failed")
    if not available:
        return JsonResponse({"error": "密码不可用，请检查密码配置。"}, status=409)
    return JsonResponse({"password": password})


class PhysicalHostCreateView(ManagedCreateView):
    model = PhysicalHost
    form_class = PhysicalHostForm
    permission_required = "assets.add_physicalhost"
    page_title = "新增物理机"
    success_url = reverse_lazy("assets:host-list")


class PhysicalHostUpdateView(ManagedUpdateView):
    model = PhysicalHost
    form_class = PhysicalHostForm
    permission_required = "assets.change_physicalhost"
    page_title = "编辑物理机"
    success_url = reverse_lazy("assets:host-list")

    def get_success_url(self):
        next_url = self.request.POST.get("next") or self.request.GET.get("next") or self.request.META.get("HTTP_REFERER")
        if next_url and url_has_allowed_host_and_scheme(next_url, {self.request.get_host()}, require_https=self.request.is_secure()):
            if next_url.startswith("http://") or next_url.startswith("https://"):
                from urllib.parse import urlsplit
                next_url = urlsplit(next_url).path + (("?" + urlsplit(next_url).query) if urlsplit(next_url).query else "")
            return next_url
        return super().get_success_url()

    def post(self, request, *args, **kwargs):
        if request.POST.get("_action") == "delete":
            return self._delete_host(request)
        return super().post(request, *args, **kwargs)

    def _delete_host(self, request):
        if not request.user.has_perm("assets.delete_physicalhost"):
            raise PermissionDenied

        target = self.get_object()
        try:
            target.delete()
        except Exception:
            log_operation(
                user=request.user,
                module=self.model._meta.app_label,
                action="delete",
                target=target,
                request=request,
                result="failed",
            )
            raise

        log_operation(
            user=request.user,
            module=self.model._meta.app_label,
            action="delete",
            target=target,
            request=request,
            result="success",
        )
        messages.success(request, "物理机记录已删除。")
        return redirect(self.get_success_url())

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["show_delete_button"] = False
        context["next_url"] = self.request.GET.get("next", "")
        return context


class NamespaceListView(SearchableListView):
    model = Namespace
    permission_required = "assets.view_namespace"
    page_title = "NameSpace"
    page_description = "展示 bseip 表中的命名空间信息。"
    search_fields = [
        "namespace_name",
        "space_owner",
        "request_department",
        "space_contact",
        "service_engineer",
        "purpose",
        "disabled",
    ]
    columns = [
        ("命名空间", "namespace_name"),
        ("空间归属", "space_owner"),
        ("申请部门", "request_department"),
        ("空间对接人", "space_contact"),
        ("服务工程师", "service_engineer"),
        ("开通日期", "open_date"),
        ("到期日期", "expiry_date"),
        ("用途", "purpose"),
        ("是否停用", "disabled_label"),
    ]
    create_url_name = "assets:namespace-create"
    edit_url_name = "assets:namespace-edit"
    panel_css_class = "list-panel-v4-namespace"
    color_result_field = "disabled_label"
    result_success_values = ("启用",)
    result_failure_values = ("停用",)


class NamespaceCreateView(ManagedCreateView):
    model = Namespace
    form_class = NamespaceForm
    permission_required = "assets.add_namespace"
    page_title = "新增 NameSpace"
    success_url = reverse_lazy("assets:namespace-list")


class NamespaceUpdateView(ManagedUpdateView):
    model = Namespace
    form_class = NamespaceForm
    permission_required = "assets.change_namespace"
    page_title = "编辑 NameSpace"
    success_url = reverse_lazy("assets:namespace-list")

    def post(self, request, *args, **kwargs):
        if request.POST.get("_action") == "delete":
            return self._delete_namespace(request)
        return super().post(request, *args, **kwargs)

    def _delete_namespace(self, request):
        if not request.user.has_perm("assets.delete_namespace"):
            raise PermissionDenied

        target = self.get_object()
        try:
            target.delete()
        except Exception:
            log_operation(
                user=request.user,
                module=self.model._meta.app_label,
                action="delete",
                target=target,
                request=request,
                result="failed",
            )
            raise

        log_operation(
            user=request.user,
            module=self.model._meta.app_label,
            action="delete",
            target=target,
            request=request,
            result="success",
        )
        messages.success(request, "NameSpace 记录已删除。")
        return redirect(self.get_success_url())

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["show_delete_button"] = self.request.user.has_perm("assets.delete_namespace")
        context["delete_label"] = "删除"
        context["delete_confirm_text"] = "确认删除这条 NameSpace 记录吗？"
        return context


class DomainScanReportView(LoginRequiredMixin, PermissionRequiredMixin, TemplateView):
    template_name = "assets/domain_scan_report.html"
    permission_required = "mappings.view_domainmapping"
    page_title = "域名扫描"
    page_description = "自动扫描映射管理中的全部域名记录。"
    paginate_by = 10
    paginate_by_options = [10, 20, 50]
    risk_filter_map = {
        "ok": "OK",
        "warn": "WARN",
        "error": "ERROR",
    }
    cn_second_level_suffixes = {
        "ac.cn",
        "com.cn",
        "edu.cn",
        "gov.cn",
        "mil.cn",
        "net.cn",
        "org.cn",
    }

    def _current_per_page(self):
        per_page_raw = self.request.GET.get("per_page", "").strip()
        if not per_page_raw:
            return self.paginate_by
        try:
            per_page = int(per_page_raw)
        except ValueError:
            return self.paginate_by
        if per_page in self.paginate_by_options:
            return per_page
        return self.paginate_by

    def _paginate_results(self, results):
        paginator = Paginator(results, self._current_per_page())
        page_obj = paginator.get_page(self.request.GET.get("page"))
        return paginator, page_obj

    @classmethod
    def _root_domain(cls, domain):
        labels = [part for part in (domain or "").strip().strip(".").lower().split(".") if part]
        if len(labels) < 2:
            return ".".join(labels)
        suffix = ".".join(labels[-2:])
        if suffix in cls.cn_second_level_suffixes and len(labels) >= 3:
            return ".".join(labels[-3:])
        return ".".join(labels[-2:])

    def _root_domain_options(self, results):
        roots = sorted({self._root_domain(item.domain) for item in results if self._root_domain(item.domain)})
        return roots

    def _filter_results(self, results):
        query = self.request.GET.get("q", "").strip().lower()
        risk = self.request.GET.get("risk", "").strip().lower()
        days = self.request.GET.get("days", "").strip().lower()
        root_domain = self.request.GET.get("root_domain", "").strip().lower()
        filtered = list(results)
        if root_domain:
            filtered = [item for item in filtered if self._root_domain(item.domain) == root_domain]
        if risk in self.risk_filter_map:
            risk_level = self.risk_filter_map[risk]
            filtered = [item for item in filtered if item.risk_level == risk_level]
        if days == "dns_failed":
            filtered = [item for item in filtered if not item.dns_ok]
        if query:
            filtered = [
                item
                for item in filtered
                if query in (item.domain or "").lower() or query in (item.ip_list or "").lower()
            ]
        return filtered

    def _sort_results(self, results):
        sort = self.request.GET.get("sort", "").strip().lower()
        if sort not in {"days_asc", "days_desc"}:
            return list(results)
        reverse = sort == "days_desc"
        return sorted(
            results,
            key=lambda item: item.ssl_days_left if item.cert_period_ok else 999999,
            reverse=reverse,
        )

    def _build_list_url(self, **query_updates):
        params = self.request.GET.copy()
        params.pop("page", None)
        for key, value in query_updates.items():
            if value in (None, ""):
                params.pop(key, None)
            else:
                params[key] = str(value)
        query = params.urlencode()
        return f"{self.request.path}?{query}" if query else self.request.path

    def _domain_queryset(self):
        return DNSRecord.objects.exclude(domain_name__isnull=True).exclude(domain_name__exact="")

    def _domain_assets(self):
        assets = []
        for record in self._domain_queryset().iterator(chunk_size=1000):
            domain = (record.fqdn or "").strip().strip(".")
            if not domain or domain == "-":
                continue
            assets.append(
                {
                    "id": record.id,
                    "domain": domain,
                    "remark": (record.comment or "").strip(),
                    "service_type": "",
                }
            )
        return assets

    def _scan_context(self):
        job = create_job(self._domain_assets())
        return job

    def _csv_response(self, results):
        filename = f"domain_scan_report_{timezone.localtime().strftime('%Y%m%d_%H%M%S')}.csv"
        response = HttpResponse("\ufeff" + build_csv(results), content_type="text/csv; charset=utf-8-sig")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        job_id = self.request.GET.get("job", "").strip()
        job = read_job(job_id) if job_id else latest_job()
        job = ensure_job_running(job)
        current_scope_count = self._domain_queryset().count()
        if job and job.get("status") in {"done", "failed"} and int(job.get("total") or 0) != current_scope_count:
            job = None
        results = job_results(job)
        filtered_results = self._filter_results(results)
        sorted_results = self._sort_results(filtered_results)
        paginator, page_obj = self._paginate_results(sorted_results)
        search_params = self.request.GET.copy()
        search_params.pop("q", None)
        search_params.pop("root_domain", None)
        search_params.pop("page", None)
        per_page_params = self.request.GET.copy()
        per_page_params.pop("per_page", None)
        per_page_params.pop("page", None)
        pagination_params = self.request.GET.copy()
        pagination_params.pop("page", None)
        active_risk = self.request.GET.get("risk", "").strip().lower()
        if active_risk not in self.risk_filter_map:
            active_risk = ""
        active_days = self.request.GET.get("days", "").strip().lower()
        if active_days != "dns_failed":
            active_days = ""
        active_sort = self.request.GET.get("sort", "").strip().lower()
        if active_sort not in {"days_asc", "days_desc"}:
            active_sort = ""
        root_domain_options = self._root_domain_options(results)
        active_root_domain = self.request.GET.get("root_domain", "").strip().lower()
        if active_root_domain not in root_domain_options:
            active_root_domain = ""
        scope_count = int(job.get("total") or 0) if job else current_scope_count
        context.update(
            {
                "page_title": self.page_title,
                "page_description": self.page_description,
                "results": list(page_obj.object_list),
                "scan_scope_count": scope_count,
                "summary": job_summary(job) if job else {"total": scope_count, "ok": 0, "warn": 0, "error": 0, "dns_error": 0, "ssl_warning": 0},
                "report_time": job.get("finished_at") or job.get("started_at") or job.get("created_at") if job else "",
                "has_scanned": bool(job),
                "scan_job": job,
                "scan_progress": job_progress_percent(job),
                "scan_is_running": bool(job and job.get("status") in {"pending", "running"}),
                "scan_is_done": bool(job and job.get("status") == JOB_STATUS_DONE),
                "scan_backend_label": job_backend_label(),
                "scan_limit_warning_threshold": DOMAIN_SCAN_LIMIT_WARNING_THRESHOLD,
                "query": self.request.GET.get("q", "").strip(),
                "active_risk": active_risk,
                "active_days": active_days,
                "active_sort": active_sort,
                "active_root_domain": active_root_domain,
                "root_domain_options": root_domain_options,
                "days_sort_url": self._build_list_url(sort="days_desc" if active_sort == "days_asc" else "days_asc"),
                "search_hidden_pairs": [(key, value) for key, values in search_params.lists() for value in values],
                "risk_filter_urls": {
                    "all": self._build_list_url(risk="", days=""),
                    "ok": self._build_list_url(risk="ok", days=""),
                    "warn": self._build_list_url(risk="warn", days=""),
                    "error": self._build_list_url(risk="error", days=""),
                    "dns_error": self._build_list_url(risk="", days="dns_failed"),
                },
                "paginator": paginator,
                "page_obj": page_obj,
                "is_paginated": page_obj.has_other_pages(),
                "paginate_by_options": self.paginate_by_options,
                "current_per_page": self._current_per_page(),
                "per_page_hidden_pairs": [(key, value) for key, values in per_page_params.lists() for value in values],
                "pagination_query": pagination_params.urlencode(),
            }
        )
        return context

    def get(self, request, *args, **kwargs):
        if request.GET.get("scan") != "1":
            return super().get(request, *args, **kwargs)
        job = self._scan_context()
        return redirect(f"{request.path}?job={job['id']}")

    def post(self, request, *args, **kwargs):
        if request.POST.get("format") == "csv":
            request._audit_action = "export"
            job_id = request.POST.get("job_id", "").strip()
            job = read_job(job_id) if job_id else latest_job()
            return self._csv_response(job_results(job))
        job = self._scan_context()
        return redirect(f"{request.path}?job={job['id']}")


class DomainScanProgressApiView(LoginRequiredMixin, PermissionRequiredMixin, View):
    permission_required = "mappings.view_domainmapping"
    paginate_by = 10
    paginate_by_options = [10, 20, 50]
    risk_filter_map = DomainScanReportView.risk_filter_map
    _root_domain = DomainScanReportView._root_domain

    def _current_per_page(self, request):
        per_page_raw = request.GET.get("per_page", "").strip()
        if not per_page_raw:
            return self.paginate_by
        try:
            per_page = int(per_page_raw)
        except ValueError:
            return self.paginate_by
        if per_page in self.paginate_by_options:
            return per_page
        return self.paginate_by

    def _filter_results(self, request, results):
        query = request.GET.get("q", "").strip().lower()
        risk = request.GET.get("risk", "").strip().lower()
        days = request.GET.get("days", "").strip().lower()
        root_domain = request.GET.get("root_domain", "").strip().lower()
        filtered = list(results)
        if root_domain:
            filtered = [item for item in filtered if self._root_domain(item.domain) == root_domain]
        if risk in self.risk_filter_map:
            risk_level = self.risk_filter_map[risk]
            filtered = [item for item in filtered if item.risk_level == risk_level]
        if days == "dns_failed":
            filtered = [item for item in filtered if not item.dns_ok]
        if query:
            filtered = [
                item
                for item in filtered
                if query in (item.domain or "").lower() or query in (item.ip_list or "").lower()
            ]
        return filtered

    def _sort_results(self, request, results):
        sort = request.GET.get("sort", "").strip().lower()
        if sort not in {"days_asc", "days_desc"}:
            return list(results)
        reverse = sort == "days_desc"
        return sorted(
            results,
            key=lambda item: item.ssl_days_left if item.cert_period_ok else 999999,
            reverse=reverse,
        )

    def get(self, request, *args, **kwargs):
        job_id = request.GET.get("job", "").strip()
        job = read_job(job_id) if job_id else latest_job()
        job = ensure_job_running(job)
        results = job_results(job)
        filtered_results = self._filter_results(request, results)
        sorted_results = self._sort_results(request, filtered_results)
        page_obj = Paginator(sorted_results, self._current_per_page(request)).get_page(request.GET.get("page"))
        summary = job_summary(job)
        client_completed = request.GET.get("completed", "").strip()
        completed = int(job.get("completed") or 0) if job else 0
        rows_html = ""
        if client_completed != str(completed) or not (job and job.get("status") in {"pending", "running"}):
            rows_html = render_to_string(
                "assets/partials/domain_scan_rows.html",
                {"results": list(page_obj.object_list)},
                request=request,
            )
        payload = {
            "exists": bool(job),
            "job_id": job.get("id") if job else "",
            "status": job.get("status") if job else "",
            "message": job.get("message") if job else "暂无扫描任务",
            "completed": completed,
            "total": int(job.get("total") or 0) if job else 0,
            "progress": job_progress_percent(job),
            "report_time": job.get("finished_at") or job.get("started_at") or job.get("created_at") if job else "",
            "is_running": bool(job and job.get("status") in {"pending", "running"}),
            "summary": summary,
            "rows_html": rows_html,
        }
        return JsonResponse(payload)


class QualificationManagementListView(SearchableListView):
    template_name = "assets/qualification_list.html"
    model = QualificationManagement
    permission_required = "assets.view_qualificationmanagement"
    page_title = "资质管理"
    page_description = "展示资质信息以及关联采购/修改记录数量。"
    search_fields = [
        "qualification_category",
        "belong_entity",
        "belong_department",
        "qualification_name",
        "manager",
        "usage",
        "cost",
        "account",
        "status",
        "remark",
        "supplier_name",
    ]
    columns = [
        ("资质类别", "qualification_category"),
        ("资质名称", "qualification_name"),
        ("归属主体", "belong_entity"),
        ("归属部门", "belong_department"),
        ("管理员", "manager"),
        ("状态", "status_label"),
        ("到期日", "expire_date"),
        ("费用", "cost"),
        ("供应商", "supplier_name"),
        ("修改记录数", "purchase_detail_count"),
        ("最新修改日期", "last_update_time"),
    ]
    create_url_name = "assets:qualification-create"
    edit_url_name = "assets:qualification-edit"
    show_actions = True
    panel_css_class = "list-panel-v4-qualification"
    color_result_field = "status_label"
    result_success_values = ("启用", "正常", "在用", "有效", "生效")
    result_failure_values = ("停用", "失效", "过期")

    def _base_queryset(self):
        return super().get_queryset().annotate(purchase_detail_count=Count("purchase_details"))

    def get_rows(self, object_list):
        rows = super().get_rows(object_list)
        today = timezone.localdate()
        for row in rows:
            row["fields"] = {cell["accessor"]: cell for cell in row["cells"]}
            expiry = row["fields"]["expire_date"]
            date = expiry["value"]
            expiry["is_expired"] = bool(date and date < today)
            expiry["days_left"] = (date - today).days if date and today <= date <= today + timedelta(days=30) else None
        return rows

    def get_queryset(self):
        queryset = self._base_queryset()
        status_filter = self.request.GET.get("status", "").strip()
        expiry_scope = self.request.GET.get("expiry_scope", "").strip().lower()
        today = timezone.localdate()
        within_30_days = today + timedelta(days=30)

        if status_filter == "__empty__":
            queryset = queryset.filter(Q(status__isnull=True) | Q(status__exact=""))
        elif status_filter:
            queryset = queryset.filter(status__iexact=status_filter)

        if expiry_scope == "soon":
            queryset = queryset.filter(
                expire_date__isnull=False,
                expire_date__gte=today,
                expire_date__lte=within_30_days,
            )
        elif expiry_scope == "expired":
            queryset = queryset.filter(
                expire_date__isnull=False,
                expire_date__lt=today,
            )
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        base_queryset = self._base_queryset()
        today = timezone.localdate()
        within_30_days = today + timedelta(days=30)
        expiring_soon_count = base_queryset.filter(expire_date__isnull=False, expire_date__gte=today, expire_date__lte=within_30_days).count()
        expired_count = base_queryset.filter(expire_date__isnull=False, expire_date__lt=today).count()
        active_status_filter = (self.request.GET.get("status", "").strip()).casefold()
        active_expiry_scope = (self.request.GET.get("expiry_scope", "").strip()).casefold()

        context["summary_cards"] = [
            {
                "value": base_queryset.count(),
                "label": "全部资质",
                "accent_class": "is-primary",
                "icon": "stack",
                "filter_url": self.build_list_url(status="", expiry_scope=""),
                "is_active": not active_status_filter and not active_expiry_scope,
            },
            {
                "value": expiring_soon_count,
                "label": "30天内到期",
                "accent_class": "is-warning",
                "icon": "warning",
                "filter_url": self.build_list_url(status="", expiry_scope="soon"),
                "is_active": not active_status_filter and active_expiry_scope == "soon",
            },
            {
                "value": expired_count,
                "label": "已过期",
                "accent_class": "is-danger",
                "icon": "warning",
                "filter_url": self.build_list_url(status="", expiry_scope="expired"),
                "is_active": not active_status_filter and active_expiry_scope == "expired",
            },
        ]

        status_rows = (
            base_queryset.values("status")
            .annotate(total=Count("id"))
            .order_by("-total", "status")
        )
        context["summary_cards"] += [
            {
                "value": row["total"],
                "label": row["status"] or "未填写状态",
                "accent_class": "is-" + (self._resolve_result_tone("status_label", row["status"]) or "info"),
                "icon": "network",
                "filter_url": self.build_list_url(
                    status="__empty__" if not row["status"] else row["status"],
                    expiry_scope="",
                ),
                "is_active": (
                    active_status_filter == "__empty__"
                    if not row["status"]
                    else active_status_filter == row["status"].casefold()
                ),
            }
            for row in status_rows
        ]
        return context


class QualificationHistoryApiView(LoginRequiredMixin, PermissionRequiredMixin, View):
    permission_required = "assets.view_qualificationmanagement"

    def _get_target(self, pk):
        return get_object_or_404(QualificationManagement, pk=pk)

    def _serialize_datetime(self, value):
        if not value:
            return {"display": "-", "input": ""}
        dt = timezone.localtime(value) if timezone.is_aware(value) else value
        return {"display": dt.strftime("%Y-%m-%d %H:%M:%S"), "input": dt.strftime("%Y-%m-%dT%H:%M")}

    def _serialize_item(self, detail):
        create_time = self._serialize_datetime(detail.create_time)
        expire_date = self._serialize_datetime(detail.expire_date)
        return {
            "id": detail.id,
            "create_time": create_time["display"],
            "create_time_input": create_time["input"],
            "cost_amount": str(detail.cost_amount if detail.cost_amount is not None else "0"),
            "expire_date": expire_date["display"],
            "expire_date_input": expire_date["input"],
            "remark": detail.remark or "",
        }

    def _payload(self, qualification):
        details = PurchaseDetail.objects.filter(parent_id=qualification.pk).order_by("-create_time", "-id")
        return {
            "qualification": {
                "id": qualification.pk,
                "qualification_name": qualification.qualification_name or "-",
                "qualification_category": qualification.qualification_category or "-",
                "status": qualification.status or "-",
                "expire_date": qualification.expire_date.strftime("%Y-%m-%d") if qualification.expire_date else "-",
            },
            "history": [self._serialize_item(item) for item in details],
        }

    def _check_perm(self, request, *permissions):
        return request.user.is_superuser or any(request.user.has_perm(item) for item in permissions)

    def _parse_datetime(self, raw_value, *, required=False):
        value = (raw_value or "").strip()
        if not value:
            if required:
                raise ValueError("时间不能为空")
            return None
        parsed = parse_datetime(value)
        if parsed is None:
            raise ValueError("时间格式不正确")
        if timezone.is_naive(parsed):
            parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
        return parsed

    def _parse_cost(self, raw_value):
        value = (raw_value or "").strip()
        if not value:
            return Decimal("0.00")
        try:
            return Decimal(value)
        except (InvalidOperation, ValueError):
            raise ValueError("成本金额格式不正确")

    def get(self, request, pk, *args, **kwargs):
        qualification = self._get_target(pk)
        return JsonResponse(self._payload(qualification))

    def post(self, request, pk, *args, **kwargs):
        qualification = self._get_target(pk)
        try:
            data = json.loads(request.body or "{}")
        except json.JSONDecodeError:
            return JsonResponse({"error": "请求格式不正确"}, status=400)

        action = (data.get("action") or "").strip().lower()
        if action not in {"add", "update", "delete"}:
            return JsonResponse({"error": "不支持的操作"}, status=400)

        request._audit_action = action
        if action == "add" and not self._check_perm(request, "assets.add_purchasedetail", "assets.change_qualificationmanagement"):
            return JsonResponse({"error": "无权限新增记录"}, status=403)
        if action == "update" and not self._check_perm(request, "assets.change_purchasedetail", "assets.change_qualificationmanagement"):
            return JsonResponse({"error": "无权限修改记录"}, status=403)
        if action == "delete" and not self._check_perm(request, "assets.delete_purchasedetail", "assets.change_qualificationmanagement"):
            return JsonResponse({"error": "无权限删除记录"}, status=403)

        try:
            if action == "add":
                create_time = self._parse_datetime(data.get("create_time"), required=False) or timezone.now()
                cost_amount = self._parse_cost(data.get("cost_amount"))
                expire_date = self._parse_datetime(data.get("expire_date"), required=False)
                remark = (data.get("remark") or "").strip() or None
                PurchaseDetail.objects.create(
                    parent_id=qualification.pk,
                    create_time=create_time,
                    cost_amount=cost_amount,
                    expire_date=expire_date,
                    remark=remark,
                )
            elif action == "update":
                detail_id = data.get("detail_id")
                if not detail_id:
                    raise ValueError("缺少记录ID")
                detail = get_object_or_404(PurchaseDetail, pk=detail_id, parent_id=qualification.pk)
                detail.create_time = self._parse_datetime(data.get("create_time"), required=False) or timezone.now()
                detail.cost_amount = self._parse_cost(data.get("cost_amount"))
                detail.expire_date = self._parse_datetime(data.get("expire_date"), required=False)
                detail.remark = (data.get("remark") or "").strip() or None
                detail.save(update_fields=["create_time", "cost_amount", "expire_date", "remark"])
            else:
                detail_id = data.get("detail_id")
                if not detail_id:
                    raise ValueError("缺少记录ID")
                detail = get_object_or_404(PurchaseDetail, pk=detail_id, parent_id=qualification.pk)
                detail.delete()
        except ValueError as exc:
            return JsonResponse({"error": str(exc)}, status=400)

        sync_qualification_snapshot_from_latest_detail(qualification)
        return JsonResponse(self._payload(qualification))


class _NextUrlMixin:
    def _resolve_next_url(self):
        next_url = self.request.POST.get("next") or self.request.GET.get("next") or ""
        if next_url and url_has_allowed_host_and_scheme(
            url=next_url,
            allowed_hosts={self.request.get_host()},
            require_https=self.request.is_secure(),
        ):
            return next_url
        return ""

    def get_success_url(self):
        next_url = self._resolve_next_url()
        if next_url:
            return next_url
        return super().get_success_url()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["next_url"] = self._resolve_next_url()
        return context


class PurchaseDetailCreateView(_NextUrlMixin, ManagedCreateView):
    model = PurchaseDetail
    form_class = PurchaseDetailManageForm
    permission_required = "assets.add_purchasedetail"
    page_title = "新增修改记录"
    success_url = reverse_lazy("assets:qualification-list")

    def dispatch(self, request, *args, **kwargs):
        self.qualification = get_object_or_404(QualificationManagement, pk=kwargs.get("qualification_pk"))
        return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form):
        form.instance.parent = self.qualification
        with transaction.atomic():
            response = super().form_valid(form)
            sync_qualification_snapshot_from_latest_detail(self.qualification)
        return response

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = f"新增修改记录 · {self.qualification.qualification_name or self.qualification.pk}"
        return context


class PurchaseDetailUpdateView(_NextUrlMixin, ManagedUpdateView):
    model = PurchaseDetail
    form_class = PurchaseDetailManageForm
    permission_required = "assets.change_purchasedetail"
    page_title = "编辑修改记录"
    success_url = reverse_lazy("assets:qualification-list")

    def post(self, request, *args, **kwargs):
        if request.POST.get("_action") == "delete":
            return self._delete_detail(request)
        return super().post(request, *args, **kwargs)

    def _delete_detail(self, request):
        if not request.user.has_perm("assets.delete_purchasedetail"):
            raise PermissionDenied

        target = self.get_object()
        try:
            target.delete()
        except Exception:
            log_operation(
                user=request.user,
                module=self.model._meta.app_label,
                action="delete",
                target=target,
                request=request,
                result="failed",
            )
            raise

        log_operation(
            user=request.user,
            module=self.model._meta.app_label,
            action="delete",
            target=target,
            request=request,
            result="success",
        )
        if target.parent_id:
            sync_qualification_snapshot_from_latest_detail(target.parent)
        messages.success(request, "修改记录已删除。")
        return redirect(self.get_success_url())

    def form_valid(self, form):
        with transaction.atomic():
            response = super().form_valid(form)
            if self.object and self.object.parent_id:
                sync_qualification_snapshot_from_latest_detail(self.object.parent)
        return response

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        name = self.object.parent.qualification_name if self.object and self.object.parent_id else ""
        context["page_title"] = f"编辑修改记录 · {name or self.object.parent_id}"
        context["show_delete_button"] = self.request.user.has_perm("assets.delete_purchasedetail")
        context["submit_after_delete"] = True
        context["submit_label"] = "保存"
        context["delete_label"] = "删除"
        context["delete_confirm_text"] = "确认删除这条修改记录吗？"
        return context


class QualificationFormsetMixin:
    detail_formset_class = PurchaseDetailFormSet
    detail_formset_prefix = "details"

    def get_detail_formset(self, data=None):
        kwargs = {"prefix": self.detail_formset_prefix}
        if data is not None:
            kwargs["data"] = data
        if getattr(self, "object", None) is not None:
            kwargs["instance"] = self.object
        return self.detail_formset_class(**kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["detail_formset"] = kwargs.get("detail_formset") or self.get_detail_formset()
        return context

    def sync_parent_snapshot_from_formset(self, detail_formset):
        if not detail_formset.has_changed():
            return
        if detail_formset.instance and detail_formset.instance.pk:
            sync_qualification_snapshot_from_latest_detail(detail_formset.instance)


class QualificationManagementCreateView(QualificationFormsetMixin, ManagedCreateView):
    model = QualificationManagement
    form_class = QualificationManagementForm
    permission_required = "assets.add_qualificationmanagement"
    template_name = "assets/qualification_form.html"
    page_title = "新增资质"
    success_url = reverse_lazy("assets:qualification-list")

    def post(self, request, *args, **kwargs):
        self.object = None
        form = self.get_form()
        detail_formset = self.get_detail_formset(data=request.POST)
        if form.is_valid() and detail_formset.is_valid():
            return self.forms_valid(form, detail_formset)
        return self.forms_invalid(form, detail_formset)

    def forms_valid(self, form, detail_formset):
        with transaction.atomic():
            response = super().form_valid(form)
            detail_formset.instance = self.object
            detail_formset.save()
            self.sync_parent_snapshot_from_formset(detail_formset)
        return response

    def forms_invalid(self, form, detail_formset):
        return self.render_to_response(self.get_context_data(form=form, detail_formset=detail_formset))


class QualificationManagementUpdateView(QualificationFormsetMixin, ManagedUpdateView):
    model = QualificationManagement
    form_class = QualificationManagementForm
    permission_required = "assets.change_qualificationmanagement"
    template_name = "assets/qualification_form.html"
    page_title = "编辑资质"
    success_url = reverse_lazy("assets:qualification-list")

    def post(self, request, *args, **kwargs):
        if request.POST.get("_action") == "delete":
            return self._delete_qualification(request)

        self.object = self.get_object()
        form = self.get_form()
        detail_formset = self.get_detail_formset(data=request.POST)
        if form.is_valid() and detail_formset.is_valid():
            return self.forms_valid(form, detail_formset)
        return self.forms_invalid(form, detail_formset)

    def forms_valid(self, form, detail_formset):
        with transaction.atomic():
            response = super().form_valid(form)
            detail_formset.instance = self.object
            detail_formset.save()
            self.sync_parent_snapshot_from_formset(detail_formset)
        return response

    def forms_invalid(self, form, detail_formset):
        return self.render_to_response(self.get_context_data(form=form, detail_formset=detail_formset))

    def _delete_qualification(self, request):
        if not request.user.has_perm("assets.delete_qualificationmanagement"):
            raise PermissionDenied

        target = self.get_object()
        try:
            target.delete()
        except Exception:
            log_operation(
                user=request.user,
                module=self.model._meta.app_label,
                action="delete",
                target=target,
                request=request,
                result="failed",
            )
            raise

        log_operation(
            user=request.user,
            module=self.model._meta.app_label,
            action="delete",
            target=target,
            request=request,
            result="success",
        )
        messages.success(request, "资质记录已删除。")
        return redirect(self.get_success_url())

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["show_delete_button"] = self.request.user.has_perm("assets.delete_qualificationmanagement")
        context["submit_label"] = "保存"
        context["delete_label"] = "删除"
        context["delete_confirm_text"] = "确认删除这条资质记录吗？相关修改记录也会一并删除。"
        return context


