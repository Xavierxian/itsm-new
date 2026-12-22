import json
from unittest.mock import Mock, patch

from django.core.exceptions import PermissionDenied
from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase
from django.urls import resolve, reverse

from assets.models import PhysicalHost
from core.secret_store import MASKED_SECRET_PLACEHOLDER
from core.security import encrypt_secret


class HostPasswordCopyTests(SimpleTestCase):
    def setUp(self):
        self.host = PhysicalHost(pk=7, login_password=MASKED_SECRET_PLACEHOLDER)
        self.url = reverse("assets:host-copy-password", args=[7])
        self.view = resolve(self.url).func
        self.request = RequestFactory().post(self.url)
        self.request.user = Mock(is_authenticated=True)
        self.request.user.has_perms.return_value = True
        self.lookup = self.enterContext(patch("assets.views.get_object_or_404", return_value=self.host))
        self.audit = self.enterContext(patch("assets.views.log_operation"))
        self.secrets = self.enterContext(patch("core.secret_store.EncryptedSecret.objects.filter"))
        self.payload = self.secrets.return_value.values_list.return_value.first

    def test_decrypt_only_on_post(self):
        password = 'sample-<&"密码>'
        self.payload.return_value = encrypt_secret(password)
        response = self.view(self.request, 7)
        self.assertEqual(json.loads(response.content), {"password": password})
        self.assertIn("no-store", response["Cache-Control"])
        self.secrets.assert_called_once_with(namespace="assets.PhysicalHost", object_id="7", field_name="login_password")
        self.assertNotIn(password, str(self.audit.call_args))

    def test_only_editors_can_request_password(self):
        self.request.user.has_perms.return_value = False
        with self.assertRaises(PermissionDenied):
            self.view(self.request, 7)
        self.request.user.has_perms.assert_called_with(("assets.view_physicalhost", "assets.change_physicalhost"))
        self.request.user.has_perms.return_value = True
        self.request.method = "GET"
        self.assertEqual(self.view(self.request, 7).status_code, 405)
        self.lookup.assert_not_called()
        self.secrets.assert_not_called()

    def test_missing_or_invalid_secret_returns_no_password(self):
        for payload in (None, "enc:unreadable", encrypt_secret(MASKED_SECRET_PLACEHOLDER)):
            self.payload.return_value = payload
            response = self.view(self.request, 7)
            self.assertEqual(response.status_code, 409)
            self.assertNotIn("password", json.loads(response.content))
            self.assertNotIn(MASKED_SECRET_PLACEHOLDER.encode(), response.content)
            self.assertEqual(self.audit.call_args.kwargs["result"], "failed")

    def test_list_never_contains_physical_host_password(self):
        permissions = {"view_physicalhost": True, "change_physicalhost": True}
        context = {"object_list": [self.host], "vm": False, "perms": {"assets": permissions}}
        for stored in (MASKED_SECRET_PLACEHOLDER, "sample-legacy"):
            self.host.login_password = stored
            html = render_to_string("assets/partials/asset_table.html", context)
            self.assertIn(self.url, html)
            self.assertNotIn(stored, html)
            self.assertNotIn("data-copy-text", html)
        permissions["change_physicalhost"] = False
        self.assertNotIn(self.url, render_to_string("assets/partials/asset_table.html", context))
        self.secrets.assert_not_called()

    def test_legacy_password_still_works(self):
        self.payload.return_value = None
        self.host.login_password = "sample-legacy"
        response = self.view(self.request, 7)
        self.assertEqual(json.loads(response.content), {"password": "sample-legacy"})
