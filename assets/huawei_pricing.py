"""Huawei Cloud BSS price inquiries for prepaid ECS. No order operations."""

from contextlib import contextmanager
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from assets.huawei_ecs import CloudError, cloud_credentials


PERIODS = {
    **{f"{n}m": (2, n) for n in range(1, 12)},
    **{f"{n}y": (3, n) for n in range(1, 6)},
}

ERRORS = {
    "CBC.30050007": "该资源不是可单独询价的主资源。",
    "CBC.30050008": "该实例不支持此时长，请切换其他时长。",
    "CBC.30050009": "该资源已删除或不存在，请刷新云主机列表。",
    "CBC.30050010": "该实例已有待支付订单，华为云暂时无法提供报价。",
    "CBC.30050011": "该实例正在退订或变更，请稍后查询。",
    "CBC.30050013": "该实例不支持续费询价。",
    "CBC.99006006": "未找到对应的计费产品，请核对实例信息。",
    "CBC.0151": "华为云拒绝了询价，请检查费用中心的只读权限。",
}


def _money(value):
    try:
        number = Decimal(str(value))
        if not number.is_finite() or number < 0:
            raise InvalidOperation
        return number.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        raise CloudError("华为云返回的金额无效，请稍后重试。") from None


def _parse_quote(result, resource_id):
    if result.fail_resource_infos:
        code = result.fail_resource_infos[0].error_code
        raise CloudError(ERRORS.get(code, "该实例暂时无法询价，请稍后重试。"))
    prices = result.renew_inquiry_results or []
    if len(prices) != 1 or prices[0].resource_id != resource_id:
        raise CloudError("未收到此实例的完整续费报价，请稍后重试。")
    # The returned amount already includes the applicable discount.
    amount = _money(prices[0].amount)
    website = result.official_website_rating_result
    official = _money(website.official_website_amount) if website and website.official_website_amount else None
    saving = official - amount if official is not None and official >= amount else None
    return {"currency": result.currency or "CNY", "amount": amount, "official": official, "saving": saving}


def _fee_label(resource):
    kind = resource.resource_type_code
    if kind == "hws.resource.type.vm":
        return "配置费用", "云主机"
    if kind == "hws.resource.type.volume":
        label = "云硬盘"
        if resource.spec_size_measure_id == 17 and resource.spec_size:
            label += f" · {int(resource.spec_size)} GB"
        return "配置费用", label
    if kind == "hws.resource.type.marketplace":
        description = (resource.product_spec_desc or "").casefold()
        if "镜像" in description or ("windows" in description and ("server" in description or "64bit" in description)):
            return "镜像费用", "镜像"
        return "云商店费用", "云商店产品"
    if kind == "hws.resource.type.image":
        return "镜像费用", "镜像"
    return "其他费用", resource.resource_type_name or "其他资源"


def _component_prices(rating, renewal, quote, resources):
    # Product prices can differ from renewal prices. Require the same discount
    # and reconcile both totals before showing any part of the breakdown.
    if (rating.currency or "CNY") != quote["currency"]:
        return []
    discounted = quote["saving"] > 0
    if discounted:
        discount_ids = {offer.discount_id for offer in renewal.optional_discount_rating_results or []
                        if offer.discount_id and offer.best_offer == 1 and _money(offer.amount) == quote["amount"]}
        offers = [offer for offer in rating.optional_discount_rating_results or []
                  if offer.discount_id in discount_ids and _money(offer.amount) == quote["amount"]]
        if len(offers) != 1:
            return []
        pricing = offers[0]
    else:
        pricing = rating.official_website_rating_result
    if not pricing or pricing.measure_id != 1 or _money(pricing.official_website_amount) != quote["official"]:
        return []

    lines = pricing.product_rating_results or []
    by_id = {line.id: line for line in lines}
    if len(lines) != len(resources) or by_id.keys() != resources.keys():
        return []
    groups = {}
    for key, resource in resources.items():
        line = by_id[key]
        official = _money(line.official_website_amount)
        amount = _money(line.amount) if discounted else official
        if line.measure_id != 1 or amount > official:
            return []
        category, name = _fee_label(resource)
        group = groups.setdefault(category, {"name": category, "items": []})
        group["items"].append({"name": name, "official": official, "saving": official - amount, "amount": amount})
    for field in ("official", "saving", "amount"):
        for group in groups.values():
            group[field] = sum(item[field] for item in group["items"])
        if sum(group[field] for group in groups.values()) != quote[field]:
            return []
    return list(groups.values())


def _breakdown(client, project, request, renewal, quote):
    from huaweicloudsdkbss.v2 import (
        ListPayPerUseCustomerResourcesRequest, ListRateOnPeriodDetailRequest,
        PeriodProductInfo, QueryResourcesReq, RateOnPeriodReq,
    )

    if quote["saving"] is None or (quote["saving"] and not renewal.optional_discount_rating_results):
        return []
    host_id = request.resource_ids[0]
    # Query only the selected ECS and its billed children, not every attached disk.
    result = client.list_pay_per_use_customer_resources(ListPayPerUseCustomerResourcesRequest(
        body=QueryResourcesReq(resource_ids=[host_id], only_main_resource=0, limit=100),
    ))
    rows = result.data or []
    if not rows or result.total_count != len(rows) or len(rows) > 100:
        return []
    main = [row for row in rows if row.is_main_resource == 1]
    if len(main) != 1 or main[0].resource_id != host_id or main[0].resource_type_code != "hws.resource.type.vm":
        return []
    if len({row.resource_id for row in rows}) != len(rows):
        return []
    resources = {}
    products = []
    for row in sorted(rows, key=lambda item: item.is_main_resource, reverse=True):
        if (not row.resource_id or row.project_id != project or not row.region_code or row.status == 3
                or (row is not main[0] and row.parent_resource_id != host_id)
                or not row.service_type_code or not row.resource_type_code or not row.resource_spec_code):
            return []
        size = row.spec_size
        if size is not None and (not row.spec_size_measure_id or size <= 0 or size != int(size)):
            return []
        key = str(len(products))
        resources[key] = row
        products.append(PeriodProductInfo(
            id=key, cloud_service_type=row.service_type_code, resource_type=row.resource_type_code,
            resource_spec=row.resource_spec_code, region=row.region_code,
            resource_size=int(size) if size is not None else None, size_measure_id=row.spec_size_measure_id,
            period_type=request.period_type, period_num=request.period_num, subscription_num=1,
        ))
    # ListRateOnPeriodDetail is a price lookup, using the same term for every product.
    rating = client.list_rate_on_period_detail(ListRateOnPeriodDetailRequest(
        body=RateOnPeriodReq(project_id=project, product_infos=products),
    ))
    return _component_prices(rating, renewal, quote, resources)


@contextmanager
def _billing_client():
    try:
        from huaweicloudsdkbss.v2 import BssClient
        from huaweicloudsdkcore.auth.credentials import GlobalCredentials
        from huaweicloudsdkcore.exceptions import exceptions
        from huaweicloudsdkcore.http.http_config import HttpConfig
    except ImportError:
        raise CloudError("请按 requirements.txt 安装华为云 BSS SDK。") from None

    project, ak, sk, token, enterprise = cloud_credentials()
    try:
        auth = GlobalCredentials(ak, sk)
        if token:
            auth.with_security_token(token)
        client = (BssClient.new_builder().with_endpoint("https://bss.myhuaweicloud.com")
                  .with_credentials(auth).with_http_config(HttpConfig(timeout=(4, 12), allow_redirects=False)).build())
        try:
            yield client, project, enterprise
        finally:
            client.close()
    except exceptions.ServiceResponseException as exc:
        if exc.status_code in (401, 403):
            raise CloudError("华为云询价鉴权失败，请核对凭据及费用中心只读权限。") from None
        if exc.status_code == 429:
            raise CloudError("询价次数过多，请稍后重试。") from None
        raise CloudError(ERRORS.get(exc.error_code, "华为云暂时无法提供续费报价，请稍后重试。")) from None
    except (exceptions.SdkException, OSError):
        raise CloudError("暂时无法连接华为云费用中心，请稍后重试。") from None
    except (TypeError, ValueError, AttributeError, KeyError):
        raise CloudError("无法解析华为云的询价结果，请稍后重试。") from None


def _rating_request(ids, period, related=False):
    from huaweicloudsdkbss.v2 import ListRenewRateOnPeriodReq, ListRenewRateOnPeriodRequest

    # This read-only ratings endpoint takes a POST body. Never forward client-supplied options.
    period_type, period_num = PERIODS[period]
    return ListRenewRateOnPeriodRequest(body=ListRenewRateOnPeriodReq(
        resource_ids=ids, period_type=period_type, period_num=period_num, include_relative_resources=related,
    ))


def renewal_quote(resource_id, period):
    with _billing_client() as (client, project, _):
        from huaweicloudsdkcore.exceptions import exceptions

        request = _rating_request([resource_id], period)
        renewal = client.list_renew_rate_on_period(request)
        quote = _parse_quote(renewal, resource_id)
        try:
            quote["components"] = _breakdown(client, project, request.body, renewal, quote)
        except (CloudError, exceptions.SdkException, OSError, TypeError, ValueError, ArithmeticError,
                AttributeError, KeyError):
            # Optional product details must never replace or invalidate a valid renewal price.
            quote["components"] = []
        return quote


def _related_items(client, project, enterprise, hosts, extras):
    from huaweicloudsdkbss.v2 import ListPayPerUseCustomerResourcesRequest, QueryResourcesReq

    # Only resolve IDs returned by the rating service, never arbitrary IDs from the browser.
    ids = list(extras)
    items = []
    for start in range(0, len(ids), 50):
        chunk = ids[start:start + 50]
        response = client.list_pay_per_use_customer_resources(ListPayPerUseCustomerResourcesRequest(
            body=QueryResourcesReq(resource_ids=chunk, only_main_resource=1, limit=50),
        ))
        rows = response.data or []
        if len(rows) != len(chunk) or {row.resource_id for row in rows} != set(chunk):
            raise CloudError("关联资源信息不完整，请重试或取消包含关联资源。")
        for row in rows:
            if row.project_id != project or (enterprise and getattr(row.enterprise_project, "id", None) != enterprise):
                raise CloudError("无法核对关联资源所属项目，请取消包含关联资源后重试。")
            parents = [host["id"] for host in hosts if row.resource_name in host["public"]]
            expires = parse_datetime(row.expire_time) if row.expire_time else None
            items.append({
                "host": parents[0] if len(parents) == 1 else None,
                "name": row.resource_name or row.resource_id,
                "type": row.resource_type_name or "关联资源",
                "expires": timezone.localdate(expires).isoformat() if expires and timezone.is_aware(expires) else None,
                **extras[row.resource_id],
            })
    return items


def batch_renewal_quote(hosts, period, related):
    ids = [host["id"] for host in hosts]
    prices = {}
    currency = None
    with _billing_client() as (client, project, enterprise):
        # ListRenewRateOnPeriod accepts up to ten primary resource IDs per request.
        for start in range(0, len(ids), 10):
            chunk = ids[start:start + 10]
            response = client.list_renew_rate_on_period(_rating_request(chunk, period, related))
            unit = response.currency or "CNY"
            if currency and unit != currency:
                raise CloudError("不同批次的报价币种不一致，无法合计。")
            currency = unit
            for row in [*(response.renew_inquiry_results or []), *(response.fail_resource_infos or [])]:
                key = row.resource_id
                if not key or (not related and key not in chunk):
                    raise CloudError("返回的资源与所选实例不一致，请刷新后重试。")
                if hasattr(row, "error_code"):
                    price = {"error": ERRORS.get(row.error_code, "询价失败，请重试。")}
                else:
                    price = {"amount": _money(row.amount)}
                # A linked resource can occur in multiple batches. Count it only once.
                if key in prices and prices[key] != price:
                    raise CloudError("同一资源返回了不同报价，请重新询价。")
                prices[key] = price
            for key in chunk:
                prices.setdefault(key, {"error": "未返回报价，请重试。"})

        selected = {key: prices.pop(key) for key in ids}
        linked = _related_items(client, project, enterprise, hosts, prices) if prices else []
    complete = all("amount" in row for row in (*selected.values(), *linked))
    host_total = sum((row["amount"] for row in selected.values()), Decimal("0.00")) if complete else None
    linked_total = sum((row["amount"] for row in linked), Decimal("0.00")) if complete else None
    return {
        "currency": currency, "hosts": selected, "related": linked, "host_total": host_total,
        "related_total": linked_total, "total": host_total + linked_total if complete else None,
    }
