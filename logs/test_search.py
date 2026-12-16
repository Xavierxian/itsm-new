from django.contrib.auth.models import AnonymousUser
from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from logs.models import (AppLogIndex, LoginLog, OperationAuditLog, ResourceChangeLog,
                         SecurityEventLog, TaskExecutionLog)
from logs.search import search_logs


class LogSearchTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_superuser("reviewer")
        cls.vm = OperationAuditLog.objects.create(
            module="assets", action="update", method="POST", user=cls.user, trace_id="abc123",
            request_path="/assets/virtual-machines/7/edit/", target_display="192.0.2.7")
        cls.old = OperationAuditLog.objects.create(
            module="assets", action="delete", result="failed", target_type="assets.VirtualMachine")
        cls.host = OperationAuditLog.objects.create(
            module="assets", action="update", request_path="/assets/physical-hosts/7/edit/")
        cls.change = ResourceChangeLog.objects.create(
            resource_type="assets.VirtualMachine", action="updated", resource_id="7", trace_id="abc123",
            changed_fields=["memory"], before_snapshot={"vm_ip": "192.0.2.7", "memory": 4})
        ResourceChangeLog.objects.create(resource_type="assets.PhysicalHost", action="updated",
                                         resource_id="8", changed_fields=["memory"])

    def check_hits(self, model, term, *expected, user=None):
        rows = search_logs(model.objects.all(), term, user or self.user)
        self.assertCountEqual(rows, expected, msg=term)

    def test_module_and_legacy_identifiers(self):
        for term in ("虚拟机", "虚拟", "虚机", "VM", "ｖｍ", "虚拟机资产", "虚机资产"):
            self.check_hits(OperationAuditLog, term, self.vm, self.old)
            self.check_hits(ResourceChangeLog, term, self.change)
        self.check_hits(OperationAuditLog, "资产", self.vm, self.old, self.host)
        self.check_hits(OperationAuditLog, "不存在的模块")

    def test_intersection_and_permissions(self):
        for term in ("虚机 修改", "修改虚拟机", "VM编辑", "虚机，更新", "虚机 192.0.2.7", "reviewer abc123"):
            self.check_hits(OperationAuditLog, term, self.vm)
        self.check_hits(OperationAuditLog, "虚拟机 失败", self.old)
        self.check_hits(OperationAuditLog, "虚机 内存", self.vm)
        self.check_hits(OperationAuditLog, "虚机 内存", user=AnonymousUser())
        self.check_hits(ResourceChangeLog, "虚拟机 内存 192.0.2.7", self.change)

    def test_other_categories(self):
        login = LoginLog.objects.create(username="tester", success=False)
        self.check_hits(LoginLog, "登录失败 tester", login)
        event = SecurityEventLog.objects.create(event_type="privilege_violation", severity="high",
                                                description="GET assets:vm-edit")
        self.check_hits(SecurityEventLog, "虚机 越权 待处理", event)
        app = AppLogIndex.objects.create(module="assets", summary="HTTP 500 · assets:vm-list", level="error")
        self.check_hits(AppLogIndex, "虚拟机 错误", app)
        task = TaskExecutionLog.objects.create(module="monitoring", task_name="notify", result="failed")
        self.check_hits(TaskExecutionLog, "监控 失败", task)

    def test_filter_and_pagination(self):
        self.client.force_login(self.user)
        for _ in range(16):
            AppLogIndex.objects.create(module="assets", summary="assets:vm-list", level="error")
        AppLogIndex.objects.create(module="assets", summary="assets:vm-list", level="info")
        response = self.client.get(reverse("logs:app-log-list"), {"q": "虚机", "level": "error", "page": 2})
        self.assertEqual(response.context["total_count"], 16)
        self.assertEqual(len(response.context["entries"]), 1)
        self.assertIn("level=error", response.context["pagination_query"])
