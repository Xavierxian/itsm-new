from django.urls import path, re_path
from . import views

urlpatterns = [
    path("", views.dashboard, name="service-inventory"),
    path("api/assets/<int:pk>/approve-host", views.approve_host, name="service-approve-host"),
    path("api/assets", views.assets, name="service-assets"),
    path("api/assets/<int:pk>/test-connection", views.single, {"kind": "connection"}, name="service-test"),
    path("api/assets/<int:pk>/services", views.single, {"kind": "inventory"}, name="service-scan"),
    re_path(r"^api/(?P<kind>inventory|connection)-jobs$", views.create, name="service-job"),
    re_path(r"^api/(?P<kind>inventory|connection)-jobs/(?P<key>latest|[0-9a-f]{32})$", views.status, name="service-status"),
    re_path(r"^api/(?P<kind>inventory|connection)-jobs/(?P<key>[0-9a-f]{32})/rows$", views.rows, name="service-rows"),
    path("api/inventory-jobs/<str:key>/export.xlsx", views.export, name="service-export"),
    path("api/connection-jobs/<str:key>/retry/<int:pk>", views.retry, {"kind": "connection"}, name="service-connection-retry"),
    path("api/inventory-jobs/<str:key>/retry/<int:pk>", views.retry, name="service-retry"),
]
