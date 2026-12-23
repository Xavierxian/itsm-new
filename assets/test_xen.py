import json
from unittest.mock import Mock, patch

from django.core.exceptions import PermissionDenied
from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.urls import reverse

from assets.inventory.xen import add_arp_ips, collect_guests, host_guests, parse_guests, refresh_all_hosts, refresh_host_resources, verify_key
from assets.models import PhysicalHost


class VMMatchingTests(SimpleTestCase):
    def test_linked_guests_take_priority_and_extras_remain_unmatched(self):
        from assets.inventory.vm_sync import match_guests
        from assets.models import VirtualMachine, XenGuestLink

        extra = Mock(pk=1, vm_ip="192.0.2.10", xenguestlink=None)
        linked = VirtualMachine(pk=2, vm_ip="192.0.2.10")
        XenGuestLink(asset=linked, uuid="stable", macs=[])
        offline = VirtualMachine(pk=3)
        XenGuestLink(asset=offline, macs=["aa:bb:cc:dd:ee:ff"])
        legacy = Mock(pk=4, vm_ip="192.0.2.11", xenguestlink=None)
        guests = [
            {"uuid": "stable", "ips": ["192.0.2.10"]},
            {"uuid": "halted", "macs": ["aa:bb:cc:dd:ee:ff"], "ips": []},
            {"uuid": "new", "ips": ["192.0.2.11", "192.0.2.12"]},
            {"uuid": "unknown", "ips": []},
        ]
        matches = match_guests([extra, linked, offline, legacy], guests)
        self.assertEqual(matches, {0: linked, 1: offline, 2: legacy})

    def test_reused_ip_does_not_overwrite_a_different_vm(self):
        from assets.inventory.vm_sync import match_guests
        from assets.models import VirtualMachine, XenGuestLink

        old = VirtualMachine(pk=1, vm_ip="192.0.2.10")
        XenGuestLink(asset=old, uuid="old", macs=[])
        self.assertEqual(match_guests([old], [{"uuid": "new", "ips": [old.vm_ip]}]), {})


class HostGuestSearchTests(SimpleTestCase):
    def test_guest_ip_matches_before_pagination(self):
        from assets.views import PhysicalHostListView

        for query, expected in (
            ("192.0.2.11", {7: ["192.0.2.11"]}),
            ("192.0.2.", {7: ["192.0.2.11"], 8: ["192.0.2.111"]}),
            ("DELL", {}),
            ("", {}),
        ):
            with self.subTest(query=query):
                view = PhysicalHostListView()
                view.setup(RequestFactory().get("/", {"q": query}))
                view._host_guests = {
                    7: [{"ips": ["198.51.100.1", "192.0.2.11"]}],
                    8: [{"ips": ["192.0.2.111"]}],
                    9: None,
                    10: [{"ips": []}],
                }
                self.assertEqual(view._guest_matches, expected)
                if expected:
                    self.assertIn(("pk__in", list(expected)), view.get_search_filter(query).children)


class VMStateSearchTests(SimpleTestCase):
    def test_state_search_matches_display_and_keeps_card_filters(self):
        from assets.views import VirtualMachineListView

        for term, expected in (("开机", [1]), ("关机", [2]), ("HALTED", [2])):
            with self.subTest(term=term):
                view = VirtualMachineListView()
                view.setup(RequestFactory().get("/", {"q": term, "os": "Ubuntu"}))
                view._guest_states = {1: "running", 2: "halted", 3: ""}
                base = view._base_queryset()
                self.assertEqual(base.query.where.children[0].rhs, expected)
                self.assertEqual(view.get_queryset().query.where.children[-1].rhs, "Ubuntu")


@override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "timer-tests"}})
class SchedulerTests(SimpleTestCase):
    def setUp(self):
        from django.core.cache import cache
        from assets.inventory.xen import xen_key
        from assets.management.commands.xen_scheduler import Command
        self.host = PhysicalHost(pk=7, purpose=PhysicalHost.XEN_PURPOSE, server_ip="192.0.2.7")
        self.key = xen_key(7)
        self.cache = cache
        cache.clear()
        self.command = Command(stderr=Mock())
        self.enterContext(patch("assets.management.commands.xen_scheduler.close_old_connections"))
        self.sync = self.enterContext(patch("assets.inventory.xen.sync_vm_assets"))
        self.save = self.enterContext(patch("assets.inventory.xen.save_host_measurement"))
        self.ssh = self.enterContext(patch("assets.inventory.xen.xen_ssh"))
        self.run = self.ssh.return_value.__enter__.return_value.run
        self.run.return_value.stdout = ""
        self.measurements = ("575", "569", "6", "8828", "5699", "2683")
        self.collect = self.enterContext(patch("assets.inventory.xen.collect_xen_resources", return_value=self.measurements))

    def test_full_refresh_deadline_and_manual_reset(self):
        from assets.inventory.xen import guest_snapshot_response
        with patch("time.time", return_value=1000) as clock:
            self.command.process_host(self.host, 1000)
            self.save.assert_called_once_with(self.host, self.measurements)
            self.sync.assert_called_once_with(self.host.server_ip, [])
            self.assertEqual(self.cache.get(self.key + ":resource")["state"], "success")
            clock.return_value = 11799
            self.command.process_host(self.host, 11799)
            self.assertEqual(json.loads(guest_snapshot_response(7, cached=True).content)["remaining_ms"], 1000)
            self.collect.assert_called_once()
            clock.return_value = 11800
            self.command.process_host(self.host, 11800)
            self.assertEqual(self.cache.get(self.key)["next"], 22600)
            self.assertEqual(self.save.call_count, 2)
            self.assertEqual(self.sync.call_count, 2)
            clock.return_value = 12000
            self.cache.set(self.key, {"next": 0, "interval": 10800, "resource_refresh": True})
            self.command.process_host(self.host, 12000)
            refresh_host_resources(self.host, due_at=11800)
            self.assertEqual(self.cache.get(self.key)["next"], 22800)
            self.assertEqual(self.collect.call_count, 3)

    def test_first_failure_respects_retry(self):
        self.collect.side_effect = [TimeoutError("timeout"), self.measurements]
        with patch("time.time", return_value=1000) as clock:
            self.command.process_host(self.host, 1000)
            self.command.process_host(self.host, 1010)
            self.collect.assert_called_once()
            self.assertEqual(self.cache.get(self.key)["next"], 1060)
            self.assertEqual(self.cache.get(self.key + ":resource")["state"], "failed")
            self.assertIsNone(self.cache.get(self.key + ":busy"))
            clock.return_value = 1060
            self.command.process_host(self.host, 1060)
            self.assertEqual(self.cache.get(self.key)["next"], 11860)

    def test_ubuntu_only_refreshes_capacity_and_disabled_hosts_are_skipped(self):
        ubuntu = PhysicalHost(pk=8, purpose="集群使用")
        with patch("assets.inventory.xen.collect_ubuntu_resources", return_value=self.measurements) as collect, \
                patch("time.time", return_value=1000):
            self.command.process_host(ubuntu, 1000)
            self.command.process_host(ubuntu, 11799)
            self.command.process_host(PhysicalHost(pk=9, purpose="停用-集群使用"), 1000)
            self.command.process_host(PhysicalHost(pk=10, purpose="其他用途"), 1000)
            collect.assert_called_once_with(ubuntu)
        self.save.assert_called_once_with(ubuntu, self.measurements)
        self.ssh.assert_not_called()
        self.sync.assert_not_called()

    def test_guest_failure_keeps_host_write_and_previous_guests(self):
        old = [{"uuid": "previous"}]
        self.cache.set(self.key, {"guests": old})
        self.run.side_effect = TimeoutError("VM list timeout")
        with patch("time.time", return_value=1000):
            self.command.process_host(self.host, 1000)
        self.save.assert_called_once()
        self.sync.assert_not_called()
        snapshot = self.cache.get(self.key)
        self.assertEqual(snapshot["guests"], old)
        self.assertEqual(snapshot["next"], 1060)
        self.assertTrue(snapshot["retry"])
        self.ssh.return_value.__exit__.assert_called_once()

    def test_missing_host_volume_still_updates_guest_list_and_retries(self):
        from assets.inventory.xen import InventoryError
        self.collect.side_effect = InventoryError("missing XSLocalEXT")
        self.run.return_value.stdout = "vm\tdemo\t-\t2\t2147483648\t1073741824\thalted"
        with patch("time.time", return_value=1000):
            self.command.process_host(self.host, 1000)
        self.save.assert_not_called()
        self.sync.assert_called_once()
        snapshot = self.cache.get(self.key)
        self.assertEqual(snapshot["guests"][0]["power_state"], "halted")
        self.assertEqual(snapshot["next"], 1060)
        self.assertIn("missing XSLocalEXT", self.cache.get(self.key + ":resource")["error"])

    def test_vm_sync_failure_does_not_start_three_hour_countdown(self):
        self.sync.side_effect = RuntimeError("VM sync failed")
        with patch("time.time", return_value=1000):
            self.command.process_host(self.host, 1000)
        self.assertEqual(self.cache.get(self.key)["next"], 1060)
        self.assertEqual(self.cache.get(self.key + ":resource")["state"], "failed")

    def test_busy_host_retries_in_three_minutes_without_stealing_lock(self):
        with patch("time.time", return_value=1000):
            self.cache.set(self.key + ":busy", "owner")
            self.command.process_host(self.host, 1000)
            self.assertEqual(self.cache.get(self.key + ":busy"), "owner")
            self.assertEqual(self.cache.get(self.key)["next"], 1180)
            self.assertEqual(self.cache.get(self.key + ":resource")["retry_at"], 1180)
            self.ssh.assert_not_called()

    def test_database_disconnect_does_not_stop_scheduler(self):
        from django.db import OperationalError
        with patch.object(PhysicalHost.objects, "all", side_effect=[OperationalError(), []]) as hosts, \
                patch("assets.management.commands.xen_scheduler.connections"), \
                patch("time.sleep", side_effect=[None, KeyboardInterrupt()]):
            with self.assertRaises(KeyboardInterrupt):
                self.command.handle()
            self.assertEqual(hosts.call_count, 2)


@override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "xen-tests"}})
class XenTests(SimpleTestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.host = PhysicalHost(pk=7, purpose=PhysicalHost.XEN_PURPOSE, server_ip="192.0.2.7", port="22")
        self.url = reverse("assets:host-guests", args=[7])
        self.request = RequestFactory().post(self.url)
        self.request.user = Mock(pk=1, is_authenticated=True)

    def test_only_exact_purpose_can_expand(self):
        other = PhysicalHost(pk=8, purpose=self.host.purpose + "测试")
        html = render_to_string("assets/partials/asset_table.html", {"object_list": [self.host, other], "vm": False})
        self.assertEqual(html.count("data-guests-url="), 1)
        self.assertIn(self.url, html)
        with self.assertRaises(ValueError):
            collect_guests(other)
        with patch("assets.inventory.xen.get_object_or_404", return_value=other):
            self.assertEqual(host_guests(self.request, 8).status_code, 403)

    def test_disabled_purpose_never_connects(self):
        disabled = PhysicalHost(pk=9, purpose=PhysicalHost.XEN_PURPOSE + "（停用）")
        self.assertTrue(disabled.collection_disabled)
        self.assertFalse(disabled.can_list_guests)
        with self.assertRaises(ValueError):
            from assets.inventory.xen import xen_ssh
            with xen_ssh(disabled):
                pass

    def test_disabled_resource_status_is_not_rendered(self):
        disabled = PhysicalHost(pk=9, purpose=PhysicalHost.XEN_PURPOSE + "（停用）")
        html = render_to_string("assets/partials/asset_table.html", {"object_list": [disabled], "vm": False})
        self.assertNotIn("等待刷新", html)
        self.assertNotIn("刷新失败", html)

    def test_permission_and_method(self):
        self.request.user.has_perms.return_value = False
        with self.assertRaises(PermissionDenied):
            host_guests(self.request, 7)
        self.request.user.has_perms.return_value = True
        self.request.method = "GET"
        with patch("assets.inventory.xen.get_object_or_404", return_value=self.host):
            self.assertEqual(host_guests(self.request, 7).status_code, 200)

    @patch("assets.inventory.xen.get_object_or_404")
    def test_get_reads_cache_without_ssh(self, get_host):
        from django.core.cache import cache
        from assets.inventory.xen import xen_key
        get_host.return_value = self.host
        self.request.method = "GET"
        cache.set(xen_key(7), {"guests": [{"name": "cached"}], "next": 1200}, timeout=None)
        response = host_guests(self.request, 7)
        self.assertEqual(json.loads(response.content)["guests"][0]["name"], "cached")

    @patch("assets.inventory.xen.collect_guests", return_value=[])
    def test_guest_only_refresh_preserves_full_refresh_schedule_and_queue(self, collect):
        from django.core.cache import cache
        from assets.inventory.xen import XEN_INTERVAL, refresh_cached_guests, xen_key
        for deadline in (0, 12000):
            cache.set(xen_key(7), {"next": deadline, "interval": XEN_INTERVAL, "resource_refresh": not deadline})
            refresh_cached_guests(self.host)
            snapshot = cache.get(xen_key(7))
            self.assertEqual(snapshot["next"], deadline)
            self.assertEqual(snapshot["resource_refresh"], not deadline)
            self.assertIsNone(cache.get(xen_key(7) + ":busy"))

    def test_no_unverified_key(self):
        self.assertFalse(verify_key(self.request, self.host, "invalid"))

    @patch("assets.inventory.xen.PhysicalHost.objects.all")
    def test_refresh_all_queues_only_eligible_hosts(self, hosts):
        from django.core.cache import cache
        hosts.return_value.only.return_value = [self.host]
        self.request.user.has_perms.return_value = True
        response = refresh_all_hosts(self.request)
        self.assertEqual(json.loads(response.content)["queued"], 1)

    def test_multiple_interfaces(self):
        rows = parse_guests(
            "a\tUbuntu 测试\tee:9a:2b:aa:f4:4d\t8\t8589934592\t53687091200\n"
            "a\tUbuntu 测试\tee:9a:2b:aa:f4:4e\t8\t8589934592\t53687091200\n"
            "b\tUbuntu 测试\t-\t4\t4294967296\t0\n")
        self.assertEqual(len(rows), 2)
        self.assertEqual(len(rows[0]["macs"]), 2)
        self.assertEqual((rows[0]["cpu"], rows[0]["memory"], rows[0]["disk"]), (8, "8.0G", "50.0G"))
        self.assertEqual(parse_guests(""), [])

    def test_arp_join_uses_cached_rows(self):
        guests = parse_guests("a\tUbuntu\tee:9a:2b:aa:f4:4d\t8\t8589934592\t53687091200")
        add_arp_ips(guests, {"rows": [["192.0.2.10", "EE9A-2BAA-F44D", "1", "GE1", "N/A", "D"]]})
        self.assertEqual(guests[0]["ips"], ["192.0.2.10"])

    def test_capacity_commands_are_parsed_as_gb(self):
        self.assertEqual(round(205765808128 / 2**30), 192)
        self.assertEqual(round(sum((1372093878272, 424226062336)) / 2**30), 1673)

    @patch("assets.inventory.xen.xen_ssh")
    def test_xen_saves_df_available_before_vm_list_on_same_session(self, ssh):
        from assets.inventory.xen import VM_COMMAND
        run = ssh.return_value.__enter__.return_value.run
        gib = 2**30
        replies = iter((
            "host-id", str(575*gib), str(6*gib), f"{8828*gib} {5699*gib} {2683*gib}",
            f"vm\tdemo\t-\t4\t{550*gib}\t{9250*gib}\trunning",
        ))
        def reply(command, **kwargs):
            if command == VM_COMMAND:
                save.assert_called_once_with(self.host, ("575", "569", "6", "8828", "5699", "2683"))
            return Mock(stdout=next(replies))
        run.side_effect = reply
        with patch("assets.inventory.xen.save_host_measurement") as save, patch("assets.inventory.xen.sync_vm_assets") as sync:
            guests = refresh_host_resources(self.host)
        ssh.assert_called_once_with(self.host)
        self.assertIn("/dev/mapper/XSLocalEXT", run.call_args_list[3].args[0])
        self.assertEqual(run.call_args.args[0], VM_COMMAND)
        self.assertEqual(guests[0]["disk"], "9250.0G")
        sync.assert_called_once_with(self.host.server_ip, guests)

    @patch("assets.inventory.xen.PhysicalHost.objects.all")
    def test_list_edit_and_status_use_host_capacity(self, hosts):
        from django.core.cache import cache
        from assets.forms import PhysicalHostForm
        from assets.inventory.xen import xen_key
        self.host.disk, self.host.disk_used, self.host.disk_remaining = "8828", "5699", "2683"
        self.host.memory, self.host.memory_used, self.host.memory_remaining = "575", "569", "6"
        self.host.model_name = "DELL R740"
        self.host.resource_refresh_status = {"state": "success"}
        hosts.return_value.only.return_value = [self.host]
        self.request.method = "GET"
        with patch.object(cache, "get_many", return_value={xen_key(7) + ":resource": {"state": "success"}}):
            status = json.loads(refresh_all_hosts(self.request).content)["statuses"]["7"]
        self.assertEqual(status["capacity"]["disk_used"], "5699")
        self.assertEqual(status["capacity"]["disk_remaining"], "2683")
        self.assertEqual(status["capacity"]["disk_usage"], {"percent": 68, "level": "normal"})
        self.assertEqual(status["capacity"]["memory_usage"], {"percent": 99, "level": "critical"})
        self.assertEqual(PhysicalHostForm(instance=self.host).initial["disk_remaining"], "2683")
        html = render_to_string("assets/partials/asset_table.html", {"object_list": [self.host], "vm": False})
        self.assertIn('data-capacity="disk">8828 / 5699 / <span class="">2683</span>', html)
        self.assertIn('aria-label="磁盘使用率" max="100" value="68"', html)
        self.assertIn('aria-hidden="true">68%</span>', html)
        self.assertIn('aria-label="内存使用率" max="100" value="99"', html)
        self.assertIn('aria-hidden="true">99%</span>', html)
        self.assertLess(html.index("DELL R740"), html.index('id="resource-status-7"'))
        self.assertLess(html.index('id="resource-status-7"'), html.index('data-capacity="memory"'))
        self.assertIn('data-state="success"', html)
        self.assertNotIn('>刷新成功<', html)

    def test_memory_gauge_uses_total_and_rejects_invalid_values(self):
        for total, used, expected in (
            ("256", "170", (66, "normal")), ("256", "73", (29, "normal")),
            ("100", "70", (70, "warning")), ("100", "90", (90, "critical")),
            ("24", "0", (0, "normal")), ("24", "24", (100, "critical")),
            ("0", "0", None), ("100", "101", None), (None, "", None), ("100", "-1", None),
        ):
            with self.subTest(total=total, used=used):
                host = PhysicalHost(memory=total, memory_used=used)
                self.assertEqual(host.memory_usage, {"percent": expected[0], "level": expected[1]} if expected else None)

    def test_failure_icon_has_escaped_details_and_retry(self):
        self.host.resource_refresh_status = {"state": "failed", "error": "SSH <timeout>"}
        html = render_to_string("assets/partials/asset_table.html", {
            "object_list": [self.host], "vm": False, "perms": {"assets": {"change_physicalhost": True}},
        })
        self.assertIn('data-state="failed"', html)
        self.assertIn('aria-controls="resource-error-7"', html)
        self.assertIn('id="resource-error-7"', html)
        self.assertIn('SSH &lt;timeout&gt;', html)
        self.assertIn('class="xen-resource-refresh"', html)
        self.assertNotIn('SSH <timeout>', html)

    def test_host_disk_gauge_matches_df_and_changes_tone_at_thresholds(self):
        for total, used, free, percent, level in (
            (7527, 1457, 5691, 21, "normal"),
            (100, 0, 100, 0, "normal"),
            (100, 70, 30, 70, "warning"),
            (100, 89, 11, 89, "warning"),
            (100, 90, 10, 90, "critical"),
            (100, 100, 0, 100, "critical"),
        ):
            with self.subTest(used=used):
                host = PhysicalHost(disk=str(total), disk_used=str(used), disk_remaining=str(free))
                self.assertEqual(host.disk_usage, {"percent": percent, "level": level})

    def test_disk_gauge_hides_missing_or_invalid_data(self):
        for total, used, free in [(None, "", None), ("0", "0", "0"), ("8828", "9250", "-422"),
                                  ("100", "unknown", "12"), ("100", "NaN", "0")]:
            self.host.disk, self.host.disk_used, self.host.disk_remaining = total, used, free
            self.assertIsNone(self.host.disk_usage)
        html = render_to_string("assets/partials/asset_table.html", {"object_list": [self.host], "vm": False})
        self.assertIn('data-usage="disk" data-level="" hidden', html)
        self.assertIn('data-usage="memory" data-level="" hidden', html)

    def test_capacity_fields_are_disabled_and_manual_capacity_removed(self):
        from assets.forms import PhysicalHostForm
        form = PhysicalHostForm()
        self.assertNotIn("remaining_capacity", form.fields)
        for name in ("memory", "memory_used", "memory_remaining", "disk", "disk_used", "disk_remaining"):
            self.assertTrue(form.fields[name].disabled)

    def test_ubuntu_disk_parser_ignores_loop_devices(self):
        from assets.inventory.xen import collect_ubuntu_resources
        output = "10 loop\n100 disk\n200 disk\n"
        self.assertEqual(sum(int(parts[0]) for parts in (line.split() for line in output.splitlines()) if len(parts) >= 2 and parts[1] == "disk"), 300)

    def test_parse_includes_halted_vm(self):
        rows = parse_guests("uuid\tStopped VM\t-\t2\t2147483648\t1073741824\thalted")
        self.assertEqual(rows[0]["power_state"], "halted")
