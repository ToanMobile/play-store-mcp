"""Tests for the Publisher read additions: review fields/filters, track releases,
country availability, region price conversion and compact subscriptions.

list_track_releases tests are adapted from lusky3/play-store-mcp (MIT).
"""

from __future__ import annotations

import json
import time
from unittest.mock import MagicMock, patch

import pytest
from fastmcp import Client
from googleapiclient.errors import HttpError

import play_store_mcp.client as client_module
import play_store_mcp.server as server
from play_store_mcp.client import PlayStoreClient, PlayStoreClientError

PKG = "com.example.app"


def _http_error(reason: str = "boom", status: int = 400) -> HttpError:
    resp = MagicMock()
    resp.status = status
    resp.reason = reason
    err = HttpError(resp, b"{}")
    err.reason = reason
    return err


def _client(service: MagicMock) -> PlayStoreClient:
    client = PlayStoreClient(credentials_json={"type": "service_account"})
    client._service = service
    return client


# ---------------------------------------------------------------------------
# Reviews: new fields and client-side filters
# ---------------------------------------------------------------------------


def _review(rid: str, stars: int, *, version: int = 10, replied: bool = False) -> dict:
    comments: list[dict] = [
        {
            "userComment": {
                "text": f"review {rid}",
                "starRating": stars,
                "appVersionCode": version,
                "thumbsUpCount": 3,
                "thumbsDownCount": 1,
                "originalText": f"original {rid}",
                "deviceMetadata": {"productName": "Pixel", "ramMb": 8192},
            }
        }
    ]
    if replied:
        comments.append({"developerComment": {"text": "thanks"}})
    return {"reviewId": rid, "authorName": "A", "comments": comments}


def _reviews_service(pages: list[dict]) -> MagicMock:
    service = MagicMock()
    service.reviews.return_value.list.return_value.execute.side_effect = pages
    return service


def test_review_exposes_thumbs_device_and_original_text():
    service = _reviews_service([{"reviews": [_review("r1", 5)]}])
    [review] = _client(service).get_reviews(PKG, max_results=5)
    assert review.thumbs_up_count == 3
    assert review.thumbs_down_count == 1
    assert review.original_text == "original r1"
    assert review.device_metadata == {"productName": "Pixel", "ramMb": 8192}


def test_review_without_new_fields_defaults_to_none():
    data = {"reviewId": "x", "comments": [{"userComment": {"text": "t", "starRating": 4}}]}
    service = _reviews_service([{"reviews": [data]}])
    [review] = _client(service).get_reviews(PKG)
    assert review.thumbs_up_count is None
    assert review.device_metadata is None
    assert review.original_text is None


def test_review_filters_page_until_enough_matches():
    service = _reviews_service(
        [
            {
                "reviews": [_review("a", 5), _review("b", 1), _review("c", 2, replied=True)],
                "tokenPagination": {"nextPageToken": "p2"},
            },
            {"reviews": [_review("d", 2, version=11), _review("e", 1)]},
        ]
    )
    got = _client(service).get_reviews(PKG, max_results=10, max_stars=2, unreplied_only=True)
    assert [r.review_id for r in got] == ["b", "d", "e"]
    calls = service.reviews.return_value.list.call_args_list
    assert calls[0].kwargs["maxResults"] == 100  # filtering asks for full pages
    assert calls[1].kwargs["token"] == "p2"


def test_review_filter_by_version_and_min_stars():
    service = _reviews_service(
        [{"reviews": [_review("a", 5, version=10), _review("b", 5, version=11), _review("c", 3)]}]
    )
    got = _client(service).get_reviews(PKG, min_stars=4, version_code=11)
    assert [r.review_id for r in got] == ["b"]


@pytest.mark.parametrize(
    "kwargs",
    [{"min_stars": 0}, {"max_stars": 6}, {"min_stars": 4, "max_stars": 2}],
)
def test_review_filter_bounds_rejected_before_api_call(kwargs):
    service = _reviews_service([])
    with pytest.raises(PlayStoreClientError):
        _client(service).get_reviews(PKG, **kwargs)
    service.reviews.assert_not_called()


def test_review_filter_returns_at_most_max_results():
    service = _reviews_service(
        [
            {
                "reviews": [_review(str(i), 1) for i in range(5)],
                "tokenPagination": {"nextPageToken": "p2"},
            },
            {"reviews": [_review("x", 1)]},
        ]
    )
    got = _client(service).get_reviews(PKG, max_results=3, max_stars=1)
    assert [r.review_id for r in got] == ["0", "1", "2"]
    # Enough matches on page one: page two is never fetched.
    assert service.reviews.return_value.list.call_count == 1


def test_review_paging_stops_on_repeated_token():
    page = {"reviews": [_review("a", 5)], "tokenPagination": {"nextPageToken": "same"}}
    service = _reviews_service([page] * 5)
    got = _client(service).get_reviews(PKG, max_results=50, max_stars=1)
    assert got == []
    assert service.reviews.return_value.list.call_count == 2


def test_review_paging_is_capped_to_protect_quota():
    import play_store_mcp.client as client_module

    pages = [
        {"reviews": [_review(f"r{i}", 5)], "tokenPagination": {"nextPageToken": f"t{i}"}}
        for i in range(50)
    ]
    service = _reviews_service(pages)
    got = _client(service).get_reviews(PKG, max_results=50, max_stars=1)
    assert got == []
    assert service.reviews.return_value.list.call_count == client_module.MAX_REVIEW_PAGES


def test_get_reviews_rejects_invalid_package_before_api_call():
    service = _reviews_service([])
    with pytest.raises(PlayStoreClientError):
        _client(service).get_reviews("not a package")
    service.reviews.assert_not_called()


def test_get_reviews_tool_documents_api_limits():
    doc = server.get_reviews.__doc__ or ""
    assert "LAST 7 DAYS" in doc
    assert "WITH TEXT" in doc
    assert "200 GET requests per hour" in doc
    assert "not in any Play API" in doc


# ---------------------------------------------------------------------------
# list_track_releases (adapted from upstream lusky3/play-store-mcp)
# ---------------------------------------------------------------------------


def _releases_list(service: MagicMock) -> MagicMock:
    return service.applications.return_value.tracks.return_value.releases.return_value.list


def test_list_track_releases_maps_states():
    service = MagicMock()
    _releases_list(service).return_value.execute.return_value = {
        "releases": [
            {
                "releaseName": "1.0 (10)",
                "track": "production",
                "releaseLifecycleState": "RELEASE_LIFECYCLE_STATE_IN_REVIEW",
                "activeArtifacts": [{"versionCode": 10}],
            },
            {"track": "production", "releaseLifecycleState": "RELEASE_LIFECYCLE_STATE_PUBLISHED"},
        ]
    }
    result = _client(service).list_track_releases(PKG, "production")
    _releases_list(service).assert_called_once_with(parent=f"applications/{PKG}/tracks/production")
    assert [r.lifecycle_state for r in result] == ["IN_REVIEW", "PUBLISHED"]
    assert result[0].release_name == "1.0 (10)"
    assert result[0].active_artifacts == [{"versionCode": 10}]
    assert result[1].active_artifacts == []
    assert result[1].release_name is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("IN_REVIEW", "IN_REVIEW"), ("RELEASE_LIFECYCLE_STATE_NEW_ONE", "NEW_ONE"), ("", None)],
)
def test_list_track_releases_state_mapping(raw, expected):
    service = MagicMock()
    _releases_list(service).return_value.execute.return_value = {
        "releases": [{"releaseLifecycleState": raw}]
    }
    assert _client(service).list_track_releases(PKG, "beta")[0].lifecycle_state == expected


def test_list_track_releases_empty_and_http_error():
    service = MagicMock()
    _releases_list(service).return_value.execute.return_value = {}
    assert _client(service).list_track_releases(PKG, "production") == []
    _releases_list(service).return_value.execute.side_effect = _http_error("nope")
    with pytest.raises(PlayStoreClientError, match="nope"):
        _client(service).list_track_releases(PKG, "production")


@pytest.mark.parametrize("track", ["", "  ", ".", "..", "a/b", "x?y", "x#y", "x%2F", "a\nb"])
def test_unsafe_track_rejected_before_api_call(track):
    service = MagicMock()
    with pytest.raises(PlayStoreClientError, match="Invalid track name"):
        _client(service).list_track_releases(PKG, track)
    with pytest.raises(PlayStoreClientError, match="Invalid track name"):
        _client(service).get_country_availability(PKG, track)
    service.applications.assert_not_called()
    service.edits.assert_not_called()


@pytest.mark.parametrize("pkg", ["", "app", "com..x", "com/x.y", "1com.x", "com.x/../y"])
def test_invalid_package_rejected_before_api_call(pkg):
    service = MagicMock()
    for call in (
        lambda c: c.list_track_releases(pkg, "production"),
        lambda c: c.get_country_availability(pkg, "production"),
        lambda c: c.convert_region_prices(pkg, "USD", 1),
    ):
        with pytest.raises(PlayStoreClientError, match="Invalid package name"):
            call(_client(service))
    assert service.mock_calls == []


# ---------------------------------------------------------------------------
# Country availability (throwaway edit)
# ---------------------------------------------------------------------------


def test_country_availability_uses_and_deletes_edit():
    service = MagicMock()
    service.edits.return_value.insert.return_value.execute.return_value = {"id": "e1"}
    get = service.edits.return_value.countryavailability.return_value.get
    get.return_value.execute.return_value = {"countries": [{"countryCode": "VN"}]}
    out = _client(service).get_country_availability(PKG, "production")
    assert out == {"countries": [{"countryCode": "VN"}]}
    get.assert_called_once_with(packageName=PKG, editId="e1", track="production")
    service.edits.return_value.delete.assert_called_once_with(packageName=PKG, editId="e1")
    service.edits.return_value.commit.assert_not_called()


def test_country_availability_gets_service_before_opening_edit():
    client = _client(MagicMock())
    order: list[str] = []
    with (
        patch.object(client, "_get_service", side_effect=RuntimeError("auth")) as get_service,
        patch.object(client, "_create_edit", side_effect=lambda *_: order.append("edit")),
        pytest.raises(RuntimeError),
    ):
        client.get_country_availability(PKG, "production")
    get_service.assert_called_once()
    assert order == []  # no edit was opened, so none can leak


def test_country_availability_deletes_edit_on_error():
    service = MagicMock()
    service.edits.return_value.insert.return_value.execute.return_value = {"id": "e2"}
    get = service.edits.return_value.countryavailability.return_value.get
    get.return_value.execute.side_effect = _http_error("Track not found", 404)
    with pytest.raises(PlayStoreClientError, match="Track not found"):
        _client(service).get_country_availability(PKG, "nope")
    service.edits.return_value.delete.assert_called_once_with(packageName=PKG, editId="e2")
    service.edits.return_value.commit.assert_not_called()


# ---------------------------------------------------------------------------
# convertRegionPrices
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("price", "units", "nanos"),
    [
        ("4.99", 4, 990_000_000),
        ("0", 0, 0),
        ("12", 12, 0),
        ("0.000000001", 0, 1),
        # Trailing zeros are the same value, not extra precision.
        ("4.9900000000", 4, 990_000_000),
        ("0.10000000000", 0, 100_000_000),
        ("1e2", 100, 0),
        ("999999999999.999999999", 999_999_999_999, 999_999_999),
        # Zero with a huge exponent is still zero, without exponent arithmetic.
        ("0e999999999", 0, 0),
        ("-0E+999999999", 0, 0),
    ],
)
def test_price_to_money(price, units, nanos):
    assert server._price_to_money(price) == (units, nanos)


@pytest.mark.parametrize(
    "price",
    [
        "",
        "abc",
        "-1",
        "NaN",
        "Infinity",
        "1.0000000001",
        "1e12",
        "1e-999999999",
        "1" * 65,
        "1_000",
        "\uff14.\uff19\uff19",  # fullwidth 4.99
        "\u0664.\u0669\u0669",  # Arabic-Indic 4.99
        "4.99 USD",
    ],
)
def test_price_to_money_rejects_bad_values(price):
    with pytest.raises(PlayStoreClientError, match="Invalid price"):
        server._price_to_money(price)


def test_overlong_price_is_rejected_by_length():
    # 65 chars, value 1: only the length check rejects it.
    with pytest.raises(PlayStoreClientError, match="too long"):
        server._price_to_money("1." + "0" * 63)


def test_huge_exponent_price_is_rejected_instantly():
    # "1e999999999" passes the finite/non-negative checks; converting it to
    # an int would build a billion-digit number and hang the server.
    started = time.monotonic()
    with pytest.raises(PlayStoreClientError, match="below 10"):
        server._price_to_money("1e999999999")
    assert time.monotonic() - started < 1


def test_convert_region_prices_tool_builds_money_body():
    service = MagicMock()
    convert = service.monetization.return_value.convertRegionPrices
    convert.return_value.execute.return_value = {"regionVersion": {"version": "2026"}}
    client = _client(service)
    with patch.object(server, "get_client_from_context", return_value=client):
        out = server.convert_region_prices(PKG, "4.99", "usd", "P1")
    assert out == {"regionVersion": {"version": "2026"}}
    convert.assert_called_once_with(
        packageName=PKG,
        body={
            "price": {"currencyCode": "USD", "units": "4", "nanos": 990_000_000},
            "productTaxCategoryCode": "P1",
        },
    )


@pytest.mark.parametrize("currency", ["US", "USDT", "12$", "", "uß", "\uff35\uff33\uff24"])
def test_convert_region_prices_rejects_bad_currency(currency):
    client = MagicMock()
    with (
        patch.object(server, "get_client_from_context", return_value=client),
        pytest.raises(PlayStoreClientError, match="currency"),
    ):
        server.convert_region_prices(PKG, "1.00", currency)
    client.convert_region_prices.assert_not_called()


# ---------------------------------------------------------------------------
# list_subscriptions compaction (upstream #190)
# ---------------------------------------------------------------------------


def _subscriptions_service() -> MagicMock:
    service = MagicMock()
    service.monetization.return_value.subscriptions.return_value.list.return_value.execute.return_value = {
        "subscriptions": [
            {
                "productId": "pro",
                "basePlans": [
                    {
                        "basePlanId": "m",
                        "regionalConfigs": [{"regionCode": "US"}, {"regionCode": "VN"}],
                    },
                    {"basePlanId": "y"},
                    {"basePlanId": "draft", "regionalConfigs": None},
                ],
            }
        ]
    }
    return service


def test_list_subscriptions_summarizes_regional_prices_by_default():
    # The real PlayStoreClient parses a mocked API response, so the key the
    # summarizer matches is the one the client actually produces.
    client = _client(_subscriptions_service())
    with patch.object(server, "get_client_from_context", return_value=client):
        [sub] = server.list_subscriptions(PKG)
    assert sub["product_id"] == "pro"
    assert sub["base_plans"] == [
        {"basePlanId": "m", "regionalConfigCount": 2},
        # Google omits empty repeated fields: no key means zero regions.
        {"basePlanId": "y", "regionalConfigCount": 0},
        {"basePlanId": "draft", "regionalConfigCount": 0},
    ]


def test_list_subscriptions_can_include_regional_prices():
    client = _client(_subscriptions_service())
    with patch.object(server, "get_client_from_context", return_value=client):
        [sub] = server.list_subscriptions(PKG, include_regional_prices=True)
    assert sub["base_plans"][0]["regionalConfigs"] == [{"regionCode": "US"}, {"regionCode": "VN"}]
    assert sub["base_plans"][2]["regionalConfigs"] is None


# ---------------------------------------------------------------------------
# Read-only mode and annotations
# ---------------------------------------------------------------------------


def test_new_publisher_tools_run_in_read_only_mode(monkeypatch):
    monkeypatch.setattr(server, "READ_ONLY", True)
    client = MagicMock()
    client.list_track_releases.return_value = []
    client.get_country_availability.return_value = {"countries": []}
    client.convert_region_prices.return_value = {"convertedRegionPrices": {}}
    client.get_reviews.return_value = client_module.ReviewList()
    with patch.object(server, "get_client_from_context", return_value=client):
        assert server.list_track_releases(PKG, "production") == []
        assert server.get_country_availability(PKG) == {"countries": []}
        assert server.convert_region_prices(PKG, "1", "USD") == {"convertedRegionPrices": {}}
        assert server.get_reviews(PKG, min_stars=1, unreplied_only=True)["reviews"] == []
    client.list_track_releases.assert_called_once()
    client.get_country_availability.assert_called_once()
    client.convert_region_prices.assert_called_once()
    client.get_reviews.assert_called_once()


async def test_new_publisher_tools_run_through_mcp_in_read_only_mode(monkeypatch):
    # Through the MCP protocol with READ_ONLY on: the new read tools answer
    # (convert_region_prices is a POST and get_country_availability opens and
    # deletes an edit, yet both are reads), while a write tool is refused.
    monkeypatch.setattr(server, "READ_ONLY", True)
    client = MagicMock()
    client.list_track_releases.return_value = []
    client.get_country_availability.return_value = {"countries": []}
    client.convert_region_prices.return_value = {"convertedRegionPrices": {}}
    client.get_reviews.return_value = client_module.ReviewList()
    client.list_subscriptions.return_value = []
    calls = {
        "list_track_releases": {"package_name": PKG, "track": "production"},
        "get_country_availability": {"package_name": PKG},
        "convert_region_prices": {"package_name": PKG, "price": "1", "currency_code": "USD"},
        "get_reviews": {"package_name": PKG, "min_stars": 1, "unreplied_only": True},
        "list_subscriptions": {"package_name": PKG},
    }
    with patch.object(server, "get_client_from_context", return_value=client):
        async with Client(server.mcp) as mcp_client:
            for name, args in calls.items():
                result = await mcp_client.call_tool(name, args, raise_on_error=False)
                assert not result.is_error, (name, result.content)
                assert "read-only" not in json.dumps(result.structured_content), name
            blocked = await mcp_client.call_tool(
                "reply_to_review",
                {"package_name": PKG, "review_id": "r", "reply_text": "t"},
                raise_on_error=False,
            )
    assert "read-only mode" in json.dumps(blocked.structured_content)
    for method in (
        "list_track_releases",
        "get_country_availability",
        "convert_region_prices",
        "get_reviews",
        "list_subscriptions",
    ):
        getattr(client, method).assert_called_once()
    client.reply_to_review.assert_not_called()


async def test_new_publisher_tools_are_annotated_read_only():
    tools = {t.name: t for t in await server.mcp.list_tools()}
    for name in ("list_track_releases", "get_country_availability", "convert_region_prices"):
        assert tools[name].annotations.readOnlyHint is True, name
