"""Google Play Developer API client."""

from __future__ import annotations

import contextlib
import functools
import http.client
import json
import os
import random
import re
import ssl
import tempfile
import threading
import time
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar
from urllib.parse import quote, urlsplit

import google.auth.exceptions
import google_auth_httplib2
import httplib2
import structlog
from google.oauth2 import (  # noqa: F401 — tests patch play_store_mcp.client.service_account.Credentials
    service_account,
)
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import HttpRequest, MediaFileUpload, MediaIoBaseDownload

from play_store_mcp.credentials import load_service_account_credentials
from play_store_mcp.errors import PlayStoreClientError
from play_store_mcp.failure_log import redact_url_tokens
from play_store_mcp.models import (
    AccessResult,
    Apk,
    AppDetails,
    AppImage,
    AppRecovery,
    AppRecoveryResult,
    BatchDeploymentResult,
    Bundle,
    DataSafetyResult,
    DeobfuscationFile,
    DeploymentResult,
    DeviceTierConfig,
    DownloadResult,
    ExpansionFile,
    ExternalTransaction,
    GeneratedApksDownload,
    Grant,
    ImageDeleteResult,
    InAppProduct,
    InAppProductActionResult,
    InternalAppSharingArtifact,
    Listing,
    ListingUpdateResult,
    OneTimeProduct,
    OneTimeProductActionResult,
    OneTimeProductOffer,
    OperationResult,
    Order,
    OrderLineItem,
    OrderRefundResult,
    ProductPurchase,
    ProductPurchaseActionResult,
    ProductPurchaseV2,
    Release,
    Review,
    ReviewReplyResult,
    SubscriptionActionResult,
    SubscriptionCatalogResult,
    SubscriptionOffer,
    SubscriptionProduct,
    SubscriptionPurchase,
    SystemApkVariant,
    TesterInfo,
    TrackInfo,
    TrackReleaseSummary,
    User,
    ValidationResult,
    VoidedPurchase,
)
from play_store_mcp.text_safety import clean_json, clean_optional, clean_text

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from googleapiclient._apis.androidpublisher.v3 import AndroidPublisherResource

logger = structlog.get_logger(__name__)

# API scopes required for Play Developer API
SCOPES = ["https://www.googleapis.com/auth/androidpublisher"]

# The fixed OAuth token endpoint Google issues in every service account JSON
# key. Enforced in _build_credentials_from_info to prevent a spoofed
# token_uri (e.g. from an untrusted per-request credential header) from
# being used as an SSRF primitive during credential refresh.
_ResultT = TypeVar("_ResultT", bound=OperationResult)
_ChangeT = TypeVar("_ChangeT")

# Retry configuration
MAX_RETRIES = 3
INITIAL_BACKOFF = 1.0  # seconds
MAX_BACKOFF = 32.0  # seconds
# No retry starts later than this after a call's first attempt, and no further
# page is fetched later than this after a listing's first page.
RETRY_BUDGET_SECONDS = 180.0
PAGING_BUDGET_SECONDS = 180.0

# Transport timeouts, in seconds. googleapiclient builds its own http with a
# 60s socket timeout when none is passed, which is far shorter than Play takes
# to answer an artifact upload: the client gives up first and raises "the read
# operation timed out", so a server-side 500 arrives looking like a network
# fault. Uploads therefore get their own, much longer transport.
DEFAULT_HTTP_TIMEOUT = 120.0
DEFAULT_UPLOAD_TIMEOUT = 1200.0
HTTP_TIMEOUT_ENV = "PLAY_STORE_MCP_HTTP_TIMEOUT"
UPLOAD_TIMEOUT_ENV = "PLAY_STORE_MCP_UPLOAD_TIMEOUT"
# Content types for release artifact uploads
_MIME_TYPE_AAB = "application/octet-stream"
_MIME_TYPE_APK = "application/vnd.android.package-archive"

# HTTP methods whose requests are safe to retry on an ambiguous server error
# (500/503): repeating them cannot create a duplicate side effect. Non-idempotent
# requests (POST: create, upload, acknowledge, consume, refund, revoke, defer,
# commit, ...) are only retried on 429 (throttled, so never applied).
_IDEMPOTENT_HTTP_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})
_SAFE_HTTP_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# POSTs that only read or calculate.
_READING_POSTS = frozenset(
    {
        "androidpublisher.monetization.convertRegionPrices",
        "androidpublisher.monetization.onetimeproducts.purchaseOptions.offers.batchGet",
        "androidpublisher.monetization.subscriptions.basePlans.offers.batchGet",
    }
)

# Failures that never produced an HTTP response, typically a pooled keep-alive
# connection that Google closed while idle (BrokenPipeError, ConnectionResetError,
# SSL EOF). TransportError is the same failure during an access-token refresh.
_TRANSPORT_ERRORS: tuple[type[Exception], ...] = (
    ConnectionError,
    ssl.SSLError,
    TimeoutError,
    http.client.HTTPException,
    google.auth.exceptions.TransportError,
)
# Every way a request can fail without an HTTP answer, adding no network, no DNS
# and a refused token refresh. Not worth repeating, but handled the same where a
# caller has something better to return than the error.
_NETWORK_ERRORS: tuple[type[Exception], ...] = (
    OSError,
    http.client.HTTPException,
    httplib2.HttpLib2Error,
    google.auth.exceptions.GoogleAuthError,
)

_LOOKUP_ERRORS: tuple[type[Exception], ...] = (PlayStoreClientError, *_NETWORK_ERRORS)

# What ``edits.commit`` does when the app has changes in review. Unset, the
# parameter is not sent and Google's default applies (cancel that review and
# submit everything).
CHANGES_IN_REVIEW_ENV = "PLAY_STORE_MCP_CHANGES_IN_REVIEW"
_CHANGES_IN_REVIEW_BEHAVIORS = {
    "cancel": "CANCEL_IN_REVIEW_AND_SUBMIT",
    "error": "ERROR_IF_IN_REVIEW",
}


def changes_in_review_behavior() -> str | None:
    """``changesInReviewBehavior`` for ``edits.commit``, or None to not send it.

    ``cancel`` and ``error`` are case-insensitive. Any other value counts as
    ``error``: the reason to set the variable is to protect a review, so a typo
    must not cancel one.
    """
    raw = os.environ.get(CHANGES_IN_REVIEW_ENV, "").strip()
    if not raw:
        return None
    behavior = _CHANGES_IN_REVIEW_BEHAVIORS.get(raw.lower())
    if behavior is None:
        logger.warning(
            "Unrecognized changes-in-review setting; refusing commits while a change is in review",
            env=CHANGES_IN_REVIEW_ENV,
        )
        return _CHANGES_IN_REVIEW_BEHAVIORS["error"]
    return behavior


# After a rejection, Google commits an edit only with ``changesNotSentForReview``.
# The changes then wait until somebody sends them for review in the Play Console.
# Google refuses the parameter in every other state, so it is sent only when
# Google asks for it, and only if the operator allowed that.
NOT_SENT_FOR_REVIEW_ENV = "PLAY_STORE_MCP_NOT_SENT_FOR_REVIEW"
NOT_SENT_NOTICE = (
    "Saved, but NOT sent for review, so users do not get it yet. Open Publishing overview in "
    "the Play Console and send the changes for review."
)
# Notices about the running tool call, or None outside of one. The list is
# shared with the worker thread that runs the tool.
review_notices: ContextVar[list[str] | None] = ContextVar("review_notices", default=None)


def not_sent_for_review_allowed() -> bool:
    """Whether PLAY_STORE_MCP_NOT_SENT_FOR_REVIEW is on (default off)."""
    value = os.environ.get(NOT_SENT_FOR_REVIEW_ENV, "")
    return value.strip().lower() in {"1", "true", "yes", "on"}


# What subscriptionsv2 adds about a subscription that is not simply active
_SUBSCRIPTION_STATE_CONTEXTS = (
    "canceledStateContext",
    "pausedStateContext",
    "onHoldStateContext",
    "inGracePeriodStateContext",
)

# The developer's declaration about an uploaded image (edits.images.upload)
_AI_GENERATED = {
    True: "aiGeneratedStateAiGeneratedDeveloperAttested",
    False: "aiGeneratedStateNotAiGenerated",
}

# Revocation contexts for subscription refunds (Purchases.subscriptionsv2.revoke)
_REVOCATION_CONTEXTS: dict[str, dict[str, dict]] = {
    "full": {"fullRefund": {}},
    "prorated": {"proratedRefund": {}},
    "item": {"itemBasedRefund": {}},
}


__all__ = ["PlayStoreClient", "PlayStoreClientError"]


def _parse_timestamp(value: dict[str, Any] | None) -> datetime | None:
    """Parse a protobuf Timestamp {seconds, nanos} to datetime, or None."""
    if not value:
        return None
    seconds = value.get("seconds")
    if seconds is None:
        return None
    try:
        nanos = int(value.get("nanos", 0) or 0)
        return datetime.fromtimestamp(int(seconds) + nanos / 1_000_000_000, tz=UTC)
    except (TypeError, ValueError, OSError):
        return None


def _parse_rfc3339(value: str | None) -> datetime | None:
    """Parse an RFC3339 timestamp string (e.g. "2024-10-02T15:01:23Z") to datetime.

    The subscriptions v2 API returns RFC3339 strings rather than the protobuf
    {seconds, nanos} form handled by ``_parse_timestamp``.
    """
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _parse_millis(value: Any) -> datetime | None:
    """Parse milliseconds since the epoch (a string in the API) to datetime, or None."""
    return datetime.fromtimestamp(int(value) / 1000, tz=UTC) if value else None


def _utc_time(name: str, value: str) -> tuple[datetime, bool]:
    """An RFC3339 time or a date as UTC, and whether it was only a date."""
    text = value.strip()
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as e:
        raise PlayStoreClientError(
            f"{name} must be a date or an RFC3339 time, e.g. 2026-12-01 or 2026-12-01T08:00:00Z"
        ) from e
    moment = moment.astimezone(UTC) if moment.tzinfo else moment.replace(tzinfo=UTC)
    return moment, re.fullmatch(r"\d{4}-?\d{2}-?\d{2}", text) is not None


def _voided_window(start_time: str, end_time: str) -> tuple[str | None, str | None]:
    """startTime and endTime in ms for voidedpurchases.list, which reaches back 30 days.

    None leaves Google's default: 30 days ago, and now. A date means the whole
    day in UTC. Google refuses an end in the future, so that becomes now.
    """
    now = datetime.now(UTC)
    # A minute less than 30 days: the limit moves while the request travels.
    oldest = now - timedelta(days=30) + timedelta(minutes=1)
    start, end = oldest, now
    if start_time.strip():
        start, is_date = _utc_time("start_time", start_time)
        if start + (timedelta(days=1) if is_date else timedelta(minutes=5)) < oldest:
            raise PlayStoreClientError("start_time is too old: Google keeps 30 days")
        start = max(start, oldest)
    if end_time.strip():
        end, is_date = _utc_time("end_time", end_time)
        end = min(end + timedelta(days=1 if is_date else 0), now)
    if start >= end:
        raise PlayStoreClientError(
            "The period is empty: start_time must be before end_time and in the past, "
            "and end_time within the last 30 days"
        )
    return (
        str(int(start.timestamp() * 1000)) if start_time.strip() else None,
        str(int(end.timestamp() * 1000)) if end < now else None,
    )


def _money_micros(money: dict[str, Any]) -> int | None:
    """A Money resource in micros, or None if there is none. Google omits zero parts."""
    if not money:
        return None
    return int(money.get("units", 0)) * 1_000_000 + int(money.get("nanos", 0)) // 1000


def _parse_review(review_data: dict[str, Any]) -> Review | None:
    """Parse a Reviews API resource into a Review, or None if it has no user comment."""
    user_comment = None
    dev_comment = None
    for comment in review_data.get("comments", []):
        if "userComment" in comment:
            user_comment = comment["userComment"]
        if "developerComment" in comment:
            dev_comment = comment["developerComment"]

    if not user_comment:
        return None

    return Review(
        review_id=review_data.get("reviewId", ""),
        author_name=clean_text(review_data.get("authorName", "Anonymous")),
        star_rating=user_comment.get("starRating", 0),
        comment=clean_text(user_comment.get("text", "")),
        language=user_comment.get("reviewerLanguage", "en"),
        device=user_comment.get("device"),
        android_version=user_comment.get("androidOsVersion"),
        app_version_code=user_comment.get("appVersionCode"),
        app_version_name=user_comment.get("appVersionName"),
        last_modified=_parse_timestamp(user_comment.get("lastModified")),
        developer_reply=clean_optional(dev_comment.get("text")) if dev_comment else None,
        developer_reply_time=(
            _parse_timestamp(dev_comment.get("lastModified")) if dev_comment else None
        ),
        original_text=clean_optional(user_comment.get("originalText")),
        thumbs_up_count=user_comment.get("thumbsUpCount"),
        thumbs_down_count=user_comment.get("thumbsDownCount"),
        device_metadata=user_comment.get("deviceMetadata"),
    )


def _split_review_page(response: Any) -> tuple[list[dict[str, Any]], str | None]:
    """Reviews and next page token of a reviews.list body; ValueError if mis-shaped."""
    if isinstance(response, dict):
        reviews = response.get("reviews") or []
        paging = response.get("tokenPagination") or {}
        if (
            isinstance(reviews, list)
            and all(isinstance(review, dict) for review in reviews)
            and isinstance(paging, dict)
        ):
            return reviews, paging.get("nextPageToken") or None
    raise ValueError("malformed reviews.list response")


class ReviewList(list[Review]):
    """Reviews plus whether paging stopped before the last one."""

    truncated: bool = False
    warning: str | None = None

    def stop(self, reason: str, pages: int) -> None:
        """Mark the list incomplete: paging ended after ``pages`` pages."""
        self.truncated = True
        self.warning = f"Stopped after {pages} page(s), {len(self)} matching review(s): {reason}"


def _review_matches(
    review: Review,
    *,
    min_stars: int | None,
    max_stars: int | None,
    version_code: int | None,
    unreplied_only: bool,
) -> bool:
    """Client-side review filters (reviews.list has no server-side filtering)."""
    if min_stars is not None and review.star_rating < min_stars:
        return False
    if max_stars is not None and review.star_rating > max_stars:
        return False
    if version_code is not None and review.app_version_code != version_code:
        return False
    return not (unreplied_only and review.developer_reply)


# Package names are placed unescaped in resource paths.
_PACKAGE_NAME_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+")
# reviews.list pages: 10 x 100 reviews covers a week for most apps and uses
# at most 10 of the 200 hourly reviews GETs per call.
MAX_REVIEW_PAGES = 10


def _unsafe_track_name_reason(track: str) -> str | None:
    """Why ``track`` is unsafe to place in a resource path, or None if it is fine."""
    if not track or not track.strip():
        return "it is empty"
    if track in {".", ".."}:
        return "it is a dot segment"
    if any(ch in track for ch in "/?#%"):
        return "it contains /, ?, # or %"
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in track):
        return "it contains a control character"
    return None


def _validate_package_name(package_name: str) -> None:
    if not _PACKAGE_NAME_PATTERN.fullmatch(package_name):
        raise PlayStoreClientError(
            f"Invalid package name {package_name[:200]!r}: expected dot-separated segments "
            "that start with a letter (e.g. com.example.app)"
        )


def _validate_track_name(track: str) -> None:
    reason = _unsafe_track_name_reason(track)
    if reason:
        raise PlayStoreClientError(f"Invalid track name {track[:200]!r}: {reason}")


# Language tags and expansion file types are placed in resource paths.
_LANGUAGE_TAG_PATTERN = re.compile(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*")
MAX_RELEASE_NOTES_LENGTH = 500
_STANDARD_TRACKS = frozenset({"production", "beta", "alpha", "internal", "qa"})
_SUBSCRIPTION_FIELDS = frozenset(
    {
        "gracePeriod",
        "subscriptionPeriod",
        "subscriptionTaxesAndComplianceSettings",
        "trialPeriod",
    }
)
_IN_APP_PRODUCT_FIELDS = frozenset(
    {
        "defaultLanguage",
        "defaultPrice",
        "listings",
        "managedProductTaxesAndComplianceSettings",
        "packageName",
        "prices",
        "purchaseType",
        "sku",
        "status",
    }
)
_FORM_FACTOR_PREFIXES = {"DEFAULT": "", "WEAR": "wear:", "AUTOMOTIVE": "automotive:"}


def _validate_language(language: str, name: str = "language") -> None:
    if not _LANGUAGE_TAG_PATTERN.fullmatch(language):
        raise PlayStoreClientError(f"{name} must be a BCP-47 tag such as en-US or vi")


def _require_text(**values: str) -> None:
    """Refuse empty identifiers: in a resource path they would address something else."""
    for name, value in values.items():
        if not value.strip():
            raise PlayStoreClientError(f"{name} must not be empty")


_UNKNOWN_OUTCOME = "The change may have been applied: read the current state before trying again."


_LISTINGS_CHANGED = (
    "The listings changed after the preview, so nothing was deleted. Ask for a new preview."
)


@dataclass(frozen=True)
class ReleaseOptions:
    """What a new release can have besides its version, notes and percentage."""

    name: str = ""
    in_app_update_priority: int | None = None
    draft: bool = False
    countries: tuple[str, ...] = ()
    rest_of_world: bool = False

    def problem(self, track: str, rollout_percentage: float) -> str | None:
        """Why Google would refuse these options, or None."""
        priority = self.in_app_update_priority
        if priority is not None and not 0 <= priority <= 5:
            return "in_app_update_priority must be from 0 to 5"
        if self.draft and (rollout_percentage < 100 or self.countries):
            return (
                "A draft has no rollout_percentage or countries. Set them when you publish it, "
                "with update_rollout or in the Play Console"
            )
        if not self.countries:
            return "rest_of_world only goes with countries" if self.rest_of_world else None
        if not all(re.fullmatch(r"[A-Z]{2}", code) for code in self.countries):
            return "countries must be two-letter codes in capitals, e.g. VN"
        if track != "production" or rollout_percentage >= 100:
            return (
                "Google limits a release to countries only during a staged rollout on the "
                "production track (rollout_percentage below 100)"
            )
        return None

    def fields(self, rollout_percentage: float) -> dict[str, Any]:
        """Status, rollout and options as TrackRelease fields."""
        fields: dict[str, Any] = {"status": "completed"}
        if self.draft:
            fields = {"status": "draft"}
        elif rollout_percentage < 100:
            fields = {"status": "inProgress", "userFraction": rollout_percentage / 100.0}
        if self.name.strip():
            fields["name"] = self.name.strip()
        if self.in_app_update_priority is not None:
            fields["inAppUpdatePriority"] = self.in_app_update_priority
        if targeting := self.targeting():
            fields["countryTargeting"] = targeting
        return fields

    def targeting(self) -> dict[str, Any] | None:
        """The limit to certain countries as a CountryTargeting, or None."""
        if not self.countries:
            return None
        rest = {"includeRestOfWorld": True} if self.rest_of_world else {}
        return {"countries": list(self.countries), **rest}


_DEFAULT_RELEASE = ReleaseOptions()


def _versions(release: dict[str, Any]) -> set[int]:
    return {int(code) for code in release.get("versionCodes", [])}


def _newer_version(release: dict[str, Any], than: dict[str, Any]) -> int | None:
    """The version code that can make ``release`` newer than another one, or None.

    Any code can belong to a watch or to one processor type, so no single one tells the
    age. None means that every code is lower than its counterpart, shared codes aside.
    """
    own = sorted(_versions(release) - _versions(than))
    other = sorted(_versions(than) - _versions(release))
    if own and not other:
        return own[0]
    # Counted from the lowest and from the highest: one release can have more codes.
    pairs = [*zip(own, other, strict=False), *zip(own[::-1], other[::-1], strict=False)]
    return next((mine for mine, its in pairs if mine > its), None)


def _target_values(targeting: dict[str, Any] | None) -> dict[str, Any] | None:
    """An ApkTargeting or VariantTargeting without the values of the sibling APKs."""
    if targeting is None:
        return None
    return {key: value.get("value", []) for key, value in targeting.items()}


def _limit_text(targeting: dict[str, Any]) -> str:
    countries = ", ".join(targeting.get("countries", [])) or "some countries"
    rest = " and the rest of the world" if targeting.get("includeRestOfWorld") else ""
    return countries + rest


def _find_release(
    releases: list[dict[str, Any]], version_code: int, track: str
) -> dict[str, Any] | None:
    """The release of ``track`` with this version code, or None. Never a guess."""
    matching = [release for release in releases if version_code in _versions(release)]
    if len(matching) > 1:
        raise PlayStoreClientError(
            f"Version {version_code} is in more than one release of track {track}. Use a "
            "version code that only the intended release has, or the Play Console"
        )
    return matching[0] if matching else None


class _UnknownOutcomeError(PlayStoreClientError):
    """Google gave no clear answer to a write, so it may have taken effect."""

    def __init__(self, error: Exception) -> None:
        super().__init__(
            f"Google did not confirm the change ({_failure_reason(error)}). {_UNKNOWN_OUTCOME}"
        )


class MalformedAnswerError(http.client.HTTPException):
    """A successful answer that is not JSON, for example from a proxy on the way."""


# Failures before the request left this machine. A refused token refresh is one:
# it happens before the request, or after Google refused it with a 401.
_NEVER_SENT: tuple[type[Exception], ...] = (
    google.auth.exceptions.GoogleAuthError,
    httplib2.ServerNotFoundError,
    ConnectionRefusedError,
    ssl.SSLCertVerificationError,
)


def _failure_reason(error: Exception) -> str:
    """Google's reason, or what went wrong on the way to it."""
    if isinstance(error, HttpError):
        return str(error.reason)
    if isinstance(error, _NEVER_SENT):
        return f"{type(error).__name__}: {error}"
    return f"no answer, {type(error).__name__}"


def _outcome_unknown(error: BaseException) -> bool:
    """Whether a write that failed like this may still have taken effect."""
    if isinstance(error, HttpError):
        return int(error.resp.status) >= 500
    return isinstance(error, _NETWORK_ERRORS) and not isinstance(error, _NEVER_SENT)


def _takes_effect_at_once(request: Any) -> bool:
    """Whether ``request`` changes something by itself, not at the commit of an edit."""
    method_id = getattr(request, "methodId", None)
    return (
        isinstance(method_id, str)
        and request.method not in _SAFE_HTTP_METHODS
        and not method_id.startswith("androidpublisher.edits.")
        and method_id not in _READING_POSTS
    )


def _check_path(request: Any) -> None:
    """Refuse an id that would make ``request`` address another resource.

    The library escapes ids, but not an empty one or dots: deleting the image ""
    would go to the address that stands for all images.
    """
    uri = getattr(request, "uri", None)
    if not isinstance(uri, str):
        return
    segments = urlsplit(uri).path.split("/")[1:]
    # What follows a colon is the method (orders/<id>:refund); a colon in an id is escaped.
    if any(segment.partition(":")[0] in ("", ".", "..") for segment in segments):
        raise PlayStoreClientError("An id is empty, '.' or '..', so the request was not sent")


def _path_id(value: str, name: str) -> str:
    """``value`` if it can be one segment of a resource name.

    Resource names are sent without escaping: with "a@example.com#" as the user, a
    request to remove one grant would remove the user.
    """
    if not re.fullmatch(r"[^/?#%\\\s\x00-\x1f\x7f]+", value) or value in (".", ".."):
        raise PlayStoreClientError(f"{name} is empty or has characters that are not allowed")
    return value


def _user_name(developer_id: str, email: str) -> str:
    return f"developers/{_path_id(developer_id, 'developer_id')}/users/{_path_id(email, 'email')}"


def _grant_name(developer_id: str, email: str, package_name: str) -> str:
    _validate_package_name(package_name)
    return f"{_user_name(developer_id, email)}/grants/{package_name}"


def _external_transaction_name(package_name: str, transaction_id: str) -> str:
    _validate_package_name(package_name)
    transaction_id = _path_id(transaction_id, "external_transaction_id")
    return f"applications/{package_name}/externalTransactions/{transaction_id}"


def confine_upload_path(source_path: str) -> str:
    """Validate a local file the server is asked to READ and send to Google.

    With ``PLAY_STORE_MCP_UPLOAD_DIR`` set, the resolved path must stay inside
    it. Without it, uploads are allowed anywhere only for local (stdio) use:
    over an HTTP transport a remote caller could otherwise make the server
    read and exfiltrate any file it can access (e.g. as an "expansion file"),
    so HTTP mode requires the upload directory to be configured. Every client
    that uploads a local file goes through here.
    """
    base = os.environ.get("PLAY_STORE_MCP_UPLOAD_DIR", "").strip()
    src_real = os.path.realpath(source_path)
    if not base:
        if os.environ.get("PLAY_STORE_MCP_HTTP_MODE") == "1":
            raise PlayStoreClientError(
                "Uploads over an HTTP transport require PLAY_STORE_MCP_UPLOAD_DIR "
                "(the directory the server may read upload files from)"
            )
        return source_path
    base_real = os.path.realpath(base)
    try:
        within = os.path.commonpath([base_real, src_real]) == base_real
    except ValueError:
        within = False
    if not within:
        logger.warning("Blocked upload outside the allowed directory", allowed_dir=base_real)
        raise PlayStoreClientError("Upload file must be inside PLAY_STORE_MCP_UPLOAD_DIR")
    return src_real


@contextlib.contextmanager
def _write_errors(what: str) -> Iterator[None]:
    """Turn failures of a write into PlayStoreClientError."""
    try:
        yield
    except _UnknownOutcomeError:
        raise
    except (HttpError, *_NETWORK_ERRORS) as e:
        raise PlayStoreClientError(f"Failed to {what}: {_failure_reason(e)}") from e


def _timeout_from_env(env_var: str, default: float) -> float:
    """Read a positive timeout (seconds) from ``env_var``, falling back to ``default``."""
    raw = os.environ.get(env_var)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("Ignoring invalid timeout", env_var=env_var, default=default)
        return default
    if value <= 0:
        logger.warning("Ignoring non-positive timeout", env_var=env_var, default=default)
        return default
    return value


def _http_error_detail(error: HttpError) -> str:
    """Describe an ``HttpError`` with its status code kept in front.

    ``HttpError.reason`` on its own renders a Play 500 as "Internal error",
    which reads like a bad request. The status code is the one thing that
    separates "the artifact is rejected" (4xx) from "Play is failing" (5xx),
    so it belongs in every message a caller sees.
    """
    status = getattr(getattr(error, "resp", None), "status", None)
    reason = (getattr(error, "reason", None) or "").strip() or "no reason given"
    return f"HTTP {status}: {reason}" if status else reason


def _is_timeout_error(error: BaseException) -> bool:
    """Whether ``error`` is a client-side socket/TLS read timeout.

    httplib2 surfaces these as ``socket.timeout`` (an alias of ``TimeoutError``)
    or as ``ssl.SSLError("The read operation timed out")``, neither of which
    carries an HTTP status. A commit without a clear answer is not one: its
    change may be live, so it must keep its own message.
    """
    if isinstance(error, _UnknownOutcomeError):
        return False
    return isinstance(error, TimeoutError) or "timed out" in str(error).lower()


def _timeout_message(operation: str, timeout: float, error: BaseException) -> str:
    """Message for an upload that timed out before Play answered.

    Says explicitly that no HTTP status was received, so this is not read as a
    rejection of the artifact — that distinction is the whole diagnosis.
    """
    return (
        f"Timed out after {timeout:g}s waiting for Google Play to answer the {operation} "
        f"({error}). No HTTP status was received: this is a client-side timeout, not a "
        f"rejection of the artifact, and Play may have been processing it. The edit was "
        f"abandoned, so nothing was published. Raise {UPLOAD_TIMEOUT_ENV} (seconds) and "
        f"retry to see the real status."
    )


def _is_retryable_status(status: int, *, retry_server_errors: bool) -> bool:
    """Whether an HTTP error status should be retried.

    429 (rate limited) is always retryable: the request was throttled, not
    applied, so repeating it is safe for any HTTP method. 500/503 are retried
    only when ``retry_server_errors`` is set (idempotent requests), because the
    server may have already applied a non-idempotent request before erroring.
    """
    if status == 429:
        return True
    return retry_server_errors and status in (500, 503)


def _error_info_code(detail: Any) -> str | None:
    """The non-empty ``reason`` of a ``google.rpc.ErrorInfo`` detail, else None."""
    if not isinstance(detail, dict) or not str(detail.get("@type", "")).endswith("ErrorInfo"):
        return None
    code = detail.get("reason")
    return code if isinstance(code, str) and code else None


def _add_reason_codes(error: HttpError) -> None:
    """Append Google's machine-readable reason codes to ``error.reason``.

    ``HttpError.reason`` is only the error's ``message``; a code such as
    ``CHANGES_ALREADY_IN_REVIEW`` or ``SERVICE_DISABLED`` lives in
    ``error.details[].reason`` and would be dropped from every message built
    from ``reason``. Legacy ``error.errors[].reason`` codes are left out.
    """
    details = getattr(error, "error_details", None)
    reason = error.reason
    if not isinstance(details, list) or not isinstance(reason, str):
        return
    codes = dict.fromkeys(code for code in map(_error_info_code, details) if code)
    new = [code for code in codes if code not in reason]
    if new:
        error.reason = f"{reason} [{', '.join(new)}]".strip()


@contextlib.contextmanager
def _reconnect_after_failure(transport: Any) -> Iterator[None]:
    """Close ``transport``'s pooled connections if the block's connection fails.

    httplib2 re-raises a send-side socket error (BrokenPipeError on a
    connection Google closed while idle) without discarding that connection, so
    every later request on the transport would fail the same way. Closing the
    pool makes the retry, or the next call, reconnect. Hold the transport's
    lock: httplib2 is not thread-safe.
    """
    try:
        yield
    except _NETWORK_ERRORS as e:
        close = getattr(transport, "close", None)
        if callable(close):
            with contextlib.suppress(OSError):
                close()
            logger.warning("Connection failed; dropped pooled connections", error=type(e).__name__)
        raise


class _SentOnce:
    """An HTTP connection whose lost answer does not make httplib2 send again."""

    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)

    def getresponse(self) -> Any:
        try:
            return self._connection.getresponse()
        except (http.client.BadStatusLine, http.client.ResponseNotReady) as e:
            # httplib2 takes these as "stale connection, send again".
            raise ConnectionAbortedError("the connection closed without an answer") from e


class _Http(httplib2.Http):
    """httplib2, but it does not repeat a request that changes something.

    httplib2 repeats any request, a refund too, when the server closes the
    connection without an answer. For writes that is turned off, and they get a
    fresh connection, because one that was idle may be dead. ``_execute`` decides
    about repeating PUT and DELETE, so that it knows about the first attempt.
    """

    def _conn_request(
        self, conn: Any, request_uri: str, method: str, body: Any, headers: Any
    ) -> Any:
        if method.upper() not in _SAFE_HTTP_METHODS:
            conn.close()
            conn = _SentOnce(conn)
        return super()._conn_request(conn, request_uri, method, body, headers)


def _new_http(timeout: float) -> httplib2.Http:
    transport = _Http(timeout=timeout)
    # In an upload of several chunks 308 means "send the next one", not a redirect.
    transport.redirect_codes = transport.redirect_codes - {308}
    return transport


def _execute_once(request: Any, *, upload_http: Any = None) -> Any:
    """Send ``request`` once, over ``upload_http`` if given, else its own transport.

    googleapiclient does not check the body: it returns one that is not JSON as
    text, and as bytes if the method has no result, as a refund. From a write or an
    ordinary read that is an error here, unless it is empty. Downloads are GETs
    that return bytes.
    """
    transport = getattr(request, "http", None) if upload_http is None else upload_http
    with _reconnect_after_failure(transport):
        try:
            answer = request.execute(**({} if upload_http is None else {"http": upload_http}))
        except UnicodeDecodeError as e:
            raise MalformedAnswerError("malformed answer, not UTF-8") from e
        if isinstance(answer, bytes) and request.method not in _SAFE_HTTP_METHODS:
            answer = answer.decode(errors="replace")
            with contextlib.suppress(ValueError):
                answer = json.loads(answer)
        if isinstance(answer, str) and answer.strip():
            raise MalformedAnswerError("malformed answer, not JSON")
    return {} if isinstance(answer, str) else answer


def _send(request: Any, lock: threading.Lock, what: str, *, changes: bool) -> Any:
    """Send ``request`` with retries; failures become PlayStoreClientError.

    One that ``changes`` something is repeated only if Google refused it as one too
    many. Without a clear answer the error says that it may have been applied.
    """

    def send() -> Any:
        with lock:
            return _execute_once(request)

    try:
        return _run_with_backoff(send, retry_server_errors=not changes)
    except (HttpError, *_NETWORK_ERRORS) as e:
        if changes and _outcome_unknown(e):
            raise _UnknownOutcomeError(e) from e
        detail = _http_error_detail(e) if isinstance(e, HttpError) else _failure_reason(e)
        raise PlayStoreClientError(f"Failed to {what}: {detail}") from e


def _pages_in_budget(max_pages: int) -> Iterator[int]:
    """Page indexes up to ``max_pages``, ending early once the time budget is spent."""
    deadline = time.monotonic() + PAGING_BUDGET_SECONDS
    for page in range(max_pages):
        if page and time.monotonic() >= deadline:
            return
        yield page


def _is_retryable_error(
    error: BaseException, *, retry_server_errors: bool, retry_connection_errors: bool
) -> bool:
    """Whether a failed request should be repeated.

    A dropped connection may have dropped after Google applied the request, so
    it is retried on the same terms as a 5xx unless the caller says otherwise. A
    timeout is never retried: the wait was already minutes long.
    """
    if isinstance(error, HttpError):
        return _is_retryable_status(error.resp.status, retry_server_errors=retry_server_errors)
    return retry_connection_errors and not _is_timeout_error(error)


def _run_with_backoff(
    call: Callable[[], Any],
    *,
    retry_server_errors: bool = True,
    retry_connection_errors: bool | None = None,
) -> Any:
    """Run ``call`` with exponential-backoff retries on transient errors.

    ``retry_connection_errors`` defaults to ``retry_server_errors``. No retry
    starts once ``RETRY_BUDGET_SECONDS`` have passed since the first attempt.
    """
    if retry_connection_errors is None:
        retry_connection_errors = retry_server_errors
    retries = 0
    backoff = INITIAL_BACKOFF
    deadline = time.monotonic() + RETRY_BUDGET_SECONDS

    while retries < MAX_RETRIES:
        try:
            return call()
        except (HttpError, *_TRANSPORT_ERRORS) as e:
            if isinstance(e, HttpError):
                _add_reason_codes(e)
                e.uri = redact_url_tokens(str(e.uri))  # logs and results show the URL
            if not _is_retryable_error(
                e,
                retry_server_errors=retry_server_errors,
                retry_connection_errors=retry_connection_errors,
            ):
                raise
            retries += 1
            if retries >= MAX_RETRIES or time.monotonic() >= deadline:
                raise

            # Add jitter to prevent thundering herd
            sleep_time = backoff * (0.5 + random.random())  # noqa: S311 # nosec B311 — non-crypto jitter for retry backoff
            logger.warning(
                "API error, retrying",
                status=e.resp.status if isinstance(e, HttpError) else None,
                error=type(e).__name__,
                retry=retries,
                sleep=sleep_time,
            )
            time.sleep(sleep_time)
            backoff = min(backoff * 2, MAX_BACKOFF)

    # The loop above always returns or raises while MAX_RETRIES >= 1. This
    # guards against a misconfigured MAX_RETRIES so a call can never fall
    # through and implicitly return None.
    raise PlayStoreClientError(  # pragma: no cover - only reachable if MAX_RETRIES <= 0
        "Retry attempts exhausted without a result"
    )


def retry_with_backoff(func):  # type: ignore[no-untyped-def]
    """Decorator to retry a call on transient errors (429/500/503).

    For idempotent operations only (e.g. building the API service). Individual
    Play API requests go through ``PlayStoreClient._execute``, which decides
    whether to retry server errors based on the request's HTTP method.
    """

    @functools.wraps(func)
    def wrapper(*args, **kwargs):  # type: ignore[no-untyped-def]
        return _run_with_backoff(lambda: func(*args, **kwargs), retry_server_errors=True)

    return wrapper


class PlayStoreClient:
    """Client for interacting with Google Play Developer API."""

    def __init__(
        self,
        credentials_path: str | None = None,
        credentials_json: str | dict[str, Any] | None = None,
        application_name: str = "Play Store MCP Server",
        download_dir: str | None = None,
    ) -> None:
        """Initialize the Play Store client.

        Args:
            credentials_path: Path to service account JSON key.
                             Defaults to GOOGLE_APPLICATION_CREDENTIALS env var.
            credentials_json: JSON string or dictionary with service account credentials.
                             Defaults to GOOGLE_PLAY_STORE_CREDENTIALS env var.
            application_name: Application name for API requests.
            download_dir: Directory that download destinations are confined to.
                             Defaults to the PLAY_STORE_MCP_DOWNLOAD_DIR env var,
                             and to the current working directory when neither is
                             set. Downloads are always confined — a destination
                             that resolves outside this directory is rejected.
        """
        self._credentials_path = credentials_path or os.environ.get(
            "GOOGLE_APPLICATION_CREDENTIALS"
        )
        self._credentials_json = credentials_json or os.environ.get("GOOGLE_PLAY_STORE_CREDENTIALS")
        self._application_name = application_name
        self._download_dir = (
            download_dir
            if download_dir is not None
            else os.environ.get("PLAY_STORE_MCP_DOWNLOAD_DIR")
        )
        self._service: AndroidPublisherResource | None = None
        self._credentials: Any | None = None
        # A second transport, waiting far longer for a response, over which
        # artifact uploads are sent (see DEFAULT_UPLOAD_TIMEOUT).
        self._upload_http: Any | None = None
        # Serializes API I/O on this client's single (non-thread-safe) httplib2
        # transport. The shared fallback client is used across concurrent tool
        # worker threads; per-request header clients each get their own lock.
        # The upload transport is a separate httplib2 object, so it takes its
        # own lock: a 20-minute upload must not block every other call.
        self._http_lock = threading.Lock()
        self._upload_http_lock = threading.Lock()
        # Guards the check-then-build sequence in _get_service so concurrent
        # first calls (MCP tools dispatch to worker threads) don't each
        # redundantly resolve credentials and build() a service. Separate from
        # _http_lock since that guards the transport call itself, which this
        # never touches.
        self._service_lock = threading.Lock()
        self._logger = logger.bind(component="PlayStoreClient")

    # =========================================================================
    # Validation Helpers
    # =========================================================================

    def validate_package_name(self, package_name: str) -> list[ValidationResult]:
        """Validate package name format.

        Args:
            package_name: Package name to validate.

        Returns:
            List of validation errors (empty if valid).
        """
        errors: list[ValidationResult] = []

        if not package_name:
            errors.append(
                ValidationResult(
                    field="package_name",
                    message="Package name cannot be empty",
                    value=package_name,
                )
            )
            return errors

        # Check format: must contain at least one dot
        if "." not in package_name:
            errors.append(
                ValidationResult(
                    field="package_name",
                    message="Package name must contain at least one dot (e.g., com.example.app)",
                    value=package_name,
                )
            )

        # Check for invalid characters
        if not re.match(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$", package_name):
            errors.append(
                ValidationResult(
                    field="package_name",
                    message="Package name must start with lowercase letter and contain only lowercase letters, numbers, underscores, and dots",
                    value=package_name,
                )
            )

        return errors

    def validate_track(self, track: str) -> list[ValidationResult]:
        """Validate track name.

        Args:
            track: Track name to validate.

        Returns:
            List of validation errors (empty if valid).
        """
        errors: list[ValidationResult] = []
        valid_tracks = ["internal", "alpha", "beta", "production"]

        if track not in valid_tracks:
            errors.append(
                ValidationResult(
                    field="track",
                    message=f"Track must be one of: {', '.join(valid_tracks)}",
                    value=track,
                )
            )

        return errors

    def validate_listing_text(
        self,
        title: str | None = None,
        short_description: str | None = None,
        full_description: str | None = None,
    ) -> list[ValidationResult]:
        """Validate store listing text lengths.

        Args:
            title: App title (max 50 chars).
            short_description: Short description (max 80 chars).
            full_description: Full description (max 4000 chars).

        Returns:
            List of validation errors (empty if valid).
        """
        errors: list[ValidationResult] = []

        if title and len(title) > 50:
            errors.append(
                ValidationResult(
                    field="title",
                    message="Title must be 50 characters or less",
                    value=f"{len(title)} characters",
                )
            )

        if short_description and len(short_description) > 80:
            errors.append(
                ValidationResult(
                    field="short_description",
                    message="Short description must be 80 characters or less",
                    value=f"{len(short_description)} characters",
                )
            )

        if full_description and len(full_description) > 4000:
            errors.append(
                ValidationResult(
                    field="full_description",
                    message="Full description must be 4000 characters or less",
                    value=f"{len(full_description)} characters",
                )
            )

        return errors

    @retry_with_backoff
    def _get_service(self) -> AndroidPublisherResource:
        """Get or create the API service instance.

        Double-checked locking: MCP tools are plain ``def``s, so FastMCP
        dispatches concurrent tool calls to worker threads. Without the lock,
        two threads could both pass the first None-check before either
        assigns ``self._service``, each redundantly resolving credentials and
        calling ``build()``.
        """
        if self._service is not None:
            return self._service

        with self._service_lock:
            if self._service is not None:
                return self._service

            self._logger.info("Initializing Google Play Developer API client")

            try:
                # Shared loader (all five API clients): JSON / dict / path all
                # funnel through from_service_account_info with the token_uri
                # SSRF guard (upstream #147) as the single choke point.
                credentials = load_service_account_credentials(
                    credentials_json=self._credentials_json,
                    credentials_path=self._credentials_path,
                    scopes=SCOPES,
                    api_label="Play Developer API",
                )
                self._credentials = credentials

                # The transport is built here rather than left to googleapiclient's
                # own build_http(), whose 60s socket timeout is shorter than Play
                # takes to answer some calls.
                timeout = _timeout_from_env(HTTP_TIMEOUT_ENV, DEFAULT_HTTP_TIMEOUT)
                self._service = build(
                    "androidpublisher",
                    "v3",
                    http=google_auth_httplib2.AuthorizedHttp(credentials, http=_new_http(timeout)),
                    cache_discovery=False,
                )
                self._logger.info("API client initialized successfully", timeout=timeout)
                return self._service  # type: ignore[return-value]
            except Exception as e:
                if isinstance(e, PlayStoreClientError):
                    raise
                self._logger.exception("Failed to initialize API client", error=str(e))
                raise PlayStoreClientError(f"Failed to initialize API client: {e}") from e

    @staticmethod
    def _upload_timeout() -> float:
        """Read timeout (seconds) applied to artifact uploads."""
        return _timeout_from_env(UPLOAD_TIMEOUT_ENV, DEFAULT_UPLOAD_TIMEOUT)

    def _get_upload_http(self) -> Any | None:
        """Get or create the long-timeout transport used for artifact uploads.

        An upload request stays open while Play ingests and validates the
        artifact, which routinely outlasts the timeout that suits ordinary
        calls. Only the transport differs — the service (and its discovery
        document) is shared, and the request is sent over this http instead.

        Returns None when the service was injected rather than built here, so
        no credentials are available to authorize a second transport; the
        caller then falls back to the service's own http.
        """
        if self._upload_http is not None:
            return self._upload_http
        if self._credentials is None:
            return None

        timeout = self._upload_timeout()
        self._logger.info("Initializing upload transport", timeout=timeout)
        self._upload_http = google_auth_httplib2.AuthorizedHttp(
            self._credentials, http=_new_http(timeout)
        )
        return self._upload_http

    def _execute(
        self,
        request: Any,
        *,
        upload: bool = False,
        retry_ambiguous: bool | None = None,
        dry_run: bool = False,
    ) -> Any:
        """Execute a googleapiclient request with retry/backoff.

        All Play API calls go through here. 429 (rate limited) is always
        retried; 500/503 and dropped connections are retried only for
        idempotent HTTP methods, or with ``retry_ambiguous=True`` for a POST
        whose duplicate is harmless. A non-idempotent request (POST: create, upload, acknowledge, consume,
        refund, revoke, defer, commit, ...) is not retried on those, because
        the server may have already applied it and a retry could duplicate the
        side effect. Non-transient errors (e.g. 400/403/404) propagate to each
        caller's own ``except HttpError`` handling.

        Set ``upload`` for artifact uploads: the request is then sent over the
        long-timeout transport (under its own lock), so the client waits for
        Play's real answer instead of timing out and reporting a network fault
        for what was a server-side status.

        A write that takes effect at once raises ``_UnknownOutcomeError`` if any
        attempt ended without a clear answer. That includes a DELETE that is
        refused with "not found" because the attempt before it worked. Set
        ``dry_run`` for a request that only has Google check the change.
        """
        _check_path(request)
        method = (getattr(request, "method", "") or "").upper()
        if retry_ambiguous is None:
            retry_ambiguous = dry_run or method in _IDEMPOTENT_HTTP_METHODS
        upload_http = self._get_upload_http() if upload else None
        lock = self._upload_http_lock if upload_http is not None else self._http_lock

        unclear = False

        def _locked_execute() -> Any:
            nonlocal unclear
            try:
                # Hold the lock only around the actual transport call, not the
                # backoff sleep between attempts, so retries don't serialize waits.
                with lock:
                    answer = _execute_once(request, upload_http=upload_http)
            except (HttpError, *_NETWORK_ERRORS) as e:
                unclear = unclear or _outcome_unknown(e)
                raise
            return answer

        try:
            return _run_with_backoff(_locked_execute, retry_server_errors=retry_ambiguous)
        except (HttpError, *_NETWORK_ERRORS) as e:
            if unclear and not dry_run and _takes_effect_at_once(request):
                raise _UnknownOutcomeError(e) from e
            raise

    def _create_edit(self, package_name: str) -> str:
        """Create a new edit for the package.

        Args:
            package_name: App package name.

        Returns:
            Edit ID.
        """
        service = self._get_service()
        try:
            # A POST, but a duplicate uncommitted edit is harmless, and this is
            # usually the first call after an idle period.
            result = self._execute(
                service.edits().insert(packageName=package_name, body={}), retry_ambiguous=True
            )
        except HttpError as e:
            self._logger.exception("Failed to create edit", error=str(e))
            raise PlayStoreClientError(f"Failed to create edit: {e.reason}") from e
        edit_id: str = result["id"]
        self._logger.debug("Created edit", package_name=package_name, edit_id=edit_id)
        return edit_id

    def _commit_edit(self, package_name: str, edit_id: str) -> None:
        """Commit an edit.

        ``PLAY_STORE_MCP_CHANGES_IN_REVIEW`` decides what happens to changes
        already in review (see ``changes_in_review_behavior``), and
        ``PLAY_STORE_MCP_NOT_SENT_FOR_REVIEW`` what happens after a rejection.
        Without a clear answer from Google the error says that the change may
        have been applied.

        Args:
            package_name: App package name.
            edit_id: Edit ID to commit.
        """
        service = self._get_service()
        kwargs: dict[str, Any] = {"packageName": package_name, "editId": edit_id}
        behavior = changes_in_review_behavior()
        if behavior is not None:
            kwargs["changesInReviewBehavior"] = behavior
        try:
            try:
                self._execute(service.edits().commit(**kwargs))
            except HttpError as e:
                if e.resp.status != 400 or "changesNotSentForReview" not in str(e):
                    raise
                if not not_sent_for_review_allowed():
                    raise PlayStoreClientError(
                        "Google cannot send changes of this app for review automatically, "
                        "which happens after a rejection. Nothing was changed. Solve it in the "
                        f"Play Console, or run the server with {NOT_SENT_FOR_REVIEW_ENV}=1 to "
                        "save changes that you then send for review in the Console"
                    ) from e
                # The refused commit left the edit as it was.
                self._execute(service.edits().commit(**kwargs, changesNotSentForReview=True))
                self._logger.warning("Committed without review", package_name=package_name)
                notices = review_notices.get()
                if notices is not None:
                    notices.append(NOT_SENT_NOTICE)
        except (HttpError, *_NETWORK_ERRORS) as e:
            if not _outcome_unknown(e):
                raise
            raise _UnknownOutcomeError(e) from e
        self._logger.debug("Committed edit", package_name=package_name, edit_id=edit_id)

    def _with_live_releases(
        self, package_name: str, edit_id: str, track: str, release: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """The releases to send for a new one on ``track``.

        A published release replaces the others. A draft must not: sent alone, it
        can stop the staged rollout that is running on the track.
        """
        if release["status"] != "draft":
            return [release]
        try:
            current = self._execute(
                self._get_service()
                .edits()
                .tracks()
                .get(packageName=package_name, editId=edit_id, track=track)
            )
        except HttpError as e:
            if e.resp.status != 404:
                raise
            current = {}  # no release yet; the update reports a track that does not exist
        live = [r for r in current.get("releases", []) if r.get("status") != "draft"]
        if any(_versions(release) <= _versions(r) for r in live):
            raise PlayStoreClientError(
                f"Version {min(_versions(release))} is already released on {track}"
            )
        return [release, *live]

    def _finish_release(
        self, edit_id: str, result: DeploymentResult, *, validate_only: bool
    ) -> DeploymentResult:
        """Commit the edit, or only have Google check it and then discard it.

        Returns ``result``, which describes the committed release.
        """
        package_name = result.package_name
        if not validate_only:
            self._commit_edit(package_name, edit_id)
            return result
        service = self._get_service()
        # A POST, but it changes nothing.
        self._execute(
            service.edits().validate(packageName=package_name, editId=edit_id),
            retry_ambiguous=True,
        )
        self._delete_edit(package_name, edit_id)
        return result.model_copy(
            update={
                "edit_id": None,
                "validated_only": True,
                "message": (
                    f"Validation only: Google accepted version {result.version_code} for "
                    f"{result.track}. The edit was discarded, so nothing was published."
                ),
            }
        )

    def _change_in_edit(
        self, package_name: str, change: Callable[[AndroidPublisherResource, str], _ChangeT]
    ) -> _ChangeT:
        """Run ``change(service, edit_id)`` in a new edit and commit it.

        If anything fails before the commit, the edit is discarded. A commit
        without a clear answer raises an error that says so.
        """
        service = self._get_service()
        edit_id = self._create_edit(package_name)
        try:
            result = change(service, edit_id)
            self._commit_edit(package_name, edit_id)
        except Exception as e:
            self._discard_failed_edit(package_name, edit_id, e)
            raise
        return result

    def _delete_edit(self, package_name: str, edit_id: str) -> None:
        """Delete an edit without committing.

        Args:
            package_name: App package name.
            edit_id: Edit ID to delete.
        """
        service = self._get_service()
        try:
            self._execute(service.edits().delete(packageName=package_name, editId=edit_id))
            self._logger.debug("Deleted edit", package_name=package_name, edit_id=edit_id)
        except (HttpError, *_NETWORK_ERRORS) as e:
            # The edit may already be committed or expired. Cleanup runs in
            # ``finally`` blocks, where raising would replace a good result;
            # an abandoned edit expires on its own.
            self._logger.debug("Edit cleanup failed", error=str(e))

    def _discard_failed_edit(self, package_name: str, edit_id: str, error: Exception) -> None:
        """Delete the edit, unless its commit may have gone through."""
        if not isinstance(error, _UnknownOutcomeError):
            self._delete_edit(package_name, edit_id)

    def _fail_result(
        self,
        result_cls: type[_ResultT],
        context: str,
        error: Exception,
        *,
        edit_id: str | None = None,
        package_name: str | None = None,
        **extra_fields: Any,
    ) -> _ResultT:
        """Log an operation failure, clean up any open edit, and build its Result.

        Collapses the ``except HttpError`` / ``except Exception`` pair that
        nearly every write method used to repeat: both branches log, clean up,
        and construct the same Result -- differing only in how the failure
        reason is derived (HttpError.reason vs str(error)). Pass this as the
        single ``except Exception as e`` handler's body via
        ``return self._fail_result(...)``.

        Args:
            result_cls: The OperationResult subclass to construct.
            context: Prefixes the log event and the message, e.g. "Deployment
                failed" -- the constructed message is f"{context}: {reason}".
                Named `context`, not `action`, since several result_cls have
                their own `action` field (e.g. "acknowledge"/"consume") that
                would otherwise collide with this parameter as a kwarg.
            error: The caught exception.
            edit_id: Open edit to clean up, if any (skipped when None -- e.g.
                edit creation itself failed, so there's nothing to delete).
            package_name: Used for edit cleanup (alongside edit_id) and,
                since nearly every result_cls has a package_name field,
                forwarded into the constructed result too. Omit entirely for
                a result_cls with no package_name field (e.g. AccessResult)
                and no edit to clean up.
            **extra_fields: Additional fields for result_cls (e.g. track,
                version_code, action).

        Returns:
            result_cls(success=False, message=..., error=str(error), **extra_fields).
        """
        reason = error.reason if isinstance(error, HttpError) else str(error)
        self._logger.exception(context, error=str(error))
        if edit_id is not None and package_name is not None:
            self._discard_failed_edit(package_name, edit_id, error)
        if package_name is not None:
            extra_fields = {"package_name": package_name, **extra_fields}
        return result_cls(
            success=False,
            message=f"{context}: {reason}",
            error=str(error),
            **extra_fields,
        )

    # =========================================================================
    # Publishing API
    # =========================================================================

    def get_releases(self, package_name: str) -> list[TrackInfo]:
        """Get release information for all tracks.

        Args:
            package_name: App package name.

        Returns:
            List of track information with releases.
        """
        self._logger.info("Fetching releases", package_name=package_name)
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            result = self._execute(
                service.edits().tracks().list(packageName=package_name, editId=edit_id)
            )

            tracks: list[TrackInfo] = []
            for track_data in result.get("tracks", []):
                releases: list[Release] = []
                for release_data in track_data.get("releases", []):
                    # Extract release notes
                    release_notes: dict[str, str] = {}
                    for note in release_data.get("releaseNotes", []):
                        release_notes[note.get("language", "en-US")] = note.get("text", "")

                    releases.append(
                        Release(
                            package_name=package_name,
                            track=track_data.get("track", "unknown"),
                            status=release_data.get("status", "unknown"),
                            version_codes=[int(vc) for vc in release_data.get("versionCodes", [])],
                            version_name=release_data.get("name"),
                            rollout_percentage=(
                                0.0
                                if release_data.get("status") == "draft"
                                else release_data.get("userFraction", 1.0) * 100
                            ),
                            release_notes=release_notes,
                            in_app_update_priority=release_data.get("inAppUpdatePriority", 0),
                            country_targeting=release_data.get("countryTargeting"),
                        )
                    )

                tracks.append(
                    TrackInfo(
                        track=track_data.get("track", "unknown"),
                        releases=releases,
                    )
                )

            return tracks
        except HttpError as e:
            self._logger.exception("Failed to fetch releases", error=str(e))
            raise PlayStoreClientError(f"Failed to fetch releases: {e.reason}") from e
        finally:
            self._delete_edit(package_name, edit_id)

    @staticmethod
    def _build_release_body(
        version_code: int,
        rollout_percentage: float,
        release_notes: str | dict[str, str] | None,
        release_notes_language: str,
        options: ReleaseOptions,
    ) -> dict[str, Any]:
        """Build the release body for edits().tracks().update() from upload results."""
        release_body: dict[str, Any] = {
            "versionCodes": [str(version_code)],
            **options.fields(rollout_percentage),
        }

        # Handle release notes - support both string and dict formats
        if release_notes:
            if isinstance(release_notes, dict):
                # Multi-language release notes
                release_body["releaseNotes"] = [
                    {"language": lang, "text": text} for lang, text in release_notes.items()
                ]
            else:
                # Single language release notes
                release_body["releaseNotes"] = [
                    {"language": release_notes_language, "text": release_notes}
                ]

        return release_body

    def deploy_app(
        self,
        package_name: str,
        track: str,
        file_path: str,
        release_notes: str | dict[str, str] | None = None,
        release_notes_language: str = "en-US",
        rollout_percentage: float = 100.0,
        *,
        validate_only: bool = False,
        options: ReleaseOptions = _DEFAULT_RELEASE,
        device_tier_config_id: str = "",
    ) -> DeploymentResult:
        """Deploy an APK or AAB to a track.

        Args:
            package_name: App package name.
            track: Target track (internal, alpha, beta, production).
            file_path: Path to APK or AAB file.
            release_notes: Release notes text (string for single language) or
                          dict mapping language codes to release notes for multiple languages.
            release_notes_language: Language code for release notes (used only if release_notes is a string).
            rollout_percentage: Rollout percentage (0-100).
            validate_only: Have Google check the release, then discard it.
            options: Name, in-app update priority, draft and countries.
            device_tier_config_id: Device tier config for a bundle, or "LATEST".

        Returns:
            Deployment result.
        """
        self._logger.info(
            "Deploying app",
            package_name=package_name,
            track=track,
            file_path=file_path,
            rollout_percentage=rollout_percentage,
        )

        file_path_obj = Path(file_path)
        if not file_path_obj.exists():
            return DeploymentResult(
                success=False,
                package_name=package_name,
                track=track,
                message=f"File not found: {file_path}",
                error="FileNotFoundError",
            )

        edit_id: str | None = None
        try:
            service = self._get_service()
            edit_id = self._create_edit(package_name)

            # Determine content type and upload method
            is_bundle = file_path.lower().endswith(".aab")
            content_type = _MIME_TYPE_AAB if is_bundle else _MIME_TYPE_APK

            file_path = self._confine_upload_path(file_path)
            media = MediaFileUpload(file_path, mimetype=content_type, resumable=True)

            if is_bundle:
                upload_arguments: dict[str, Any] = {
                    "packageName": package_name,
                    "editId": edit_id,
                    "media_body": media,
                }
                if device_tier_config_id.strip():
                    upload_arguments["deviceTierConfigId"] = device_tier_config_id.strip()
                upload_response = self._execute(
                    service.edits().bundles().upload(**upload_arguments),
                    upload=True,
                )
            else:
                upload_response = self._execute(
                    service.edits()
                    .apks()
                    .upload(packageName=package_name, editId=edit_id, media_body=media),
                    upload=True,
                )

            uploaded_version_code = int(upload_response.get("versionCode", 0))
            self._logger.info("Upload complete", version_code=uploaded_version_code)

            release_body = self._build_release_body(
                uploaded_version_code,
                rollout_percentage,
                release_notes,
                release_notes_language,
                options,
            )

            # Update track
            track_body = {
                "releases": self._with_live_releases(package_name, edit_id, track, release_body)
            }
            self._execute(
                service.edits()
                .tracks()
                .update(
                    packageName=package_name,
                    editId=edit_id,
                    track=track,
                    body=track_body,
                )
            )

            result = DeploymentResult(
                success=True,
                edit_id=edit_id,
                package_name=package_name,
                track=track,
                version_code=uploaded_version_code,
                message=(
                    f"Successfully created a draft of version {uploaded_version_code} on {track}. "
                    "It is not published"
                    if options.draft
                    else f"Successfully deployed version {uploaded_version_code} to {track}"
                ),
            )
            return self._finish_release(edit_id, result, validate_only=validate_only)

        except Exception as e:
            return self._fail_result(
                DeploymentResult,
                "Deployment failed",
                e,
                edit_id=edit_id,
                package_name=package_name,
                track=track,
            )

    def promote_release(
        self,
        package_name: str,
        from_track: str,
        to_track: str,
        version_code: int,
        rollout_percentage: float = 100.0,
        *,
        validate_only: bool = False,
        options: ReleaseOptions = _DEFAULT_RELEASE,
    ) -> DeploymentResult:
        """Promote a release from one track to another.

        Args:
            package_name: App package name.
            from_track: Source track.
            to_track: Destination track.
            version_code: Version code to promote.
            rollout_percentage: Rollout percentage for the target track.
            validate_only: Have Google check the release, then discard it.
            options: Draft, countries, name and in-app update priority. The last two
                are those of the source release unless given.

        Returns:
            Deployment result.
        """
        self._logger.info(
            "Promoting release",
            package_name=package_name,
            from_track=from_track,
            to_track=to_track,
            version_code=version_code,
        )

        edit_id: str | None = None
        try:
            service = self._get_service()
            edit_id = self._create_edit(package_name)

            # Get source track info
            source_track = self._execute(
                service.edits()
                .tracks()
                .get(packageName=package_name, editId=edit_id, track=from_track)
            )

            # Find the release with matching version code
            source_release = _find_release(
                source_track.get("releases", []), version_code, from_track
            )

            if not source_release:
                self._delete_edit(package_name, edit_id)
                return DeploymentResult(
                    success=False,
                    package_name=package_name,
                    track=to_track,
                    version_code=version_code,
                    message=f"Version {version_code} not found in {from_track}",
                    error="VersionNotFound",
                )

            # Create new release for target track
            new_release: dict[str, Any] = {
                # All of them: a release can have one for phones and one for watches.
                "versionCodes": source_release["versionCodes"],
                "releaseNotes": source_release.get("releaseNotes", []),
                **{
                    key: source_release[key]
                    for key in ("name", "inAppUpdatePriority")
                    if key in source_release
                },
                **options.fields(rollout_percentage),
            }

            # Update target track
            releases = self._with_live_releases(package_name, edit_id, to_track, new_release)
            self._execute(
                service.edits()
                .tracks()
                .update(
                    packageName=package_name,
                    editId=edit_id,
                    track=to_track,
                    body={"releases": releases},
                )
            )

            result = DeploymentResult(
                success=True,
                edit_id=edit_id,
                package_name=package_name,
                track=to_track,
                version_code=version_code,
                message=(
                    f"Successfully created a draft of version {version_code} on {to_track}. "
                    "It is not published"
                    if options.draft
                    else f"Successfully promoted version {version_code} from {from_track} "
                    f"to {to_track}"
                ),
            )
            return self._finish_release(edit_id, result, validate_only=validate_only)

        except Exception as e:
            return self._fail_result(
                DeploymentResult,
                "Promotion failed",
                e,
                edit_id=edit_id,
                package_name=package_name,
                track=to_track,
                version_code=version_code,
            )

    def halt_release(self, package_name: str, track: str, version_code: int) -> DeploymentResult:
        """Halt a staged rollout.

        Args:
            package_name: App package name.
            track: Track with the release to halt.
            version_code: Version code to halt.

        Returns:
            Deployment result.
        """
        self._logger.info(
            "Halting release",
            package_name=package_name,
            track=track,
            version_code=version_code,
        )

        failure = "Halt failed"
        edit_id: str | None = None
        try:
            service = self._get_service()
            edit_id = self._create_edit(package_name)

            # Get current track info
            current_track = self._execute(
                service.edits().tracks().get(packageName=package_name, editId=edit_id, track=track)
            )

            # Find and update the release
            releases = current_track.get("releases", [])
            # A draft can have the same version codes, and there is nothing to halt in it.
            live = [release for release in releases if release.get("status") != "draft"]
            target = _find_release(live, version_code, track)
            if target is None:
                self._delete_edit(package_name, edit_id)
                return DeploymentResult(
                    success=False,
                    package_name=package_name,
                    track=track,
                    version_code=version_code,
                    message=f"Version {version_code} not found in the live releases of {track}",
                    error="VersionNotFound",
                )

            target["status"] = "halted"
            message = f"Successfully halted version {version_code} on {track}"

            def save(edit: str) -> None:
                self._execute(
                    service.edits()
                    .tracks()
                    .update(
                        packageName=package_name,
                        editId=edit,
                        track=track,
                        body={"releases": releases},
                    )
                )
                self._commit_edit(package_name, edit)

            try:
                save(edit_id)
            except HttpError as e:
                if e.resp.status != 400 or "countryTargeting" not in target:
                    raise
                # Google documents the limit only for a running rollout. Stopping the
                # release matters more than keeping it.
                lost = (
                    "Google refused to keep its limit to "
                    f"{_limit_text(target.pop('countryTargeting'))}: pass the countries to "
                    "update_rollout when you resume it, or it goes to every country"
                )
                try:
                    save(edit_id)
                except _UnknownOutcomeError:
                    failure = f"Halt without a country limit is not confirmed. {lost}"
                    raise
                message += f". {lost}"

            return DeploymentResult(
                success=True,
                edit_id=edit_id,
                package_name=package_name,
                track=track,
                version_code=version_code,
                message=message,
            )

        except Exception as e:
            return self._fail_result(
                DeploymentResult,
                failure,
                e,
                edit_id=edit_id,
                package_name=package_name,
                track=track,
                version_code=version_code,
            )

    def update_rollout(
        self,
        package_name: str,
        track: str,
        version_code: int,
        rollout_percentage: float,
        *,
        validate_only: bool = False,
        all_countries: bool = False,
        country_targeting: dict[str, Any] | None = None,
    ) -> DeploymentResult:
        """Update the rollout percentage for a staged release.

        Args:
            package_name: App package name.
            track: Track with the staged release.
            version_code: Version code to update.
            rollout_percentage: New rollout percentage (0-100).
            validate_only: Have Google check the release, then discard it.
            all_countries: Remove the release's limit to certain countries.
            country_targeting: CountryTargeting that replaces the release's current one.

        Returns:
            Deployment result.
        """
        self._logger.info(
            "Updating rollout",
            package_name=package_name,
            track=track,
            version_code=version_code,
            rollout_percentage=rollout_percentage,
        )

        edit_id: str | None = None
        try:
            service = self._get_service()
            edit_id = self._create_edit(package_name)

            # Get current track info
            current_track = self._execute(
                service.edits().tracks().get(packageName=package_name, editId=edit_id, track=track)
            )

            # Find and update the release
            releases = current_track.get("releases", [])
            target = _find_release(releases, version_code, track)

            if target is None:
                self._delete_edit(package_name, edit_id)
                return DeploymentResult(
                    success=False,
                    package_name=package_name,
                    track=track,
                    version_code=version_code,
                    message=f"Version {version_code} not found in {track}",
                    error="VersionNotFound",
                )

            before = target.get("status")
            if all_countries:
                target.pop("countryTargeting", None)
            if country_targeting:
                target["countryTargeting"] = country_targeting
            if rollout_percentage < 100:
                target["status"] = "inProgress"
                target["userFraction"] = rollout_percentage / 100.0
            elif "countryTargeting" in target:
                # Google allows the limit only during a staged rollout.
                raise PlayStoreClientError(
                    f"Version {version_code} is limited to "
                    f"{_limit_text(target['countryTargeting'])}. "
                    "Completing it releases it everywhere: pass all_countries=true to do that"
                )
            else:
                target["status"] = "completed"
                target.pop("userFraction", None)

            # A track has one full and one staged release. The target replaces the
            # one in its place if that is older, and an older staged release, running or
            # halted, in any case.
            def newer(release: dict[str, Any]) -> int | None:
                """The version code that can make ``release`` newer than the target, or None."""
                # A running rollout is always newer than the full release.
                if (before, release.get("status")) == ("inProgress", "completed"):
                    return None
                if before == "completed" and release.get("status") in ("inProgress", "halted"):
                    return min(_versions(release), default=None)
                return _newer_version(release, target)

            for release in releases:
                status = release.get("status")
                if release is target:
                    continue
                # A newer rollout can go on above the target, but only if it is clearly newer.
                unclear = (
                    status == "inProgress"
                    and before != "completed"
                    and _newer_version(target, release) is not None
                )
                if status not in (target["status"], "completed") and not unclear:
                    continue
                if version := newer(release):
                    raise PlayStoreClientError(
                        f"Version {version} is already fully released on {track} and may be newer. "
                        f"To publish version {version_code} all the same, use the Play Console"
                        if status == "completed"
                        else f"Version {version} is already in a staged rollout on {track} and may "
                        "be newer. Halt or complete it first"
                    )

            def replaced(release: dict[str, Any]) -> bool:
                if release is target:
                    return False
                if release.get("status") in ("inProgress", "halted"):
                    return newer(release) is None
                return target["status"] == "completed" and release.get("status") == "completed"

            releases = [release for release in releases if not replaced(release)]

            # Update track
            self._execute(
                service.edits()
                .tracks()
                .update(
                    packageName=package_name,
                    editId=edit_id,
                    track=track,
                    body={"releases": releases},
                )
            )

            result = DeploymentResult(
                success=True,
                edit_id=edit_id,
                package_name=package_name,
                track=track,
                version_code=version_code,
                message=f"Successfully updated rollout to {rollout_percentage}% for version {version_code}",
            )
            return self._finish_release(edit_id, result, validate_only=validate_only)

        except Exception as e:
            return self._fail_result(
                DeploymentResult,
                "Rollout update failed",
                e,
                edit_id=edit_id,
                package_name=package_name,
                track=track,
                version_code=version_code,
            )

    def get_app_details(self, package_name: str, language: str = "en-US") -> AppDetails:
        """Get app details.

        Args:
            package_name: App package name.
            language: Language code for localized content.

        Returns:
            App details.
        """
        self._logger.info("Fetching app details", package_name=package_name, language=language)
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            # Get app details
            details = self._execute(
                service.edits().details().get(packageName=package_name, editId=edit_id)
            )

            # Get listings for the specified language
            try:
                listing = self._execute(
                    service.edits()
                    .listings()
                    .get(packageName=package_name, editId=edit_id, language=language)
                )
            except HttpError:
                listing = {}

            return AppDetails(
                package_name=package_name,
                title=listing.get("title"),
                short_description=listing.get("shortDescription"),
                full_description=listing.get("fullDescription"),
                default_language=details.get("defaultLanguage"),
                developer_name=None,  # edits.details API has no developer name field
                developer_email=details.get("contactEmail"),
                developer_website=details.get("contactWebsite"),
                developer_phone=details.get("contactPhone"),
            )
        except HttpError as e:
            self._logger.exception("Failed to fetch app details", error=str(e))
            raise PlayStoreClientError(f"Failed to fetch app details: {e.reason}") from e
        finally:
            self._delete_edit(package_name, edit_id)

    # =========================================================================
    # Reviews API
    # =========================================================================

    def list_track_releases(self, package_name: str, track: str) -> list[TrackReleaseSummary]:
        """List a track's releases with their review (lifecycle) state.

        Ported from lusky3/play-store-mcp (MIT). Wraps
        ``applications.tracks.releases.list``: Google returns at most 20
        releases and omits obsolete ones. Needs no edit.
        """
        _validate_package_name(package_name)
        _validate_track_name(track)
        self._logger.info("Listing track releases", package_name=package_name, track=track)
        service = self._get_service()
        try:
            result = self._execute(
                service.applications()
                .tracks()
                .releases()
                .list(parent=f"applications/{package_name}/tracks/{track}")
            )
        except HttpError as e:
            self._logger.exception("Failed to list track releases", error=str(e))
            raise PlayStoreClientError(f"Failed to list track releases: {e.reason}") from e

        def _state(raw: str | None) -> str | None:
            if not raw:
                return None
            return raw.removeprefix("RELEASE_LIFECYCLE_STATE_")

        return [
            TrackReleaseSummary(
                release_name=item.get("releaseName"),
                track=item.get("track"),
                lifecycle_state=_state(item.get("releaseLifecycleState")),
                active_artifacts=item.get("activeArtifacts", []),
            )
            for item in result.get("releases", [])
        ]

    def get_country_availability(self, package_name: str, track: str) -> dict[str, Any]:
        """Return the countries a track is available in (edits.countryavailability.get).

        Opens a throwaway edit and deletes it afterwards; nothing is committed.
        """
        _validate_package_name(package_name)
        _validate_track_name(track)
        service = self._get_service()  # before the edit: nothing to leak if this fails
        edit_id = self._create_edit(package_name)
        try:
            result: dict[str, Any] = self._execute(
                service.edits()
                .countryavailability()
                .get(packageName=package_name, editId=edit_id, track=track)
            )
            return result
        except HttpError as e:
            self._logger.exception("Failed to get country availability", error=str(e))
            raise PlayStoreClientError(f"Failed to get country availability: {e.reason}") from e
        finally:
            self._delete_edit(package_name, edit_id)

    def convert_region_prices(
        self,
        package_name: str,
        currency_code: str,
        units: int,
        nanos: int = 0,
        product_tax_category_code: str | None = None,
    ) -> dict[str, Any]:
        """Convert a price to every region's local price (monetization.convertRegionPrices).

        A pure calculation: POST, but nothing is created or changed in Play.
        """
        _validate_package_name(package_name)
        body: dict[str, Any] = {
            "price": {"currencyCode": currency_code, "units": str(units), "nanos": nanos}
        }
        if product_tax_category_code:
            body["productTaxCategoryCode"] = product_tax_category_code
        service = self._get_service()
        try:
            converted: dict[str, Any] = self._execute(
                service.monetization().convertRegionPrices(packageName=package_name, body=body)
            )
            return converted
        except HttpError as e:
            self._logger.exception("Failed to convert region prices", error=str(e))
            raise PlayStoreClientError(f"Failed to convert region prices: {e.reason}") from e

    def _regions_version(self, package_name: str, requested: str = "") -> str:
        """``requested``, or the version of Play's region list that is current now.

        Google raises the version when a country or its currency changes, so a
        fixed default goes stale. Reading it is a price calculation.
        """
        if requested.strip():
            return requested.strip()
        advice = "Nothing was changed. Pass the regions version yourself, e.g. 2026/01."
        try:
            answer = self.convert_region_prices(package_name, currency_code="USD", units=1)
        except _LOOKUP_ERRORS as e:
            raise PlayStoreClientError(
                f"Could not read Play's current regions version ({e}). {advice}"
            ) from e
        version = answer.get("regionVersion", {}).get("version")
        if not version:
            raise PlayStoreClientError(f"Google did not return a regions version. {advice}")
        return str(version)

    def _with_regions_version(
        self, package_name: str, requests: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """``requests`` with the current regions version where a request has none."""
        if all(request.get("regionsVersion") for request in requests):
            return requests
        current = {"version": self._regions_version(package_name)}
        return [
            request if request.get("regionsVersion") else {**request, "regionsVersion": current}
            for request in requests
        ]

    def get_reviews(
        self,
        package_name: str,
        max_results: int = 100,
        translation_language: str | None = None,
        *,
        min_stars: int | None = None,
        max_stars: int | None = None,
        version_code: int | None = None,
        unreplied_only: bool = False,
    ) -> ReviewList:
        """Get app reviews.

        reviews.list only returns reviews created or modified in the last
        week, only those with a text comment, and is quota-limited (200 GET
        requests per hour per app for reviews). Older reviews are only in the
        GCS bulk reports. The filters are applied client-side while paging.

        Args:
            package_name: App package name.
            max_results: Maximum number of reviews to return (after filtering).
            translation_language: Language to translate reviews to.
            min_stars: Only reviews with at least this many stars.
            max_stars: Only reviews with at most this many stars.
            version_code: Only reviews left on this app version code.
            unreplied_only: Only reviews without a developer reply.

        Returns:
            The reviews, with ``truncated`` set when more may exist and
            ``warning`` saying why paging stopped early. A failure after the
            first page keeps the reviews already fetched.
        """
        for label, stars in (("min_stars", min_stars), ("max_stars", max_stars)):
            if stars is not None and not 1 <= stars <= 5:
                raise PlayStoreClientError(f"{label} must be between 1 and 5, got {stars}")
        if min_stars is not None and max_stars is not None and min_stars > max_stars:
            raise PlayStoreClientError(f"min_stars {min_stars} > max_stars {max_stars}")
        _validate_package_name(package_name)
        self._logger.info(
            "Fetching reviews",
            package_name=package_name,
            max_results=max_results,
        )
        service = self._get_service()

        filtering = (
            min_stars is not None
            or max_stars is not None
            or version_code is not None
            or unreplied_only
        )
        kwargs: dict[str, Any] = {
            "packageName": package_name,
            # reviews.list caps each page at 100.
            "maxResults": 100 if filtering else min(max_results, 100),
        }
        if translation_language:
            kwargs["translationLanguage"] = translation_language
        reviews = ReviewList()
        if max_results < 1:
            return reviews
        seen_tokens: set[str] = set()
        # Each page costs one of the 200 reviews GETs per hour, so a selective
        # filter must not page forever: cap pages and time, and stop if Google
        # repeats a token.
        page = 0
        for page in _pages_in_budget(MAX_REVIEW_PAGES):
            try:
                found, token = _split_review_page(self._execute(service.reviews().list(**kwargs)))
            except (HttpError, ValueError, *_NETWORK_ERRORS) as e:
                # ValueError: an undecodable or malformed response body.
                reason = e.reason if isinstance(e, HttpError) else f"{type(e).__name__}: {e}"
                if not page:
                    self._logger.exception("Failed to fetch reviews", error=str(e))
                    raise PlayStoreClientError(f"Failed to fetch reviews: {reason}") from e
                self._logger.warning("Later review page failed; partial result", error=str(e))
                reviews.stop(reason, page)
                break
            for review_data in found:
                review = _parse_review(review_data)
                if review is not None and _review_matches(
                    review,
                    min_stars=min_stars,
                    max_stars=max_stars,
                    version_code=version_code,
                    unreplied_only=unreplied_only,
                ):
                    reviews.append(review)
            if len(reviews) >= max_results:
                reviews.truncated = bool(token) or len(reviews) > max_results
                del reviews[max_results:]
                break
            if not token:
                break
            if token in seen_tokens:
                reviews.stop("Google repeated a page token", page + 1)
                break
            seen_tokens.add(token)
            kwargs["token"] = token
        else:
            reviews.stop("the page or time limit was reached", page + 1)
        return reviews

    def get_review(
        self,
        package_name: str,
        review_id: str,
        translation_language: str | None = None,
    ) -> Review:
        """Get a single review by ID.

        Args:
            package_name: App package name.
            review_id: Review ID.
            translation_language: Optional language to translate the review to.

        Returns:
            The review.
        """
        self._logger.info("Fetching review", package_name=package_name, review_id=review_id)
        service = self._get_service()

        try:
            kwargs: dict[str, Any] = {"packageName": package_name, "reviewId": review_id}
            if translation_language:
                kwargs["translationLanguage"] = translation_language
            result = self._execute(service.reviews().get(**kwargs))

            review = _parse_review(result)
            if review is None:
                raise PlayStoreClientError(f"Review {review_id} has no user comment")
            return review

        except HttpError as e:
            self._logger.exception("Failed to fetch review", error=str(e))
            raise PlayStoreClientError(f"Failed to fetch review: {e.reason}") from e

    def reply_to_review(
        self,
        package_name: str,
        review_id: str,
        reply_text: str,
    ) -> ReviewReplyResult:
        """Reply to a review.

        Args:
            package_name: App package name.
            review_id: Review ID to reply to.
            reply_text: Reply text.

        Returns:
            Reply result.
        """
        self._logger.info(
            "Replying to review",
            package_name=package_name,
            review_id=review_id,
        )
        service = self._get_service()

        try:
            self._execute(
                service.reviews().reply(
                    packageName=package_name,
                    reviewId=review_id,
                    body={"replyText": reply_text},
                )
            )

            return ReviewReplyResult(
                success=True,
                review_id=review_id,
                message="Reply posted successfully",
            )

        except Exception as e:
            return self._fail_result(
                ReviewReplyResult,
                "Failed to reply",
                e,
                review_id=review_id,
            )

    # =========================================================================
    # Subscriptions API
    # =========================================================================

    def list_subscriptions(self, package_name: str) -> list[SubscriptionProduct]:
        """List subscription products for an app.

        Args:
            package_name: App package name.

        Returns:
            List of subscription products.
        """
        self._logger.info("Listing subscriptions", package_name=package_name)
        service = self._get_service()

        try:
            subscriptions: list[SubscriptionProduct] = []
            page_token: str | None = None
            while True:
                kwargs: dict[str, Any] = {"packageName": package_name}
                if page_token:
                    kwargs["pageToken"] = page_token
                result = self._execute(service.monetization().subscriptions().list(**kwargs))
                subscriptions.extend(
                    self._parse_subscription(package_name, sub_data)
                    for sub_data in result.get("subscriptions", [])
                )
                page_token = result.get("nextPageToken")
                if not page_token:
                    break

            return subscriptions

        except HttpError as e:
            self._logger.exception("Failed to list subscriptions", error=str(e))
            raise PlayStoreClientError(f"Failed to list subscriptions: {e.reason}") from e

    def get_subscription_purchase(
        self,
        package_name: str,
        subscription_id: str,
        token: str,
    ) -> SubscriptionPurchase:
        """Get subscription purchase status.

        Args:
            package_name: App package name.
            subscription_id: Subscription product ID.
            token: Purchase token.

        Returns:
            Subscription purchase details.
        """
        self._logger.info(
            "Getting subscription status",
            package_name=package_name,
            subscription_id=subscription_id,
        )
        service = self._get_service()

        try:
            # Use v2 API for subscriptions
            result = self._execute(
                service.purchases().subscriptionsv2().get(packageName=package_name, token=token)
            )

            # Order, expiry, renewal and price are per line item. Without an item for
            # this subscription they stay unset rather than show another product's.
            items = [
                item
                for item in result.get("lineItems", [])
                if item.get("productId") == subscription_id
            ]
            # A plan change that has not happened yet can add a second item for the
            # same product, which has no order: prefer the one the user owns.
            owned = [item for item in items if item.get("latestSuccessfulOrderId")]
            item: dict[str, Any] = next(iter(owned or items), {})
            only_item = len(result.get("lineItems", [])) == 1
            plan = item.get("autoRenewingPlan", {})
            price = plan.get("recurringPrice", {})

            return SubscriptionPurchase(
                package_name=package_name,
                subscription_id=subscription_id,
                purchase_token=token,
                subscription_state=result.get("subscriptionState"),
                acknowledgement_state=result.get("acknowledgementState"),
                # The old field does not say which item it is for.
                order_id=item.get("latestSuccessfulOrderId")
                or (result.get("latestOrderId") if item and only_item else None),
                auto_renewing=plan.get("autoRenewEnabled", False),
                start_time=_parse_rfc3339(result.get("startTime")),
                expiry_time=_parse_rfc3339(item.get("expiryTime")),
                price_currency=price.get("currencyCode"),
                price_amount_micros=_money_micros(price),
                region_code=result.get("regionCode"),
                etag=result.get("etag"),
                linked_purchase_token=result.get("linkedPurchaseToken"),
                test_purchase="testPurchase" in result,
                line_items=result.get("lineItems", []),
                # The cancel survey can hold text the user typed.
                state_context=clean_json(
                    {key: result[key] for key in _SUBSCRIPTION_STATE_CONTEXTS if key in result}
                ),
                external_account_identifiers=result.get("externalAccountIdentifiers"),
                out_of_app_purchase_context=result.get("outOfAppPurchaseContext"),
            )

        except HttpError as e:
            self._logger.exception("Failed to get subscription status", error=str(e))
            raise PlayStoreClientError(f"Failed to get subscription status: {e.reason}") from e

    def list_voided_purchases(
        self,
        package_name: str,
        max_results: int = 100,
        *,
        include_subscriptions: bool = True,
        start_time: str = "",
        end_time: str = "",
        include_partial_refunds: bool = False,
    ) -> list[VoidedPurchase]:
        """List voided purchases.

        Args:
            package_name: App package name.
            max_results: Maximum results to return.
            include_subscriptions: Also list voided subscription orders, which
                Google leaves out by default.
            start_time: Date or RFC3339 time, at most 30 days ago (default: 30 days ago).
            end_time: Date (inclusive) or RFC3339 time (default: now).
            include_partial_refunds: Also list refunds of a part of the quantity.

        Returns:
            List of voided purchases.
        """
        self._logger.info("Listing voided purchases", package_name=package_name)
        oldest, newest = _voided_window(start_time, end_time)
        service = self._get_service()

        try:
            voided: list[VoidedPurchase] = []
            # voidedpurchases.list paginates via tokenPagination.nextPageToken;
            # loop until max_results collected (or the results are exhausted).
            token: str | None = None
            while len(voided) < max_results:
                kwargs: dict[str, Any] = {
                    "packageName": package_name,
                    "maxResults": max_results,
                    "type": 1 if include_subscriptions else 0,
                    "includeQuantityBasedPartialRefund": include_partial_refunds,
                }
                if oldest:
                    kwargs["startTime"] = oldest
                if newest:
                    kwargs["endTime"] = newest
                if token:
                    kwargs["token"] = token
                result = self._execute(service.purchases().voidedpurchases().list(**kwargs))
                voided.extend(
                    VoidedPurchase(
                        package_name=package_name,
                        purchase_token=purchase.get("purchaseToken", ""),
                        order_id=purchase.get("orderId"),
                        voided_reason=purchase.get("voidedReason"),
                        voided_source=purchase.get("voidedSource"),
                        voided_time=_parse_millis(purchase.get("voidedTimeMillis")),
                        purchase_time=_parse_millis(purchase.get("purchaseTimeMillis")),
                        voided_quantity=purchase.get("voidedQuantity"),
                    )
                    for purchase in result.get("voidedPurchases", [])
                )
                token = result.get("tokenPagination", {}).get("nextPageToken")
                if not token:
                    break

            return voided[:max_results]

        except HttpError as e:
            self._logger.exception("Failed to list voided purchases", error=str(e))
            raise PlayStoreClientError(f"Failed to list voided purchases: {e.reason}") from e

    def get_product_purchase(
        self,
        package_name: str,
        product_id: str,
        token: str,
    ) -> ProductPurchase:
        """Get the status of an in-app product purchase.

        Args:
            package_name: App package name.
            product_id: In-app product SKU.
            token: Purchase token.

        Returns:
            Product purchase details.
        """
        self._logger.info(
            "Getting product purchase", package_name=package_name, product_id=product_id
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.purchases()
                .products()
                .get(packageName=package_name, productId=product_id, token=token)
            )

            return ProductPurchase(
                package_name=package_name,
                product_id=product_id,
                purchase_token=token,
                order_id=result.get("orderId"),
                purchase_state=result.get("purchaseState"),
                consumption_state=result.get("consumptionState"),
                acknowledgement_state=result.get("acknowledgementState"),
                purchase_time=_parse_millis(result.get("purchaseTimeMillis")),
                purchase_type=result.get("purchaseType"),
                quantity=result.get("quantity"),
                region_code=result.get("regionCode"),
                developer_payload=result.get("developerPayload"),
                refundable_quantity=result.get("refundableQuantity"),
                obfuscated_external_account_id=result.get("obfuscatedExternalAccountId"),
                obfuscated_external_profile_id=result.get("obfuscatedExternalProfileId"),
            )

        except HttpError as e:
            self._logger.exception("Failed to get product purchase", error=str(e))
            raise PlayStoreClientError(f"Failed to get product purchase: {e.reason}") from e

    def acknowledge_product_purchase(
        self,
        package_name: str,
        product_id: str,
        token: str,
        developer_payload: str | None = None,
    ) -> ProductPurchaseActionResult:
        """Acknowledge an in-app product purchase.

        Args:
            package_name: App package name.
            product_id: In-app product SKU.
            token: Purchase token.
            developer_payload: Optional payload to attach to the purchase.

        Returns:
            Action result with success status.
        """
        self._logger.info(
            "Acknowledging product purchase", package_name=package_name, product_id=product_id
        )
        service = self._get_service()
        body = {"developerPayload": developer_payload} if developer_payload else {}

        try:
            self._execute(
                service.purchases()
                .products()
                .acknowledge(
                    packageName=package_name,
                    productId=product_id,
                    token=token,
                    body=body,
                )
            )

            return ProductPurchaseActionResult(
                success=True,
                package_name=package_name,
                product_id=product_id,
                purchase_token=token,
                action="acknowledge",
                message="Purchase acknowledged successfully",
            )

        except Exception as e:
            return self._fail_result(
                ProductPurchaseActionResult,
                "Failed to acknowledge product purchase",
                e,
                package_name=package_name,
                product_id=product_id,
                purchase_token=token,
                action="acknowledge",
            )

    def consume_product_purchase(
        self,
        package_name: str,
        product_id: str,
        token: str,
    ) -> ProductPurchaseActionResult:
        """Consume an in-app product purchase.

        Args:
            package_name: App package name.
            product_id: In-app product SKU.
            token: Purchase token.

        Returns:
            Action result with success status.
        """
        self._logger.info(
            "Consuming product purchase", package_name=package_name, product_id=product_id
        )
        service = self._get_service()

        try:
            self._execute(
                service.purchases()
                .products()
                .consume(
                    packageName=package_name,
                    productId=product_id,
                    token=token,
                )
            )

            return ProductPurchaseActionResult(
                success=True,
                package_name=package_name,
                product_id=product_id,
                purchase_token=token,
                action="consume",
                message="Purchase consumed successfully",
            )

        except Exception as e:
            return self._fail_result(
                ProductPurchaseActionResult,
                "Failed to consume product purchase",
                e,
                package_name=package_name,
                product_id=product_id,
                purchase_token=token,
                action="consume",
            )

    def refund_order(
        self,
        package_name: str,
        order_id: str,
        revoke: bool = False,
    ) -> OrderRefundResult:
        """Refund an order, optionally revoking the entitlement.

        Args:
            package_name: App package name.
            order_id: Order ID to refund.
            revoke: If True, also revoke the user's entitlement.

        Returns:
            Refund result with success status.
        """
        self._logger.info("Refunding order", package_name=package_name, order_id=order_id)
        service = self._get_service()

        try:
            self._execute(
                service.orders().refund(packageName=package_name, orderId=order_id, revoke=revoke)
            )

            message = "Order refunded successfully"
            if revoke:
                message += " and entitlement revoked"
            return OrderRefundResult(
                success=True,
                package_name=package_name,
                order_id=order_id,
                revoked=revoke,
                message=message,
            )

        except Exception as e:
            return self._fail_result(
                OrderRefundResult,
                "Failed to refund order",
                e,
                package_name=package_name,
                order_id=order_id,
                revoked=False,
            )

    def cancel_subscription_purchase(
        self,
        package_name: str,
        token: str,
        cancellation_type: str = "USER_REQUESTED_STOP_RENEWALS",
    ) -> SubscriptionActionResult:
        """Cancel a subscription purchase.

        Args:
            package_name: App package name.
            token: Purchase token.
            cancellation_type: One of USER_REQUESTED_STOP_RENEWALS,
                DEVELOPER_REQUESTED_STOP_PAYMENTS, CANCELLATION_TYPE_UNSPECIFIED.

        Returns:
            Action result with success status.
        """
        self._logger.info("Cancelling subscription purchase", package_name=package_name)
        service = self._get_service()

        try:
            self._execute(
                service.purchases()
                .subscriptionsv2()
                .cancel(
                    packageName=package_name,
                    token=token,
                    body={"cancellationContext": {"cancellationType": cancellation_type}},
                )
            )

            return SubscriptionActionResult(
                success=True,
                package_name=package_name,
                purchase_token=token,
                action="cancel",
                message="Subscription cancellation scheduled",
            )

        except Exception as e:
            return self._fail_result(
                SubscriptionActionResult,
                "Failed to cancel subscription",
                e,
                package_name=package_name,
                purchase_token=token,
                action="cancel",
            )

    def defer_subscription_purchase(
        self,
        package_name: str,
        token: str,
        defer_duration: str,
        etag: str,
        *,
        validate_only: bool = False,
    ) -> SubscriptionActionResult:
        """Defer a subscription purchase's next renewal.

        Args:
            package_name: App package name.
            token: Purchase token.
            defer_duration: Duration to defer, e.g. "604800s" (7 days).
            etag: Current etag of the subscription purchase.
            validate_only: Have Google return the new expiry without deferring.

        Returns:
            Action result with success status and new expiry details.
        """
        self._logger.info("Deferring subscription purchase", package_name=package_name)
        service = self._get_service()
        context: dict[str, Any] = {"deferDuration": defer_duration, "etag": etag}
        if validate_only:
            context["validateOnly"] = True

        try:
            result = self._execute(
                service.purchases()
                .subscriptionsv2()
                .defer(
                    packageName=package_name,
                    token=token,
                    body={"deferralContext": context},
                ),
                dry_run=validate_only,
            )

            return SubscriptionActionResult(
                success=True,
                package_name=package_name,
                purchase_token=token,
                action="defer",
                message=(
                    "Checked only: nothing was deferred"
                    if validate_only
                    else "Subscription deferred"
                ),
                details={"itemExpiryTimeDetails": result.get("itemExpiryTimeDetails", [])},
            )

        except Exception as e:
            return self._fail_result(
                SubscriptionActionResult,
                "Failed to defer subscription",
                e,
                package_name=package_name,
                purchase_token=token,
                action="defer",
            )

    def revoke_subscription_purchase(
        self,
        package_name: str,
        token: str,
        refund_type: str = "full",
        product_id: str = "",
    ) -> SubscriptionActionResult:
        """Revoke (refund) a subscription purchase.

        Args:
            package_name: App package name.
            token: Purchase token.
            refund_type: "full" or "prorated" for every item of the purchase, or
                "item" for the one in product_id.
            product_id: The item to refund and revoke; only with "item".

        Returns:
            Action result with success status.
        """
        self._logger.info(
            "Revoking subscription purchase", package_name=package_name, refund_type=refund_type
        )
        # A product ID with another type would refund more than the caller named.
        if (refund_type == "item") != bool(product_id.strip()):
            return SubscriptionActionResult(
                success=False,
                package_name=package_name,
                purchase_token=token,
                action="revoke",
                message="refund_type 'item' needs product_id, and the other types do not take one",
                error="InvalidRefundType",
            )
        if refund_type not in _REVOCATION_CONTEXTS:
            return SubscriptionActionResult(
                success=False,
                package_name=package_name,
                purchase_token=token,
                action="revoke",
                message=(
                    f"Invalid refund_type '{refund_type}'; must be one of: "
                    f"{', '.join(sorted(_REVOCATION_CONTEXTS))}"
                ),
                error="InvalidRefundType",
            )
        context = _REVOCATION_CONTEXTS[refund_type]
        if refund_type == "item":
            context = {"itemBasedRefund": {"productId": product_id.strip()}}
        service = self._get_service()

        try:
            self._execute(
                service.purchases()
                .subscriptionsv2()
                .revoke(
                    packageName=package_name,
                    token=token,
                    body={"revocationContext": context},
                )
            )

            return SubscriptionActionResult(
                success=True,
                package_name=package_name,
                purchase_token=token,
                action="revoke",
                message=f"Subscription revoked ({refund_type} refund)",
            )

        except Exception as e:
            return self._fail_result(
                SubscriptionActionResult,
                "Failed to revoke subscription",
                e,
                package_name=package_name,
                purchase_token=token,
                action="revoke",
            )

    def _subscription_v2_request(
        self, package_name: str, token: str, verb: str, body: dict[str, Any]
    ) -> HttpRequest:
        """A POST to ``purchases.subscriptionsv2.<verb>``, built by hand.

        The discovery document bundled with google-api-python-client (revision
        20260825) predates schedulePlanTransition, cancelPlanTransition and
        activate/deactivateOfferTargeting, so ``build()`` has no method for them.
        The request is built as the library builds its own: same transport, model,
        escaping and method id, so ``_execute`` treats it like any other write.
        Once the bundled document has them, use
        the generated subscriptionsv2 methods of the service instead.
        """
        _validate_package_name(package_name)
        if not token:
            raise PlayStoreClientError("purchase_token must not be empty")
        service = self._get_service()
        model = service._model  # noqa: SLF001 — the library's own request model
        headers, _params, query, payload = model.request({}, {}, {}, body)
        uri = (
            f"{service._baseUrl}androidpublisher/v3/applications/{package_name}"  # noqa: SLF001
            f"/purchases/subscriptionsv2/tokens/{quote(token, safe='')}:{verb}{query}"
        )
        return HttpRequest(
            service._http,  # noqa: SLF001 — the service's authorized transport
            model.response,
            uri,
            method="POST",
            body=payload,
            headers=headers,
            methodId=f"androidpublisher.purchases.subscriptionsv2.{verb.lower()}",
        )

    def _subscription_v2_action(
        self,
        package_name: str,
        token: str,
        verb: str,
        body: dict[str, Any],
        *,
        action: str,
        done: str,
    ) -> SubscriptionActionResult:
        self._logger.info("Subscription purchase action", package_name=package_name, action=action)
        try:
            answer = self._execute(self._subscription_v2_request(package_name, token, verb, body))
            return SubscriptionActionResult(
                success=True,
                package_name=package_name,
                purchase_token=token,
                action=action,
                message=done,
                details=clean_json(answer) if isinstance(answer, dict) and answer else None,
            )
        except Exception as e:
            return self._fail_result(
                SubscriptionActionResult,
                f"Failed to {action.replace('_', ' ')}",
                e,
                package_name=package_name,
                purchase_token=token,
                action=action,
            )

    def schedule_subscription_plan_transition(
        self,
        package_name: str,
        token: str,
        product_id: str,
        earliest_time: str,
        *,
        definite: bool,
        etag: str = "",
    ) -> SubscriptionActionResult:
        """Schedule the move of ``product_id`` to its new plan at a renewal on or after a time.

        Google picks the plan the product moves to; a tentative move can be
        cancelled with ``cancel_subscription_plan_transition``, a definite one not.
        """
        body: dict[str, Any] = {
            "productId": product_id,
            "earliestTransitionEffectiveTime": earliest_time,
            ("definiteTransition" if definite else "tentativeTransition"): {},
        }
        if etag:
            body["etag"] = etag
        return self._subscription_v2_action(
            package_name,
            token,
            "schedulePlanTransition",
            body,
            action="schedule_plan_transition",
            done=f"{'Definite' if definite else 'Tentative'} plan transition scheduled",
        )

    def cancel_subscription_plan_transition(
        self, package_name: str, token: str, product_id: str, etag: str = ""
    ) -> SubscriptionActionResult:
        """Cancel a tentative plan transition of ``product_id`` that has not happened yet."""
        body: dict[str, Any] = {"productId": product_id}
        if etag:
            body["etag"] = etag
        return self._subscription_v2_action(
            package_name,
            token,
            "cancelPlanTransition",
            body,
            action="cancel_plan_transition",
            done="Plan transition cancelled",
        )

    def set_subscription_offer_targeting(
        self, package_name: str, token: str, offer_id: str, *, active: bool
    ) -> SubscriptionActionResult:
        """Turn targeting of a discounted offer on or off for this purchase."""
        verb = "activateOfferTargeting" if active else "deactivateOfferTargeting"
        return self._subscription_v2_action(
            package_name,
            token,
            verb,
            {"offerId": offer_id},
            action="activate_offer_targeting" if active else "deactivate_offer_targeting",
            done=f"Offer targeting {'activated' if active else 'deactivated'}",
        )

    def get_product_purchase_v2(
        self,
        package_name: str,
        token: str,
    ) -> ProductPurchaseV2:
        """Get the status of an in-app product purchase (v2 API).

        Args:
            package_name: App package name.
            token: Purchase token (identifies the purchase; no product ID needed).

        Returns:
            Product purchase (v2) details.
        """
        self._logger.info("Getting product purchase (v2)", package_name=package_name)
        service = self._get_service()

        try:
            result = self._execute(
                service.purchases()
                .productsv2()
                .getproductpurchasev2(packageName=package_name, token=token)
            )

            return ProductPurchaseV2(
                package_name=package_name,
                purchase_token=token,
                order_id=result.get("orderId"),
                purchase_state=result.get("purchaseStateContext", {}).get("purchaseState"),
                acknowledgement_state=result.get("acknowledgementState"),
                purchase_completion_time=result.get("purchaseCompletionTime"),
                region_code=result.get("regionCode"),
                product_line_items=result.get("productLineItem", []),
                obfuscated_external_account_id=result.get("obfuscatedExternalAccountId"),
                obfuscated_external_profile_id=result.get("obfuscatedExternalProfileId"),
                test_purchase="testPurchaseContext" in result,
            )

        except HttpError as e:
            self._logger.exception("Failed to get product purchase (v2)", error=str(e))
            raise PlayStoreClientError(f"Failed to get product purchase: {e.reason}") from e

    # =========================================================================
    # Batch Operations
    # =========================================================================

    def batch_deploy(
        self,
        package_name: str,
        file_path: str,
        tracks: list[str],
        release_notes: str | dict[str, str] | None = None,
        rollout_percentages: dict[str, float] | None = None,
    ) -> BatchDeploymentResult:
        """Deploy to multiple tracks in a single operation.

        Args:
            package_name: App package name.
            file_path: Path to APK or AAB file.
            tracks: List of tracks to deploy to (e.g., ["internal", "alpha"]).
            release_notes: Release notes (string or dict for multi-language).
            rollout_percentages: Optional dict mapping track to rollout percentage.

        Returns:
            Batch deployment result with individual results.
        """
        self._logger.info(
            "Starting batch deployment",
            package_name=package_name,
            tracks=tracks,
        )

        results: list[DeploymentResult] = []
        successful = 0
        failed = 0
        unconfirmed: str | None = None

        for track in tracks:
            rollout = 100.0
            if rollout_percentages and track in rollout_percentages:
                rollout = rollout_percentages[track]

            result = self.deploy_app(
                package_name=package_name,
                track=track,
                file_path=file_path,
                release_notes=release_notes,
                rollout_percentage=rollout,
            )

            results.append(result)
            if result.success:
                successful += 1
                continue
            failed += 1
            if _UNKNOWN_OUTCOME in (result.error or ""):
                unconfirmed = track
                break

        all_success = failed == 0
        message = f"Deployed to {successful}/{len(tracks)} tracks successfully"
        if unconfirmed is not None:
            skipped = tracks[len(results) :]
            message += f". Google did not confirm {unconfirmed}. {_UNKNOWN_OUTCOME}"
            message += f" Not tried: {', '.join(skipped)}" if skipped else ""
        elif failed > 0:
            message += f" ({failed} failed)"

        return BatchDeploymentResult(
            success=all_success,
            results=results,
            successful_count=successful,
            failed_count=failed,
            message=message,
        )

    # =========================================================================
    # In-App Products API
    # =========================================================================

    def list_in_app_products(self, package_name: str) -> list[InAppProduct]:
        """List in-app products for an app.

        Args:
            package_name: App package name.

        Returns:
            List of in-app products.
        """
        self._logger.info("Listing in-app products", package_name=package_name)
        service = self._get_service()

        try:
            products: list[InAppProduct] = []
            # inappproducts.list paginates via tokenPagination.nextPageToken
            # (the older shape), not a top-level nextPageToken.
            token: str | None = None
            while True:
                kwargs: dict[str, Any] = {"packageName": package_name}
                if token:
                    kwargs["token"] = token
                result = self._execute(service.inappproducts().list(**kwargs))
                products.extend(
                    self._parse_in_app_product(package_name, product_data)
                    for product_data in result.get("inappproduct", [])
                )
                token = result.get("tokenPagination", {}).get("nextPageToken")
                if not token:
                    break

            return products

        except HttpError as e:
            self._logger.exception("Failed to list in-app products", error=str(e))
            raise PlayStoreClientError(f"Failed to list in-app products: {e.reason}") from e

    def get_in_app_product(self, package_name: str, sku: str) -> InAppProduct:
        """Get details of a specific in-app product.

        Args:
            package_name: App package name.
            sku: Product SKU.

        Returns:
            In-app product details.
        """
        self._logger.info("Getting in-app product", package_name=package_name, sku=sku)
        service = self._get_service()

        try:
            product_data = self._execute(
                service.inappproducts().get(packageName=package_name, sku=sku)
            )
            return self._parse_in_app_product(package_name, product_data)

        except HttpError as e:
            self._logger.exception("Failed to get in-app product", error=str(e))
            raise PlayStoreClientError(f"Failed to get in-app product: {e.reason}") from e

    @staticmethod
    def _parse_in_app_product(package_name: str, product_data: dict[str, Any]) -> InAppProduct:
        """Parse an InappProduct API resource into an InAppProduct model."""
        # Get default price if available
        default_price = None
        if "defaultPrice" in product_data:
            default_price = product_data["defaultPrice"]

        # Get localized listings
        listings = product_data.get("listings", {})
        default_listing = listings.get(product_data.get("defaultLanguage", "en-US"), {})

        return InAppProduct(
            sku=product_data.get("sku", ""),
            package_name=package_name,
            product_type=product_data.get("purchaseType", "managedProduct"),
            status=product_data.get("status"),
            default_language=product_data.get("defaultLanguage"),
            title=default_listing.get("title"),
            description=default_listing.get("description"),
            default_price=default_price,
            prices=product_data.get("prices", {}),
            listings=listings,
            tax_and_compliance_settings=product_data.get("managedProductTaxesAndComplianceSettings")
            or product_data.get("subscriptionTaxesAndComplianceSettings"),
        )

    def create_in_app_product(
        self,
        package_name: str,
        product: dict[str, Any],
        auto_convert_missing_prices: bool = False,
    ) -> InAppProduct:
        """Create a new in-app product.

        Args:
            package_name: App package name.
            product: In-app product body (InAppProduct resource).
            auto_convert_missing_prices: Fill missing regional prices from the default price.

        Returns:
            The created in-app product.
        """
        self._logger.info("Creating in-app product", package_name=package_name)
        service = self._get_service()

        try:
            result = self._execute(
                service.inappproducts().insert(
                    packageName=package_name,
                    autoConvertMissingPrices=auto_convert_missing_prices,
                    body=product,
                )
            )
            return self._parse_in_app_product(package_name, result)

        except HttpError as e:
            self._logger.exception("Failed to create in-app product", error=str(e))
            raise PlayStoreClientError(f"Failed to create in-app product: {e.reason}") from e

    def update_in_app_product(
        self,
        package_name: str,
        sku: str,
        product: dict[str, Any],
        auto_convert_missing_prices: bool = False,
        allow_missing: bool = False,
    ) -> InAppProduct:
        """Update (replace) an existing in-app product.

        Args:
            package_name: App package name.
            sku: Product SKU.
            product: In-app product body (InAppProduct resource).
            auto_convert_missing_prices: If True, auto-convert prices for regions
                without a specified price based on the default price.
            allow_missing: Create the product if it does not exist.

        Returns:
            The updated in-app product.
        """
        self._logger.info("Updating in-app product", package_name=package_name, sku=sku)
        service = self._get_service()

        try:
            result = self._execute(
                service.inappproducts().update(
                    packageName=package_name,
                    sku=sku,
                    autoConvertMissingPrices=auto_convert_missing_prices,
                    allowMissing=allow_missing,
                    body=product,
                )
            )
            return self._parse_in_app_product(package_name, result)

        except HttpError as e:
            self._logger.exception("Failed to update in-app product", error=str(e))
            raise PlayStoreClientError(f"Failed to update in-app product: {e.reason}") from e

    def patch_in_app_product(
        self,
        package_name: str,
        sku: str,
        product: dict[str, Any],
        auto_convert_missing_prices: bool = False,
    ) -> InAppProduct:
        """Partially update an existing in-app product.

        Args:
            package_name: App package name.
            sku: Product SKU.
            product: Partial in-app product body (InAppProduct resource).
            auto_convert_missing_prices: Fill missing regional prices from the default price.

        Returns:
            The patched in-app product.
        """
        self._logger.info("Patching in-app product", package_name=package_name, sku=sku)
        service = self._get_service()

        try:
            result = self._execute(
                service.inappproducts().patch(
                    packageName=package_name,
                    sku=sku,
                    autoConvertMissingPrices=auto_convert_missing_prices,
                    body=product,
                )
            )
            return self._parse_in_app_product(package_name, result)

        except HttpError as e:
            self._logger.exception("Failed to patch in-app product", error=str(e))
            raise PlayStoreClientError(f"Failed to patch in-app product: {e.reason}") from e

    def delete_in_app_product(self, package_name: str, sku: str) -> InAppProductActionResult:
        """Delete an in-app product.

        Args:
            package_name: App package name.
            sku: Product SKU.

        Returns:
            Action result with success status.
        """
        self._logger.info("Deleting in-app product", package_name=package_name, sku=sku)
        service = self._get_service()

        try:
            self._execute(service.inappproducts().delete(packageName=package_name, sku=sku))

            return InAppProductActionResult(
                success=True,
                package_name=package_name,
                sku=sku,
                message=f"In-app product {sku} deleted successfully",
            )

        except Exception as e:
            return self._fail_result(
                InAppProductActionResult,
                "Failed to delete in-app product",
                e,
                package_name=package_name,
                sku=sku,
            )

    def batch_get_in_app_products(self, package_name: str, skus: list[str]) -> list[InAppProduct]:
        """Get details for multiple in-app products.

        Args:
            package_name: App package name.
            skus: List of product SKUs to retrieve.

        Returns:
            List of in-app products, in the same order as the request.
        """
        self._logger.info(
            "Batch getting in-app products", package_name=package_name, count=len(skus)
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.inappproducts().batchGet(packageName=package_name, sku=skus)
            )

            return [
                self._parse_in_app_product(package_name, product_data)
                for product_data in result.get("inappproduct", [])
            ]

        except HttpError as e:
            self._logger.exception("Failed to batch get in-app products", error=str(e))
            raise PlayStoreClientError(f"Failed to batch get in-app products: {e.reason}") from e

    def batch_delete_in_app_products(
        self, package_name: str, skus: list[str]
    ) -> InAppProductActionResult:
        """Delete multiple in-app products in a single operation.

        Args:
            package_name: App package name.
            skus: List of product SKUs to delete.

        Returns:
            Action result with success status.
        """
        self._logger.info(
            "Batch deleting in-app products", package_name=package_name, count=len(skus)
        )
        service = self._get_service()

        try:
            self._execute(
                service.inappproducts().batchDelete(
                    packageName=package_name,
                    body={"requests": [{"packageName": package_name, "sku": s} for s in skus]},
                )
            )

            return InAppProductActionResult(
                success=True,
                package_name=package_name,
                sku=None,
                message=f"Deleted {len(skus)} in-app product(s) successfully",
            )

        except Exception as e:
            return self._fail_result(
                InAppProductActionResult,
                "Failed to batch delete in-app products",
                e,
                package_name=package_name,
                sku=None,
            )

    # =========================================================================
    # One-Time Product Catalog API
    # =========================================================================

    @staticmethod
    def _parse_one_time_product(package_name: str, data: dict[str, Any]) -> OneTimeProduct:
        """Parse a OneTimeProduct API resource into a OneTimeProduct model."""
        return OneTimeProduct(
            product_id=data.get("productId", ""),
            package_name=package_name,
            listings=data.get("listings", []),
            purchase_options=data.get("purchaseOptions", []),
            offer_tags=data.get("offerTags", []),
            restricted_payment_countries=data.get("restrictedPaymentCountries"),
            tax_and_compliance_settings=data.get("taxAndComplianceSettings"),
            regions_version=data.get("regionsVersion", {}).get("version"),
        )

    def get_one_time_product(self, package_name: str, product_id: str) -> OneTimeProduct:
        """Get details of a specific one-time product.

        Args:
            package_name: App package name.
            product_id: One-time product ID.

        Returns:
            One-time product details.
        """
        self._logger.info(
            "Getting one-time product", package_name=package_name, product_id=product_id
        )
        service = self._get_service()

        try:
            data = self._execute(
                service.monetization()
                .onetimeproducts()
                .get(packageName=package_name, productId=product_id)
            )
            return self._parse_one_time_product(package_name, data)

        except HttpError as e:
            self._logger.exception("Failed to get one-time product", error=str(e))
            raise PlayStoreClientError(f"Failed to get one-time product: {e.reason}") from e

    def list_one_time_products(self, package_name: str) -> list[OneTimeProduct]:
        """List one-time products for an app.

        Args:
            package_name: App package name.

        Returns:
            List of one-time products.
        """
        self._logger.info("Listing one-time products", package_name=package_name)
        service = self._get_service()

        try:
            products: list[OneTimeProduct] = []
            page_token: str | None = None
            while True:
                kwargs: dict[str, Any] = {"packageName": package_name}
                if page_token:
                    kwargs["pageToken"] = page_token
                result = self._execute(service.monetization().onetimeproducts().list(**kwargs))
                products.extend(
                    self._parse_one_time_product(package_name, data)
                    for data in result.get("oneTimeProducts", [])
                )
                page_token = result.get("nextPageToken")
                if not page_token:
                    break

            return products

        except HttpError as e:
            self._logger.exception("Failed to list one-time products", error=str(e))
            raise PlayStoreClientError(f"Failed to list one-time products: {e.reason}") from e

    def batch_get_one_time_products(
        self, package_name: str, product_ids: list[str]
    ) -> list[OneTimeProduct]:
        """Get details for multiple one-time products.

        Args:
            package_name: App package name.
            product_ids: List of one-time product IDs to retrieve.

        Returns:
            List of one-time products.
        """
        self._logger.info(
            "Batch getting one-time products", package_name=package_name, count=len(product_ids)
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .onetimeproducts()
                .batchGet(packageName=package_name, productIds=product_ids)
            )

            return [
                self._parse_one_time_product(package_name, data)
                for data in result.get("oneTimeProducts", [])
            ]

        except HttpError as e:
            self._logger.exception("Failed to batch get one-time products", error=str(e))
            raise PlayStoreClientError(f"Failed to batch get one-time products: {e.reason}") from e

    def patch_one_time_product(
        self,
        package_name: str,
        product_id: str,
        product: dict[str, Any],
        update_mask: str,
        regions_version: str = "",
        *,
        allow_missing: bool = False,
    ) -> OneTimeProduct:
        """Update a one-time product, or with ``allow_missing`` create it.

        Args:
            package_name: App package name.
            product_id: One-time product ID.
            product: Partial OneTimeProduct resource body.
            update_mask: Comma-separated list of fields to update.
            regions_version: Version of available regions the prices were made for
                (default: the current one, from Google).
            allow_missing: Create it if it does not exist; update_mask is then ignored.

        Returns:
            The patched one-time product.
        """
        self._logger.info(
            "Patching one-time product", package_name=package_name, product_id=product_id
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .onetimeproducts()
                .patch(
                    packageName=package_name,
                    productId=product_id,
                    updateMask=update_mask,
                    allowMissing=allow_missing,
                    regionsVersion_version=self._regions_version(package_name, regions_version),
                    body=product,
                )
            )
            return self._parse_one_time_product(package_name, result)

        except HttpError as e:
            self._logger.exception("Failed to patch one-time product", error=str(e))
            raise PlayStoreClientError(f"Failed to patch one-time product: {e.reason}") from e

    def delete_one_time_product(
        self, package_name: str, product_id: str
    ) -> OneTimeProductActionResult:
        """Delete a one-time product.

        Args:
            package_name: App package name.
            product_id: One-time product ID.

        Returns:
            Action result with success status.
        """
        self._logger.info(
            "Deleting one-time product", package_name=package_name, product_id=product_id
        )
        service = self._get_service()

        try:
            self._execute(
                service.monetization()
                .onetimeproducts()
                .delete(packageName=package_name, productId=product_id)
            )

            return OneTimeProductActionResult(
                success=True,
                package_name=package_name,
                product_id=product_id,
                message=f"One-time product {product_id} deleted successfully",
            )

        except Exception as e:
            return self._fail_result(
                OneTimeProductActionResult,
                "Failed to delete one-time product",
                e,
                package_name=package_name,
                product_id=product_id,
            )

    def batch_update_one_time_products(
        self, package_name: str, requests: list[dict[str, Any]]
    ) -> list[OneTimeProduct]:
        """Update multiple one-time products in a single operation.

        Args:
            package_name: App package name.
            requests: List of UpdateOneTimeProductRequest bodies.

        Returns:
            List of updated one-time products.
        """
        self._logger.info(
            "Batch updating one-time products", package_name=package_name, count=len(requests)
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .onetimeproducts()
                .batchUpdate(
                    packageName=package_name,
                    body={"requests": self._with_regions_version(package_name, requests)},
                )
            )

            return [
                self._parse_one_time_product(package_name, data)
                for data in result.get("oneTimeProducts", [])
            ]

        except HttpError as e:
            self._logger.exception("Failed to batch update one-time products", error=str(e))
            raise PlayStoreClientError(
                f"Failed to batch update one-time products: {e.reason}"
            ) from e

    def batch_delete_one_time_products(
        self, package_name: str, requests: list[dict[str, Any]]
    ) -> OneTimeProductActionResult:
        """Delete multiple one-time products in a single operation.

        Args:
            package_name: App package name.
            requests: List of DeleteOneTimeProductRequest bodies.

        Returns:
            Action result with success status.
        """
        self._logger.info(
            "Batch deleting one-time products", package_name=package_name, count=len(requests)
        )
        service = self._get_service()

        try:
            self._execute(
                service.monetization()
                .onetimeproducts()
                .batchDelete(packageName=package_name, body={"requests": requests})
            )

            return OneTimeProductActionResult(
                success=True,
                package_name=package_name,
                product_id=None,
                message=f"Deleted {len(requests)} one-time product(s) successfully",
            )

        except Exception as e:
            return self._fail_result(
                OneTimeProductActionResult,
                "Failed to batch delete one-time products",
                e,
                package_name=package_name,
                product_id=None,
            )

    # =========================================================================
    # One-Time Product Purchase Options API
    # =========================================================================

    def batch_delete_purchase_options(
        self, package_name: str, product_id: str, requests: list[dict[str, Any]]
    ) -> OneTimeProductActionResult:
        """Delete multiple purchase options from a one-time product in a single operation.

        Args:
            package_name: App package name.
            product_id: Parent one-time product ID.
            requests: List of DeletePurchaseOptionRequest bodies.

        Returns:
            Action result with success status.
        """
        self._logger.info(
            "Batch deleting purchase options",
            package_name=package_name,
            product_id=product_id,
            count=len(requests),
        )
        service = self._get_service()

        try:
            self._execute(
                service.monetization()
                .onetimeproducts()
                .purchaseOptions()
                .batchDelete(
                    packageName=package_name,
                    productId=product_id,
                    body={"requests": requests},
                )
            )

            return OneTimeProductActionResult(
                success=True,
                package_name=package_name,
                product_id=product_id,
                message=f"Deleted {len(requests)} purchase option(s) successfully",
            )

        except Exception as e:
            return self._fail_result(
                OneTimeProductActionResult,
                "Failed to batch delete purchase options",
                e,
                package_name=package_name,
                product_id=product_id,
            )

    def batch_update_purchase_option_states(
        self, package_name: str, product_id: str, requests: list[dict[str, Any]]
    ) -> list[OneTimeProduct]:
        """Activate or deactivate multiple purchase options in a single operation.

        Args:
            package_name: App package name.
            product_id: Parent one-time product ID.
            requests: List of UpdatePurchaseOptionStateRequest bodies (each with a
                nested activatePurchaseOptionRequest or deactivatePurchaseOptionRequest).

        Returns:
            The updated one-time products, one per request in order.
        """
        self._logger.info(
            "Batch updating purchase option states",
            package_name=package_name,
            product_id=product_id,
            count=len(requests),
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .onetimeproducts()
                .purchaseOptions()
                .batchUpdateStates(
                    packageName=package_name,
                    productId=product_id,
                    body={"requests": requests},
                )
            )

            return [
                self._parse_one_time_product(package_name, data)
                for data in result.get("oneTimeProducts", [])
            ]

        except HttpError as e:
            self._logger.exception("Failed to batch update purchase option states", error=str(e))
            raise PlayStoreClientError(
                f"Failed to batch update purchase option states: {e.reason}"
            ) from e

    # =========================================================================
    # One-Time Product Purchase Option Offers API
    # =========================================================================

    @staticmethod
    def _parse_one_time_product_offer(data: dict[str, Any]) -> OneTimeProductOffer:
        """Parse a OneTimeProductOffer API resource into a OneTimeProductOffer model."""
        return OneTimeProductOffer(
            package_name=data.get("packageName", ""),
            product_id=data.get("productId", ""),
            purchase_option_id=data.get("purchaseOptionId", ""),
            offer_id=data.get("offerId", ""),
            state=data.get("state"),
            offer_tags=[
                tag["tag"] for tag in data.get("offerTags", []) if tag.get("tag") is not None
            ],
            discounted_offer=data.get("discountedOffer"),
            pre_order_offer=data.get("preOrderOffer"),
            regional_pricing_and_availability_configs=data.get(
                "regionalPricingAndAvailabilityConfigs", []
            ),
            regions_version=data.get("regionsVersion", {}).get("version"),
        )

    def list_purchase_option_offers(
        self, package_name: str, product_id: str, purchase_option_id: str
    ) -> list[OneTimeProductOffer]:
        """List all offers for a one-time product purchase option.

        Args:
            package_name: App package name.
            product_id: Parent one-time product ID ('-' wildcard allowed).
            purchase_option_id: Parent purchase option ID ('-' wildcard allowed).

        Returns:
            List of one-time product offers.
        """
        self._logger.info(
            "Listing purchase option offers",
            package_name=package_name,
            product_id=product_id,
            purchase_option_id=purchase_option_id,
        )
        service = self._get_service()

        try:
            offers: list[OneTimeProductOffer] = []
            page_token: str | None = None
            while True:
                kwargs: dict[str, Any] = {
                    "packageName": package_name,
                    "productId": product_id,
                    "purchaseOptionId": purchase_option_id,
                }
                if page_token:
                    kwargs["pageToken"] = page_token
                result = self._execute(
                    service.monetization()
                    .onetimeproducts()
                    .purchaseOptions()
                    .offers()
                    .list(**kwargs)
                )
                offers.extend(
                    self._parse_one_time_product_offer(offer)
                    for offer in result.get("oneTimeProductOffers", [])
                )
                page_token = result.get("nextPageToken")
                if not page_token:
                    break

            return offers

        except HttpError as e:
            self._logger.exception("Failed to list purchase option offers", error=str(e))
            raise PlayStoreClientError(f"Failed to list purchase option offers: {e.reason}") from e

    def batch_get_purchase_option_offers(
        self,
        package_name: str,
        product_id: str,
        purchase_option_id: str,
        requests: list[dict[str, Any]],
    ) -> list[OneTimeProductOffer]:
        """Get details for multiple one-time product offers in a single operation.

        Args:
            package_name: App package name.
            product_id: Parent one-time product ID ('-' wildcard allowed).
            purchase_option_id: Parent purchase option ID ('-' wildcard allowed).
            requests: List of GetOneTimeProductOfferRequest bodies.

        Returns:
            List of one-time product offers.
        """
        self._logger.info(
            "Batch getting purchase option offers",
            package_name=package_name,
            product_id=product_id,
            purchase_option_id=purchase_option_id,
            count=len(requests),
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .onetimeproducts()
                .purchaseOptions()
                .offers()
                .batchGet(
                    packageName=package_name,
                    productId=product_id,
                    purchaseOptionId=purchase_option_id,
                    body={"requests": requests},
                )
            )
            return [
                self._parse_one_time_product_offer(offer)
                for offer in result.get("oneTimeProductOffers", [])
            ]

        except HttpError as e:
            self._logger.exception("Failed to batch get purchase option offers", error=str(e))
            raise PlayStoreClientError(
                f"Failed to batch get purchase option offers: {e.reason}"
            ) from e

    def activate_purchase_option_offer(
        self, package_name: str, product_id: str, purchase_option_id: str, offer_id: str
    ) -> OneTimeProductOffer:
        """Activate a one-time product offer.

        Args:
            package_name: App package name.
            product_id: Parent one-time product ID.
            purchase_option_id: Parent purchase option ID.
            offer_id: One-time product offer ID to activate.

        Returns:
            The updated one-time product offer.
        """
        self._logger.info(
            "Activating purchase option offer",
            package_name=package_name,
            product_id=product_id,
            purchase_option_id=purchase_option_id,
            offer_id=offer_id,
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .onetimeproducts()
                .purchaseOptions()
                .offers()
                .activate(
                    packageName=package_name,
                    productId=product_id,
                    purchaseOptionId=purchase_option_id,
                    offerId=offer_id,
                    body={
                        "packageName": package_name,
                        "productId": product_id,
                        "purchaseOptionId": purchase_option_id,
                        "offerId": offer_id,
                    },
                )
            )
            return self._parse_one_time_product_offer(result)

        except HttpError as e:
            self._logger.exception("Failed to activate purchase option offer", error=str(e))
            raise PlayStoreClientError(
                f"Failed to activate purchase option offer: {e.reason}"
            ) from e

    def deactivate_purchase_option_offer(
        self, package_name: str, product_id: str, purchase_option_id: str, offer_id: str
    ) -> OneTimeProductOffer:
        """Deactivate a one-time product offer.

        Args:
            package_name: App package name.
            product_id: Parent one-time product ID.
            purchase_option_id: Parent purchase option ID.
            offer_id: One-time product offer ID to deactivate.

        Returns:
            The updated one-time product offer.
        """
        self._logger.info(
            "Deactivating purchase option offer",
            package_name=package_name,
            product_id=product_id,
            purchase_option_id=purchase_option_id,
            offer_id=offer_id,
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .onetimeproducts()
                .purchaseOptions()
                .offers()
                .deactivate(
                    packageName=package_name,
                    productId=product_id,
                    purchaseOptionId=purchase_option_id,
                    offerId=offer_id,
                    body={
                        "packageName": package_name,
                        "productId": product_id,
                        "purchaseOptionId": purchase_option_id,
                        "offerId": offer_id,
                    },
                )
            )
            return self._parse_one_time_product_offer(result)

        except HttpError as e:
            self._logger.exception("Failed to deactivate purchase option offer", error=str(e))
            raise PlayStoreClientError(
                f"Failed to deactivate purchase option offer: {e.reason}"
            ) from e

    def cancel_purchase_option_offer(
        self, package_name: str, product_id: str, purchase_option_id: str, offer_id: str
    ) -> OneTimeProductOffer:
        """Cancel a one-time product offer (e.g. a pre-order offer).

        Args:
            package_name: App package name.
            product_id: Parent one-time product ID.
            purchase_option_id: Parent purchase option ID.
            offer_id: One-time product offer ID to cancel.

        Returns:
            The updated one-time product offer.
        """
        self._logger.info(
            "Cancelling purchase option offer",
            package_name=package_name,
            product_id=product_id,
            purchase_option_id=purchase_option_id,
            offer_id=offer_id,
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .onetimeproducts()
                .purchaseOptions()
                .offers()
                .cancel(
                    packageName=package_name,
                    productId=product_id,
                    purchaseOptionId=purchase_option_id,
                    offerId=offer_id,
                    body={
                        "packageName": package_name,
                        "productId": product_id,
                        "purchaseOptionId": purchase_option_id,
                        "offerId": offer_id,
                    },
                )
            )
            return self._parse_one_time_product_offer(result)

        except HttpError as e:
            self._logger.exception("Failed to cancel purchase option offer", error=str(e))
            raise PlayStoreClientError(f"Failed to cancel purchase option offer: {e.reason}") from e

    def batch_update_purchase_option_offers(
        self,
        package_name: str,
        product_id: str,
        purchase_option_id: str,
        requests: list[dict[str, Any]],
    ) -> list[OneTimeProductOffer]:
        """Create or update multiple one-time product offers in a single operation.

        Args:
            package_name: App package name.
            product_id: Parent one-time product ID ('-' wildcard allowed).
            purchase_option_id: Parent purchase option ID ('-' wildcard allowed).
            requests: List of UpdateOneTimeProductOfferRequest bodies.

        Returns:
            List of updated one-time product offers.
        """
        self._logger.info(
            "Batch updating purchase option offers",
            package_name=package_name,
            product_id=product_id,
            purchase_option_id=purchase_option_id,
            count=len(requests),
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .onetimeproducts()
                .purchaseOptions()
                .offers()
                .batchUpdate(
                    packageName=package_name,
                    productId=product_id,
                    purchaseOptionId=purchase_option_id,
                    body={"requests": self._with_regions_version(package_name, requests)},
                )
            )
            return [
                self._parse_one_time_product_offer(offer)
                for offer in result.get("oneTimeProductOffers", [])
            ]

        except HttpError as e:
            self._logger.exception("Failed to batch update purchase option offers", error=str(e))
            raise PlayStoreClientError(
                f"Failed to batch update purchase option offers: {e.reason}"
            ) from e

    def batch_update_purchase_option_offer_states(
        self,
        package_name: str,
        product_id: str,
        purchase_option_id: str,
        requests: list[dict[str, Any]],
    ) -> list[OneTimeProductOffer]:
        """Activate, deactivate or cancel multiple one-time product offers at once.

        Args:
            package_name: App package name.
            product_id: Parent one-time product ID ('-' wildcard allowed).
            purchase_option_id: Parent purchase option ID ('-' wildcard allowed).
            requests: List of UpdateOneTimeProductOfferStateRequest bodies (each with a
                nested activate/deactivate/cancel one-time product offer request).

        Returns:
            The updated one-time product offers, one per request in order.
        """
        self._logger.info(
            "Batch updating purchase option offer states",
            package_name=package_name,
            product_id=product_id,
            purchase_option_id=purchase_option_id,
            count=len(requests),
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .onetimeproducts()
                .purchaseOptions()
                .offers()
                .batchUpdateStates(
                    packageName=package_name,
                    productId=product_id,
                    purchaseOptionId=purchase_option_id,
                    body={"requests": requests},
                )
            )
            return [
                self._parse_one_time_product_offer(offer)
                for offer in result.get("oneTimeProductOffers", [])
            ]

        except HttpError as e:
            self._logger.exception(
                "Failed to batch update purchase option offer states", error=str(e)
            )
            raise PlayStoreClientError(
                f"Failed to batch update purchase option offer states: {e.reason}"
            ) from e

    def batch_delete_purchase_option_offers(
        self,
        package_name: str,
        product_id: str,
        purchase_option_id: str,
        requests: list[dict[str, Any]],
    ) -> OneTimeProductActionResult:
        """Delete multiple one-time product offers in a single operation.

        Args:
            package_name: App package name.
            product_id: Parent one-time product ID ('-' wildcard allowed).
            purchase_option_id: Parent purchase option ID ('-' wildcard allowed).
            requests: List of DeleteOneTimeProductOfferRequest bodies.

        Returns:
            Action result with success status.
        """
        self._logger.info(
            "Batch deleting purchase option offers",
            package_name=package_name,
            product_id=product_id,
            purchase_option_id=purchase_option_id,
            count=len(requests),
        )
        service = self._get_service()

        try:
            self._execute(
                service.monetization()
                .onetimeproducts()
                .purchaseOptions()
                .offers()
                .batchDelete(
                    packageName=package_name,
                    productId=product_id,
                    purchaseOptionId=purchase_option_id,
                    body={"requests": requests},
                )
            )

            return OneTimeProductActionResult(
                success=True,
                package_name=package_name,
                product_id=product_id,
                message=f"Deleted {len(requests)} one-time product offer(s) successfully",
            )

        except Exception as e:
            return self._fail_result(
                OneTimeProductActionResult,
                "Failed to batch delete purchase option offers",
                e,
                package_name=package_name,
                product_id=product_id,
            )

    # =========================================================================
    # Subscription Catalog API
    # =========================================================================

    @staticmethod
    def _parse_subscription(package_name: str, data: dict[str, Any]) -> SubscriptionProduct:
        """Parse a Subscription API resource into a SubscriptionProduct model."""
        return SubscriptionProduct(
            product_id=data.get("productId", ""),
            package_name=package_name,
            base_plans=data.get("basePlans", []),
            listings=data.get("listings", []),
            tax_and_compliance_settings=data.get("taxAndComplianceSettings"),
            restricted_payment_countries=data.get("restrictedPaymentCountries"),
        )

    def get_subscription(self, package_name: str, product_id: str) -> SubscriptionProduct:
        """Get details of a specific subscription product.

        Args:
            package_name: App package name.
            product_id: Subscription product ID.

        Returns:
            Subscription product details.
        """
        self._logger.info("Getting subscription", package_name=package_name, product_id=product_id)
        service = self._get_service()

        try:
            data = self._execute(
                service.monetization()
                .subscriptions()
                .get(packageName=package_name, productId=product_id)
            )
            return self._parse_subscription(package_name, data)

        except HttpError as e:
            self._logger.exception("Failed to get subscription", error=str(e))
            raise PlayStoreClientError(f"Failed to get subscription: {e.reason}") from e

    def create_subscription(
        self,
        package_name: str,
        product_id: str,
        subscription: dict[str, Any],
        regions_version: str = "",
    ) -> SubscriptionProduct:
        """Create a new subscription product.

        Args:
            package_name: App package name.
            product_id: Subscription product ID (query param).
            subscription: Subscription resource body.
            regions_version: Version of available regions the prices were made for
                (default: the current one, from Google).

        Returns:
            The created subscription product.
        """
        self._logger.info("Creating subscription", package_name=package_name, product_id=product_id)
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .subscriptions()
                .create(
                    packageName=package_name,
                    productId=product_id,
                    regionsVersion_version=self._regions_version(package_name, regions_version),
                    body=subscription,
                )
            )
            return self._parse_subscription(package_name, result)

        except HttpError as e:
            self._logger.exception("Failed to create subscription", error=str(e))
            raise PlayStoreClientError(f"Failed to create subscription: {e.reason}") from e

    def patch_subscription(
        self,
        package_name: str,
        product_id: str,
        subscription: dict[str, Any],
        update_mask: str,
        regions_version: str = "",
        *,
        allow_missing: bool = False,
    ) -> SubscriptionProduct:
        """Partially update an existing subscription product.

        Args:
            package_name: App package name.
            product_id: Subscription product ID.
            subscription: Partial Subscription resource body.
            update_mask: Comma-separated list of fields to update.
            regions_version: Version of available regions the prices were made for
                (default: the current one, from Google).
            allow_missing: Create it if it does not exist; update_mask is then ignored.

        Returns:
            The patched subscription product.
        """
        self._logger.info("Patching subscription", package_name=package_name, product_id=product_id)
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .subscriptions()
                .patch(
                    packageName=package_name,
                    productId=product_id,
                    updateMask=update_mask,
                    allowMissing=allow_missing,
                    regionsVersion_version=self._regions_version(package_name, regions_version),
                    body=subscription,
                )
            )
            return self._parse_subscription(package_name, result)

        except HttpError as e:
            self._logger.exception("Failed to patch subscription", error=str(e))
            raise PlayStoreClientError(f"Failed to patch subscription: {e.reason}") from e

    def delete_subscription(self, package_name: str, product_id: str) -> SubscriptionCatalogResult:
        """Delete a subscription product.

        Args:
            package_name: App package name.
            product_id: Subscription product ID.

        Returns:
            Action result with success status.
        """
        self._logger.info("Deleting subscription", package_name=package_name, product_id=product_id)
        service = self._get_service()

        try:
            self._execute(
                service.monetization()
                .subscriptions()
                .delete(packageName=package_name, productId=product_id)
            )

            return SubscriptionCatalogResult(
                success=True,
                package_name=package_name,
                product_id=product_id,
                message=f"Subscription {product_id} deleted successfully",
            )

        except Exception as e:
            return self._fail_result(
                SubscriptionCatalogResult,
                "Failed to delete subscription",
                e,
                package_name=package_name,
                product_id=product_id,
            )

    def batch_get_subscriptions(
        self, package_name: str, product_ids: list[str]
    ) -> list[SubscriptionProduct]:
        """Get details for multiple subscription products.

        Args:
            package_name: App package name.
            product_ids: List of subscription product IDs to retrieve.

        Returns:
            List of subscription products.
        """
        self._logger.info(
            "Batch getting subscriptions", package_name=package_name, count=len(product_ids)
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .subscriptions()
                .batchGet(packageName=package_name, productIds=product_ids)
            )

            return [
                self._parse_subscription(package_name, data)
                for data in result.get("subscriptions", [])
            ]

        except HttpError as e:
            self._logger.exception("Failed to batch get subscriptions", error=str(e))
            raise PlayStoreClientError(f"Failed to batch get subscriptions: {e.reason}") from e

    def batch_update_subscriptions(
        self, package_name: str, requests: list[dict[str, Any]]
    ) -> list[SubscriptionProduct]:
        """Update multiple subscription products in a single operation.

        Args:
            package_name: App package name.
            requests: List of UpdateSubscriptionRequest bodies.

        Returns:
            List of updated subscription products.
        """
        self._logger.info(
            "Batch updating subscriptions", package_name=package_name, count=len(requests)
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .subscriptions()
                .batchUpdate(
                    packageName=package_name,
                    body={"requests": self._with_regions_version(package_name, requests)},
                )
            )

            return [
                self._parse_subscription(package_name, data)
                for data in result.get("subscriptions", [])
            ]

        except HttpError as e:
            self._logger.exception("Failed to batch update subscriptions", error=str(e))
            raise PlayStoreClientError(f"Failed to batch update subscriptions: {e.reason}") from e

    # =========================================================================
    # Subscription Base Plans API
    # =========================================================================

    def activate_base_plan(
        self, package_name: str, product_id: str, base_plan_id: str
    ) -> SubscriptionProduct:
        """Activate a subscription base plan.

        Args:
            package_name: App package name.
            product_id: Parent subscription product ID.
            base_plan_id: Base plan ID to activate.

        Returns:
            The updated subscription product.
        """
        self._logger.info(
            "Activating base plan",
            package_name=package_name,
            product_id=product_id,
            base_plan_id=base_plan_id,
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .subscriptions()
                .basePlans()
                .activate(
                    packageName=package_name,
                    productId=product_id,
                    basePlanId=base_plan_id,
                    body={
                        "packageName": package_name,
                        "productId": product_id,
                        "basePlanId": base_plan_id,
                    },
                )
            )
            return self._parse_subscription(package_name, result)

        except HttpError as e:
            self._logger.exception("Failed to activate base plan", error=str(e))
            raise PlayStoreClientError(f"Failed to activate base plan: {e.reason}") from e

    def deactivate_base_plan(
        self, package_name: str, product_id: str, base_plan_id: str
    ) -> SubscriptionProduct:
        """Deactivate a subscription base plan.

        Args:
            package_name: App package name.
            product_id: Parent subscription product ID.
            base_plan_id: Base plan ID to deactivate.

        Returns:
            The updated subscription product.
        """
        self._logger.info(
            "Deactivating base plan",
            package_name=package_name,
            product_id=product_id,
            base_plan_id=base_plan_id,
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .subscriptions()
                .basePlans()
                .deactivate(
                    packageName=package_name,
                    productId=product_id,
                    basePlanId=base_plan_id,
                    body={
                        "packageName": package_name,
                        "productId": product_id,
                        "basePlanId": base_plan_id,
                    },
                )
            )
            return self._parse_subscription(package_name, result)

        except HttpError as e:
            self._logger.exception("Failed to deactivate base plan", error=str(e))
            raise PlayStoreClientError(f"Failed to deactivate base plan: {e.reason}") from e

    def delete_base_plan(
        self, package_name: str, product_id: str, base_plan_id: str
    ) -> SubscriptionCatalogResult:
        """Delete a subscription base plan.

        Args:
            package_name: App package name.
            product_id: Parent subscription product ID.
            base_plan_id: Base plan ID to delete.

        Returns:
            Action result with success status.
        """
        self._logger.info(
            "Deleting base plan",
            package_name=package_name,
            product_id=product_id,
            base_plan_id=base_plan_id,
        )
        service = self._get_service()

        try:
            self._execute(
                service.monetization()
                .subscriptions()
                .basePlans()
                .delete(
                    packageName=package_name,
                    productId=product_id,
                    basePlanId=base_plan_id,
                )
            )

            return SubscriptionCatalogResult(
                success=True,
                package_name=package_name,
                product_id=product_id,
                message=f"Base plan {base_plan_id} deleted successfully",
            )

        except Exception as e:
            return self._fail_result(
                SubscriptionCatalogResult,
                "Failed to delete base plan",
                e,
                package_name=package_name,
                product_id=product_id,
            )

    def migrate_base_plan_prices(
        self,
        package_name: str,
        product_id: str,
        base_plan_id: str,
        request: dict[str, Any],
    ) -> dict[str, Any]:
        """Migrate subscribers to the current base plan prices.

        Args:
            package_name: App package name.
            product_id: Parent subscription product ID.
            base_plan_id: Base plan ID whose prices to migrate.
            request: MigrateBasePlanPricesRequest body.

        Returns:
            The raw MigrateBasePlanPricesResponse dict.
        """
        self._logger.info(
            "Migrating base plan prices",
            package_name=package_name,
            product_id=product_id,
            base_plan_id=base_plan_id,
        )
        service = self._get_service()

        try:
            result: dict[str, Any] = self._execute(
                service.monetization()
                .subscriptions()
                .basePlans()
                .migratePrices(
                    packageName=package_name,
                    productId=product_id,
                    basePlanId=base_plan_id,
                    body=self._with_regions_version(package_name, [request])[0],
                )
            )
            return result

        except HttpError as e:
            self._logger.exception("Failed to migrate base plan prices", error=str(e))
            raise PlayStoreClientError(f"Failed to migrate base plan prices: {e.reason}") from e

    def batch_migrate_base_plan_prices(
        self,
        package_name: str,
        product_id: str,
        requests: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Migrate prices for multiple base plans in a single operation.

        Args:
            package_name: App package name.
            product_id: Parent subscription product ID.
            requests: List of MigrateBasePlanPricesRequest bodies.

        Returns:
            The raw BatchMigrateBasePlanPricesResponse dict.
        """
        self._logger.info(
            "Batch migrating base plan prices",
            package_name=package_name,
            product_id=product_id,
            count=len(requests),
        )
        service = self._get_service()

        try:
            result: dict[str, Any] = self._execute(
                service.monetization()
                .subscriptions()
                .basePlans()
                .batchMigratePrices(
                    packageName=package_name,
                    productId=product_id,
                    body={"requests": self._with_regions_version(package_name, requests)},
                )
            )
            return result

        except HttpError as e:
            self._logger.exception("Failed to batch migrate base plan prices", error=str(e))
            raise PlayStoreClientError(
                f"Failed to batch migrate base plan prices: {e.reason}"
            ) from e

    def batch_update_base_plan_states(
        self,
        package_name: str,
        product_id: str,
        requests: list[dict[str, Any]],
    ) -> list[SubscriptionProduct]:
        """Activate or deactivate multiple base plans in a single operation.

        Args:
            package_name: App package name.
            product_id: Parent subscription product ID.
            requests: List of UpdateBasePlanStateRequest bodies (each with a
                nested activateBasePlanRequest or deactivateBasePlanRequest).

        Returns:
            The updated subscriptions, one per request in order.
        """
        self._logger.info(
            "Batch updating base plan states",
            package_name=package_name,
            product_id=product_id,
            count=len(requests),
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .subscriptions()
                .basePlans()
                .batchUpdateStates(
                    packageName=package_name,
                    productId=product_id,
                    body={"requests": requests},
                )
            )
            return [
                self._parse_subscription(package_name, sub)
                for sub in result.get("subscriptions", [])
            ]

        except HttpError as e:
            self._logger.exception("Failed to batch update base plan states", error=str(e))
            raise PlayStoreClientError(
                f"Failed to batch update base plan states: {e.reason}"
            ) from e

    # =========================================================================
    # Subscription Offers API
    # =========================================================================

    @staticmethod
    def _parse_subscription_offer(offer_data: dict[str, Any]) -> SubscriptionOffer:
        """Parse a SubscriptionOffer API resource into a SubscriptionOffer model."""
        return SubscriptionOffer(
            package_name=offer_data.get("packageName", ""),
            product_id=offer_data.get("productId", ""),
            base_plan_id=offer_data.get("basePlanId", ""),
            offer_id=offer_data.get("offerId", ""),
            state=offer_data.get("state"),
            offer_tags=[
                tag["tag"] for tag in offer_data.get("offerTags", []) if tag.get("tag") is not None
            ],
            phases=offer_data.get("phases", []),
            targeting=offer_data.get("targeting"),
            regional_configs=offer_data.get("regionalConfigs", []),
            other_regions_config=offer_data.get("otherRegionsConfig"),
            regions_version=offer_data.get("regionsVersion", {}).get("version"),
        )

    def get_subscription_offer(
        self, package_name: str, product_id: str, base_plan_id: str, offer_id: str
    ) -> SubscriptionOffer:
        """Get details of a specific subscription offer.

        Args:
            package_name: App package name.
            product_id: Parent subscription product ID.
            base_plan_id: Parent base plan ID.
            offer_id: Subscription offer ID.

        Returns:
            The subscription offer details.
        """
        self._logger.info(
            "Getting subscription offer",
            package_name=package_name,
            product_id=product_id,
            base_plan_id=base_plan_id,
            offer_id=offer_id,
        )
        service = self._get_service()

        try:
            data = self._execute(
                service.monetization()
                .subscriptions()
                .basePlans()
                .offers()
                .get(
                    packageName=package_name,
                    productId=product_id,
                    basePlanId=base_plan_id,
                    offerId=offer_id,
                )
            )
            return self._parse_subscription_offer(data)

        except HttpError as e:
            self._logger.exception("Failed to get subscription offer", error=str(e))
            raise PlayStoreClientError(f"Failed to get subscription offer: {e.reason}") from e

    def list_subscription_offers(
        self, package_name: str, product_id: str, base_plan_id: str
    ) -> list[SubscriptionOffer]:
        """List all offers for a subscription base plan.

        Args:
            package_name: App package name.
            product_id: Parent subscription product ID.
            base_plan_id: Parent base plan ID ('-' wildcard allowed).

        Returns:
            List of subscription offers.
        """
        self._logger.info(
            "Listing subscription offers",
            package_name=package_name,
            product_id=product_id,
            base_plan_id=base_plan_id,
        )
        service = self._get_service()

        try:
            offers: list[SubscriptionOffer] = []
            page_token: str | None = None
            while True:
                kwargs: dict[str, Any] = {
                    "packageName": package_name,
                    "productId": product_id,
                    "basePlanId": base_plan_id,
                }
                if page_token:
                    kwargs["pageToken"] = page_token
                result = self._execute(
                    service.monetization().subscriptions().basePlans().offers().list(**kwargs)
                )
                offers.extend(
                    self._parse_subscription_offer(offer)
                    for offer in result.get("subscriptionOffers", [])
                )
                page_token = result.get("nextPageToken")
                if not page_token:
                    break

            return offers

        except HttpError as e:
            self._logger.exception("Failed to list subscription offers", error=str(e))
            raise PlayStoreClientError(f"Failed to list subscription offers: {e.reason}") from e

    def create_subscription_offer(
        self,
        package_name: str,
        product_id: str,
        base_plan_id: str,
        offer_id: str,
        offer: dict[str, Any],
        regions_version: str = "",
    ) -> SubscriptionOffer:
        """Create a new subscription offer.

        Args:
            package_name: App package name.
            product_id: Parent subscription product ID.
            base_plan_id: Parent base plan ID.
            offer_id: Subscription offer ID (query param).
            offer: SubscriptionOffer resource body.
            regions_version: Version of available regions the prices were made for
                (default: the current one, from Google).

        Returns:
            The created subscription offer.
        """
        self._logger.info(
            "Creating subscription offer",
            package_name=package_name,
            product_id=product_id,
            base_plan_id=base_plan_id,
            offer_id=offer_id,
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .subscriptions()
                .basePlans()
                .offers()
                .create(
                    packageName=package_name,
                    productId=product_id,
                    basePlanId=base_plan_id,
                    offerId=offer_id,
                    regionsVersion_version=self._regions_version(package_name, regions_version),
                    body=offer,
                )
            )
            return self._parse_subscription_offer(result)

        except HttpError as e:
            self._logger.exception("Failed to create subscription offer", error=str(e))
            raise PlayStoreClientError(f"Failed to create subscription offer: {e.reason}") from e

    def patch_subscription_offer(
        self,
        package_name: str,
        product_id: str,
        base_plan_id: str,
        offer_id: str,
        offer: dict[str, Any],
        update_mask: str,
        regions_version: str = "",
        *,
        allow_missing: bool = False,
    ) -> SubscriptionOffer:
        """Partially update an existing subscription offer.

        Args:
            package_name: App package name.
            product_id: Parent subscription product ID.
            base_plan_id: Parent base plan ID.
            offer_id: Subscription offer ID.
            offer: Partial SubscriptionOffer resource body.
            update_mask: Comma-separated list of fields to update.
            regions_version: Version of available regions the prices were made for
                (default: the current one, from Google).
            allow_missing: Create it if it does not exist; update_mask is then ignored.

        Returns:
            The patched subscription offer.
        """
        self._logger.info(
            "Patching subscription offer",
            package_name=package_name,
            product_id=product_id,
            base_plan_id=base_plan_id,
            offer_id=offer_id,
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .subscriptions()
                .basePlans()
                .offers()
                .patch(
                    packageName=package_name,
                    productId=product_id,
                    basePlanId=base_plan_id,
                    offerId=offer_id,
                    updateMask=update_mask,
                    allowMissing=allow_missing,
                    regionsVersion_version=self._regions_version(package_name, regions_version),
                    body=offer,
                )
            )
            return self._parse_subscription_offer(result)

        except HttpError as e:
            self._logger.exception("Failed to patch subscription offer", error=str(e))
            raise PlayStoreClientError(f"Failed to patch subscription offer: {e.reason}") from e

    def activate_subscription_offer(
        self, package_name: str, product_id: str, base_plan_id: str, offer_id: str
    ) -> SubscriptionOffer:
        """Activate a subscription offer.

        Args:
            package_name: App package name.
            product_id: Parent subscription product ID.
            base_plan_id: Parent base plan ID.
            offer_id: Subscription offer ID to activate.

        Returns:
            The updated subscription offer.
        """
        self._logger.info(
            "Activating subscription offer",
            package_name=package_name,
            product_id=product_id,
            base_plan_id=base_plan_id,
            offer_id=offer_id,
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .subscriptions()
                .basePlans()
                .offers()
                .activate(
                    packageName=package_name,
                    productId=product_id,
                    basePlanId=base_plan_id,
                    offerId=offer_id,
                    body={
                        "packageName": package_name,
                        "productId": product_id,
                        "basePlanId": base_plan_id,
                        "offerId": offer_id,
                    },
                )
            )
            return self._parse_subscription_offer(result)

        except HttpError as e:
            self._logger.exception("Failed to activate subscription offer", error=str(e))
            raise PlayStoreClientError(f"Failed to activate subscription offer: {e.reason}") from e

    def deactivate_subscription_offer(
        self, package_name: str, product_id: str, base_plan_id: str, offer_id: str
    ) -> SubscriptionOffer:
        """Deactivate a subscription offer.

        Args:
            package_name: App package name.
            product_id: Parent subscription product ID.
            base_plan_id: Parent base plan ID.
            offer_id: Subscription offer ID to deactivate.

        Returns:
            The updated subscription offer.
        """
        self._logger.info(
            "Deactivating subscription offer",
            package_name=package_name,
            product_id=product_id,
            base_plan_id=base_plan_id,
            offer_id=offer_id,
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .subscriptions()
                .basePlans()
                .offers()
                .deactivate(
                    packageName=package_name,
                    productId=product_id,
                    basePlanId=base_plan_id,
                    offerId=offer_id,
                    body={
                        "packageName": package_name,
                        "productId": product_id,
                        "basePlanId": base_plan_id,
                        "offerId": offer_id,
                    },
                )
            )
            return self._parse_subscription_offer(result)

        except HttpError as e:
            self._logger.exception("Failed to deactivate subscription offer", error=str(e))
            raise PlayStoreClientError(
                f"Failed to deactivate subscription offer: {e.reason}"
            ) from e

    def delete_subscription_offer(
        self, package_name: str, product_id: str, base_plan_id: str, offer_id: str
    ) -> SubscriptionCatalogResult:
        """Delete a subscription offer.

        Args:
            package_name: App package name.
            product_id: Parent subscription product ID.
            base_plan_id: Parent base plan ID.
            offer_id: Subscription offer ID to delete.

        Returns:
            Action result with success status.
        """
        self._logger.info(
            "Deleting subscription offer",
            package_name=package_name,
            product_id=product_id,
            base_plan_id=base_plan_id,
            offer_id=offer_id,
        )
        service = self._get_service()

        try:
            self._execute(
                service.monetization()
                .subscriptions()
                .basePlans()
                .offers()
                .delete(
                    packageName=package_name,
                    productId=product_id,
                    basePlanId=base_plan_id,
                    offerId=offer_id,
                )
            )

            return SubscriptionCatalogResult(
                success=True,
                package_name=package_name,
                product_id=product_id,
                message=f"Subscription offer {offer_id} deleted successfully",
            )

        except Exception as e:
            return self._fail_result(
                SubscriptionCatalogResult,
                "Failed to delete subscription offer",
                e,
                package_name=package_name,
                product_id=product_id,
            )

    def batch_get_subscription_offers(
        self,
        package_name: str,
        product_id: str,
        base_plan_id: str,
        requests: list[dict[str, Any]],
    ) -> list[SubscriptionOffer]:
        """Get details for multiple subscription offers in a single operation.

        Args:
            package_name: App package name.
            product_id: Parent subscription product ID.
            base_plan_id: Parent base plan ID ('-' wildcard allowed).
            requests: List of GetSubscriptionOfferRequest bodies.

        Returns:
            List of subscription offers.
        """
        self._logger.info(
            "Batch getting subscription offers",
            package_name=package_name,
            product_id=product_id,
            base_plan_id=base_plan_id,
            count=len(requests),
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .subscriptions()
                .basePlans()
                .offers()
                .batchGet(
                    packageName=package_name,
                    productId=product_id,
                    basePlanId=base_plan_id,
                    body={"requests": requests},
                )
            )
            return [
                self._parse_subscription_offer(offer)
                for offer in result.get("subscriptionOffers", [])
            ]

        except HttpError as e:
            self._logger.exception("Failed to batch get subscription offers", error=str(e))
            raise PlayStoreClientError(
                f"Failed to batch get subscription offers: {e.reason}"
            ) from e

    def batch_update_subscription_offers(
        self,
        package_name: str,
        product_id: str,
        base_plan_id: str,
        requests: list[dict[str, Any]],
    ) -> list[SubscriptionOffer]:
        """Update multiple subscription offers in a single operation.

        Args:
            package_name: App package name.
            product_id: Parent subscription product ID.
            base_plan_id: Parent base plan ID ('-' wildcard allowed).
            requests: List of UpdateSubscriptionOfferRequest bodies.

        Returns:
            List of updated subscription offers.
        """
        self._logger.info(
            "Batch updating subscription offers",
            package_name=package_name,
            product_id=product_id,
            base_plan_id=base_plan_id,
            count=len(requests),
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .subscriptions()
                .basePlans()
                .offers()
                .batchUpdate(
                    packageName=package_name,
                    productId=product_id,
                    basePlanId=base_plan_id,
                    body={"requests": self._with_regions_version(package_name, requests)},
                )
            )
            return [
                self._parse_subscription_offer(offer)
                for offer in result.get("subscriptionOffers", [])
            ]

        except HttpError as e:
            self._logger.exception("Failed to batch update subscription offers", error=str(e))
            raise PlayStoreClientError(
                f"Failed to batch update subscription offers: {e.reason}"
            ) from e

    def batch_update_subscription_offer_states(
        self,
        package_name: str,
        product_id: str,
        base_plan_id: str,
        requests: list[dict[str, Any]],
    ) -> list[SubscriptionOffer]:
        """Activate or deactivate multiple subscription offers in a single operation.

        Args:
            package_name: App package name.
            product_id: Parent subscription product ID.
            base_plan_id: Parent base plan ID ('-' wildcard allowed).
            requests: List of UpdateSubscriptionOfferStateRequest bodies (each with a
                nested activateSubscriptionOfferRequest or
                deactivateSubscriptionOfferRequest).

        Returns:
            The updated subscription offers, one per request in order.
        """
        self._logger.info(
            "Batch updating subscription offer states",
            package_name=package_name,
            product_id=product_id,
            base_plan_id=base_plan_id,
            count=len(requests),
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.monetization()
                .subscriptions()
                .basePlans()
                .offers()
                .batchUpdateStates(
                    packageName=package_name,
                    productId=product_id,
                    basePlanId=base_plan_id,
                    body={"requests": requests},
                )
            )
            return [
                self._parse_subscription_offer(offer)
                for offer in result.get("subscriptionOffers", [])
            ]

        except HttpError as e:
            self._logger.exception("Failed to batch update subscription offer states", error=str(e))
            raise PlayStoreClientError(
                f"Failed to batch update subscription offer states: {e.reason}"
            ) from e

    # =========================================================================
    # Store Listings API
    # =========================================================================

    def get_listing(self, package_name: str, language: str = "en-US") -> Listing:
        """Get store listing for a specific language.

        Args:
            package_name: App package name.
            language: Language code (e.g., en-US, es-ES).

        Returns:
            Store listing information.
        """
        self._logger.info("Getting store listing", package_name=package_name, language=language)
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            listing_data = self._execute(
                service.edits()
                .listings()
                .get(packageName=package_name, editId=edit_id, language=language)
            )

            return Listing(
                language=language,
                title=listing_data.get("title"),
                full_description=listing_data.get("fullDescription"),
                short_description=listing_data.get("shortDescription"),
                video=listing_data.get("video"),
            )
        except HttpError as e:
            self._logger.exception("Failed to get store listing", error=str(e))
            raise PlayStoreClientError(f"Failed to get store listing: {e.reason}") from e
        finally:
            self._delete_edit(package_name, edit_id)

    def update_listing(
        self,
        package_name: str,
        language: str,
        title: str | None = None,
        full_description: str | None = None,
        short_description: str | None = None,
        video: str | None = None,
    ) -> ListingUpdateResult:
        """Update store listing for a specific language.

        Args:
            package_name: App package name.
            language: Language code (e.g., en-US, es-ES).
            title: App title (max 50 characters).
            full_description: Full description (max 4000 characters).
            short_description: Short description (max 80 characters).
            video: YouTube video URL.

        Returns:
            Update result.
        """
        self._logger.info("Updating store listing", package_name=package_name, language=language)
        given = {
            "title": title,
            "fullDescription": full_description,
            "shortDescription": short_description,
            "video": video,
        }
        fields = {name: value for name, value in given.items() if value is not None}

        def change(service: AndroidPublisherResource, edit_id: str) -> None:
            try:
                self._execute(
                    service.edits()
                    .listings()
                    .get(packageName=package_name, editId=edit_id, language=language)
                )
            except HttpError as e:
                # Only a 404 means that there is no listing to keep.
                if int(e.resp.status) != 404:
                    raise
                self._execute(
                    service.edits()
                    .listings()
                    .update(
                        packageName=package_name,
                        editId=edit_id,
                        language=language,
                        body={"language": language, **fields},
                    )
                )
            else:
                self._execute(
                    service.edits()
                    .listings()
                    .patch(packageName=package_name, editId=edit_id, language=language, body=fields)
                )

        try:
            self._change_in_edit(package_name, change)
        except Exception as e:
            return self._fail_result(
                ListingUpdateResult,
                "Failed to update listing",
                e,
                package_name=package_name,
                language=language,
            )
        return ListingUpdateResult(
            success=True,
            package_name=package_name,
            language=language,
            message=f"Successfully updated listing for {language}",
        )

    def _read_listings(
        self, service: AndroidPublisherResource, package_name: str, edit_id: str
    ) -> list[Listing]:
        result = self._execute(
            service.edits().listings().list(packageName=package_name, editId=edit_id)
        )
        listings = [
            Listing(
                language=listing_data.get("language", ""),
                title=listing_data.get("title"),
                full_description=listing_data.get("fullDescription"),
                short_description=listing_data.get("shortDescription"),
                video=listing_data.get("video"),
            )
            for listing_data in result.get("listings", [])
        ]
        # A fixed order: a confirmation compares this list with an earlier one.
        return sorted(listings, key=lambda listing: listing.language)

    def list_all_listings(self, package_name: str) -> list[Listing]:
        """List all store listings for all languages.

        Args:
            package_name: App package name.

        Returns:
            List of store listings.
        """
        self._logger.info("Listing all store listings", package_name=package_name)
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            return self._read_listings(service, package_name, edit_id)
        except HttpError as e:
            self._logger.exception("Failed to list store listings", error=str(e))
            raise PlayStoreClientError(f"Failed to list store listings: {e.reason}") from e
        finally:
            self._delete_edit(package_name, edit_id)

    # =========================================================================
    # Testers API
    # =========================================================================

    def get_testers(self, package_name: str, track: str) -> TesterInfo:
        """Get testers for a specific track.

        Args:
            package_name: App package name.
            track: Track name (internal, alpha, beta).

        Returns:
            Tester information.
        """
        self._logger.info("Getting testers", package_name=package_name, track=track)
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            testers_data = self._execute(
                service.edits().testers().get(packageName=package_name, editId=edit_id, track=track)
            )

            return TesterInfo(
                track=track,
                # API limitation: only returns googleGroups[], not individual tester emails
                google_groups=testers_data.get("googleGroups", []),
            )
        except HttpError as e:
            if e.resp.status == 404:
                # No testers configured
                return TesterInfo(track=track, google_groups=[])
            raise PlayStoreClientError(f"Failed to get testers: {e.reason}") from e
        finally:
            self._delete_edit(package_name, edit_id)

    def update_testers(
        self,
        package_name: str,
        track: str,
        google_groups: list[str],
    ) -> dict[str, Any]:
        """Update testers for a specific track.

        Args:
            package_name: App package name.
            track: Track name (internal, alpha, beta).
            google_groups: List of Google Group email addresses.

        Returns:
            Update result dict.
        """
        self._logger.info(
            "Updating testers",
            package_name=package_name,
            track=track,
            count=len(google_groups),
        )
        edit_id: str | None = None
        try:
            service = self._get_service()
            edit_id = self._create_edit(package_name)

            self._execute(
                service.edits()
                .testers()
                .update(
                    packageName=package_name,
                    editId=edit_id,
                    track=track,
                    body={"googleGroups": google_groups},
                )
            )

            self._commit_edit(package_name, edit_id)

            return {"success": True, "track": track, "google_groups": google_groups}

        except HttpError as e:
            self._logger.exception("Failed to update testers", error=str(e))
            if edit_id is not None:
                self._delete_edit(package_name, edit_id)
            return {"success": False, "track": track, "error": str(e)}
        except Exception as e:
            self._logger.exception("Failed to update testers", error=str(e))
            if edit_id is not None:
                self._discard_failed_edit(package_name, edit_id, e)
            return {"success": False, "track": track, "error": str(e)}

    # =========================================================================
    # Orders API
    # =========================================================================

    @staticmethod
    def _parse_order(package_name: str, order_data: dict[str, Any]) -> Order:
        """Parse an Orders API resource into an Order model.

        The v3 Order resource carries product IDs inside ``lineItems`` and the
        order status in ``state`` (a string enum); it has no top-level
        ``productId`` or ``purchaseState``.
        """
        line_items = [
            OrderLineItem(
                product_id=item.get("productId"),
                product_title=item.get("productTitle"),
                listing_price=item.get("listingPrice"),
                total=item.get("total"),
                tax=item.get("tax"),
                subscription_details=item.get("subscriptionDetails"),
                one_time_purchase_details=item.get("oneTimePurchaseDetails"),
            )
            for item in order_data.get("lineItems", [])
        ]
        return Order(
            order_id=order_data.get("orderId", ""),
            package_name=package_name,
            state=order_data.get("state"),
            line_items=line_items,
            product_ids=[li.product_id for li in line_items if li.product_id],
            purchase_token=order_data.get("purchaseToken"),
            create_time=_parse_rfc3339(order_data.get("createTime")),
            last_event_time=_parse_rfc3339(order_data.get("lastEventTime")),
            total=order_data.get("total"),
            tax=order_data.get("tax"),
            developer_revenue=order_data.get("developerRevenueInBuyerCurrency"),
            buyer_country=order_data.get("buyerAddress", {}).get("buyerCountry"),
            sales_channel=order_data.get("salesChannel"),
            order_details=order_data.get("orderDetails"),
            order_history=order_data.get("orderHistory"),
            points_details=order_data.get("pointsDetails"),
        )

    def get_order(self, package_name: str, order_id: str) -> Order:
        """Get order details.

        Args:
            package_name: App package name.
            order_id: Order ID.

        Returns:
            Order information.
        """
        self._logger.info("Getting order", package_name=package_name, order_id=order_id)
        service = self._get_service()

        try:
            order_data = self._execute(
                service.orders().get(packageName=package_name, orderId=order_id)
            )

            order = self._parse_order(package_name, order_data)
            # The response normally echoes orderId; fall back to the requested id.
            if not order.order_id:
                order.order_id = order_id
            return order

        except HttpError as e:
            self._logger.exception("Failed to get order", error=str(e))
            raise PlayStoreClientError(f"Failed to get order: {e.reason}") from e

    def batch_get_orders(self, package_name: str, order_ids: list[str]) -> list[Order]:
        """Get details for multiple orders.

        Args:
            package_name: App package name.
            order_ids: List of order IDs to retrieve.

        Returns:
            List of orders.
        """
        self._logger.info("Batch getting orders", package_name=package_name, count=len(order_ids))
        service = self._get_service()

        try:
            # NOTE: googleapiclient method is lowercase "batchget" (per the discovery doc).
            result = self._execute(
                service.orders().batchget(packageName=package_name, orderIds=order_ids)
            )

            return [
                self._parse_order(package_name, order_data)
                for order_data in result.get("orders", [])
            ]

        except HttpError as e:
            self._logger.exception("Failed to batch get orders", error=str(e))
            raise PlayStoreClientError(f"Failed to batch get orders: {e.reason}") from e

    # =========================================================================
    # Expansion Files API
    # =========================================================================

    def get_expansion_file(
        self,
        package_name: str,
        version_code: int,
        expansion_file_type: str = "main",
    ) -> ExpansionFile:
        """Get expansion file information.

        Args:
            package_name: App package name.
            version_code: APK version code.
            expansion_file_type: Type of expansion file (main or patch).

        Returns:
            Expansion file information.
        """
        self._logger.info(
            "Getting expansion file",
            package_name=package_name,
            version_code=version_code,
            type=expansion_file_type,
        )
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            expansion_data = self._execute(
                service.edits()
                .expansionfiles()
                .get(
                    packageName=package_name,
                    editId=edit_id,
                    apkVersionCode=version_code,
                    expansionFileType=expansion_file_type,
                )
            )

            return ExpansionFile(
                version_code=version_code,
                expansion_file_type=expansion_file_type,
                file_size=expansion_data.get("fileSize"),
                references_version=expansion_data.get("referencesVersion"),
            )

        except HttpError as e:
            if e.resp.status == 404:
                # No expansion file
                return ExpansionFile(
                    version_code=version_code,
                    expansion_file_type=expansion_file_type,
                )
            self._logger.exception("Failed to get expansion file", error=str(e))
            raise PlayStoreClientError(f"Failed to get expansion file: {e.reason}") from e
        finally:
            self._delete_edit(package_name, edit_id)

    # =========================================================================
    # Edit Uploads API (apks, bundles, deobfuscation files, expansion files)
    # =========================================================================

    def list_apks(self, package_name: str) -> list[Apk]:
        """List the APKs currently attached to a new edit.

        Args:
            package_name: App package name.

        Returns:
            List of APKs with their version codes and binary hashes.
        """
        self._logger.info("Listing APKs", package_name=package_name)
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            result = self._execute(
                service.edits().apks().list(packageName=package_name, editId=edit_id)
            )
            apks: list[Apk] = []
            for apk_data in result.get("apks", []):
                binary = apk_data.get("binary") or {}
                apks.append(
                    Apk(
                        package_name=package_name,
                        version_code=int(apk_data.get("versionCode", 0)),
                        sha1=binary.get("sha1"),
                        sha256=binary.get("sha256"),
                    )
                )
            return apks
        except HttpError as e:
            self._logger.exception("Failed to list APKs", error=str(e))
            raise PlayStoreClientError(f"Failed to list APKs: {e.reason}") from e
        finally:
            self._delete_edit(package_name, edit_id)

    def list_bundles(self, package_name: str) -> list[Bundle]:
        """List the app bundles currently attached to a new edit.

        Args:
            package_name: App package name.

        Returns:
            List of app bundles with their version codes and hashes.
        """
        self._logger.info("Listing bundles", package_name=package_name)
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            result = self._execute(
                service.edits().bundles().list(packageName=package_name, editId=edit_id)
            )
            return [
                Bundle(
                    package_name=package_name,
                    version_code=int(bundle_data.get("versionCode", 0)),
                    sha1=bundle_data.get("sha1"),
                    sha256=bundle_data.get("sha256"),
                )
                for bundle_data in result.get("bundles", [])
            ]
        except HttpError as e:
            self._logger.exception("Failed to list bundles", error=str(e))
            raise PlayStoreClientError(f"Failed to list bundles: {e.reason}") from e
        finally:
            self._delete_edit(package_name, edit_id)

    def upload_apk(self, package_name: str, apk_path: str, *, commit: bool = True) -> Apk:
        """Upload an APK to a new edit, committing it unless asked not to.

        Args:
            package_name: App package name.
            apk_path: Local path to the APK file.
            commit: Commit the edit on success (default). When False the edit
                is discarded instead, so the upload is validated by Play
                without publishing a draft or consuming the version code.

        Returns:
            The uploaded APK with its version code and binary hashes.
        """
        self._logger.info(
            "Uploading APK", package_name=package_name, apk_path=apk_path, commit=commit
        )
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            apk_path = self._confine_upload_path(apk_path)
            media = MediaFileUpload(
                apk_path,
                mimetype=_MIME_TYPE_APK,
                resumable=True,
            )
            data = self._execute(
                service.edits()
                .apks()
                .upload(packageName=package_name, editId=edit_id, media_body=media),
                upload=True,
            )
            self._finish_upload_edit(package_name, edit_id, commit=commit)
            binary = data.get("binary") or {}
            return Apk(
                package_name=package_name,
                version_code=int(data.get("versionCode", 0)),
                sha1=binary.get("sha1"),
                sha256=binary.get("sha256"),
            )
        except HttpError as e:
            self._logger.exception("Failed to upload APK", error=str(e))
            self._delete_edit(package_name, edit_id)
            raise PlayStoreClientError(f"Failed to upload APK: {_http_error_detail(e)}") from e
        except Exception as e:
            self._logger.exception("Failed to upload APK", error=str(e))
            self._discard_failed_edit(package_name, edit_id, e)
            raise PlayStoreClientError(self._upload_failure_message("APK", e)) from e

    def upload_bundle(
        self,
        package_name: str,
        bundle_path: str,
        *,
        commit: bool = True,
        device_tier_config_id: str = "",
    ) -> Bundle:
        """Upload an app bundle (.aab) to a new edit, committing it unless asked not to.

        Args:
            package_name: App package name.
            bundle_path: Local path to the app bundle (.aab) file.
            commit: Commit the edit on success (default). When False the edit
                is discarded instead, so the bundle is validated by Play
                without publishing a draft or consuming the version code —
                useful for telling a rejected artifact apart from a failing
                Play backend without spending version codes on the attempts.
            device_tier_config_id: Device tier config to build the APKs with, or "LATEST".

        Returns:
            The uploaded app bundle with its version code and hashes.
        """
        self._logger.info(
            "Uploading bundle",
            package_name=package_name,
            bundle_path=bundle_path,
            commit=commit,
        )
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            bundle_path = self._confine_upload_path(bundle_path)
            media = MediaFileUpload(
                bundle_path,
                mimetype=_MIME_TYPE_AAB,
                resumable=True,
            )
            arguments: dict[str, Any] = {
                "packageName": package_name,
                "editId": edit_id,
                "media_body": media,
            }
            if device_tier_config_id.strip():
                arguments["deviceTierConfigId"] = device_tier_config_id.strip()
            data = self._execute(
                service.edits().bundles().upload(**arguments),
                upload=True,
            )
            self._finish_upload_edit(package_name, edit_id, commit=commit)
            return Bundle(
                package_name=package_name,
                version_code=int(data.get("versionCode", 0)),
                sha1=data.get("sha1"),
                sha256=data.get("sha256"),
            )
        except HttpError as e:
            self._logger.exception("Failed to upload bundle", error=str(e))
            self._delete_edit(package_name, edit_id)
            raise PlayStoreClientError(f"Failed to upload bundle: {_http_error_detail(e)}") from e
        except Exception as e:
            self._logger.exception("Failed to upload bundle", error=str(e))
            self._discard_failed_edit(package_name, edit_id, e)
            raise PlayStoreClientError(self._upload_failure_message("bundle", e)) from e

    def _finish_upload_edit(self, package_name: str, edit_id: str, *, commit: bool) -> None:
        """Commit the edit an upload went into, or discard it when ``commit`` is False."""
        if commit:
            self._commit_edit(package_name, edit_id)
            return
        self._logger.info(
            "Discarding edit after upload (commit=False)",
            package_name=package_name,
            edit_id=edit_id,
        )
        self._delete_edit(package_name, edit_id)

    def _upload_failure_message(self, label: str, error: Exception) -> str:
        """Message for a non-HTTP upload failure, naming a timeout as a timeout."""
        if _is_timeout_error(error):
            return _timeout_message(f"{label} upload", self._upload_timeout(), error)
        return f"Failed to upload {label}: {error}"

    def upload_deobfuscation_file(
        self,
        package_name: str,
        version_code: int,
        file_path: str,
        deobfuscation_file_type: str = "proguard",
    ) -> DeobfuscationFile:
        """Upload a deobfuscation (mapping/symbol) file for an APK version.

        Args:
            package_name: App package name.
            version_code: APK version code the file applies to.
            file_path: Local path to the deobfuscation file.
            deobfuscation_file_type: Type of file (proguard or nativeCode).

        Returns:
            The uploaded deobfuscation file configuration.
        """
        self._logger.info(
            "Uploading deobfuscation file",
            package_name=package_name,
            version_code=version_code,
            type=deobfuscation_file_type,
        )
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            file_path = self._confine_upload_path(file_path)
            media = MediaFileUpload(file_path, mimetype=_MIME_TYPE_AAB, resumable=True)
            data = self._execute(
                service.edits()
                .deobfuscationfiles()
                .upload(
                    packageName=package_name,
                    editId=edit_id,
                    apkVersionCode=version_code,
                    deobfuscationFileType=deobfuscation_file_type,
                    media_body=media,
                ),
                upload=True,
            )
            self._commit_edit(package_name, edit_id)
            deobfuscation_file = data.get("deobfuscationFile") or {}
            return DeobfuscationFile(
                package_name=package_name,
                version_code=version_code,
                symbol_type=deobfuscation_file.get("symbolType"),
            )
        except HttpError as e:
            self._logger.exception("Failed to upload deobfuscation file", error=str(e))
            self._delete_edit(package_name, edit_id)
            raise PlayStoreClientError(
                f"Failed to upload deobfuscation file: {_http_error_detail(e)}"
            ) from e
        except Exception as e:
            self._logger.exception("Failed to upload deobfuscation file", error=str(e))
            self._discard_failed_edit(package_name, edit_id, e)
            raise PlayStoreClientError(self._upload_failure_message("deobfuscation file", e)) from e

    def upload_expansion_file(
        self,
        package_name: str,
        version_code: int,
        file_path: str,
        expansion_file_type: str = "main",
    ) -> ExpansionFile:
        """Upload an APK expansion file for an APK version.

        Args:
            package_name: App package name.
            version_code: APK version code the file applies to.
            file_path: Local path to the expansion file.
            expansion_file_type: Type of expansion file (main or patch).

        Returns:
            The uploaded expansion file information.
        """
        self._logger.info(
            "Uploading expansion file",
            package_name=package_name,
            version_code=version_code,
            type=expansion_file_type,
        )
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            file_path = self._confine_upload_path(file_path)
            media = MediaFileUpload(file_path, mimetype=_MIME_TYPE_AAB, resumable=True)
            data = self._execute(
                service.edits()
                .expansionfiles()
                .upload(
                    packageName=package_name,
                    editId=edit_id,
                    apkVersionCode=version_code,
                    expansionFileType=expansion_file_type,
                    media_body=media,
                ),
                upload=True,
            )
            self._commit_edit(package_name, edit_id)
            expansion_file = data.get("expansionFile") or {}
            return ExpansionFile(
                version_code=version_code,
                expansion_file_type=expansion_file_type,
                file_size=expansion_file.get("fileSize"),
                references_version=expansion_file.get("referencesVersion"),
            )
        except HttpError as e:
            self._logger.exception("Failed to upload expansion file", error=str(e))
            self._delete_edit(package_name, edit_id)
            raise PlayStoreClientError(
                f"Failed to upload expansion file: {_http_error_detail(e)}"
            ) from e
        except Exception as e:
            self._logger.exception("Failed to upload expansion file", error=str(e))
            self._discard_failed_edit(package_name, edit_id, e)
            raise PlayStoreClientError(self._upload_failure_message("expansion file", e)) from e

    # =========================================================================
    # Store Listing Images API (edits.images)
    # =========================================================================

    @staticmethod
    def _parse_app_image(
        package_name: str,
        language: str,
        image_type: str,
        data: dict[str, Any],
    ) -> AppImage:
        """Parse an Image API resource into an AppImage model."""
        return AppImage(
            package_name=package_name,
            language=language,
            image_type=image_type,
            image_id=data.get("id"),
            url=data.get("url"),
            sha1=data.get("sha1"),
            sha256=data.get("sha256"),
            ai_generated_state=data.get("aiGeneratedState"),
        )

    def list_images(
        self,
        package_name: str,
        language: str,
        image_type: str,
    ) -> list[AppImage]:
        """List the store-listing images for a language and image type.

        Args:
            package_name: App package name.
            language: Language localization code (BCP-47 tag, e.g. "en-US").
            image_type: Image type (e.g. phoneScreenshots, icon, featureGraphic).

        Returns:
            List of images with their IDs, URLs and hashes.
        """
        self._logger.info(
            "Listing images",
            package_name=package_name,
            language=language,
            image_type=image_type,
        )
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            result = self._execute(
                service.edits()
                .images()
                .list(
                    packageName=package_name,
                    editId=edit_id,
                    language=language,
                    imageType=image_type,
                )
            )
            return [
                self._parse_app_image(package_name, language, image_type, image_data)
                for image_data in result.get("images", [])
            ]
        except HttpError as e:
            self._logger.exception("Failed to list images", error=str(e))
            raise PlayStoreClientError(f"Failed to list images: {e.reason}") from e
        finally:
            self._delete_edit(package_name, edit_id)

    def upload_image(
        self,
        package_name: str,
        language: str,
        image_type: str,
        image_path: str,
        ai_generated: bool | None = None,
    ) -> AppImage:
        """Upload a store-listing image to a new edit and commit it.

        Args:
            package_name: App package name.
            language: Language localization code (BCP-47 tag, e.g. "en-US").
            image_type: Image type (e.g. phoneScreenshots, icon, featureGraphic).
            image_path: Local path to the image file (PNG or JPEG).
            ai_generated: Declare whether AI made the image (None: declare nothing).

        Returns:
            The uploaded image with its ID, URL and hashes.
        """
        self._logger.info(
            "Uploading image",
            package_name=package_name,
            language=language,
            image_type=image_type,
            image_path=image_path,
        )
        service = self._get_service()
        edit_id = self._create_edit(package_name)

        try:
            mimetype = "image/png" if image_path.lower().endswith(".png") else "image/jpeg"
            image_path = self._confine_upload_path(image_path)
            media = MediaFileUpload(image_path, mimetype=mimetype, resumable=True)
            arguments: dict[str, Any] = {
                "packageName": package_name,
                "editId": edit_id,
                "language": language,
                "imageType": image_type,
                "media_body": media,
            }
            if ai_generated is not None:
                arguments["aiGeneratedState"] = _AI_GENERATED[ai_generated]
            data = self._execute(
                service.edits().images().upload(**arguments),
                upload=True,
            )
            self._commit_edit(package_name, edit_id)
            image = data.get("image") or {}
            return self._parse_app_image(package_name, language, image_type, image)
        except HttpError as e:
            self._logger.exception("Failed to upload image", error=str(e))
            self._delete_edit(package_name, edit_id)
            raise PlayStoreClientError(f"Failed to upload image: {e.reason}") from e
        except Exception as e:
            self._logger.exception("Failed to upload image", error=str(e))
            self._discard_failed_edit(package_name, edit_id, e)
            raise PlayStoreClientError(f"Failed to upload image: {e}") from e

    def delete_image(
        self,
        package_name: str,
        language: str,
        image_type: str,
        image_id: str,
    ) -> ImageDeleteResult:
        """Delete a single store-listing image by ID and commit the edit.

        Args:
            package_name: App package name.
            language: Language localization code (BCP-47 tag, e.g. "en-US").
            image_type: Image type the image belongs to.
            image_id: Unique identifier of the image to delete.

        Returns:
            Delete result with success status.
        """
        self._logger.info(
            "Deleting image",
            package_name=package_name,
            language=language,
            image_type=image_type,
            image_id=image_id,
        )
        edit_id: str | None = None
        try:
            service = self._get_service()
            edit_id = self._create_edit(package_name)

            self._execute(
                service.edits()
                .images()
                .delete(
                    packageName=package_name,
                    editId=edit_id,
                    language=language,
                    imageType=image_type,
                    imageId=image_id,
                )
            )
            self._commit_edit(package_name, edit_id)
            return ImageDeleteResult(
                success=True,
                package_name=package_name,
                language=language,
                image_type=image_type,
                deleted_count=1,
                message=f"Deleted image {image_id}",
            )
        except Exception as e:
            return self._fail_result(
                ImageDeleteResult,
                "Failed to delete image",
                e,
                edit_id=edit_id,
                package_name=package_name,
                language=language,
                image_type=image_type,
                deleted_count=0,
            )

    def delete_all_images(
        self,
        package_name: str,
        language: str,
        image_type: str,
    ) -> ImageDeleteResult:
        """Delete all store-listing images for a language and image type.

        Args:
            package_name: App package name.
            language: Language localization code (BCP-47 tag, e.g. "en-US").
            image_type: Image type to clear all images for.

        Returns:
            Delete result with the number of images deleted.
        """
        self._logger.info(
            "Deleting all images",
            package_name=package_name,
            language=language,
            image_type=image_type,
        )
        edit_id: str | None = None
        try:
            service = self._get_service()
            edit_id = self._create_edit(package_name)

            result = self._execute(
                service.edits()
                .images()
                .deleteall(
                    packageName=package_name,
                    editId=edit_id,
                    language=language,
                    imageType=image_type,
                )
            )
            self._commit_edit(package_name, edit_id)
            deleted_count = len(result.get("deleted", []))
            return ImageDeleteResult(
                success=True,
                package_name=package_name,
                language=language,
                image_type=image_type,
                deleted_count=deleted_count,
                message=f"Deleted {deleted_count} image(s)",
            )
        except Exception as e:
            return self._fail_result(
                ImageDeleteResult,
                "Failed to delete all images",
                e,
                edit_id=edit_id,
                package_name=package_name,
                language=language,
                image_type=image_type,
                deleted_count=0,
            )

    # =========================================================================
    # External Transactions API (alternative billing)
    # =========================================================================

    @staticmethod
    def _parse_external_transaction(
        package_name: str,
        external_transaction_id: str,
        data: dict[str, Any],
    ) -> ExternalTransaction:
        """Parse an ExternalTransaction API resource into an ExternalTransaction model.

        The API's externalTransactionId is the full resource-name suffix; we prefer
        the caller-supplied external_transaction_id for a stable, plain identifier.
        """
        return ExternalTransaction(
            package_name=package_name,
            external_transaction_id=external_transaction_id,
            transaction_state=data.get("transactionState"),
            create_time=data.get("createTime"),
            current_pre_tax_amount=data.get("currentPreTaxAmount"),
            original_pre_tax_amount=data.get("originalPreTaxAmount"),
            current_tax_amount=data.get("currentTaxAmount"),
            original_tax_amount=data.get("originalTaxAmount"),
            transaction_time=data.get("transactionTime"),
            one_time_transaction=data.get("oneTimeTransaction"),
            recurring_transaction=data.get("recurringTransaction"),
            transaction_program_code=data.get("transactionProgramCode"),
            external_offer_details=data.get("externalOfferDetails"),
            test_purchase="testPurchase" in data,
        )

    def get_external_transaction(
        self,
        package_name: str,
        external_transaction_id: str,
    ) -> ExternalTransaction:
        """Get an external (alternative billing) transaction.

        Args:
            package_name: App package name.
            external_transaction_id: External transaction ID.

        Returns:
            The external transaction.
        """
        self._logger.info(
            "Getting external transaction",
            package_name=package_name,
            external_transaction_id=external_transaction_id,
        )
        service = self._get_service()
        name = _external_transaction_name(package_name, external_transaction_id)

        try:
            data = self._execute(service.externaltransactions().getexternaltransaction(name=name))
            return self._parse_external_transaction(package_name, external_transaction_id, data)

        except HttpError as e:
            self._logger.exception("Failed to get external transaction", error=str(e))
            raise PlayStoreClientError(f"Failed to get external transaction: {e.reason}") from e

    def create_external_transaction(
        self,
        package_name: str,
        external_transaction_id: str,
        transaction: dict[str, Any],
    ) -> ExternalTransaction:
        """Create an external (alternative billing) transaction.

        Args:
            package_name: App package name.
            external_transaction_id: External transaction ID to assign.
            transaction: ExternalTransaction resource body.

        Returns:
            The created external transaction.
        """
        self._logger.info(
            "Creating external transaction",
            package_name=package_name,
            external_transaction_id=external_transaction_id,
        )
        service = self._get_service()
        _validate_package_name(package_name)
        parent = f"applications/{package_name}"

        try:
            data = self._execute(
                service.externaltransactions().createexternaltransaction(
                    parent=parent,
                    externalTransactionId=external_transaction_id,
                    body=transaction,
                )
            )
            return self._parse_external_transaction(package_name, external_transaction_id, data)

        except HttpError as e:
            self._logger.exception("Failed to create external transaction", error=str(e))
            raise PlayStoreClientError(f"Failed to create external transaction: {e.reason}") from e

    def refund_external_transaction(
        self,
        package_name: str,
        external_transaction_id: str,
        refund: dict[str, Any],
    ) -> ExternalTransaction:
        """Refund an external (alternative billing) transaction.

        Args:
            package_name: App package name.
            external_transaction_id: External transaction ID to refund.
            refund: RefundExternalTransactionRequest body (e.g. refundTime plus
                fullRefund or partialRefund).

        Returns:
            The refunded external transaction.
        """
        self._logger.info(
            "Refunding external transaction",
            package_name=package_name,
            external_transaction_id=external_transaction_id,
        )
        service = self._get_service()
        name = _external_transaction_name(package_name, external_transaction_id)

        try:
            data = self._execute(
                service.externaltransactions().refundexternaltransaction(name=name, body=refund)
            )
            return self._parse_external_transaction(package_name, external_transaction_id, data)

        except HttpError as e:
            self._logger.exception("Failed to refund external transaction", error=str(e))
            raise PlayStoreClientError(f"Failed to refund external transaction: {e.reason}") from e

    # =========================================================================
    # Device Tier Configs API
    # =========================================================================

    @staticmethod
    def _parse_device_tier_config(package_name: str, data: dict[str, Any]) -> DeviceTierConfig:
        """Parse a DeviceTierConfig API resource into a DeviceTierConfig model."""
        return DeviceTierConfig(
            package_name=package_name,
            device_tier_config_id=data.get("deviceTierConfigId"),
            device_groups=data.get("deviceGroups", []),
            device_tier_set=data.get("deviceTierSet"),
            user_country_sets=data.get("userCountrySets", []),
        )

    def get_device_tier_config(
        self,
        package_name: str,
        device_tier_config_id: str,
    ) -> DeviceTierConfig:
        """Get a device tier config.

        Args:
            package_name: App package name.
            device_tier_config_id: Device tier config ID.

        Returns:
            The device tier config.
        """
        self._logger.info(
            "Getting device tier config",
            package_name=package_name,
            device_tier_config_id=device_tier_config_id,
        )
        service = self._get_service()

        try:
            data = self._execute(
                service.applications()
                .deviceTierConfigs()
                .get(packageName=package_name, deviceTierConfigId=device_tier_config_id)
            )
            return self._parse_device_tier_config(package_name, data)

        except HttpError as e:
            self._logger.exception("Failed to get device tier config", error=str(e))
            raise PlayStoreClientError(f"Failed to get device tier config: {e.reason}") from e

    def list_device_tier_configs(self, package_name: str) -> list[DeviceTierConfig]:
        """List device tier configs for an app.

        Args:
            package_name: App package name.

        Returns:
            List of device tier configs.
        """
        self._logger.info("Listing device tier configs", package_name=package_name)
        service = self._get_service()

        try:
            configs: list[DeviceTierConfig] = []
            page_token: str | None = None
            while True:
                kwargs: dict[str, Any] = {"packageName": package_name}
                if page_token:
                    kwargs["pageToken"] = page_token
                result = self._execute(service.applications().deviceTierConfigs().list(**kwargs))
                configs.extend(
                    self._parse_device_tier_config(package_name, config_data)
                    for config_data in result.get("deviceTierConfigs", [])
                )
                page_token = result.get("nextPageToken")
                if not page_token:
                    break

            return configs

        except HttpError as e:
            self._logger.exception("Failed to list device tier configs", error=str(e))
            raise PlayStoreClientError(f"Failed to list device tier configs: {e.reason}") from e

    def create_device_tier_config(
        self,
        package_name: str,
        config: dict[str, Any],
        allow_unknown_devices: bool = False,
    ) -> DeviceTierConfig:
        """Create a new device tier config.

        Args:
            package_name: App package name.
            config: DeviceTierConfig resource body (deviceGroups, deviceTierSet,
                userCountrySets).
            allow_unknown_devices: If True, accept device IDs unknown to Play's
                catalog rather than rejecting them.

        Returns:
            The created device tier config.
        """
        self._logger.info("Creating device tier config", package_name=package_name)
        service = self._get_service()

        try:
            data = self._execute(
                service.applications()
                .deviceTierConfigs()
                .create(
                    packageName=package_name,
                    allowUnknownDevices=allow_unknown_devices,
                    body=config,
                )
            )
            return self._parse_device_tier_config(package_name, data)

        except HttpError as e:
            self._logger.exception("Failed to create device tier config", error=str(e))
            raise PlayStoreClientError(f"Failed to create device tier config: {e.reason}") from e

    # =========================================================================
    # Account Access API (users & grants)
    # =========================================================================

    @staticmethod
    def _parse_user(developer_id: str, data: dict[str, Any]) -> User:
        """Parse a User API resource into a User model.

        The email is preferred from the response body; if absent it is derived
        from the resource name suffix (developers/{developerId}/users/{email}).
        """
        email = data.get("email")
        if email is None and (name := data.get("name")):
            email = name.rsplit("/", 1)[-1]
        return User(
            developer_id=developer_id,
            email=email,
            access_state=data.get("accessState"),
            expiration_time=data.get("expirationTime"),
            developer_account_permissions=data.get("developerAccountPermissions", []),
            grants=data.get("grants", []),
            partial=data.get("partial", False),
        )

    @staticmethod
    def _parse_grant(developer_id: str, email: str, data: dict[str, Any]) -> Grant:
        """Parse a Grant API resource into a Grant model.

        The package name is preferred from the response body; if absent it is
        derived from the resource name suffix
        (developers/{developerId}/users/{email}/grants/{packageName}).
        """
        package_name = data.get("packageName")
        if package_name is None and (name := data.get("name")):
            package_name = name.rsplit("/", 1)[-1]
        return Grant(
            developer_id=developer_id,
            email=email,
            package_name=package_name,
            app_level_permissions=data.get("appLevelPermissions", []),
        )

    def list_users(self, developer_id: str) -> list[User]:
        """List users with access to a developer account.

        Args:
            developer_id: Developer account ID.

        Returns:
            List of users.
        """
        self._logger.info("Listing users", developer_id=developer_id)
        service = self._get_service()
        parent = f"developers/{_path_id(developer_id, 'developer_id')}"

        try:
            users: list[User] = []
            page_token: str | None = None
            while True:
                kwargs: dict[str, Any] = {"parent": parent}
                if page_token:
                    kwargs["pageToken"] = page_token
                result = self._execute(service.users().list(**kwargs))
                users.extend(
                    self._parse_user(developer_id, user_data)
                    for user_data in result.get("users", [])
                )
                page_token = result.get("nextPageToken")
                if not page_token:
                    break

            return users

        except HttpError as e:
            self._logger.exception("Failed to list users", error=str(e))
            raise PlayStoreClientError(f"Failed to list users: {e.reason}") from e

    def create_user(self, developer_id: str, user: dict[str, Any]) -> User:
        """Grant a user access to a developer account.

        Args:
            developer_id: Developer account ID.
            user: User resource body (email, developerAccountPermissions,
                expirationTime, grants).

        Returns:
            The created user.
        """
        self._logger.info("Creating user", developer_id=developer_id)
        service = self._get_service()
        parent = f"developers/{_path_id(developer_id, 'developer_id')}"

        try:
            data = self._execute(service.users().create(parent=parent, body=user))
            return self._parse_user(developer_id, data)

        except HttpError as e:
            self._logger.exception("Failed to create user", error=str(e))
            raise PlayStoreClientError(f"Failed to create user: {e.reason}") from e

    def update_user(
        self,
        developer_id: str,
        email: str,
        user: dict[str, Any],
        update_mask: str,
    ) -> User:
        """Update a user's account access.

        Args:
            developer_id: Developer account ID.
            email: Email of the user to update.
            user: User resource body with the fields to update.
            update_mask: Comma-separated list of fields to update (e.g.
                "developerAccountPermissions,expirationTime").

        Returns:
            The updated user.
        """
        self._logger.info("Updating user", developer_id=developer_id, email=email)
        service = self._get_service()
        name = _user_name(developer_id, email)

        try:
            data = self._execute(
                service.users().patch(name=name, updateMask=update_mask, body=user)
            )
            return self._parse_user(developer_id, data)

        except HttpError as e:
            self._logger.exception("Failed to update user", error=str(e))
            raise PlayStoreClientError(f"Failed to update user: {e.reason}") from e

    def delete_user(self, developer_id: str, email: str) -> AccessResult:
        """Remove a user's access to a developer account.

        Args:
            developer_id: Developer account ID.
            email: Email of the user to remove.

        Returns:
            Access result with success status.
        """
        self._logger.info("Deleting user", developer_id=developer_id, email=email)
        service = self._get_service()
        try:
            name = _user_name(developer_id, email)
            self._execute(service.users().delete(name=name))

            return AccessResult(
                success=True,
                message=f"User {email} removed successfully",
            )

        except Exception as e:
            return self._fail_result(AccessResult, "Failed to delete user", e)

    def create_grant(self, developer_id: str, email: str, grant: dict[str, Any]) -> Grant:
        """Grant a user app-level access.

        Args:
            developer_id: Developer account ID.
            email: Email of the user to grant access to.
            grant: Grant resource body (packageName, appLevelPermissions).

        Returns:
            The created grant.
        """
        self._logger.info("Creating grant", developer_id=developer_id, email=email)
        service = self._get_service()
        parent = _user_name(developer_id, email)

        try:
            data = self._execute(service.grants().create(parent=parent, body=grant))
            return self._parse_grant(developer_id, email, data)

        except HttpError as e:
            self._logger.exception("Failed to create grant", error=str(e))
            raise PlayStoreClientError(f"Failed to create grant: {e.reason}") from e

    def update_grant(
        self,
        developer_id: str,
        email: str,
        package_name: str,
        grant: dict[str, Any],
        update_mask: str,
    ) -> Grant:
        """Update a user's app-level access.

        Args:
            developer_id: Developer account ID.
            email: Email of the user the grant belongs to.
            package_name: App package name the grant applies to.
            grant: Grant resource body with the fields to update.
            update_mask: Comma-separated list of fields to update (e.g.
                "appLevelPermissions").

        Returns:
            The updated grant.
        """
        self._logger.info(
            "Updating grant",
            developer_id=developer_id,
            email=email,
            package_name=package_name,
        )
        service = self._get_service()
        name = _grant_name(developer_id, email, package_name)

        try:
            data = self._execute(
                service.grants().patch(name=name, updateMask=update_mask, body=grant)
            )
            return self._parse_grant(developer_id, email, data)

        except HttpError as e:
            self._logger.exception("Failed to update grant", error=str(e))
            raise PlayStoreClientError(f"Failed to update grant: {e.reason}") from e

    def delete_grant(self, developer_id: str, email: str, package_name: str) -> AccessResult:
        """Remove a user's app-level access.

        Args:
            developer_id: Developer account ID.
            email: Email of the user the grant belongs to.
            package_name: App package name the grant applies to.

        Returns:
            Access result with success status.
        """
        self._logger.info(
            "Deleting grant",
            developer_id=developer_id,
            email=email,
            package_name=package_name,
        )
        service = self._get_service()
        try:
            name = _grant_name(developer_id, email, package_name)
            self._execute(service.grants().delete(name=name))

            return AccessResult(
                success=True,
                message=f"Grant for {package_name} removed successfully",
            )

        except Exception as e:
            return self._fail_result(AccessResult, "Failed to delete grant", e)

    # =========================================================================
    # Data Safety API
    # =========================================================================

    def set_data_safety(
        self,
        package_name: str,
        safety_labels: dict[str, Any],
    ) -> DataSafetyResult:
        """Write the data safety labels declaration of an app.

        Args:
            package_name: App package name.
            safety_labels: SafetyLabelsUpdateRequest resource body. Contains a
                ``safetyLabels`` string with the contents of the Data Safety CSV.

        Returns:
            The result of the update.
        """
        self._logger.info("Setting data safety labels", package_name=package_name)
        service = self._get_service()

        try:
            self._execute(
                service.applications().dataSafety(
                    packageName=package_name,
                    body=safety_labels,
                )
            )
            return DataSafetyResult(
                success=True,
                package_name=package_name,
                message="Data safety labels updated",
            )

        except Exception as e:
            return self._fail_result(
                DataSafetyResult,
                "Failed to update data safety labels",
                e,
                package_name=package_name,
            )

    # =========================================================================
    # App Recovery API
    # =========================================================================

    @staticmethod
    def _parse_app_recovery(package_name: str, data: dict[str, Any]) -> AppRecovery:
        """Parse an AppRecoveryAction API resource into an AppRecovery model."""
        return AppRecovery(
            package_name=package_name,
            app_recovery_id=data.get("recoveryId") or data.get("appRecoveryId"),
            status=data.get("recoveryStatus") or data.get("status"),
            targeting=data.get("targeting"),
            create_time=data.get("createTime"),
            deploy_time=data.get("deployTime"),
            cancel_time=data.get("cancelTime"),
            last_update_time=data.get("lastUpdateTime"),
            remote_in_app_update_data=data.get("remoteInAppUpdateData"),
        )

    def list_app_recoveries(self, package_name: str, version_code: int) -> list[AppRecovery]:
        """List app recovery actions for an app version.

        Args:
            package_name: App package name.
            version_code: App version code the recovery actions target (required
                by the API).

        Returns:
            List of app recovery actions.
        """
        self._logger.info(
            "Listing app recoveries", package_name=package_name, version_code=version_code
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.apprecovery().list(packageName=package_name, versionCode=version_code)
            )

            return [
                self._parse_app_recovery(package_name, recovery_data)
                for recovery_data in result.get("recoveryActions", [])
            ]

        except HttpError as e:
            self._logger.exception("Failed to list app recoveries", error=str(e))
            raise PlayStoreClientError(f"Failed to list app recoveries: {e.reason}") from e

    def create_app_recovery(
        self,
        package_name: str,
        recovery: dict[str, Any],
    ) -> AppRecovery:
        """Create a draft app recovery action.

        Args:
            package_name: App package name.
            recovery: CreateDraftAppRecoveryRequest resource body (e.g.
                ``remoteInAppUpdate`` plus ``targeting``).

        Returns:
            The created app recovery action.
        """
        self._logger.info("Creating app recovery", package_name=package_name)
        service = self._get_service()

        try:
            data = self._execute(
                service.apprecovery().create(packageName=package_name, body=recovery)
            )
            return self._parse_app_recovery(package_name, data)

        except HttpError as e:
            self._logger.exception("Failed to create app recovery", error=str(e))
            raise PlayStoreClientError(f"Failed to create app recovery: {e.reason}") from e

    def deploy_app_recovery(
        self,
        package_name: str,
        app_recovery_id: str,
    ) -> AppRecoveryResult:
        """Deploy an app recovery action to users.

        Args:
            package_name: App package name.
            app_recovery_id: App recovery action ID.

        Returns:
            The result of the deploy action.
        """
        self._logger.info(
            "Deploying app recovery",
            package_name=package_name,
            app_recovery_id=app_recovery_id,
        )
        service = self._get_service()

        try:
            self._execute(
                service.apprecovery().deploy(
                    packageName=package_name,
                    appRecoveryId=app_recovery_id,
                    body={},
                )
            )
            return AppRecoveryResult(
                success=True,
                package_name=package_name,
                app_recovery_id=app_recovery_id,
                message="App recovery deployed",
            )

        except Exception as e:
            return self._fail_result(
                AppRecoveryResult,
                "Failed to deploy app recovery",
                e,
                package_name=package_name,
                app_recovery_id=app_recovery_id,
            )

    def cancel_app_recovery(
        self,
        package_name: str,
        app_recovery_id: str,
    ) -> AppRecoveryResult:
        """Cancel an app recovery action.

        Args:
            package_name: App package name.
            app_recovery_id: App recovery action ID.

        Returns:
            The result of the cancel action.
        """
        self._logger.info(
            "Canceling app recovery",
            package_name=package_name,
            app_recovery_id=app_recovery_id,
        )
        service = self._get_service()

        try:
            self._execute(
                service.apprecovery().cancel(
                    packageName=package_name,
                    appRecoveryId=app_recovery_id,
                    body={},
                )
            )
            return AppRecoveryResult(
                success=True,
                package_name=package_name,
                app_recovery_id=app_recovery_id,
                message="App recovery canceled",
            )

        except Exception as e:
            return self._fail_result(
                AppRecoveryResult,
                "Failed to cancel app recovery",
                e,
                package_name=package_name,
                app_recovery_id=app_recovery_id,
            )

    def add_app_recovery_targeting(
        self,
        package_name: str,
        app_recovery_id: str,
        targeting: dict[str, Any],
    ) -> AppRecoveryResult:
        """Add targeting to an app recovery action.

        Args:
            package_name: App package name.
            app_recovery_id: App recovery action ID.
            targeting: AddTargetingRequest resource body (e.g. a
                ``targetingUpdate`` object).

        Returns:
            The result of the add-targeting action.
        """
        self._logger.info(
            "Adding app recovery targeting",
            package_name=package_name,
            app_recovery_id=app_recovery_id,
        )
        service = self._get_service()

        try:
            self._execute(
                service.apprecovery().addTargeting(
                    packageName=package_name,
                    appRecoveryId=app_recovery_id,
                    body=targeting,
                )
            )
            return AppRecoveryResult(
                success=True,
                package_name=package_name,
                app_recovery_id=app_recovery_id,
                message="App recovery targeting added",
            )

        except Exception as e:
            return self._fail_result(
                AppRecoveryResult,
                "Failed to add app recovery targeting",
                e,
                package_name=package_name,
                app_recovery_id=app_recovery_id,
            )

    # =========================================================================
    # Generated APKs API
    # =========================================================================

    def list_generated_apks(
        self,
        package_name: str,
        version_code: int,
    ) -> list[GeneratedApksDownload]:
        """List the downloadable APKs generated from an app bundle version.

        Google Play generates split, standalone, universal, asset-pack-slice,
        and recovery APKs from an uploaded app bundle. This flattens the
        per-signing-key response into one item per downloadable APK.

        Args:
            package_name: App package name.
            version_code: Version code of the app bundle.

        Returns:
            List of downloadable generated APKs, each with its download ID and type.
        """
        self._logger.info(
            "Listing generated APKs",
            package_name=package_name,
            version_code=version_code,
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.generatedapks().list(packageName=package_name, versionCode=version_code)
            )

            def variant_id(apk_type: str, apk: dict[str, Any]) -> int | None:
                # Google's JSON can omit a zero, and variants start at 0.
                return apk.get("variantId", 0 if apk_type in ("split", "standalone") else None)

            downloads: list[GeneratedApksDownload] = []
            for entry in result.get("generatedApks", []):
                # Each signing-key entry holds several sub-lists (plus optional
                # unprotected variants) and a single universal APK object; every
                # sub-entry carries a "downloadId". Flatten them all.
                groups: list[tuple[str, str, list[dict[str, Any]]]] = [
                    (field_name, apk_type, entry.get(field_name, []))
                    for field_name, apk_type in (
                        ("generatedSplitApks", "split"),
                        ("unprotectedGeneratedSplitApks", "split"),
                        ("generatedStandaloneApks", "standalone"),
                        ("unprotectedGeneratedStandaloneApks", "standalone"),
                        ("generatedAssetPackSlices", "asset_pack_slice"),
                        ("generatedRecoveryModules", "recovery"),
                    )
                ]
                universal = entry.get("generatedUniversalApk") or {}
                groups.append(("generatedUniversalApk", "universal", [universal]))
                info = entry.get("targetingInfo") or {}
                variants = {v.get("variantNumber", 0): v for v in info.get("variant", [])}
                sets = [s for v in variants.values() for s in v.get("apkSet", [])]
                # The path of a description is the download ID with ".apk".
                described = {
                    apk.get("path", "").rsplit("/", 1)[-1].removesuffix(".apk"): apk
                    for apk_set in [*sets, *info.get("assetSliceSet", [])]
                    for apk in apk_set.get("apkDescription", [])
                }
                downloads.extend(
                    GeneratedApksDownload(
                        package_name=package_name,
                        version_code=version_code,
                        download_id=apk["downloadId"],
                        apk_type=apk_type,
                        module_name=apk.get("moduleName"),
                        split_id=apk.get("splitId"),
                        variant_id=variant_id(apk_type, apk),
                        slice_id=apk.get("sliceId"),
                        version=apk.get("version"),
                        recovery_id=apk.get("recoveryId"),
                        recovery_status=apk.get("recoveryStatus"),
                        unprotected=field_name.startswith("unprotected"),
                        certificate_sha256=entry.get("certificateSha256Hash"),
                        targeting=_target_values(
                            described.get(apk["downloadId"], {}).get("targeting")
                        ),
                        variant_targeting=_target_values(
                            variants.get(variant_id(apk_type, apk), {}).get("targeting")
                        ),
                    )
                    for field_name, apk_type, apks in groups
                    for apk in apks
                    if apk.get("downloadId")
                )

            return downloads

        except HttpError as e:
            self._logger.exception("Failed to list generated APKs", error=str(e))
            raise PlayStoreClientError(f"Failed to list generated APKs: {e.reason}") from e

    def _confine_upload_path(self, source_path: str) -> str:
        """See ``confine_upload_path``."""
        return confine_upload_path(source_path)

    def _confine_download_path(self, destination_path: str) -> str:
        """Validate and canonicalize a download destination.

        Downloads are **always** confined to a base directory — the resolved
        destination must stay within it, or a :class:`PlayStoreClientError` is
        raised (path-traversal / arbitrary-file-overwrite protection). The base
        is ``PLAY_STORE_MCP_DOWNLOAD_DIR`` when set, otherwise the server's
        current working directory. There is no "write anywhere" mode: a caller
        can never write outside the base in a single call; point the base
        elsewhere via the env var if a different location is needed.

        Returns the realpath-canonicalized, confinement-checked destination.
        """
        base_real = os.path.realpath(self._download_dir or Path.cwd())
        dest_real = os.path.realpath(destination_path)
        try:
            within = os.path.commonpath([base_real, dest_real]) == base_real
        except ValueError:
            # Different drives / mixed path kinds — treat as outside.
            within = False
        if not within:
            self._logger.warning(
                "Blocked download outside the allowed directory",
                destination=destination_path,
                allowed_dir=base_real,
            )
            raise PlayStoreClientError(
                f"destination_path must be within the download directory ({base_real}); "
                "set PLAY_STORE_MCP_DOWNLOAD_DIR to change it"
            )
        return dest_real

    def _download_to_file(self, request: Any, destination_path: str) -> None:
        """Stream a media download request to ``destination_path`` atomically.

        The destination is first confined via :meth:`_confine_download_path`, so
        both the temporary ``.part`` file and the final file are written only to
        a validated location (never straight from user-controlled input).

        Writes to a temporary file in the same directory and renames it onto the
        destination only after the download completes successfully, so a failed
        or unauthorized download never truncates an existing file or leaves a
        partial one in its place.

        Each ``next_chunk()`` is guarded by ``_http_lock`` (per chunk, not for
        the whole download) so a download shares the non-thread-safe httplib2
        transport safely with concurrent calls on the shared client, without
        serializing an entire multi-hundred-MB download under one held lock.
        """
        safe_path = self._confine_download_path(destination_path)
        dest = Path(safe_path)
        tmp_fd, tmp_name = tempfile.mkstemp(
            dir=str(dest.parent), prefix=f".{dest.name}.", suffix=".part"
        )
        succeeded = False
        try:
            with os.fdopen(tmp_fd, "wb") as fh:
                downloader = MediaIoBaseDownload(fh, request)
                done = False

                def _next_chunk() -> bool:
                    with self._http_lock, _reconnect_after_failure(request.http):
                        _status, finished = downloader.next_chunk()
                    return bool(finished)

                while not done:
                    # A chunk is written only once it arrived whole, so a
                    # failed one can be asked for again.
                    done = _run_with_backoff(_next_chunk)
            Path(tmp_name).replace(safe_path)
            succeeded = True
        finally:
            if not succeeded:
                with contextlib.suppress(OSError):
                    Path(tmp_name).unlink()

    def download_generated_apk(
        self,
        package_name: str,
        version_code: int,
        download_id: str,
        destination_path: str,
    ) -> DownloadResult:
        """Download a single generated APK to a local file.

        Args:
            package_name: App package name.
            version_code: Version code of the app bundle.
            download_id: Download ID identifying the generated APK (from
                :meth:`list_generated_apks`).
            destination_path: Local path to stream the APK bytes to.

        Returns:
            Download result with success status and destination path.
        """
        self._logger.info(
            "Downloading generated APK",
            package_name=package_name,
            version_code=version_code,
            download_id=download_id,
            destination_path=destination_path,
        )
        service = self._get_service()

        try:
            request = service.generatedapks().download(
                packageName=package_name,
                versionCode=version_code,
                downloadId=download_id,
                alt="media",
            )

            self._download_to_file(request, destination_path)

            return DownloadResult(
                success=True,
                destination_path=destination_path,
                message=f"Downloaded generated APK to {destination_path}",
            )

        except HttpError as e:
            return self._fail_result(
                DownloadResult,
                "Failed to download generated APK",
                e,
                destination_path=destination_path,
            )
        except OSError as e:
            return self._fail_result(
                DownloadResult,
                f"Failed to write generated APK to {destination_path}",
                e,
                destination_path=destination_path,
            )

    # =========================================================================
    # System APK Variants API
    # =========================================================================

    @staticmethod
    def _parse_system_apk_variant(
        package_name: str,
        version_code: int,
        data: dict[str, Any],
    ) -> SystemApkVariant:
        """Parse a Variant API resource into a SystemApkVariant model."""
        return SystemApkVariant(
            package_name=package_name,
            version_code=version_code,
            variant_id=data.get("variantId"),
            device_spec=data.get("deviceSpec"),
            options=data.get("options"),
        )

    def get_system_apk_variant(
        self,
        package_name: str,
        version_code: int,
        variant_id: int,
    ) -> SystemApkVariant:
        """Get a previously created system APK variant.

        Args:
            package_name: App package name.
            version_code: Version code of the app bundle.
            variant_id: ID of the system APK variant.

        Returns:
            The system APK variant.
        """
        self._logger.info(
            "Getting system APK variant",
            package_name=package_name,
            version_code=version_code,
            variant_id=variant_id,
        )
        service = self._get_service()

        try:
            data = self._execute(
                service.systemapks()
                .variants()
                .get(
                    packageName=package_name,
                    versionCode=version_code,
                    variantId=variant_id,
                )
            )
            return self._parse_system_apk_variant(package_name, version_code, data)

        except HttpError as e:
            self._logger.exception("Failed to get system APK variant", error=str(e))
            raise PlayStoreClientError(f"Failed to get system APK variant: {e.reason}") from e

    def list_system_apk_variants(
        self,
        package_name: str,
        version_code: int,
    ) -> list[SystemApkVariant]:
        """List previously created system APK variants for an app bundle version.

        Args:
            package_name: App package name.
            version_code: Version code of the app bundle.

        Returns:
            List of system APK variants.
        """
        self._logger.info(
            "Listing system APK variants",
            package_name=package_name,
            version_code=version_code,
        )
        service = self._get_service()

        try:
            result = self._execute(
                service.systemapks()
                .variants()
                .list(packageName=package_name, versionCode=version_code)
            )

            return [
                self._parse_system_apk_variant(package_name, version_code, variant_data)
                for variant_data in result.get("variants", [])
            ]

        except HttpError as e:
            self._logger.exception("Failed to list system APK variants", error=str(e))
            raise PlayStoreClientError(f"Failed to list system APK variants: {e.reason}") from e

    def create_system_apk_variant(
        self,
        package_name: str,
        version_code: int,
        variant: dict[str, Any],
    ) -> SystemApkVariant:
        """Create a system APK variant from an uploaded app bundle.

        Args:
            package_name: App package name.
            version_code: Version code of the app bundle.
            variant: Variant resource body (e.g. ``deviceSpec`` and ``options``).

        Returns:
            The created system APK variant.
        """
        self._logger.info(
            "Creating system APK variant",
            package_name=package_name,
            version_code=version_code,
        )
        service = self._get_service()

        try:
            data = self._execute(
                service.systemapks()
                .variants()
                .create(
                    packageName=package_name,
                    versionCode=version_code,
                    body=variant,
                )
            )
            return self._parse_system_apk_variant(package_name, version_code, data)

        except HttpError as e:
            self._logger.exception("Failed to create system APK variant", error=str(e))
            raise PlayStoreClientError(f"Failed to create system APK variant: {e.reason}") from e

    def download_system_apk_variant(
        self,
        package_name: str,
        version_code: int,
        variant_id: int,
        destination_path: str,
    ) -> DownloadResult:
        """Download a previously created system APK variant to a local file.

        Args:
            package_name: App package name.
            version_code: Version code of the app bundle.
            variant_id: ID of the system APK variant (from
                :meth:`list_system_apk_variants`).
            destination_path: Local path to stream the APK bytes to.

        Returns:
            Download result with success status and destination path.
        """
        self._logger.info(
            "Downloading system APK variant",
            package_name=package_name,
            version_code=version_code,
            variant_id=variant_id,
            destination_path=destination_path,
        )
        service = self._get_service()

        try:
            request = (
                service.systemapks()
                .variants()
                .download(
                    packageName=package_name,
                    versionCode=version_code,
                    variantId=variant_id,
                    alt="media",
                )
            )

            self._download_to_file(request, destination_path)

            return DownloadResult(
                success=True,
                destination_path=destination_path,
                message=f"Downloaded system APK variant to {destination_path}",
            )

        except HttpError as e:
            return self._fail_result(
                DownloadResult,
                "Failed to download system APK variant",
                e,
                destination_path=destination_path,
            )
        except OSError as e:
            return self._fail_result(
                DownloadResult,
                f"Failed to write system APK variant to {destination_path}",
                e,
                destination_path=destination_path,
            )

    # =========================================================================
    # Internal App Sharing API
    # =========================================================================

    @staticmethod
    def _parse_internal_app_sharing_artifact(
        package_name: str,
        data: dict[str, Any],
    ) -> InternalAppSharingArtifact:
        """Parse an InternalAppSharingArtifact API resource into a model."""
        return InternalAppSharingArtifact(
            package_name=package_name,
            download_url=data.get("downloadUrl"),
            certificate_fingerprint=data.get("certificateFingerprint"),
            sha256=data.get("sha256"),
        )

    def upload_internal_app_sharing_apk(
        self,
        package_name: str,
        apk_path: str,
    ) -> InternalAppSharingArtifact:
        """Upload an APK to internal app sharing.

        Args:
            package_name: App package name.
            apk_path: Local path to the APK file.

        Returns:
            The uploaded internal app sharing artifact.
        """
        self._logger.info(
            "Uploading internal app sharing APK",
            package_name=package_name,
            apk_path=apk_path,
        )
        service = self._get_service()

        try:
            apk_path = self._confine_upload_path(apk_path)
            media = MediaFileUpload(
                apk_path,
                mimetype=_MIME_TYPE_APK,
                resumable=True,
            )
            data = self._execute(
                service.internalappsharingartifacts().uploadapk(
                    packageName=package_name, media_body=media
                ),
                upload=True,
            )
            return self._parse_internal_app_sharing_artifact(package_name, data)

        except HttpError as e:
            self._logger.exception("Failed to upload internal app sharing APK", error=str(e))
            raise PlayStoreClientError(
                f"Failed to upload internal app sharing APK: {_http_error_detail(e)}"
            ) from e
        except Exception as e:
            self._logger.exception("Failed to upload internal app sharing APK", error=str(e))
            raise PlayStoreClientError(
                self._upload_failure_message("internal app sharing APK", e)
            ) from e

    def upload_internal_app_sharing_bundle(
        self,
        package_name: str,
        bundle_path: str,
    ) -> InternalAppSharingArtifact:
        """Upload an app bundle (.aab) to internal app sharing.

        Args:
            package_name: App package name.
            bundle_path: Local path to the app bundle (.aab) file.

        Returns:
            The uploaded internal app sharing artifact.
        """
        self._logger.info(
            "Uploading internal app sharing bundle",
            package_name=package_name,
            bundle_path=bundle_path,
        )
        service = self._get_service()

        try:
            bundle_path = self._confine_upload_path(bundle_path)
            media = MediaFileUpload(
                bundle_path,
                mimetype=_MIME_TYPE_AAB,
                resumable=True,
            )
            data = self._execute(
                service.internalappsharingartifacts().uploadbundle(
                    packageName=package_name, media_body=media
                ),
                upload=True,
            )
            return self._parse_internal_app_sharing_artifact(package_name, data)

        except HttpError as e:
            self._logger.exception("Failed to upload internal app sharing bundle", error=str(e))
            raise PlayStoreClientError(
                f"Failed to upload internal app sharing bundle: {_http_error_detail(e)}"
            ) from e
        except Exception as e:
            self._logger.exception("Failed to upload internal app sharing bundle", error=str(e))
            raise PlayStoreClientError(
                self._upload_failure_message("internal app sharing bundle", e)
            ) from e

    # =========================================================================
    # App details, listings, tracks and APK settings (committed edits)
    # =========================================================================

    def update_app_details(self, package_name: str, details: dict[str, str]) -> dict[str, Any]:
        """Change the given contact fields or the default language; keep the others."""
        self._logger.info("Updating app details", package_name=package_name)
        with _write_errors("update app details"):
            return self._change_in_edit(
                package_name,
                lambda service, edit_id: self._execute(
                    service.edits()
                    .details()
                    .patch(packageName=package_name, editId=edit_id, body=details)
                ),
            )

    def delete_listing(self, package_name: str, expected: Listing) -> None:
        """Delete one language's listing if it still equals ``expected``."""
        language = expected.language
        self._logger.info("Deleting store listing", package_name=package_name, language=language)

        def change(service: AndroidPublisherResource, edit_id: str) -> None:
            if expected not in self._read_listings(service, package_name, edit_id):
                raise PlayStoreClientError(_LISTINGS_CHANGED)
            self._execute(
                service.edits()
                .listings()
                .delete(packageName=package_name, editId=edit_id, language=language)
            )

        with _write_errors("delete the listing"):
            self._change_in_edit(package_name, change)

    def delete_all_listings(self, package_name: str, expected: list[Listing]) -> None:
        """Delete the listings of every language if they still equal ``expected``."""
        self._logger.info("Deleting all store listings", package_name=package_name)

        def change(service: AndroidPublisherResource, edit_id: str) -> None:
            if self._read_listings(service, package_name, edit_id) != expected:
                raise PlayStoreClientError(_LISTINGS_CHANGED)
            self._execute(
                service.edits().listings().deleteall(packageName=package_name, editId=edit_id)
            )

        with _write_errors("delete all listings"):
            self._change_in_edit(package_name, change)

    def create_track(self, package_name: str, track: str, form_factor: str) -> dict[str, Any]:
        """Create a closed testing track."""
        _validate_package_name(package_name)
        _validate_track_name(track)
        if form_factor not in _FORM_FACTOR_PREFIXES:
            raise PlayStoreClientError(
                f"form_factor must be one of: {', '.join(_FORM_FACTOR_PREFIXES)}"
            )
        prefix, colon, name = track.rpartition(":")
        expected = _FORM_FACTOR_PREFIXES[form_factor]
        if prefix + colon != expected:
            raise PlayStoreClientError(
                f"With form_factor {form_factor} the track name must start with "
                f"{expected!r} (e.g. {expected}my-testers)"
                if expected
                else "A track name with a prefix such as wear: needs the matching form_factor"
            )
        if not name or name != name.strip() or name.lower() in _STANDARD_TRACKS:
            raise PlayStoreClientError(
                f"{track!r} is not a name for a new track: production, beta, alpha, internal and "
                "qa already exist, and a name cannot start or end with a space"
            )
        self._logger.info("Creating track", package_name=package_name, track=track)
        with _write_errors("create the track"):
            return self._change_in_edit(
                package_name,
                lambda service, edit_id: self._execute(
                    service.edits()
                    .tracks()
                    .create(
                        packageName=package_name,
                        editId=edit_id,
                        body={
                            "track": track,
                            "type": "CLOSED_TESTING",
                            "formFactor": form_factor,
                        },
                    )
                ),
            )

    def update_release_notes(
        self, package_name: str, track: str, version_code: int, release_notes: dict[str, str]
    ) -> dict[str, str]:
        """Set the notes of the given languages on one release; keep everything else."""
        _validate_package_name(package_name)
        _validate_track_name(track)
        if version_code < 1:
            raise PlayStoreClientError("version_code must be positive")
        if not release_notes:
            raise PlayStoreClientError("release_notes must have at least one language")
        if len({language.lower() for language in release_notes}) != len(release_notes):
            raise PlayStoreClientError("release_notes has the same language twice")
        for language, text in release_notes.items():
            _validate_language(language, "release_notes language")
            if len(text) > MAX_RELEASE_NOTES_LENGTH:
                raise PlayStoreClientError(
                    f"The release_notes for {language} have {len(text)} characters; Google Play "
                    f"allows {MAX_RELEASE_NOTES_LENGTH}"
                )
        self._logger.info("Updating release notes", package_name=package_name, track=track)

        def change(service: AndroidPublisherResource, edit_id: str) -> dict[str, str]:
            current = self._execute(
                service.edits().tracks().get(packageName=package_name, editId=edit_id, track=track)
            )
            releases = current.get("releases", [])
            release = _find_release(releases, version_code, track)
            if release is None:
                raise PlayStoreClientError(f"Version {version_code} is not in track {track}")
            notes = {n["language"]: n.get("text", "") for n in release.get("releaseNotes", [])}
            existing = {language.lower(): language for language in notes}
            notes |= {existing.get(tag.lower(), tag): text for tag, text in release_notes.items()}
            release["releaseNotes"] = [
                {"language": language, "text": text} for language, text in notes.items()
            ]
            self._execute(
                service.edits()
                .tracks()
                .update(
                    packageName=package_name,
                    editId=edit_id,
                    track=track,
                    body={"track": track, "releases": releases},
                )
            )
            return notes

        with _write_errors("update the release notes"):
            return self._change_in_edit(package_name, change)

    def set_expansion_file_reference(
        self,
        package_name: str,
        version_code: int,
        references_version: int,
        expansion_file_type: str,
    ) -> dict[str, Any]:
        """Make an APK use the expansion file of another APK."""
        _validate_package_name(package_name)
        if expansion_file_type not in ("main", "patch"):
            raise PlayStoreClientError("expansion_file_type must be main or patch")
        if min(version_code, references_version) < 1 or version_code == references_version:
            raise PlayStoreClientError(
                "references_version must be the version code of another APK (both positive)"
            )
        self._logger.info("Setting expansion file reference", package_name=package_name)
        with _write_errors("set the expansion file reference"):
            return self._change_in_edit(
                package_name,
                lambda service, edit_id: self._execute(
                    service.edits()
                    .expansionfiles()
                    .update(
                        packageName=package_name,
                        editId=edit_id,
                        apkVersionCode=version_code,
                        expansionFileType=expansion_file_type,
                        body={"referencesVersion": references_version},
                    )
                ),
            )

    def add_externally_hosted_apk(self, package_name: str, apk: dict[str, Any]) -> dict[str, Any]:
        """Register an APK that the organization hosts itself (managed Google Play)."""
        _validate_package_name(package_name)
        try:
            url = urlsplit(str(apk.get("externallyHostedUrl", "")))
            valid_url = url.scheme == "https" and bool(url.hostname)
        except ValueError:
            valid_url = False
        if not valid_url:
            raise PlayStoreClientError("apk.externallyHostedUrl must be an https URL")
        version_code = apk.get("versionCode")
        if not isinstance(version_code, int) or version_code is True or version_code < 1:
            raise PlayStoreClientError("apk.versionCode must be a positive number")
        if apk.get("packageName", package_name) != package_name:
            raise PlayStoreClientError("apk.packageName differs from package_name")
        self._logger.info("Adding externally hosted APK", package_name=package_name)
        with _write_errors("add the externally hosted APK"):
            return self._change_in_edit(
                package_name,
                lambda service, edit_id: self._execute(
                    service.edits()
                    .apks()
                    .addexternallyhosted(
                        packageName=package_name,
                        editId=edit_id,
                        body={"externallyHostedApk": {**apk, "packageName": package_name}},
                    )
                ),
            )

    # =========================================================================
    # Writes that take effect at once (sent once, never repeated on a 5xx)
    # =========================================================================

    def batch_update_in_app_products(
        self,
        package_name: str,
        products: list[dict[str, Any]],
        allow_missing: bool = False,
        auto_convert_missing_prices: bool = False,
    ) -> list[dict[str, Any]]:
        """Update (or with ``allow_missing`` create) up to 100 managed products."""
        _validate_package_name(package_name)
        if not 1 <= len(products) <= 100:
            raise PlayStoreClientError("products must have 1 to 100 items")
        skus = [product.get("sku") for product in products]
        if not all(isinstance(sku, str) and sku.strip() for sku in skus):
            raise PlayStoreClientError("Every product needs a sku")
        if len(set(skus)) != len(skus):
            raise PlayStoreClientError("products must all have different SKUs")
        if any(product.get("packageName", package_name) != package_name for product in products):
            raise PlayStoreClientError("A product's packageName differs from package_name")
        if any(
            product.get("purchaseType") == "subscription" or _SUBSCRIPTION_FIELDS & product.keys()
            for product in products
        ):
            raise PlayStoreClientError(
                "This method is not for subscriptions; use batch_update_subscriptions"
            )
        unknown = sorted({str(key) for p in products for key in p.keys() - _IN_APP_PRODUCT_FIELDS})
        if unknown:
            raise PlayStoreClientError(
                f"Not fields of an InAppProduct: {', '.join(unknown)[:200]}. The results of "
                "other tools use different field names and would lose prices and translations; "
                'start from play_api_get(method="inappproducts.get")'
            )
        self._logger.info(
            "Batch updating in-app products", package_name=package_name, count=len(products)
        )
        service = self._get_service()
        with _write_errors("update in-app products"):
            response = self._execute(
                service.inappproducts().batchUpdate(
                    packageName=package_name,
                    body={
                        "requests": [
                            {
                                "packageName": package_name,
                                "sku": product["sku"],
                                "inappproduct": {**product, "packageName": package_name},
                                "allowMissing": allow_missing,
                                "autoConvertMissingPrices": auto_convert_missing_prices,
                            }
                            for product in products
                        ]
                    },
                )
            )
        updated: list[dict[str, Any]] = response.get("inappproducts", [])
        return updated

    def acknowledge_subscription_purchase(
        self,
        package_name: str,
        subscription_id: str,
        token: str,
        developer_payload: str | None = None,
        obfuscated_account_id: str | None = None,
        obfuscated_profile_id: str | None = None,
    ) -> None:
        """Acknowledge a subscription purchase."""
        account = {
            key: value
            for key, value in (
                ("obfuscatedAccountId", obfuscated_account_id),
                ("obfuscatedProfileId", obfuscated_profile_id),
            )
            if value
        }
        body: dict[str, Any] = {}
        if developer_payload:
            body["developerPayload"] = developer_payload
        if account:
            body["externalAccountIds"] = account
        _validate_package_name(package_name)
        _require_text(subscription_id=subscription_id, purchase_token=token)
        self._logger.info("Acknowledging subscription purchase", package_name=package_name)
        service = self._get_service()
        with _write_errors("acknowledge the purchase"):
            self._execute(
                service.purchases()
                .subscriptions()
                .acknowledge(
                    packageName=package_name,
                    subscriptionId=subscription_id,
                    token=token,
                    body=body,
                )
            )

    def review_refund(self, package_name: str, order_id: str, review: dict[str, Any]) -> None:
        """Send the developer's answer to a pending refund review."""
        self._logger.info("Answering refund review", package_name=package_name)
        service = self._get_service()
        with _write_errors("answer the refund review"):
            self._execute(
                service.orders().reviewrefund(
                    packageName=package_name, orderId=order_id, body=review
                )
            )
