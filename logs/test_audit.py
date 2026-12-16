from unittest.mock import patch

from django.contrib.auth.models import Permission
from django.core.cache import cache
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse

from accounts.models import Role, SessionRecord, User
from core.models import SystemSetting
from core.security import redact_mapping
from logs.models import LoginLog, OperationAuditLog, ResourceChangeLog, SecurityEventLog, AppLogIndex
from logs.utils import get_client_ip
from logs.views import build_resource_change_entry, OperationAuditLogListView


class AuditTests(TestCase):
    def setUp(self):
        cache.clear()
        ips = patch("logs.utils.get_access_ips", return_value=("-", "-", "-"))
        ips.start()
        self.addCleanup(ips.stop)
        self.user = User.objects.create_superuser("audit-test", password="TestOnly!567")
        self.login_url = reverse("accounts:login")

    def login(self, client):
        response = client.post(self.login_url, {"username": self.user.username, "password": "TestOnly!567"})
        self.assertEqual(response.status_code, 302)
        return response["X-Request-ID"]

    def test_concurrent_sessions_and_logout(self):
        other = Client()
        trace = self.login(self.client)
        other_trace = self.login(other)
        row = OperationAuditLog.objects.get(trace_id=trace)
        self.assertNotIn("TestOnly", str(row.request_snapshot))
        self.assertEqual(row.request_snapshot["_audit"]["http_status"], 302)
        self.assertEqual(LoginLog.objects.filter(trace_id=trace).count(), 1)
        self.client.post(reverse("accounts:logout"))
        self.assertEqual(OperationAuditLog.objects.filter(action="logout").count(), 1)
        self.assertIsNotNone(SessionRecord.objects.get(pk=row.request_snapshot["_audit"]["session_record_id"]).logout_at)
        response = other.get(reverse("logs:login-log-list"), {"q": trace})
        self.assertContains(response, "退出时间")
        self.assertContains(response, "会话时长")
        self.assertNotContains(response, other_trace)
        self.assertContains(other.get(reverse("logs:login-log-list"), {"q": other_trace}), "会话有效")

    def test_failed_login_and_invalid_form_never_log_success(self):
        for password in ("", "wrong-test-secret"):
            response = self.client.post(self.login_url, {"username": self.user.username, "password": password})
            trace = response["X-Request-ID"]
            self.assertFalse(LoginLog.objects.get(trace_id=trace).success)
            self.assertEqual(SecurityEventLog.objects.get(trace_id=trace).event_type, "abnormal_login")
            row = OperationAuditLog.objects.get(trace_id=trace)
            self.assertEqual(row.result, "failed")
            self.assertNotIn("wrong-test-secret", str(row.request_snapshot))

    def test_csrf_rejection_is_linked(self):
        response = Client(enforce_csrf_checks=True).post(self.login_url, {})
        self.assertEqual(response.status_code, 403)
        trace = response["X-Request-ID"]
        self.assertEqual(SecurityEventLog.objects.get(trace_id=trace).status, "open")
        self.assertEqual(OperationAuditLog.objects.get(trace_id=trace).result, "failed")

    def test_error_omits_exception_body(self):
        self.client.raise_request_exception = False
        with patch("accounts.views.LoginView.get", side_effect=RuntimeError("private text")):
            response = self.client.get(self.login_url)
        self.assertEqual(response.status_code, 500)
        log = AppLogIndex.objects.get(trace_id=response["X-Request-ID"])
        self.assertEqual(log.details, "RuntimeError")

    def test_permissions_and_partial_save(self):
        role = Role.objects.create(name="review")
        self.user.roles.add(role)
        self.user.roles.clear()
        changes = ResourceChangeLog.objects.filter(resource_type="accounts.User", action="updated")
        self.assertEqual(changes.count(), 2)
        self.assertEqual(changes.first().after_snapshot["roles"], [])
        self.assertIn("review", str(changes.first().before_snapshot))
        self.user.full_name = "unsaved"
        self.user.email = "test@example.com"
        self.user.save(update_fields=["email"])
        self.assertEqual(changes.first().changed_fields, ["email"])
        role.permissions.add(Permission.objects.get(codename="view_loginlog"))
        self.assertIn("logs.view_loginlog", str(ResourceChangeLog.objects.first().after_snapshot))

    def test_all_fields_and_secret_redaction(self):
        row = ResourceChangeLog.objects.get(resource_type="accounts.User")
        self.assertGreater(len(row.changed_fields), 8)
        self.assertEqual(len(build_resource_change_entry(row)["change_rows"]), len(row.changed_fields))
        self.assertNotIn(self.user.password, str(row.after_snapshot))
        SystemSetting.objects.create(key="test", value="private-content", is_sensitive=True)
        self.assertNotIn("private-content", str(ResourceChangeLog.objects.first().after_snapshot))
        self.assertNotIn("private-content", str(redact_mapping({"a": [{"cookie": "private-content"}]})))

    def test_audit_detail_permission(self):
        self.login(self.client)
        response = self.client.post(reverse("accounts:role-create"), {"name": "revisor", "data_scope": "self"})
        trace = response["X-Request-ID"]
        operation = OperationAuditLog.objects.get(trace_id=trace)
        self.assertEqual(operation.result, "success")
        self.assertTrue(ResourceChangeLog.objects.filter(trace_id=trace, actor=self.user).exists())
        self.assertContains(self.client.get(reverse("logs:audit-log-list"), {"q": trace}), "字段变更明细")
        view = OperationAuditLogListView()
        view.request = RequestFactory().get("/")
        view.request.user = User.objects.create_user("limited")
        self.assertFalse(view.build_entries([operation])[0]["change_rows"])

    def test_forwarded_address_requires_trusted_peer(self):
        request = RequestFactory().get("/", HTTP_X_FORWARDED_FOR="192.0.2.1, 192.0.2.2")
        self.assertEqual(get_client_ip(request), "127.0.0.1")
        with override_settings(AUDIT_TRUSTED_PROXIES=("127.0.0.1",)):
            self.assertEqual(get_client_ip(request), "192.0.2.2")

    def test_delete_keeps_target_and_denial_is_not_success(self):
        self.login(self.client)
        response = self.client.post(reverse("accounts:user-edit", args=[self.user.pk]), {"_action": "delete"})
        row = OperationAuditLog.objects.get(trace_id=response["X-Request-ID"])
        self.assertEqual(row.result, "failed")
        target = User.objects.create_user("delete-test")
        response = self.client.post(reverse("accounts:user-edit", args=[target.pk]), {"_action": "delete"})
        row = OperationAuditLog.objects.get(trace_id=response["X-Request-ID"])
        self.assertEqual(row.action, "delete")
        self.assertEqual(row.target_id, str(target.pk))
        self.assertEqual(row.result, "success")

    def test_admin_login_logout(self):
        response = self.client.post(reverse("admin:login"), {"username": self.user.username, "password": "TestOnly!567"})
        self.assertTrue(LoginLog.objects.get(trace_id=response["X-Request-ID"]).success)
        self.client.post(reverse("admin:logout"))
        self.assertIsNotNone(SessionRecord.objects.get().logout_at)

    def test_event_handling_and_retention(self):
        from datetime import timedelta
        from django.utils import timezone
        from logs.tasks import archive_expired_logs
        from logs.models import TaskExecutionLog

        self.login(self.client)
        event = SecurityEventLog.objects.create(event_type="sensitive_action", description="test")
        self.assertEqual(event.status, "open")
        response = self.client.post(reverse("admin:logs_securityeventlog_change", args=[event.pk]),
                                    {"status": "in_progress", "description": "tamper", "_save": "save"})
        event.refresh_from_db()
        self.assertEqual(event.description, "test")
        self.assertEqual(event.status, "in_progress")
        change = ResourceChangeLog.objects.get(trace_id=response["X-Request-ID"])
        self.assertEqual(change.before_snapshot["status"], "open")
        self.assertEqual(change.after_snapshot["status"], "in_progress")
        SecurityEventLog.objects.update(occurred_at=timezone.now() - timedelta(days=500))
        archive_expired_logs.run()
        self.assertTrue(SecurityEventLog.objects.filter(pk=event.pk).exists())
        self.assertTrue(TaskExecutionLog.objects.get().trace_id)

    def test_password_rotation_and_expired_session(self):
        from django.contrib.sessions.models import Session

        trace = self.login(self.client)
        response = self.client.post(reverse("accounts:password-change"), {
            "old_password": "TestOnly!567", "new_password1": "Strong-New-Password982!",
            "new_password2": "Strong-New-Password982!"})
        self.assertEqual(response.status_code, 302)
        row = OperationAuditLog.objects.get(trace_id=response["X-Request-ID"])
        self.assertNotIn("Strong-New", str(row.request_snapshot))
        self.assertEqual(SessionRecord.objects.get().session_key, self.client.session.session_key)
        Session.objects.all().delete()
        other = Client()
        other.post(self.login_url, {"username": self.user.username, "password": "Strong-New-Password982!"})
        self.assertContains(other.get(reverse("logs:login-log-list"), {"q": trace}), "未记录主动退出")
