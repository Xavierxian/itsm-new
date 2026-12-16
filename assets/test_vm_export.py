from io import BytesIO

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import connection
from django.test import TransactionTestCase
from django.urls import reverse
from openpyxl import load_workbook

from assets.models import VirtualMachine
from mappings.models import PortMapping


class VMExportTests(TransactionTestCase):
    def setUp(self):
        for model in (VirtualMachine, PortMapping):
            if model._meta.db_table not in connection.introspection.table_names():
                with connection.schema_editor() as schema:
                    schema.create_model(model)
                self.addCleanup(self.drop_table, model)
        self.user = get_user_model().objects.create_user("export-test")
        self.client.force_login(self.user)
        self.url = reverse("assets:vm-list")
        for n in range(1, 13):
            VirtualMachine.objects.create(
                vm_ip=f"192.0.2.{n}", os_name="Ubuntu" if n < 12 else "Windows",
                login_name="private-user", remote_port=51022, boot_password="private-pass",
                purpose="=1+2", applicant="申请人甲",
            )
        for n, interface in enumerate(["0/2", "0/2", "0/3", "0/20"], 1):
            PortMapping.objects.create(
                interface="GigabitEthernet" + interface, private_ip="192.0.2.1" if n < 4 else "192.0.2.2",
                private_port="8443", public_ip="203.0.113.1", public_port=str(8000 + n),
            )

    def drop_table(self, model):
        with connection.schema_editor() as schema:
            schema.delete_model(model)

    def export(self, **params):
        response = self.client.get(self.url, {"export": "xlsx", **params})
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment", response["Content-Disposition"])
        sheet = load_workbook(BytesIO(response.content)).active
        self.assertFalse(any(cell.data_type == "f" for row in sheet for cell in row))
        headers, *rows = sheet.values
        return [dict(zip(headers, row)) for row in rows]

    def test_filtered_export(self):
        self.user.user_permissions.add(*Permission.objects.filter(
            codename__in=["view_virtualmachine", "view_portmapping"]))
        rows = self.export(os="Ubuntu", q="申请人甲", page=2, per_page=10)
        self.assertEqual(len(rows), 12)
        self.assertEqual([r["公网端口"] for r in rows if r["公网端口"]], ["8001", "8002"])
        self.assertEqual([r["虚拟机IP"] for r in rows if r["网络接口"]], ["192.0.2.1"] * 2)
        self.assertEqual(rows[-1]["内网端口"], "8443")
        self.assertEqual(rows[-1]["用途"], "=1+2")
        self.assertIsNone(rows[-3]["网络接口"])
        for secret in ("private-user", "private-pass", "51022", "GigabitEthernet0/3", "192.0.2.12"):
            self.assertNotIn(secret, str(rows))
        self.assertEqual(self.export(q="missing"), [])

    def test_export_permissions(self):
        self.assertEqual(self.client.get(self.url, {"export": "xlsx"}).status_code, 403)
        self.user.user_permissions.add(Permission.objects.get(codename="view_virtualmachine"))
        rows = self.export(mapped="1")
        self.assertEqual(len(rows), 2)
        self.assertNotIn("公网IP", rows[0])
        self.assertNotIn("203.0.113.1", str(rows))
