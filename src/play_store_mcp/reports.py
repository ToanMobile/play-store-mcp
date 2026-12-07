"""Google Play bulk-report layout and parsing. No network I/O.

Installs, ratings, store-listing acquisitions and search terms, earnings and
sales are not available from any Play REST API. Play Console writes them as
monthly files to a private Cloud Storage bucket (``pubsite_prod_rev_<id>``);
this module knows the layout of that bucket and how to read the files.
``gcs_reports_client`` does the fetching.

Every object path, dimension suffix and column name used here comes from the
Play Console Help page "Download and export monthly reports"
(https://support.google.com/googleplay/android-developer/answer/6135870),
read on 2026-12-07. Names the page does not list (for example an
``_overview`` dimension) are never constructed: objects are found by listing
and their month and dimension are parsed out of the names that exist.

Portions (UTF-16 decoding, header normalization, month handling, the package
boundary check) are adapted from abd3lraouf-studios/google-play-console-mcp,
Copyright 2026 Abdelraouf Sabri, licensed under the Apache License 2.0 (see
LICENSES/abd3lraouf-studios-google-play-console-mcp-Apache-2.0.txt). Modified:
names follow the help page, zip archives are read, rows are header-driven.
"""

from __future__ import annotations

import csv
import io
import math
import re
import zipfile
import zlib
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

from play_store_mcp.text_safety import clean_text

if TYPE_CHECKING:
    from collections.abc import Iterator

DOCS_URL = "https://support.google.com/googleplay/android-developer/answer/6135870"

#: "Data is captured daily and posted within 3 to 7 days in monthly CSV files."
STATS_LAG_DAYS = 7
#: Earnings are "typically available by the fifth of the following month".
EARNINGS_PUBLISH_DAY = 5

#: Zip archives (earnings, sales): refuse more members or more decompressed
#: bytes than this, so a corrupt or hostile archive cannot exhaust memory.
MAX_ZIP_MEMBERS = 20
MAX_DECOMPRESSED_BYTES = 256 * 1024 * 1024

_BUCKET_RE = re.compile(r"^pubsite_prod_(?:rev_)?[0-9]{1,40}$")
_MONTH_RE = re.compile(r"^([0-9]{4})-?([0-9]{2})$")


class ReportError(ValueError):
    """A report could not be located or read; the message says why."""


@dataclass(frozen=True)
class ReportFamily:
    """Where one report family lives in the bucket and what it looks like."""

    kind: str
    directory: str
    file_prefix: str
    dimensions: tuple[str, ...]
    per_package: bool
    has_product_id: bool = False
    archive: bool = False
    description: str = ""
    discontinued: str | None = None

    def name_pattern(self, package_name: str | None) -> re.Pattern[str]:
        """Anchored regex for this family's object names.

        Groups: ``month`` (YYYYMM), ``dimension`` (stats only), ``product_id``
        (subscriptions only). The package name is matched literally and must
        be followed by ``_`` and the next field, so ``com.a.app`` never
        matches ``com.a.app_pro``'s objects.
        """
        head = re.escape(self.directory + self.file_prefix)
        if self.per_package:
            pkg = re.escape(package_name) if package_name else r"[A-Za-z0-9_.]+"
            product = r"(?P<product_id>[^/]+)_" if self.has_product_id else ""
            tail = r"_(?P<dimension>[a-z_]+)\.csv" if self.dimensions else r"\.csv"
            return re.compile(rf"^{head}{pkg}_{product}(?P<month>[0-9]{{6}}){tail}$")
        # Account-level archives; earnings may carry extra adjustment files.
        return re.compile(rf"^{head}(?P<month>[0-9]{{6}})(?:[^/]*)\.zip$")

    def list_prefix(self, package_name: str | None) -> str:
        """Object prefix to list under."""
        base = self.directory + self.file_prefix
        if self.per_package and package_name:
            return f"{base}{package_name}_"
        return base


_STATS_DIMS = ("app_version", "carrier", "country", "device", "language", "os_version")
_ACQ_DIMS = ("channel", "country", "play_country", "play_search", "utm_tagged")
_ACQ_ENDED = "Google stopped publishing this report after August 2021."

FAMILIES: dict[str, ReportFamily] = {
    f.kind: f
    for f in (
        ReportFamily(
            "installs",
            "stats/installs/",
            "installs_",
            _STATS_DIMS,
            per_package=True,
            description="Daily device/user installs, uninstalls, upgrades and current installs.",
        ),
        ReportFamily(
            "ratings",
            "stats/ratings/",
            "ratings_",
            _STATS_DIMS,
            per_package=True,
            description="Daily and total average rating.",
        ),
        ReportFamily(
            "crashes",
            "stats/crashes/",
            "crashes_",
            ("app_version", "device", "os_version"),
            per_package=True,
            description="Daily crash and ANR counts (raw counts, not the vitals rates).",
        ),
        ReportFamily(
            "store_performance",
            "stats/store_performance/",
            "store_performance_",
            ("country", "traffic_source"),
            per_package=True,
            description=(
                "Store listing visitors, acquisitions and conversion rate; the "
                "traffic_source breakdown carries Search term, UTM source and UTM campaign."
            ),
        ),
        ReportFamily(
            "subscriptions",
            "financial-stats/subscriptions/",
            "subscriptions_",
            ("country",),
            per_package=True,
            has_product_id=True,
            description="New, canceled and active subscriptions per product and country.",
        ),
        ReportFamily(
            "retained_installers",
            "acquisition/retained_installers/",
            "retained_installers_",
            _ACQ_DIMS,
            per_package=True,
            description="Visitors, installers and 1/7/15/30-day retention by channel.",
            discontinued=_ACQ_ENDED,
        ),
        ReportFamily(
            "buyers_7d",
            "acquisition/buyers_7d/",
            "buyers_7d_",
            _ACQ_DIMS,
            per_package=True,
            description="Installers who bought within 7 days, by channel.",
            discontinued=_ACQ_ENDED,
        ),
        ReportFamily(
            "reviews",
            "reviews/",
            "reviews_",
            (),
            per_package=True,
            description="Every review with text for the month, going back years.",
        ),
        ReportFamily(
            "earnings",
            "earnings/",
            "earnings_",
            (),
            per_package=False,
            archive=True,
            description="Account-wide transactions in merchant currency (zip).",
        ),
        ReportFamily(
            "sales",
            "sales/",
            "salesreport_",
            (),
            per_package=False,
            archive=True,
            description="Account-wide estimated sales orders in buyer currency (zip).",
        ),
    )
}

STATS_KINDS = (
    "installs",
    "ratings",
    "crashes",
    "store_performance",
    "subscriptions",
    "retained_installers",
    "buyers_7d",
)
FINANCIAL_KINDS = ("earnings", "sales")


def family(kind: str) -> ReportFamily:
    """Look up a family, with the valid kinds in the error."""
    try:
        return FAMILIES[kind]
    except KeyError:
        raise ReportError(
            f"Unknown report kind {kind!r}. Use one of: {', '.join(FAMILIES)}."
        ) from None


def known_prefixes() -> tuple[str, ...]:
    """Every family directory: object reads are confined to these."""
    return tuple(sorted({f.directory for f in FAMILIES.values()}))


def is_known_object(name: str) -> bool:
    """True when ``name`` is a plain object path under a known report directory."""
    if not name or "\x00" in name or name.startswith("/") or "/../" in f"/{name}/":
        return False
    return name.startswith(known_prefixes())


# --- Bucket and month ----------------------------------------------------------


def normalize_bucket(raw: str | None) -> str:
    """Strip ``gs://`` and slashes; accept only Play report bucket names."""
    cleaned = (raw or "").strip().removeprefix("gs://").strip("/")
    if not cleaned:
        raise ReportError(
            "No Play reports bucket is configured. In Play Console open Download "
            "reports and click 'Copy Cloud Storage URI' (it looks like "
            "gs://pubsite_prod_rev_0123456789), then set PLAY_STORE_GCS_BUCKET to it "
            "or pass bucket=."
        )
    if not _BUCKET_RE.fullmatch(cleaned):
        raise ReportError(
            f"{cleaned[:80]!r} is not a Play reports bucket; expected a name like "
            "pubsite_prod_rev_0123456789 (from Play Console 'Copy Cloud Storage URI')."
        )
    return cleaned


def normalize_month(month: str) -> str:
    """'2026-07' or '202607' -> '202607'."""
    m = _MONTH_RE.fullmatch((month or "").strip())
    if not m or not 1 <= int(m.group(2)) <= 12 or not 2000 <= int(m.group(1)) <= 2999:
        raise ReportError(f"Invalid month {str(month)[:20]!r}; use 'YYYY-MM', e.g. '2026-07'.")
    return m.group(1) + m.group(2)


def month_bounds(ym: str) -> tuple[date, date]:
    """First and last day of a YYYYMM month."""
    year, mon = int(ym[:4]), int(ym[4:])
    first = date(year, mon, 1)
    nxt = date(year + (mon == 12), mon % 12 + 1, 1)
    return first, nxt - timedelta(days=1)


def expected_availability(kind: str, ym: str, today: date) -> dict[str, Any]:
    """What the help page says about when this month's data can exist."""
    first, last = month_bounds(ym)
    if first > today:
        return {"status": "future", "note": f"{ym[:4]}-{ym[4:]} has not started yet."}
    if kind in FINANCIAL_KINDS:
        if kind == "earnings":
            due = date(last.year + (last.month == 12), last.month % 12 + 1, EARNINGS_PUBLISH_DAY)
            if today < due:
                return {
                    "status": "not_published_yet",
                    "expected_by": due.isoformat(),
                    "note": "Earnings are typically available by the 5th of the following month.",
                }
            return {
                "status": "should_exist",
                "note": "Earnings may also get later adjustment files for the same month.",
            }
        return {"status": "low_latency", "note": "Estimated sales are updated with low latency."}
    complete_after = last + timedelta(days=STATS_LAG_DAYS)
    if today <= complete_after:
        return {
            "status": "filling_in",
            "complete_after": complete_after.isoformat(),
            "note": "Data is posted within 3 to 7 days, so recent days may be missing.",
        }
    return {"status": "should_be_complete"}


# --- Object names ----------------------------------------------------------------


def parse_object_name(name: str, package_name: str | None = None) -> dict[str, Any] | None:
    """Identify which family, month and dimension an object holds; None if unknown."""
    for fam in FAMILIES.values():
        if not name.startswith(fam.directory + fam.file_prefix):
            continue
        m = fam.name_pattern(package_name).fullmatch(name)
        if not m:
            continue
        groups = m.groupdict()
        out: dict[str, Any] = {"kind": fam.kind, "month": groups["month"]}
        if groups.get("dimension"):
            out["dimension"] = groups["dimension"]
        if groups.get("product_id"):
            out["product_id"] = groups["product_id"]
        return out
    return None


# --- Decoding --------------------------------------------------------------------

_UTF16_BOMS = (b"\xff\xfe", b"\xfe\xff")
_UTF8_BOM = b"\xef\xbb\xbf"


def decode_report_bytes(data: bytes) -> str:
    """Decode a report: UTF-16 (the help page's encoding) or UTF-8."""
    try:
        if data.startswith(_UTF16_BOMS):
            return data.decode("utf-16")
        if data.startswith(_UTF8_BOM):
            return data.decode("utf-8-sig")
        head = data[:512]
        if head and head.count(b"\x00") > len(head) // 4:
            # Dense NULs: 16-bit code units without a BOM.
            return data.decode("utf-16-be" if head[:1] == b"\x00" else "utf-16-le")
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ReportError(
            f"Report is neither valid UTF-16 nor UTF-8 ({exc.reason} at byte {exc.start})."
        ) from None


def extract_csv_from_zip(data: bytes, max_bytes: int | None = None) -> list[tuple[str, bytes]]:
    """CSV members of a zip archive, with member-count and size caps.

    ``max_bytes`` (default MAX_DECOMPRESSED_BYTES) bounds the decompressed
    total across all members.
    """
    limit = MAX_DECOMPRESSED_BYTES if max_bytes is None else max_bytes
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ReportError(f"Not a valid zip archive: {exc}") from None
    with archive:
        infos = [i for i in archive.infolist() if not i.is_dir()]
        if len(infos) > MAX_ZIP_MEMBERS:
            raise ReportError(
                f"Zip has {len(infos)} members; refusing more than {MAX_ZIP_MEMBERS}."
            )
        out: list[tuple[str, bytes]] = []
        budget = limit
        for info in infos:
            if not info.filename.lower().endswith(".csv"):
                continue
            if info.file_size > budget:
                raise ReportError(f"Zip member {info.filename[:80]!r} expands past {limit} bytes.")
            try:
                with archive.open(info) as member:
                    # Read one byte past the budget: the declared size can lie.
                    chunk = member.read(budget + 1)
            except (
                zipfile.BadZipFile,
                zlib.error,
                EOFError,
                NotImplementedError,
                RuntimeError,
                OSError,
            ) as exc:
                raise ReportError(
                    f"Could not read zip member {info.filename[:80]!r}: {exc}"
                ) from None
            if len(chunk) > budget:
                raise ReportError(f"Zip member {info.filename[:80]!r} expands past {limit} bytes.")
            budget -= len(chunk)
            out.append((info.filename, chunk))
    if not out:
        raise ReportError("Zip archive contains no .csv file.")
    return out


def normalize_header(name: str) -> str:
    """'Amount (Merchant Currency)' -> 'amount_merchant_currency'."""
    return re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")


def read_csv(text: str) -> tuple[list[str], Iterator[dict[str, str]]]:
    """Normalized headers and a row iterator (rows keyed by normalized header)."""
    reader = csv.reader(io.StringIO(text, newline=""))
    try:
        raw_header = next(reader)
    except StopIteration:
        return [], iter(())
    except csv.Error as exc:
        raise ReportError(f"Malformed CSV header: {exc}") from None
    keys = [normalize_header(h) for h in raw_header]

    def rows() -> Iterator[dict[str, str]]:
        try:
            for values in reader:
                if not any(v.strip() for v in values):
                    continue
                yield {
                    k: (values[i].strip() if i < len(values) else "") for i, k in enumerate(keys)
                }
        except csv.Error as exc:
            raise ReportError(f"Malformed CSV at line {reader.line_num}: {exc}") from None

    return keys, rows()


def require_columns(headers: list[str], wanted: dict[str, str], *, source: str) -> None:
    """Raise listing the available headers when a needed column is absent."""
    missing = [label for label, key in wanted.items() if key not in headers]
    if missing:
        raise ReportError(
            f"{source}: missing column(s) {', '.join(missing)}. Available headers: "
            f"{', '.join(headers)}. Google may have renamed them; see {DOCS_URL}."
        )


def parse_number(value: str | None) -> float | None:
    """A numeric cell: thousands separators and % tolerated; blanks are None."""
    if value is None:
        return None
    cleaned = value.strip().replace(",", "").removesuffix("%")
    if not cleaned or cleaned in {"-", "N/A", "NA"}:
        return None
    try:
        number = float(cleaned)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


# --- Aggregation -----------------------------------------------------------------

_DATE_KEY = "date"
_PACKAGE_KEY = "package_name"
_PLACEHOLDERS = frozenset({"", "-", "N/A", "NA"})


def is_blank(cell: str | None) -> bool:
    """Empty or a placeholder ("-", "N/A"): no value, but not a non-number."""
    return cell is None or cell.strip() in _PLACEHOLDERS


@dataclass
class _Stat:
    """One numeric column: row-level sum/min/max and per-day totals."""

    total: float = 0.0
    count: int = 0
    minimum: float = math.inf
    maximum: float = -math.inf
    by_day: dict[str, float] = field(default_factory=dict)

    def add(self, value: float, day: str) -> None:
        self.total += value
        self.count += 1
        self.minimum = min(self.minimum, value)
        self.maximum = max(self.maximum, value)
        if day:
            self.by_day[day] = self.by_day.get(day, 0.0) + value

    def as_dict(self) -> dict[str, Any]:
        days = sorted(self.by_day)
        return {
            "sum": round(self.total, 6),
            "mean": round(self.total / self.count, 6),
            "min": self.minimum,
            "max": self.maximum,
            "values": self.count,
            "first_day": days[0] if days else None,
            "first_day_total": round(self.by_day[days[0]], 6) if days else None,
            "last_day": days[-1] if days else None,
            "last_day_total": round(self.by_day[days[-1]], 6) if days else None,
        }


@dataclass
class _StatsAcc:
    headers: list[str]
    group_key: str | None
    max_rows: int
    numeric: set[str] = field(default_factory=set)
    stats: dict[str, _Stat] = field(default_factory=dict)
    groups: dict[str, dict[str, list[float]]] = field(default_factory=dict)
    sample: list[dict[str, str]] = field(default_factory=list)
    row_count: int = 0
    other_package: int = 0

    def __post_init__(self) -> None:
        self.numeric = {h for h in self.headers if h != _DATE_KEY}

    def add(self, row: dict[str, str]) -> None:
        self.row_count += 1
        day = row.get(_DATE_KEY, "")
        if len(self.sample) < self.max_rows:
            self.sample.append(row)
        for key in list(self.numeric):
            cell = row.get(key, "")
            if is_blank(cell):
                continue
            value = parse_number(cell)
            if value is None:
                self.numeric.discard(key)
                self.stats.pop(key, None)
                continue
            self.stats.setdefault(key, _Stat()).add(value, day)
            if self.group_key is not None and key != self.group_key:
                bucket = self.groups.setdefault(row.get(self.group_key, "") or "(blank)", {})
                acc = bucket.setdefault(key, [0.0, 0.0])
                acc[0] += value
                acc[1] += 1


def summarize_stats(
    text: str,
    *,
    source: str,
    package_name: str | None = None,
    group_by: str | None = None,
    max_rows: int = 100,
    max_groups: int = 50,
) -> dict[str, Any]:
    """Header-driven summary of a stats CSV.

    A column is numeric when every non-blank cell parses as a number ("-"
    and "N/A" count as blank). Per numeric column: row-level sum, mean, min
    and max, and the total of all rows on the first and on the last day.
    Daily counts want ``sum``; "Current"/"Total" snapshots want
    ``last_day_total`` (the sum over that day's rows, e.g. all countries).
    Averages and rates cannot be added up: read them per row, or use the
    per-group ``mean`` (unweighted) that ``group_by`` gives next to ``sum``.

    With ``package_name``, rows whose Package Name column names another app
    are left out and counted in ``rows_other_package``.
    """
    headers, rows = read_csv(text)
    group_key = normalize_header(group_by) if group_by else None
    if group_key is not None and group_key not in headers:
        raise ReportError(
            f"{source}: no column {group_by!r} to group by. Available headers: {', '.join(headers)}."
        )
    acc = _StatsAcc(headers, group_key, max_rows)
    check_package = package_name is not None and _PACKAGE_KEY in headers
    for row in rows:
        if check_package and row.get(_PACKAGE_KEY, "") != package_name:
            acc.other_package += 1
            continue
        acc.add(row)
    numeric_cols = [h for h in headers if h in acc.stats]
    days = sorted({d for st in acc.stats.values() for d in st.by_day})
    result: dict[str, Any] = {
        "columns": headers,
        "numeric_columns": numeric_cols,
        "row_count": acc.row_count,
        "rows_other_package": acc.other_package,
        "date_range": [days[0], days[-1]] if days else None,
        "aggregates": {k: acc.stats[k].as_dict() for k in numeric_cols},
        "rows": acc.sample,
        "rows_truncated": acc.row_count > len(acc.sample),
    }
    if group_key is not None:
        result.update(_group_result(acc, group_key, numeric_cols, max_groups))
    return result


def _group_result(
    acc: _StatsAcc, group_key: str, numeric_cols: list[str], max_groups: int
) -> dict[str, Any]:
    """Per group and column: sum (for counts) and mean (for rates/averages)."""
    order_key = next((k for k in numeric_cols if k != group_key), None)

    def _order(kv: tuple[str, dict[str, list[float]]]) -> float:
        cell = kv[1].get(order_key or "")
        return -abs(cell[0]) if cell else 0.0

    ordered = sorted(acc.groups.items(), key=_order)
    return {
        "group_by": group_key,
        "groups": [
            {
                group_key: name,
                **{
                    k: {"sum": round(v[0], 6), "mean": round(v[0] / v[1], 6), "rows": int(v[1])}
                    for k, v in vals.items()
                    if k in acc.stats
                },
            }
            for name, vals in ordered[:max_groups]
        ],
        "group_count": len(acc.groups),
        "groups_truncated": len(acc.groups) > max_groups,
    }


def belongs_to_package(package_id: str, package_name: str) -> bool:
    """Exact package match (``Package ID`` holds the package name)."""
    return package_id.strip() == package_name


_EARNINGS_COLS = {
    "Amount (Merchant Currency)": "amount_merchant_currency",
    "Merchant Currency": "merchant_currency",
    "Transaction Type": "transaction_type",
    "Package ID": "package_id",
}
_SALES_COLS = {
    "Charged Amount": "charged_amount",
    "Currency of Sale": "currency_of_sale",
    "Financial Status": "financial_status",
    "Package ID": "package_id",
}


def summarize_financial(
    kind: str, members: list[tuple[str, str]], *, package_name: str | None, max_groups: int = 50
) -> dict[str, Any]:
    """Aggregate earnings or sales CSVs. Totals stay per currency; no buyer data.

    Earnings: ``Amount (Merchant Currency)`` by ``Merchant Currency``, and by
    ``Transaction Type`` within each currency. Sales: ``Charged Amount`` (buyer
    currency) by ``Currency of Sale``, and by ``Financial Status``.
    """
    cols = _EARNINGS_COLS if kind == "earnings" else _SALES_COLS
    amount_key, currency_key, split_key, pkg_key = cols.values()
    by_currency: dict[str, float] = {}
    by_split: dict[str, dict[str, float]] = {}
    by_package: dict[str, dict[str, float]] = {}
    package_rows: dict[str, int] = {}
    rows_used = 0
    rows_skipped = 0
    for source, text in members:
        headers, rows = read_csv(text)
        require_columns(headers, cols, source=source)
        for row in rows:
            pkg = row.get(pkg_key, "")
            if package_name and not belongs_to_package(pkg, package_name):
                continue
            amount = parse_number(row.get(amount_key))
            if amount is None:
                rows_skipped += 1
                continue
            currency = row.get(currency_key) or "unknown"
            split = row.get(split_key) or "(blank)"
            rows_used += 1
            by_currency[currency] = by_currency.get(currency, 0.0) + amount
            per = by_split.setdefault(currency, {})
            per[split] = per.get(split, 0.0) + amount
            if not package_name:
                app = by_package.setdefault(pkg or "(blank)", {})
                app[currency] = app.get(currency, 0.0) + amount
                package_rows[pkg or "(blank)"] = package_rows.get(pkg or "(blank)", 0) + 1

    def _r(d: dict[str, float]) -> dict[str, float]:
        return {k: round(v, 6) for k, v in sorted(d.items())}

    split_label = "by_transaction_type" if kind == "earnings" else "by_financial_status"
    result: dict[str, Any] = {
        "amount_column": next(iter(cols)),
        "rows_counted": rows_used,
        "rows_without_amount": rows_skipped,
        "totals_by_currency": _r(by_currency),
        split_label: {cur: _r(v) for cur, v in sorted(by_split.items())},
        "note": "Totals are per currency and never summed across currencies.",
    }
    if not package_name:
        # Ranked by transaction count: amounts in different currencies cannot
        # be compared without exchange rates.
        ranked = sorted(by_package.items(), key=lambda kv: (-package_rows[kv[0]], kv[0]))
        result["by_package"] = {k: _r(v) for k, v in ranked[:max_groups]}
        result["package_count"] = len(by_package)
        result["packages_truncated"] = len(by_package) > max_groups
    return result


_REVIEW_FIELDS = (
    "review_submit_date_and_time",
    "star_rating",
    "reviewer_language",
    "device",
    "app_version_code",
    "app_version_name",
    "review_title",
    "review_text",
    "developer_reply_date_and_time",
    "developer_reply_text",
    "review_link",
)


def summarize_reviews(
    text: str,
    *,
    source: str,
    min_rating: int | None = None,
    max_rating: int | None = None,
    max_rows: int = 100,
) -> dict[str, Any]:
    """Rating distribution and the newest reviews of a month's reviews CSV."""
    headers, rows = read_csv(text)
    require_columns(headers, {"Star Rating": "star_rating"}, source=source)
    distribution: dict[str, int] = {}
    kept: list[dict[str, str]] = []
    total = 0
    with_text = 0
    replied = 0
    matched = 0
    for row in rows:
        total += 1
        rating = parse_number(row.get("star_rating"))
        star = int(rating) if rating is not None and rating.is_integer() else None
        key = str(star) if star is not None else "unknown"
        distribution[key] = distribution.get(key, 0) + 1
        if row.get("review_text"):
            with_text += 1
        if row.get("developer_reply_text"):
            replied += 1
        if min_rating is not None and (star is None or star < min_rating):
            continue
        if max_rating is not None and (star is None or star > max_rating):
            continue
        matched += 1
        kept.append({k: clean_text(row[k]) for k in _REVIEW_FIELDS if row.get(k)})
    kept.sort(key=lambda r: r.get("review_submit_date_and_time", ""), reverse=True)
    rated = [(int(k), n) for k, n in distribution.items() if k != "unknown"]
    rated_total = sum(n for _, n in rated)
    return {
        "review_count": total,
        "with_text": with_text,
        "with_developer_reply": replied,
        "rating_distribution": dict(sorted(distribution.items())),
        "average_rating": round(sum(s * n for s, n in rated) / rated_total, 4)
        if rated_total
        else None,
        "matched": matched,
        "reviews": kept[:max_rows],
        "reviews_truncated": matched > max_rows,
    }
