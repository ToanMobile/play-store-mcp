"""Tests for the Android Vitals (Play Developer Reporting API) surface.

Metric/dimension names are checked against the discovery document bundled
with google-api-python-client, so a typo (like the old
``stuckBackgroundWakelockRate`` metric, which the API rejects) fails here
instead of at runtime.
"""

from __future__ import annotations

import http.client
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import googleapiclient
import httplib2
import pytest
from fastmcp import Client
from google.auth.exceptions import TransportError
from googleapiclient.errors import HttpError

import play_store_mcp.reporting_client as rc
import play_store_mcp.server as server
from play_store_mcp.client import PlayStoreClientError

PKG = "com.example.app"

_DISCOVERY = json.loads(
    (
        Path(googleapiclient.__file__).parent
        / "discovery_cache"
        / "documents"
        / "playdeveloperreporting.v1beta1.json"
    ).read_text()
)
_SCHEMA_PREFIX = "GooglePlayDeveloperReportingV1beta1"
# metric set name (as used by the client) -> discovery schema stem
_SCHEMA_STEMS = {
    "crashrate": "CrashRate",
    "anrrate": "AnrRate",
    "stuckbackgroundwakelockrate": "StuckBackgroundWakelockRate",
    "excessivewakeuprate": "ExcessiveWakeupRate",
    "slowstartrate": "SlowStartRate",
    "slowrenderingrate": "SlowRenderingRate",
    "lmkrate": "LmkRate",
    "errorcounts": "ErrorCount",
    "anonrssandswapmemoryusage": "AnonRssAndSwapMemoryUsage",
    "bitmapmemoryusage": "BitmapMemoryUsage",
}


def _section(desc: str, title: str) -> list[str]:
    m = re.search(r"\*\*" + title + r":?\*\*(.*?)(\*\*[A-Z][^*]*:?\*\*|$)", desc, re.S)
    return re.findall(r"\* `(\w+)`", m.group(1)) if m else []


def _discovery_set(name: str) -> dict[str, list[str]]:
    desc = _DISCOVERY["schemas"][f"{_SCHEMA_PREFIX}{_SCHEMA_STEMS[name]}MetricSet"]["description"]
    agg = re.findall(
        r"\* (HOURLY|DAILY)",
        re.search(r"\*\*Supported aggregation periods:\*\*(.*?)\*\*", desc, re.S).group(1),
    )
    return {
        "metrics": _section(desc, "Supported metrics"),
        "dimensions": _section(desc, "Supported dimensions"),
        "required": _section(desc, "Required dimension"),
        "aggregation": agg,
    }


def _query_resource_pattern(name: str) -> str:
    res = _DISCOVERY["resources"]["vitals"]["resources"]
    node = res["errors"]["resources"]["counts"] if name == "errorcounts" else res[name]
    return node["methods"]["query"]["parameters"]["name"]["pattern"]


def _mock_service(pages: list[dict[str, Any]] | None = None, freshness: dict | None = None):
    """Service whose every vitals metric-set resource shares one query/get mock."""
    service = MagicMock()
    resource = MagicMock()
    pages = pages if pages is not None else [{"rows": []}]
    resource.query.return_value.execute.side_effect = list(pages)
    resource.get.return_value.execute.return_value = freshness or {}
    vitals = service.vitals.return_value
    for attr in _SCHEMA_STEMS:
        if attr != "errorcounts":
            getattr(vitals, attr).return_value = resource
    vitals.errors.return_value.counts.return_value = resource
    return service, resource


def _client(service: MagicMock) -> rc.ReportingClient:
    client = rc.ReportingClient(credentials_json={})
    client._service = service
    return client


# ---------------------------------------------------------------------------
# Discovery surface: what the legacy query_* helpers send must exist
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "metric_set"),
    [
        ("query_crash_rate", "crashrate"),
        ("query_anr_rate", "anrrate"),
        ("query_wakelock_rate", "stuckbackgroundwakelockrate"),
        ("query_wakeup_rate", "excessivewakeuprate"),
    ],
)
def test_legacy_queries_only_send_names_from_discovery(method, metric_set):
    service, resource = _mock_service()
    getattr(_client(service), method)(PKG, days=3)
    kwargs = resource.query.call_args.kwargs
    disc = _discovery_set(metric_set)
    sent = kwargs["body"]["metrics"]
    assert set(sent) <= set(disc["metrics"]), sent
    # Exactly the spec's defaults are sent (DAILY keeps the user-weighted ones).
    assert sent == list(rc.METRIC_SETS[metric_set].default_metrics)
    assert set(kwargs["body"]["dimensions"]) <= set(disc["dimensions"])
    assert re.match(_query_resource_pattern(metric_set), kwargs["name"])


def test_legacy_queries_send_the_documented_headline_metrics():
    expected = {
        "query_crash_rate": ("crashRate", "userPerceivedCrashRate7dUserWeighted"),
        "query_anr_rate": ("anrRate", "userPerceivedAnrRate28dUserWeighted"),
        "query_wakelock_rate": ("stuckBgWakelockRate", "stuckBgWakelockRate28dUserWeighted"),
        "query_wakeup_rate": ("excessiveWakeupRate", "excessiveWakeupRate7dUserWeighted"),
    }
    for method, names in expected.items():
        service, resource = _mock_service()
        getattr(_client(service), method)(PKG, days=3)
        sent = resource.query.call_args.kwargs["body"]["metrics"]
        for name in names:
            assert name in sent, (method, name)


@pytest.mark.parametrize("name", sorted(_SCHEMA_STEMS))
def test_metric_set_specs_match_discovery(name):
    spec = rc.METRIC_SETS[name]
    disc = _discovery_set(name)
    # Equality, not subset: every metric/dimension/period Google documents
    # must be queryable, and nothing else may be sent.
    assert set(spec.metrics) == set(disc["metrics"])
    assert set(spec.default_metrics) == set(spec.metrics)
    assert set(spec.dimensions) == set(disc["dimensions"])
    assert list(spec.required_dimensions) == disc["required"]
    assert set(spec.aggregation_periods) == set(disc["aggregation"])
    assert re.match(_query_resource_pattern(name), f"apps/{PKG}/{spec.resource_id}")
    # Every rate set exposes the user-weighted variants Play thresholds use.
    weighted = [m for m in disc["metrics"] if m.endswith("UserWeighted")]
    assert set(weighted) <= set(spec.metrics)


@pytest.mark.parametrize("name", sorted(_SCHEMA_STEMS))
def test_user_cohort_support_matches_request_schema(name):
    schema = _DISCOVERY["schemas"][f"{_SCHEMA_PREFIX}Query{_SCHEMA_STEMS[name]}MetricSetRequest"]
    assert rc.METRIC_SETS[name].supports_user_cohort == ("userCohort" in schema["properties"])


def test_every_discovery_metric_set_is_covered():
    schemas = {
        k[len(_SCHEMA_PREFIX) : -len("MetricSet")]
        for k in _DISCOVERY["schemas"]
        if k.startswith(_SCHEMA_PREFIX) and k.endswith("MetricSet")
    }
    assert schemas == set(_SCHEMA_STEMS.values())


# ---------------------------------------------------------------------------
# query_metric_set behaviour
# ---------------------------------------------------------------------------


def test_pagination_follows_next_page_token():
    service, resource = _mock_service(
        pages=[
            {"rows": [{"metrics": []}] * 2, "nextPageToken": "t1"},
            {"rows": [{"metrics": []}] * 3},
        ]
    )
    out = _client(service).query_metric_set(PKG, "crashrate", max_rows=10)
    assert len(out["rows"]) == 5
    assert out["truncated"] is False
    bodies = [c.kwargs["body"] for c in resource.query.call_args_list]
    assert "pageToken" not in bodies[0]
    assert bodies[1]["pageToken"] == "t1"
    assert bodies[0]["pageSize"] == 10
    assert bodies[1]["pageSize"] == 8  # only what is still needed


def test_max_rows_truncates_and_flags():
    service, resource = _mock_service(
        pages=[{"rows": [{"metrics": []}] * 4, "nextPageToken": "more"}]
    )
    out = _client(service).query_metric_set(PKG, "crashrate", max_rows=4)
    assert len(out["rows"]) == 4
    assert out["truncated"] is True
    assert resource.query.call_count == 1


@pytest.mark.parametrize(
    ("metric_set", "required"), [("slowstartrate", "startType"), ("errorcounts", "reportType")]
)
def test_required_dimension_is_added(metric_set, required):
    service, resource = _mock_service()
    out = _client(service).query_metric_set(PKG, metric_set, dimensions=["apiLevel"])
    dims = resource.query.call_args.kwargs["body"]["dimensions"]
    assert dims[0] == required
    assert "apiLevel" in dims
    assert out["dimensions"] == dims


def test_dimensions_and_filters_are_sent():
    service, resource = _mock_service()
    _client(service).query_metric_set(
        PKG,
        "anrrate",
        dimensions=["countryCode", "deviceModel"],
        filters={"countryCode": "VN", "deviceModel": "google/coral"},
        version_code="1500",
        user_cohort="APP_TESTERS",
    )
    body = resource.query.call_args.kwargs["body"]
    assert body["dimensions"] == ["countryCode", "deviceModel"]
    assert 'countryCode = "VN"' in body["filter"]
    assert 'deviceModel = "google/coral"' in body["filter"]
    assert 'versionCode = "1500"' in body["filter"]
    assert body["userCohort"] == "APP_TESTERS"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"metric_set": "nope"},
        {"metric_set": "crashrate", "metrics": ["stuckBackgroundWakelockRate"]},
        {"metric_set": "crashrate", "dimensions": ["issueId"]},
        {"metric_set": "errorcounts", "dimensions": ["countryCode"]},
        {"metric_set": "slowstartrate", "aggregation_period": "HOURLY"},
        {
            "metric_set": "crashrate",
            "aggregation_period": "HOURLY",
            "metrics": ["crashRate28dUserWeighted"],
        },
        {"metric_set": "errorcounts", "user_cohort": "OS_PUBLIC"},
        {"metric_set": "crashrate", "user_cohort": "EVERYONE"},
        {"metric_set": "crashrate", "version_code": '1" OR versionCode = "2'},
        {"metric_set": "crashrate", "filters": {"countryCode": 'VN" OR "1"="1'}},
        {"metric_set": "crashrate", "filters": {"issueId": "x"}},
        {"metric_set": "crashrate", "filters": {"versionCode": "abc"}},
        {"metric_set": "crashrate", "filters": {"versionCode": "1a"}},
        {"metric_set": "crashrate", "filters": {"deviceRamBucket": "4GB"}},
        {"metric_set": "crashrate", "filters": {"countryCode": "VN\n"}},
        {"metric_set": "crashrate", "version_code": "\u00b2"},
        {"metric_set": "crashrate", "package_name": "com/evil"},
        {"metric_set": "crashrate", "package_name": ""},
    ],
)
def test_invalid_input_is_rejected_before_any_api_call(kwargs):
    service, resource = _mock_service()
    package = kwargs.pop("package_name", PKG)
    with pytest.raises(PlayStoreClientError):
        _client(service).query_metric_set(package, **kwargs)
    # Neither the freshness lookup nor the query (nor even the resource
    # lookup) may happen for invalid input.
    service.vitals.assert_not_called()
    resource.get.assert_not_called()
    resource.query.assert_not_called()


def test_conflicting_version_code_is_rejected_before_any_api_call():
    service, resource = _mock_service()
    with pytest.raises(PlayStoreClientError, match="conflicts"):
        _client(service).query_metric_set(
            PKG, "crashrate", filters={"versionCode": "100"}, version_code="200"
        )
    resource.get.assert_not_called()
    resource.query.assert_not_called()
    # The same value given both ways is fine.
    _client(service).query_metric_set(
        PKG, "crashrate", filters={"versionCode": "100"}, version_code="100"
    )
    assert resource.query.call_args.kwargs["body"]["filter"] == 'versionCode = "100"'


def test_duplicate_metrics_are_sent_once():
    service, resource = _mock_service()
    _client(service).query_metric_set(
        PKG, "crashrate", metrics=["crashRate", "crashRate", "distinctUsers"]
    )
    assert resource.query.call_args.kwargs["body"]["metrics"] == ["crashRate", "distinctUsers"]


def test_legacy_queries_cap_rows_like_query_vitals():
    service, resource = _mock_service()
    _client(service).query_crash_rate(PKG, days=365)
    assert resource.query.call_args.kwargs["body"]["pageSize"] == rc.DEFAULT_MAX_ROWS


def test_duplicate_dimensions_are_sent_once():
    service, resource = _mock_service()
    _client(service).query_metric_set(
        PKG, "slowstartrate", dimensions=["versionCode", "versionCode", "startType", "startType"]
    )
    assert resource.query.call_args.kwargs["body"]["dimensions"] == ["versionCode", "startType"]


def test_int64_filter_values_accept_digits():
    service, resource = _mock_service()
    _client(service).query_metric_set(
        PKG, "crashrate", filters={"versionCode": "1500", "deviceRamBucket": "4096"}
    )
    assert resource.query.call_args.kwargs["body"]["filter"] == (
        'versionCode = "1500" AND deviceRamBucket = "4096"'
    )


def test_end_time_comes_from_freshness():
    fresh = {
        "freshnessInfo": {
            "freshnesses": [
                {
                    "aggregationPeriod": "HOURLY",
                    "latestEndTime": {"year": 2026, "month": 1, "day": 9, "hours": 5},
                },
                {
                    "aggregationPeriod": "DAILY",
                    "latestEndTime": {
                        "year": 2026,
                        "month": 1,
                        "day": 10,
                        "timeZone": {"id": "America/Los_Angeles"},
                    },
                },
            ]
        }
    }
    service, resource = _mock_service(freshness=fresh)
    _client(service).query_metric_set(PKG, "lmkrate", days=3)
    spec = resource.query.call_args.kwargs["body"]["timelineSpec"]
    assert spec["endTime"] == {
        "year": 2026,
        "month": 1,
        "day": 10,
        "timeZone": {"id": "America/Los_Angeles"},
    }
    assert spec["startTime"]["day"] == 7
    resource.get.assert_called_once_with(name=f"apps/{PKG}/lmkRateMetricSet")


def test_hourly_timeline_uses_utc_hours():
    fresh = {
        "freshnessInfo": {
            "freshnesses": [
                {
                    "aggregationPeriod": "HOURLY",
                    "latestEndTime": {"year": 2026, "month": 1, "day": 9, "hours": 5},
                }
            ]
        }
    }
    service, resource = _mock_service(freshness=fresh)
    _client(service).query_metric_set(PKG, "crashrate", days=1, aggregation_period="hourly")
    spec = resource.query.call_args.kwargs["body"]["timelineSpec"]
    assert spec["aggregationPeriod"] == "HOURLY"
    assert spec["endTime"] == {
        "year": 2026,
        "month": 1,
        "day": 9,
        "hours": 4,
        "timeZone": {"id": "UTC"},
    }
    assert spec["startTime"]["day"] == 8


def test_hourly_default_metrics_drop_user_weighted():
    service, resource = _mock_service()
    out = _client(service).query_metric_set(PKG, "anrrate", aggregation_period="HOURLY")
    sent = resource.query.call_args.kwargs["body"]["metrics"]
    assert sent == ["anrRate", "userPerceivedAnrRate", "distinctUsers"]
    assert out["metrics"] == sent


class _FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 3, 10, 15, 30, tzinfo=tz or UTC)


@pytest.fixture
def frozen_now(monkeypatch):
    monkeypatch.setattr(rc, "datetime", _FrozenDateTime)


def _forbidden():
    resp = MagicMock()
    resp.status = 403
    return HttpError(resp=resp, content=b"denied")


@pytest.mark.parametrize(
    "error",
    [
        _forbidden(),
        TimeoutError("read timed out"),
        OSError("tls eof"),
        httplib2.ServerNotFoundError("dns"),
        TransportError("token endpoint down"),
        http.client.IncompleteRead(b"partial"),
        ValueError("undecodable body"),
    ],
)
@pytest.mark.usefixtures("frozen_now")
def test_freshness_failure_falls_back_to_yesterday(error):
    service, resource = _mock_service()
    resource.get.return_value.execute.side_effect = error
    out = _client(service).query_metric_set(PKG, "crashrate", days=2)
    assert out["timelineSpec"] == {
        "aggregationPeriod": "DAILY",
        "startTime": {"year": 2026, "month": 3, "day": 7},
        "endTime": {"year": 2026, "month": 3, "day": 9},
    }
    resource.query.assert_called_once()


@pytest.mark.parametrize(
    "payload",
    [
        {"freshnessInfo": {"freshnesses": None}},
        {"freshnessInfo": []},
        {"freshnessInfo": {"freshnesses": ["DAILY"]}},
        {"freshnessInfo": {"freshnesses": [{"aggregationPeriod": "DAILY", "latestEndTime": "x"}]}},
        {
            "freshnessInfo": {
                "freshnesses": [
                    {"aggregationPeriod": "DAILY", "latestEndTime": {"year": 2026, "month": 1}}
                ]
            }
        },
        {
            "freshnessInfo": {
                "freshnesses": [
                    {
                        "aggregationPeriod": "DAILY",
                        "latestEndTime": {"year": 2026, "month": 13, "day": 1},
                    }
                ]
            }
        },
        {
            "freshnessInfo": {
                "freshnesses": [
                    {
                        "aggregationPeriod": "DAILY",
                        "latestEndTime": {"year": "2026", "month": 1, "day": 1},
                    }
                ]
            }
        },
        {"freshnessInfo": {"freshnesses": [{"aggregationPeriod": "HOURLY"}]}},
        {
            "freshnessInfo": {
                "freshnesses": [
                    {
                        "aggregationPeriod": "DAILY",
                        "latestEndTime": {
                            "year": 2026,
                            "month": 1,
                            "day": 1,
                            "timeZone": "America/Los_Angeles",
                        },
                    }
                ]
            }
        },
    ],
)
@pytest.mark.usefixtures("frozen_now")
def test_malformed_freshness_payload_falls_back(payload):
    # A 200 response whose body is not shaped as documented must not abort
    # the query: it gets the same fallback window as a failed lookup.
    service, resource = _mock_service(freshness=payload)
    out = _client(service).query_metric_set(PKG, "crashrate", days=2)
    assert out["timelineSpec"]["endTime"] == {"year": 2026, "month": 3, "day": 9}
    resource.query.assert_called_once()


@pytest.mark.usefixtures("frozen_now")
def test_malformed_hourly_freshness_falls_back_to_midnight():
    service, _resource = _mock_service(
        freshness={
            "freshnessInfo": {
                "freshnesses": [{"aggregationPeriod": "HOURLY", "latestEndTime": {"year": 2026}}]
            }
        }
    )
    out = _client(service).query_metric_set(PKG, "anrrate", days=1, aggregation_period="HOURLY")
    assert out["timelineSpec"]["endTime"]["day"] == 10
    assert out["timelineSpec"]["endTime"]["hours"] == 0


def test_freshness_lookup_does_not_retry_server_errors():
    service, resource = _mock_service()
    resource.get.return_value.method = "GET"
    resource.query.return_value.method = "POST"
    client = _client(service)
    with patch.object(rc, "_run_with_backoff", wraps=rc._run_with_backoff) as backoff:
        client.query_metric_set(PKG, "crashrate")
    flags = [c.kwargs["retry_server_errors"] for c in backoff.call_args_list]
    assert flags == [False, True]  # freshness GET: no 5xx retry; query POST: retried


@pytest.mark.usefixtures("frozen_now")
def test_hourly_freshness_failure_ends_at_end_of_yesterday():
    service, resource = _mock_service()
    resource.get.return_value.execute.side_effect = OSError("down")
    out = _client(service).query_metric_set(PKG, "anrrate", days=1, aggregation_period="HOURLY")
    utc = {"id": "UTC"}
    assert out["timelineSpec"]["endTime"] == {
        "year": 2026,
        "month": 3,
        "day": 10,
        "hours": 0,
        "timeZone": utc,
    }
    assert out["timelineSpec"]["startTime"] == {
        "year": 2026,
        "month": 3,
        "day": 9,
        "hours": 0,
        "timeZone": utc,
    }


def test_hourly_freshness_at_midnight_without_hours_key():
    # Proto3 JSON omits hours=0: midnight arrives as a bare date.
    fresh = {
        "freshnessInfo": {
            "freshnesses": [
                {
                    "aggregationPeriod": "HOURLY",
                    "latestEndTime": {
                        "year": 2026,
                        "month": 1,
                        "day": 9,
                        "timeZone": {"id": "UTC"},
                    },
                }
            ]
        }
    }
    service, resource = _mock_service(freshness=fresh)
    _client(service).query_metric_set(PKG, "crashrate", days=1, aggregation_period="HOURLY")
    spec = resource.query.call_args.kwargs["body"]["timelineSpec"]
    assert spec["endTime"] == {
        "year": 2026,
        "month": 1,
        "day": 8,
        "hours": 23,
        "timeZone": {"id": "UTC"},
    }


def test_pagination_stops_on_repeated_token():
    service, resource = _mock_service(
        pages=[
            {"rows": [{"metrics": []}], "nextPageToken": "same"},
            {"rows": [{"metrics": []}], "nextPageToken": "same"},
            {"rows": [{"metrics": []}], "nextPageToken": "same"},
        ]
    )
    out = _client(service).query_metric_set(PKG, "crashrate", max_rows=100)
    assert resource.query.call_count == 2
    assert len(out["rows"]) == 2
    assert out["truncated"] is True


def test_pagination_stops_on_empty_page_with_token():
    service, resource = _mock_service(
        pages=[
            {"rows": [{"metrics": []}], "nextPageToken": "a"},
            {"rows": [], "nextPageToken": "b"},
        ]
    )
    out = _client(service).query_metric_set(PKG, "crashrate", max_rows=100)
    assert resource.query.call_count == 2
    assert out["truncated"] is True


def test_pagination_page_budget_is_bounded():
    # A server that returns one row and a fresh token forever must not turn
    # one tool call into thousands of requests.
    pages = [{"rows": [{"metrics": []}], "nextPageToken": f"t{i}"} for i in range(50)]
    service, resource = _mock_service(pages=pages)
    out = _client(service).query_metric_set(PKG, "crashrate", max_rows=100)
    # ceil(100 / 100_000) + 2 slack pages
    assert resource.query.call_count == 3
    assert out["truncated"] is True
    assert "pages" in out["warning"]


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError("slow"),
        OSError("reset"),
        httplib2.HttpLib2Error("bad status"),
        http.client.IncompleteRead(b"partial"),
        ValueError("undecodable body"),
    ],
)
def test_transport_error_on_first_page_becomes_client_error(error):
    service, resource = _mock_service()
    resource.query.return_value.execute.side_effect = error
    with pytest.raises(PlayStoreClientError, match="query crashrate"):
        _client(service).query_metric_set(PKG, "crashrate")


def test_later_page_failure_keeps_collected_rows():
    resp = MagicMock()
    resp.status = 500
    service, _resource = _mock_service(
        pages=[
            {"rows": [{"metrics": []}, {"metrics": []}], "nextPageToken": "p2"},
            HttpError(resp=resp, content=b"boom"),
        ]
    )
    with patch.object(rc, "_run_with_backoff", side_effect=lambda fn, **_: fn()):
        out = _client(service).query_metric_set(PKG, "crashrate", max_rows=100)
    assert len(out["rows"]) == 2
    assert out["truncated"] is True
    assert out["nextPageToken"] == "p2"
    assert "Stopped after 2" in out["warning"]


@pytest.mark.parametrize(
    "error",
    [
        http.client.IncompleteRead(b"x"),
        ValueError("undecodable body"),
        PlayStoreClientError("retries exhausted"),
    ],
)
def test_later_page_non_http_failure_keeps_collected_rows(error):
    service, _resource = _mock_service(
        pages=[{"rows": [{"metrics": []}], "nextPageToken": "p2"}, error]
    )
    out = _client(service).query_metric_set(PKG, "crashrate", max_rows=100)
    assert len(out["rows"]) == 1
    assert out["truncated"] is True
    assert type(error).__name__ in out["warning"]


@pytest.mark.parametrize("body", [{"rows": "oops"}, {"rows": {"a": 1}}, {"rows": [1, 2]}, ["rows"]])
def test_malformed_first_page_becomes_client_error(body):
    service, _resource = _mock_service(pages=[body])
    with pytest.raises(PlayStoreClientError, match="malformed response"):
        _client(service).query_metric_set(PKG, "crashrate")


@pytest.mark.parametrize("token", [{"a": 1}, ["t"], 7, 0, [], {}, False])
def test_non_string_page_token_is_malformed(token):
    service, _resource = _mock_service(pages=[{"rows": [{"metrics": []}], "nextPageToken": token}])
    with pytest.raises(PlayStoreClientError, match="nextPageToken is not a string"):
        _client(service).query_metric_set(PKG, "crashrate")
    service, _resource = _mock_service(
        pages=[
            {"rows": [{"metrics": []}], "nextPageToken": "p2"},
            {"rows": [{"metrics": []}], "nextPageToken": token},
        ]
    )
    out = _client(service).query_metric_set(PKG, "crashrate", max_rows=100)
    assert len(out["rows"]) == 1  # the malformed page's rows are not kept
    assert out["truncated"] is True
    assert "nextPageToken is not a string" in out["warning"]


def test_parse_rows_skips_malformed_entries():
    rows = rc._parse_reporting_rows(
        [
            {"dimensions": "x", "metrics": None},
            {"dimensions": ["x", {"dimension": 5}], "metrics": [1, {"metric": None}]},
            {
                "startTime": "bad",
                "dimensions": [{"dimension": "versionCode", "int64Value": "10"}],
                "metrics": [{"metric": "crashRate", "decimalValue": {"value": "0.5"}}],
            },
        ]
    )
    assert rows[0] == {"date": {}, "versionCode": None}
    assert rows[1] == {"date": {}, "versionCode": None}
    assert rows[2] == {"date": {}, "versionCode": "10", "crashRate": 0.5}


def test_malformed_later_page_keeps_collected_rows():
    service, _resource = _mock_service(
        pages=[{"rows": [{"metrics": []}], "nextPageToken": "p2"}, {"rows": "oops"}]
    )
    out = _client(service).query_metric_set(PKG, "crashrate", max_rows=100)
    assert len(out["rows"]) == 1
    assert out["truncated"] is True
    assert "malformed response" in out["warning"]


def test_first_page_client_error_is_not_rewrapped():
    service, resource = _mock_service()
    resource.query.return_value.execute.side_effect = PlayStoreClientError("quota")
    with pytest.raises(PlayStoreClientError, match=r"^quota$"):
        _client(service).query_metric_set(PKG, "crashrate")


def test_anomaly_pagination_stops_on_repeated_token():
    service = MagicMock()
    lst = service.anomalies.return_value.list
    lst.return_value.execute.return_value = {"anomalies": [{"name": "a"}], "nextPageToken": "t"}
    out = _client(service).list_anomalies(PKG, max_results=500)
    assert lst.call_count == 2
    assert out["truncated"] is True


def test_query_http_error_becomes_client_error():
    service, resource = _mock_service()
    resp = MagicMock()
    resp.status = 400
    resource.query.return_value.execute.side_effect = HttpError(resp=resp, content=b"bad")
    with pytest.raises(PlayStoreClientError, match="Failed to query crashrate"):
        _client(service).query_metric_set(PKG, "crashrate")


def test_parse_rows_keeps_every_dimension():
    rows = rc._parse_reporting_rows(
        [
            {
                "startTime": {"year": 2026, "month": 1, "day": 1},
                "dimensions": [
                    {"dimension": "countryCode", "stringValue": "VN"},
                    {"dimension": "deviceRamBucket", "int64Value": "4096"},
                ],
                "metrics": [{"metric": "crashRate", "decimalValue": {"value": "0.01"}}],
            }
        ]
    )
    assert rows == [
        {
            "date": {"year": 2026, "month": 1, "day": 1},
            "versionCode": None,
            "countryCode": "VN",
            "deviceRamBucket": "4096",
            "crashRate": 0.01,
        }
    ]


# ---------------------------------------------------------------------------
# anomalies / apps
# ---------------------------------------------------------------------------


def test_list_anomalies_pages_and_filters():
    service = MagicMock()
    lst = service.anomalies.return_value.list
    lst.return_value.execute.side_effect = [
        {"anomalies": [{"name": "a1"}], "nextPageToken": "n"},
        {"anomalies": [{"name": "a2"}]},
    ]
    out = _client(service).list_anomalies(PKG, days=7, max_results=500)
    assert [a["name"] for a in out["anomalies"]] == ["a1", "a2"]
    first, second = (c.kwargs for c in lst.call_args_list)
    assert first["parent"] == f"apps/{PKG}"
    assert first["pageSize"] == 100  # API max
    assert first["filter"].startswith('activeBetween("') and first["filter"].endswith(
        ", UNBOUNDED)"
    )
    assert second["pageToken"] == "n"


def test_list_anomalies_without_days_has_no_filter():
    service = MagicMock()
    lst = service.anomalies.return_value.list
    lst.return_value.execute.return_value = {"anomalies": []}
    _client(service).list_anomalies(PKG, days=None)
    assert "filter" not in lst.call_args.kwargs


def test_fetch_release_filter_options_and_search_apps():
    service = MagicMock()
    apps = service.apps.return_value
    apps.fetchReleaseFilterOptions.return_value.execute.return_value = {"tracks": []}
    apps.search.return_value.execute.return_value = {"apps": [{"packageName": PKG}]}
    client = _client(service)
    assert client.fetch_release_filter_options(PKG) == {"tracks": []}
    apps.fetchReleaseFilterOptions.assert_called_once_with(name=f"apps/{PKG}")
    assert client.search_apps()["apps"] == [{"packageName": PKG}]


# ---------------------------------------------------------------------------
# Server tools
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["com/evil", "", "com.example.app\n", "../x"])
def test_list_anomalies_and_filter_options_reject_bad_package(bad):
    service = MagicMock()
    client = _client(service)
    with pytest.raises(PlayStoreClientError):
        client.list_anomalies(bad)
    with pytest.raises(PlayStoreClientError):
        client.fetch_release_filter_options(bad)
    service.anomalies.assert_not_called()
    service.apps.assert_not_called()


@pytest.mark.parametrize("error", [_forbidden(), OSError("reset"), ValueError("undecodable body")])
def test_fetch_release_filter_options_wraps_errors(error):
    service = MagicMock()
    service.apps.return_value.fetchReleaseFilterOptions.return_value.execute.side_effect = error
    with pytest.raises(PlayStoreClientError, match="release filter options"):
        _client(service).fetch_release_filter_options(PKG)


def test_search_apps_clamps_page_size_and_handles_failures():
    service = MagicMock()
    search = service.apps.return_value.search
    search.return_value.execute.return_value = {"apps": []}
    _client(service).search_apps(max_results=5000)
    assert search.call_args.kwargs["pageSize"] == 1000

    search.return_value.execute.side_effect = _forbidden()
    with pytest.raises(PlayStoreClientError, match="search apps"):
        _client(service).search_apps()

    search.return_value.execute.side_effect = [
        {"apps": [{"name": "apps/a"}], "nextPageToken": "t"},
        OSError("reset"),
    ]
    out = _client(service).search_apps(max_results=10)
    assert out["apps"] == [{"name": "apps/a"}]
    assert out["truncated"] is True
    assert "OSError" in out["warning"]


def test_list_anomalies_wraps_http_error():
    service = MagicMock()
    service.anomalies.return_value.list.return_value.execute.side_effect = _forbidden()
    with pytest.raises(PlayStoreClientError, match="list anomalies"):
        _client(service).list_anomalies(PKG)


@pytest.fixture
def fake_reporting():
    client = MagicMock()
    client.query_metric_set.return_value = {
        "metricSet": "x",
        "metrics": [],
        "dimensions": ["versionCode"],
        "timelineSpec": {},
        "rows": [],
        "truncated": False,
    }
    with patch.object(server, "get_reporting_client_from_context", return_value=client):
        yield client


@pytest.mark.parametrize(
    ("tool", "args", "metric_set", "expected_filters"),
    [
        ("get_slow_start_rate", {"start_type": "cold"}, "slowstartrate", {"startType": "COLD"}),
        ("get_slow_rendering_rate", {}, "slowrenderingrate", {}),
        ("get_lmk_rate", {}, "lmkrate", {}),
        ("get_error_counts", {"report_type": "crash"}, "errorcounts", {"reportType": "CRASH"}),
        ("get_error_counts", {"report_type": "anr"}, "errorcounts", {"reportType": "ANR"}),
        (
            "get_error_counts",
            {"report_type": "non_fatal"},
            "errorcounts",
            {"reportType": "NON_FATAL"},
        ),
        (
            "get_error_counts",
            {"report_type": "APPLICATION_NOT_RESPONDING"},
            "errorcounts",
            {"reportType": "ANR"},
        ),
        ("get_memory_usage", {"memory_type": "bitmap"}, "bitmapmemoryusage", {}),
        ("get_memory_usage", {}, "anonrssandswapmemoryusage", {}),
    ],
)
def test_vitals_tools_route_to_metric_sets(
    fake_reporting, tool, args, metric_set, expected_filters
):
    out = getattr(server, tool)(PKG, **args)
    call = fake_reporting.query_metric_set.call_args
    assert call.args == (PKG, metric_set)
    assert (call.kwargs["filters"] or {}) == expected_filters
    assert out["packageName"] == PKG
    assert "truncated" in out


def test_vitals_summary_reports_partial_data():
    client = MagicMock()
    client.query_crash_rate.return_value = {
        "rows": [],
        "truncated": True,
        "warning": "Stopped after 3 pages",
    }
    client.query_anr_rate.return_value = {"rows": [], "truncated": False}
    with patch.object(server, "get_reporting_client_from_context", return_value=client):
        out = server.get_vitals_summary(PKG)
    assert out["truncated"] is True
    assert out["warning"] == "crash: Stopped after 3 pages"

    client.query_crash_rate.return_value = {"rows": [], "truncated": False}
    with patch.object(server, "get_reporting_client_from_context", return_value=client):
        out = server.get_vitals_summary(PKG)
    assert out["truncated"] is False
    assert "warning" not in out


@pytest.mark.parametrize(("days", "period"), [(-5, 1), (0, None), (30, 30), (999, 365)])
def test_list_vitals_anomalies_reports_the_clamped_window(days, period):
    client = MagicMock()
    client.list_anomalies.return_value = {"anomalies": [], "truncated": False}
    with patch.object(server, "get_reporting_client_from_context", return_value=client):
        out = server.list_vitals_anomalies(PKG, days=days)
    assert out["periodDays"] == period
    assert client.list_anomalies.call_args.kwargs["days"] == period


def test_list_vitals_anomalies_reports_truncation_warning():
    client = MagicMock()
    client.list_anomalies.return_value = {
        "anomalies": [{"name": "a"}],
        "truncated": True,
        "warning": "Stopped after 1 items: OSError: reset",
    }
    with patch.object(server, "get_reporting_client_from_context", return_value=client):
        out = server.list_vitals_anomalies(PKG)
    assert out["truncated"] is True
    assert out["warning"] == "Stopped after 1 items: OSError: reset"
    assert out["totalAnomalies"] == 1


@pytest.mark.parametrize(
    ("tool", "method"),
    [
        ("get_crash_rate", "query_crash_rate"),
        ("get_anr_rate", "query_anr_rate"),
        ("get_wakelock_rate", "query_wakelock_rate"),
        ("get_wakeup_rate", "query_wakeup_rate"),
    ],
)
def test_legacy_rate_tools_report_truncation(tool, method):
    client = MagicMock()
    getattr(client, method).return_value = {
        "rows": [],
        "truncated": True,
        "warning": "Stopped after 3 pages",
    }
    with patch.object(server, "get_reporting_client_from_context", return_value=client):
        out = getattr(server, tool)(PKG)
    assert out["truncated"] is True
    assert out["warning"] == "Stopped after 3 pages"


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("get_slow_start_rate", {"start_type": "LUKEWARM"}),
        ("get_error_counts", {"report_type": "HANG"}),
        ("get_memory_usage", {"memory_type": "heap"}),
        ("query_vitals", {"metric_set": "battery"}),
    ],
)
def test_vitals_tools_reject_bad_enums(fake_reporting, tool, args):
    with pytest.raises(PlayStoreClientError):
        getattr(server, tool)(PKG, **args)
    fake_reporting.query_metric_set.assert_not_called()


def test_new_vitals_tools_work_in_read_only_mode(monkeypatch, fake_reporting):
    monkeypatch.setattr(server, "READ_ONLY", True)
    fake_reporting.list_anomalies.return_value = {"anomalies": [], "truncated": False}
    fake_reporting.search_apps.return_value = {"apps": [], "truncated": False}
    fake_reporting.fetch_release_filter_options.return_value = {"tracks": []}
    for tool, args in (
        ("query_vitals", ("crashrate",)),
        ("get_slow_start_rate", ()),
        ("get_slow_rendering_rate", ()),
        ("get_lmk_rate", ()),
        ("get_error_counts", ()),
        ("get_memory_usage", ()),
    ):
        out = getattr(server, tool)(PKG, *args)
        assert out["packageName"] == PKG, tool
        assert "rows" in out, tool
    assert fake_reporting.query_metric_set.call_count == 6
    assert server.list_vitals_anomalies(PKG)["totalAnomalies"] == 0
    assert server.list_reporting_apps()["apps"] == []
    assert server.get_release_filter_options(PKG) == {"tracks": []}


async def test_new_vitals_tools_run_through_mcp_in_read_only_mode(monkeypatch, fake_reporting):
    # Through the MCP protocol (not direct function calls), with READ_ONLY on:
    # every new vitals tool still answers, while a write tool is refused.
    monkeypatch.setattr(server, "READ_ONLY", True)
    fake_reporting.list_anomalies.return_value = {"anomalies": [], "truncated": False}
    fake_reporting.search_apps.return_value = {"apps": [], "truncated": False}
    fake_reporting.fetch_release_filter_options.return_value = {"tracks": []}
    calls = {
        "query_vitals": {"package_name": PKG, "metric_set": "crashrate"},
        "get_slow_start_rate": {"package_name": PKG},
        "get_slow_rendering_rate": {"package_name": PKG},
        "get_lmk_rate": {"package_name": PKG},
        "get_error_counts": {"package_name": PKG},
        "get_memory_usage": {"package_name": PKG},
        "list_vitals_anomalies": {"package_name": PKG},
        "list_reporting_apps": {},
        "get_release_filter_options": {"package_name": PKG},
    }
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
    assert fake_reporting.query_metric_set.call_count == 6


async def test_new_vitals_tools_are_annotated_read_only():
    tools = {t.name: t for t in await server.mcp.list_tools()}
    for name in (
        "query_vitals",
        "get_slow_start_rate",
        "get_slow_rendering_rate",
        "get_lmk_rate",
        "get_error_counts",
        "get_memory_usage",
        "list_vitals_anomalies",
        "list_reporting_apps",
        "get_release_filter_options",
    ):
        assert tools[name].annotations.readOnlyHint is True, name
