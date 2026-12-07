"""Read Play bulk reports from the developer's Cloud Storage bucket (read-only).

Uses the Cloud Storage JSON API through google-api-python-client's bundled
storage v1 discovery document (``objects.list`` and ``objects.get`` with media
download), scoped to ``devstorage.read_only``: this client cannot write,
delete or change anything in the bucket. ``reports`` holds the layout and the
parsing; this module only lists and downloads.

Access needs, in Play Console > Users and permissions, the service account's
"View app information" permission set to Global (bulk reports) and "View
financial data" set to Global (earnings, sales). App-level grants do not
reach the bucket.
"""

from __future__ import annotations

import os
import threading
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any

import structlog
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from play_store_mcp import reports
from play_store_mcp.client import (
    _NETWORK_ERRORS,
    PlayStoreClientError,
    _execute_once,
    _pages_in_budget,
    _run_with_backoff,
    _validate_package_name,
)
from play_store_mcp.credentials import load_service_account_credentials

if TYPE_CHECKING:
    from collections.abc import Iterator

logger = structlog.get_logger(__name__)

STORAGE_SCOPES = ["https://www.googleapis.com/auth/devstorage.read_only"]
BUCKET_ENV = "PLAY_STORE_GCS_BUCKET"

#: Refuse to download an object larger than this.
MAX_DOWNLOAD_BYTES = 100 * 1024 * 1024
#: objects.list page size ceiling (the API maximum is 1000).
_PAGE_SIZE = 1000
#: Pages fetched per listing. A matchGlob listing can return empty pages that
#: still carry a token, so pages are bounded separately from results.
_MAX_PAGES = 50
#: Bytes downloaded plus bytes decompressed in one tool call, across all
#: objects: bounds memory when a report spans several files.
MAX_TOTAL_BYTES = 256 * 1024 * 1024
#: Objects read for one month of one report; more means a wrong prefix.
MAX_OBJECTS_PER_REPORT = 24
_LIST_FIELDS = "items(name,size,updated,generation),nextPageToken"


_PERMISSION_HINT = (
    "In Play Console > Users and permissions, give the service account 'View app "
    "information' set to Global (and 'View financial data' set to Global for earnings "
    "and sales). App-level grants do not reach the reports bucket; changes can take "
    "up to 24 hours to apply."
)

_STATUS_FORBIDDEN = 403
_STATUS_NOT_FOUND = 404
_STATUS_UNAUTHORIZED = 401


class GcsReportsError(PlayStoreClientError):
    """The reports bucket could not be read; the message says what to do."""


def _http_status(exc: HttpError) -> int:
    try:
        return int(getattr(exc.resp, "status", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _describe(exc: Exception, what: str, *, object_read: bool = False) -> GcsReportsError:
    if isinstance(exc, HttpError):
        status = _http_status(exc)
        if status == _STATUS_FORBIDDEN:
            return GcsReportsError(f"Access denied while trying to {what}. {_PERMISSION_HINT}")
        if status == _STATUS_NOT_FOUND and object_read:
            return GcsReportsError(
                f"Not found while trying to {what}: the file was replaced or removed after it "
                "was listed (Play rewrites the current month's files). Try again."
            )
        if status == _STATUS_NOT_FOUND:
            return GcsReportsError(
                f"Not found while trying to {what}: check the bucket name (copy it from "
                "Play Console > Download reports > 'Copy Cloud Storage URI')."
            )
        if status == _STATUS_UNAUTHORIZED:
            return GcsReportsError(f"Authentication failed while trying to {what}.")
        return GcsReportsError(f"Failed to {what}: HTTP {status} {exc.reason}")
    return GcsReportsError(f"Failed to {what}: {type(exc).__name__}: {exc}")


def _month(month: str) -> str:
    try:
        return reports.normalize_month(month)
    except reports.ReportError as e:
        raise GcsReportsError(str(e)) from None


def _family(kind: str) -> reports.ReportFamily:
    try:
        return reports.family(kind)
    except reports.ReportError as e:
        raise GcsReportsError(str(e)) from None


def _size(item: dict[str, Any]) -> int | None:
    try:
        return int(item.get("size", ""))
    except (TypeError, ValueError):
        return None


def listing_warning(truncated: bool) -> dict[str, str]:
    """A ``warning`` entry for results built from an unfinished bucket listing."""
    if not truncated:
        return {}
    return {
        "warning": (
            "The bucket listing stopped at its result, page or time limit, so there may be "
            "more files than shown."
        )
    }


def _missing(truncated: bool, what: str = "report") -> dict[str, Any]:
    """No matching object: absent only if the listing was conclusive."""
    if truncated:
        return {
            "absent": None,
            "listing_incomplete": True,
            "note": (
                f"The bucket listing did not finish, or only files that may belong to a "
                f"sibling package were found, so whether this {what} exists is unknown."
            ),
        }
    return {"absent": True, "note": f"No {what} object exists for this month."}


def _check_size(bucket: str, name: str, raw_size: Any, cap: int) -> None:
    size = _size({"size": raw_size})
    if size is None or size > cap:
        raise GcsReportsError(
            f"gs://{bucket}/{name} is {raw_size!r} bytes; refusing objects over "
            f"{cap} bytes (or of unknown size) in this call."
        )


def _stats_base(
    bucket: str, kind: str, package_name: str, ym: str, found: list[dict[str, Any]]
) -> dict[str, Any]:
    fam = reports.FAMILIES[kind]
    base: dict[str, Any] = {
        "bucket": bucket,
        "kind": kind,
        "package_name": package_name,
        "month": ym,
        "available_dimensions": sorted({i["dimension"] for i in found if i.get("dimension")}),
        "expected": reports.expected_availability(kind, ym, today_utc()),
    }
    products = sorted(
        {i["product_id"] for i in found if i.get("product_id") and not i.get("package_ambiguous")}
    )
    ambiguous = sorted({i["product_id"] for i in found if i.get("package_ambiguous")})
    if products:
        base["available_product_ids"] = products
    if ambiguous:
        # Could also be a sibling app's file; checked against Package Name on read.
        base["ambiguous_product_ids"] = ambiguous
    if fam.discontinued:
        base["discontinued"] = fam.discontinued
    return base


class GcsReportsClient:
    """Lists and downloads Play report objects; never writes.

    One HTTP connection per client, serialized by a lock (httplib2 is not
    thread-safe): while one call downloads a large file, other report calls
    on the same shared client wait for it.
    """

    def __init__(
        self,
        credentials_path: str | None = None,
        credentials_json: str | dict[str, Any] | None = None,
        *,
        allow_env_bucket: bool = True,
    ) -> None:
        self._credentials_path = credentials_path or os.environ.get(
            "GOOGLE_APPLICATION_CREDENTIALS"
        )
        self._credentials_json = credentials_json or os.environ.get("GOOGLE_PLAY_STORE_CREDENTIALS")
        self._service: Any = None
        self._http_lock = threading.Lock()
        # A client built from a caller's per-request credentials must not
        # fall back to the operator's bucket (its name carries the operator's
        # developer account id).
        self._allow_env_bucket = allow_env_bucket
        self._logger = logger.bind(component="GcsReportsClient")

    # --- plumbing -------------------------------------------------------------

    def _get_service(self) -> Any:
        if self._service is not None:
            return self._service
        try:
            credentials = load_service_account_credentials(
                credentials_json=self._credentials_json,
                credentials_path=self._credentials_path,
                scopes=STORAGE_SCOPES,
                api_label="Cloud Storage (Play reports)",
            )
            self._service = build("storage", "v1", credentials=credentials, cache_discovery=False)
        except PlayStoreClientError:
            raise
        except Exception as e:
            self._logger.exception("Failed to initialize Cloud Storage client", error=str(e))
            raise GcsReportsError(f"Failed to initialize Cloud Storage client: {e}") from e
        return self._service

    def _run(self, request: Any, what: str, *, object_read: bool = False) -> Any:
        def _locked() -> Any:
            with self._http_lock:
                return _execute_once(request)

        try:
            # Every call here is a GET, so 5xx is safe to retry.
            return _run_with_backoff(_locked, retry_server_errors=True)
        except (HttpError, *_NETWORK_ERRORS) as e:
            self._logger.warning("Cloud Storage call failed", what=what, error=str(e))
            raise _describe(e, what, object_read=object_read) from e

    def resolve_bucket(self, bucket: str | None) -> str:
        """The bucket argument, else PLAY_STORE_GCS_BUCKET, validated."""
        if not bucket and not self._allow_env_bucket:
            raise GcsReportsError(
                "Pass bucket= (gs://pubsite_prod_rev_...): requests with their own "
                "credentials do not use the server's PLAY_STORE_GCS_BUCKET."
            )
        try:
            return reports.normalize_bucket(bucket or os.environ.get(BUCKET_ENV))
        except reports.ReportError as e:
            raise GcsReportsError(str(e)) from None

    # --- objects --------------------------------------------------------------

    def list_objects(
        self,
        bucket: str,
        *,
        prefix: str,
        match_glob: str | None = None,
        max_results: int = 100,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Object metadata under ``prefix``; returns (items, truncated)."""
        objects = self._get_service().objects()
        items: list[dict[str, Any]] = []
        token: str | None = None
        seen: set[str] = set()
        names: set[str] = set()
        for _ in _pages_in_budget(_MAX_PAGES):
            kwargs: dict[str, Any] = {
                "bucket": bucket,
                "prefix": prefix,
                "maxResults": min(_PAGE_SIZE, max_results - len(items)),
                "fields": _LIST_FIELDS,
            }
            if match_glob:
                kwargs["matchGlob"] = match_glob
            if token:
                kwargs["pageToken"] = token
            resp = self._run(objects.list(**kwargs), f"list gs://{bucket}/{prefix}")
            if not isinstance(resp, dict):
                raise GcsReportsError(
                    f"Unexpected objects.list response for gs://{bucket}/{prefix}"
                )
            for i in resp.get("items") or []:
                if (
                    isinstance(i, dict)
                    and isinstance(i.get("name"), str)
                    and i["name"] not in names
                ):
                    names.add(i["name"])
                    items.append({k: i.get(k) for k in ("name", "size", "updated", "generation")})
            nxt = resp.get("nextPageToken")
            if len(items) >= max_results:
                return items[:max_results], bool(nxt) or len(items) > max_results
            if not isinstance(nxt, str) or not nxt:
                return items, False
            if nxt in seen:
                # A repeated token means the listing cannot be trusted to be complete.
                return items, True
            seen.add(nxt)
            token = nxt
        return items, True

    def download(self, bucket: str, item: dict[str, Any], *, max_bytes: int | None = None) -> bytes:
        """Bytes of one listed object (that exact generation), size-capped.

        ``max_bytes`` lowers the cap (the caller's remaining budget).
        """
        cap = MAX_DOWNLOAD_BYTES if max_bytes is None else min(max_bytes, MAX_DOWNLOAD_BYTES)
        name = item.get("name")
        if not isinstance(name, str) or not reports.is_known_object(name):
            raise GcsReportsError(
                f"Refusing to read {str(name)[:120]!r}: not a Play report object."
            )
        _check_size(bucket, name, item.get("size"), cap)
        what = f"read gs://{bucket}/{name}"
        kwargs: dict[str, Any] = {"bucket": bucket, "object": name}
        if item.get("generation"):
            kwargs["generation"] = str(item["generation"])
        objects = self._get_service().objects()
        try:
            data = self._run(objects.get_media(**kwargs), what, object_read=True)
        except GcsReportsError as e:
            cause = e.__cause__
            if "generation" not in kwargs or not (
                isinstance(cause, HttpError) and _http_status(cause) == _STATUS_NOT_FOUND
            ):
                raise
            # The listed generation was replaced (Play rewrites files while a
            # month fills in): look up the current one, check its size, then
            # read that generation.
            meta = self._run(
                objects.get(bucket=bucket, object=name, fields="size,generation"),
                what,
                object_read=True,
            )
            if not isinstance(meta, dict):
                raise GcsReportsError(f"Unexpected metadata for gs://{bucket}/{name}") from None
            _check_size(bucket, name, meta.get("size"), cap)
            kwargs["generation"] = str(meta.get("generation") or "")
            if not kwargs["generation"]:
                kwargs.pop("generation")
            data = self._run(objects.get_media(**kwargs), what, object_read=True)
        if not isinstance(data, bytes):
            raise GcsReportsError(f"Unexpected download body for gs://{bucket}/{name}")
        if len(data) > cap:
            raise GcsReportsError(f"gs://{bucket}/{name} exceeded {cap} bytes.")
        return data

    # --- reports --------------------------------------------------------------

    def find_report_objects(
        self, bucket: str, kind: str, month: str, package_name: str | None
    ) -> tuple[list[dict[str, Any]], bool]:
        """Listed objects holding one month of one report, with parsed fields."""
        fam = _family(kind)
        ym = _month(month)
        glob = None
        if fam.per_package:
            if not package_name:
                raise GcsReportsError(f"{kind} is a per-app report: pass package_name.")
            _validate_package_name(package_name)
            prefix = fam.list_prefix(package_name)
            if fam.has_product_id:
                glob = f"{prefix}*_{ym}_*.csv"
            elif fam.dimensions:
                prefix = f"{prefix}{ym}_"
            else:
                prefix = f"{prefix}{ym}"
        else:
            prefix = f"{fam.list_prefix(None)}{ym}"
        items, truncated = self.list_objects(
            bucket, prefix=prefix, match_glob=glob, max_results=MAX_OBJECTS_PER_REPORT * 4
        )
        pattern = fam.name_pattern(package_name if fam.per_package else None)
        found: list[dict[str, Any]] = []
        for item in items:
            m = pattern.fullmatch(item["name"])
            if not m or m.group("month") != ym:
                continue
            groups = {k: v for k, v in m.groupdict().items() if v and k != "month"}
            if "_" in groups.get("product_id", ""):
                # Package names may contain "_" too: this file could belong to
                # a sibling app (com.a.app_pro). get_stats_report checks the
                # file's Package Name column; listings can only flag it.
                groups["package_ambiguous"] = True
            found.append({**item, **groups})
        return found, truncated

    def check_access(self, bucket: str | None) -> dict[str, Any]:
        """Diagnose bucket configuration and permissions; never raises."""
        try:
            name = self.resolve_bucket(bucket)
        except GcsReportsError as e:
            return {"ok": False, "error": str(e)}
        result: dict[str, Any] = {"bucket": name, "directories": {}}
        top_level = sorted({d.split("/", 1)[0] + "/" for d in reports.known_prefixes()})
        for directory in top_level:
            try:
                items, _ = self.list_objects(name, prefix=directory, max_results=1)
            except PlayStoreClientError as e:
                result["directories"][directory] = {"error": str(e)}
                continue
            entry: dict[str, Any] = {"listable": True, "has_objects": bool(items)}
            if items:
                # Listing and reading are separate permissions: read one
                # object's metadata (storage.objects.get) too.
                try:
                    self._run(
                        self._get_service()
                        .objects()
                        .get(bucket=name, object=items[0]["name"], fields="name"),
                        f"read gs://{name}/{items[0]['name']}",
                        object_read=True,
                    )
                    entry["readable"] = True
                except PlayStoreClientError as e:
                    entry["readable"] = False
                    entry["error"] = str(e)
            result["directories"][directory] = entry
        entries = result["directories"].values()
        # ok only once an object was actually read: listing alone does not
        # prove the downloads will work.
        result["ok"] = any(e.get("readable") is True for e in entries)
        if not result["ok"]:
            if any("error" in e for e in entries):
                result["hint"] = _PERMISSION_HINT
            else:
                result["note"] = (
                    "The bucket lists but holds no report files yet, so read access "
                    "could not be checked."
                )
        return result

    def freshness(self, bucket: str | None, package_name: str, month: str) -> dict[str, Any]:
        """Which reports exist for a month, when each was last updated, and the lag."""
        name = self.resolve_bucket(bucket)
        _validate_package_name(package_name)
        ym = _month(month)
        today = today_utc()
        out: dict[str, Any] = {}
        for kind, fam in reports.FAMILIES.items():
            if fam.discontinued and ym > "202108":
                continue
            entry: dict[str, Any] = {
                "expected": reports.expected_availability(kind, ym, today),
            }
            try:
                found, truncated = self.find_report_objects(
                    name, kind, ym, package_name if fam.per_package else None
                )
            except PlayStoreClientError as e:
                entry["error"] = str(e)
                out[kind] = entry
                continue
            ambiguous = [i for i in found if i.get("package_ambiguous")]
            found = [i for i in found if not i.get("package_ambiguous")]
            updated = [str(i["updated"]) for i in found if i.get("updated")]
            if ambiguous:
                # Their names fit both this app and a sibling (com.a.app_pro):
                # not counted; get_stats_report checks the Package Name column.
                entry["ambiguous_objects"] = len(ambiguous)
            entry.update(
                {
                    "objects": len(found),
                    "listing_truncated": truncated,
                    "last_updated": max(updated) if updated else None,
                    "dimensions": sorted({i["dimension"] for i in found if i.get("dimension")}),
                    **listing_warning(truncated),
                }
            )
            if not found:
                entry.update(_missing(truncated or bool(ambiguous)))
            out[kind] = entry
        return {"bucket": name, "package_name": package_name, "month": ym, "reports": out}

    def _iter_texts(
        self, bucket: str, found: list[dict[str, Any]], *, archive: bool
    ) -> Iterator[tuple[str, str]]:
        """Decoded CSV texts, one at a time, under one byte budget for the call."""
        budget = MAX_TOTAL_BYTES
        for item in found:
            if _size(item) is not None and (_size(item) or 0) > budget:
                raise GcsReportsError(
                    f"Reading gs://{bucket}/{item['name']} would exceed the {MAX_TOTAL_BYTES}-byte "
                    "budget for one call; narrow the request (dimension, product_id or package)."
                )
            data = self.download(bucket, item, max_bytes=budget)
            budget -= len(data)
            try:
                if archive:
                    members = reports.extract_csv_from_zip(data, max_bytes=budget)
                    del data
                    budget -= sum(len(raw) for _, raw in members)
                    for member, raw in members:
                        yield f"{item['name']}!{member}", reports.decode_report_bytes(raw)
                else:
                    yield item["name"], reports.decode_report_bytes(data)
            except reports.ReportError as e:
                raise GcsReportsError(f"gs://{bucket}/{item['name']}: {e}") from None

    def _summarize_objects(
        self,
        bucket: str,
        chosen: list[dict[str, Any]],
        package_name: str,
        group_by: str | None,
        max_rows: int,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Summaries per object; files whose rows are all another app's are skipped."""
        summaries: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        for source, text in self._iter_texts(bucket, chosen, archive=False):
            try:
                summary = reports.summarize_stats(
                    text,
                    source=source,
                    package_name=package_name,
                    group_by=group_by,
                    max_rows=max_rows,
                )
            except reports.ReportError as e:
                raise GcsReportsError(str(e)) from None
            if summary["row_count"] == 0 and summary["rows_other_package"]:
                skipped.append({"object": source, "reason": "rows belong to another package"})
                continue
            summaries.append({"object": source, **summary})
        return summaries, skipped

    def stats_report(
        self,
        bucket: str | None,
        kind: str,
        package_name: str,
        month: str,
        *,
        dimension: str | None = None,
        product_id: str | None = None,
        group_by: str | None = None,
        max_rows: int = 100,
    ) -> dict[str, Any]:
        """Summary of one month of a per-app stats report."""
        if kind not in reports.STATS_KINDS:
            raise GcsReportsError(
                f"{kind!r} is not a stats report; use one of {', '.join(reports.STATS_KINDS)}."
            )
        name = self.resolve_bucket(bucket)
        ym = _month(month)
        found, truncated = self.find_report_objects(name, kind, ym, package_name)
        base = _stats_base(name, kind, package_name, ym, found)
        available = base["available_dimensions"]
        products = base.get("available_product_ids", [])
        if not found:
            return {**base, **_missing(truncated)}
        if dimension is None:
            if len(available) != 1:
                return {
                    **base,
                    "error": "Pass dimension= (one of available_dimensions).",
                }
            dimension = available[0]
        chosen = [
            i
            for i in found
            if i.get("dimension") == dimension
            and (product_id is None or i.get("product_id") == product_id)
        ]
        if not chosen:
            return {**base, "error": f"No {kind} object for dimension {dimension!r}."}
        if len(chosen) > 1 and product_id is None and products:
            base["note"] = "Several products: pass product_id to read one; reading all."
        summaries, skipped = self._summarize_objects(
            name, chosen[:MAX_OBJECTS_PER_REPORT], package_name, group_by, max_rows
        )
        result = {
            **base,
            "dimension": dimension,
            "listing_truncated": truncated,
            "objects_truncated": len(chosen) > MAX_OBJECTS_PER_REPORT,
            "objects": summaries,
            **listing_warning(truncated),
        }
        if skipped:
            result["skipped_objects"] = skipped
        return result

    def review_history(
        self,
        bucket: str | None,
        package_name: str,
        month: str,
        *,
        min_rating: int | None = None,
        max_rating: int | None = None,
        max_rows: int = 100,
    ) -> dict[str, Any]:
        """Reviews of one month from the reviews export."""
        name = self.resolve_bucket(bucket)
        ym = _month(month)
        found, truncated = self.find_report_objects(name, "reviews", ym, package_name)
        base = {"bucket": name, "package_name": package_name, "month": ym}
        if not found:
            return {**base, **_missing(truncated, "reviews export")}
        source, text = next(self._iter_texts(name, found[:1], archive=False))
        try:
            summary = reports.summarize_reviews(
                text, source=source, min_rating=min_rating, max_rating=max_rating, max_rows=max_rows
            )
        except reports.ReportError as e:
            raise GcsReportsError(str(e)) from None
        return {**base, "object": source, **summary}

    def financial_report(
        self, bucket: str | None, kind: str, month: str, *, package_name: str | None = None
    ) -> dict[str, Any]:
        """Per-currency aggregates of the earnings or estimated sales report."""
        if kind not in reports.FINANCIAL_KINDS:
            raise GcsReportsError(f"{kind!r} must be one of {', '.join(reports.FINANCIAL_KINDS)}.")
        if package_name:
            _validate_package_name(package_name)
        name = self.resolve_bucket(bucket)
        ym = _month(month)
        found, truncated = self.find_report_objects(name, kind, ym, None)
        base: dict[str, Any] = {
            "bucket": name,
            "kind": kind,
            "month": ym,
            "package_name": package_name,
            "expected": reports.expected_availability(kind, ym, today_utc()),
        }
        if not found:
            return {**base, **_missing(truncated)}
        # Partial money totals look like real ones: refuse instead.
        if truncated:
            raise GcsReportsError(
                f"The bucket listing for {kind} {ym} did not finish; refusing to total a "
                "partial set. Try again, or use list_report_objects to inspect the files."
            )
        if len(found) > MAX_OBJECTS_PER_REPORT:
            raise GcsReportsError(
                f"{kind} for {ym} spans more than {MAX_OBJECTS_PER_REPORT} files; refusing to "
                "total a partial set. Use list_report_objects to inspect them."
            )
        texts = list(self._iter_texts(name, found, archive=True))
        try:
            summary = reports.summarize_financial(kind, texts, package_name=package_name)
        except reports.ReportError as e:
            raise GcsReportsError(str(e)) from None
        return {
            **base,
            "objects": [i["name"] for i in found],
            **summary,
        }


def today_utc() -> date:
    """Today's date in UTC (patched in tests)."""
    return datetime.now(UTC).date()
