"""Google Play Developer Reporting API client (Android Vitals).

Adapted from the crash/ANR query logic in AgiMaulana/GooglePlayConsoleMcp
(MIT licensed), rewired onto this project's PlayStoreClientError/backoff/
service-caching conventions instead of a bare AuthorizedSession.

Every metric set, metric, dimension and aggregation period in ``METRIC_SETS``
is copied from the bundled ``playdeveloperreporting.v1beta1`` discovery
document (rev 20260813); ``tests/test_reporting_vitals.py`` re-checks each
name against that document, so a typo fails the suite instead of the API.
"""

from __future__ import annotations

import http.client
import os
import re
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, ClassVar, cast

import httplib2
import structlog
from google.auth.exceptions import GoogleAuthError
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from play_store_mcp.client import (
    PlayStoreClientError,
    _execute_once,
    _pages_in_budget,
    _run_with_backoff,
)
from play_store_mcp.credentials import load_service_account_credentials

if TYPE_CHECKING:
    from collections.abc import Callable

    from googleapiclient._apis.playdeveloperreporting.v1beta1 import (
        PlayDeveloperReportingResource,
    )

logger = structlog.get_logger(__name__)

# Failures of an API call that are not HttpError: socket/TLS/timeouts
# (OSError), truncated or malformed HTTP responses that httplib2 re-raises
# (http.client.HTTPException: IncompleteRead, BadStatusLine, ...), httplib2
# protocol errors and token refresh/transport errors.
_TRANSPORT_ERRORS: tuple[type[Exception], ...] = (
    OSError,
    http.client.HTTPException,
    httplib2.HttpLib2Error,
    GoogleAuthError,
)
# Bound on pages fetched beyond what ``limit`` needs at full page size.
_EXTRA_PAGES = 2

REPORTING_SCOPES = ["https://www.googleapis.com/auth/playdeveloperreporting"]

# Dimensions shared by the rate metric sets (crash, ANR, wakelock, wakeup,
# slow start, slow rendering, LMK) and the memory metric sets.
COMMON_DIMENSIONS: tuple[str, ...] = (
    "apiLevel",
    "versionCode",
    "deviceModel",
    "deviceBrand",
    "deviceType",
    "countryCode",
    "deviceRamBucket",
    "deviceSocMake",
    "deviceSocModel",
    "deviceCpuMake",
    "deviceCpuModel",
    "deviceGpuMake",
    "deviceGpuModel",
    "deviceGpuVersion",
    "deviceVulkanVersion",
    "deviceGlEsVersion",
    "deviceScreenSize",
    "deviceScreenDpi",
)

# errors.counts drops deviceBrand/countryCode and adds issueId.
ERROR_COUNT_DIMENSIONS: tuple[str, ...] = (
    *(d for d in COMMON_DIMENSIONS if d not in {"deviceBrand", "countryCode"}),
    "issueId",
)

MEMORY_DIMENSIONS: tuple[str, ...] = (*COMMON_DIMENSIONS, "processName", "appState")

USER_COHORTS: tuple[str, ...] = ("OS_PUBLIC", "APP_TESTERS", "OS_BETA")
START_TYPES: tuple[str, ...] = ("HOT", "WARM", "COLD")

# The API coerces pageSize above this; anomalies.list caps at 100.
MAX_QUERY_PAGE_SIZE = 100_000
MAX_ANOMALY_PAGE_SIZE = 100
# Default ceiling on rows a single query returns across all pages. A
# deviceModel breakdown over 30 days easily reaches tens of thousands of rows,
# which no MCP client can display; callers can raise it explicitly.
DEFAULT_MAX_ROWS = 1000
HARD_MAX_ROWS = 100_000

# Filter values are interpolated into an AIP-160 expression, so only allow
# characters that real dimension values use (device models look like
# "google/coral", SoC models like "Exynos 2100").
_FILTER_VALUE_RE = re.compile(r"[A-Za-z0-9 _./:+()-]{1,200}")
# int64 dimensions: their filter values must be plain ASCII digits.
_INT64_DIMENSIONS = frozenset({"versionCode", "deviceRamBucket"})
_DIGITS_RE = re.compile(r"[0-9]{1,19}")
# Package names go into resource paths; reject anything else before an API call.
_PACKAGE_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+")


@dataclass(frozen=True)
class MetricSetSpec:
    """Static description of one Reporting API metric set."""

    resource_id: str
    path: tuple[str, ...]  # attribute chain under service.vitals()
    metrics: tuple[str, ...]
    default_metrics: tuple[str, ...]
    dimensions: tuple[str, ...]
    required_dimensions: tuple[str, ...] = ()
    aggregation_periods: tuple[str, ...] = ("DAILY",)
    supports_user_cohort: bool = True


def _weighted(*names: str) -> tuple[str, ...]:
    """Expand rate metric names with their 7d/28d user-weighted variants."""
    out: list[str] = []
    for n in names:
        out += [n, f"{n}7dUserWeighted", f"{n}28dUserWeighted"]
    return tuple(out)


def _percentiles(prefix: str) -> tuple[str, ...]:
    """Memory metric sets: P50..P99 percentiles plus distinctUsers."""
    return (*(f"{prefix}P{p}" for p in (50, 75, 90, 95, 99)), "distinctUsers")


METRIC_SETS: dict[str, MetricSetSpec] = {
    "crashrate": MetricSetSpec(
        resource_id="crashRateMetricSet",
        path=("crashrate",),
        metrics=(*_weighted("crashRate", "userPerceivedCrashRate"), "distinctUsers"),
        default_metrics=(*_weighted("crashRate", "userPerceivedCrashRate"), "distinctUsers"),
        dimensions=COMMON_DIMENSIONS,
        aggregation_periods=("DAILY", "HOURLY"),
    ),
    "anrrate": MetricSetSpec(
        resource_id="anrRateMetricSet",
        path=("anrrate",),
        metrics=(*_weighted("anrRate", "userPerceivedAnrRate"), "distinctUsers"),
        default_metrics=(*_weighted("anrRate", "userPerceivedAnrRate"), "distinctUsers"),
        dimensions=COMMON_DIMENSIONS,
        aggregation_periods=("DAILY", "HOURLY"),
    ),
    "stuckbackgroundwakelockrate": MetricSetSpec(
        resource_id="stuckBackgroundWakelockRateMetricSet",
        path=("stuckbackgroundwakelockrate",),
        metrics=(*_weighted("stuckBgWakelockRate"), "distinctUsers"),
        default_metrics=(*_weighted("stuckBgWakelockRate"), "distinctUsers"),
        dimensions=COMMON_DIMENSIONS,
    ),
    "excessivewakeuprate": MetricSetSpec(
        resource_id="excessiveWakeupRateMetricSet",
        path=("excessivewakeuprate",),
        metrics=(*_weighted("excessiveWakeupRate"), "distinctUsers"),
        default_metrics=(*_weighted("excessiveWakeupRate"), "distinctUsers"),
        dimensions=COMMON_DIMENSIONS,
    ),
    "slowstartrate": MetricSetSpec(
        resource_id="slowStartRateMetricSet",
        path=("slowstartrate",),
        metrics=(*_weighted("slowStartRate"), "distinctUsers"),
        default_metrics=(*_weighted("slowStartRate"), "distinctUsers"),
        dimensions=COMMON_DIMENSIONS,
        required_dimensions=("startType",),
    ),
    "slowrenderingrate": MetricSetSpec(
        resource_id="slowRenderingRateMetricSet",
        path=("slowrenderingrate",),
        metrics=(*_weighted("slowRenderingRate20Fps", "slowRenderingRate30Fps"), "distinctUsers"),
        default_metrics=(
            *_weighted("slowRenderingRate20Fps", "slowRenderingRate30Fps"),
            "distinctUsers",
        ),
        dimensions=COMMON_DIMENSIONS,
    ),
    "lmkrate": MetricSetSpec(
        resource_id="lmkRateMetricSet",
        path=("lmkrate",),
        metrics=(*_weighted("userPerceivedLmkRate"), "distinctUsers"),
        default_metrics=(*_weighted("userPerceivedLmkRate"), "distinctUsers"),
        dimensions=COMMON_DIMENSIONS,
    ),
    "errorcounts": MetricSetSpec(
        resource_id="errorCountMetricSet",
        path=("errors", "counts"),
        metrics=("errorReportCount", "distinctUsers"),
        default_metrics=("errorReportCount", "distinctUsers"),
        dimensions=ERROR_COUNT_DIMENSIONS,
        required_dimensions=("reportType",),
        aggregation_periods=("DAILY", "HOURLY"),
        supports_user_cohort=False,
    ),
    "anonrssandswapmemoryusage": MetricSetSpec(
        resource_id="anonRssAndSwapMemoryUsageMetricSet",
        path=("anonrssandswapmemoryusage",),
        metrics=_percentiles("anonRssAndSwapMemoryUsage"),
        default_metrics=_percentiles("anonRssAndSwapMemoryUsage"),
        dimensions=MEMORY_DIMENSIONS,
    ),
    "bitmapmemoryusage": MetricSetSpec(
        resource_id="bitmapMemoryUsageMetricSet",
        path=("bitmapmemoryusage",),
        metrics=_percentiles("bitmapMemoryUsage"),
        default_metrics=_percentiles("bitmapMemoryUsage"),
        dimensions=MEMORY_DIMENSIONS,
    ),
}


def _date_parts(dt: datetime) -> dict[str, int]:
    return {"year": dt.year, "month": dt.month, "day": dt.day}


def _dict_items(value: Any) -> list[dict[str, Any]]:
    """The dict entries of ``value`` if it is a list, else nothing."""
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _parse_reporting_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Flatten the timelineSpec dimension/metric rows returned by a vitals query.

    Every dimension in the row becomes a top-level key; ``versionCode`` is
    always present (None when the query did not slice by it) because
    get_vitals_summary groups on it.
    """
    parsed = []
    for row in rows:
        # Entries not shaped as documented are skipped, not fatal.
        dims: dict[str, Any] = {
            d["dimension"]: d.get("stringValue") or d.get("int64Value")
            for d in _dict_items(row.get("dimensions"))
            if isinstance(d.get("dimension"), str)
        }
        metrics: dict[str, Any] = {}
        for m in _dict_items(row.get("metrics")):
            name = m.get("metric")
            if not isinstance(name, str):
                continue
            val = m.get("decimalValue") or m.get("int64Value")
            if isinstance(val, dict):
                val = val.get("value")
            if val is not None:
                try:
                    val = float(val)
                except (TypeError, ValueError):
                    val = None
            metrics[name] = val
        parsed.append(
            {
                "date": row.get("startTime") if isinstance(row.get("startTime"), dict) else {},
                "versionCode": dims.pop("versionCode", None),
                **dims,
                **metrics,
            }
        )
    return parsed


def build_filter(filters: dict[str, str] | None, allowed_dimensions: tuple[str, ...]) -> str:
    """Build an AIP-160 equality filter, rejecting unknown dimensions/unsafe values."""
    if not filters:
        return ""
    parts = []
    for dim, value in filters.items():
        if dim not in allowed_dimensions:
            raise PlayStoreClientError(
                f"Cannot filter on dimension {dim!r}; allowed: {', '.join(allowed_dimensions)}"
            )
        sval = str(value)
        # fullmatch, not match + "$": "$" also matches before a trailing newline.
        if not _FILTER_VALUE_RE.fullmatch(sval):
            raise PlayStoreClientError(
                f"Invalid filter value for {dim!r}: {sval!r} "
                "(letters, digits, space and _ . / : + ( ) - only)"
            )
        if dim in _INT64_DIMENSIONS and not _DIGITS_RE.fullmatch(sval):
            raise PlayStoreClientError(f"{dim} filter must be digits, got {sval!r}")
        parts.append(f'{dim} = "{sval}"')
    return " AND ".join(parts)


def _validate_package(package_name: str) -> None:
    if not _PACKAGE_RE.fullmatch(package_name or ""):
        raise PlayStoreClientError(
            f"Invalid package name {package_name!r}: expected e.g. com.example.app"
        )


def _reject_unknown(
    kind: str, metric_set: str, chosen: list[str], allowed: tuple[str, ...]
) -> None:
    bad = [c for c in chosen if c not in allowed]
    if bad:
        raise PlayStoreClientError(
            f"Unsupported {kind}(s) for {metric_set}: {bad}; allowed: {', '.join(allowed)}"
        )


def _choose_metrics(
    spec: MetricSetSpec, metric_set: str, metrics: list[str] | None, period: str
) -> list[str]:
    """Pick and validate the metrics for a query.

    The API rejects the rolling user-weighted metrics on HOURLY timelines
    (verified live 2026-12-07), so they are dropped from the default and
    refused when asked for explicitly.
    """
    allowed = spec.metrics
    if period == "HOURLY":
        allowed = tuple(m for m in spec.metrics if not m.endswith("UserWeighted"))
    chosen = (
        list(dict.fromkeys(metrics))  # drop repeats, keep order
        if metrics
        else [m for m in spec.default_metrics if m in allowed]
    )
    _reject_unknown("metric", f"{metric_set} ({period})", chosen, allowed)
    return chosen


def _validate_query(
    metric_set: str,
    *,
    metrics: list[str] | None,
    dimensions: list[str] | None,
    aggregation_period: str,
    filters: dict[str, str] | None,
    version_code: str | None,
    user_cohort: str | None,
) -> tuple[MetricSetSpec, list[str], list[str], str, str]:
    """Validate a vitals query against ``METRIC_SETS`` before any API call.

    Returns (spec, metrics, dimensions incl. required ones, aggregation period,
    filter expression).
    """
    spec = METRIC_SETS.get(metric_set)
    if spec is None:
        raise PlayStoreClientError(
            f"Unknown metric set {metric_set!r}; choose one of: {', '.join(METRIC_SETS)}"
        )
    period = aggregation_period.upper()
    if period not in spec.aggregation_periods:
        raise PlayStoreClientError(
            f"{metric_set} supports aggregation {spec.aggregation_periods}, not {period!r}"
        )
    chosen_metrics = _choose_metrics(spec, metric_set, metrics, period)
    allowed_dims = (*spec.required_dimensions, *spec.dimensions)
    # dict.fromkeys: drop repeats (order kept); the API rejects duplicates.
    chosen_dims = list(dict.fromkeys(dimensions)) if dimensions is not None else ["versionCode"]
    _reject_unknown("dimension", metric_set, chosen_dims, allowed_dims)
    for req in spec.required_dimensions:
        if req not in chosen_dims:
            chosen_dims.insert(0, req)
    if user_cohort and not spec.supports_user_cohort:
        raise PlayStoreClientError(f"{metric_set} does not support user_cohort")
    if user_cohort and user_cohort not in USER_COHORTS:
        raise PlayStoreClientError(
            f"Invalid user_cohort {user_cohort!r}; choose one of: {', '.join(USER_COHORTS)}"
        )
    all_filters = dict(filters or {})
    if version_code:
        if not _DIGITS_RE.fullmatch(str(version_code)):
            raise PlayStoreClientError(f"version_code must be digits, got {version_code!r}")
        earlier = all_filters.get("versionCode")
        if earlier is not None and str(earlier) != str(version_code):
            raise PlayStoreClientError(
                f"version_code {version_code!r} conflicts with filters.versionCode {earlier!r}"
            )
        all_filters["versionCode"] = str(version_code)
    return spec, chosen_metrics, chosen_dims, period, build_filter(all_filters, allowed_dims)


def _reason(exc: Exception) -> str:
    if isinstance(exc, HttpError):
        return str(exc.reason)
    if isinstance(exc, _MalformedPageError):
        return str(exc)
    return f"{type(exc).__name__}: {exc}"


class _MalformedPageError(ValueError):
    """A 200 response whose body is not shaped as the API documents."""


def _split_page(resp: Any, key: str) -> tuple[list[dict[str, Any]], str | None]:
    """Items and next token of one page; _MalformedPageError if mis-shaped."""
    if not isinstance(resp, dict):
        raise _MalformedPageError("malformed response: not a JSON object")
    page = resp.get(key)
    if page is None:
        page = []
    if not isinstance(page, list) or not all(isinstance(i, dict) for i in page):
        raise _MalformedPageError(f"malformed response: {key!r} is not a list of objects")
    token = resp.get("nextPageToken")
    if token is not None and not isinstance(token, str):
        raise _MalformedPageError("malformed response: nextPageToken is not a string")
    return page, token or None


@dataclass
class _Pages:
    """What ``ReportingClient._paginate`` collected and why it stopped."""

    items: list[dict[str, Any]] = field(default_factory=list)
    next_token: str | None = None
    warning: str | None = None

    def status(self, limit: int) -> dict[str, Any]:
        out: dict[str, Any] = {
            "truncated": bool(self.next_token) or len(self.items) > limit or bool(self.warning)
        }
        if self.warning:
            out["warning"] = self.warning
        return out


def _parse_freshness(
    info: Any, aggregation_period: str
) -> tuple[datetime, dict[str, str] | None] | None:
    """Parse the ``latestEndTime`` for one period from a metric set ``get``.

    Returns (end as an aware UTC-labelled datetime, the response's timeZone
    if well formed) or None if the period is missing or the payload is not
    shaped as documented. Proto3 JSON omits zero ints, so a midnight
    ``latestEndTime`` arrives without ``hours``.
    """
    fresh_info = info.get("freshnessInfo") if isinstance(info, dict) else None
    entries = fresh_info.get("freshnesses") if isinstance(fresh_info, dict) else None
    if not isinstance(entries, list):
        return None
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("aggregationPeriod") != aggregation_period:
            continue
        end = entry.get("latestEndTime")
        if not isinstance(end, dict):
            return None
        parts: list[int] = []
        for key in ("year", "month", "day", "hours"):
            value = end.get(key, 0 if key == "hours" else None)
            if not isinstance(value, int) or isinstance(value, bool):
                return None
            parts.append(value)
        try:
            when = datetime(parts[0], parts[1], parts[2], parts[3], tzinfo=UTC)
        except ValueError:
            return None
        tz = end.get("timeZone")
        if tz is None:
            return when, None
        if not (isinstance(tz, dict) and isinstance(tz.get("id"), str)):
            return None  # mistyped field: fall back like any malformed payload
        return when, cast("dict[str, str]", tz)
    return None


class ReportingClient:
    """Client for the Google Play Developer Reporting API (Android Vitals)."""

    def __init__(
        self,
        credentials_path: str | None = None,
        credentials_json: str | dict[str, Any] | None = None,
    ) -> None:
        self._credentials_path = credentials_path or os.environ.get(
            "GOOGLE_APPLICATION_CREDENTIALS"
        )
        self._credentials_json = credentials_json or os.environ.get("GOOGLE_PLAY_STORE_CREDENTIALS")
        self._service: PlayDeveloperReportingResource | None = None
        self._http_lock = threading.Lock()
        self._logger = logger.bind(component="ReportingClient")

    def _get_service(self) -> PlayDeveloperReportingResource:
        if self._service is not None:
            return self._service

        self._logger.info("Initializing Play Developer Reporting API client")
        try:
            credentials = load_service_account_credentials(
                credentials_json=self._credentials_json,
                credentials_path=self._credentials_path,
                scopes=REPORTING_SCOPES,
                api_label="Play Developer Reporting API",
            )

            self._service = build(
                "playdeveloperreporting",
                "v1beta1",
                credentials=credentials,
                cache_discovery=False,
            )
            self._logger.info("Reporting API client initialized successfully")
            return self._service  # type: ignore[return-value]
        except Exception as e:
            if isinstance(e, PlayStoreClientError):
                raise
            self._logger.exception("Failed to initialize Reporting API client", error=str(e))
            raise PlayStoreClientError(f"Failed to initialize Reporting API client: {e}") from e

    def _execute(self, request: Any, *, retry_server_errors: bool | None = None) -> dict[str, Any]:
        if retry_server_errors is None:
            method = (getattr(request, "method", "") or "").upper()
            # vitals *.query endpoints are POST but read-only and idempotent,
            # so they are safe to retry on 5xx like a GET.
            retry_server_errors = method in ("GET", "HEAD", "OPTIONS", "PUT", "DELETE", "POST")

        def _locked_execute() -> Any:
            with self._http_lock:
                return _execute_once(request)

        # googleapiclient's execute() returns the decoded JSON body (a dict);
        # the retry helper is untyped, so pin the type here once for every caller.
        return cast(
            "dict[str, Any]",
            _run_with_backoff(_locked_execute, retry_server_errors=retry_server_errors),
        )

    # Kept for callers/tests that look up resource ids by metric set name.
    _METRIC_SETS: ClassVar[dict[str, str]] = {k: v.resource_id for k, v in METRIC_SETS.items()}

    def _metric_set_resource(self, spec: MetricSetSpec) -> Any:
        resource: Any = self._get_service().vitals()
        for attr in spec.path:
            resource = getattr(resource, attr)()
        return resource

    def _latest_end_time(
        self, resource: Any, name: str, aggregation_period: str
    ) -> tuple[datetime, dict[str, str] | None] | None:
        """Return the metric set's freshness end for the period, if usable.

        Data freshness differs per metric set (slow start / memory can lag more
        than crash/ANR); querying past it returns 400, so ask the API instead of
        assuming "yesterday". Best effort: any HTTP or transport failure, or a
        response that does not parse, returns None and the caller uses the
        conservative fallback window. 5xx are not retried here, so an outage
        costs one backoff (on the query), not two.
        """
        try:
            info = self._execute(resource.get(name=name), retry_server_errors=False)
        except (HttpError, PlayStoreClientError, ValueError, *_TRANSPORT_ERRORS) as e:
            self._logger.warning("Freshness lookup failed; falling back", name=name, error=str(e))
            return None
        parsed = _parse_freshness(info, aggregation_period)
        if parsed is None:
            self._logger.warning("Freshness response unusable; falling back", name=name)
        return parsed

    @staticmethod
    def _timeline(
        freshness: tuple[datetime, dict[str, str] | None] | None,
        days: int,
        aggregation_period: str,
    ) -> dict[str, Any]:
        if aggregation_period == "HOURLY":
            if freshness:
                # The query endpoint caps endTime one hour below the
                # advertised HOURLY latestEndTime (live: get says 04:00, query
                # rejects anything after 03:00), so stay one hour behind it.
                end = freshness[0] - timedelta(hours=1)
            else:
                # No freshness: end the window at the end of yesterday (UTC).
                end = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
            start = end - timedelta(days=days)
            tz = {"id": "UTC"}
            return {
                "aggregationPeriod": "HOURLY",
                "startTime": {**_date_parts(start), "hours": start.hour, "timeZone": tz},
                "endTime": {**_date_parts(end), "hours": end.hour, "timeZone": tz},
            }
        # Without freshness: vitals data lags ~1 day; endTime today returns 400.
        end = freshness[0] if freshness else datetime.now(UTC) - timedelta(days=1)
        start = end - timedelta(days=days)
        spec: dict[str, Any] = {
            "aggregationPeriod": "DAILY",
            "startTime": _date_parts(start),
            "endTime": _date_parts(end),
        }
        tz_daily = freshness[1] if freshness else None
        if tz_daily:
            spec["startTime"]["timeZone"] = tz_daily
            spec["endTime"]["timeZone"] = tz_daily
        return spec

    def _paginate(
        self,
        fetch: Callable[[int, str | None], Any],
        key: str,
        limit: int,
        page_cap: int,
        what: str,
    ) -> _Pages:
        """Collect ``key`` items across pages until ``limit`` or no more pages.

        Stops early, keeping what it has and the outstanding token (so callers
        report ``truncated``), if a page adds nothing, a token repeats, the
        page budget (enough full pages for ``limit`` plus a little slack) or
        the time budget is spent, or a later page fails. A failure on the first page raises
        PlayStoreClientError, for HTTP and transport errors alike.
        """
        pages = _Pages()
        token: str | None = None
        seen: set[str] = set()
        max_pages = -(-limit // page_cap) + _EXTRA_PAGES
        fetched = 0
        for index in _pages_in_budget(max_pages):
            fetched = index + 1
            try:
                resp = self._execute(fetch(min(limit - len(pages.items), page_cap), token))
                page, next_token = _split_page(resp, key)
            except (HttpError, PlayStoreClientError, ValueError, *_TRANSPORT_ERRORS) as e:
                # ValueError: an undecodable or malformed response body.
                if not pages.items:
                    if isinstance(e, PlayStoreClientError):
                        raise
                    self._logger.exception(f"{what} failed", error=str(e))
                    raise PlayStoreClientError(f"Failed to {what}: {_reason(e)}") from e
                self._logger.warning(f"{what}: later page failed; partial result", error=str(e))
                pages.next_token = token
                pages.warning = f"Stopped after {len(pages.items)} items: {_reason(e)}"
                return pages
            pages.items.extend(page)
            pages.next_token = next_token
            if not next_token or len(pages.items) >= limit:
                return pages
            if not page or next_token in seen:
                self._logger.warning("Pagination made no progress; stopping", what=what)
                pages.warning = "Stopped: the API returned no new rows for a page token"
                return pages
            seen.add(next_token)
            token = next_token
        self._logger.warning("Pagination page or time budget spent; stopping", what=what)
        pages.warning = f"Stopped after {fetched} pages"
        return pages

    def query_metric_set(
        self,
        package_name: str,
        metric_set: str,
        *,
        metrics: list[str] | None = None,
        dimensions: list[str] | None = None,
        days: int = 7,
        aggregation_period: str = "DAILY",
        filters: dict[str, str] | None = None,
        version_code: str | None = None,
        user_cohort: str | None = None,
        max_rows: int = DEFAULT_MAX_ROWS,
    ) -> dict[str, Any]:
        """Query any vitals metric set, paging through ``nextPageToken``.

        Inputs are validated against ``METRIC_SETS`` before any API call. The
        metric set's required dimension (``startType`` for slow start,
        ``reportType`` for error counts) is always added.

        Returns ``{"rows", "metricSet", "metrics", "dimensions", "timelineSpec",
        "truncated", "nextPageToken"}``; ``truncated`` is True when more rows
        exist than ``max_rows``.
        """
        _validate_package(package_name)
        spec, chosen_metrics, chosen_dims, aggregation_period, filter_expr = _validate_query(
            metric_set,
            metrics=metrics,
            dimensions=dimensions,
            aggregation_period=aggregation_period,
            filters=filters,
            version_code=version_code,
            user_cohort=user_cohort,
        )
        days = max(1, min(int(days), 365))
        max_rows = max(1, min(int(max_rows), HARD_MAX_ROWS))

        resource = self._metric_set_resource(spec)
        name = f"apps/{package_name}/{spec.resource_id}"
        timeline = self._timeline(
            self._latest_end_time(resource, name, aggregation_period), days, aggregation_period
        )
        body: dict[str, Any] = {
            "timelineSpec": timeline,
            "metrics": chosen_metrics,
            "dimensions": chosen_dims,
        }
        if filter_expr:
            body["filter"] = filter_expr
        if user_cohort:
            body["userCohort"] = user_cohort

        def _fetch(page_size: int, token: str | None) -> Any:
            page_body = {**body, "pageSize": page_size}
            if token:
                page_body["pageToken"] = token
            return resource.query(name=name, body=page_body)

        pages = self._paginate(_fetch, "rows", max_rows, MAX_QUERY_PAGE_SIZE, f"query {metric_set}")
        return {
            "metricSet": metric_set,
            "metrics": chosen_metrics,
            "dimensions": chosen_dims,
            "timelineSpec": timeline,
            "rows": pages.items[:max_rows],
            "nextPageToken": pages.next_token,
            **pages.status(max_rows),
        }

    def _query_metric_set(
        self,
        package_name: str,
        metric_set: str,
        metrics: list[str],
        days: int,
        version_code: str | None = None,
    ) -> dict[str, Any]:
        """Backward-compatible wrapper: one metric set sliced by versionCode."""
        return self.query_metric_set(
            package_name,
            metric_set,
            metrics=metrics,
            dimensions=["versionCode"],
            days=days,
            version_code=version_code,
            # Same cap as query_vitals; past it the tools report truncated.
            max_rows=DEFAULT_MAX_ROWS,
        )

    def query_crash_rate(
        self, package_name: str, days: int = 7, version_code: str | None = None
    ) -> dict[str, Any]:
        return self._query_metric_set(
            package_name,
            "crashrate",
            list(METRIC_SETS["crashrate"].default_metrics),
            days,
            version_code,
        )

    def query_anr_rate(
        self, package_name: str, days: int = 7, version_code: str | None = None
    ) -> dict[str, Any]:
        return self._query_metric_set(
            package_name,
            "anrrate",
            list(METRIC_SETS["anrrate"].default_metrics),
            days,
            version_code,
        )

    def query_wakelock_rate(
        self, package_name: str, days: int = 7, version_code: str | None = None
    ) -> dict[str, Any]:
        return self._query_metric_set(
            package_name,
            "stuckbackgroundwakelockrate",
            list(METRIC_SETS["stuckbackgroundwakelockrate"].default_metrics),
            days,
            version_code,
        )

    def query_wakeup_rate(
        self, package_name: str, days: int = 7, version_code: str | None = None
    ) -> dict[str, Any]:
        return self._query_metric_set(
            package_name,
            "excessivewakeuprate",
            list(METRIC_SETS["excessivewakeuprate"].default_metrics),
            days,
            version_code,
        )

    def list_anomalies(
        self,
        package_name: str,
        days: int | None = 30,
        max_results: int = 50,
    ) -> dict[str, Any]:
        """List vitals anomalies (anomalies.list), newest data first.

        ``days`` limits to anomalies active in the last N days via the
        ``activeBetween`` filter; ``None``/0 lists all.
        """
        _validate_package(package_name)
        max_results = max(1, min(int(max_results), 1000))
        kwargs: dict[str, Any] = {"parent": f"apps/{package_name}"}
        if days:
            start = datetime.now(UTC) - timedelta(days=max(1, min(int(days), 365)))
            kwargs["filter"] = f'activeBetween("{start.strftime("%Y-%m-%dT%H:%M:%SZ")}", UNBOUNDED)'
        service: Any = self._get_service()

        def _fetch(page_size: int, token: str | None) -> Any:
            page_kwargs = {**kwargs, "pageSize": page_size}
            if token:
                page_kwargs["pageToken"] = token
            return service.anomalies().list(**page_kwargs)

        pages = self._paginate(
            _fetch, "anomalies", max_results, MAX_ANOMALY_PAGE_SIZE, "list anomalies"
        )
        return {"anomalies": pages.items[:max_results], **pages.status(max_results)}

    def search_apps(self, max_results: int = 100) -> dict[str, Any]:
        """List apps the service account can read in the Reporting API (apps.search)."""
        max_results = max(1, min(int(max_results), 1000))
        service: Any = self._get_service()

        def _fetch(page_size: int, token: str | None) -> Any:
            page_kwargs: dict[str, Any] = {"pageSize": page_size}
            if token:
                page_kwargs["pageToken"] = token
            return service.apps().search(**page_kwargs)

        pages = self._paginate(_fetch, "apps", max_results, 1000, "search apps")
        return {"apps": pages.items[:max_results], **pages.status(max_results)}

    def fetch_release_filter_options(self, package_name: str) -> dict[str, Any]:
        """Return tracks/releases/version codes usable as vitals filters."""
        _validate_package(package_name)
        service: Any = self._get_service()
        try:
            return self._execute(
                service.apps().fetchReleaseFilterOptions(name=f"apps/{package_name}")
            )
        except (HttpError, ValueError, *_TRANSPORT_ERRORS) as e:
            # ValueError: an undecodable response body.
            reason = e.reason if isinstance(e, HttpError) else f"{type(e).__name__}: {e}"
            self._logger.exception("fetchReleaseFilterOptions failed", error=str(e))
            raise PlayStoreClientError(f"Failed to fetch release filter options: {reason}") from e

    def search_error_issues(
        self,
        package_name: str,
        days: int = 30,
        issue_type: str | None = None,
        page_size: int = 50,
    ) -> dict[str, Any]:
        """List error issues (CRASH/ANR/NON_FATAL) with reports in the last ``days``.

        The Reporting API has no "open/closed" issue status — an issue only
        appears here if it has at least one report inside the requested window.
        """
        end = datetime.now(UTC) - timedelta(days=1)
        start = end - timedelta(days=days)
        kwargs: dict[str, Any] = {
            "parent": f"apps/{package_name}",
            "interval_startTime_year": start.year,
            "interval_startTime_month": start.month,
            "interval_startTime_day": start.day,
            "interval_endTime_year": end.year,
            "interval_endTime_month": end.month,
            "interval_endTime_day": end.day,
            "pageSize": page_size,
            "orderBy": "errorReportCount desc",
        }
        if issue_type:
            kwargs["filter"] = f"errorIssueType = {issue_type}"

        service = self._get_service()
        try:
            return self._execute(service.vitals().errors().issues().search(**kwargs))
        except HttpError as e:
            self._logger.exception("errorIssues.search failed", error=str(e))
            raise PlayStoreClientError(f"Failed to search error issues: {e.reason}") from e

    def search_error_reports(
        self,
        package_name: str,
        days: int = 30,
        issue_id: str | None = None,
        issue_type: str | None = None,
        page_size: int = 20,
    ) -> dict[str, Any]:
        """Search raw error reports (includes full stack trace in ``reportText``).

        Unlike search_error_issues (grouped summary), this returns individual
        reports — pass issue_id (from an ErrorIssue's ``name``) to fetch the
        reports behind one specific issue.
        """
        end = datetime.now(UTC) - timedelta(days=1)
        start = end - timedelta(days=days)
        filters = []
        if issue_id:
            filters.append(f"errorIssueId = {issue_id}")
        if issue_type:
            filters.append(f"errorIssueType = {issue_type}")

        kwargs: dict[str, Any] = {
            "parent": f"apps/{package_name}",
            "interval_startTime_year": start.year,
            "interval_startTime_month": start.month,
            "interval_startTime_day": start.day,
            "interval_endTime_year": end.year,
            "interval_endTime_month": end.month,
            "interval_endTime_day": end.day,
            "pageSize": page_size,
        }
        if filters:
            kwargs["filter"] = " AND ".join(filters)

        service = self._get_service()
        try:
            return self._execute(service.vitals().errors().reports().search(**kwargs))
        except HttpError as e:
            self._logger.exception("errorReports.search failed", error=str(e))
            raise PlayStoreClientError(f"Failed to search error reports: {e.reason}") from e
