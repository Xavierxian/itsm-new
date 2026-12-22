from unittest.mock import Mock, patch

from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.urls import resolve, reverse

from core.arp import ArpError, arp_key, arp_view, parse_arp, refresh_arp


@override_settings(STORAGES={"staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}})
class ArpTests(SimpleTestCase):
    def setUp(self):
        self.addCleanup(cache.delete_many, [arp_key(), arp_key() + ":next"])
        self.request = RequestFactory().post(reverse("core:arp"))
        self.request.resolver_match = resolve(self.request.path)
        self.request.user = Mock(username="tester", is_authenticated=True, is_superuser=False)

    @patch("core.arp.read_arp")
    def test_permission_before_connection(self, read):
        self.request.user.has_perms.return_value = False
        with self.assertRaises(PermissionDenied):
            arp_view(self.request)
        read.assert_not_called()
        self.request.user.has_perms.assert_called_once_with(("core.view_arpconnection",))

    @patch("core.context_processors.get_access_ips", return_value=("", "", "local"))
    @patch("core.arp.read_arp")
    def test_table(self, read, ips):
        self.request.user.has_perm.return_value = True
        read.return_value = (
            "IP Address  MAC Address  VLAN ID  Interface  Aging Type\n"
            "192.0.2.1  0011-2233-4455  12  GE1/0/1  N/A  D\n"
        )
        self.assertEqual(arp_view(self.request).status_code, 302)
        self.request.method = "GET"
        response = arp_view(self.request)
        read.assert_called_once()
        self.assertContains(response, "网络管理")
        self.assertContains(response, "0011-2233-4455")
        self.assertIn("no-store", response["Cache-Control"])

    @patch("core.arp.read_arp", return_value="IP Address  MAC Address")
    @patch("core.context_processors.get_access_ips", return_value=("", "", "local"))
    def test_only_successful_refresh_restarts_countdown(self, ips, read):
        with patch("core.arp.time.time", return_value=100000):
            refresh_arp(scheduled=True)
        self.request.method = "GET"
        for elapsed in (60, 180):
            with patch("core.arp.time.time", return_value=100000 + elapsed):
                response = arp_view(self.request)
                self.assertContains(response, f'data-remaining-ms="{(600 - elapsed) * 1000}"')
        with patch("core.arp.time.time", return_value=100180):
            self.request.method = "POST"
            self.assertEqual(arp_view(self.request).status_code, 302)
            self.request.method = "GET"
            self.assertContains(arp_view(self.request), 'data-remaining-ms="600000"')
        with patch("core.arp.time.time", return_value=100600):
            refresh_arp(scheduled=True)
            self.assertEqual(read.call_count, 2)
            self.assertContains(arp_view(self.request), 'data-remaining-ms="180000"')
        with patch("core.arp.time.time", return_value=100780):
            refresh_arp(scheduled=True)
            self.assertEqual(read.call_count, 3)

    def test_invalid_output(self):
        with self.assertRaises(ArpError):
            parse_arp("Unrecognized command")

    @patch("core.arp.read_arp")
    def test_scheduled_dedup_and_failed_manual_refresh(self, read):
        read.return_value = "IP Address  MAC Address\n192.0.2.1  0011-2233-4455  12  GE1  10  D"
        refresh_arp(scheduled=True)
        refresh_arp(scheduled=True)
        read.assert_called_once()
        previous = cache.get(arp_key())
        deadline = cache.get(arp_key() + ":next")
        read.side_effect = ArpError("timeout")
        with self.assertRaises(ArpError):
            refresh_arp()
        self.assertEqual(cache.get(arp_key()), {**previous, "error": "timeout"})
        self.assertEqual(cache.get(arp_key() + ":next"), deadline)
