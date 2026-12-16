from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse

from accounts.models import Role, User
from logs.models import ResourceChangeLog


class DirectGrantTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("grant-admin")
        self.target = User.objects.create_user("grant-target", is_staff=True)
        self.role = Role.objects.create(name="业务组")
        self.read = Permission.objects.get(codename="view_namespace")
        self.edit = Permission.objects.get(codename="change_namespace")
        self.role.permissions.add(self.read)
        self.target.roles.add(self.role)
        self.url = reverse("accounts:user-edit", args=[self.target.pk])
        self.client.force_login(self.admin)
        self.data = {"username": self.target.username, "status": "active", "is_staff": "on",
                     "roles": [self.role.pk], "grants_present": "1"}

    def test_grant_revoke_and_audit(self):
        page = self.client.get(self.url)
        self.assertContains(page, "个人授权")
        self.assertContains(page, "角色继承")
        self.assertContains(page, "虚拟机 · 删除")
        private = Permission.objects.get(codename="view_session")
        self.target.user_permissions.add(private)
        response = self.client.post(self.url, {**self.data, "direct_permissions": [self.edit.pk]})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(ResourceChangeLog.objects.filter(trace_id=response["X-Request-ID"],
                        changed_fields=["user_permissions"], actor=self.admin).exists())
        target = User.objects.get(pk=self.target.pk)
        self.assertTrue(target.has_perm("assets.change_namespace"))
        self.assertTrue(target.has_perm("assets.view_namespace"))
        self.assertTrue(target.has_perm("sessions.view_session"))
        page = self.client.get(self.url)
        self.assertContains(page, 'aria-label="命名空间 · 编辑" checked')
        self.client.post(self.url, self.data)
        target = User.objects.get(pk=self.target.pk)
        self.assertFalse(target.has_perm("assets.change_namespace"))
        self.assertTrue(target.has_perm("assets.view_namespace"))
        self.assertTrue(target.has_perm("sessions.view_session"))

    def test_invalid_permission_rejected(self):
        self.target.user_permissions.add(self.edit)
        response = self.client.post(self.url, {**self.data, "direct_permissions": [9999999]})
        self.assertEqual(response.status_code, 200)
        self.assertIn("direct_permissions", response.context["form"].errors)
        self.assertTrue(self.target.user_permissions.filter(pk=self.edit.pk).exists())

    def test_edit_only_cannot_delegate_or_clear(self):
        operator = User.objects.create_user("editor", is_staff=True)
        operator.user_permissions.add(Permission.objects.get(codename="change_user"))
        self.client.force_login(operator)
        self.target.user_permissions.add(self.edit)
        self.assertEqual(self.client.post(self.url, self.data).status_code, 403)
        data = self.data.copy()
        del data["grants_present"]
        self.assertEqual(self.client.post(self.url, data).status_code, 302)
        self.assertTrue(self.target.user_permissions.filter(pk=self.edit.pk).exists())

    def test_delegation_limited_to_held_permissions(self):
        operator = User.objects.create_user("delegator", is_staff=True)
        operator.user_permissions.add(Permission.objects.get(codename="change_user"),
                                      Permission.objects.get(codename="change_role"), self.read)
        self.client.force_login(operator)
        response = self.client.post(self.url, {**self.data, "direct_permissions": [self.edit.pk]})
        self.assertIn("direct_permissions", response.context["form"].errors)
        response = self.client.post(self.url, {**self.data, "direct_permissions": [self.read.pk]})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(self.target.user_permissions.filter(pk=self.read.pk).exists())


class AutomaticRoleTests(TestCase):
    def test_sync_and_form(self):
        from accounts.signals import sync_admin_permissions
        from accounts.forms import RoleForm
        role = Role.objects.create(name="管理员", auto_all_permissions=True)
        other = Role.objects.create(name="普通用户")
        sync_admin_permissions()
        self.assertEqual(role.permissions.count(), Permission.objects.count())
        content = Permission.objects.get(codename="view_serviceinventoryjob").content_type
        new = Permission.objects.create(content_type=content, codename="custom_inventory", name="新权限")
        self.assertTrue(role.permissions.filter(pk=new.pk).exists())
        Permission.objects.bulk_create([Permission(content_type=content, codename="extra_inventory", name="批量新增")])
        from django.apps import apps
        from accounts.signals import sync_module_permissions
        sync_module_permissions(apps.get_app_config("assets"), "default", apps)
        self.assertEqual(role.permissions.count(), Permission.objects.count())
        self.assertFalse(other.permissions.exists())
        self.client.force_login(User.objects.create_superuser("role-admin"))
        response = self.client.get(reverse("accounts:role-edit", args=[role.pk]))
        self.assertContains(response, "新增权限将自动勾选")
        self.assertContains(response, "查看服务扫描")
        self.assertContains(response, "编辑服务扫描（可采集）")
        self.assertContains(response, "查看域名映射和域名扫描")
        self.assertEqual(response.context["permission_selected_count"], Permission.objects.count())
        form = RoleForm({"name": "管理员", "data_scope": "all", "permissions": []}, instance=role)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.assertEqual(role.permissions.count(), Permission.objects.count())
