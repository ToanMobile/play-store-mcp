"""AdMob API client: accounts, inventory, mediation setup and reports.

Uses the v1 API, and v1beta for what v1 lacks. ``admob_writes`` builds the requests
that change something; they need a sign-in with write access.
"""

from __future__ import annotations

import re
import threading
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any, NamedTuple

import google.auth.exceptions
import google_auth_httplib2
import structlog
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from play_store_mcp import admob_auth
from play_store_mcp.client import (
    _NETWORK_ERRORS,
    DEFAULT_HTTP_TIMEOUT,
    HTTP_TIMEOUT_ENV,
    PlayStoreClientError,
    _execute_once,
    _http_error_detail,
    _new_http,
    _outcome_unknown,
    _pages_in_budget,
    _run_with_backoff,
    _timeout_from_env,
    _UnknownOutcomeError,
)
from play_store_mcp.text_safety import clean_json

if TYPE_CHECKING:
    from play_store_mcp.admob_writes import Write

logger = structlog.get_logger(__name__)

MAX_RESULTS = 1000
MAX_ROWS = 10_000
_MAX_PAGES = 20
_MICROS = 1_000_000
_TIME_DIMENSIONS = ("DATE", "WEEK", "MONTH")
_LIMITED_ACCESS = (
    ". Google opens the AdMob methods that change something only to some accounts; ask your "
    "AdMob account manager for access."
)


class Resource(NamedTuple):
    """One listable kind: API version, path of collections, and whose id it needs."""

    version: str
    path: tuple[str, ...]
    parent: str | None = None  # the collection that ``parent_id`` belongs to


RESOURCES = {
    "apps": Resource("v1", ("apps",)),
    "ad_units": Resource("v1", ("adUnits",)),
    "ad_sources": Resource("v1beta", ("adSources",)),
    "mediation_groups": Resource("v1beta", ("mediationGroups",)),
    "adapters": Resource("v1beta", ("adSources", "adapters"), "adSources"),
    "ad_unit_mappings": Resource("v1beta", ("adUnits", "adUnitMappings"), "adUnits"),
}


class Report(NamedTuple):
    """One report type. The names are those of the API's discovery document."""

    version: str
    method: str
    dimensions: tuple[str, ...]
    metrics: tuple[str, ...]
    default_metrics: tuple[str, ...]
    max_days: int | None = None
    # Whether the API itself filters, sorts, limits rows and converts currency.
    full_spec: bool = True


_COMMON_DIMENSIONS = (
    "COUNTRY",
    "FORMAT",
    "PLATFORM",
    "MOBILE_OS_VERSION",
    "GMA_SDK_VERSION",
    "APP_VERSION_NAME",
    "SERVING_RESTRICTION",
)
REPORTS = {
    "network": Report(
        "v1",
        "networkReport",
        (*_TIME_DIMENSIONS, "AD_UNIT", "APP", "AD_TYPE", *_COMMON_DIMENSIONS),
        (
            "AD_REQUESTS",
            "CLICKS",
            "ESTIMATED_EARNINGS",
            "IMPRESSIONS",
            "IMPRESSION_CTR",
            "IMPRESSION_RPM",
            "MATCHED_REQUESTS",
            "MATCH_RATE",
            "SHOW_RATE",
        ),
        ("ESTIMATED_EARNINGS", "IMPRESSIONS", "CLICKS"),
    ),
    "mediation": Report(
        "v1",
        "mediationReport",
        (
            *_TIME_DIMENSIONS,
            "AD_SOURCE",
            "AD_SOURCE_INSTANCE",
            "AD_UNIT",
            "APP",
            "MEDIATION_GROUP",
            *_COMMON_DIMENSIONS,
        ),
        (
            "AD_REQUESTS",
            "CLICKS",
            "ESTIMATED_EARNINGS",
            "IMPRESSIONS",
            "IMPRESSION_CTR",
            "MATCHED_REQUESTS",
            "MATCH_RATE",
            "OBSERVED_ECPM",
        ),
        ("ESTIMATED_EARNINGS", "IMPRESSIONS", "OBSERVED_ECPM"),
    ),
    "campaign": Report(
        "v1beta",
        "campaignReport",
        (
            "DATE",
            "CAMPAIGN_ID",
            "CAMPAIGN_NAME",
            "AD_ID",
            "AD_NAME",
            "PLACEMENT_ID",
            "PLACEMENT_NAME",
            "PLACEMENT_PLATFORM",
            "COUNTRY",
            "FORMAT",
        ),
        (
            "IMPRESSIONS",
            "CLICKS",
            "CLICK_THROUGH_RATE",
            "INSTALLS",
            "ESTIMATED_COST",
            "AVERAGE_CPI",
            "INTERACTIONS",
        ),
        ("ESTIMATED_COST", "IMPRESSIONS", "CLICKS", "INSTALLS"),
        max_days=30,
        full_spec=False,
    ),
}


def _one_of(value: str, allowed: Any, what: str) -> None:
    if value not in allowed:
        raise PlayStoreClientError(f"Unknown {what} {value[:80]!r}. Use: {', '.join(allowed)}")


def _names(values: list[str], allowed: tuple[str, ...], what: str) -> list[str]:
    for value in values:
        _one_of(value, allowed, what)
    if len(set(values)) != len(values):
        raise PlayStoreClientError(f"A {what} is given twice")
    return values


def _limit(value: int, maximum: int, name: str) -> int:
    if not 1 <= value <= maximum:
        raise PlayStoreClientError(f"{name} must be between 1 and {maximum}")
    return value


def _date(value: str, name: str) -> date:
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise PlayStoreClientError(f"{name} must be a date like 2026-01-31")


def _date_range(start: str | None, end: str | None) -> tuple[date, date]:
    """The inclusive range; by default the 7 days up to yesterday (UTC) or ``end``."""
    last = _date(end, "end_date") if end else datetime.now(UTC).date() - timedelta(days=1)
    try:
        first = _date(start, "start_date") if start else last - timedelta(days=6)
    except OverflowError:
        raise PlayStoreClientError("end_date is too early") from None
    if first > last:
        raise PlayStoreClientError(f"start_date {first} is after end_date {last}")
    return first, last


def _api_date(value: date) -> dict[str, int]:
    return {"year": value.year, "month": value.month, "day": value.day}


def _sort_condition(sort_by: str, dimensions: list[str], metrics: list[str]) -> dict[str, str]:
    name = sort_by.removeprefix("-")
    _one_of(name, (*dimensions, *metrics), "sort_by (a dimension or metric of this report)")
    kind = "dimension" if name in dimensions else "metric"
    return {kind: name, "order": "DESCENDING" if sort_by.startswith("-") else "ASCENDING"}


def _default_sort(dimensions: list[str], metrics: list[str]) -> str:
    """By time if the report has a time dimension, else the largest values first."""
    return next((d for d in dimensions if d in _TIME_DIMENSIONS), f"-{metrics[0]}")


def _metric(value: dict[str, Any]) -> int | float | None:
    if "microsValue" in value:
        return int(value["microsValue"]) / _MICROS
    if "integerValue" in value:
        return int(value["integerValue"])
    return value.get("doubleValue")


def _row(row: dict[str, Any], metrics: list[str]) -> dict[str, Any]:
    """A flat row. A metric without a value is null, which is not the same as 0."""
    flat: dict[str, Any] = {}
    for name, value in row.get("dimensionValues", {}).items():
        flat[name] = value.get("value")
        if value.get("displayLabel") not in (None, value.get("value")):
            flat[f"{name}_LABEL"] = value["displayLabel"]
    values = row.get("metricValues", {})
    return flat | {name: _metric(values.get(name, {})) for name in metrics}


class AdmobClient:
    """Client for the AdMob API, authorized by the stored sign-in of one user."""

    def __init__(self) -> None:
        self._services: dict[str, Any] = {}
        self._signed_in: tuple[int, int] | None = None
        self._lock = threading.Lock()  # httplib2 is not thread-safe

    def _service(self, version: str) -> Any:
        with self._lock:
            # A new sign-in, perhaps with another account, replaces the token file.
            current = admob_auth.file_version()
            if current != self._signed_in:
                self._services.clear()
                self._signed_in = current
            if version not in self._services:
                # _new_http does not repeat a write whose answer was lost.
                http = google_auth_httplib2.AuthorizedHttp(
                    admob_auth.load_credentials(),
                    http=_new_http(_timeout_from_env(HTTP_TIMEOUT_ENV, DEFAULT_HTTP_TIMEOUT)),
                )
                self._services[version] = build("admob", version, http=http, cache_discovery=False)
            return self._services[version]

    def _execute(self, request: Any, what: str, *, write: bool = False) -> Any:
        def send() -> Any:
            with self._lock:
                return _execute_once(request)

        try:
            # The POSTs that generate reports only read, so they can be repeated.
            return _run_with_backoff(send, retry_server_errors=not write)
        except HttpError as e:
            if write and _outcome_unknown(e):
                raise _UnknownOutcomeError(e) from e
            hint = _LIMITED_ACCESS if write and int(e.resp.status) == 403 else ""
            raise PlayStoreClientError(f"Failed to {what}: {_http_error_detail(e)}{hint}") from e
        except google.auth.exceptions.RefreshError as e:
            if e.retryable:
                raise PlayStoreClientError(
                    f"Failed to {what}: Google's sign-in service has a problem. Try again later."
                ) from e
            raise PlayStoreClientError(
                f"Google no longer accepts the AdMob sign-in. Run '{admob_auth.LOGIN_COMMAND}' "
                "again. While the OAuth app's publishing status is 'Testing', a sign-in lasts "
                "only 7 days."
            ) from e
        except _NETWORK_ERRORS as e:
            if write and _outcome_unknown(e):
                raise _UnknownOutcomeError(e) from e
            raise PlayStoreClientError(f"Failed to {what}: no answer ({type(e).__name__})") from e

    def _pages(
        self, collection: Any, key: str, limit: int, what: str, **params: Any
    ) -> tuple[list[dict[str, Any]], bool]:
        """Up to ``limit`` items of a list method, and whether there are more."""
        items: list[dict[str, Any]] = []
        token: str | None = None
        for _ in _pages_in_budget(_MAX_PAGES):
            page = {"pageToken": token} if token else {}
            answer = self._execute(
                collection.list(pageSize=limit - len(items), **params, **page), what
            )
            items += answer.get(key, [])
            token = answer.get("nextPageToken")
            if not token or len(items) >= limit:
                break
        return clean_json(items[:limit]), bool(token) or len(items) > limit

    def list_accounts(self) -> dict[str, Any]:
        """The AdMob accounts of the signed-in user."""
        accounts, truncated = self._pages(
            self._service("v1").accounts(), "account", 100, "list AdMob accounts"
        )
        return {"accounts": accounts, "truncated": truncated}

    def account_name(self, account_id: str | None) -> str:
        """``accounts/<id>``: the given account, else the user's only one."""
        if account_id is None:
            found = self.list_accounts()["accounts"]
            ids = [str(account.get("publisherId")) for account in found]
            if len(ids) != 1:
                detail = f"pass account_id, one of: {', '.join(ids)}" if ids else "it has none"
                raise PlayStoreClientError(
                    f"The signed-in Google account does not have exactly one AdMob account: {detail}"
                )
            account_id = ids[0]
        if not re.fullmatch(r"pub-[0-9]+", account_id):
            raise PlayStoreClientError("account_id must look like pub-1234567890123456")
        return f"accounts/{account_id}"

    def check_write_access(self) -> None:
        """Raise unless the stored sign-in includes write access."""
        if not admob_auth.allows_writes():
            raise PlayStoreClientError(
                "The AdMob sign-in can only read. The person who runs this server can sign in "
                f"again with '{admob_auth.LOGIN_COMMAND} --allow-writes'."
            )

    def apply(self, write: Write) -> dict[str, Any]:
        """Send a request of ``admob_writes``. It is not repeated if its outcome is unclear."""
        self.check_write_access()
        collection = self._service("v1beta").accounts()
        for name in write.collection:
            collection = getattr(collection, name)()
        request = getattr(collection, write.method)(**write.arguments)
        result: dict[str, Any] = clean_json(self._execute(request, write.what, write=True))
        return result

    def list_resources(
        self,
        kind: str,
        account_id: str | None = None,
        parent_id: str | None = None,
        max_results: int = 100,
    ) -> dict[str, Any]:
        """List one kind of ``RESOURCES``."""
        _one_of(kind, RESOURCES, "kind")
        _limit(max_results, MAX_RESULTS, "max_results")
        resource = RESOURCES[kind]
        if (parent_id is None) != (resource.parent is None):
            needed = {"adSources": "an ad source id", "adUnits": "an ad unit id"}
            rule = (
                f"needs parent_id, {needed[resource.parent]}"
                if resource.parent
                else "takes no parent_id"
            )
            raise PlayStoreClientError(f"kind {kind!r} {rule}")
        suffix = ""
        if parent_id is not None:
            # An ad unit is known by its public id, ca-app-pub-<account>/<number>.
            match = re.fullmatch(r"(?:ca-app-(pub-[0-9]+)/)?([0-9]+)", parent_id)
            if match is None or (match[1] and resource.parent != "adUnits"):
                raise PlayStoreClientError(f"parent_id is not valid for kind {kind!r}")
            if match[1] and account_id not in (None, match[1]):
                raise PlayStoreClientError("parent_id belongs to another account than account_id")
            account_id = match[1] or account_id
            suffix = f"/{resource.parent}/{match[2]}"
        service = self._service(resource.version)
        parent = self.account_name(account_id) + suffix
        collection = service.accounts()
        for name in resource.path:
            collection = getattr(collection, name)()
        items, truncated = self._pages(
            collection, resource.path[-1], max_results, f"list AdMob {kind}", parent=parent
        )
        return {"kind": kind, "items": items, "count": len(items), "truncated": truncated}

    def report(
        self,
        kind: str,
        dimensions: list[str] | None = None,
        metrics: list[str] | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        filters: dict[str, list[str]] | None = None,
        sort_by: str | None = None,
        currency: str | None = None,
        max_rows: int = 100,
        account_id: str | None = None,
    ) -> dict[str, Any]:
        """Generate one kind of ``REPORTS``."""
        _one_of(kind, REPORTS, "report")
        spec = REPORTS[kind]
        dimensions = _names(
            ["DATE"] if dimensions is None else dimensions, spec.dimensions, "dimension"
        )
        metrics = _names(metrics or list(spec.default_metrics), spec.metrics, "metric")
        if len([d for d in dimensions if d in _TIME_DIMENSIONS]) > 1:
            raise PlayStoreClientError("Use only one of DATE, WEEK and MONTH")
        first, last = _date_range(start_date, end_date)
        if spec.max_days and (last - first).days >= spec.max_days:
            raise PlayStoreClientError(f"The {kind} report covers at most {spec.max_days} days")
        _limit(max_rows, MAX_ROWS, "max_rows")
        body: dict[str, Any] = {
            "dateRange": {"startDate": _api_date(first), "endDate": _api_date(last)},
            "dimensions": dimensions,
            "metrics": metrics,
        }
        if spec.full_spec:
            sort = sort_by or _default_sort(dimensions, metrics)
            body["sortConditions"] = [_sort_condition(sort, dimensions, metrics)]
            body["maxReportRows"] = max_rows
            if filters:
                _names(list(filters), spec.dimensions, "filter dimension")
                if not all(filters.values()):
                    raise PlayStoreClientError("A filter needs at least one value")
                body["dimensionFilters"] = [
                    {"dimension": name, "matchesAny": {"values": values}}
                    for name, values in filters.items()
                ]
            if currency is not None:
                if not re.fullmatch(r"[A-Z]{3}", currency):
                    raise PlayStoreClientError("currency must be a code like USD")
                body["localizationSettings"] = {"currencyCode": currency}
        elif filters or sort_by or currency:
            raise PlayStoreClientError(f"The {kind} report has no filters, sort_by or currency")

        service = self._service(spec.version)
        parent = self.account_name(account_id)
        generator = getattr(service.accounts(), spec.method)()
        what = f"generate the AdMob {kind} report"
        answer = self._execute(generator.generate(parent=parent, body={"reportSpec": body}), what)
        result = {"report": kind, "start_date": str(first), "end_date": str(last)}
        parsed = _streamed(answer, what) if spec.full_spec else _plain(answer, max_rows)
        rows = [_row(row, metrics) for row in parsed.pop("rows")]
        return {**result, **parsed, "row_count": len(rows), "rows": clean_json(rows)}


def _plain(answer: dict[str, Any], max_rows: int) -> dict[str, Any]:
    rows = answer.get("rows", [])
    return {"rows": rows[:max_rows], "truncated": len(rows) > max_rows}


def _streamed(answer: Any, what: str) -> dict[str, Any]:
    """Take apart a report stream: a header, the rows, a footer.

    An error after the first rows comes as one more element with HTTP status 200,
    and a cut stream has no footer. Neither may pass for a complete report.
    """
    parts = answer if isinstance(answer, list) else [answer]
    header: dict[str, Any] = {}
    footer: dict[str, Any] | None = None
    rows = []
    for part in parts:
        if "error" in part:
            message = (part["error"] or {}).get("message") or "no reason given"
            raise PlayStoreClientError(f"Failed to {what}: {message}")
        header = part.get("header", header)
        footer = part.get("footer", footer)
        if "row" in part:
            rows.append(part["row"])
    if footer is None:
        raise PlayStoreClientError(f"Failed to {what}: the answer was incomplete. Try again.")
    matching = int(footer.get("matchingRowCount", len(rows)))
    return {
        "currency": header.get("localizationSettings", {}).get("currencyCode"),
        "time_zone": header.get("reportingTimeZone"),
        "matching_rows": matching,
        "truncated": matching > len(rows),
        "warnings": [w.get("description") or w.get("type") for w in footer.get("warnings", [])],
        "rows": rows,
    }
