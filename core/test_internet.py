import hashlib
import os
import time
from contextlib import nullcontext
from datetime import timedelta
from io import StringIO
from unittest.mock import Mock, patch

import requests
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.core.management import call_command, CommandError
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.urls import resolve, reverse
from django.utils import timezone

from core.internet import internet_view
from core.sangfor_console import LoginError, assemble_pages, console_url, parse_row, snapshot_key, verified_key
from core.sangfor import ACClient, ACError, STATUS


CONFIG = {"SANGFOR_AC_URL": "https://ac.example.test:9999", "SANGFOR_AC_SECRET": "fixture-key",
          "SANGFOR_AC_WEB_URL": "", "SANGFOR_AC_WEB_USERNAME": "", "SANGFOR_AC_WEB_PASSWORD": "",
          "SANGFOR_AC_WEB_CERT_SHA256": ""}
CACHE = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "ac-tests"}}
WEB = {"SANGFOR_AC_WEB_URL": "https://ac.example.test/index.php", "SANGFOR_AC_WEB_USERNAME": "readonly",
       "SANGFOR_AC_WEB_PASSWORD": "fixture-password"}
RECORD = {"登录名(显示名)": "user(示例)", "所属组": "/总部/研发", "IP地址": "192.0.2.10", "终端类型": "PC(Windows PC)",
          "认证方式": "密码认证", "登录时间/冻结时间": "2026-12-23 12:00:00登录", "在线时长": "1小时02分03秒"}


@override_settings(CACHES=CACHE, REDIS_URL="mock")
@patch.dict(os.environ, {**CONFIG, **WEB})
class ConsoleTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    def test_reject_other_hosts_and_invalid_certificate_pin(self):
        for url in ("http://ac.example.test", "https://elsewhere.test/login", "https://u:p@ac.example.test"):
            with patch.dict(os.environ, SANGFOR_AC_WEB_URL=url), self.assertRaises(ACError):
                console_url()
        with patch.dict(os.environ, SANGFOR_AC_WEB_CERT_SHA256="invalid"), self.assertRaises(ACError):
            verified_key(None)

    def test_page_integrity_and_multiple_devices(self):
        second = {**RECORD, "IP地址": "192.0.2.11"}
        first = (1, 1, 2, [RECORD])
        rows = assemble_pages([first, (2, 2, 2, [second])])
        self.assertEqual([r["ip"] for r in rows], ["192.0.2.10", "192.0.2.11"])
        self.assertEqual(rows[0]["show_name"], "示例")
        self.assertEqual(assemble_pages([(1, 0, 0, [])]), [])
        for pages in ([], [first], [first, (2, 2, 2, [RECORD])], [first, (2, 2, 3, [second])],
                      [first, (3, 3, 2, [second])], [(1, 2, 2, [RECORD])], [(1, 1, 1, [{}])]):
            with self.assertRaises(ACError):
                assemble_pages(pages)

    def test_scheduler_preserves_complete_snapshot_and_masks_failures(self):
        target = "core.management.commands.ac_online_scheduler."
        self.enterContext(patch(target + "console_page", side_effect=lambda: nullcontext(Mock())))
        login = self.enterContext(patch(target + "login"))
        read = self.enterContext(patch(target + "read_pages", return_value=[(1, 1, 1, [RECORD])]))
        messages = StringIO()
        def run():
            call_command("ac_online_scheduler", once=True, stdout=messages, stderr=messages)
        run()
        snapshot = cache.get(snapshot_key())
        self.assertEqual(len(snapshot["rows"]), 1)
        next_run = cache.get(snapshot_key() + ":next")
        self.assertAlmostEqual(next_run - snapshot["updated"].timestamp(), 300, delta=2)
        with patch("time.time", return_value=time.time() + 295):
            self.assertEqual(cache.get(snapshot_key() + ":next"), next_run)
        read.side_effect = RuntimeError("fixture-password")
        with self.assertRaises(CommandError):
            run()
        self.assertEqual(cache.get(snapshot_key()), snapshot)
        self.assertNotIn("fixture-password", messages.getvalue())
        self.assertNotIn("fixture-password", cache.get(snapshot_key() + ":error"))
        login.side_effect = LoginError("请核对只读账号")
        with self.assertRaises(CommandError) as error:
            run()
        self.assertEqual(error.exception.returncode, 4)
        self.assertIsNone(cache.get(snapshot_key() + ":busy"))

    def test_restarts_partial_read_in_same_session_only_once(self):
        from core.management.commands.ac_online_scheduler import Command
        from playwright.sync_api import TimeoutError as BrowserTimeout

        page = Mock()
        page.locator.return_value.count.return_value = 1
        command = Command(stderr=StringIO())
        with patch("core.management.commands.ac_online_scheduler.read_pages") as read:
            read.side_effect = [[(1, 1, 2, [RECORD])], [(1, 1, 1, [RECORD])]]
            self.assertEqual(len(command.collect(page, False)), 1)
            read.assert_called_with(page, refresh=True)
            read.reset_mock()
            read.side_effect = BrowserTimeout("timeout")
            with self.assertRaises(BrowserTimeout):
                command.collect(page, True)
            self.assertEqual(read.call_count, 2)
            read.reset_mock()
            page.locator.return_value.count.return_value = 0
            with self.assertRaises(BrowserTimeout):
                command.collect(page, True)
            self.assertEqual(read.call_count, 1)


@override_settings(CACHES=CACHE)
@patch.dict(os.environ, CONFIG)
class ClientTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    @patch("core.sangfor.requests.Session.request")
    def test_signing_and_fixed_read_methods(self, request):
        request.return_value = Mock(status_code=200, json=Mock(return_value={"code": 0, "data": []}))
        client = ACClient()
        client.query("account", {"name": "a & b", "_method": "DELETE"})
        client.query("search", {"search_type": "user", "search_value": "陈"})
        get, post = request.call_args_list
        self.assertEqual(get.args, ("GET", CONFIG["SANGFOR_AC_URL"] + "/v1/user"))
        self.assertEqual(get.kwargs["params"]["name"], "a & b")
        self.assertNotIn("_method", get.kwargs["params"])
        self.assertEqual(post.args[0], "POST")
        self.assertEqual(post.kwargs["params"], {"_method": "GET"})
        self.assertEqual(post.kwargs["json"]["search_value"], "陈")
        self.assertFalse(post.kwargs["allow_redirects"])
        self.assertEqual(post.kwargs["headers"]["Accept-Language"], "zh-CN")
        signatures = [get.kwargs["params"], post.kwargs["json"]]
        self.assertNotEqual(signatures[0]["random"], signatures[1]["random"])
        for auth in signatures:
            self.assertEqual(auth["md5"], hashlib.md5(("fixture-key" + auth["random"]).encode()).hexdigest())
        self.assertNotIn("fixture-key", repr(request.call_args_list))
        with self.assertRaises(KeyError):
            client.query("bindinfo")

    @patch("core.sangfor.requests.Session.request")
    def test_errors_do_not_leak(self, request):
        request.side_effect = [
            requests.Timeout("fixture-key"), requests.ConnectionError("fixture-key"),
            Mock(status_code=302), Mock(status_code=200, json=Mock(return_value={"code": 1, "message": "fixture-key"})),
            Mock(status_code=200, json=Mock(return_value={"code": 0, "data": None})),
        ]
        for _ in range(5):
            with self.assertRaises(ACError) as error:
                ACClient().query("online")
            self.assertNotIn("fixture-key", str(error.exception))

    @override_settings(ALLOW_INSECURE_UPSTREAM_HTTP=False)
    def test_reject_untrusted_address_formats(self):
        for url in ("http://ac.test", "https://user:pass@ac.test", "https://ac.test?m=1", "file:///"):
            with patch.dict(os.environ, SANGFOR_AC_URL=url), self.assertRaises(ACError):
                ACClient()

    @patch("core.sangfor.requests.Session.request")
    def test_ac_12_empty_search_and_unavailable_api(self, request):
        request.side_effect = [
            Mock(status_code=200, json=Mock(return_value={"code": 0, "data": {}})),
            Mock(status_code=200, json=Mock(return_value={"code": 1, "message": "用户不存在"})),
            Mock(status_code=404),
        ]
        client = ACClient()
        self.assertEqual(client.query("search", {"search_type": "user", "search_value": "missing"})[0], [])
        with self.assertRaisesRegex(ACError, "设备未找到该用户"):
            client.query("account", {"name": "missing"})
        with self.assertRaisesRegex(ACError, "/v1/online-users.*404"):
            client.query("online")

    @patch.object(ACClient, "_read", return_value=[])
    def test_expensive_query_cache_per_filter_and_device(self, read):
        client = ACClient()
        for _ in range(2):
            client.query("user-rank", {"filter": {"top": 20}})
        client.query("user-rank", {"filter": {"top": 10}})
        with patch.dict(os.environ, SANGFOR_AC_SECRET="new-key"):
            ACClient().query("user-rank", {"filter": {"top": 20}})
        self.assertEqual(read.call_count, 3)


@override_settings(CACHES=CACHE, STORAGES={"staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}})
class InternetPageTests(SimpleTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, CONFIG))
        cache.clear()
        self.factory = RequestFactory()
        self.user = Mock(username="tester", is_authenticated=True, is_superuser=False)
        self.user.has_perm.return_value = True
        self.user.has_perms.return_value = True
        self.path = reverse("core:internet")
        self.enterContext(patch("core.context_processors.get_access_ips", return_value=("", "", "local")))
        with patch.object(ACClient, "_read", return_value="AC 13.0.117"):
            ACClient().query("version")
        self.read = self.enterContext(patch.object(ACClient, "_read"))

    def page(self, **query):
        request = self.factory.get(self.path, query)
        request.resolver_match = resolve(self.path)
        request.user = self.user
        return internet_view(request)

    def test_permission_configuration_and_no_writes(self):
        self.user.has_perms.return_value = False
        with self.assertRaises(PermissionDenied):
            self.page()
        self.user.has_perms.assert_called_once_with(("core.view_internetaccess",))
        self.user.has_perms.return_value = True
        with patch.dict(os.environ, SANGFOR_AC_SECRET=""):
            response = self.page()
            self.assertContains(response, "SANGFOR_AC_SECRET")
            self.assertContains(response, "上网管理")
            self.assertNotContains(response, "BindInfo")
            self.assertIn("no-store", response["Cache-Control"])
        request = self.factory.post(self.path)
        request.user = self.user
        self.assertEqual(internet_view(request).status_code, 405)
        self.read.assert_not_called()

    def test_overview_partial_failure(self):
        cache.clear()
        def device(key, payload):
            if key == "sys-time":
                raise ACError("设备超时")
            return {"throughput": {"unit": "bytes", "send": 1024, "recv": 0}, "cpu-usage": 0,
                    "insidelib": [{"name": "病毒库", "is_expired": 1}], "log": {"block": 0, "record": 125},
                    "version": "AC 12", "flux-units": {"flux_prefix": 1024}}.get(key, 20)
        self.read.side_effect = device
        response = self.page(interface="eth1")
        self.assertEqual({c.args[0] for c in self.read.call_args_list}, set(STATUS))
        self.read.assert_any_call("throughput", {"filter": {"unit": "bytes", "interface": "eth1"}})
        for text in ("设备超时", "AC 12", "0%", "1 KB/s", "0 B/s", "病毒库", "已过期", "125"):
            self.assertContains(response, text)
        self.assertNotContains(response, "fixture-key")
        self.assertContains(response, 'href="?tab=online"')
        self.assertContains(response, 'href="?tab=flow"')

    def test_ac_12_device_manual_and_bookmarks(self):
        cache.clear()
        self.read.side_effect = lambda key, payload: {
            "version": "AC12.0.14 Build 123", "online-user": 456, "bandwidth-usage": 31,
            "log": {}, "insidelib": [], "throughput": {}, "flux-units": {},
        }.get(key, 0)
        response = self.page()
        for label in ("在线用户数", "456", "带宽", "31%", "用户流量排行", "应用流量排行", "用户与组", "上网策略"):
            self.assertContains(response, label)
        self.assertNotContains(response, 'href="?tab=online"')
        self.assertNotContains(response, 'href="?tab=flow"')
        self.assertEqual(self.read.call_count, len(STATUS))
        self.read.reset_mock()
        for tab in ("online", "flow"):
            self.assertRedirects(self.page(tab=tab), self.path, fetch_redirect_response=False)
        self.read.assert_not_called()

    def test_ac_12_account_avoids_unavailable_flow_queries(self):
        cache.clear()
        self.read.side_effect = lambda key, payload: {
            "version": "AC 12.0.14", "account": [{"name": "u1"}], "user-net": ["办公策略"],
            "search": [{"name": "u1"}],
        }[key]
        response = self.page(tab="directory", kind="account", q="u1")
        self.assertContains(response, "办公策略")
        self.assertNotContains(response, "流控")
        self.assertEqual({c.args[0] for c in self.read.call_args_list}, {"version", "account", "user-net"})
        response = self.page(tab="directory", kind="user", q="u1")
        self.assertContains(response, "查看用户上网策略")
        self.assertNotContains(response, "流控")

    def test_rank_links_search_directory_by_ip_name_or_group(self):
        self.read.return_value = [{"name": "192.0.2.5", "ip": "192.0.2.5", "group": "/ops"}]
        response = self.page(tab="user-rank")
        self.assertContains(response, "kind=ip&amp;q=192.0.2.5")
        self.assertContains(response, "kind=group&amp;q=%2Fops")
        self.read.return_value = [{"user_data": {"data": [{"user": "a&b", "ip": "192.0.2.5", "grp": "/ops"}]}}]
        response = self.page(tab="app-rank")
        self.assertContains(response, "kind=user&amp;q=a%26b")
        self.assertContains(response, "kind=group&amp;q=%2Fops")

    def test_version_failure_leaves_common_tabs_usable(self):
        cache.clear()
        self.read.side_effect = [ACError("设备超时"), [{"policy_info": {"name": "办公策略"}}]]
        response = self.page(tab="network")
        self.assertContains(response, "办公策略")
        self.assertNotContains(response, 'href="?tab=flow"')

    def test_online_filter_and_limit(self):
        self.read.return_value = {"count": 112, "users": [
            {"name": f"u{i}", "ip": "192.0.2.1", "login_time": 1526352600,
             "terminal": 2, "authway": 3, "online_time": 90000} for i in range(100)]}
        response = self.page(tab="online", kind="ip", q="192.0.2.1", terminal="pc", status="active", page=2)
        self.read.assert_called_once_with("online", {"status": "active", "terminal": "pc",
                                                    "filter": {"type": "ip", "value": ["192.0.2.1"]}})
        for text in ("112 位", "上限 100", "u20", "单点登录", "1 天 01:00:00", "第 2 / 5 页"):
            self.assertContains(response, text)

    @patch.dict(os.environ, WEB)
    def test_console_refresh_interval_and_stale_warning(self):
        for age, delayed in ((301, False), (391, True)):
            with self.subTest(age=age):
                cache.set(snapshot_key(), {"rows": [parse_row(RECORD)], "updated": timezone.now() - timedelta(seconds=age)})
                response = self.page(tab="online")
                self.assertContains(response, 'data-ac-refresh-minutes="5"')
                self.assertContains(response, "每 5 分钟同步")
                self.assertEqual("同步已延迟" in response.content.decode(), delayed)
                self.assertFalse(cache.get(snapshot_key() + ":request"))
        self.read.assert_not_called()
        self.read.return_value = []
        self.assertNotContains(self.page(tab="user-rank"), "data-ac-refresh-minutes")

    @patch.dict(os.environ, WEB)
    def test_console_list_search_refresh_and_permissions(self):
        cache.clear()
        rows = [parse_row(RECORD), parse_row({**RECORD, "IP地址": "192.0.2.11", "登录名(显示名)": "192.0.2.11",
                                              "登录时间/冻结时间": "2026-12-23 12:00:00冻结", "终端类型": "正在识别"})]
        cache.set(snapshot_key(), {"rows": rows, "updated": timezone.now()})
        for args in ({"q": "示例"}, {"q": "192.0.2.10"}, {"terminal": "pc"}, {"status": "active"}):
            response = self.page(tab="online", **args)
            self.assertContains(response, "user（示例）")
            self.assertContains(response, "1小时02分03秒")
            self.assertNotContains(response, "192.0.2.11")
            self.assertNotContains(response, "fixture-password")
        cache.set(snapshot_key() + ":error", "上次读取失败")
        response = self.page(tab="online", status="frozen", refresh=1)
        self.assertContains(response, "上次读取失败")
        self.assertContains(response, "192.0.2.11")
        self.assertNotContains(response, "user（示例）")
        self.assertTrue(cache.get(snapshot_key() + ":request"))
        self.read.assert_not_called()
        self.user.has_perms.return_value = False
        with self.assertRaises(PermissionDenied):
            self.page(tab="online")

    def test_rank_drill_down(self):
        self.read.return_value = [{"name": "u1", "status": False, "detail": {"data": [{"app": "视频"}]}}]
        response = self.page(tab="user-rank", line="3", top=10, kind="users", q="a，b")
        self.read.assert_called_once_with("user-rank", {"filter": {"top": 500, "line": "3", "users": ["a", "b"]}})
        self.assertContains(response, "视频")
        self.assertContains(response, "已冻结")
        self.read.return_value = [{"app": "视频", "user_data": {"count": 1, "data": [{"user": "user-test"}]}}]
        self.assertContains(self.page(tab="app-rank", q="/运营"), "user-test")
        self.read.assert_called_with("app-rank", {"filter": {"top": 500, "line": "0", "groups": ["/运营"]}})

    def test_rank_sort_before_limit_and_pagination(self):
        for tab, name_key in (("user-rank", "name"), ("app-rank", "app")):
            with self.subTest(tab=tab):
                cache.clear()
                self.read.side_effect = lambda key, payload: "AC12.0.14" if key == "version" else [
                    {name_key: f"rank-{i:02}", "up": 100 - i, "down": str(i)} for i in range(1, 25)
                ]
                filters = dict(tab=tab, line=3, kind="groups", q="/ops", size=10, top=12)
                first = self.page(**filters)
                self.assertContains(first, 'aria-sort="descending"', count=1)
                self.assertContains(first, 'name="sort" value="down"')
                self.assertContains(first, "rank-24")
                self.assertNotContains(first, "rank-01")
                self.assertLess(first.content.index(b"rank-24"), first.content.index(b"rank-15"))
                second = self.page(**filters, page=2)
                self.assertContains(second, "rank-14")
                self.assertContains(second, "rank-13")
                self.assertNotContains(second, "rank-12")
                self.assertContains(second, f'?tab={tab}&amp;line=3&amp;kind=groups&amp;q=%2Fops&amp;size=10&amp;top=12&amp;sort=up"')
                up = self.page(**filters, sort="up")
                self.assertContains(up, 'name="sort" value="up"')
                self.assertContains(up, "sort=up&amp;page=2")
                self.assertContains(up, "sort=up&amp;refresh=1")
                self.assertLess(up.content.index(b"rank-01"), up.content.index(b"rank-10"))
                self.assertNotContains(up, "rank-24")
                self.assertContains(self.page(**filters, sort="up", page=2), "rank-12")
                self.assertContains(self.page(**filters, sort="down"), "rank-24")

    def test_rank_detail_follows_selected_direction(self):
        for tab, detail_key, label in (("user-rank", "detail", "app"), ("app-rank", "user_data", "user")):
            self.read.return_value = [{detail_key: {"data": [
                {label: "upload-first", "up": 200, "down": 5},
                {label: "download-first", "up": 0, "down": 1500},
            ]}}]
            down = self.page(tab=tab).content
            self.assertLess(down.index(b"download-first"), down.index(b"upload-first"))
            up = self.page(tab=tab, sort="up").content
            self.assertLess(up.index(b"upload-first"), up.index(b"download-first"))

    def test_bad_query_does_not_contact_device(self):
        cache.clear()
        for args in ({"tab": "directory"}, {"tab": "online", "kind": "ip", "q": "bad"},
                     {"tab": "directory", "kind": "group", "q": "missing-slash"},
                     {"tab": "app-rank", "kind": "users"}, {"tab": "user-rank", "top": "-1"}):
            self.page(**args)
        self.read.assert_not_called()

    def test_directory_and_scoped_policy_lookup(self):
        self.read.return_value = [{"name": "<test>", "self_pass": {"password": "hidden-password"},
                                   "custom_cfg": [{"name": "token", "value": "hidden-token"}]}]
        response = self.page(tab="directory", kind="ip", q="192.0.2.1-192.0.2.7", user_status="disabled", father_path="/ops")
        self.read.assert_called_once_with("search", {"search_type": "ip", "search_value": {
            "start": "192.0.2.1", "end": "192.0.2.7"}, "extend": {"user_status": "disabled", "father_path": "/ops"}})
        self.assertContains(response, "&lt;test&gt;")
        self.assertNotContains(response, "hidden-password")
        self.assertNotContains(response, "hidden-token")
        self.read.return_value = ["部门策略"]
        self.assertContains(self.page(tab="directory", kind="group", q="/ops"), "部门策略")
        self.read.assert_called_with("group", {"path": "/ops"})
        self.read.side_effect = lambda key, payload: {
            "account": [{"name": "xiaoming", "expire_time": {"enable": False}}],
            "user-net": ["仅办公"], "user-flow": ["高优先级"],
        }[key]
        response = self.page(tab="directory", kind="account", q="xiaoming")
        for text in ("仅办公", "高优先级", "永不过期"):
            self.assertContains(response, text)

    def test_policy_scope_and_nested_traffic_channels(self):
        self.read.return_value = [{"policy_info": {"status": True, "name": "策略一"},
                                   "user_info": {"location": ["上海"], "exc_aduser": ["测试"]}}]
        response = self.page(tab="network", q="上海", status="enabled")
        self.assertContains(response, "策略一")
        self.assertContains(response, "测试")
        self.read.return_value = [{"name": "上级", "childrens": [{"name": "子通道", "ip_group": "上海组",
                                     "max_bandwidth": [-1, 50], "policy_enable": False}]}]
        response = self.page(tab="flow", status="disabled")
        for text in ("子通道", "上级", "不限 / 50", "上海组"):
            self.assertContains(response, text)
        self.assertContains(self.page(tab="flow", q="上海组"), "1 条")

    def test_unexpected_nested_policy_data(self):
        self.read.return_value = [{"name": "通道", "children": 1}]
        self.assertContains(self.page(tab="flow"), "子通道格式异常")
        self.read.return_value = [{"policy_info": "invalid"}]
        self.assertContains(self.page(tab="network"), "上网策略格式异常")
