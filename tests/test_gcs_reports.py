"""Tests for the Play bulk-report tools (Cloud Storage bucket, read-only).

Column names and object paths in the fixtures are the ones listed on the Play
Console Help page "Download and export monthly reports" (answer 6135870).
"""

from __future__ import annotations

import importlib
import io
import json
import zipfile
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import googleapiclient
import pytest
from fastmcp import Client
from googleapiclient.errors import HttpError

import play_store_mcp.server as server

GCS = "play_store_mcp.gcs_reports_client"
REPORTS = "play_store_mcp.reports"


class _Module:
    """Imports a module on first attribute access, so a missing module fails
    each test that uses it instead of the file's collection."""

    def __init__(self, name: str) -> None:
        self._name = name

    def __getattr__(self, attr: str) -> Any:
        return getattr(importlib.import_module(self._name), attr)


gcs: Any = _Module(GCS)
reports: Any = _Module(REPORTS)

PKG = "com.example.app"
BUCKET = "pubsite_prod_rev_01234567890987654321"

INSTALLS_HEADER = (
    "Date,Package Name,Country,Current Device Installs,Installs on active devices,"
    "Daily Device Installs,Daily Device Uninstalls,Daily Device Upgrades,"
    "Current User Installs,Total User Installs,Daily User Installs,Daily User Uninstalls"
)
INSTALLS_CSV = "\n".join(
    [
        INSTALLS_HEADER,
        f"2026-07-01,{PKG},VN,100,90,10,1,2,80,500,8,1",
        f"2026-07-01,{PKG},US,50,45,5,0,1,40,300,4,0",
        f"2026-07-02,{PKG},VN,110,95,12,2,3,85,510,9,1",
        f"2026-07-02,{PKG},US,52,46,3,1,0,41,302,2,1",
    ]
)
STORE_TRAFFIC_CSV = "\n".join(
    [
        "Date,Package name,Traffic source,Search term,UTM source,UTM campaign,"
        "Store listing acquisitions,Store listing visitors,Store listing conversion rate",
        f"2026-07-01,{PKG},Google Play search,pdf reader,,,30,100,30%",
        f"2026-07-01,{PKG},Google Play search,office,,,5,50,10%",
        f"2026-07-02,{PKG},Google Play search,pdf reader,,,20,80,25%",
        f"2026-07-02,{PKG},Third-party referrals,,ads,summer,7,9,77.8%",
    ]
)
EARNINGS_HEADER = (
    "Description,Transaction Date,Transaction Time,Tax Type,Transaction Type,Refund Type,"
    "Product Title,Package ID,Product Type,SKU ID,Hardware,Buyer Country,Buyer State,"
    "Buyer Postcode,Buyer Currency,Amount (Buyer Currency),Currency Conversion Rate,"
    "Merchant Currency,Amount (Merchant Currency),Base Plan or Purchase Option ID,Offer ID,"
    "Group ID,First USD 1M Eligible,Service Fee %,Fee Description,Promotion ID,Sales Channel"
)


def _earn(pkg: str, ttype: str, cur: str, amount: str) -> str:
    return (
        f'GPA.1234-1234-1234-12345,"Jul 1, 2026",1:00:00 AM PDT,,{ttype},,Pro,{pkg},inapp,'
        f"pro,phone,VN,,700000,VND,1000,1,{cur},{amount},,,,,15%,,,"
    )


EARNINGS_CSV = "\n".join(
    [
        EARNINGS_HEADER,
        _earn(PKG, "Charge", "USD", "4.99"),
        _earn(PKG, "Google fee", "USD", "-0.75"),
        _earn(PKG, "Charge", "EUR", "3.00"),
        _earn(f"{PKG}.pro", "Charge", "USD", "100.00"),
    ]
)
SALES_HEADER = (
    "Order Number,Order Charged Date,Order Charged Timestamp,Financial Status,Device Model,"
    "Product Title,Package ID,Product Type,SKU ID,Currency of Sale,Item Price,Taxes Collected,"
    "Charged Amount,City of Buyer,State of Buyer,Postcode of Buyer,Country of Buyer"
)
SALES_CSV = "\n".join(
    [
        SALES_HEADER,
        f"GPA.1,2026-07-01,1,Charged,pixel,Pro,{PKG},inapp,pro,VND,25000,0,25000,Hanoi,,100000,VN",
        f"GPA.2,2026-07-02,2,Refund,pixel,Pro,{PKG},inapp,pro,USD,1.99,0,1.99,Austin,TX,73301,US",
    ]
)
REVIEWS_CSV = "\n".join(
    [
        "Package Name,App Version Code,App Version Name,Reviewer Language,Device,"
        "Review Submit Date and Time,Review Submit Millis Since Epoch,"
        "Review Last Update Date and Time,Review Last Update Millis Since Epoch,Star Rating,"
        "Review Title,Review Text,Developer Reply Date and Time,"
        "Developer Reply Millis Since Epoch,Developer Reply Text,Review Link",
        f"{PKG},10,1.0,en,pixel,2026-07-01T10:00:00Z,1,,,5,,great,,,,https://x/1",
        f"{PKG},10,1.0,vi,pixel,2026-07-03T10:00:00Z,1,,,1,,crash,2026-07-04T00:00:00Z,1,sorry,",
        f"{PKG},10,1.0,en,pixel,2026-07-02T10:00:00Z,1,,,4,,,,,,",
    ]
)


def _utf16(text: str) -> bytes:
    return text.encode("utf-16")  # with BOM, as Play writes them


def _zip(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _http_error(status: int, reason: str = "nope") -> HttpError:
    resp = MagicMock()
    resp.status = status
    resp.reason = reason
    err = HttpError(resp, b"{}")
    err.reason = reason
    return err


# ---------------------------------------------------------------------------
# Fake Cloud Storage service
# ---------------------------------------------------------------------------


class _Req:
    def __init__(self, result: Any) -> None:
        self._result = result
        self.method = "GET"

    def execute(self) -> Any:
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


class FakeObjects:
    """objects() resource: list pages and media bodies keyed by object name."""

    def __init__(self, objects: dict[str, bytes], *, page_size: int = 1000) -> None:
        self.objects = objects
        self.page_size = page_size
        self.list_calls: list[dict[str, Any]] = []
        self.media_calls: list[dict[str, Any]] = []
        self.list_error: Exception | None = None
        self.get_error: Exception | None = None
        self.media_errors: list[Exception] = []
        self.get_calls: list[dict[str, Any]] = []
        self.sizes: dict[str, str] = {}

    def list(self, **kw: Any) -> _Req:
        self.list_calls.append(kw)
        if self.list_error is not None:
            return _Req(self.list_error)
        names = sorted(n for n in self.objects if n.startswith(kw["prefix"]))
        if kw.get("matchGlob"):
            import fnmatch

            names = [n for n in names if fnmatch.fnmatchcase(n, kw["matchGlob"])]
        start = int(kw.get("pageToken") or 0)
        size = min(self.page_size, kw["maxResults"])
        page = names[start : start + size]
        body: dict[str, Any] = {
            "items": [
                {
                    "name": n,
                    "size": self.sizes.get(n, str(len(self.objects[n]))),
                    "updated": "2026-08-03T00:00:00Z",
                    "generation": "17",
                }
                for n in page
            ]
        }
        if start + size < len(names):
            body["nextPageToken"] = str(start + size)
        return _Req(body)

    def get(self, **kw: Any) -> _Req:
        self.get_calls.append(kw)
        body = self.objects.get(kw["object"], b"")
        meta = {
            "name": kw["object"],
            "size": self.sizes.get(kw["object"], str(len(body))),
            "generation": "18",
        }
        return _Req(self.get_error or meta)

    def get_media(self, **kw: Any) -> _Req:
        self.media_calls.append(kw)
        if self.media_errors:
            return _Req(self.media_errors.pop(0))
        return _Req(self.objects[kw["object"]])


def _client(objects: dict[str, bytes], **kw: Any) -> tuple[gcs.GcsReportsClient, FakeObjects]:
    fake = FakeObjects(objects, **kw)
    service = MagicMock()
    service.objects.return_value = fake
    client = gcs.GcsReportsClient(credentials_json={"type": "service_account"})
    client._service = service
    return client, fake


@pytest.fixture(autouse=True)
def _no_bucket_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PLAY_STORE_GCS_BUCKET", raising=False)
    try:
        module = importlib.import_module(GCS)
    except ImportError:
        return  # each test then fails on its own use of the module
    monkeypatch.setattr(module, "today_utc", lambda: date(2026, 12, 7))


# ---------------------------------------------------------------------------
# Layout: bucket, month, object names
# ---------------------------------------------------------------------------


def test_bucket_accepts_copied_uri_and_rejects_other_buckets():
    assert reports.normalize_bucket(f"gs://{BUCKET}/") == BUCKET
    assert reports.normalize_bucket("pubsite_prod_0123456789") == "pubsite_prod_0123456789"
    for bad in ("my-bucket", "pubsite_prod_rev_abc", "pubsite_prod_rev_1/../x", "gs://"):
        with pytest.raises(reports.ReportError):
            reports.normalize_bucket(bad)
    with pytest.raises(reports.ReportError, match="PLAY_STORE_GCS_BUCKET"):
        reports.normalize_bucket(None)


@pytest.mark.parametrize("month", ["2026-07", "202607", " 2026-07 "])
def test_month_forms(month: str):
    assert reports.normalize_month(month) == "202607"


@pytest.mark.parametrize(
    "month", ["2026-13", "2026-00", "26-07", "July", "2026-7", "1999-01", "9999-12"]
)
def test_bad_months_rejected(month: str):
    with pytest.raises(reports.ReportError):
        reports.normalize_month(month)


def test_object_names_parse_from_the_documented_patterns():
    parse = reports.parse_object_name
    assert parse(f"stats/installs/installs_{PKG}_202607_country.csv") == {
        "kind": "installs",
        "month": "202607",
        "dimension": "country",
    }
    assert parse(f"financial-stats/subscriptions/subscriptions_{PKG}_gold_202607_country.csv") == {
        "kind": "subscriptions",
        "month": "202607",
        "dimension": "country",
        "product_id": "gold",
    }
    assert parse(f"reviews/reviews_{PKG}_202607.csv") == {"kind": "reviews", "month": "202607"}
    assert parse("earnings/earnings_202607.zip") == {"kind": "earnings", "month": "202607"}
    assert parse("sales/salesreport_202607.zip") == {"kind": "sales", "month": "202607"}
    # store_performance_ is its own family; nothing invents total_store_performance_.
    assert (
        parse(f"stats/store_performance/total_store_performance_{PKG}_202607_country.csv") is None
    )
    assert parse("stats/installs/notes.txt") is None


def test_package_name_never_matches_a_longer_package():
    pattern = reports.FAMILIES["installs"].name_pattern(PKG)
    assert pattern.fullmatch(f"stats/installs/installs_{PKG}_202607_country.csv")
    assert not pattern.fullmatch(f"stats/installs/installs_{PKG}_pro_202607_country.csv")
    assert not pattern.fullmatch(f"stats/installs/installs_{PKG}x_202607_country.csv")


def test_only_known_report_directories_are_readable():
    assert reports.is_known_object(f"stats/installs/installs_{PKG}_202607_country.csv")
    for bad in ("", "/stats/x.csv", "secrets/key.json", "stats/../secrets.csv", "x\x00y"):
        assert not reports.is_known_object(bad)


def test_expected_availability_follows_the_help_page():
    today = date(2026, 8, 3)
    assert reports.expected_availability("earnings", "202607", today)["status"] == (
        "not_published_yet"
    )
    assert reports.expected_availability("earnings", "202607", date(2026, 8, 5))["status"] == (
        "should_exist"
    )
    filling = reports.expected_availability("installs", "202607", today)
    assert filling["status"] == "filling_in"
    assert filling["complete_after"] == "2026-08-07"
    assert reports.expected_availability("installs", "202607", date(2026, 8, 8))["status"] == (
        "should_be_complete"
    )
    assert reports.expected_availability("installs", "202609", today)["status"] == "future"


# ---------------------------------------------------------------------------
# Decoding and zip handling
# ---------------------------------------------------------------------------


def test_decodes_utf16_with_and_without_bom_and_utf8():
    text = "Date,Country\n2026-07-01,Việt Nam\n"
    assert reports.decode_report_bytes(text.encode("utf-16")) == text
    assert reports.decode_report_bytes(text.encode("utf-16-le")) == text
    assert reports.decode_report_bytes(text.encode("utf-16-be")) == text
    assert reports.decode_report_bytes(b"\xef\xbb\xbf" + text.encode()) == text
    assert reports.decode_report_bytes(text.encode()) == text
    with pytest.raises(reports.ReportError):
        reports.decode_report_bytes(b"\xff\xfe\x00\xd8")  # lone surrogate
    with pytest.raises(reports.ReportError):
        reports.decode_report_bytes(b"caf\xe9")


def test_zip_csv_members_are_extracted():
    data = _zip({"earnings_202607.csv": b"a,b\n1,2\n", "readme.txt": b"x"})
    assert reports.extract_csv_from_zip(data) == [("earnings_202607.csv", b"a,b\n1,2\n")]


def test_zip_limits(monkeypatch: pytest.MonkeyPatch):
    with pytest.raises(reports.ReportError, match="valid zip"):
        reports.extract_csv_from_zip(b"not a zip")
    with pytest.raises(reports.ReportError, match=r"no \.csv"):
        reports.extract_csv_from_zip(_zip({"a.txt": b"x"}))
    monkeypatch.setattr(f"{REPORTS}.MAX_ZIP_MEMBERS", 2)
    with pytest.raises(reports.ReportError, match="members"):
        reports.extract_csv_from_zip(_zip({f"{i}.csv": b"x" for i in range(3)}))
    monkeypatch.setattr(f"{REPORTS}.MAX_DECOMPRESSED_BYTES", 1000)
    with pytest.raises(reports.ReportError, match="expands past"):
        reports.extract_csv_from_zip(_zip({"big.csv": b"0" * 5000}))
    # The budget is shared across members.
    with pytest.raises(reports.ReportError, match="expands past"):
        reports.extract_csv_from_zip(_zip({"a.csv": b"0" * 600, "b.csv": b"0" * 600}))


# ---------------------------------------------------------------------------
# Stats summaries
# ---------------------------------------------------------------------------


def test_installs_summary_is_header_driven():
    text = reports.decode_report_bytes(_utf16(INSTALLS_CSV))
    out = reports.summarize_stats(text, source="installs", max_rows=2)
    assert out["columns"][:3] == ["date", "package_name", "country"]
    assert "country" not in out["numeric_columns"]
    assert "package_name" not in out["numeric_columns"]
    agg = out["aggregates"]
    assert agg["daily_device_installs"]["sum"] == 30
    # Snapshots: the last day's total over every country, not one row.
    assert agg["current_device_installs"]["last_day"] == "2026-07-02"
    assert agg["current_device_installs"]["last_day_total"] == 162
    assert agg["current_device_installs"]["first_day_total"] == 150
    assert agg["installs_on_active_devices"]["max"] == 95
    assert out["date_range"] == ["2026-07-01", "2026-07-02"]
    assert out["row_count"] == 4
    assert len(out["rows"]) == 2
    assert out["rows_truncated"] is True


def test_group_by_search_term_on_store_performance():
    out = reports.summarize_stats(STORE_TRAFFIC_CSV, source="sp", group_by="Search term")
    groups = {g["search_term"]: g for g in out["groups"]}
    assert groups["pdf reader"]["store_listing_acquisitions"] == {"sum": 50, "mean": 25, "rows": 2}
    assert groups["pdf reader"]["store_listing_visitors"]["sum"] == 180
    # A rate is averaged per group, never summed into 55%.
    assert groups["pdf reader"]["store_listing_conversion_rate"]["mean"] == 27.5
    assert groups["(blank)"]["store_listing_acquisitions"]["sum"] == 7
    assert out["groups"][0]["search_term"] == "pdf reader"
    assert out["aggregates"]["store_listing_conversion_rate"]["max"] == 77.8
    assert out["group_count"] == 3


def test_group_by_unknown_column_lists_headers():
    with pytest.raises(reports.ReportError, match="Available headers: date"):
        reports.summarize_stats(INSTALLS_CSV, source="installs", group_by="Carrier")


def test_empty_and_malformed_csv():
    assert reports.summarize_stats("", source="x")["row_count"] == 0
    out = reports.summarize_stats("Date,N\n2026-07-01,1e999\n2026-07-02,inf\n", source="x")
    assert out["numeric_columns"] == []  # non-finite values are not numbers


# ---------------------------------------------------------------------------
# Financial and reviews summaries
# ---------------------------------------------------------------------------


def test_earnings_totals_stay_per_currency_and_filter_exact_package():
    out = reports.summarize_financial("earnings", [("e.csv", EARNINGS_CSV)], package_name=PKG)
    assert out["totals_by_currency"] == {"EUR": 3.0, "USD": 4.24}
    assert out["by_transaction_type"]["USD"] == {"Charge": 4.99, "Google fee": -0.75}
    assert out["rows_counted"] == 3  # the com.example.app.pro row is another app
    assert "by_package" not in out


def test_earnings_account_wide_breaks_down_by_package_without_buyer_data():
    out = reports.summarize_financial("earnings", [("e.csv", EARNINGS_CSV)], package_name=None)
    assert out["by_package"][f"{PKG}.pro"] == {"USD": 100.0}
    assert out["totals_by_currency"]["USD"] == 104.24
    dumped = json.dumps(out)
    for private in ("700000", "GPA.1234", "VN"):
        assert private not in dumped


def test_sales_use_charged_amount_in_currency_of_sale():
    out = reports.summarize_financial("sales", [("s.csv", SALES_CSV)], package_name=PKG)
    assert out["totals_by_currency"] == {"USD": 1.99, "VND": 25000.0}
    assert out["by_financial_status"]["USD"] == {"Refund": 1.99}
    assert "Hanoi" not in json.dumps(out)


def test_financial_missing_column_lists_available_headers():
    with pytest.raises(reports.ReportError, match=r"Amount \(Merchant Currency\).*Available"):
        reports.summarize_financial(
            "earnings", [("e.csv", "Description,Package ID\nx,y\n")], package_name=None
        )


def test_reviews_summary():
    out = reports.summarize_reviews(REVIEWS_CSV, source="r", min_rating=4, max_rows=1)
    assert out["review_count"] == 3
    assert out["rating_distribution"] == {"1": 1, "4": 1, "5": 1}
    assert out["average_rating"] == round(10 / 3, 4)
    assert out["with_text"] == 2
    assert out["with_developer_reply"] == 1
    assert out["matched"] == 2
    assert out["reviews_truncated"] is True
    assert out["reviews"][0]["review_submit_date_and_time"] == "2026-07-02T10:00:00Z"


# ---------------------------------------------------------------------------
# Client: listing, downloads, errors
# ---------------------------------------------------------------------------


def test_client_uses_storage_v1_with_read_only_scope_only():
    client = gcs.GcsReportsClient(credentials_json={"type": "service_account"})
    with (
        patch(f"{GCS}.load_service_account_credentials", return_value="creds") as load,
        patch(f"{GCS}.build", return_value="svc") as build,
    ):
        assert client._get_service() == "svc"
    assert load.call_args.kwargs["scopes"] == [
        "https://www.googleapis.com/auth/devstorage.read_only"
    ]
    assert build.call_args.args == ("storage", "v1")


def test_resolve_bucket_from_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(gcs.BUCKET_ENV, f"gs://{BUCKET}")
    client = gcs.GcsReportsClient(credentials_json={"type": "service_account"})
    assert client.resolve_bucket(None) == BUCKET
    assert client.resolve_bucket("pubsite_prod_rev_9") == "pubsite_prod_rev_9"
    with pytest.raises(gcs.GcsReportsError):
        client.resolve_bucket("other-bucket")


def test_per_request_credentials_never_use_the_operator_bucket(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(gcs.BUCKET_ENV, BUCKET)
    tenant = {"type": "service_account", "client_email": "tenant@x"}
    with patch(
        "play_store_mcp.server.get_http_headers",
        return_value={"x-google-credentials": json.dumps(tenant)},
    ):
        client = server.get_gcs_reports_client_from_context()
    with pytest.raises(gcs.GcsReportsError, match="Pass bucket=") as err:
        client.resolve_bucket(None)
    assert BUCKET not in str(err.value)
    assert client.resolve_bucket("pubsite_prod_rev_9") == "pubsite_prod_rev_9"
    assert BUCKET not in json.dumps(client.check_access(None))


def test_list_objects_paginates_and_caps():
    objects = {f"stats/installs/installs_{PKG}_2026{m:02d}_country.csv": b"x" for m in range(1, 13)}
    client, fake = _client(objects, page_size=5)
    items, truncated = client.list_objects(BUCKET, prefix="stats/", max_results=100)
    assert len(items) == 12
    assert truncated is False
    assert [c.get("pageToken") for c in fake.list_calls] == [None, "5", "10"]
    assert all(c["fields"] == gcs._LIST_FIELDS for c in fake.list_calls)
    items, truncated = client.list_objects(BUCKET, prefix="stats/", max_results=7)
    assert len(items) == 7
    assert truncated is True


def test_list_objects_stops_on_a_repeated_token():
    client, fake = _client({})
    fake.list = MagicMock(
        return_value=_Req({"items": [{"name": "stats/a.csv"}], "nextPageToken": "same"})
    )
    items, truncated = client.list_objects(BUCKET, prefix="stats/", max_results=100)
    assert fake.list.call_count == 2
    # The same object on a repeated page is not counted twice, and the
    # listing is reported as possibly incomplete.
    assert len(items) == 1
    assert truncated is True


def test_find_objects_uses_month_prefix_and_rejects_longer_packages():
    objects = {
        f"stats/installs/installs_{PKG}_202607_country.csv": b"x",
        f"stats/installs/installs_{PKG}_202607_device.csv": b"x",
        f"stats/installs/installs_{PKG}_202606_country.csv": b"x",
        f"stats/installs/installs_{PKG}_pro_202607_country.csv": b"x",
    }
    client, fake = _client(objects)
    found, _ = client.find_report_objects(BUCKET, "installs", "2026-07", PKG)
    assert sorted(i["dimension"] for i in found) == ["country", "device"]
    assert fake.list_calls[0]["prefix"] == f"stats/installs/installs_{PKG}_202607_"


def test_find_subscriptions_uses_match_glob_for_product_ids():
    objects = {
        f"financial-stats/subscriptions/subscriptions_{PKG}_gold_202607_country.csv": b"x",
        f"financial-stats/subscriptions/subscriptions_{PKG}_gold_202606_country.csv": b"x",
    }
    client, fake = _client(objects)
    found, _ = client.find_report_objects(BUCKET, "subscriptions", "2026-07", PKG)
    assert [i["product_id"] for i in found] == ["gold"]
    assert fake.list_calls[0]["matchGlob"] == (
        f"financial-stats/subscriptions/subscriptions_{PKG}_*_202607_*.csv"
    )


def test_find_requires_package_for_per_app_reports_and_validates_inputs():
    client, _ = _client({})
    with pytest.raises(gcs.GcsReportsError, match="package_name"):
        client.find_report_objects(BUCKET, "installs", "2026-07", None)
    with pytest.raises(gcs.GcsReportsError, match="Unknown report kind"):
        client.find_report_objects(BUCKET, "payouts", "2026-07", PKG)
    with pytest.raises(gcs.GcsReportsError, match="Invalid month"):
        client.find_report_objects(BUCKET, "installs", "July", PKG)
    with pytest.raises(gcs.PlayStoreClientError, match="Invalid package name"):
        client.find_report_objects(BUCKET, "installs", "2026-07", "../x")


def test_download_checks_size_prefix_and_body(monkeypatch: pytest.MonkeyPatch):
    name = f"reviews/reviews_{PKG}_202607.csv"
    client, fake = _client({name: b"abc"})
    assert client.download(BUCKET, {"name": name, "size": "3", "generation": "17"}) == b"abc"
    assert fake.media_calls[-1] == {"bucket": BUCKET, "object": name, "generation": "17"}
    monkeypatch.setattr(f"{GCS}.MAX_DOWNLOAD_BYTES", 2)
    for size in ("3", None, "lots"):
        with pytest.raises(gcs.GcsReportsError, match="refusing"):
            client.download(BUCKET, {"name": name, "size": size})
    # A body longer than the listed size is still refused.
    with pytest.raises(gcs.GcsReportsError, match="exceeded"):
        client.download(BUCKET, {"name": name, "size": "1"})
    with pytest.raises(gcs.GcsReportsError, match="not a Play report object"):
        client.download(BUCKET, {"name": "other/key.json", "size": "1"})
    fake.objects["reviews/x.csv"] = {"not": "bytes"}
    with pytest.raises(gcs.GcsReportsError, match="Unexpected download body"):
        client.download(BUCKET, {"name": "reviews/x.csv", "size": "1"})


@pytest.mark.parametrize(
    ("status", "needle"),
    [
        (403, "View app information"),
        (404, "Copy Cloud Storage URI"),
        (401, "Authentication failed"),
        (400, "HTTP 400"),
    ],
)
def test_http_errors_become_actionable_messages(status: int, needle: str):
    client, fake = _client({})
    fake.list_error = _http_error(status)
    with pytest.raises(gcs.GcsReportsError, match=needle):
        client.list_objects(BUCKET, prefix="stats/", max_results=1)


def test_transport_errors_become_clean_errors():
    client, fake = _client({})
    fake.list_error = OSError("connection reset")
    with pytest.raises(gcs.GcsReportsError, match="OSError: connection reset"):
        client.list_objects(BUCKET, prefix="stats/", max_results=1)


def test_check_access_never_raises():
    client, fake = _client({})
    assert client.check_access(None)["ok"] is False
    fake.list_error = _http_error(403)
    out = client.check_access(BUCKET)
    assert out["ok"] is False
    assert "Global" in out["hint"]
    assert all("error" in d for d in out["directories"].values())
    fake.list_error = None
    obj = f"stats/installs/installs_{PKG}_202607_country.csv"
    fake.objects[obj] = b"x"
    out = client.check_access(BUCKET)
    assert out["ok"] is True
    assert out["directories"]["stats/"] == {"listable": True, "has_objects": True, "readable": True}
    assert out["directories"]["earnings/"] == {"listable": True, "has_objects": False}
    assert fake.get_calls == [{"bucket": BUCKET, "object": obj, "fields": "name"}]


def test_check_access_reports_list_without_read_permission():
    client, fake = _client({f"stats/installs/installs_{PKG}_202607_country.csv": b"x"})
    fake.get_error = _http_error(403)
    out = client.check_access(BUCKET)
    assert out["directories"]["stats/"]["readable"] is False
    assert "View app information" in out["directories"]["stats/"]["error"]
    # Other directories list fine but are empty: that proves nothing.
    assert out["ok"] is False
    assert "Global" in out["hint"]


def test_check_access_on_an_empty_bucket_is_not_ok_but_says_why():
    client, _ = _client({})
    out = client.check_access(BUCKET)
    assert out["ok"] is False
    assert "no report files yet" in out["note"]
    assert "hint" not in out


# ---------------------------------------------------------------------------
# Client: end-to-end reports over the fake bucket
# ---------------------------------------------------------------------------


def test_stats_report_needs_a_dimension_when_several_exist():
    objects = {
        f"stats/installs/installs_{PKG}_202607_country.csv": _utf16(INSTALLS_CSV),
        f"stats/installs/installs_{PKG}_202607_device.csv": _utf16(INSTALLS_CSV),
    }
    client, _ = _client(objects)
    out = client.stats_report(BUCKET, "installs", PKG, "2026-07")
    assert out["available_dimensions"] == ["country", "device"]
    assert "error" in out
    out = client.stats_report(
        BUCKET, "installs", PKG, "2026-07", dimension="country", group_by="country"
    )
    assert out["objects"][0]["aggregates"]["daily_device_installs"]["sum"] == 30
    assert {g["country"] for g in out["objects"][0]["groups"]} == {"VN", "US"}
    assert out["expected"]["status"] == "should_be_complete"


def test_stats_report_absent_month_is_not_zero():
    client, _ = _client({})
    out = client.stats_report(BUCKET, "installs", PKG, "2026-11")
    assert out["absent"] is True
    assert "aggregates" not in json.dumps(out)
    with pytest.raises(gcs.GcsReportsError, match="not a stats report"):
        client.stats_report(BUCKET, "earnings", PKG, "2026-07")


def test_stats_report_marks_discontinued_reports():
    client, _ = _client({})
    out = client.stats_report(BUCKET, "retained_installers", PKG, "2021-06")
    assert "August 2021" in out["discontinued"]


def test_review_history_reads_the_monthly_export():
    client, _ = _client({f"reviews/reviews_{PKG}_202607.csv": _utf16(REVIEWS_CSV)})
    out = client.review_history(BUCKET, PKG, "2026-07", max_rating=1)
    assert out["review_count"] == 3
    assert [r["star_rating"] for r in out["reviews"]] == ["1"]
    assert client.review_history(BUCKET, PKG, "2026-06")["absent"] is True


def test_financial_report_reads_zips_including_adjustment_files():
    objects = {
        "earnings/earnings_202607.zip": _zip({"earnings_202607.csv": _utf16(EARNINGS_CSV)}),
        "earnings/earnings_202607_adjustment.zip": _zip(
            {"adj.csv": _utf16("\n".join([EARNINGS_HEADER, _earn(PKG, "Adjustment", "USD", "-1")]))}
        ),
        "earnings/earnings_202606.zip": _zip({"x.csv": b"ignored"}),
    }
    client, _ = _client(objects)
    out = client.financial_report(BUCKET, "earnings", "2026-07", package_name=PKG)
    assert out["totals_by_currency"] == {"EUR": 3.0, "USD": 3.24}
    assert len(out["objects"]) == 2
    with pytest.raises(gcs.GcsReportsError, match="must be one of"):
        client.financial_report(BUCKET, "installs", "2026-07")


def test_financial_report_bad_archive_is_a_clean_error():
    client, _ = _client({"sales/salesreport_202607.zip": b"not a zip"})
    with pytest.raises(gcs.GcsReportsError, match="valid zip"):
        client.financial_report(BUCKET, "sales", "2026-07")


def test_freshness_marks_absent_reports_and_skips_discontinued_ones():
    objects = {f"stats/installs/installs_{PKG}_202607_country.csv": b"x"}
    client, _ = _client(objects)
    out = client.freshness(BUCKET, PKG, "2026-07")["reports"]
    assert out["installs"]["objects"] == 1
    assert out["installs"]["dimensions"] == ["country"]
    assert out["installs"]["last_updated"] == "2026-08-03T00:00:00Z"
    assert out["ratings"]["absent"] is True
    assert "retained_installers" not in out
    assert out["earnings"]["expected"]["status"] == "should_exist"


# ---------------------------------------------------------------------------
# Discovery: every storage method and parameter used exists
# ---------------------------------------------------------------------------


def test_storage_calls_match_the_bundled_discovery_document():
    path = (
        Path(googleapiclient.__file__).parent / "discovery_cache" / "documents" / "storage.v1.json"
    )
    doc = json.loads(path.read_text())
    methods = doc["resources"]["objects"]["methods"]
    sent_list = {"bucket", "prefix", "maxResults", "pageToken", "matchGlob"}
    assert sent_list <= set(methods["list"]["parameters"])
    assert "fields" in doc["parameters"]
    assert {"bucket", "object", "generation"} <= set(methods["get"]["parameters"])
    assert methods["get"]["supportsMediaDownload"] is True
    for name in ("list", "get"):
        assert methods[name]["httpMethod"] == "GET"
        assert gcs.STORAGE_SCOPES[0] in methods[name]["scopes"]
    listed = {"name", "size", "updated", "generation"}
    assert listed <= set(doc["schemas"]["Object"]["properties"])
    assert {"items", "nextPageToken"} <= set(doc["schemas"]["Objects"]["properties"])


# ---------------------------------------------------------------------------
# Server: read-only tools
# ---------------------------------------------------------------------------

REPORT_TOOLS = {
    "check_reports_access": {},
    "list_report_objects": {"kind": "installs", "month": "2026-07", "package_name": PKG},
    "get_report_freshness": {"package_name": PKG, "month": "2026-07"},
    "get_stats_report": {"kind": "installs", "package_name": PKG, "month": "2026-07"},
    "get_review_history": {"package_name": PKG, "month": "2026-07"},
    "get_financial_report": {"kind": "earnings", "month": "2026-07"},
}


async def test_report_tools_are_annotated_read_only():
    tools = {t.name: t for t in await server.mcp.list_tools()}
    for name in REPORT_TOOLS:
        assert tools[name].annotations.readOnlyHint is True, name


async def test_report_tools_answer_in_read_only_mode(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(server, "READ_ONLY", True)
    monkeypatch.setenv(gcs.BUCKET_ENV, BUCKET)
    objects = {
        f"stats/installs/installs_{PKG}_202607_country.csv": _utf16(INSTALLS_CSV),
        f"reviews/reviews_{PKG}_202607.csv": _utf16(REVIEWS_CSV),
        "earnings/earnings_202607.zip": _zip({"e.csv": _utf16(EARNINGS_CSV)}),
    }
    client, fake = _client(objects)
    with patch.object(server, "get_gcs_reports_client_from_context", return_value=client):
        async with Client(server.mcp) as mcp_client:
            for name, args in REPORT_TOOLS.items():
                result = await mcp_client.call_tool(name, args, raise_on_error=False)
                assert not result.is_error, (name, result.content)
                assert "read-only" not in json.dumps(result.structured_content), name
    assert fake.media_calls  # the tools really downloaded objects


async def test_stats_tool_clamps_max_rows():
    client = MagicMock()
    client.stats_report.return_value = {}
    with patch.object(server, "get_gcs_reports_client_from_context", return_value=client):
        async with Client(server.mcp) as mcp_client:
            await mcp_client.call_tool(
                "get_stats_report",
                {"kind": "installs", "package_name": PKG, "month": "2026-07", "max_rows": 10**9},
            )
    assert client.stats_report.call_args.kwargs["max_rows"] == 1000


def test_review_tool_docs_state_the_reviews_api_limits():
    doc = server.get_review_history.__doc__ or ""
    for needle in ("last 7 days", "with text", "200 GET"):
        assert needle in doc


def test_list_objects_bounds_empty_pages_that_keep_a_token():
    # A matchGlob listing can return pages with no items but a fresh token.
    client, fake = _client({})
    counter = iter(range(10_000))
    fake.list = MagicMock(side_effect=lambda **_: _Req({"nextPageToken": str(next(counter))}))
    items, truncated = client.list_objects(BUCKET, prefix="stats/", max_results=10)
    assert items == []
    assert truncated is True
    assert fake.list.call_count == gcs._MAX_PAGES


# ---------------------------------------------------------------------------
# Verify round 1 findings
# ---------------------------------------------------------------------------

SUBS_HEADER = (
    "Date,Package Name,Product ID,Country,New Subscriptions,Canceled Subscriptions,"
    "Active Subscriptions,Base Plan ID,Offer ID"
)


def _subs(pkg: str, product: str) -> bytes:
    return _utf16(f"{SUBS_HEADER}\n2026-07-01,{pkg},{product},VN,3,1,20,monthly,\n")


def test_subscriptions_of_a_sibling_package_are_not_read_as_ours():
    # com.example.app_pro's product "gold" has the same name shape as
    # com.example.app's product "pro_gold"; only the file's Package Name column
    # tells them apart.
    sibling = f"financial-stats/subscriptions/subscriptions_{PKG}_pro_gold_202607_country.csv"
    ours = f"financial-stats/subscriptions/subscriptions_{PKG}_silver_202607_country.csv"
    client, _ = _client({sibling: _subs(f"{PKG}_pro", "gold"), ours: _subs(PKG, "silver")})
    found, _ = client.find_report_objects(BUCKET, "subscriptions", "2026-07", PKG)
    flags = {i["product_id"]: i.get("package_ambiguous", False) for i in found}
    assert flags == {"pro_gold": True, "silver": False}
    out = client.stats_report(BUCKET, "subscriptions", PKG, "2026-07")
    assert [o["object"] for o in out["objects"]] == [ours]
    assert out["skipped_objects"] == [
        {"object": sibling, "reason": "rows belong to another package"}
    ]
    assert out["objects"][0]["aggregates"]["active_subscriptions"]["sum"] == 20


def test_rows_of_another_package_are_excluded_and_counted():
    text = INSTALLS_CSV + f"\n2026-07-02,{PKG}.other,VN,999,9,9,9,9,9,9,9,9"
    out = reports.summarize_stats(text, source="x", package_name=PKG)
    assert out["rows_other_package"] == 1
    assert out["aggregates"]["daily_device_installs"]["sum"] == 30


def test_placeholder_cells_do_not_drop_a_numeric_column():
    out = reports.summarize_stats(
        "Date,N,Rate\n2026-07-01,5,10%\n2026-07-02,-,N/A\n2026-07-03,7,NA\n", source="x"
    )
    assert out["numeric_columns"] == ["n", "rate"]
    assert out["aggregates"]["n"]["sum"] == 12
    assert out["aggregates"]["rate"]["values"] == 1


def test_stats_report_flags_objects_over_the_per_call_cap(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(f"{GCS}.MAX_OBJECTS_PER_REPORT", 2)
    objects = {
        f"financial-stats/subscriptions/subscriptions_{PKG}_p{i}_202607_country.csv": _subs(
            PKG, f"p{i}"
        )
        for i in range(3)
    }
    client, fake = _client(objects)
    out = client.stats_report(BUCKET, "subscriptions", PKG, "2026-07")
    assert out["objects_truncated"] is True
    assert len(out["objects"]) == 2
    assert len(fake.media_calls) == 2


def test_one_call_has_a_total_byte_budget(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(f"{GCS}.MAX_TOTAL_BYTES", 300)
    body = _utf16(INSTALLS_CSV[:100])  # ~200 bytes each
    objects = {
        f"stats/installs/installs_{PKG}_202607_country.csv": body,
        f"stats/installs/installs_{PKG}_202607_device.csv": body,
    }
    client, _ = _client(objects)
    found, _ = client.find_report_objects(BUCKET, "installs", "2026-07", PKG)
    with pytest.raises(gcs.GcsReportsError, match="budget for one call"):
        list(client._iter_texts(BUCKET, found, archive=False))


def test_zip_budget_is_shared_with_the_download(monkeypatch: pytest.MonkeyPatch):
    data = _zip({"e.csv": b"0" * 4000})
    monkeypatch.setattr(f"{GCS}.MAX_TOTAL_BYTES", len(data) + 1000)
    client, _ = _client({"earnings/earnings_202607.zip": data})
    found, _ = client.find_report_objects(BUCKET, "earnings", "2026-07", None)
    with pytest.raises(gcs.GcsReportsError, match="expands past"):
        list(client._iter_texts(BUCKET, found, archive=True))


def test_financial_report_refuses_a_partial_set_of_files(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(f"{GCS}.MAX_OBJECTS_PER_REPORT", 1)
    objects = {
        "earnings/earnings_202607.zip": _zip({"a.csv": _utf16(EARNINGS_CSV)}),
        "earnings/earnings_202607_adj.zip": _zip({"b.csv": _utf16(EARNINGS_CSV)}),
    }
    client, fake = _client(objects)
    with pytest.raises(gcs.GcsReportsError, match="partial set"):
        client.financial_report(BUCKET, "earnings", "2026-07")
    assert fake.media_calls == []


def test_rows_without_amount_count_only_the_requested_package():
    text = "\n".join([EARNINGS_CSV, _earn(f"{PKG}.pro", "Charge", "USD", "")])
    out = reports.summarize_financial("earnings", [("e.csv", text)], package_name=PKG)
    assert out["rows_without_amount"] == 0
    out = reports.summarize_financial("earnings", [("e.csv", text)], package_name=f"{PKG}.pro")
    assert out["rows_without_amount"] == 1


def test_replaced_generation_is_read_again_without_the_pin():
    name = f"reviews/reviews_{PKG}_202607.csv"
    client, fake = _client({name: b"new"})
    fake.media_errors = [_http_error(404)]
    assert client.download(BUCKET, {"name": name, "size": "3", "generation": "17"}) == b"new"
    assert [c.get("generation") for c in fake.media_calls] == ["17", "18"]
    assert fake.get_calls[-1]["fields"] == "size,generation"


def test_replacement_file_is_size_checked_before_it_is_read(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(f"{GCS}.MAX_DOWNLOAD_BYTES", 10)
    name = f"reviews/reviews_{PKG}_202607.csv"
    client, fake = _client({name: b"x" * 50})
    fake.media_errors = [_http_error(404)]
    with pytest.raises(gcs.GcsReportsError, match="refusing objects over 10 bytes"):
        client.download(BUCKET, {"name": name, "size": "3", "generation": "17"})
    assert len(fake.media_calls) == 1  # only the failed pinned read


def test_download_honours_the_remaining_call_budget():
    name = f"reviews/reviews_{PKG}_202607.csv"
    client, fake = _client({name: b"abcdef"})
    with pytest.raises(gcs.GcsReportsError, match="refusing objects over 4 bytes"):
        client.download(BUCKET, {"name": name, "size": "6"}, max_bytes=4)
    assert fake.media_calls == []


def test_object_read_404_does_not_blame_the_bucket_name():
    name = f"reviews/reviews_{PKG}_202607.csv"
    client, fake = _client({name: b"x"})
    fake.media_errors = [_http_error(404)]
    with pytest.raises(gcs.GcsReportsError, match="replaced or removed after it was listed"):
        client.download(BUCKET, {"name": name, "size": "1"})


async def test_report_tools_without_a_bucket_return_the_setup_message():
    client = gcs.GcsReportsClient(credentials_json={"type": "service_account"})
    with patch.object(server, "get_gcs_reports_client_from_context", return_value=client):
        async with Client(server.mcp) as mcp_client:
            for name, args in REPORT_TOOLS.items():
                result = await mcp_client.call_tool(name, args, raise_on_error=False)
                assert not result.is_error, (name, result.content)
                dumped = json.dumps(result.structured_content)
                assert "PLAY_STORE_GCS_BUCKET" in dumped, (name, dumped)


# ---------------------------------------------------------------------------
# Verify round 2 findings
# ---------------------------------------------------------------------------


def test_corrupt_zip_member_is_a_clean_error():
    data = bytearray(_zip({"e.csv": b"Date,N\n" + b"2026-07-01,1\n" * 2000}))
    start = 30 + len("e.csv")  # local header + name: the deflate stream follows
    data[start : start + 40] = b"\xff" * 40
    with pytest.raises(reports.ReportError, match=r"Could not read zip member|valid zip"):
        reports.extract_csv_from_zip(bytes(data))


def _endless_empty_pages(fake: FakeObjects) -> None:
    counter = iter(range(10_000))
    fake.list = MagicMock(side_effect=lambda **_: _Req({"nextPageToken": str(next(counter))}))


def test_incomplete_listing_is_not_reported_as_absent():
    client, fake = _client({})
    _endless_empty_pages(fake)
    out = client.stats_report(BUCKET, "installs", PKG, "2026-07")
    assert out["absent"] is None
    assert out["listing_incomplete"] is True
    reviews = client.review_history(BUCKET, PKG, "2026-07")
    assert reviews["listing_incomplete"] is True
    fresh = client.freshness(BUCKET, PKG, "2026-07")["reports"]
    assert all(e.get("absent") is None for e in fresh.values())
    money = client.financial_report(BUCKET, "earnings", "2026-07")
    assert money["listing_incomplete"] is True
    assert "totals_by_currency" not in money


def test_header_or_rotated_credentials_win_over_the_ambient_key_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    ambient = tmp_path / "ambient.json"
    ambient.write_text(json.dumps({"type": "service_account", "client_email": "ambient@x"}))
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(ambient))
    tenant = {"type": "service_account", "client_email": "tenant@x"}
    client = gcs.GcsReportsClient(credentials_json=tenant)
    with (
        patch(
            "play_store_mcp.credentials.service_account.Credentials.from_service_account_info"
        ) as from_info,
        patch(f"{GCS}.build"),
    ):
        client._get_service()
    assert from_info.call_args.args[0] == tenant


def test_report_tools_are_not_write_tools():
    from tests.test_read_only import WRITE_TOOLS

    writes = {t[0] if isinstance(t, tuple) else t for t in WRITE_TOOLS}
    assert writes.isdisjoint(REPORT_TOOLS)


# ---------------------------------------------------------------------------
# Verify round 3 findings
# ---------------------------------------------------------------------------


def test_freshness_does_not_count_sibling_package_subscriptions():
    sibling = f"financial-stats/subscriptions/subscriptions_{PKG}_pro_gold_202607_country.csv"
    client, _ = _client({sibling: b"x"})
    subs = client.freshness(BUCKET, PKG, "2026-07")["reports"]["subscriptions"]
    assert subs["objects"] == 0
    assert subs["ambiguous_objects"] == 1
    assert subs["last_updated"] is None
    assert subs["absent"] is None  # unknown, not "present" and not "absent"
    out = client.stats_report(BUCKET, "subscriptions", PKG, "2026-07")
    assert out["ambiguous_product_ids"] == ["pro_gold"]
    assert "available_product_ids" not in out


async def test_list_report_objects_explains_ambiguous_files(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(gcs.BUCKET_ENV, BUCKET)
    sibling = f"financial-stats/subscriptions/subscriptions_{PKG}_pro_gold_202607_country.csv"
    client, _ = _client({sibling: b"x"})
    with patch.object(server, "get_gcs_reports_client_from_context", return_value=client):
        async with Client(server.mcp) as mcp_client:
            result = await mcp_client.call_tool(
                "list_report_objects",
                {"kind": "subscriptions", "month": "2026-07", "package_name": PKG},
            )
    data = result.structured_content
    assert data["objects"][0]["package_ambiguous"] is True
    assert "sibling app" in data["note"]


def test_package_ranking_never_compares_currencies():
    rows = [_earn("com.small.vnd", "Charge", "VND", "25000")]
    rows += [_earn("com.big.usd", "Charge", "USD", "100")] * 3
    text = "\n".join([EARNINGS_HEADER, *rows])
    out = reports.summarize_financial(
        "earnings", [("e.csv", text)], package_name=None, max_groups=1
    )
    assert list(out["by_package"]) == ["com.big.usd"]  # more transactions, not a bigger number
    assert out["packages_truncated"] is True


def test_far_future_month_is_a_clean_input_error():
    client, _ = _client({})
    with pytest.raises(gcs.GcsReportsError, match="Invalid month"):
        client.stats_report(BUCKET, "installs", PKG, "9999-12")


class _RecordingHttp:
    """HttpMockSequence that also records each request URI."""

    def __init__(self, responses: list[tuple[dict[str, str], bytes | str]]) -> None:
        from googleapiclient.http import HttpMockSequence

        self.uris: list[str] = []
        self._seq = HttpMockSequence(responses)

    def request(self, uri: str, *args: Any, **kwargs: Any) -> Any:
        self.uris.append(uri)
        return self._seq.request(uri, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._seq, name)


def _real_storage_client(responses: list[tuple[dict[str, str], bytes | str]]):
    from googleapiclient.discovery import build

    http = _RecordingHttp(responses)
    service = build("storage", "v1", http=http, cache_discovery=False, static_discovery=True)
    client = gcs.GcsReportsClient(credentials_json={"type": "service_account"})
    client._service = service
    return client, http


def test_client_calls_are_valid_for_the_real_storage_v1_surface():
    # googleapiclient rejects any parameter the discovery document does not
    # define with TypeError, so running the client's own calls through the
    # real service checks every parameter it sends.
    name = f"financial-stats/subscriptions/subscriptions_{PKG}_gold_202607_country.csv"
    listing = {"items": [{"name": name, "size": "4", "generation": "17"}], "nextPageToken": "t"}
    client, http = _real_storage_client(
        [
            ({"status": "200"}, json.dumps(listing)),
            ({"status": "200"}, json.dumps({"items": []})),
            ({"status": "404"}, json.dumps({"error": {"code": 404}})),
            ({"status": "200"}, json.dumps({"size": "4", "generation": "18"})),
            ({"status": "200"}, b"body"),
            ({"status": "200"}, json.dumps({"items": [{"name": name}]})),
            ({"status": "200"}, json.dumps({"name": name})),
        ]
    )
    found, truncated = client.find_report_objects(BUCKET, "subscriptions", "2026-07", PKG)
    assert [i["product_id"] for i in found] == ["gold"]
    assert truncated is False
    assert client.download(BUCKET, found[0]) == b"body"
    client.list_objects(BUCKET, prefix="stats/", max_results=1)
    client._run(
        client._get_service().objects().get(bucket=BUCKET, object=name, fields="name"),
        "probe",
    )
    first, second, pinned, meta, media, _, probe = http.uris
    assert "matchGlob=" in first
    assert "pageToken=t" in second
    assert "generation=17" in pinned and "alt=media" in pinned
    assert "fields=size%2Cgeneration" in meta
    assert "generation=18" in media and "alt=media" in media
    assert "fields=name" in probe
    for uri in http.uris:
        assert uri.startswith(f"https://storage.googleapis.com/storage/v1/b/{BUCKET}/o")
