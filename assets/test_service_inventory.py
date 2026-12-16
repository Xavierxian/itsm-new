from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import connection
from django.test import TransactionTestCase
from django.utils import timezone

from .inventory import jobs
from .inventory.schemas import PortInfo, ServiceInfo
from .inventory.ssh_inventory import InventoryResult
from .models import VirtualMachine


class InventoryTests(TransactionTestCase):
    base = "/assets/services/api/"

    def setUp(self):
        if VirtualMachine._meta.db_table not in connection.introspection.table_names():
            with connection.schema_editor() as schema:
                schema.create_model(VirtualMachine)
            self.addCleanup(self.drop_table)
        self.vm = VirtualMachine.objects.create(vm_ip="192.0.2.4", os_name="Ubuntu",
            login_name="demo", remote_port=22, boot_password="never-display")
        VirtualMachine.objects.create(vm_ip="192.0.2.5", os_name="Windows")
        self.user = get_user_model().objects.create_user("inventory-reader")
        self.user.user_permissions.add(Permission.objects.get(codename="view_serviceinventoryjob"))
        self.url = self.base + f"assets/{self.vm.pk}/services"

    def drop_table(self):
        with connection.schema_editor() as schema:
            schema.delete_model(VirtualMachine)

    def test_read_only(self):
        self.assertEqual(self.client.get(self.base + "assets").status_code, 401)
        self.client.force_login(self.user)
        self.assertContains(self.client.get("/assets/services/"), 'href="/assets/services/"')
        response = self.client.get(self.base + "assets")
        self.assertEqual(response.json()["total"], 1)
        self.assertNotContains(response, "never-display")
        self.assertEqual(self.client.post(self.url).status_code, 403)
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.assertEqual(self.client.post(self.base + "inventory-jobs").status_code, 403)

    def test_role_controls_sidebar_and_page(self):
        from accounts.models import Role
        from core.context_processors import _filter_items
        from core.navigation import NAVIGATION

        role = Role.objects.create(name="管理员")
        self.user.user_permissions.clear()
        self.user.roles.add(role)
        self.client.force_login(self.user)

        def menu():
            user = get_user_model().objects.get(pk=self.user.pk)
            return [child["label"] for item in _filter_items(user, NAVIGATION)
                    for child in item.get("children", [])]

        self.assertNotIn("服务扫描", menu())
        self.assertEqual(self.client.get("/assets/services/").status_code, 403)
        role.permissions.add(Permission.objects.get(codename="view_serviceinventoryjob"))
        self.assertIn("服务扫描", menu())
        self.assertContains(self.client.get("/assets/services/"), 'href="/assets/services/"')
        self.assertEqual(self.client.post(self.url).status_code, 403)

    @patch("assets.inventory.jobs.pool.submit")
    @patch("assets.inventory.jobs.SSHSession")
    @patch("assets.inventory.jobs.collect_inventory")
    def test_collection(self, read, session, submit):
        self.user.user_permissions.add(Permission.objects.get(codename="change_serviceinventoryjob"))
        self.client.force_login(self.user)
        read.return_value = InventoryResult("systemd", timezone.now(), [
            ServiceInfo(name="demo.service", state="active", sub_state="running",
                        startup_state="enabled", auto_start=True, main_pid=42,
                        ports=[PortInfo(protocol="tcp", address="127.0.0.1", port=8080)])], [], [])
        response = self.client.post(self.url)
        self.assertContains(response, "demo.service")
        self.assertNotContains(response, "never-display")
        session.return_value.__exit__.assert_called_once()
        url = self.base + "inventory-jobs"
        self.assertIsNone(self.client.get(url + "/latest").json())
        created = self.client.post(url)
        self.assertEqual(created.status_code, 202)
        self.assertEqual(self.client.post(url).status_code, 409)
        job = jobs.Job.objects.get()
        url += "/" + job.pk.hex
        read.side_effect = OSError()
        self.assertFalse(jobs.save_result(job, self.vm.pk))
        job.completed_at = timezone.now()
        job.save()
        self.assertEqual(self.client.get(url + "/rows?scan_status=failed").json()["total"], 1)
        read.side_effect = None
        retry = self.client.post(url + f"/retry/{self.vm.pk}")
        self.assertTrue(retry.json()["successful"])
        self.assertEqual(self.client.get(url).json()["successful_hosts"], 1)
        self.assertEqual(self.client.get(url + "/rows").json()["items"][0]["service_name"], "demo.service")
        self.assertEqual(self.client.get(url + "/rows?search=8080").json()["total"], 1)
        self.assertEqual(self.client.get(url + "/rows?offset=1").json()["items"], [])
        self.assertTrue(self.client.get(url + "/export.xlsx").content.startswith(b"PK"))
        with patch("assets.inventory.jobs.test_connection", return_value=("demo", "Ubuntu")):
            response = self.client.post(self.base + f"assets/{self.vm.pk}/test-connection")
            self.assertTrue(response.json()["connected"])

    @patch.dict("os.environ", {"ITSM_INVENTORY_KNOWN_HOSTS": ""})
    @patch("assets.inventory.ssh_inventory.paramiko.SSHClient")
    def test_host_verification(self, client):
        from unittest.mock import Mock
        from .models import InventoryHostKey

        self.user.user_permissions.add(Permission.objects.get(codename="change_serviceinventoryjob"))
        self.client.force_login(self.user)
        key = Mock()
        key.get_name.return_value = "ssh-ed25519"
        key.asbytes.return_value = b"host-key"
        ssh = client.return_value
        def handshake(**kwargs):
            policy = ssh.set_missing_host_key_policy.call_args.args[0]
            policy.missing_host_key(ssh, kwargs["hostname"], key)
        ssh.connect.side_effect = handshake
        approve = self.base + f"assets/{self.vm.pk}/approve-host"
        first = self.client.post(self.url)
        self.assertEqual(first.status_code, 409)
        self.assertNotIn("challenge", first.json())
        self.assertEqual(self.client.post(approve).status_code, 403)
        ssh.close.assert_called_once()
        self.user.user_permissions.add(Permission.objects.get(codename="change_virtualmachine"))
        detail = self.client.post(self.url).json()["detail"]
        data = {"challenge": detail["challenge"]}
        self.assertEqual(self.client.post(approve, {"challenge": "invalid"}).status_code, 400)
        with patch("django.core.signing.time.time", return_value=4000000000):
            self.assertEqual(self.client.post(approve, data).status_code, 400)
        self.assertEqual(self.client.post(approve, data).status_code, 200)
        self.assertEqual(self.client.post(approve, data).status_code, 409)
        self.assertEqual(InventoryHostKey.objects.get().fingerprint, detail["fingerprint"])
        with patch("assets.inventory.jobs.test_connection", return_value=("demo", "Ubuntu")) as read:
            url = self.base + f"assets/{self.vm.pk}/test-connection"
            self.assertEqual(self.client.post(url).status_code, 200)
            key.asbytes.return_value = b"changed"
            changed = self.client.post(url)
            self.assertEqual(changed.status_code, 409)
            self.assertEqual(changed.json()["detail"]["previous"], detail["fingerprint"])
            self.assertEqual(read.call_count, 1)
            self.assertEqual(InventoryHostKey.objects.get().fingerprint, detail["fingerprint"])

    @patch("assets.inventory.jobs.collect")
    def test_connection_retry(self, collect):
        from uuid import uuid4
        from .inventory.ssh_inventory import HostKeyCheck

        self.user.user_permissions.add(*Permission.objects.filter(
            codename__in=["change_virtualmachine", "change_serviceinventoryjob"]))
        self.client.force_login(self.user)
        job = jobs.Job.objects.create(pk=uuid4(), kind="connection", operator="demo",
                                      total_hosts=1, completed_at=timezone.now())
        collect.side_effect = HostKeyCheck(self.vm.vm_ip, "SHA256:demo", None)
        self.assertFalse(jobs.save_result(job, self.vm.pk))
        base = self.base + "connection-jobs/" + job.pk.hex
        rows = base + "/rows?status=failed"
        self.assertEqual(self.client.get(rows).json()["pending_hosts"], 1)
        retry = base + f"/retry/{self.vm.pk}"
        check = self.client.post(retry)
        self.assertEqual(check.status_code, 409)
        self.assertIn("challenge", check.json()["detail"])
        self.assertEqual(self.client.get(rows).json()["total"], 1)
        collect.side_effect = None
        collect.return_value = {"hostname": "demo"}
        self.assertEqual(self.client.post(retry).json()["job"]["successful_hosts"], 1)
        self.assertEqual(self.client.get(rows).json()["total"], 0)
        self.assertEqual(self.client.post(retry).status_code, 409)

    @patch("assets.inventory.jobs.collect")
    def test_history_verification(self, collect):
        from uuid import uuid4
        from .inventory.ssh_inventory import HostKeyCheck
        from .models import InventoryHostKey
        job = jobs.Job.objects.create(pk=uuid4(), kind="connection", operator="demo", total_hosts=1)
        check = HostKeyCheck(self.vm.vm_ip, "SHA256:demo", None)
        collect.side_effect = check
        self.assertFalse(jobs.save_result(job, self.vm.pk, history={self.vm.vm_ip: "other"}))
        self.assertFalse(InventoryHostKey.objects.exists())
        history = {self.vm.vm_ip: check.fingerprint}
        collect.side_effect = [check, {"hostname": "demo"}]
        self.assertTrue(jobs.save_result(job, self.vm.pk, history=history))
        self.assertEqual(jobs.summary(job).history_verified, 1)
        collect.side_effect = HostKeyCheck(self.vm.vm_ip, "new", check.fingerprint)
        self.assertFalse(jobs.save_result(job, self.vm.pk, history={self.vm.vm_ip: "new"}))
        self.assertEqual(InventoryHostKey.objects.get().fingerprint, check.fingerprint)

    def test_only_unique_history(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        import paramiko
        from .inventory.host_history import unique_keys
        with TemporaryDirectory() as folder, patch("assets.inventory.host_history.history_dir", return_value=Path(folder)):
            key = paramiko.RSAKey.generate(2048)
            text = "---- BEGIN SSH2 PUBLIC KEY ----\n" + key.get_base64() + "\n---- END SSH2 PUBLIC KEY ----"
            Path(folder, "key_192.0.2.4_2022.pub").write_text(text)
            self.assertEqual(unique_keys(), {"[192.0.2.4]:2022": key.fingerprint})
            Path(folder, "key_192.0.2.5_22.pub").write_text(text)
            self.assertEqual(unique_keys(), {})

    def test_rsa_preference_on_local_ssh_handshake(self):
        import socket
        from threading import Event
        import paramiko
        from .inventory.ssh_inventory import preferred_transport
        client_socket, server_socket = socket.socketpair()
        server = paramiko.Transport(server_socket)
        self.addCleanup(server.close)
        server.add_server_key(paramiko.ECDSAKey.generate())
        rsa = paramiko.RSAKey.generate(2048)
        server.add_server_key(rsa)
        server.start_server(event=Event(), server=paramiko.ServerInterface())
        client = preferred_transport("ssh-rsa")(client_socket)
        self.addCleanup(client.close)
        client.start_client(timeout=5)
        self.assertEqual(client.get_remote_server_key().fingerprint, rsa.fingerprint)
        self.assertIn(client.host_key_type, ("rsa-sha2-512", "rsa-sha2-256"))

    @patch("assets.inventory.jobs.collect")
    def test_history_reasons_and_pin(self, collect):
        from uuid import uuid4
        from .inventory.ssh_inventory import HostKeyCheck
        from .models import InventoryHostKey
        job = jobs.Job.objects.create(pk=uuid4(), kind="connection", operator="demo", total_hosts=1)
        ip = self.vm.vm_ip
        check = HostKeyCheck(ip, "SHA256:demo", None, "ssh-rsa")
        collect.side_effect = check
        for history, duplicates, reason in [(None, (), "未启用"), ({}, (), "没有此 IP"), ({}, {ip}, "共用"),
                ({ip: ("different", "ssh-rsa")}, (), "不一致")]:
            self.assertFalse(jobs.save_result(job, self.vm.pk, history=history, duplicates=duplicates))
            self.assertIn(reason, job.results.get().payload[0]["verification_reason"])
        collect.side_effect = [check, {"hostname": "demo"}]
        self.assertTrue(jobs.save_result(job, self.vm.pk, history={ip: (check.fingerprint, "ssh-rsa")}))
        self.assertEqual(InventoryHostKey.objects.get().key_algorithm, "ssh-rsa")
        self.assertEqual(collect.call_args_list[-2].kwargs["preferred_key"], "ssh-rsa")
