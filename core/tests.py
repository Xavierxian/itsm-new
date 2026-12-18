from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.test import RequestFactory

from core.context_processors import navigation


class DashboardTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="dashboard-user",
            password="SecurePass@123",
            status="active",
        )

    def test_dashboard_requires_login(self):
        response = self.client.get(reverse("core:dashboard"))
        self.assertEqual(response.status_code, 302)

    def test_dashboard_renders_for_authenticated_user(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("core:dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "系统概览")


class PermissionDeniedPageTests(TestCase):
    @override_settings(DEBUG=False)
    def test_permission_denied_uses_custom_403_page(self):
        user = get_user_model().objects.create_user(
            username="no-perm-user",
            password="SecurePass@123",
            status="active",
            is_staff=True,
        )
        self.client.force_login(user)

        response = self.client.get(reverse("accounts:user-list"))

        self.assertEqual(response.status_code, 403)
        self.assertContains(response, "你已登录，但没有访问这个页面的权限", status_code=403)
        self.assertContains(response, "Access Blocked", status_code=403)


class NavigationClientAddressTests(TestCase):
    def test_sidebar_uses_request_client_address(self):
        request = RequestFactory().get("/assets/virtual-machines/")
        request.user = get_user_model().objects.create_user("sidebar-user")
        request.META["REMOTE_ADDR"] = "192.168.10.44"
        with override_settings(AUDIT_TRUSTED_PROXIES=()):
            with self.settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}):
                context = navigation(request)
        self.assertEqual(context["sidebar_private_ip"], "192.168.10.44")

    def test_sidebar_accepts_forwarded_address_only_from_trusted_proxy(self):
        request = RequestFactory().get("/")
        request.user = get_user_model().objects.create_user("proxy-user")
        request.META.update(
            REMOTE_ADDR="10.0.0.10",
            HTTP_X_FORWARDED_FOR="192.168.10.44, 10.0.0.10",
        )
        with override_settings(AUDIT_TRUSTED_PROXIES=("10.0.0.10",)):
            context = navigation(request)
        self.assertEqual(context["sidebar_private_ip"], "192.168.10.44")
