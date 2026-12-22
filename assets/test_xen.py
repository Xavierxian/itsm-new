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
        self.host = PhysicalHost(pk=7, purpose=PhysicalHost.XEN_PURPOSE)
        self.key = xen_key(7)
        self.cache = cache
        cache.clear()
        self.command = Command(stderr=Mock())
        self.enterContext(patch("assets.management.commands.xen_scheduler.close_old_connections"))
        self.enterContext(patch("assets.inventory.xen.sync_vm_assets"))
        self.collect = self.enterContext(patch("assets.inventory.xen.collect_guests", return_value=[]))

    def test_deadline_and_manual_reset(self):
        from assets.inventory.xen import refresh_cached_guests, guest_snapshot_response
        with patch("time.time", return_value=1000) as clock:
            self.command.process_host(self.host, 1000)
            clock.return_value = 11799
            self.command.process_host(self.host, 11799)
            self.assertEqual(json.loads(guest_snapshot_response(7, cached=True).content)["remaining_ms"], 1000)
            self.collect.assert_called_once()
            clock.return_value = 11800
            self.command.process_host(self.host, 11800)
            self.assertEqual(self.cache.get(self.key)["next"], 22600)
            clock.return_value = 12000
            refresh_cached_guests(self.host)
            refresh_cached_guests(self.host, due_at=11800)
            self.assertEqual(self.cache.get(self.key)["next"], 22800)
            self.assertEqual(self.collect.call_count, 3)

    def test_first_failure_respects_retry(self):
        self.collect.side_effect = [TimeoutError(), []]
        with patch("time.time", return_value=1000) as clock:
            self.command.process_host(self.host, 1000)
            self.command.process_host(self.host, 1010)
            self.collect.assert_called_once()
            self.assertEqual(self.cache.get(self.key)["next"], 1060)
            self.assertIsNone(self.cache.get(self.key + ":resource"))
            clock.return_value = 1060
            self.command.process_host(self.host, 1060)
            self.assertEqual(self.cache.get(self.key)["next"], 11860)

    def test_database_disconnect_does_not_stop_scheduler(self):
        from django.db import OperationalError
        with patch.object(PhysicalHost.objects, "all", side_effect=[OperationalError(), []]) as hosts, \
                patch("assets.management.commands.xen_scheduler.connections"), \
                patch("time.sleep", side_effect=[None, KeyboardInterrupt()]):
            with self.assertRaises(KeyboardInterrupt):
                self.command.handle()
            self.assertEqual(hosts.call_count, 2)


class XenTests(SimpleTestCase):
    def setUp(self):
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
    def test_refresh_writes_three_hour_deadline_and_releases_lock(self, collect):
        from django.core.cache import cache
        from assets.inventory.xen import XEN_INTERVAL, refresh_cached_guests, xen_key
        refresh_cached_guests(self.host)
        snapshot = cache.get(xen_key(7))
        self.assertEqual(snapshot["interval"], 10800)
        self.assertGreaterEqual(snapshot["next"] - snapshot["updated"], XEN_INTERVAL - 1)
        self.assertIsNone(cache.get(xen_key(7) + ":busy"))

    def test_no_unverified_key(self):
        self.assertFalse(verify_key(self.request, self.host, "invalid"))

    @patch("assets.inventory.xen.collect_host_snapshot", return_value=([], "576", "100", "476", "8000", "2000", "6000"))
    def test_resource_refresh_updates_database(self, collect):
        with patch.object(self.host, "save") as save:
            refresh_host_resources(self.host)
        self.assertEqual((self.host.memory, self.host.memory_used, self.host.memory_remaining, self.host.disk, self.host.disk_used, self.host.disk_remaining), ("576", "100", "476", "8000", "2000", "6000"))
        save.assert_called_once_with(update_fields=["memory", "memory_used", "memory_remaining", "disk", "disk_used", "disk_remaining"])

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

    def test_xen_disk_source_is_xslocalext(self):
        output = "2789783371776 1792549724160 855513989120"
        self.assertEqual([int(value) for value in output.split()], [2789783371776, 1792549724160, 855513989120])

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
