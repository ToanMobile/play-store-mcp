"""The Play tools return what Google sends and can send what Google accepts.

Every call goes through googleapiclient with the bundled discovery document; only
the network is replaced.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from importlib import resources
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from fastmcp import Client, FastMCP
from fastmcp.experimental.transforms.code_mode import CodeMode

from play_store_mcp import client as client_module
from play_store_mcp import server
from play_store_mcp.review_notice import ReviewNoticeMiddleware
from tests.test_write_tools import EDIT, PKG, ROOT, _call, _error, api  # noqa: F401 - fixture

COMMIT = ("POST", f"{EDIT}:commit")
PRICES = ("POST", f"{ROOT}/pricing:convertRegionPrices")
SUBSCRIPTION = f"{ROOT}/subscriptions/pro"
OFFER = f"{SUBSCRIPTION}/basePlans/yearly/offers/launch"
ONE_TIME = f"{ROOT}/oneTimeProducts/life"
OPTION_OFFERS = f"{ONE_TIME}/purchaseOptions/buy/offers"
PURCHASE = f"{ROOT}/purchases/subscriptionsv2/tokens/tok"
CURRENT = {"regionVersion": {"version": "2026/01"}}


@pytest.fixture
def play(api, monkeypatch):  # noqa: F811
    """The fake API, which also records each request's query."""
    api.queries = []
    answer = api.request

    def request(uri: str, method: str = "GET", body: Any = None, **kwargs: Any) -> Any:
        api.queries.append(parse_qs(urlsplit(uri).query))
        if isinstance(body, str | bytes | None):
            return answer(uri, method, body, **kwargs)
        return answer(uri, method, None, **kwargs)  # an upload stream

    monkeypatch.setattr(api, "request", request)
    api.answers[PRICES] = CURRENT
    return api


def _query(play: Any, method: str, path: str) -> dict[str, list[str]]:
    [query] = [
        q for q, (m, p, _) in zip(play.queries, play.sent, strict=True) if (m, p) == (method, path)
    ]
    return query


# --- every field of a resource is returned, or left out on purpose ---------------


def _schemas() -> dict[str, Any]:
    document = resources.files("googleapiclient").joinpath(
        "discovery_cache", "documents", "androidpublisher.v3.json"
    )
    schemas: dict[str, Any] = json.loads(document.read_text(encoding="utf-8"))["schemas"]
    return schemas


SCHEMAS = _schemas()


def _sample(schema: dict[str, Any], depth: int = 0) -> Any:
    """A value for every property of ``schema``, so that a dropped one is noticed."""
    if "$ref" in schema:
        target = SCHEMAS[schema["$ref"]]
        if depth > 4:
            return {}
        return {
            name: _sample(prop, depth + 1) for name, prop in target.get("properties", {}).items()
        }
    kind = schema.get("type")
    if kind == "array":
        return [_sample(schema["items"], depth + 1)]
    if kind == "object":
        return {"key": _sample(schema.get("additionalProperties", {"type": "string"}), depth + 1)}
    if kind == "boolean":
        return True
    if kind in ("integer", "number"):
        return 3
    if schema.get("format") == "google-datetime":
        return "2026-12-01T08:00:00Z"
    if schema.get("format") == "int64":
        return "1764576000000"
    return schema.get("enum", [None, "text"])[1]


# Fields that are deliberately not in the output, and why.
OMITTED = {
    "Subscription": {"archived": "deprecated"},
    "InAppProduct": {
        "gracePeriod": "subscriptions are not in this legacy catalog any more",
        "subscriptionPeriod": "as above",
        "trialPeriod": "as above",
    },
    "Order": {},
    "LineItem": {"paidAppDetails": "an empty object"},
    "User": {"name": "developer id and email, which are returned"},
    "ExternalTransaction": {"userTaxAddress": "the buyer's address"},
    "SubscriptionPurchaseV2": {
        "kind": "constant",
        "subscribeWithGoogleInfo": "the buyer's name and email address",
    },
    "ProductPurchase": {"kind": "constant"},
    "ProductPurchaseV2": {"kind": "constant"},
    "VoidedPurchase": {"kind": "constant"},
}
# Output names that are not the API's name in snake case.
RENAMED = {
    "Order": {
        "developerRevenueInBuyerCurrency": "developer_revenue",
        "buyerAddress": "buyer_country",
    },
    "InAppProduct": {
        "purchaseType": "product_type",
        "managedProductTaxesAndComplianceSettings": "tax_and_compliance_settings",
        "subscriptionTaxesAndComplianceSettings": "tax_and_compliance_settings",
    },
    "ExternalTransaction": {},
    "SubscriptionPurchaseV2": {
        "canceledStateContext": "state_context",
        "pausedStateContext": "state_context",
        "onHoldStateContext": "state_context",
        "inGracePeriodStateContext": "state_context",
    },
    "ProductPurchase": {"purchaseTimeMillis": "purchase_time"},
    "ProductPurchaseV2": {
        "productLineItem": "product_line_items",
        "purchaseStateContext": "purchase_state",
        "testPurchaseContext": "test_purchase",
    },
    "VoidedPurchase": {
        "purchaseTimeMillis": "purchase_time",
        "voidedTimeMillis": "voided_time",
    },
    "Image": {"id": "image_id"},
    "TrackRelease": {"name": "version_name", "userFraction": "rollout_percentage"},
    "AppDetails": {
        "contactEmail": "developer_email",
        "contactPhone": "developer_phone",
        "contactWebsite": "developer_website",
    },
}
READS: list[tuple[str, str, dict[str, Any], str, str | None]] = [
    # schema, tool, arguments, path, key of the list that holds the resource
    ("Subscription", "get_subscription", {"product_id": "pro"}, SUBSCRIPTION, None),
    (
        "SubscriptionOffer",
        "get_subscription_offer",
        {"product_id": "pro", "base_plan_id": "yearly", "offer_id": "launch"},
        OFFER,
        None,
    ),
    ("OneTimeProduct", "get_one_time_product", {"product_id": "life"}, ONE_TIME, None),
    (
        "OneTimeProductOffer",
        "list_purchase_option_offers",
        {"product_id": "life", "purchase_option_id": "buy", "include_regions": True},
        OPTION_OFFERS,
        "oneTimeProductOffers",
    ),
    ("InAppProduct", "get_in_app_product", {"sku": "coins"}, f"{ROOT}/inappproducts/coins", None),
    ("Order", "get_order", {"order_id": "GPA.1"}, f"{ROOT}/orders/GPA.1", None),
    (
        "ExternalTransaction",
        "get_external_transaction",
        {"external_transaction_id": "t1"},
        f"{ROOT}/externalTransactions/t1",
        None,
    ),
    (
        "SubscriptionPurchaseV2",
        "get_subscription_status",
        {"subscription_id": "text", "purchase_token": "tok"},
        PURCHASE,
        None,
    ),
    (
        "ProductPurchase",
        "get_product_purchase",
        {"product_id": "coins", "purchase_token": "tok"},
        f"{ROOT}/purchases/products/coins/tokens/tok",
        None,
    ),
    (
        "ProductPurchaseV2",
        "get_product_purchase_v2",
        {"purchase_token": "tok"},
        f"{ROOT}/purchases/productsv2/tokens/tok",
        None,
    ),
    (
        "VoidedPurchase",
        "list_voided_purchases",
        {},
        f"{ROOT}/purchases/voidedpurchases",
        "voidedPurchases",
    ),
    (
        "Image",
        "list_images",
        {"language": "vi", "image_type": "icon"},
        f"{EDIT}/listings/vi/icon",
        "images",
    ),
    ("AppRecoveryAction", "list_app_recoveries", {"version_code": 7}, f"{ROOT}/appRecoveries", ""),
]


def _snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def _missing(schema: str, returned: dict[str, Any]) -> list[str]:
    """Properties of ``schema`` that have no value in ``returned``."""
    omitted = OMITTED.get(schema, {})
    unknown = omitted.keys() - SCHEMAS[schema]["properties"].keys()
    assert not unknown, f"{schema} no longer has {unknown}"
    renamed = RENAMED.get(schema, {})
    return [
        name
        for name in SCHEMAS[schema]["properties"]
        if name not in omitted and not returned.get(renamed.get(name, _snake(name)))
    ]


@pytest.mark.parametrize(("schema", "tool", "arguments", "path", "key"), READS)
async def test_a_read_returns_every_field(play, schema, tool, arguments, path, key):
    resource = _sample({"$ref": schema})
    play.answers["GET", path] = resource if key is None else {key or "recoveryActions": [resource]}
    result = await _call(tool, **arguments)
    returned = result if key is None else result["result"][0]
    assert _missing(schema, returned) == []


async def test_order_lines_users_releases_and_details_return_every_field(play):
    play.answers["GET", f"{ROOT}/orders/GPA.1"] = _sample({"$ref": "Order"})
    order = await _call("get_order", order_id="GPA.1")
    assert _missing("LineItem", order["line_items"][0]) == []
    assert order["buyer_country"] == "text"
    assert "postcode" not in json.dumps(order).lower()

    client = server.get_client_from_context()
    user = client._parse_user("1", _sample({"$ref": "User"})).model_dump()
    assert _missing("User", user) == []

    release = _sample({"$ref": "TrackRelease"}) | {
        "status": "inProgress",
        "versionCodes": ["7"],
        "userFraction": 0.2,
    }
    play.answers["GET", f"{EDIT}/tracks"] = {"tracks": [{"track": "beta", "releases": [release]}]}
    [track] = (await _call("get_releases"))["result"]
    assert _missing("TrackRelease", track["releases"][0]) == []

    play.answers["GET", f"{EDIT}/details"] = _sample({"$ref": "AppDetails"})
    play.answers["GET", f"{EDIT}/listings/en-US"] = {}
    assert _missing("AppDetails", await _call("get_app_details")) == []


async def test_a_draft_is_not_shown_as_fully_rolled_out(play):
    releases = [{"status": "draft", "versionCodes": ["8"]}, {"status": "completed"}]
    play.answers["GET", f"{EDIT}/tracks"] = {"tracks": [{"track": "beta", "releases": releases}]}
    [track] = (await _call("get_releases"))["result"]
    assert [r["rollout_percentage"] for r in track["releases"]] == [0.0, 100.0]


# --- lists stay small ----------------------------------------------------------


async def test_product_lists_name_translations_and_prices_instead_of_repeating_them(play):
    listings = [{"languageCode": "vi", "title": "Gói"}, {"languageCode": "en-US", "title": "Pro"}]
    play.answers["GET", f"{ROOT}/subscriptions"] = {
        "subscriptions": [{"productId": "pro", "listings": listings}]
    }
    [short] = (await _call("list_subscriptions"))["result"]
    assert short["listing_languages"] == ["en-US", "vi"]
    assert "listings" not in short
    [full] = (await _call("list_subscriptions", include_listings=True))["result"]
    assert full["listings"] == listings

    product = {
        "sku": "coins",
        "defaultLanguage": "en-US",
        "listings": {"en-US": {"title": "Coins"}, "vi": {"title": "Xu"}},
        "prices": {"VN": {"currency": "VND", "priceMicros": "1"}},
    }
    play.answers["GET", f"{ROOT}/inappproducts"] = {"inappproduct": [product]}
    [short] = (await _call("list_in_app_products"))["result"]
    assert (short["title"], short["price_regions"], short["listing_languages"]) == (
        "Coins",
        ["VN"],
        ["en-US", "vi"],
    )
    assert "prices" not in short
    [full] = (await _call("list_in_app_products", include_details=True))["result"]
    assert (full["prices"], full["listings"]) == (product["prices"], product["listings"])


async def test_one_time_product_lists_count_regions_and_name_languages(play):
    option = {
        "purchaseOptionId": "buy",
        "regionalPricingAndAvailabilityConfigs": [{"regionCode": "VN"}, {"regionCode": "US"}],
    }
    listings = [{"languageCode": "vi", "title": "Pro"}]
    play.answers["GET", f"{ROOT}/oneTimeProducts"] = {
        "oneTimeProducts": [
            {"productId": "life", "purchaseOptions": [option], "listings": listings}
        ]
    }
    [short] = (await _call("list_one_time_products"))["result"]
    assert short["purchase_options"] == [{"purchaseOptionId": "buy", "regionalConfigCount": 2}]
    assert short["listing_languages"] == ["vi"]
    assert "listings" not in short
    [full] = (await _call("list_one_time_products", include_details=True))["result"]
    assert (full["purchase_options"], full["listings"]) == ([option], listings)


async def test_generated_apks_say_what_they_are(play):
    names = {
        name: prop["items"]["$ref"] if "items" in prop else prop.get("$ref", "")
        for name, prop in SCHEMAS["GeneratedApksPerSigningKey"]["properties"].items()
        if "enerated" in name
    }
    for name, schema in names.items():
        apk = _sample({"$ref": schema})
        entry = {"certificateSha256Hash": "AB", name: [apk]}
        if name == "generatedUniversalApk":
            entry[name] = apk
        play.answers["GET", f"{ROOT}/generatedApks/7"] = {"generatedApks": [entry]}
        [returned] = (await _call("list_generated_apks", version_code=7))["result"]
        assert _missing(schema, returned) == []
        assert returned["certificate_sha256"] == "AB"
        assert returned["unprotected"] == name.startswith("unprotected")


async def test_generated_apks_say_which_devices_they_are_for(play):
    language = {"languageTargeting": {"value": ["vi"], "alternatives": ["en", "fr"]}}
    sdk = {"sdkVersionTargeting": {"value": [{"min": 21}]}}
    described = {"path": "d1.apk", "targeting": language}
    entry = {
        "generatedSplitApks": [{"downloadId": "d1", "variantId": 2, "splitId": "config.vi"}],
        "generatedAssetPackSlices": [{"downloadId": "d2"}],
        "targetingInfo": {
            "variant": [
                {"variantNumber": 2, "targeting": sdk, "apkSet": [{"apkDescription": [described]}]}
            ],
            "assetSliceSet": [{"apkDescription": [{"path": "d2.apk", "targeting": sdk}]}],
        },
    }
    play.answers["GET", f"{ROOT}/generatedApks/7"] = {"generatedApks": [entry]}
    split, asset = (await _call("list_generated_apks", version_code=7))["result"]
    assert split["targeting"] == {"languageTargeting": ["vi"]}
    assert split["variant_targeting"] == {"sdkVersionTargeting": [{"min": 21}]}
    assert asset["targeting"] == {"sdkVersionTargeting": [{"min": 21}]}
    assert asset["variant_targeting"] is None


async def test_the_first_variant_has_its_devices_without_a_number(play):
    sdk = {"sdkVersionTargeting": {"value": [{"min": 21}]}}
    entry = {
        "generatedStandaloneApks": [{"downloadId": "d1"}],
        "generatedUniversalApk": {"downloadId": "d2"},
        "targetingInfo": {"variant": [{"targeting": sdk}]},
    }
    play.answers["GET", f"{ROOT}/generatedApks/7"] = {"generatedApks": [entry]}
    standalone, universal = (await _call("list_generated_apks", version_code=7))["result"]
    assert standalone["variant_id"] == 0
    assert standalone["variant_targeting"] == {"sdkVersionTargeting": [{"min": 21}]}
    assert (universal["variant_id"], universal["variant_targeting"]) == (None, None)


async def test_offer_lists_count_regions_instead_of_repeating_them(play):
    regions = [{"regionCode": "VN"}, {"regionCode": "US"}]
    phase = {"duration": "P1Y", "regionalConfigs": regions}
    offers = f"{SUBSCRIPTION}/basePlans/yearly/offers"
    play.answers["GET", offers] = {
        "subscriptionOffers": [{"phases": [phase], "regionalConfigs": regions}]
    }
    play.answers["GET", OPTION_OFFERS] = {
        "oneTimeProductOffers": [{"regionalPricingAndAvailabilityConfigs": regions}]
    }
    plan = {"product_id": "pro", "base_plan_id": "yearly"}
    [short] = (await _call("list_subscription_offers", **plan))["result"]
    assert short["region_count"] == 2
    assert short["phases"] == [{"duration": "P1Y", "regionalConfigCount": 2}]
    assert "regional_configs" not in short
    [full] = (await _call("list_subscription_offers", **plan, include_regions=True))["result"]
    assert (full["phases"], full["regional_configs"]) == ([phase], regions)
    option = {"product_id": "life", "purchase_option_id": "buy"}
    [short] = (await _call("list_purchase_option_offers", **option))["result"]
    assert short["region_count"] == 2
    assert "regional_pricing_and_availability_configs" not in short


# --- subscription purchases ------------------------------------------------------


def _item(product: str, **fields: Any) -> dict[str, Any]:
    return {"productId": product, "expiryTime": "2027-01-01T00:00:00Z", **fields}


async def test_the_status_comes_from_the_item_the_user_owns(play):
    price = {"currencyCode": "USD", "units": "7", "nanos": 990000000}
    play.answers["GET", PURCHASE] = {
        "subscriptionState": "SUBSCRIPTION_STATE_ON_HOLD",
        "etag": "e-1",
        "latestOrderId": "GPA.old-field",
        "lineItems": [
            _item("addon", latestSuccessfulOrderId="GPA.addon"),
            _item("pro", autoRenewingPlan={"recurringPrice": {"currencyCode": "USD"}}),
            _item(
                "pro",
                latestSuccessfulOrderId="GPA.pro",
                autoRenewingPlan={"autoRenewEnabled": True, "recurringPrice": price},
            ),
        ],
    }
    status = await _call("get_subscription_status", subscription_id="pro", purchase_token="tok")
    assert status["subscription_state"] == "SUBSCRIPTION_STATE_ON_HOLD"
    assert (status["order_id"], status["auto_renewing"]) == ("GPA.pro", True)
    assert (status["price_currency"], status["price_amount_micros"]) == ("USD", 7_990_000)
    assert (status["etag"], len(status["line_items"])) == ("e-1", 3)
    assert "untrusted_content_note" not in status

    other = await _call("get_subscription_status", subscription_id="other", purchase_token="tok")
    assert (other["order_id"], other["expiry_time"], other["price_amount_micros"]) == (
        None,
        None,
        None,
    )


async def test_text_typed_by_the_user_is_cleaned_and_marked(play):
    survey = {"reason": "CANCEL_SURVEY_REASON_OTHERS", "reasonUserInput": "Too‮ dear"}
    play.answers["GET", PURCHASE] = {
        "subscriptionState": "SUBSCRIPTION_STATE_CANCELED",
        "canceledStateContext": {"userInitiatedCancellation": {"cancelSurveyResult": survey}},
    }
    status = await _call("get_subscription_status", subscription_id="pro", purchase_token="tok")
    assert "‮" not in json.dumps(status, ensure_ascii=False)
    assert "dear" in json.dumps(status["state_context"])
    assert status["untrusted_content_note"]


async def test_defer_can_be_checked_first(play):
    play.answers["POST", f"{PURCHASE}:defer"] = {"itemExpiryTimeDetails": [{"productId": "pro"}]}
    arguments = {"purchase_token": "tok", "defer_duration": "60s", "etag": "e-1"}
    checked = await _call("defer_subscription_purchase", **arguments, validate_only=True)
    assert play.sent[-1][2]["deferralContext"] == {
        "deferDuration": "60s",
        "etag": "e-1",
        "validateOnly": True,
    }
    assert "nothing was deferred" in checked["message"]
    await _call("defer_subscription_purchase", **arguments)
    assert "validateOnly" not in play.sent[-1][2]["deferralContext"]


async def test_a_failed_check_does_not_say_that_the_purchase_may_have_changed(play, monkeypatch):
    monkeypatch.setattr(client_module.time, "sleep", lambda _: None)
    play.answers["POST", f"{PURCHASE}:defer"] = _error(503)
    arguments = {"purchase_token": "tok", "defer_duration": "60s", "etag": "e-1"}
    checked = await _call("defer_subscription_purchase", **arguments, validate_only=True)
    assert "may have been applied" not in checked["message"]
    deferred = await _call("defer_subscription_purchase", **arguments)
    assert "may have been applied" in deferred["message"]


@pytest.mark.parametrize(("others", "order"), [([], "GPA.1"), (["addon"], None)])
async def test_the_old_order_field_counts_only_for_a_single_item(play, others, order):
    items = [_item(product) for product in ["pro", *others]]
    play.answers["GET", PURCHASE] = {"latestOrderId": "GPA.1", "lineItems": items}
    status = await _call("get_subscription_status", subscription_id="pro", purchase_token="tok")
    assert status["order_id"] == order


def test_a_day_outside_the_period_is_refused_right_after_midnight(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 8, 0, 2, tzinfo=tz)

    monkeypatch.setattr(client_module, "datetime", Clock)
    with pytest.raises(client_module.PlayStoreClientError, match="too old"):
        client_module._voided_window("2026-11-07", "")
    assert client_module._voided_window("2026-11-08", "")[0] is not None


async def test_one_item_of_a_purchase_can_be_refunded(play):
    play.answers["POST", f"{PURCHASE}:revoke"] = {}
    result = await _call(
        "revoke_subscription_purchase", purchase_token="tok", refund_type="item", product_id="addon"
    )
    assert result["success"] is True
    assert play.sent[-1][2] == {"revocationContext": {"itemBasedRefund": {"productId": "addon"}}}


@pytest.mark.parametrize(
    "arguments",
    [{"refund_type": "item"}, {"refund_type": "full", "product_id": "addon"}, {"product_id": "a"}],
)
async def test_a_refund_never_covers_more_than_the_item_named(play, arguments):
    result = await _call("revoke_subscription_purchase", purchase_token="tok", **arguments)
    assert result["success"] is False
    assert play.sent == []


async def test_acknowledge_sends_the_account_ids(play):
    path = f"{ROOT}/purchases/subscriptions/pro/tokens/tok:acknowledge"
    play.answers["POST", path] = {}
    arguments = {"subscription_id": "pro", "purchase_token": "tok"}
    await _call("acknowledge_subscription_purchase", **arguments, obfuscated_account_id="a1")
    assert play.sent[-1][2] == {"externalAccountIds": {"obfuscatedAccountId": "a1"}}


# --- voided purchases --------------------------------------------------------------

VOIDED = ("GET", f"{ROOT}/purchases/voidedpurchases")


def _millis(value: list[str]) -> datetime:
    return datetime.fromtimestamp(int(value[0]) / 1000, tz=UTC)


async def test_voided_purchases_include_subscriptions(play):
    play.answers[VOIDED] = {}
    await _call("list_voided_purchases")
    query = _query(play, *VOIDED)
    assert query["type"] == ["1"]
    assert not {"startTime", "endTime"} & query.keys()


async def test_voided_purchases_of_whole_days(play):
    play.answers[VOIDED] = {}
    day = (datetime.now(UTC) - timedelta(days=3)).date()
    await _call(
        "list_voided_purchases",
        start_time=str(day),
        end_time=str(day),
        include_subscriptions=False,
        include_partial_refunds=True,
    )
    query = _query(play, *VOIDED)
    assert (query["type"], query["includeQuantityBasedPartialRefund"]) == (["0"], ["true"])
    start = datetime(day.year, day.month, day.day, tzinfo=UTC)
    assert (_millis(query["startTime"]), _millis(query["endTime"])) == (
        start,
        start + timedelta(days=1),
    )


async def test_voided_purchases_stay_inside_googles_limits(play):
    play.answers[VOIDED] = {}
    now = datetime.now(UTC)
    first_day = (now - timedelta(days=30)).date()
    await _call("list_voided_purchases", start_time=str(first_day), end_time=str(now.date()))
    query = _query(play, *VOIDED)
    assert now - timedelta(days=30) < _millis(query["startTime"]) <= now
    assert "endTime" not in query  # today is not over


@pytest.mark.parametrize(
    ("start", "end", "message"),
    [
        (40, None, "too old"),
        (-2, None, "period is empty"),
        (2, 5, "period is empty"),
        (None, 45, "period is empty"),
        ("yesterday", None, "start_time must be a date"),
    ],
)
async def test_an_impossible_period_is_refused(play, start, end, message):
    def day(value: Any) -> str:
        if not isinstance(value, int):
            return value or ""
        return str((datetime.now(UTC) - timedelta(days=value)).date())

    with pytest.raises(Exception, match=message):
        await _call("list_voided_purchases", start_time=day(start), end_time=day(end))
    assert play.sent == []


# --- the version of Play's region list ------------------------------------------------

CATALOG_WRITES: list[tuple[str, dict[str, Any], tuple[str, str]]] = [
    (
        "create_subscription",
        {"product_id": "pro", "subscription": {}},
        ("POST", f"{ROOT}/subscriptions"),
    ),
    (
        "patch_subscription",
        {"product_id": "pro", "subscription": {}, "update_mask": "listings"},
        ("PATCH", SUBSCRIPTION),
    ),
    (
        "create_subscription_offer",
        {"product_id": "pro", "base_plan_id": "yearly", "offer_id": "launch", "offer": {}},
        ("POST", f"{SUBSCRIPTION}/basePlans/yearly/offers"),
    ),
    (
        "patch_subscription_offer",
        {
            "product_id": "pro",
            "base_plan_id": "yearly",
            "offer_id": "launch",
            "offer": {},
            "update_mask": "phases",
        },
        ("PATCH", OFFER),
    ),
    (
        "patch_one_time_product",
        {"product_id": "life", "product": {}, "update_mask": "listings"},
        ("PATCH", f"{ROOT}/onetimeproducts/life"),
    ),
]


@pytest.mark.parametrize(("tool", "arguments", "request_line"), CATALOG_WRITES)
async def test_a_catalog_write_uses_the_current_regions_version(
    play, tool, arguments, request_line
):
    play.answers[request_line] = {}
    await _call(tool, **arguments)
    assert _query(play, *request_line)["regionsVersion.version"] == ["2026/01"]
    play.sent.clear()
    play.queries.clear()
    await _call(tool, **arguments, regions_version="2025/03")
    assert _query(play, *request_line)["regionsVersion.version"] == ["2025/03"]
    assert play.count(*PRICES) == 0


@pytest.mark.parametrize("answer", [_error(403), {}, OSError("no network")])
async def test_without_a_regions_version_nothing_is_written(play, answer):
    play.answers[PRICES] = answer
    with pytest.raises(Exception, match=r"Nothing was changed\. Pass the regions version"):
        await _call(*CATALOG_WRITES[1][:1], **CATALOG_WRITES[1][1])
    assert {(m, p) for m, p, _ in play.sent} == {PRICES}


BATCH_WRITES: list[tuple[str, dict[str, Any], str]] = [
    ("batch_update_subscriptions", {}, f"{ROOT}/subscriptions:batchUpdate"),
    (
        "batch_update_subscription_offers",
        {"product_id": "pro", "base_plan_id": "yearly"},
        f"{SUBSCRIPTION}/basePlans/yearly/offers:batchUpdate",
    ),
    (
        "batch_migrate_base_plan_prices",
        {"product_id": "pro"},
        f"{SUBSCRIPTION}/basePlans:batchMigratePrices",
    ),
    ("batch_update_one_time_products", {}, f"{ROOT}/oneTimeProducts:batchUpdate"),
    (
        "batch_update_purchase_option_offers",
        {"product_id": "life", "purchase_option_id": "buy"},
        f"{OPTION_OFFERS}:batchUpdate",
    ),
]


@pytest.mark.parametrize(("tool", "arguments", "path"), BATCH_WRITES)
async def test_a_batch_fills_in_only_missing_regions_versions(play, tool, arguments, path):
    play.answers["POST", path] = {}
    own = {"regionsVersion": {"version": "2025/03"}}
    await _call(tool, **arguments, requests=[{"updateMask": "a"}, own, {"updateMask": "b"}])
    sent = play.body("POST", path)["requests"]
    assert [r["regionsVersion"]["version"] for r in sent] == ["2026/01", "2025/03", "2026/01"]
    assert play.count(*PRICES) == 1


async def test_a_price_migration_gets_the_regions_version(play):
    path = f"{SUBSCRIPTION}/basePlans/yearly:migratePrices"
    play.answers["POST", path] = {}
    migration = {"regionalPriceMigrations": []}
    await _call(
        "migrate_base_plan_prices", product_id="pro", base_plan_id="yearly", request=migration
    )
    assert play.body("POST", path) == {**migration, "regionsVersion": {"version": "2026/01"}}


# --- creating with an update -------------------------------------------------------------


@pytest.mark.parametrize("index", [1, 3, 4])
async def test_a_patch_creates_only_when_asked(play, index):
    tool, arguments, request_line = CATALOG_WRITES[index]
    play.answers[request_line] = {}
    await _call(tool, **arguments)
    assert _query(play, *request_line)["allowMissing"] == ["false"]
    play.sent.clear()
    play.queries.clear()
    await _call(tool, **arguments, allow_missing=True)
    assert _query(play, *request_line)["allowMissing"] == ["true"]


async def test_in_app_product_options(play):
    base = f"{ROOT}/inappproducts"
    for line in (("POST", base), ("PATCH", f"{base}/coins"), ("PUT", f"{base}/coins")):
        play.answers[line] = {}
    convert = {"product": {"sku": "coins"}, "auto_convert_missing_prices": True}
    await _call("create_in_app_product", **convert)
    await _call("patch_in_app_product", sku="coins", **convert)
    await _call("update_in_app_product", sku="coins", **convert, allow_missing=True)
    assert [q["autoConvertMissingPrices"] for q in play.queries] == [["true"]] * 3
    assert play.queries[-1]["allowMissing"] == ["true"]


# --- releases ----------------------------------------------------------------------------

OLD = {"versionCodes": ["6"], "status": "completed"}
STAGED = {
    "versionCodes": ["7"],
    "status": "inProgress",
    "userFraction": 0.1,
    "name": "7.0 gold",
    "inAppUpdatePriority": 4,
    "releaseNotes": [{"language": "en-US", "text": "New"}],
}
PRODUCTION = f"{EDIT}/tracks/production"


@pytest.fixture
def releases(play, tmp_path, monkeypatch):
    """Version 6 for everybody and 7 in a staged rollout, on beta and production."""
    for track in ("beta", "production"):
        path = f"{EDIT}/tracks/{track}"
        play.answers["GET", path] = {"track": track, "releases": [STAGED, OLD]}
        play.answers["PUT", path] = {}
    bundle = tmp_path / "app.aab"
    bundle.write_bytes(b"bundle")
    play.uploads = []
    client = server.get_client_from_context()
    execute = client._execute

    def without_upload(request: Any, *, upload: bool = False, **kwargs: Any) -> Any:
        if not upload:
            return execute(request, **kwargs)
        play.uploads.append(parse_qs(urlsplit(request.uri).query))
        return {"versionCode": 8}

    monkeypatch.setattr(client, "_execute", without_upload)
    play.file = str(bundle)
    return play


def _put(play: Any, path: str = PRODUCTION) -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = play.body("PUT", path)["releases"]
    return sent


async def test_completing_a_rollout_replaces_the_previous_full_release(releases):
    """Google answers 400 to a track with two completed releases."""
    arguments = {"track": "production", "version_code": 7}
    result = await _call("update_rollout", **arguments, rollout_percentage=100)
    assert result["success"] is True
    expected = {k: v for k, v in STAGED.items() if k != "userFraction"}
    assert _put(releases) == [{**expected, "status": "completed"}]


async def test_a_partial_rollout_keeps_the_full_release(releases):
    await _call("update_rollout", track="production", version_code=7, rollout_percentage=50)
    assert _put(releases) == [{**STAGED, "userFraction": 0.5}, OLD]


@pytest.mark.parametrize(("percentage", "kept"), [(100, []), (20, [OLD])])
async def test_publishing_a_draft_replaces_an_older_staged_release(releases, percentage, kept):
    draft = {"versionCodes": ["8"], "status": "draft"}
    releases.answers["GET", PRODUCTION] = {"releases": [draft, STAGED, OLD]}
    await _call("update_rollout", track="production", version_code=8, rollout_percentage=percentage)
    [published, *others] = _put(releases)
    assert published["versionCodes"] == ["8"]
    assert others == kept


async def test_a_newer_staged_release_and_other_drafts_are_left_alone(releases):
    newer = {"versionCodes": ["9"], "status": "inProgress", "userFraction": 0.1}
    draft = {"versionCodes": ["10"], "status": "draft"}
    halted = {"versionCodes": ["7"], "status": "halted", "userFraction": 0.1}
    releases.answers["GET", PRODUCTION] = {"releases": [draft, newer, halted, OLD]}
    arguments = {"track": "production", "version_code": 7}
    # Two staged releases cannot run at once.
    refused = await _call("update_rollout", **arguments, rollout_percentage=20)
    assert "Version 9 is already in a staged rollout" in refused["error"]
    assert releases.commits == 0
    await _call("update_rollout", **arguments, rollout_percentage=100)
    assert _put(releases) == [draft, newer, {"versionCodes": ["7"], "status": "completed"}]


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("update_rollout", {"track": "production", "rollout_percentage": 50}),
        ("halt_release", {"track": "production"}),
        ("promote_release", {"from_track": "production", "to_track": "beta"}),
    ],
)
async def test_a_version_code_of_two_releases_is_refused(releases, tool, arguments):
    full = {"versionCodes": ["3", "6"], "status": "completed"}
    staged = {**STAGED, "versionCodes": ["3", "7"]}
    releases.answers["GET", PRODUCTION] = {"releases": [full, staged]}
    result = await _call(tool, **arguments, version_code=3)
    assert "more than one release" in result["error"]
    assert releases.commits == 0


@pytest.mark.parametrize("status", [400, 503])
async def test_an_edit_that_may_be_saved_is_not_discarded(releases, status):
    releases.answers["PUT", f"{EDIT}/testers/beta"] = {}
    releases.answers["DELETE", EDIT] = b""
    releases.answers[COMMIT] = _error(status)
    result = await _call("update_testers", track="beta", google_groups=["qa@example.com"])
    assert result["success"] is False
    assert releases.count("DELETE", EDIT) == (status == 400)


async def test_an_older_release_does_not_replace_a_newer_full_one(releases):
    forgotten = {"versionCodes": ["5"], "status": "draft"}
    releases.answers["GET", PRODUCTION] = {"releases": [forgotten, OLD]}
    releases.answers["DELETE", EDIT] = b""
    arguments = {"track": "production", "version_code": 5, "rollout_percentage": 100}
    result = await _call("update_rollout", **arguments)
    assert result["success"] is False
    assert "Version 6 is already fully released" in result["error"]
    assert releases.commits == 0


async def test_a_draft_can_be_published_to_some_countries(releases):
    draft = {"versionCodes": ["8"], "status": "draft"}
    releases.answers["GET", PRODUCTION] = {"releases": [draft, OLD]}
    arguments = {"track": "production", "version_code": 8, "countries": ["VN"]}
    await _call("update_rollout", **arguments, rollout_percentage=20)
    assert _put(releases) == [
        {
            "versionCodes": ["8"],
            "status": "inProgress",
            "userFraction": 0.2,
            "countryTargeting": {"countries": ["VN"]},
        },
        OLD,
    ]


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"rollout_percentage": 100}, "staged rollout"),
        ({"rollout_percentage": 20, "track": "beta"}, "staged rollout"),
        ({"rollout_percentage": 20, "all_countries": True}, "not both"),
    ],
)
async def test_countries_that_cannot_apply_are_refused(releases, options, message):
    arguments = {"track": "production", "version_code": 7, "countries": ["VN"]} | options
    assert message in (await _call("update_rollout", **arguments))["error"]
    assert releases.sent == []


@pytest.mark.parametrize(
    ("tool", "extra"), [("deploy_app", {}), ("deploy_app_multilang", {"release_notes": {}})]
)
async def test_a_device_tier_config_needs_a_bundle(releases, tmp_path, tool, extra):
    apk = tmp_path / "app.apk"
    apk.write_bytes(b"apk")
    arguments = {"track": "beta", "file_path": str(apk), "device_tier_config_id": "LATEST"}
    result = await _call(tool, **arguments, **extra)
    assert "needs an app bundle" in result["error"]
    assert releases.sent == []


@pytest.mark.parametrize("percentage", [20, 100])
@pytest.mark.parametrize("status", ["inProgress", "completed"])
async def test_releases_that_share_their_highest_code_are_compared(releases, status, percentage):
    draft = {"versionCodes": ["11", "1000"], "status": "draft"}
    live = {"versionCodes": ["12", "1000"], "status": status}
    releases.answers["GET", PRODUCTION] = {"releases": [draft, live]}
    arguments = {"track": "production", "version_code": 11, "rollout_percentage": percentage}
    result = await _call("update_rollout", **arguments)
    if status == "completed" or percentage == 20:
        assert "Version 12 is" in result["error"]
        assert "newer" in result["error"]
    else:
        assert live in _put(releases)


@pytest.mark.parametrize(
    ("full", "codes", "status", "refused"),
    [
        (["7", "1007"], ["8"], "inProgress", False),  # the watch APK was dropped
        (["1005", "2004"], ["1006"], "inProgress", False),
        (["7", "1007"], ["8"], "draft", True),  # not clear, so not replaced
        (["101", "50"], ["100"], "draft", True),
        (["10", "300", "1000"], ["20", "200", "2000"], "draft", True),
        (["10", "200", "1000"], ["20", "300", "2000"], "draft", False),
        (["7", "1007"], ["8", "1008"], "draft", False),
        (["10"], ["9", "10009"], "inProgress", False),  # Google runs it above 10 already
        (["10"], ["9", "10009"], "draft", True),
        (["10"], ["9"], "halted", True),
    ],
)
async def test_a_high_code_for_other_devices_does_not_make_a_release_newer(
    releases, full, codes, status, refused
):
    target = {"versionCodes": codes, "status": status}
    live = {"versionCodes": full, "status": "completed"}
    releases.answers["GET", PRODUCTION] = {"releases": [target, live]}
    arguments = {"track": "production", "version_code": int(codes[0]), "rollout_percentage": 100}
    result = await _call("update_rollout", **arguments)
    if refused:
        assert "is already fully released on production and may be newer" in result["error"]
        # Not in two steps either.
        result = await _call("update_rollout", **{**arguments, "rollout_percentage": 50})
        assert "is already fully released" in result["error"]
        assert releases.commits == 0
    else:
        assert _put(releases) == [{"versionCodes": codes, "status": "completed"}]


@pytest.mark.parametrize(("percentage", "kept"), [(100, []), (20, [OLD])])
async def test_the_fix_replaces_the_release_that_was_halted(releases, percentage, kept):
    fix = {"versionCodes": ["8"], "status": "draft"}
    releases.answers["GET", PRODUCTION] = {"releases": [fix, {**STAGED, "status": "halted"}, OLD]}
    arguments = {"track": "production", "version_code": 8, "rollout_percentage": percentage}
    await _call("update_rollout", **arguments)
    [published, *others] = _put(releases)
    assert published["versionCodes"] == ["8"]
    assert others == kept


async def test_the_full_release_never_replaces_a_running_rollout(releases):
    full = {"versionCodes": ["2005", "4005"], "status": "completed"}
    running = {**STAGED, "versionCodes": ["1006", "2006", "4006"]}
    releases.answers["GET", PRODUCTION] = {"releases": [running, full]}
    arguments = {"track": "production", "version_code": 2005}
    refused = await _call("update_rollout", **arguments, rollout_percentage=20)
    assert "already in a staged rollout" in refused["error"]
    await _call("update_rollout", **arguments, rollout_percentage=100)
    assert _put(releases) == [running, full]


@pytest.mark.parametrize("newer", ["inProgress", "halted", "draft"])
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("halt_release", {"track": "production"}),
        ("update_rollout", {"track": "production", "rollout_percentage": 100}),
        ("update_rollout", {"track": "production", "rollout_percentage": 20}),
        ("promote_release", {"from_track": "production", "to_track": "beta"}),
    ],
)
async def test_a_code_that_a_newer_release_kept_is_never_guessed(releases, newer, tool, arguments):
    """The newer release keeps 7 and adds 1007: 7 could mean either."""
    added = {"versionCodes": ["7", "1007"], "status": newer}
    full = {"versionCodes": ["7"], "status": "completed"}
    releases.answers["GET", PRODUCTION] = {"releases": [added, full]}
    result = await _call(tool, **arguments, version_code=7)
    if tool == "halt_release" and newer == "draft":  # only the full release can be meant
        assert _put(releases) == [added, {**full, "status": "halted"}]
        return
    assert "more than one release" in result["error"]
    assert releases.commits == 0


async def test_a_rollout_of_unclear_age_is_not_left_beside_a_full_release(releases):
    draft = {"versionCodes": ["8"], "status": "draft"}
    running = {**STAGED, "versionCodes": ["7", "1007"]}
    releases.answers["GET", PRODUCTION] = {"releases": [draft, running, OLD]}
    arguments = {"track": "production", "version_code": 8, "rollout_percentage": 100}
    result = await _call("update_rollout", **arguments)
    assert "already in a staged rollout" in result["error"]
    assert releases.commits == 0


async def test_a_halt_refused_for_another_reason_does_not_blame_the_limit(releases):
    limited = {**STAGED, "countryTargeting": {"countries": ["VN"]}}
    releases.answers["GET", PRODUCTION] = {"releases": [limited, OLD]}
    releases.answers[COMMIT] = [_error(400), _error(400)]
    result = await _call("halt_release", track="production", version_code=7)
    assert result["message"] == "Halt failed: refused 400"


async def test_the_first_draft_of_a_track(releases):
    releases.answers["GET", PRODUCTION] = _error(404)
    arguments = {"from_track": "beta", "to_track": "production", "version_code": 7}
    result = await _call("promote_release", **arguments, draft=True)
    assert result["success"] is True
    assert [release["status"] for release in _put(releases)] == ["draft"]


async def test_a_draft_of_a_live_version_is_refused(releases):
    arguments = {"from_track": "beta", "to_track": "production", "version_code": 7}
    result = await _call("promote_release", **arguments, draft=True)
    assert "Version 7 is already released on production" in result["error"]
    assert releases.commits == 0


async def test_a_draft_with_the_same_code_does_not_prevent_a_halt(releases):
    draft = {"versionCodes": ["7", "1007"], "status": "draft"}
    releases.answers["GET", PRODUCTION] = {"releases": [draft, STAGED, OLD]}
    await _call("halt_release", track="production", version_code=7)
    assert _put(releases) == [draft, {**STAGED, "status": "halted"}, OLD]


async def test_an_unclear_halt_still_names_the_lost_limit(releases):
    targeting = {"countries": ["VN"], "includeRestOfWorld": True}
    releases.answers["GET", PRODUCTION] = {"releases": [{**STAGED, "countryTargeting": targeting}]}
    releases.answers[COMMIT] = [_error(400), _error(503)]
    result = await _call("halt_release", track="production", version_code=7)
    assert result["success"] is False
    assert "limit to VN and the rest of the world" in result["message"]
    assert "may have been applied" in result["message"]


async def test_a_limit_can_include_the_rest_of_the_world(releases):
    limit = {"countries": ["VN"], "rest_of_world": True}
    arguments = {"track": "production", "version_code": 7, "rollout_percentage": 20}
    await _call("update_rollout", **arguments, **limit)
    expected = {"countries": ["VN"], "includeRestOfWorld": True}
    assert _put(releases)[0]["countryTargeting"] == expected
    refused = await _call("update_rollout", **arguments, rest_of_world=True)
    assert "only goes with countries" in refused["error"]


async def test_a_promoted_draft_leaves_the_live_releases_alone(releases):
    draft = {"versionCodes": ["8"], "status": "draft"}
    releases.answers["GET", f"{EDIT}/tracks/beta"] = {"releases": [{**OLD, "versionCodes": ["9"]}]}
    releases.answers["GET", PRODUCTION] = {"releases": [draft, STAGED, OLD]}
    arguments = {"from_track": "beta", "to_track": "production", "version_code": 9}
    await _call("promote_release", **arguments, draft=True)
    [sent, *others] = _put(releases)
    assert (sent["versionCodes"], sent["status"]) == (["9"], "draft")
    assert others == [STAGED, OLD]


@pytest.mark.parametrize("refused_at", [("PUT", PRODUCTION), COMMIT])
async def test_a_release_limited_to_countries_can_always_be_halted(releases, refused_at):
    limited = {**STAGED, "countryTargeting": {"countries": ["VN"]}}
    releases.answers["GET", PRODUCTION] = {"releases": [limited, OLD]}
    releases.answers[refused_at] = [_error(400), {}]
    result = await _call("halt_release", track="production", version_code=7)
    assert result["success"] is True
    assert "limit to VN" in result["message"]
    first, second = [b["releases"] for m, p, b in releases.sent if (m, p) == ("PUT", PRODUCTION)]
    assert first == [{**limited, "status": "halted"}, OLD]
    assert second == [{**STAGED, "status": "halted"}, OLD]


async def test_halting_keeps_the_countries_when_google_accepts_them(releases):
    limited = {**STAGED, "countryTargeting": {"countries": ["VN"]}}
    releases.answers["GET", PRODUCTION] = {"releases": [limited, OLD]}
    result = await _call("halt_release", track="production", version_code=7)
    assert result["message"] == "Successfully halted version 7 on production"
    assert _put(releases) == [{**limited, "status": "halted"}, OLD]


async def test_a_promotion_takes_every_version_code_of_the_release(releases):
    source = {**STAGED, "versionCodes": ["7", "1007"]}
    releases.answers["GET", f"{EDIT}/tracks/beta"] = {"releases": [source]}
    await _call("promote_release", from_track="beta", to_track="production", version_code=7)
    [sent] = _put(releases)
    assert sent["versionCodes"] == ["7", "1007"]


async def test_a_release_limited_to_countries_is_not_completed_by_accident(releases):
    limited = {**STAGED, "countryTargeting": {"countries": ["VN", "TH"]}}
    releases.answers["GET", PRODUCTION] = {"releases": [limited, OLD]}
    arguments = {"track": "production", "version_code": 7, "rollout_percentage": 100}
    refused = await _call("update_rollout", **arguments)
    assert refused["success"] is False
    assert "VN, TH" in refused["message"]
    assert (releases.commits, releases.count("DELETE", EDIT)) == (0, 1)
    await _call("update_rollout", **arguments, all_countries=True)
    [sent] = _put(releases)
    assert (sent["status"], "countryTargeting" in sent) == ("completed", False)


async def test_a_promotion_keeps_the_name_and_the_update_priority(releases):
    arguments = {"from_track": "beta", "to_track": "production", "version_code": 7}
    await _call("promote_release", **arguments, rollout_percentage=20)
    assert _put(releases) == [{**STAGED, "userFraction": 0.2}]
    releases.sent.clear()
    await _call(
        "promote_release",
        **arguments,
        rollout_percentage=20,
        release_name="Hotfix",
        in_app_update_priority=0,
        countries=["VN"],
    )
    [sent] = _put(releases)
    assert (sent["name"], sent["inAppUpdatePriority"]) == ("Hotfix", 0)
    assert sent["countryTargeting"] == {"countries": ["VN"]}


@pytest.mark.parametrize(
    ("tool", "extra"),
    [("deploy_app", {}), ("deploy_app_multilang", {"release_notes": {"en-US": "New"}})],
)
async def test_a_deployment_sends_its_options(releases, tool, extra):
    result = await _call(
        tool,
        file_path=releases.file,
        track="production",
        draft=True,
        release_name=" Eight ",
        in_app_update_priority=5,
        device_tier_config_id="LATEST",
        **extra,
    )
    [sent, *live] = _put(releases)
    assert live == [STAGED, OLD]
    sent.pop("releaseNotes", None)
    assert sent == {
        "versionCodes": ["8"],
        "status": "draft",
        "name": "Eight",
        "inAppUpdatePriority": 5,
    }
    assert "not published" in result["message"]
    assert releases.uploads[0]["deviceTierConfigId"] == ["LATEST"]


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"in_app_update_priority": 6}, "from 0 to 5"),
        ({"draft": True, "rollout_percentage": 20}, "A draft has no"),
        ({"draft": True, "countries": ["VN"]}, "A draft has no"),
        ({"countries": ["VN"]}, "staged rollout on the production track"),
        ({"countries": ["vn"], "rollout_percentage": 20}, "two-letter codes"),
        ({"countries": ["VN"], "rollout_percentage": 20, "to_track": "beta"}, "staged rollout"),
    ],
)
async def test_options_google_refuses_are_refused_before_an_upload(releases, options, message):
    track = options.pop("to_track", "production")
    promoted = await _call(
        "promote_release", from_track="beta", to_track=track, version_code=7, **options
    )
    deployed = await _call("deploy_app", file_path=releases.file, track=track, **options)
    assert message in promoted["error"]
    assert message in deployed["error"]
    assert releases.sent == []
    assert releases.uploads == []


async def test_uploads_send_their_options(releases, tmp_path):
    await _call("upload_bundle", bundle_path=releases.file, device_tier_config_id="12")
    image = tmp_path / "icon.png"
    image.write_bytes(b"png")
    arguments = {"language": "en-US", "image_type": "icon", "image_path": str(image)}
    await _call("upload_image", **arguments)
    await _call("upload_image", **arguments, ai_generated=True)
    await _call("upload_image", **arguments, ai_generated=False)
    assert releases.uploads[0]["deviceTierConfigId"] == ["12"]
    assert [u.get("aiGeneratedState") for u in releases.uploads[1:]] == [
        None,
        ["aiGeneratedStateAiGeneratedDeveloperAttested"],
        ["aiGeneratedStateNotAiGenerated"],
    ]


# --- after a rejection ---------------------------------------------------------------------

ASKS = (
    400,
    {
        "error": {
            "code": 400,
            "message": "Changes cannot be sent for review automatically. Please set the query "
            "parameter changesNotSentForReview to true.",
        }
    },
)
EDITS: list[tuple[str, dict[str, Any]]] = [
    ("update_rollout", {"track": "production", "version_code": 7, "rollout_percentage": 50}),
    ("halt_release", {"track": "production", "version_code": 7}),
    ("update_testers", {"track": "beta", "google_groups": ["qa@example.com"]}),
]


@pytest.mark.parametrize(("tool", "arguments"), EDITS)
async def test_changes_are_not_parked_without_permission(releases, monkeypatch, tool, arguments):
    monkeypatch.delenv(client_module.NOT_SENT_FOR_REVIEW_ENV, raising=False)
    releases.answers["PUT", f"{EDIT}/testers/beta"] = {}
    releases.answers[COMMIT] = ASKS
    result = await _call(tool, **arguments)
    assert result["success"] is False
    assert client_module.NOT_SENT_FOR_REVIEW_ENV in result["error"]
    assert (releases.commits, releases.count("DELETE", EDIT)) == (1, 1)


@pytest.mark.parametrize(("tool", "arguments"), EDITS)
async def test_parked_changes_are_reported_by_every_tool(releases, monkeypatch, tool, arguments):
    monkeypatch.setenv(client_module.NOT_SENT_FOR_REVIEW_ENV, "1")
    releases.answers["PUT", f"{EDIT}/testers/beta"] = {}
    releases.answers[COMMIT] = [ASKS, {"id": "e1"}, {"id": "e1"}]
    result = await _call(tool, **arguments)
    assert result["success"] is True
    assert "NOT sent for review" in result["review_notice"]
    commits = [q for q, r in zip(releases.queries, releases.sent, strict=True) if r[:2] == COMMIT]
    assert [q.get("changesNotSentForReview") for q in commits] == [None, ["true"]]

    # An app in a normal state never gets the parameter, which Google would refuse.
    result = await _call(tool, **arguments)
    assert result["success"] is True
    assert "review_notice" not in result
    assert "changesNotSentForReview" not in releases.queries[-1]


@pytest.mark.parametrize("returned", ["r['message']", "{'ok': r['success']}", "[1]"])
async def test_the_notice_survives_a_code_mode_program(releases, monkeypatch, returned):
    monkeypatch.setenv(client_module.NOT_SENT_FOR_REVIEW_ENV, "1")
    releases.answers[COMMIT] = [ASKS, {"id": "e1"}]
    tool, arguments = EDITS[0]
    call = f"call_tool('{tool}', { ({'package_name': PKG} | arguments)!r})"
    program = f"r = await {call}\nreturn {returned}"
    coded = FastMCP("coded", middleware=[ReviewNoticeMiddleware()], transforms=[CodeMode()])
    coded.tool(getattr(server, tool))
    async with Client(coded) as client:
        result = await client.call_tool("execute", {"code": program})
    assert "NOT sent for review" in " ".join(block.text for block in result.content)


async def test_the_notice_survives_a_program_that_fails_later(releases, monkeypatch):
    monkeypatch.setenv(client_module.NOT_SENT_FOR_REVIEW_ENV, "1")
    releases.answers[COMMIT] = [ASKS, {"id": "e1"}]
    tool, arguments = EDITS[0]
    call = f"call_tool('{tool}', { ({'package_name': PKG} | arguments)!r})"
    coded = FastMCP("coded", middleware=[ReviewNoticeMiddleware()], transforms=[CodeMode()])
    coded.tool(getattr(server, tool))
    async with Client(coded) as client:
        result = await client.call_tool(
            "execute", {"code": f"r = await {call}\nreturn r['nope']"}, raise_on_error=False
        )
    assert result.is_error
    assert "nope" in result.content[0].text
    assert "NOT sent for review" in result.content[0].text


async def test_an_unclear_second_commit_is_not_reported_as_parked(releases, monkeypatch):
    monkeypatch.setenv(client_module.NOT_SENT_FOR_REVIEW_ENV, "1")
    releases.answers[COMMIT] = [ASKS, _error(503)]
    result = await _call(*EDITS[0][:1], **EDITS[0][1])
    assert result["success"] is False
    assert "may have been applied" in result["message"]
    assert "review_notice" not in result


async def test_other_refusals_are_not_repeated(releases, monkeypatch):
    monkeypatch.setenv(client_module.NOT_SENT_FOR_REVIEW_ENV, "1")
    releases.answers[COMMIT] = _error(400)
    result = await _call(*EDITS[0][:1], **EDITS[0][1])
    assert result["success"] is False
    assert releases.commits == 1
