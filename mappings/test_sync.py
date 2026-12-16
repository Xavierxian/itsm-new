from unittest.mock import Mock, patch

from django.contrib.auth.models import Permission
from django.db import DatabaseError, connection
from django.test import TestCase, TransactionTestCase
from django.urls import reverse

from accounts.models import User
from assets.models import VirtualMachine
from logs.models import OperationAuditLog, ResourceChangeLog
from mappings.models import PortMapping
from mappings.services import h3c_nat_sync as sync


OUTPUT = (b"Interface: test0, Protocol: 6(tcp)\r\nGlobal: 192.0.2.1:80\r\n"
          b"Local: 192.0.2.2:80\r\n")


def fake_session(*responses):
    device = Mock()
    device.read_until.side_effect = [b"Username:", b"Password:"]
    replies = iter([b"<test>", b"<test>", b"[test]", b"[test-if]", *responses])

    def expect(patterns, timeout):
        value = next(replies)
        if isinstance(value, Exception):
            raise value
        for i, pattern in enumerate(patterns):
            match = pattern.search(value)
            if match:
                return i, match, value
        return -1, None, value

    device.expect.side_effect = expect
    return device


class MappingTableTestCase(TransactionTestCase):
    def setUp(self):
        # nat_mappings is unmanaged. Create it only inside the isolated test database.
        self.owned = PortMapping._meta.db_table not in connection.introspection.table_names()
        if self.owned:
            with connection.schema_editor() as editor:
                editor.create_model(PortMapping)
            self.addCleanup(self.drop_table)

    def drop_table(self):
        with connection.schema_editor() as editor:
            editor.delete_model(PortMapping)


class VmMappingTests(MappingTableTestCase):
    @patch("mappings.views.sync_h3c_nat_mappings")
    def test_mapping_by_guest_ip_and_detail_permission(self, sync_device):
        if VirtualMachine._meta.db_table not in connection.introspection.table_names():
            with connection.schema_editor() as editor:
                editor.create_model(VirtualMachine)
            self.addCleanup(self.drop_vm_table)
        VirtualMachine.objects.create(vm_ip="10.0.0.1", remote_port=22)
        VirtualMachine.objects.create(vm_ip="10.0.0.10", host_ip="10.0.0.1")
        VirtualMachine.objects.create(vm_ip=None)
        for port in ("80", "443"):
            PortMapping.objects.create(interface="test0", public_ip="192.0.2.1", public_port=port,
                                       private_ip="10.0.0.1", private_port=port)
        user = User.objects.create_user("vm-test")
        user.user_permissions.add(Permission.objects.get(codename="view_virtualmachine"))
        self.client.force_login(user)
        url = reverse("assets:vm-list")
        response = self.client.get(url)
        self.assertNotContains(response, "192.0.2.1")
        self.assertContains(response, 'class="vm-map-yes"', count=1)
        user.user_permissions.add(Permission.objects.get(codename="view_portmapping"))
        response = self.client.get(url)
        self.assertContains(response, 'class="vm-map-trigger"', count=1)
        self.assertContains(response, "192.0.2.1:80")
        self.assertContains(response, "192.0.2.1:443")
        self.assertContains(response, 'class="table-muted">否', count=2)
        card = response.context["summary_cards"][1]
        self.assertEqual((card["label"], card["value"]), ("有外网映射", 1))
        filtered = self.client.get(card["filter_url"])
        self.assertEqual([vm.vm_ip for vm in filtered.context["object_list"]], ["10.0.0.1"])
        cards = filtered.context["summary_cards"]
        self.assertTrue(cards[1]["is_active"])
        self.assertEqual(sum(card["is_active"] for card in cards), 1)
        self.assertEqual(cards[0]["filter_url"], url)
        self.assertNotIn("mapped=", cards[2]["filter_url"])
        search = self.client.get(url, {"q": "10.0.0.10", "page": 1, "per_page": 20})
        card = search.context["summary_cards"][1]
        self.assertEqual(card["value"], 0)
        self.assertURLEqual(card["filter_url"], url + "?q=10.0.0.10&per_page=20&mapped=1")
        self.assertFalse(self.client.get(card["filter_url"]).context["object_list"])
        sync_device.assert_not_called()

    def drop_vm_table(self):
        with connection.schema_editor() as editor:
            editor.delete_model(VirtualMachine)


class PortSearchTests(MappingTableTestCase):
    @patch("mappings.views.sync_h3c_nat_mappings")
    def test_search_only_reads_local_mappings(self, run):
        self.client.force_login(User.objects.create_superuser("search-test"))
        url = reverse("mappings:port-list")
        row = PortMapping.objects.create(interface="test0", public_ip="192.0.2.10", public_port="6001",
                                         private_ip="10.0.0.42", private_port="7738")
        PortMapping.objects.create(interface="test1", public_ip="192.0.2.101", public_port="60010",
                                   private_ip="10.0.0.4", private_port="17738")
        for q in ("6001", "7738", "192.0.2.10", "10.0.0.42", "192.0.2.10:6001", "10.0.0.42:7738", "test0"):
            with self.subTest(q=q):
                response = self.client.get(url, {"q": q, "sync": "1"}, follow=True)
                self.assertEqual(list(response.context["object_list"]), [row])
                self.assertNotContains(response, 'name="sync"')
                self.assertContains(response, reverse("mappings:port-sync"))
        response = self.client.get(url, {"q": "192.0.2.10:7738"})
        self.assertFalse(response.context["object_list"])
        response = self.client.get(url, {"q": "192.0.2", "interface": "test0", "page": 1})
        self.assertEqual(list(response.context["object_list"]), [row])
        run.assert_not_called()


@patch.object(sync, "_telnet_enabled", return_value=True)
class SnapshotTests(MappingTableTestCase):
    def run_sync(self, device):
        with patch.object(sync.telnetlib, "Telnet", return_value=device):
            return sync.sync_h3c_nat_mappings("test.invalid", 23, "test", "test", ["test0"], 1)

    def test_close_before_parse_and_write(self, enabled):
        device = fake_session(OUTPUT + b"---- More ----", OUTPUT + b"[test-if]")
        original = sync._parse_display_nat_server_entries

        def parse(*args, **kwargs):
            device.close.assert_called_once()
            return original(*args, **kwargs)

        with patch.object(sync, "_parse_display_nat_server_entries", side_effect=parse):
            result = self.run_sync(device)
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["interface_counts"], {"test0": 1})
        device.write.assert_called_with(b" ")
        device.close.assert_called_once()

    def test_real_telnet_socket_released_before_parse(self, enabled):
        import socket

        local, peer = socket.socketpair()
        local.settimeout(1)
        self.addCleanup(peer.close)
        self.addCleanup(local.close)
        peer.settimeout(1)
        device = sync.telnetlib.Telnet()
        device.sock = local
        # Feed one response at a time, as a terminal would.
        replies = iter([b"Password:", b"<test>", b"<test>", b"[test]", b"[test-if]", OUTPUT + b"[test-if]"])
        peer.sendall(b"Username:")
        original = device.write

        def send(data):
            original(data)
            peer.recv(4096)
            peer.sendall(next(replies))

        device.write = send
        with patch.object(sync, "_parse_display_nat_server_entries", side_effect=sync.H3CNatSyncError("stop")):
            with self.assertRaisesRegex(sync.H3CNatSyncError, "stop"):
                self.run_sync(device)
        self.assertEqual(peer.recv(1), b"")
        self.assertEqual(local.fileno(), -1)

    def test_disconnect_on_incomplete_timeout_and_eof(self, enabled):
        for reply in (OUTPUT, TimeoutError(), EOFError(), OUTPUT + b"Interface: test0, Protocol: tcp\r\n[test-if]"):
            device = fake_session(reply)
            with self.assertRaises(sync.H3CNatSyncError), patch.object(sync, "_clear_nat_mappings_table") as clear:
                self.run_sync(device)
            device.close.assert_called_once()
            clear.assert_not_called()

    def test_missing_login_prompt_and_fallback(self, enabled):
        device = fake_session()
        device.read_until.side_effect = [b""]
        with self.assertRaises(sync.H3CNatSyncError):
            self.run_sync(device)
        device.close.assert_called_once()
        device.write.assert_not_called()
        device = fake_session(b"unknown command\r\n[test-if]", OUTPUT + b"[test-if]")
        self.assertEqual(self.run_sync(device)["total"], 1)
        device.close.assert_called_once()

    def test_rollback_on_insert_error(self, enabled):
        self.run_sync(fake_session(OUTPUT + b"[test-if]"))
        pk = PortMapping.objects.get().pk
        device = fake_session(OUTPUT + b"[test-if]")
        with patch.object(PortMapping.objects, "bulk_create", side_effect=DatabaseError()), self.assertRaises(sync.H3CNatSyncError):
            self.run_sync(device)
        device.close.assert_called_once()
        self.assertEqual(PortMapping.objects.get().pk, pk)
        self.assertEqual(ResourceChangeLog.objects.filter(resource_type="mappings.PortMapping").count(), 1)


class ManualSyncTests(TestCase):
    @patch("mappings.views.sync_h3c_nat_mappings", return_value={"total": 1})
    def test_post_only_permission_and_redirect(self, run):
        user = User.objects.create_user("sync-test")
        user.user_permissions.add(Permission.objects.get(codename="view_portmapping"))
        self.client.force_login(user)
        url = reverse("mappings:port-sync") + "?sync=1&q=demo"
        self.assertEqual(self.client.post(url, {"_action": "sync"}).status_code, 403)
        run.assert_not_called()
        user.user_permissions.add(Permission.objects.get(codename="change_portmapping"))
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(reverse("mappings:port-list"), {"_action": "sync"}).status_code, 405)
        run.assert_not_called()
        response = self.client.post(url, {"_action": "sync"})
        self.assertEqual(response.url, reverse("mappings:port-list") + "?q=demo")
        run.assert_called_once()
        self.assertEqual(OperationAuditLog.objects.get(trace_id=response["X-Request-ID"]).action, "sync")


class UndoTests(MappingTableTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(User.objects.create_superuser("undo-test"))
        self.rule = dict(interface="test0", protocol="TCP", public_ip="192.0.2.1",
                         public_port="80", private_ip="192.0.2.2", private_port="80")
        self.target = PortMapping.objects.create(**self.rule)
        self.url = reverse("mappings:port-edit", args=[self.target.pk])
        page = self.client.get(self.url)
        self.assertContains(page, 'name="undo_ticket"')
        self.data = {"_action": "delete", "undo_ticket": page.context["undo_ticket"]}

    @patch("mappings.views.remove_h3c_nat_mapping")
    def test_stale_and_busy(self, remove):
        from core.locks import cache_lock
        with cache_lock("manual_h3c_nat_sync", timeout=600):
            self.client.post(self.url, self.data)
        self.client.post(self.url, {"_action": "delete"})
        PortMapping.objects.filter(pk=self.target.pk).update(private_port="22")
        self.client.post(self.url, self.data)
        remove.assert_not_called()

    @patch("mappings.views.remove_h3c_nat_mapping")
    @patch("mappings.views.sync_h3c_nat_mappings", side_effect=sync.H3CNatSyncError("timeout"))
    def test_unconfirmed_preserves_local_and_blocks_replay(self, refresh, remove):
        self.client.post(self.url, self.data)
        self.client.post(self.url, self.data)
        remove.assert_called_once_with(**self.rule)
        refresh.assert_called_once_with(expected_removed=self.rule)
        self.assertTrue(PortMapping.objects.filter(pk=self.target.pk).exists())
        self.assertFalse(ResourceChangeLog.objects.filter(action="deleted").exists())

    @patch("mappings.views.remove_h3c_nat_mapping")
    @patch.object(sync, "_telnet_enabled", return_value=True)
    def test_readback_before_commit(self, enabled, remove):
        config = dict(host="test.invalid", port=23, username="test", password="test",
                      interfaces=["test0"], timeout=1, command_timeout=1)
        with patch.object(sync, "_load_sync_config_from_env", return_value=config), patch.object(
            sync, "_read_snapshot", side_effect=[OUTPUT, OUTPUT.replace(b":80", b":443")]
        ):
            self.client.post(self.url, self.data)
            self.assertTrue(PortMapping.objects.filter(pk=self.target.pk).exists())
            self.assertFalse(ResourceChangeLog.objects.filter(action="deleted").exists())
            self.data["undo_ticket"] = self.client.get(self.url).context["undo_ticket"]
            self.client.post(self.url, self.data)
            self.assertEqual(PortMapping.objects.get().public_port, "443")
            self.assertTrue(ResourceChangeLog.objects.filter(action="deleted").exists())

    def test_command_timeout_rejection_and_save(self):
        from mappings.services import h3c_nat_apply as apply
        cfg = dict(host="test.invalid", port=23, username="test", password="test", timeout=1)
        for replies, error in [
            ([b""], apply.H3CNatApplyError),
            ([b"% Unrecognized command\r\n[test-if]"], apply.H3CNatApplyError),
            ([TimeoutError()], apply.H3CResultUnknown),
            ([b"[test-if]", b"<test>", b""], apply.H3CResultUnknown),
            ([b"[test-if]", b"<test>", b"[Y/N]", b"[Y/N]"], apply.H3CResultUnknown),
            ([b"[test-if]", b"<test>", b"Saved successfully\r\n<test>"], None),
        ]:
            device = fake_session(*replies)
            with patch.object(apply, "_telnet_enabled", return_value=True), patch.object(
                apply, "_load_conn_config", return_value=cfg
            ), patch.object(apply.telnetlib, "Telnet", return_value=device):
                if error:
                    with self.assertRaises(error):
                        apply.remove_h3c_nat_mapping(**self.rule)
                else:
                    apply.remove_h3c_nat_mapping(**self.rule)
            device.close.assert_called_once()
            self.assertEqual(sum(call.args[0].startswith(b"undo ") for call in device.write.call_args_list), 1)
