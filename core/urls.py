from django.urls import path

from core.arp import arp_view
from core.views import DashboardView, HomeRedirectView

app_name = "core"

urlpatterns = [
    path("", HomeRedirectView.as_view(), name="home"),
    path("network/arp/", arp_view, name="arp"),
    path("dashboard/", DashboardView.as_view(), name="dashboard"),
]

