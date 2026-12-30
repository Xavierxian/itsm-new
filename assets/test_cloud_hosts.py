import json
import os
from datetime import timedelta
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import requests
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.urls import resolve, reverse
from django.utils import timezone

from assets.cloud_hosts import cloud_batch_quote, cloud_host_list, cloud_host_quote
from assets.huawei_ecs import CloudError, inventory


CONFIG = {
    "HUAWEICLOUD_SDK_AK": "fixture-key", "HUAWEICLOUD_SDK_SK": "fixture-secret",
    "HUAWEICLOUD_SDK_PROJECT_ID": "a" * 32, "HUAWEICLOUD_REGION": "cn-east-3",
    "HUAWEICLOUD_ENTERPRISE_PROJECT_ID": "", "HUAWEICLOUD_SDK_SECURITY_TOKEN": "",
}


def server(n, status="ACTIVE", days=12):
    expires = timezone.now() + timedelta(days=days)
    return {
        "id": f"00000000-0000-4000-8000-{n:012d}", "name": f"示例主机-{n}", "status": status,
        "availability_zone": "cn-east-3c", "created": "2026-01-01T19:30:00Z",
        "flavor": {"vcpus": 4, "ram": 16384, "name": "s6.xlarge.4"},
        "metadata": {"os_type": "Linux", "image_name": "Ubuntu 24.04", "custom": "do-not-copy"},
        "market_info": {"charge_mode": "prepaid", "prepaid_info": {"expired_time": expires.isoformat()}},
        "addresses": {"vpc-test": [{"addr": f"192.0.2.{n}", "OS-EXT-IPS:type": "fixed"},
                                   {"addr": f"203.0.113.{n}", "OS-EXT-IPS:type": "floating"}]},
        "tags": ["team=研发"], "security_groups": [{"name": "默认安全组"}],
        "volumes_attached": [{"id": "disk-one", "device": "/dev/vda", "bootIndex": "0", "size": 40}],
    }


def reply(servers=None, status=200):
    response = requests.Response()
    response.request = requests.Request("GET", "https://ecs.example.test/").prepare()
    response.status_code = status
    response.headers.update({"Content-Type": "application/json"})
    payload = {"servers": servers} if status == 200 else {"error_code": "test", "error_msg": "fixture-secret"}
    response._content = json.dumps(payload).encode()
    return response


def price_reply(n=1, **fields):
    response = reply()
    response._content = json.dumps({
        "currency": "CNY",
        "renew_inquiry_results": [{"resource_id": server(n)["id"], "amount": "3249.8"}],
        "official_website_rating_result": {"official_website_amount": "6019.6"},
        "fail_resource_infos": [],
        **fields,
    }).encode()
    return response


def fee_replies(n=1):
    host_id = server(n)["id"]
    offer = {"amount": "17524", "official_website_amount": "34088", "discount_amount": "16564",
             "discount_id": "business-offer", "best_offer": 1}
    renewal = price_reply(n, renew_inquiry_results=[{"resource_id": host_id, "amount": "17524"}],
                          official_website_rating_result={"official_website_amount": "34088"},
                          optional_discount_rating_results=[offer])
    specs = [
        ("ec2", "vm", "m6.2xlarge.8.win", None, 12648, 6324),
        ("ebs", "volume", "SSD", 60, 600, 300),
        ("ebs", "volume", "SSD", 1988, 19880, 9940),
        ("marketplace", "marketplace", "example-image", None, 960, 960),
    ]
    resources, lines = [], []
    for i, (service, kind, spec, size, official, amount) in enumerate(specs):
        resources.append({
            "resource_id": f"child-{i}" if i else host_id, "parent_resource_id": host_id,
            "project_id": CONFIG["HUAWEICLOUD_SDK_PROJECT_ID"], "region_code": "cn-east-3",
            "is_main_resource": int(i == 0), "status": 2, "service_type_code": "hws.service.type." + service,
            "resource_type_code": "hws.resource.type." + kind, "resource_spec_code": spec,
            "product_spec_desc": "Windows Server 2022" if kind == "marketplace" else None,
            "spec_size": size, "spec_size_measure_id": 17 if size else None,
        })
        lines.append({"id": str(i), "measure_id": 1, "amount": amount, "official_website_amount": official,
                      "discount_amount": official - amount})
    listing = reply()
    listing._content = json.dumps({"total_count": len(resources), "data": resources}).encode()
    rating = reply()
    rating._content = json.dumps({"currency": "CNY", "optional_discount_rating_results": [
        {**offer, "measure_id": 1, "product_rating_results": lines[::-1]},
    ]}).encode()
    return renewal, listing, rating


@override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                                      "LOCATION": "test-ecs"}},
                   STORAGES={"staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}})
class CloudHostTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.enterContext(patch.dict(os.environ, CONFIG))
        self.enterContext(patch("core.context_processors.get_access_ips", return_value=("", "", "local")))
        self.send = self.enterContext(patch("requests.Session.send"))
        self.user = Mock(is_authenticated=True, is_superuser=False, username="test")
        self.path = reverse("assets:cloud-list")

    def page(self, **query):
        request = RequestFactory().get(self.path, query)
        request.user = self.user
        request.resolver_match = resolve(self.path)
        return cloud_host_list(request)

    def quote(self, n=1, period="1y", method="get", **query):
        path = reverse("assets:cloud-quote", args=[server(n)["id"]])
        request = getattr(RequestFactory(), method)(path, {"period": period, **query})
        request.user = self.user
        return cloud_host_quote(request, **resolve(path).kwargs)

    def batch(self, *numbers, method="get", **params):
        query = {"ids": ",".join(server(n)["id"] for n in numbers), "period": "1y", "related": "0", **params}
        request = getattr(RequestFactory(), method)(reverse("assets:cloud-batch-quote"), query)
        request.user = self.user
        return cloud_batch_quote(request)

    def test_batch_uses_all_filtered_pages_and_only_eligible_hosts(self):
        rows = [server(n) for n in range(1, 14)]
        rows[-1]["market_info"] = {"charge_mode": "postpaid"}
        rows[-2]["status"] = "SHUTOFF"
        self.send.return_value = reply(rows)
        self.user.has_perm.return_value = False
        self.assertNotContains(self.page(), "open-batch-quote")
        self.user.has_perm.return_value = True
        page = self.page(per_page=10, filter="running")
        self.assertContains(page, 'class="cloud-row"', count=10)
        self.assertContains(page, 'data-host="', count=11)
        self.assertContains(page, f'data-host="{server(11)["id"]}"')
        self.assertNotContains(page, f'data-host="{server(13)["id"]}"')
        self.assertContains(self.page(q="203.0.113.12"), 'data-host="', count=1)
        self.assertNotContains(self.page(q="203.0.113.13"), "open-batch-quote")

    def test_batch_permissions_and_request_validation(self):
        self.user.has_perms.return_value = False
        with self.assertRaises(PermissionDenied):
            self.batch(1)
        self.user.has_perms.assert_called_once_with(("assets.view_cloudhost", "assets.view_cloudhostprice"))
        self.user.has_perms.return_value = True
        for method in ("post", "delete", "put", "patch"):
            self.assertEqual(self.batch(1, method=method).status_code, 405)
        for params in ({"period": "0m"}, {"related": "true"}, {"period": ["1m", "1y"]}, {"is_auto_pay": "1"}):
            self.assertEqual(self.batch(1, **params).status_code, 400)
        self.assertEqual(self.batch().status_code, 400)
        self.assertEqual(self.batch(1, 1).status_code, 400)
        with patch("assets.cloud_hosts.inventory", return_value={"warning": "outdated"}):
            self.assertEqual(self.batch(1).status_code, 503)
        self.send.assert_not_called()
        self.send.return_value = reply([server(1), {**server(2), "market_info": {"charge_mode": "postpaid"}}])
        self.assertEqual(self.batch(1, 2).status_code, 400)
        self.assertEqual(self.batch(1, 3).status_code, 400)
        self.assertEqual(self.send.call_count, 1)

    def test_batch_read_only_chunks_and_shared_public_ip_counted_once(self):
        rows = [server(n) for n in range(1, 16)]
        ip = {"resource_id": "ip-one", "amount": "805"}
        responses = [reply(rows)]
        for chunk in (rows[:10], rows[10:]):
            prices = [{"resource_id": host["id"], "amount": "100.01"} for host in reversed(chunk)]
            responses.append(price_reply(renew_inquiry_results=[ip, *prices]))
        listing = reply()
        listing._content = json.dumps({"total_count": 1, "data": [{
            "resource_id": "ip-one", "resource_type_name": "弹性公网IP", "resource_name": "203.0.113.2",
            "project_id": CONFIG["HUAWEICLOUD_SDK_PROJECT_ID"], "expire_time": "2027-02-10T15:59:59Z",
        }]}).encode()
        self.send.side_effect = [*responses, listing]
        response = self.batch(*range(1, 16), period="6m", related="1")
        self.assertIn("no-store", response["Cache-Control"])
        result = json.loads(response.content)
        self.assertEqual(len(result["hosts"]), 15)
        self.assertEqual(result["related"], [{
            "host": rows[1]["id"], "name": "203.0.113.2", "type": "弹性公网IP", "expires": "2027-02-10",
            "amount": "805.00",
        }])
        self.assertEqual((result["host_total"], result["related_total"], result["total"]),
                         ("1500.15", "805.00", "2305.15"))
        calls = [c.args[0] for c in self.send.call_args_list]
        self.assertEqual(len(calls), 4)
        self.assertEqual(calls[0].method, "GET")
        for request, chunk in zip(calls[1:3], (rows[:10], rows[10:])):
            self.assertEqual(request.url, "https://bss.myhuaweicloud.com/v2/bills/ratings/period-resources/renew-rate")
            self.assertEqual(json.loads(request.body), {
                "resource_ids": [host["id"] for host in chunk], "period_type": 2, "period_num": 6,
                "include_relative_resources": True,
            })
        self.assertEqual(calls[-1].url, "https://bss.myhuaweicloud.com/v2/orders/suscriptions/resources/query")
        self.assertEqual(json.loads(calls[-1].body), {"resource_ids": ["ip-one"], "only_main_resource": 1, "limit": 50})

    def test_batch_incomplete_quotes_do_not_produce_a_misleading_total(self):
        rows = [server(n) for n in (1, 2, 3)]
        failure = {"resource_id": rows[1]["id"], "error_code": "CBC.30050008"}
        self.send.side_effect = [reply(rows), price_reply(fail_resource_infos=[failure]), price_reply()]
        result = json.loads(self.batch(1, 2, 3).content)
        self.assertIsNone(result["total"])
        self.assertEqual(result["hosts"][rows[0]["id"]]["amount"], "3249.80")
        self.assertIn("不支持此时长", result["hosts"][rows[1]["id"]]["error"])
        self.assertIn("未返回报价", result["hosts"][rows[2]["id"]]["error"])
        only_host = json.loads(self.batch(1).content)
        self.assertEqual((only_host["related"], only_host["total"]), ([], "3249.80"))
        self.assertFalse(json.loads(self.send.call_args.args[0].body)["include_relative_resources"])

    def test_batch_never_discloses_out_of_scope_linked_resource(self):
        listing = reply()
        listing._content = json.dumps({"data": [{"resource_id": "foreign", "project_id": "other",
                                                 "resource_name": "private-name"}]}).encode()
        rates = [{"resource_id": server(1)["id"], "amount": "1"}, {"resource_id": "foreign", "amount": "2"}]
        self.send.side_effect = [reply([server(1)]), price_reply(renew_inquiry_results=rates), listing]
        response = self.batch(1, related="1")
        self.assertEqual(response.status_code, 502)
        self.assertNotIn(b"private-name", response.content)
        self.assertNotIn(b'"total"', response.content)

    def test_quote_access_and_supported_hosts(self):
        self.send.return_value = reply([server(1), {**server(2), "market_info": {"charge_mode": "postpaid"}}])
        self.user.has_perms.return_value = False
        with self.assertRaises(PermissionDenied):
            self.quote()
        self.user.has_perms.assert_called_once_with(("assets.view_cloudhost", "assets.view_cloudhostprice"))
        self.send.assert_not_called()
        self.user.has_perms.return_value = True
        self.user.has_perm.return_value = False
        self.assertNotContains(self.page(), 'class="cloud-quote"')
        self.user.has_perm.return_value = True
        self.assertContains(self.page(), 'class="cloud-quote"', count=1)
        self.assertEqual(self.quote(n=2).status_code, 400)
        self.assertEqual(self.quote(n=3).status_code, 404)
        self.assertEqual(self.send.call_count, 1)
        with patch("assets.cloud_hosts.inventory", return_value={"warning": "outdated"}):
            self.assertEqual(self.quote().status_code, 503)
        self.assertEqual(self.send.call_count, 1)

    def test_quote_rejects_writes_and_invalid_periods(self):
        for method in ("post", "put", "patch", "delete"):
            self.assertEqual(self.quote(method=method).status_code, 405)
        for period in ("", "0m", "12m", "6y", "-1m", ["1y", "2y"]):
            self.assertEqual(self.quote(period=period).status_code, 400)
        self.assertEqual(self.quote(is_auto_pay="1").status_code, 400)
        self.assertEqual(self.quote(resource_ids="other").status_code, 400)
        self.send.assert_not_called()

    def test_quote_without_discount_details_keeps_renewal_total(self):
        self.send.side_effect = [reply([server(1)]), price_reply(), price_reply(), price_reply()]
        for period, unit, num in (("1y", 3, 1), ("11m", 2, 11), ("5y", 3, 5)):
            response = self.quote(period=period)
            self.assertEqual(response.status_code, 200)
            self.assertIn("no-store", response["Cache-Control"])
            self.assertEqual(json.loads(response.content), {
                "currency": "CNY", "amount": "3249.80", "official": "6019.60", "saving": "2769.80", "components": [],
            })
            request = self.send.call_args.args[0]
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.url, "https://bss.myhuaweicloud.com/v2/bills/ratings/period-resources/renew-rate")
            self.assertEqual(json.loads(request.body), {
                "resource_ids": [server(1)["id"]], "period_type": unit, "period_num": num,
                "include_relative_resources": False,
            })
        self.assertEqual(self.send.call_count, 4)
        self.assertEqual(self.send.call_args_list[0].args[0].method, "GET")

    def test_fee_components_are_matched_by_id_and_reconcile_to_renewal(self):
        for period, unit, num in (("1y", 3, 1), ("11m", 2, 11)):
            cache.clear()
            self.send.reset_mock()
            self.send.side_effect = [reply([server(1)]), *fee_replies()]
            result = json.loads(self.quote(period=period).content)
            self.assertEqual(result["amount"], "17524.00")
            config, image = result["components"]
            self.assertEqual((config["name"], config["amount"], config["official"], config["saving"]),
                             ("配置费用", "16564.00", "33128.00", "16564.00"))
            self.assertEqual([(item["name"], item["amount"]) for item in config["items"]],
                             [("云主机", "6324.00"), ("云硬盘 · 60 GB", "300.00"), ("云硬盘 · 1988 GB", "9940.00")])
            self.assertEqual((image["name"], image["amount"], image["saving"]), ("镜像费用", "960.00", "0.00"))
            calls = [call.args[0] for call in self.send.call_args_list]
            self.assertEqual(calls[0].method, "GET")
            self.assertEqual([(req.method, req.url) for req in calls[1:]], [
                ("POST", "https://bss.myhuaweicloud.com/v2/bills/ratings/period-resources/renew-rate"),
                ("POST", "https://bss.myhuaweicloud.com/v2/orders/suscriptions/resources/query"),
                ("POST", "https://bss.myhuaweicloud.com/v2/bills/ratings/period-resources/subscribe-rate"),
            ])
            self.assertEqual(json.loads(calls[2].body), {
                "resource_ids": [server(1)["id"]], "only_main_resource": 0, "limit": 100,
            })
            payload = json.loads(calls[3].body)
            self.assertEqual(set(payload), {"project_id", "product_infos"})
            self.assertEqual(payload["project_id"], CONFIG["HUAWEICLOUD_SDK_PROJECT_ID"])
            products = payload["product_infos"]
            self.assertEqual([p.get("resource_size") for p in products], [None, 60, 1988, None])
            self.assertTrue(all((p["period_type"], p["period_num"], p["subscription_num"]) == (unit, num, 1)
                                for p in products))

    def test_reject_incomplete_or_unrelated_fee_details_without_losing_total(self):
        for problem in ("project_id", "parent_resource_id", "denied", "amount", "duplicate", "discount", "currency"):
            with self.subTest(problem=problem):
                cache.clear()
                self.send.reset_mock()
                renewal, listing, rating = fee_replies()
                if problem in ("project_id", "parent_resource_id"):
                    payload = listing.json()
                    payload["data"][1][problem] = "another"
                    listing._content = json.dumps(payload).encode()
                elif problem == "denied":
                    listing = reply(status=403)
                else:
                    payload = rating.json()
                    offer = payload["optional_discount_rating_results"][0]
                    if problem == "discount":
                        offer["discount_id"] = "different"
                    elif problem == "currency":
                        payload["currency"] = "USD"
                    elif problem == "duplicate":
                        offer["product_rating_results"][0]["id"] = "0"
                    else:
                        offer["product_rating_results"][0]["amount"] = "959.99"
                    rating._content = json.dumps(payload).encode()
                self.send.side_effect = [reply([server(1)]), renewal, listing, rating]
                result = json.loads(self.quote().content)
                self.assertEqual(result["amount"], "17524.00")
                self.assertEqual(result["components"], [])
                self.assertEqual(self.send.call_count, 3 if problem in ("project_id", "parent_resource_id", "denied") else 4)

    def test_undiscounted_configuration_without_paid_image(self):
        _, listing, rating = fee_replies()
        listing._content = json.dumps({"total_count": 3, "data": listing.json()["data"][:3]}).encode()
        lines = [{"id": str(i), "measure_id": 1, "official_website_amount": amount}
                 for i, amount in enumerate((12648, 600, 19880))]
        rating._content = json.dumps({"official_website_rating_result": {
            "official_website_amount": 33128, "measure_id": 1, "product_rating_results": lines,
        }}).encode()
        renewal = price_reply(renew_inquiry_results=[{"resource_id": server(1)["id"], "amount": "33128"}],
                              official_website_rating_result={"official_website_amount": "33128"})
        self.send.side_effect = [reply([server(1)]), renewal, listing, rating]
        result = json.loads(self.quote().content)
        self.assertEqual(len(result["components"]), 1)
        group = result["components"][0]
        self.assertEqual((group["name"], group["saving"], group["amount"]), ("配置费用", "0.00", "33128.00"))

    def test_quote_failure_is_never_displayed_as_zero_or_a_partial_price(self):
        self.send.side_effect = [
            reply([server(1)]), price_reply(fail_resource_infos=[{"error_code": "CBC.30050008"}]),
            price_reply(n=2), price_reply(renew_inquiry_results=[{"resource_id": server(1)["id"], "amount": "NaN"}]),
            reply(status=403), price_reply(official_website_rating_result=None),
        ]
        for message in ("不支持此时长", "未收到", "金额无效", "鉴权失败"):
            response = self.quote()
            self.assertEqual(response.status_code, 502)
            self.assertIn(message, json.loads(response.content)["error"])
            self.assertNotIn(b"fixture-secret", response.content)
            self.assertNotIn(b'"amount"', response.content)
        self.assertEqual(json.loads(self.quote().content), {
            "currency": "CNY", "amount": "3249.80", "official": None, "saving": None, "components": [],
        })

    def test_permission_and_config(self):
        self.user.has_perms.return_value = False
        with self.assertRaises(PermissionDenied):
            self.page()
        self.user.has_perms.assert_called_once_with(("assets.view_cloudhost",))
        self.user.has_perms.return_value = True
        with patch.dict(os.environ, HUAWEICLOUD_SDK_SK=""):
            response = self.page()
        self.assertContains(response, "尚未配置华为云")
        self.assertNotContains(response, "fixture-key")
        self.assertNotContains(response, "暂无可见")
        self.send.assert_not_called()

    def test_sdk_fields_and_list(self):
        self.send.return_value = reply([server(1), server(2, "SHUTOFF", 60), server(3, "ERROR", -1),
                                        {**server(4), "in_recycle_bin": True}])
        response = self.page()
        request = self.send.call_args.args[0]
        self.assertEqual(request.method, "GET")
        url = urlsplit(request.url)
        self.assertEqual(url.netloc, "ecs.cn-east-3.myhuaweicloud.com")
        self.assertEqual(url.path, "/v1.1/" + "a" * 32 + "/cloudservers/detail")
        self.assertIn("market_info", parse_qs(url.query)["expect-fields"][0])
        for text in ("云主机总数 3 台", "已关机 1 台", "其他状态 1 台", "到期提醒 2 台", "4 核 / 16 GiB",
                     "华东-上海一", "192.0.2.1", "203.0.113.1", "Ubuntu 24.04", "包年/包月", "默认安全组",
                     "系统盘", "40 GiB", "已到期", "2026-01-02 03:30:00"):
            self.assertContains(response, text)
        self.assertNotContains(response, "示例主机-4")
        self.assertNotIn("do-not-copy", str(inventory("cn-east-3")))
        due = self.page(filter="expiry")
        self.assertNotContains(due, "示例主机-2")
        self.assertLess(due.content.index(b"192.0.2.3"), due.content.index(b"192.0.2.1"))
        for term in ("203.0.113.2", "192.0.2.2", "已关机", server(2)["id"]):
            result = self.page(q=term)
            self.assertContains(result, "示例主机-2")
            self.assertNotContains(result, "示例主机-1")
        self.assertEqual(self.send.call_count, 1)

    def test_marker_paging_display_paging_and_project_isolation(self):
        self.send.side_effect = [reply([server(n) for n in range(1, 101)]), reply([server(101)]), reply([])]
        response = self.page(q="研发", filter="running", page="6", per_page="20")
        self.assertContains(response, "第 6 / 6 页")
        self.assertContains(response, "示例主机-101")
        self.assertContains(response, "filter=running&amp;q=")
        self.assertEqual(parse_qs(urlsplit(self.send.call_args.args[0].url).query)["marker"], [server(100)["id"]])
        with patch.dict(os.environ, HUAWEICLOUD_ENTERPRISE_PROJECT_ID="0"):
            self.assertContains(self.page(), "暂无可见")
            self.assertIn("enterprise_project_id=0", self.send.call_args.args[0].url)

    def test_optional_fields_and_escaping(self):
        self.send.return_value = reply([{"id": "ecs-one", "name": "<script>test</script>", "status": "BUILD"}])
        response = self.page()
        self.assertContains(response, "&lt;script&gt;")
        self.assertContains(response, "创建中")
        self.assertNotContains(response, "<script>test</script>")

    def test_refresh_failure_and_permission_revocation(self):
        self.send.side_effect = [reply([server(1)]), reply(None, 503), reply(None, 403), reply(None, 403)]
        self.page()
        now = timezone.now()
        with patch("assets.huawei_ecs.timezone.now", return_value=now + timedelta(seconds=10)):
            self.assertContains(self.page(), "示例主机-1")
            failed = self.page(refresh="1")
            self.assertContains(failed, "上次成功获取")
            self.assertContains(failed, "示例主机-1")
            denied = self.page(refresh="1")
            self.assertContains(denied, "鉴权失败")
            self.assertNotContains(denied, "fixture-secret")
            self.assertNotContains(self.page(), "示例主机-1")

    @patch("assets.huawei_ecs.PAGE_SIZE", 1)
    def test_repeated_marker_does_not_cache_partial_data(self):
        self.send.side_effect = [reply([server(1)]), reply([server(1)]), reply([])]
        with self.assertRaisesMessage(CloudError, "分页数据不完整"):
            inventory("cn-east-3")
        self.assertEqual(inventory("cn-east-3")["rows"], [])
