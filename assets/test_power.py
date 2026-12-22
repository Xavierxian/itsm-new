from unittest.mock import Mock, patch
from uuid import uuid4

from django.core.exceptions import PermissionDenied
from django.core.cache.backends.locmem import LocMemCache
from django.test import RequestFactory, SimpleTestCase
from django.urls import reverse

from assets.inventory.power import guest_power, xen_key
from assets.models import PhysicalHost


class PowerTests(SimpleTestCase):
    def setUp(self):
        self.host = PhysicalHost(pk=7, purpose=PhysicalHost.XEN_PURPOSE, server_ip="192.0.2.7")
        self.uid = str(uuid4())
        self.guest = dict(uuid=self.uid, name="demo", power_state="running")
        self.snapshot = {"guests": [self.guest], "next": 1234}
        for name in ("cache", "xen_ssh", "get_object_or_404", "log_operation"):
            mock = self.enterContext(patch("assets.inventory.power." + name))
            setattr(self, name, mock)
        locks = LocMemCache(self.uid, {})
        self.cache.get.side_effect = lambda key: self.snapshot if key == xen_key(7) else locks.get(key)
        self.cache.add.side_effect = locks.add
        self.cache.delete.side_effect = locks.delete
        self.get_object_or_404.return_value = self.host
        self.ssh = self.xen_ssh.return_value.__enter__.return_value

    def submit(self, action="shutdown", allowed=True):
        url = reverse("assets:guest-power", args=[7])
        req = RequestFactory().post(url, dict(action=action, uuid=self.uid, name="demo", host=self.host.server_ip))
        req.user = Mock(is_authenticated=True)
        req.user.has_perms.return_value = allowed
        return guest_power(req, 7)

    def test_permissions_and_busy(self):
        with self.assertRaises(PermissionDenied):
            self.submit(allowed=False)
        self.cache.add(f"xen:power:{self.uid}", "other")
        self.assertEqual(self.submit().status_code, 409)
        self.xen_ssh.assert_not_called()

    def test_wrong_target_and_force_rejected(self):
        self.assertEqual(self.submit("force").status_code, 400)
        self.assertEqual(self.submit("reboot").status_code, 400)
        self.ssh.run.return_value.stdout = str(uuid4())
        self.assertEqual(self.submit().status_code, 409)
        self.assertEqual(self.ssh.run.call_count, 1)
        self.cache.delete.assert_called_once()

    def test_transitions(self):
        for action, before, after in (("start", "halted", "running"), ("shutdown", "running", "halted"),
                                      ("force_reboot", "running", "running")):
            self.guest["power_state"] = before
            self.ssh.run.side_effect = [Mock(stdout=s, exit_status=0) for s in (self.uid, before, "", after)]
            self.assertEqual(self.submit(action).status_code, 200)
            cmd = self.ssh.run.call_args_list[-2].args[0]
            if action == "force_reboot":
                self.assertTrue(cmd.startswith(f"xe vm-reboot --force uuid={self.uid} "))
                self.assertIn("power-state=running", cmd)
            else:
                self.assertIn(f"xe vm-{action} uuid={self.uid}", cmd)
                self.assertNotIn("force", cmd)
            self.assertEqual(self.guest["power_state"], after)
            self.assertEqual(self.snapshot["next"], 1234)
            self.assertEqual(self.log_operation.call_args.kwargs["result"], "success")

    def test_reboot_failure_even_if_still_running(self):
        self.ssh.run.side_effect = [Mock(stdout=self.uid), Mock(stdout="running"),
                                    Mock(exit_status=1), Mock(stdout="running")]
        self.assertEqual(self.submit("force_reboot").status_code, 409)
        self.assertEqual(self.ssh.run.call_count, 4)
        self.assertEqual(self.log_operation.call_args.kwargs["result"], "failed")

    def test_overlapping_shutdowns_on_same_host(self):
        first, second = self.uid, str(uuid4())
        self.snapshot["guests"].append(dict(self.guest, uuid=second))

        def run(cmd, **kwargs):
            if "vm-list" in cmd:
                return Mock(stdout=self.uid)
            if "vm-shutdown" in cmd:
                if self.uid == first:
                    self.assertEqual(self.submit().status_code, 409)
                    self.uid = second
                    self.assertEqual(self.submit().status_code, 200)
                    self.uid = first
                return Mock(exit_status=0)
            return Mock(stdout="running" if kwargs["timeout"] == 8 else "halted")

        self.ssh.run.side_effect = run
        self.assertEqual(self.submit().status_code, 200)
        self.assertEqual([g["power_state"] for g in self.snapshot["guests"]], ["halted", "halted"])

    def test_unconfirmed_shutdown_never_forces(self):
        self.ssh.run.side_effect = [Mock(stdout=s) for s in (self.uid, "running", "", "running")]
        self.assertEqual(self.submit().status_code, 409)
        self.assertEqual(self.ssh.run.call_count, 4)
        self.assertEqual(self.log_operation.call_args.kwargs["result"], "failed")
