from django.urls import include, path

from assets.cloud_hosts import cloud_batch_quote, cloud_host_list, cloud_host_quote
from assets.inventory.xen import host_guests, refresh_all_hosts, refresh_one_host
from assets.inventory.power import guest_power
from assets.views import (
    copy_host_password,
    DomainScanProgressApiView,
    DomainScanReportView,
    NamespaceCreateView,
    NamespaceListView,
    NamespaceUpdateView,
    PhysicalHostCreateView,
    PhysicalHostListView,
    PhysicalHostUpdateView,
    PurchaseDetailCreateView,
    PurchaseDetailUpdateView,
    QualificationHistoryApiView,
    QualificationManagementCreateView,
    QualificationManagementListView,
    QualificationManagementUpdateView,
    VirtualMachineCreateView,
    VirtualMachineListView,
    VirtualMachineUpdateView,
)

app_name = "assets"

urlpatterns = [
    path("services/", include("assets.inventory.urls")),
    path("virtual-machines/", VirtualMachineListView.as_view(), name="vm-list"),
    path("virtual-machines/create/", VirtualMachineCreateView.as_view(), name="vm-create"),
    path("virtual-machines/<int:pk>/edit/", VirtualMachineUpdateView.as_view(), name="vm-edit"),
    path("physical-hosts/", PhysicalHostListView.as_view(), name="host-list"),
    path("cloud-hosts/", cloud_host_list, name="cloud-list"),
    path("cloud-hosts/renewal-quotes/", cloud_batch_quote, name="cloud-batch-quote"),
    path("cloud-hosts/<uuid:host_id>/renewal-quote/", cloud_host_quote, name="cloud-quote"),
    path("physical-hosts/create/", PhysicalHostCreateView.as_view(), name="host-create"),
    path("physical-hosts/<int:pk>/copy-password/", copy_host_password, name="host-copy-password"),
    path("physical-hosts/<int:pk>/guests/", host_guests, name="host-guests"),
    path("physical-hosts/<int:pk>/guests/power/", guest_power, name="guest-power"),
    path("physical-hosts/refresh-all/", refresh_all_hosts, name="host-refresh-all"),
    path("physical-hosts/<int:pk>/refresh-resources/", refresh_one_host, name="host-refresh-one"),
    path("physical-hosts/<int:pk>/edit/", PhysicalHostUpdateView.as_view(), name="host-edit"),
    path("namespaces/", NamespaceListView.as_view(), name="namespace-list"),
    path("namespaces/create/", NamespaceCreateView.as_view(), name="namespace-create"),
    path("namespaces/<int:pk>/edit/", NamespaceUpdateView.as_view(), name="namespace-edit"),
    path("domain-scan-report/", DomainScanReportView.as_view(), name="domain-scan-report"),
    path("domain-scan-report/progress/", DomainScanProgressApiView.as_view(), name="domain-scan-progress"),
    path("qualifications/", QualificationManagementListView.as_view(), name="qualification-list"),
    path("qualifications/<int:pk>/history/", QualificationHistoryApiView.as_view(), name="qualification-history"),
    path("qualifications/<int:qualification_pk>/history-records/create/", PurchaseDetailCreateView.as_view(), name="purchase-detail-create"),
    path("history-records/<int:pk>/edit/", PurchaseDetailUpdateView.as_view(), name="purchase-detail-edit"),
    path("qualifications/create/", QualificationManagementCreateView.as_view(), name="qualification-create"),
    path("qualifications/<int:pk>/edit/", QualificationManagementUpdateView.as_view(), name="qualification-edit"),
]
