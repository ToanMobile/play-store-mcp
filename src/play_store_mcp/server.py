"""Play Store MCP Server - Main server implementation."""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import ipaddress
import json
import logging
import os
import re
import secrets
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypedDict

import structlog
import uvicorn
from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_headers
from mcp.types import ToolAnnotations
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from play_store_mcp import (
    admob_auth,
    admob_writes,
    api_get,
    app_distribution_client,
    aso,
    confirmation,
    doctor,
    failure_log,
    games_client,
    guides,
    integrity_client,
    public_store,
    remote_config_client,
    test_lab_client,
)
from play_store_mcp._version import __version__
from play_store_mcp.admob_client import AdmobClient
from play_store_mcp.analytics_client import AnalyticsDataClient
from play_store_mcp.app_distribution_client import AppDistributionClient
from play_store_mcp.bigquery_client import BigQueryClient
from play_store_mcp.client import (
    PlayStoreClient,
    PlayStoreClientError,
    ReleaseOptions,
    _require_text,
    _validate_language,
    _validate_package_name,
    changes_in_review_behavior,
    not_sent_for_review_allowed,
)
from play_store_mcp.crashlytics_client import CrashlyticsClient
from play_store_mcp.default_package import (
    DefaultPackageTransform,
    configured_package,
    default_package,
)
from play_store_mcp.games_client import GamesClient
from play_store_mcp.gcs_reports_client import BUCKET_ENV, GcsReportsClient, listing_warning
from play_store_mcp.integrity_client import IntegrityClient
from play_store_mcp.remote_config_client import RemoteConfigClient
from play_store_mcp.reporting_client import (
    DEFAULT_MAX_ROWS,
    METRIC_SETS,
    START_TYPES,
    ReportingClient,
    _parse_reporting_rows,
)
from play_store_mcp.review_notice import ReviewNoticeMiddleware
from play_store_mcp.test_lab_client import Device, TestLabClient
from play_store_mcp.text_safety import UNTRUSTED_CONTENT_NOTE, clean_json

# Configure structured logging to stderr (stdout is reserved for MCP JSON-RPC)
log_level = os.environ.get("PLAY_STORE_MCP_LOG_LEVEL", "INFO")
numeric_level = getattr(logging, log_level.upper(), logging.INFO)
structlog.configure(
    processors=[
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.add_log_level,
        # show_locals=False is a security control, not a style choice.
        # RichTracebackFormatter defaults it to True, which renders every
        # frame's locals — and the credential-loading frames hold the parsed
        # service account dict, so a malformed key would print its own
        # private_key into stderr (and from there into Docker/k8s/IDE logs).
        structlog.dev.ConsoleRenderer(
            exception_formatter=structlog.dev.RichTracebackFormatter(show_locals=False),
        ),
    ],
    wrapper_class=structlog.make_filtering_bound_logger(numeric_level),
    logger_factory=structlog.PrintLoggerFactory(file=sys.stderr),
)
if TYPE_CHECKING:
    from collections.abc import Callable

logger = structlog.get_logger(__name__)


def _require_credentials_object(parsed: Any, header: str) -> dict[str, Any]:
    """A credentials header must decode to a non-empty JSON object.

    A JSON string would otherwise reach the loader as a *server-side file path*
    (``"/etc/..."``), and a falsy value (``{}``, ``0``, ``[]``) would silently fall
    back to the server's own ambient credentials.
    """
    if not isinstance(parsed, dict) or not parsed:
        raise PlayStoreClientError(
            f"{header} header must be a non-empty JSON object (service account key)"
        )
    return parsed


def _credentials_from_request_headers() -> dict[str, Any] | None:
    """Parse per-request service account credentials from the request headers.

    Returns the parsed credentials, or None when the request carries none and
    the caller should fall back to the shared client.

    Every client resolver must consult this. When only some of them did, a
    request authenticated as one tenant silently executed against the server's
    own ambient credentials on the resolvers that ignored the headers.

    Raises:
        PlayStoreClientError: if a header is present but malformed.
    """
    headers = get_http_headers() or {}

    if "x-google-credentials" in headers:
        try:
            parsed = json.loads(headers["x-google-credentials"])
        except json.JSONDecodeError as e:
            raise PlayStoreClientError(f"Invalid JSON in X-Google-Credentials header: {e}") from e
        return _require_credentials_object(parsed, "X-Google-Credentials")

    if "x-google-credentials-base64" in headers:
        try:
            creds_bytes = base64.b64decode(headers["x-google-credentials-base64"])
            parsed = json.loads(creds_bytes.decode("utf-8"))
        except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError) as e:
            raise PlayStoreClientError(
                f"Invalid base64 or JSON in X-Google-Credentials-Base64 header: {e}"
            ) from e
        return _require_credentials_object(parsed, "X-Google-Credentials-Base64")

    return None


def get_client_from_context() -> PlayStoreClient:
    """Resolve a PlayStoreClient for the current request.

    Per-request credentials in the X-Google-Credentials /
    X-Google-Credentials-Base64 headers take precedence; otherwise the shared
    client from the lifespan is used.

    Raises:
        PlayStoreClientError: if credentials are invalid or unavailable.
    """
    per_request = _credentials_from_request_headers()
    if per_request is not None:
        return PlayStoreClient(credentials_json=per_request)

    client: PlayStoreClient | None = _shared_state.get("client")
    if client is not None:
        return client

    raise PlayStoreClientError(
        "No credentials provided. Set X-Google-Credentials or X-Google-Credentials-Base64 header, "
        "or configure server with GOOGLE_PLAY_STORE_CREDENTIALS environment variable."
    )


def get_reporting_client_from_context() -> ReportingClient:
    """Resolve a ReportingClient (Android Vitals: crash/ANR) for the current request.

    Vitals require the Reporting API scope, which is separate from the
    Publisher API scope PlayStoreClient uses, so this is intentionally a
    distinct client/credential path rather than reusing get_client_from_context.
    """
    per_request = _credentials_from_request_headers()
    if per_request is not None:
        return ReportingClient(credentials_json=per_request)

    reporting_client: ReportingClient | None = _shared_state.get("reporting_client")
    if reporting_client is not None:
        return reporting_client

    reporting_client = ReportingClient()
    _shared_state["reporting_client"] = reporting_client
    return reporting_client


def get_crashlytics_client_from_context() -> CrashlyticsClient:
    """Resolve a Firebase Crashlytics client for the current request."""
    per_request = _credentials_from_request_headers()
    if per_request is not None:
        return CrashlyticsClient(credentials_json=per_request)

    crashlytics_client: CrashlyticsClient | None = _shared_state.get("crashlytics_client")
    if crashlytics_client is not None:
        return crashlytics_client

    crashlytics_client = CrashlyticsClient()
    _shared_state["crashlytics_client"] = crashlytics_client
    return crashlytics_client


def get_bigquery_client_from_context() -> BigQueryClient:
    """Resolve a BigQueryClient (raw event/crash/session data) for the current request.

    BigQuery requires the bigquery.readonly scope, separate from the Publisher
    and Reporting API scopes, so this is its own client/credential path.
    """
    per_request = _credentials_from_request_headers()
    if per_request is not None:
        return BigQueryClient(credentials_json=per_request)

    bigquery_client: BigQueryClient | None = _shared_state.get("bigquery_client")
    if bigquery_client is not None:
        return bigquery_client

    bigquery_client = BigQueryClient()
    _shared_state["bigquery_client"] = bigquery_client
    return bigquery_client


def get_remote_config_client_from_context() -> RemoteConfigClient:
    """Resolve a RemoteConfigClient for the current request, like the other clients."""
    per_request = _credentials_from_request_headers()
    if per_request is not None:
        return RemoteConfigClient(credentials_json=per_request)

    client: RemoteConfigClient | None = _shared_state.get("remote_config_client")
    if client is None:
        client = RemoteConfigClient()
        _shared_state["remote_config_client"] = client
    return client


_NEW_API_CLIENTS: dict[str, type[Any]] = {
    "integrity_client": IntegrityClient,
    "games_client": GamesClient,
    "app_distribution_client": AppDistributionClient,
    "test_lab_client": TestLabClient,
}


def _api_client(key: str) -> Any:
    """The client for ``key``: per-request credentials first, else the shared one."""
    per_request = _credentials_from_request_headers()
    if per_request is not None:
        return _NEW_API_CLIENTS[key](credentials_json=per_request)
    client = _shared_state.get(key)  # type: ignore[misc]
    if client is None:
        client = _NEW_API_CLIENTS[key]()
        _shared_state[key] = client  # type: ignore[literal-required]
    return client


def get_integrity_client_from_context() -> IntegrityClient:
    """Resolve an IntegrityClient (Play Integrity API) for the current request."""
    client: IntegrityClient = _api_client("integrity_client")
    return client


def get_games_client_from_context() -> GamesClient:
    """Resolve a GamesClient (Play Games Services configuration) for the current request."""
    client: GamesClient = _api_client("games_client")
    return client


def get_app_distribution_client_from_context() -> AppDistributionClient:
    """Resolve an AppDistributionClient (Firebase App Distribution) for the current request."""
    client: AppDistributionClient = _api_client("app_distribution_client")
    return client


def get_test_lab_client_from_context() -> TestLabClient:
    """Resolve a TestLabClient (Firebase Test Lab) for the current request."""
    client: TestLabClient = _api_client("test_lab_client")
    return client


def get_analytics_client_from_context() -> AnalyticsDataClient:
    """Resolve an AnalyticsDataClient (GA4 aggregated reports) for the current request.

    Requires the analytics.readonly scope, separate from the other clients'
    scopes, so this is its own client/credential path.
    """
    per_request = _credentials_from_request_headers()
    if per_request is not None:
        return AnalyticsDataClient(credentials_json=per_request)

    analytics_client: AnalyticsDataClient | None = _shared_state.get("analytics_client")
    if analytics_client is not None:
        return analytics_client

    analytics_client = AnalyticsDataClient()
    _shared_state["analytics_client"] = analytics_client
    return analytics_client


def get_gcs_reports_client_from_context() -> GcsReportsClient:
    """Resolve a GcsReportsClient (Play bulk reports bucket) for the current request.

    Needs the devstorage.read_only scope, separate from the other clients'
    scopes, so this is its own client/credential path.
    """
    per_request = _credentials_from_request_headers()
    if per_request is not None:
        return GcsReportsClient(credentials_json=per_request, allow_env_bucket=False)

    gcs_client: GcsReportsClient | None = _shared_state.get("gcs_reports_client")
    if gcs_client is not None:
        return gcs_client

    gcs_client = GcsReportsClient()
    _shared_state["gcs_reports_client"] = gcs_client
    return gcs_client


def get_admob_client_from_context() -> AdmobClient:
    """Resolve the AdmobClient, which uses the operator's own AdMob sign-in.

    A request with its own credentials is another tenant's: it must not read the
    operator's earnings, and its service account cannot use the AdMob API.
    """
    if _credentials_from_request_headers() is not None:
        raise PlayStoreClientError(
            "AdMob tools are not available to requests that carry their own credentials"
        )

    admob_client: AdmobClient | None = _shared_state.get("admob_client")
    if admob_client is not None:
        return admob_client

    admob_client = AdmobClient()
    _shared_state["admob_client"] = admob_client
    return admob_client


class AppState(TypedDict):
    """Shared state threaded through the FastMCP lifespan context.

    A TypedDict, not a dataclass, so every existing subscript access
    (``_shared_state["client"]``, including the dict-style access FastMCP's
    yielded lifespan context and this module's own tests use) keeps working
    unchanged -- this only adds mypy key-name and value-type checking, no
    runtime behavior change.
    """

    client: PlayStoreClient | None
    credentials_updated: bool
    reporting_client: ReportingClient | None
    crashlytics_client: CrashlyticsClient | None
    bigquery_client: BigQueryClient | None
    remote_config_client: RemoteConfigClient | None
    analytics_client: AnalyticsDataClient | None
    gcs_reports_client: GcsReportsClient | None
    admob_client: AdmobClient | None
    integrity_client: IntegrityClient | None
    games_client: GamesClient | None
    app_distribution_client: AppDistributionClient | None
    test_lab_client: TestLabClient | None


# Shared fallback client, used when a request carries no per-request
# credential header. Populated by the lifespan on startup and swapped by the
# /credentials route. Module-level so custom routes and get_client_from_context
# can reach it without depending on framework-internal context plumbing.
_shared_state: AppState = {
    "client": None,
    "credentials_updated": False,
    "reporting_client": None,
    "crashlytics_client": None,
    "bigquery_client": None,
    "remote_config_client": None,
    "analytics_client": None,
    "gcs_reports_client": None,
    "admob_client": None,
    "integrity_client": None,
    "games_client": None,
    "app_distribution_client": None,
    "test_lab_client": None,
}

# Recommended minimum length for PLAY_STORE_MCP_ADMIN_TOKEN, below which
# _run_http logs a startup warning. `openssl rand -hex 32` (the documented
# recommendation) produces a 64-char token; this is a low bar, not a target.
_MIN_ADMIN_TOKEN_LENGTH = 16


@asynccontextmanager
async def lifespan(_server: FastMCP):  # type: ignore[no-untyped-def]
    """Initialize the shared PlayStoreClient on startup."""
    logger.info("Initializing Play Store MCP Server")
    try:
        client = PlayStoreClient()
        # Validate credentials off the event loop — _get_service() does blocking
        # discovery/auth, matching the offload used by the /credentials route.
        _ = await asyncio.to_thread(client._get_service)
        logger.info("Play Store client initialized successfully")
        _shared_state["client"] = client
    except PlayStoreClientError as e:
        logger.warning("Play Store client initialization failed", error=str(e))
        _shared_state["client"] = None

    yield _shared_state

    logger.info("Shutting down Play Store MCP Server")


def _validate_deploy_file(file_path: str) -> str | None:
    """Return error message if file_path is invalid, None if valid."""
    resolved = os.path.realpath(file_path)
    if not resolved.lower().endswith((".apk", ".aab")):
        return "file_path must be a .apk or .aab file"
    if not Path(resolved).is_file():
        return f"File not found: {resolved}"
    return None


_DEFAULT_BIGQUERY_MAX_BYTES_CAP = 10_000_000_000  # 10 GB


def _bigquery_max_bytes_cap() -> int:
    """Operator-set ceiling for bigquery_execute_query's max_bytes_billed.

    The per-call value is caller-controlled, so without a server-side ceiling the
    "cost guardrail" could be raised to any amount by the model.
    """
    raw = os.environ.get("PLAY_STORE_MCP_BIGQUERY_MAX_BYTES_BILLED", "").strip()
    try:
        return int(raw) if raw else _DEFAULT_BIGQUERY_MAX_BYTES_CAP
    except ValueError:
        return _DEFAULT_BIGQUERY_MAX_BYTES_CAP


def _bigquery_bytes_error(max_bytes_billed: int) -> dict[str, Any] | None:
    cap = _bigquery_max_bytes_cap()
    if max_bytes_billed <= 0 or max_bytes_billed > cap:
        return {
            "error": (
                f"max_bytes_billed must be between 1 and {cap} bytes "
                "(operator cap: PLAY_STORE_MCP_BIGQUERY_MAX_BYTES_BILLED)"
            )
        }
    return None


def _validate_rollout(pct: float) -> str | None:
    """Return error message if rollout percentage is invalid, None if valid."""
    # 0 would send an inProgress release with userFraction 0.0, which Play rejects.
    if not (0.0 < pct <= 100.0):
        return "rollout_percentage must be greater than 0.0 and at most 100.0"
    return None


def _env_allow_writes() -> bool:
    """Return True if PLAY_STORE_MCP_ALLOW_WRITES is set to a truthy value."""
    value = os.environ.get("PLAY_STORE_MCP_ALLOW_WRITES", "")
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env_read_only() -> bool:
    """Return True if PLAY_STORE_MCP_READ_ONLY is set.

    Anything but an explicit "no" counts: a typo in a protection must not
    remove it.
    """
    value = os.environ.get("PLAY_STORE_MCP_READ_ONLY", "")
    return value.strip().lower() not in {"", "0", "false", "no", "off"}


# When True, all write/mutating tools are disabled. This is the default: writes
# need PLAY_STORE_MCP_ALLOW_WRITES or --allow-writes, and a read-only setting
# wins over both. Initialized at import time; main() applies the CLI flags.
READ_ONLY: bool = _env_read_only() or not _env_allow_writes()

READ_ONLY_ERROR = (
    "Server is running in read-only mode, which is the default; write operations are disabled. "
    "Only the person who runs the server can enable them: set PLAY_STORE_MCP_ALLOW_WRITES=1 or "
    "pass --allow-writes, and remove PLAY_STORE_MCP_READ_ONLY and --read-only if present."
)


def set_read_only(value: bool) -> None:
    """Set the process-wide read-only flag."""
    global READ_ONLY
    READ_ONLY = value


def _read_only_block(operation: str) -> dict[str, Any] | None:
    """Return an error object if read-only mode blocks a write, else None."""
    if READ_ONLY:
        logger.warning("Blocked write operation in read-only mode", operation=operation)
        return {"error": f"{READ_ONLY_ERROR} (attempted: {operation})"}
    return None


_confirmations = confirmation.Confirmations()


def _confirm(
    operation: str,
    subject: dict[str, Any],
    confirm_token: str | None,
    preview: Callable[[], dict[str, Any]],
) -> dict[str, Any] | None:
    """The preview or refusal to return, or None if the write may go ahead.

    ``subject`` is everything the confirmation depends on: the arguments and,
    where it matters, the current state.
    """
    if confirm_token is None:
        return {
            "confirmation_required": True,
            "operation": operation,
            "preview": preview(),
            "confirm_token": _confirmations.issue(operation, subject),
            "expires_in_seconds": confirmation.TOKEN_SECONDS,
            "next_step": (
                "Nothing has been changed. Show the preview to the user. Only if they agree, call "
                "the tool again with the same arguments and this confirm_token."
            ),
        }
    if _confirmations.redeem(confirm_token, operation, subject):
        return None
    logger.warning("Refused confirmation token", operation=operation)
    return {
        "error": (
            "This confirm_token is not valid: it was used, has expired, or belongs to other "
            "arguments or an older state. Nothing was changed. Call the tool without "
            "confirm_token for a new preview."
        )
    }


def _upload_result(payload: dict[str, Any], *, commit: bool) -> dict[str, Any]:
    """Annotate an artifact upload result with what happened to the edit.

    Without this the caller cannot tell a published upload from a validation
    run: both return the same version code and hashes.
    """
    result = dict(payload)
    result["committed"] = commit
    if not commit:
        result["note"] = (
            "Validation only: Play accepted the artifact and the edit was discarded, "
            "so nothing was published and this version code is still available."
        )
    return result


# Per-tool hints for clients that gate approval on them (and for CodeMode, which
# otherwise collapses every tool — refunds and deletes included — into one opaque
# `execute`). A tool is a WRITE tool iff it honours read-only mode via
# _read_only_block; tests/test_read_only.py keeps that inventory honest.
_READ_TOOL = ToolAnnotations(read_only_hint=True, open_world_hint=True)
_WRITE_TOOL = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True)


def _code_mode_enabled() -> bool:
    """Return True unless CODE_MODE explicitly opts out of the code-mode transform.

    Enabled by default; set CODE_MODE=0/false/no/off (case-insensitive) to opt
    out and fall back to the classic tool list.
    """
    return os.environ.get("CODE_MODE", "").strip().lower() not in {"0", "false", "no", "off"}


def _build_transforms() -> list[Any]:
    """Return the FastMCP transforms for this process.

    Default: the tool surface is wrapped in the experimental CodeMode transform
    (search/get_schema/execute meta-tools + sandboxed execution), which cuts
    per-request tool-list overhead. Set CODE_MODE=0 to opt out and expose the
    classic tool surface instead.
    """
    if not _code_mode_enabled():
        return []
    # Imported lazily so opting out (CODE_MODE=0) never touches fastmcp's
    # experimental module.
    from fastmcp.experimental.transforms.code_mode import (  # noqa: PLC0415
        CodeMode,
    )

    logger.info(
        "Exposing tools via the code-mode transform (search/get_schema/execute); "
        "set CODE_MODE=0 to opt out and use the classic tool list instead."
    )
    return [CodeMode()]


# Initialize the MCP server
mcp = FastMCP(
    "Play Store MCP Server",
    version=__version__,
    instructions=guides.INSTRUCTIONS,
    lifespan=lifespan,
    # The default package goes first, so code-mode's search and schemas see it.
    transforms=[DefaultPackageTransform(), *_build_transforms()],
)
mcp.add_middleware(failure_log.FailureLogMiddleware())
mcp.add_middleware(ReviewNoticeMiddleware())


# =============================================================================
# Prompts and resources (static: no API calls)
# =============================================================================

for _prompt in guides.PROMPTS:
    mcp.prompt(_prompt)


def _json_resource(payload: Any) -> str:
    return json.dumps(payload, indent=2, ensure_ascii=False)


@mcp.resource("gplay://config", mime_type="application/json")
def server_config() -> str:
    """Which features this server is set up for. Flags only, no values."""
    credentials = _shared_state["client"] is not None or any(
        os.environ.get(name, "").strip()
        for name in ("GOOGLE_PLAY_STORE_CREDENTIALS", "GOOGLE_APPLICATION_CREDENTIALS")
    )
    return _json_resource(
        {
            "read_only": READ_ONLY,
            "code_mode": _code_mode_enabled(),
            "server_credentials_configured": credentials,
            "bulk_reports_bucket_configured": bool(os.environ.get(BUCKET_ENV, "").strip()),
            "admob_configured": admob_auth.is_configured(),
            "default_package_configured": configured_package() is not None,
            "failure_log_enabled": failure_log.enabled(),
            "public_store_enabled": public_store.enabled(),
            "changes_in_review": changes_in_review_behavior() or "Google default (cancel review)",
            "not_sent_for_review_allowed": not_sent_for_review_allowed(),
        }
    )


@mcp.resource("gplay://specs/store-images", mime_type="application/json")
def store_image_specs_resource() -> str:
    """Size, format and count requirements for every Store listing image type."""
    return _json_resource(aso.image_specs())


@mcp.resource("gplay://specs/vitals-metric-sets", mime_type="application/json")
def vitals_metric_sets_resource() -> str:
    """Metrics, dimensions and periods accepted by query_vitals."""
    return _json_resource(guides.vitals_metric_sets())


@mcp.resource("gplay://specs/report-kinds", mime_type="application/json")
def report_kinds_resource() -> str:
    """Bulk report kinds for get_stats_report and the other report tools."""
    return _json_resource(guides.report_kinds())


# =============================================================================
# Any GET method
# =============================================================================


@mcp.tool(annotations=_READ_TOOL)
def play_api_get(
    method: str,
    params: dict[str, Any] | None = None,
    package_name: str | None = None,
    api: str = "publisher",
) -> dict[str, Any]:
    """Call any documented GET method of the Play APIs by its dotted name.

    Use it for fields or methods that have no tool of their own. Only GET
    methods run: writes and file downloads are refused. Order, purchase and
    user methods return personal data, so call them only when asked to.

    Examples: method="edits.tracks.list"; method="monetization.subscriptions.get"
    with params={"productId": "pro"}; api="reporting",
    method="vitals.crashrate.get" with
    params={"name": "apps/com.example.app/crashRateMetricSet"}.

    edits.* methods need no editId: a temporary edit is created, then deleted
    without being committed, so nothing is published.

    Args:
        method: Dotted method name from the API reference. An unknown name
            returns the available ones.
        params: Parameters by their API names (packageName, productId, ...).
            "fields" takes a Google field mask to shorten the response.
        package_name: Fills packageName when params does not have it
        api: "publisher" (androidpublisher v3) or "reporting"
            (playdeveloperreporting v1beta1)

    Returns:
        The API's JSON under "response", or its first 100,000 characters under
        "response_text" with truncated=true
    """

    def _call() -> dict[str, Any]:
        spec = api_get.resolve(api, method)
        arguments = dict(params or {})
        if "packageName" in spec.parameters and arguments.get("packageName") is None:
            arguments["packageName"] = package_name or default_package()
        client = (
            get_reporting_client_from_context() if api == "reporting" else get_client_from_context()
        )
        return api_get.call(client, api, method, arguments)

    return _report_errors(_call)


# =============================================================================
# Public Play Store pages (opt-in, no credentials)
# =============================================================================


def _public_store(call: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """Run a public store call if the operator turned the feature on."""
    if not public_store.enabled():
        return {
            "error": (
                "Reading public Play Store pages is turned off. The person who runs this server "
                f"can turn it on with {public_store.PUBLIC_STORE_ENV}=1; the README explains the "
                "limits."
            )
        }
    return _report_errors(call)


@mcp.tool(annotations=_READ_TOOL)
def get_public_listing(
    package_name: str,
    country: str = "us",
    language: str = "en",
    include_reviews: bool = False,
) -> dict[str, Any]:
    """Read the public Play Store page of any app, including competitors.

    Off unless the server runs with PLAY_STORE_MCP_PUBLIC_STORE=1. Reads the
    web page, not an API, so it can stop working when Google changes the page.
    For your own app's listing text use get_listing; for exact installs use
    get_stats_report.

    A null value was not on the page; it is not zero. score and
    rating_histogram depend on the country, while rating_count was the same in
    the countries checked, so do not add up counts of several countries. Dates
    are in UTC and can differ by a day from the page. installs is the
    bracket Google displays; approximate_installs is an undocumented number
    in the page data. contains_ads is null when the page does not mention ads.

    Args:
        package_name: App package name
        country: Two-letter country code of the store (default us)
        language: Language code of the page (default en)
        include_reviews: Add the reviews shown on the page: about 20, chosen by
            Google, of any age. This is a sample, not the review history

    Returns:
        Texts, developer, category, rating, installs, price, version, dates and
        related_groups (similar apps and apps by the same developer)
    """
    return _public_store(
        lambda: public_store.listing(package_name, country, language, include_reviews)
    )


@mcp.tool(annotations=_READ_TOOL)
def list_public_developer_apps(
    developer_id: str, country: str = "us", language: str = "en"
) -> dict[str, Any]:
    """List the apps shown on any developer's public Play Store page.

    Off unless the server runs with PLAY_STORE_MCP_PUBLIC_STORE=1. A developer
    with many apps has more than the first page shows.

    Args:
        developer_id: developer_id from get_public_listing (a number or a name)
        country: Two-letter country code of the store (default us)
        language: Language code of the page (default en)
    """
    return _public_store(lambda: public_store.developer_apps(developer_id, country, language))


@mcp.tool(annotations=_READ_TOOL)
def browse_public_category(
    category: str, country: str = "us", language: str = "en"
) -> dict[str, Any]:
    """List the app groups on a public Play Store category page.

    Off unless the server runs with PLAY_STORE_MCP_PUBLIC_STORE=1. These are
    the groups Google recommends on the page, not the top charts: do not report
    a position in a group as a chart rank.

    Args:
        category: Category id such as PRODUCTIVITY, FINANCE or GAME_PUZZLE
            (category_id in get_public_listing)
        country: Two-letter country code of the store (default us)
        language: Language code of the page (default en)
    """
    return _public_store(lambda: public_store.category_apps(category, country, language))


# =============================================================================
# Publishing Tools
# =============================================================================


@mcp.tool(annotations=_WRITE_TOOL)
def deploy_app(
    package_name: str,
    track: str,
    file_path: str,
    release_notes: str | None = None,
    release_notes_language: str = "en-US",
    rollout_percentage: float = 100.0,
    validate_only: bool = False,
    release_name: str = "",
    in_app_update_priority: int | None = None,
    draft: bool = False,
    countries: list[str] | None = None,
    rest_of_world: bool = False,
    device_tier_config_id: str = "",
) -> dict[str, Any]:
    """Deploy an APK or AAB file to a Play Store track.

    Args:
        package_name: App package name (e.g., com.example.myapp)
        track: Release track - one of: internal, alpha, beta, production
        file_path: Absolute path to APK or AAB file
        release_notes: Optional release notes for this version (string for single language,
                      or use release_notes_multilang for multiple languages)
        release_notes_language: Language code for release notes (default: en-US)
        rollout_percentage: Rollout percentage (0-100). Default 100 for full rollout.
        validate_only: Have Google check the release and then discard it. Nothing is
            published. A file is still uploaded for the check.
        release_name: Name shown in the Play Console only (default: the version name)
        in_app_update_priority: 0 to 5, for the app's in-app update code (default: 0).
            The Console cannot set it, and it cannot change after the rollout starts
        draft: Create the release without publishing it. The live releases stay, but check
            a running staged rollout with get_releases afterwards. Publish the draft later
            with update_rollout or in the Play Console
        countries: Limit a staged rollout on production to these countries, e.g. ["VN"]
        rest_of_world: With countries, also include Play's "rest of world"
        device_tier_config_id: Device tier config to build a bundle's APKs with: an ID
            from list_device_tier_configs, or "LATEST"

    Returns:
        Deployment result with success status and details
    """
    if blocked := _read_only_block("deploy_app"):
        return blocked
    if err := _validate_deploy_file(file_path):
        return {"error": err}
    if device_tier_config_id.strip() and not file_path.lower().endswith(".aab"):
        return {"error": "device_tier_config_id needs an app bundle (.aab)"}
    if err := _validate_rollout(rollout_percentage):
        return {"error": err}
    options = ReleaseOptions(
        name=release_name,
        in_app_update_priority=in_app_update_priority,
        draft=draft,
        countries=tuple(countries or ()),
        rest_of_world=rest_of_world,
    )
    if err := options.problem(track, rollout_percentage):
        return {"error": err}

    client = get_client_from_context()

    result = client.deploy_app(
        package_name=package_name,
        track=track,
        file_path=file_path,
        release_notes=release_notes,
        release_notes_language=release_notes_language,
        rollout_percentage=rollout_percentage,
        validate_only=validate_only,
        options=options,
        device_tier_config_id=device_tier_config_id,
    )

    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def deploy_app_multilang(
    package_name: str,
    track: str,
    file_path: str,
    release_notes: dict[str, str],
    rollout_percentage: float = 100.0,
    validate_only: bool = False,
    release_name: str = "",
    in_app_update_priority: int | None = None,
    draft: bool = False,
    countries: list[str] | None = None,
    rest_of_world: bool = False,
    device_tier_config_id: str = "",
) -> dict[str, Any]:
    """Deploy an APK or AAB file with multi-language release notes.

    Args:
        package_name: App package name (e.g., com.example.myapp)
        track: Release track - one of: internal, alpha, beta, production
        file_path: Absolute path to APK or AAB file
        release_notes: Dictionary mapping language codes to release notes
                      (e.g., {"en-US": "Bug fixes", "es-ES": "Corrección de errores"})
        rollout_percentage: Rollout percentage (0-100). Default 100 for full rollout.
        validate_only: Have Google check the release and then discard it. Nothing is
            published. A file is still uploaded for the check.
        release_name: Name shown in the Play Console only (default: the version name)
        in_app_update_priority: 0 to 5, for the app's in-app update code (default: 0).
            The Console cannot set it, and it cannot change after the rollout starts
        draft: Create the release without publishing it. The live releases stay, but check
            a running staged rollout with get_releases afterwards. Publish the draft later
            with update_rollout or in the Play Console
        countries: Limit a staged rollout on production to these countries, e.g. ["VN"]
        rest_of_world: With countries, also include Play's "rest of world"
        device_tier_config_id: Device tier config to build a bundle's APKs with: an ID
            from list_device_tier_configs, or "LATEST"

    Returns:
        Deployment result with success status and details
    """
    if blocked := _read_only_block("deploy_app_multilang"):
        return blocked
    if err := _validate_deploy_file(file_path):
        return {"error": err}
    if device_tier_config_id.strip() and not file_path.lower().endswith(".aab"):
        return {"error": "device_tier_config_id needs an app bundle (.aab)"}
    if err := _validate_rollout(rollout_percentage):
        return {"error": err}
    options = ReleaseOptions(
        name=release_name,
        in_app_update_priority=in_app_update_priority,
        draft=draft,
        countries=tuple(countries or ()),
        rest_of_world=rest_of_world,
    )
    if err := options.problem(track, rollout_percentage):
        return {"error": err}

    client = get_client_from_context()

    result = client.deploy_app(
        package_name=package_name,
        track=track,
        file_path=file_path,
        release_notes=release_notes,
        rollout_percentage=rollout_percentage,
        validate_only=validate_only,
        options=options,
        device_tier_config_id=device_tier_config_id,
    )

    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def promote_release(
    package_name: str,
    from_track: str,
    to_track: str,
    version_code: int,
    rollout_percentage: float = 100.0,
    validate_only: bool = False,
    release_name: str = "",
    in_app_update_priority: int | None = None,
    draft: bool = False,
    countries: list[str] | None = None,
    rest_of_world: bool = False,
) -> dict[str, Any]:
    """Promote a release, with all its version codes, from one track to another.

    Args:
        package_name: App package name
        from_track: Source track (internal, alpha, beta)
        to_track: Destination track (alpha, beta, production)
        version_code: Version code to promote
        rollout_percentage: Rollout percentage for target track (0-100)
        validate_only: Have Google check the change and then discard it. Nothing is published.
        release_name: Name shown in the Play Console only (default: that of the source release)
        in_app_update_priority: 0 to 5, for the app's in-app update code (default: the same).
            The Console cannot set it, and it cannot change after the rollout starts
        draft: Create the release without publishing it. The live releases stay, but check
            a running staged rollout with get_releases afterwards. Publish the draft later
            with update_rollout or in the Play Console
        countries: Limit a staged rollout on production to these countries, e.g. ["VN"]
        rest_of_world: With countries, also include Play's "rest of world"

    Returns:
        Promotion result with success status and details
    """
    if blocked := _read_only_block("promote_release"):
        return blocked
    if err := _validate_rollout(rollout_percentage):
        return {"error": err}
    options = ReleaseOptions(
        name=release_name,
        in_app_update_priority=in_app_update_priority,
        draft=draft,
        countries=tuple(countries or ()),
        rest_of_world=rest_of_world,
    )
    if err := options.problem(to_track, rollout_percentage):
        return {"error": err}

    client = get_client_from_context()

    result = client.promote_release(
        package_name=package_name,
        from_track=from_track,
        to_track=to_track,
        version_code=version_code,
        rollout_percentage=rollout_percentage,
        validate_only=validate_only,
        options=options,
    )

    return result.model_dump()


@mcp.tool(annotations=_READ_TOOL)
def get_releases(package_name: str) -> list[dict[str, Any]]:
    """Get release status for all tracks of an app.

    Args:
        package_name: App package name

    Returns:
        List of tracks with their releases and version information
    """
    client = get_client_from_context()

    tracks = client.get_releases(package_name)
    return [track.model_dump() for track in tracks]


@mcp.tool(annotations=_READ_TOOL)
def list_track_releases(package_name: str, track: str) -> list[dict[str, Any]]:
    """List a track's releases with their review state.

    Shows whether a release is DRAFT, NOT_SENT_FOR_REVIEW, IN_REVIEW,
    APPROVED_NOT_PUBLISHED, NOT_APPROVED or PUBLISHED. Google returns at most
    20 releases and omits obsolete ones. Needs no edit. Ported from
    lusky3/play-store-mcp (MIT).

    Args:
        package_name: App package name
        track: Track name (e.g. production, beta, internal, or a custom track)

    Returns:
        Release summaries with name, track, lifecycle state and active artifacts
    """
    client = get_client_from_context()
    return [r.model_dump() for r in client.list_track_releases(package_name, track)]


@mcp.tool(annotations=_READ_TOOL)
def get_country_availability(package_name: str, track: str = "production") -> dict[str, Any]:
    """Get the countries/regions a track is available in.

    Uses a temporary edit that is deleted afterwards (nothing is committed).

    Args:
        package_name: App package name
        track: Track name (default: production)

    Returns:
        countries (list of {countryCode}), restOfWorld and, when set,
        syncWithProduction (Google omits false flags)
    """
    client = get_client_from_context()
    return client.get_country_availability(package_name, track)


@mcp.tool(annotations=_READ_TOOL)
def convert_region_prices(
    package_name: str,
    price: str,
    currency_code: str,
    product_tax_category_code: str = "",
) -> dict[str, Any]:
    """Convert one price into Play's local price for every region.

    A calculation only (today's exchange rates and each country's pricing
    patterns); nothing is created or changed.

    Args:
        package_name: App package name
        price: Tax-exclusive price as a decimal string, e.g. "4.99"
        currency_code: ISO 4217 currency of price, e.g. "USD"
        product_tax_category_code: Optional product tax category code

    Returns:
        convertedRegionPrices (per region), convertedOtherRegionsPrice, regionVersion
    """
    units, nanos = _price_to_money(price)
    # Check ASCII letters before upper-casing: "uß".upper() is "USS".
    code = currency_code.strip()
    if not re.fullmatch(r"[A-Za-z]{3}", code, flags=re.ASCII):
        raise PlayStoreClientError(f"Invalid currency code {currency_code!r}; expected e.g. USD")
    code = code.upper()
    client = get_client_from_context()
    return client.convert_region_prices(
        package_name,
        currency_code=code,
        units=units,
        nanos=nanos,
        product_tax_category_code=product_tax_category_code or None,
    )


# Money.units is int64, and no store price comes near 10^12 of any currency;
# the bound is checked on the exponent before any arithmetic, so a value like
# "1e999999999" is rejected without building a billion-digit integer.
_MAX_PRICE_DIGITS = 12
_NANO = Decimal("1e-9")
_PRICE_RE = re.compile(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", re.ASCII)


def _price_to_money(price: str) -> tuple[int, int]:
    """Split a non-negative decimal price string into Money units and nanos."""
    text = str(price).strip()
    if len(text) > 64:
        raise PlayStoreClientError(f"Invalid price {str(price)[:20]!r}...; too long")
    # Plain ASCII decimals only: Decimal() would also take "1_000" and
    # non-ASCII digits (fullwidth, Arabic-Indic, ...).
    if not _PRICE_RE.fullmatch(text):
        raise PlayStoreClientError(f"Invalid price {price!r}; expected e.g. 4.99")
    try:
        value = Decimal(text)
    except InvalidOperation as e:
        raise PlayStoreClientError(f"Invalid price {price!r}; expected e.g. 4.99") from e
    if not value.is_finite() or value < 0:
        raise PlayStoreClientError(f"Invalid price {price!r}; must be a non-negative number")
    if value.is_zero():
        return 0, 0  # also "0e999999999" / "-0": no arithmetic on the exponent
    if value.adjusted() >= _MAX_PRICE_DIGITS:
        raise PlayStoreClientError(f"Invalid price {price!r}; must be below 10^{_MAX_PRICE_DIGITS}")
    # Compare values, not the written exponent: "4.9900000000" is 4.99.
    if value != value.quantize(_NANO):
        raise PlayStoreClientError(f"Invalid price {price!r}; at most 9 decimal places")
    units = int(value)
    nanos = int((value - units) / _NANO)
    return units, nanos


@mcp.tool(annotations=_WRITE_TOOL)
def halt_release(
    package_name: str,
    track: str,
    version_code: int,
) -> dict[str, Any]:
    """Halt a staged rollout.

    Use this to stop a release that is currently rolling out.
    The release will be marked as halted and users will stop receiving updates.

    Args:
        package_name: App package name
        track: Track containing the release (internal, alpha, beta, production)
        version_code: Version code of the release to halt

    Returns:
        Result with success status and details
    """
    if blocked := _read_only_block("halt_release"):
        return blocked
    client = get_client_from_context()

    result = client.halt_release(
        package_name=package_name,
        track=track,
        version_code=version_code,
    )

    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def update_rollout(
    package_name: str,
    track: str,
    version_code: int,
    rollout_percentage: float,
    validate_only: bool = False,
    all_countries: bool = False,
    countries: list[str] | None = None,
    rest_of_world: bool = False,
) -> dict[str, Any]:
    """Update the rollout percentage for a staged release.

    Use this to increase or decrease the percentage of users receiving an update.
    Set to 100 to complete the rollout. This also publishes a draft release. The release
    replaces an older one that is still in a staged rollout on the track.

    Args:
        package_name: App package name
        track: Track containing the release
        version_code: Version code of the staged release
        rollout_percentage: New rollout percentage (0-100)
        validate_only: Have Google check the change and then discard it. Nothing is published.
        all_countries: Remove the release's limit to certain countries. Needed to complete
            a release that has one
        countries: Limit a staged rollout on production to these countries, e.g. ["VN"].
            They replace the release's current limit, which otherwise stays
        rest_of_world: With countries, also include Play's "rest of world"

    Returns:
        Result with success status and details
    """
    if blocked := _read_only_block("update_rollout"):
        return blocked
    if err := _validate_rollout(rollout_percentage):
        return {"error": err}
    limit = ReleaseOptions(countries=tuple(countries or ()), rest_of_world=rest_of_world)
    if err := limit.problem(track, rollout_percentage):
        return {"error": err}
    if all_countries and countries:
        return {"error": "Pass countries or all_countries, not both"}

    client = get_client_from_context()

    result = client.update_rollout(
        package_name=package_name,
        track=track,
        version_code=version_code,
        rollout_percentage=rollout_percentage,
        validate_only=validate_only,
        all_countries=all_countries,
        country_targeting=limit.targeting(),
    )

    return result.model_dump()


@mcp.tool(annotations=_READ_TOOL)
def get_app_details(
    package_name: str,
    language: str = "en-US",
) -> dict[str, Any]:
    """Get app details including title, description, and developer info.

    Args:
        package_name: App package name
        language: Language code for localized content (default: en-US)

    Returns:
        App details including title, descriptions, and developer information
    """
    client = get_client_from_context()

    details = client.get_app_details(package_name, language)
    return details.model_dump()


# =============================================================================
# Reviews Tools
# =============================================================================


@mcp.tool(annotations=_READ_TOOL)
def get_reviews(
    package_name: str,
    max_results: int = 50,
    translation_language: str | None = None,
    min_stars: int | None = None,
    max_stars: int | None = None,
    version_code: int | None = None,
    unreplied_only: bool = False,
) -> dict[str, Any]:
    """Get recent reviews for an app.

    Limits of the Google Play Reviews API (reviews.list): only reviews created
    or modified in the LAST 7 DAYS, only reviews WITH TEXT (star-only ratings
    never appear), and a quota of 200 GET requests per hour. Older reviews,
    star-only ratings and rating history are only in the GCS bulk reports.
    Install counts and store-listing views are not in any Play API.

    Each review includes thumbs up/down counts, the reviewer's device
    metadata (RAM, screen, CPU, GPU) and, when translated, the original text.
    The star/version/reply filters are applied client-side while paging.

    Args:
        package_name: App package name
        max_results: Maximum number of reviews to return (default: 50, max: 100)
        translation_language: Optional language code to translate reviews to
        min_stars: Only reviews with at least this many stars (1-5)
        max_stars: Only reviews with at most this many stars (1-5)
        version_code: Only reviews left on this app version code
        unreplied_only: Only reviews without a developer reply

    Returns:
        {"reviews", "count", "truncated", "untrusted_content_note"}. truncated
        is true when more reviews may exist; "warning" then says why paging
        stopped early, if it did.
    """
    client = get_client_from_context()

    reviews = client.get_reviews(
        package_name=package_name,
        max_results=min(max_results, 100),
        translation_language=translation_language,
        min_stars=min_stars,
        max_stars=max_stars,
        version_code=version_code,
        unreplied_only=unreplied_only,
    )

    result: dict[str, Any] = {
        "reviews": [review.model_dump() for review in reviews],
        "count": len(reviews),
        "truncated": reviews.truncated,
        "untrusted_content_note": UNTRUSTED_CONTENT_NOTE,
    }
    if reviews.warning:
        result["warning"] = reviews.warning
    return result


@mcp.tool(annotations=_WRITE_TOOL)
def reply_to_review(
    package_name: str,
    review_id: str,
    reply_text: str,
) -> dict[str, Any]:
    """Reply to a user review.

    Args:
        package_name: App package name
        review_id: ID of the review to reply to (from get_reviews)
        reply_text: Text of the reply (will be visible to the reviewer)

    Returns:
        Result with success status
    """
    if blocked := _read_only_block("reply_to_review"):
        return blocked
    client = get_client_from_context()

    result = client.reply_to_review(
        package_name=package_name,
        review_id=review_id,
        reply_text=reply_text,
    )

    return result.model_dump()


# =============================================================================
# Vitals Tools (crash / ANR — Play Developer Reporting API)
# =============================================================================
#
# Ported from AgiMaulana/GooglePlayConsoleMcp (MIT licensed), rewired onto
# ReportingClient/PlayStoreClientError instead of a bare AuthorizedSession.
# Requires the service account to have the "View app quality data"
# permission in Play Console (separate from the Publisher API's Release
# Manager role) and the Reporting API scope/enablement at the GCP project.


@mcp.tool(annotations=_READ_TOOL)
def get_crash_rate(
    package_name: str,
    days: int = 7,
    version_code: str = "",
) -> dict[str, Any]:
    """Fetch daily crash rate from Android Vitals.

    Returns crashRate, userPerceivedCrashRate, and distinctUsers by version
    code. Bad-behavior threshold: userPerceivedCrashRate > 1.09%.

    Args:
        package_name: App package name
        days: Past days to include (default 7, max 365)
        version_code: Optional version code filter
    """
    days = max(1, min(days, 365))
    client = get_reporting_client_from_context()
    raw = client.query_crash_rate(package_name, days, version_code or None)
    rows = _parse_reporting_rows(raw.get("rows", []))
    return {
        "packageName": package_name,
        "periodDays": days,
        "badBehaviorThreshold": {"userPerceivedCrashRate": 0.0109},
        "rows": rows,
        **_truncation(raw),
    }


@mcp.tool(annotations=_READ_TOOL)
def get_anr_rate(
    package_name: str,
    days: int = 7,
    version_code: str = "",
) -> dict[str, Any]:
    """Fetch daily ANR (Application Not Responding) rate from Android Vitals.

    Returns anrRate, userPerceivedAnrRate, and distinctUsers by version code.
    Bad-behavior threshold: userPerceivedAnrRate > 0.47%.

    Args:
        package_name: App package name
        days: Past days to include (default 7, max 365)
        version_code: Optional version code filter
    """
    days = max(1, min(days, 365))
    client = get_reporting_client_from_context()
    raw = client.query_anr_rate(package_name, days, version_code or None)
    rows = _parse_reporting_rows(raw.get("rows", []))
    return {
        "packageName": package_name,
        "periodDays": days,
        "badBehaviorThreshold": {"userPerceivedAnrRate": 0.0047},
        "rows": rows,
        **_truncation(raw),
    }


@mcp.tool(annotations=_READ_TOOL)
def get_wakelock_rate(
    package_name: str,
    days: int = 7,
    version_code: str = "",
) -> dict[str, Any]:
    """Fetch stuck background wake lock rate from Android Vitals.

    Args:
        package_name: App package name
        days: Past days to include (default 7, max 365)
        version_code: Optional version code filter
    """
    days = max(1, min(days, 365))
    client = get_reporting_client_from_context()
    raw = client.query_wakelock_rate(package_name, days, version_code or None)
    rows = _parse_reporting_rows(raw.get("rows", []))
    return {"packageName": package_name, "periodDays": days, "rows": rows, **_truncation(raw)}


@mcp.tool(annotations=_READ_TOOL)
def get_wakeup_rate(
    package_name: str,
    days: int = 7,
    version_code: str = "",
) -> dict[str, Any]:
    """Fetch excessive CPU wakeup rate from Android Vitals.

    Args:
        package_name: App package name
        days: Past days to include (default 7, max 365)
        version_code: Optional version code filter
    """
    days = max(1, min(days, 365))
    client = get_reporting_client_from_context()
    raw = client.query_wakeup_rate(package_name, days, version_code or None)
    rows = _parse_reporting_rows(raw.get("rows", []))
    return {"packageName": package_name, "periodDays": days, "rows": rows, **_truncation(raw)}


def _truncation(raw: dict[str, Any]) -> dict[str, Any]:
    """``truncated`` (and ``warning``, if pagination stopped early) of a query."""
    out: dict[str, Any] = {"truncated": bool(raw.get("truncated", False))}
    if raw.get("warning"):
        out["warning"] = raw["warning"]
    return out


def _vitals_result(package_name: str, days: int, raw: dict[str, Any]) -> dict[str, Any]:
    """Shape a ReportingClient.query_metric_set result for a tool response."""
    rows = _parse_reporting_rows(raw.get("rows", []))
    return {
        "packageName": package_name,
        "periodDays": days,
        "metricSet": raw.get("metricSet"),
        "metrics": raw.get("metrics"),
        "dimensions": raw.get("dimensions"),
        "timelineSpec": raw.get("timelineSpec"),
        "rowCount": len(rows),
        **_truncation(raw),
        "rows": rows,
    }


_DIMENSIONS_DOC = (
    "Dimensions to slice by (default ['versionCode']); e.g. countryCode, deviceModel, "
    "deviceBrand, apiLevel, deviceRamBucket, deviceType. Each extra dimension multiplies rows."
)


@mcp.tool(annotations=_READ_TOOL)
def query_vitals(
    package_name: str,
    metric_set: str,
    metrics: list[str] | None = None,
    dimensions: list[str] | None = None,
    days: int = 7,
    aggregation_period: str = "DAILY",
    filters: dict[str, str] | None = None,
    version_code: str = "",
    user_cohort: str = "",
    max_rows: int = DEFAULT_MAX_ROWS,
) -> dict[str, Any]:
    """Query any Android Vitals metric set with chosen metrics, dimensions and filters.

    Metric sets: crashrate, anrrate, stuckbackgroundwakelockrate,
    excessivewakeuprate, slowstartrate (always sliced by startType),
    slowrenderingrate (games only), lmkrate, errorcounts (always sliced by reportType:
    CRASH, ANR, NON_FATAL),
    anonrssandswapmemoryusage, bitmapmemoryusage. Rate sets include the
    7d/28d user-weighted variants (e.g. userPerceivedCrashRate28dUserWeighted,
    the value Play compares with the bad-behavior threshold). Pages through
    nextPageToken up to max_rows and reports truncated=true when more exist.
    Data lags ~1-2 days; the end of the window is the metric set's freshness.

    Args:
        package_name: App package name
        metric_set: One of the metric sets above
        metrics: Metrics to return (default: all for the set)
        dimensions: Dimensions to slice by (default ['versionCode']). Rate/memory
            sets: apiLevel, versionCode, deviceModel, deviceBrand, deviceType,
            countryCode, deviceRamBucket, deviceSoc*/Cpu*/Gpu* make/model,
            deviceScreenSize, deviceScreenDpi; memory sets add processName,
            appState; errorcounts adds issueId (no countryCode/deviceBrand)
        days: Past days to include (default 7, max 365)
        aggregation_period: DAILY (default) or HOURLY (crashrate, anrrate, errorcounts only;
            HOURLY has no *UserWeighted metrics, they are dropped from the default)
        filters: Equality filters, e.g. {"countryCode": "VN", "deviceType": "PHONE"}
        version_code: Optional version code filter
        user_cohort: Optional OS_PUBLIC (default), APP_TESTERS or OS_BETA (not errorcounts)
        max_rows: Max rows across pages (default 1000, max 100000)
    """
    if metric_set not in METRIC_SETS:
        raise PlayStoreClientError(
            f"Unknown metric set {metric_set!r}; choose one of: {', '.join(METRIC_SETS)}"
        )
    client = get_reporting_client_from_context()
    raw = client.query_metric_set(
        package_name,
        metric_set,
        metrics=metrics,
        dimensions=dimensions,
        days=days,
        aggregation_period=aggregation_period,
        filters=filters,
        version_code=version_code or None,
        user_cohort=user_cohort or None,
        max_rows=max_rows,
    )
    return _vitals_result(package_name, max(1, min(days, 365)), raw)


@mcp.tool(annotations=_READ_TOOL)
def get_slow_start_rate(
    package_name: str,
    days: int = 7,
    version_code: str = "",
    start_type: str = "",
    dimensions: list[str] | None = None,
    max_rows: int = DEFAULT_MAX_ROWS,
) -> dict[str, Any]:
    """Fetch slow app start rate (slowStartRate + 7d/28d user-weighted) from Android Vitals.

    Always sliced by startType (HOT, WARM, COLD), which the API requires.

    Args:
        package_name: App package name
        days: Past days to include (default 7, max 365)
        version_code: Optional version code filter
        start_type: Optional filter: HOT, WARM or COLD
        dimensions: Extra dimensions (default ['versionCode'])
        max_rows: Max rows across pages (default 1000)
    """
    filters: dict[str, str] = {}
    if start_type:
        if start_type.upper() not in START_TYPES:
            raise PlayStoreClientError(
                f"Invalid start_type {start_type!r}; choose one of: {', '.join(START_TYPES)}"
            )
        filters["startType"] = start_type.upper()
    return query_vitals(
        package_name,
        "slowstartrate",
        dimensions=dimensions,
        days=days,
        filters=filters,
        version_code=version_code,
        max_rows=max_rows,
    )


@mcp.tool(annotations=_READ_TOOL)
def get_slow_rendering_rate(
    package_name: str,
    days: int = 7,
    version_code: str = "",
    dimensions: list[str] | None = None,
    max_rows: int = DEFAULT_MAX_ROWS,
) -> dict[str, Any]:
    """Fetch slow rendering rate (20 FPS and 30 FPS, + 7d/28d user-weighted) from Android Vitals.

    Games only: for a non-game app the API answers "slowRenderingRateMetricSet
    resource is only accessible to games".

    Args:
        package_name: App package name
        days: Past days to include (default 7, max 365)
        version_code: Optional version code filter
        dimensions: Dimensions to slice by (default ['versionCode'])
        max_rows: Max rows across pages (default 1000)
    """
    return query_vitals(
        package_name,
        "slowrenderingrate",
        dimensions=dimensions,
        days=days,
        version_code=version_code,
        max_rows=max_rows,
    )


@mcp.tool(annotations=_READ_TOOL)
def get_lmk_rate(
    package_name: str,
    days: int = 7,
    version_code: str = "",
    dimensions: list[str] | None = None,
    max_rows: int = DEFAULT_MAX_ROWS,
) -> dict[str, Any]:
    """Fetch user-perceived low memory kill (LMK) rate (+ 7d/28d user-weighted).

    Args:
        package_name: App package name
        days: Past days to include (default 7, max 365)
        version_code: Optional version code filter
        dimensions: Dimensions to slice by (default ['versionCode']); deviceRamBucket is useful here
        max_rows: Max rows across pages (default 1000)
    """
    return query_vitals(
        package_name,
        "lmkrate",
        dimensions=dimensions,
        days=days,
        version_code=version_code,
        max_rows=max_rows,
    )


# Live API values for the reportType dimension/filter are CRASH, ANR and
# NON_FATAL (verified 2026-12-07); the ErrorType enum spelling
# APPLICATION_NOT_RESPONDING is rejected with 400, so accept it as an alias.
_ERROR_REPORT_TYPES = ("CRASH", "ANR", "NON_FATAL")
_ERROR_REPORT_TYPE_ALIASES = {"APPLICATION_NOT_RESPONDING": "ANR"}


@mcp.tool(annotations=_READ_TOOL)
def get_error_counts(
    package_name: str,
    days: int = 7,
    report_type: str = "",
    version_code: str = "",
    dimensions: list[str] | None = None,
    aggregation_period: str = "DAILY",
    max_rows: int = DEFAULT_MAX_ROWS,
) -> dict[str, Any]:
    """Fetch absolute error report counts (errorReportCount, distinctUsers).

    Un-normalized counts from vitals.errors.counts, always sliced by
    reportType. Add "issueId" to dimensions to count per error issue.

    Args:
        package_name: App package name
        days: Past days to include (default 7, max 365)
        report_type: Optional filter: CRASH, ANR or NON_FATAL
        version_code: Optional version code filter
        dimensions: Dimensions to slice by (default ['versionCode'])
        aggregation_period: DAILY (default) or HOURLY
        max_rows: Max rows across pages (default 1000)
    """
    filters: dict[str, str] = {}
    if report_type:
        rtype = report_type.upper()
        rtype = _ERROR_REPORT_TYPE_ALIASES.get(rtype, rtype)
        if rtype not in _ERROR_REPORT_TYPES:
            raise PlayStoreClientError(
                f"Invalid report_type {report_type!r}; choose one of: "
                f"{', '.join(_ERROR_REPORT_TYPES)}"
            )
        filters["reportType"] = rtype
    return query_vitals(
        package_name,
        "errorcounts",
        dimensions=dimensions,
        days=days,
        aggregation_period=aggregation_period,
        filters=filters,
        version_code=version_code,
        max_rows=max_rows,
    )


_MEMORY_SETS = {
    "anon_rss_and_swap": "anonrssandswapmemoryusage",
    "bitmap": "bitmapmemoryusage",
}


@mcp.tool(annotations=_READ_TOOL)
def get_memory_usage(
    package_name: str,
    memory_type: str = "anon_rss_and_swap",
    days: int = 7,
    version_code: str = "",
    dimensions: list[str] | None = None,
    max_rows: int = DEFAULT_MAX_ROWS,
) -> dict[str, Any]:
    """Fetch memory usage percentiles (P50/P75/P90/P95/P99) from Android Vitals.

    Args:
        package_name: App package name
        memory_type: "anon_rss_and_swap" (default) or "bitmap"
        days: Past days to include (default 7, max 365)
        version_code: Optional version code filter
        dimensions: Dimensions to slice by (default ['versionCode']); also processName, appState
        max_rows: Max rows across pages (default 1000)
    """
    metric_set = _MEMORY_SETS.get(memory_type)
    if metric_set is None:
        raise PlayStoreClientError(
            f"Invalid memory_type {memory_type!r}; choose one of: {', '.join(_MEMORY_SETS)}"
        )
    return query_vitals(
        package_name,
        metric_set,
        dimensions=dimensions,
        days=days,
        version_code=version_code,
        max_rows=max_rows,
    )


@mcp.tool(annotations=_READ_TOOL)
def list_vitals_anomalies(
    package_name: str,
    days: int = 30,
    max_results: int = 50,
) -> dict[str, Any]:
    """List anomalies Play detected in Android Vitals metrics (anomalies.list).

    Each anomaly names the metric set, the metric with its anomalous value,
    the dimension combination (e.g. a device model or country) and the period.

    Args:
        package_name: App package name
        days: Only anomalies active in the last N days (default 30; 0 = all)
        max_results: Max anomalies to return (default 50, max 1000)
    """
    # Same clamp as the client, so periodDays states the window queried.
    period = max(1, min(days, 365)) if days else None
    client = get_reporting_client_from_context()
    raw = client.list_anomalies(package_name, days=period, max_results=max_results)
    return {
        "packageName": package_name,
        "periodDays": period,
        "anomalies": raw["anomalies"],
        "totalAnomalies": len(raw["anomalies"]),
        **_truncation(raw),
    }


@mcp.tool(annotations=_READ_TOOL)
def list_reporting_apps(max_results: int = 100) -> dict[str, Any]:
    """List apps this service account can read in the Play Developer Reporting API.

    Useful to confirm the "View app quality data" permission is granted.

    Args:
        max_results: Max apps to return (default 100, max 1000)
    """
    client = get_reporting_client_from_context()
    return client.search_apps(max_results=max_results)


@mcp.tool(annotations=_READ_TOOL)
def get_release_filter_options(package_name: str) -> dict[str, Any]:
    """Get the tracks, releases and version codes usable to filter vitals.

    Wraps apps.fetchReleaseFilterOptions; pass a returned version code as
    version_code (or a filters entry) to the vitals tools.

    Args:
        package_name: App package name
    """
    client = get_reporting_client_from_context()
    return client.fetch_release_filter_options(package_name)


@mcp.tool(annotations=_READ_TOOL)
def get_vitals_summary(
    package_name: str,
    days: int = 7,
) -> dict[str, Any]:
    """Get combined Android Vitals: crash rate and ANR rate per version code.

    Returns per-version averages over the period with bad-behavior threshold
    flags (userPerceivedCrashRate > 1.09%, userPerceivedAnrRate > 0.47%).

    Args:
        package_name: App package name
        days: Past days to include (default 7, max 365)
    """
    days = max(1, min(days, 365))
    client = get_reporting_client_from_context()
    crash_raw = client.query_crash_rate(package_name, days)
    anr_raw = client.query_anr_rate(package_name, days)
    crash_rows = _parse_reporting_rows(crash_raw.get("rows", []))
    anr_rows = _parse_reporting_rows(anr_raw.get("rows", []))

    def _aggregate(rows: list[dict[str, Any]], rate_key: str, perceived_key: str) -> dict[str, Any]:
        by_version: dict[str, Any] = {}
        for row in rows:
            vc = row.get("versionCode") or "unknown"
            entry = by_version.setdefault(vc, {"values": [], "perceived": [], "users": []})
            if isinstance(row.get(rate_key), (int, float)):
                entry["values"].append(row[rate_key])
            if isinstance(row.get(perceived_key), (int, float)):
                entry["perceived"].append(row[perceived_key])
            if isinstance(row.get("distinctUsers"), (int, float)):
                entry["users"].append(row["distinctUsers"])
        result = {}
        for vc, data in by_version.items():
            avg = lambda lst: round(sum(lst) / len(lst), 6) if lst else None  # noqa: E731
            result[vc] = {
                f"avg_{rate_key}": avg(data["values"]),
                f"avg_{perceived_key}": avg(data["perceived"]),
                "avgDistinctUsers": avg(data["users"]),
            }
        return result

    crash_by_vc = _aggregate(crash_rows, "crashRate", "userPerceivedCrashRate")
    anr_by_vc = _aggregate(anr_rows, "anrRate", "userPerceivedAnrRate")

    all_vcs = sorted(
        set(crash_by_vc) | set(anr_by_vc),
        key=lambda x: int(x) if str(x).isdigit() else 0,
        reverse=True,
    )
    summary = []
    for vc in all_vcs:
        entry: dict[str, Any] = {"versionCode": vc}
        entry.update(crash_by_vc.get(vc, {}))
        entry.update(anr_by_vc.get(vc, {}))
        crash_pct = entry.get("avg_userPerceivedCrashRate")
        anr_pct = entry.get("avg_userPerceivedAnrRate")
        entry["exceedsCrashThreshold"] = crash_pct is not None and crash_pct > 0.0109
        entry["exceedsAnrThreshold"] = anr_pct is not None and anr_pct > 0.0047
        summary.append(entry)

    return {
        "packageName": package_name,
        "periodDays": days,
        "badBehaviorThresholds": {"userPerceivedCrashRate": 0.0109, "userPerceivedAnrRate": 0.0047},
        "latestVersionSummary": summary[0] if summary else None,
        "allVersions": summary,
        **_summary_truncation({"crash": crash_raw, "anr": anr_raw}),
    }


def _summary_truncation(parts: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Combined ``truncated``/``warning`` of the queries behind a summary.

    A summary built from partial rows must say so: its per-version averages
    and threshold flags only cover the rows that were fetched.
    """
    out: dict[str, Any] = {"truncated": any(bool(raw.get("truncated")) for raw in parts.values())}
    warnings = [f"{name}: {raw['warning']}" for name, raw in parts.items() if raw.get("warning")]
    if warnings:
        out["warning"] = "; ".join(warnings)
    return out


@mcp.tool(annotations=_READ_TOOL)
def list_error_issues(
    package_name: str,
    days: int = 30,
    issue_type: str = "",
    max_results: int = 50,
) -> dict[str, Any]:
    """List crash/ANR/non-fatal error issues with reports in the last N days.

    The Reporting API has no "resolved/open" issue status — an issue is
    included here whenever it has >=1 error report inside the requested
    time window. Use days to bound what counts as "still occurring".

    Args:
        package_name: App package name
        days: Past days to include (default 30, max 365)
        issue_type: Optional filter: "CRASH", "ANR", or "NON_FATAL"
        max_results: Max issues to return (default 50, max 1000)
    """
    days = max(1, min(days, 365))
    client = get_reporting_client_from_context()
    raw = client.search_error_issues(
        package_name,
        days=days,
        issue_type=issue_type or None,
        page_size=min(max_results, 1000),
    )
    return {
        "packageName": package_name,
        "periodDays": days,
        "issues": raw.get("errorIssues", []),
        "totalIssues": len(raw.get("errorIssues", [])),
    }


@mcp.tool(annotations=_READ_TOOL)
def get_error_reports(
    package_name: str,
    issue_id: str = "",
    days: int = 30,
    issue_type: str = "",
    max_results: int = 20,
    max_report_text_chars: int = 4000,
) -> dict[str, Any]:
    """Get raw error reports with stack trace (reportText) for crash/ANR issues.

    Pass issue_id (the trailing id from an ErrorIssue's "name" field, as
    returned by list_error_issues) to fetch the reports behind one specific
    issue, including the device-produced stack trace / blocked-thread dump.

    A single ANR reportText can be 50-100K+ chars (a dump of every thread in
    the process, not just the blocked one) — reportText is truncated to
    max_report_text_chars by default (the blocked/crashing thread is always
    first). Pass 0 for the untruncated text.

    Args:
        package_name: App package name
        issue_id: Optional error issue id to scope to one issue (from list_error_issues)
        days: Past days to include (default 30, max 365)
        issue_type: Optional filter: "CRASH", "ANR", or "NON_FATAL"
        max_results: Max reports to return (default 20, max 100)
        max_report_text_chars: Truncate each reportText to this many chars (default 4000, 0 = no truncation)
    """
    days = max(1, min(days, 365))
    client = get_reporting_client_from_context()
    raw = client.search_error_reports(
        package_name,
        days=days,
        issue_id=issue_id or None,
        issue_type=issue_type or None,
        page_size=min(max_results, 100),
    )
    reports = raw.get("errorReports", [])
    if max_report_text_chars > 0:
        for report in reports:
            text = report.get("reportText") or ""
            if len(text) > max_report_text_chars:
                report["reportText"] = text[:max_report_text_chars] + (
                    f"\n... [truncated, {len(text) - max_report_text_chars} more chars; "
                    "raise max_report_text_chars to see full text]"
                )
    return {
        "packageName": package_name,
        "periodDays": days,
        "reports": reports,
        "totalReports": len(reports),
    }


@mcp.tool(annotations=_READ_TOOL)
def list_crashlytics_issues(
    project_id: str,
    app_id: str,
    days: int = 30,
    error_type: str = "",
    state: str = "",
    search: str = "",
    max_results: int = 25,
    page_token: str = "",
) -> dict[str, Any]:
    """List Firebase Crashlytics issues, with the issue IDs used to close them.

    This is the correct source of an issue_id for get_crashlytics_issue and
    close_crashlytics_issue. The IDs returned by list_error_issues come from
    Android Vitals (Play Developer Reporting API), which tracks the same crash
    under a different identifier — passing one of those to the Crashlytics
    tools fails with an opaque "Internal error encountered."

    Args:
        project_id: Firebase/Google Cloud project ID
        app_id: Firebase app ID (for example, 1:1234567890:android:abcdef)
        days: Past days of events to rank issues over (default 30, max 365)
        error_type: Optional filter: "FATAL", "NON_FATAL", or "ANR"
        state: Optional filter: "OPEN", "CLOSED", or "MUTED"
        search: Optional search over issue title and stack trace, as space
            separated prefix terms (for example, BadParcelableException
            MainTabsScreen); quote a term for an exact match
        max_results: Max issues to return (default 25, max 100)
        page_token: Page token from a previous call's nextPageToken

    Returns:
        Issues with issueId, title, subtitle, errorType, state, versions,
        event/user counts, and a Firebase console uri
    """
    client = get_crashlytics_client_from_context()
    return client.list_issues(
        project_id=project_id,
        app_id=app_id,
        days=days,
        error_type=error_type,
        state=state,
        search=search,
        page_size=max_results,
        page_token=page_token,
    )


@mcp.tool(annotations=_READ_TOOL)
def get_crashlytics_issue(
    project_id: str,
    app_id: str,
    issue_id: str,
) -> dict[str, Any]:
    """Get one Firebase Crashlytics issue, to confirm an ID before closing it.

    Args:
        project_id: Firebase/Google Cloud project ID
        app_id: Firebase app ID (for example, 1:1234567890:android:abcdef)
        issue_id: Full 32-character lowercase hex Crashlytics issue ID (from
            list_crashlytics_issues)

    Returns:
        The issue with its title, errorType, state, and Firebase console uri
    """
    client = get_crashlytics_client_from_context()
    return client.get_issue(
        project_id=project_id,
        app_id=app_id,
        issue_id=issue_id,
    )


@mcp.tool(annotations=_WRITE_TOOL)
def close_crashlytics_issue(
    project_id: str,
    app_id: str,
    issue_id: str,
) -> dict[str, Any]:
    """Close a Firebase Crashlytics issue, including fatal crashes and Android ANRs.

    This changes the issue state in Firebase Crashlytics to CLOSED. It does not
    close the similarly named Android Vitals issue in Google Play Console,
    because the public Play Developer Reporting API only supports searching
    those issues and exposes no state-update endpoint.

    Disabled in read-only mode.

    Args:
        project_id: Firebase/Google Cloud project ID
        app_id: Firebase app ID (for example, 1:1234567890:android:abcdef)
        issue_id: Full 32-character lowercase hex Crashlytics issue ID from
            list_crashlytics_issues (for example,
            c07d6e046632025ecd72f628ee1bf2ce), not the full resource name, not
            a truncated prefix, and not an Android Vitals issue ID from
            list_error_issues

    Returns:
        The updated Firebase Crashlytics issue with state CLOSED
    """
    if blocked := _read_only_block("close_crashlytics_issue"):
        return blocked
    client = get_crashlytics_client_from_context()
    return client.close_issue(
        project_id=project_id,
        app_id=app_id,
        issue_id=issue_id,
    )


@mcp.tool(annotations=_READ_TOOL)
def get_review(
    package_name: str,
    review_id: str,
    translation_language: str | None = None,
) -> dict[str, Any]:
    """Get a single user review by its ID.

    Args:
        package_name: App package name
        review_id: Review ID (from get_reviews)
        translation_language: Optional language to translate the review to

    Returns:
        The review with rating, text, and any developer reply
    """
    client = get_client_from_context()

    review = client.get_review(
        package_name=package_name,
        review_id=review_id,
        translation_language=translation_language,
    )

    return {**review.model_dump(), "untrusted_content_note": UNTRUSTED_CONTENT_NOTE}


# =============================================================================
# Subscription Tools
# =============================================================================


def _summarize_regional_prices(plan: dict[str, Any]) -> dict[str, Any]:
    """Replace the per-region prices of a base plan, offer phase or purchase option by a count."""
    tables = ("regionalConfigs", "regionalPricingAndAvailabilityConfigs")
    # Google's JSON omits empty repeated fields: no key means zero regions.
    summary = {key: value for key, value in plan.items() if key not in tables}
    configs = plan.get(tables[0]) or plan.get(tables[1])
    summary["regionalConfigCount"] = len(configs) if isinstance(configs, list) else 0
    return summary


@mcp.tool(annotations=_READ_TOOL)
def list_subscriptions(
    package_name: str,
    include_regional_prices: bool = False,
    include_listings: bool = False,
) -> list[dict[str, Any]]:
    """List all subscription products for an app.

    Per-region prices are omitted by default: each base plan carries ~170
    regional prices, so even a few subscriptions exceed a tool result's size
    limit. Each base plan reports ``regionalConfigCount`` instead. Use
    get_subscription for one product's prices, or include_regional_prices=True
    for all of them. Translations are left out in the same way, with
    ``listing_languages`` in their place. (Ported from lusky3/play-store-mcp #190, MIT.)

    Args:
        package_name: App package name
        include_regional_prices: Include each base plan's full ``regionalConfigs``
            price table (default: False)
        include_listings: Include the title, description and benefits in every
            language (default: False)

    Returns:
        List of subscription products with their base plans
    """
    client = get_client_from_context()

    subscriptions = [sub.model_dump() for sub in client.list_subscriptions(package_name)]
    if not include_regional_prices:
        for sub in subscriptions:
            sub["base_plans"] = [_summarize_regional_prices(bp) for bp in sub["base_plans"]]
    if not include_listings:
        for sub in subscriptions:
            sub["listing_languages"] = sorted(
                listing.get("languageCode", "") for listing in sub.pop("listings")
            )
    return subscriptions


@mcp.tool(annotations=_READ_TOOL)
def get_subscription_status(
    package_name: str,
    subscription_id: str,
    purchase_token: str,
) -> dict[str, Any]:
    """Get the status of a subscription purchase.

    Args:
        package_name: App package name
        subscription_id: Subscription product ID
        purchase_token: The purchase token from the client app

    Returns:
        State (active, grace period, on hold, canceled, expired...), expiry, renewal,
        price, latest order, every line item, and the etag for
        defer_subscription_purchase. state_context says why and when it was canceled
    """
    client = get_client_from_context()

    status = client.get_subscription_purchase(
        package_name=package_name,
        subscription_id=subscription_id,
        token=purchase_token,
    )

    result = status.model_dump()
    canceled = status.state_context.get("canceledStateContext", {})
    survey = canceled.get("userInitiatedCancellation", {}).get("cancelSurveyResult", {})
    if survey.get("reasonUserInput"):
        result["untrusted_content_note"] = UNTRUSTED_CONTENT_NOTE
    return result


@mcp.tool(annotations=_READ_TOOL)
def list_voided_purchases(
    package_name: str,
    max_results: int = 100,
    include_subscriptions: bool = True,
    start_time: str = "",
    end_time: str = "",
    include_partial_refunds: bool = False,
) -> list[dict[str, Any]]:
    """List voided purchases (refunds, chargebacks, cancellations) of the last 30 days.

    Tell orders apart by order_id: the renewals of one subscription share its
    purchase_token.

    Args:
        package_name: App package name
        max_results: Maximum number of results (default: 100)
        include_subscriptions: Also list voided subscription orders (default: True)
        start_time: Date or RFC3339 time, at most 30 days ago. A date is a day in UTC
        end_time: Date (inclusive) or RFC3339 time (default: now)
        include_partial_refunds: Also list refunds of a part of a multi-quantity
            purchase, with voided_quantity

    Returns:
        List of voided purchases with reason and timing
    """
    client = get_client_from_context()

    voided = client.list_voided_purchases(
        package_name=package_name,
        max_results=max_results,
        include_subscriptions=include_subscriptions,
        start_time=start_time,
        end_time=end_time,
        include_partial_refunds=include_partial_refunds,
    )

    return [v.model_dump() for v in voided]


@mcp.tool(annotations=_READ_TOOL)
def get_product_purchase(
    package_name: str,
    product_id: str,
    purchase_token: str,
) -> dict[str, Any]:
    """Get the status of an in-app product purchase.

    Args:
        package_name: App package name
        product_id: In-app product SKU
        purchase_token: The purchase token from the client app

    Returns:
        Product purchase status (purchase/consumption/acknowledgement state, order, region)
    """
    client = get_client_from_context()

    purchase = client.get_product_purchase(
        package_name=package_name,
        product_id=product_id,
        token=purchase_token,
    )

    return purchase.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def acknowledge_product_purchase(
    package_name: str,
    product_id: str,
    purchase_token: str,
    developer_payload: str | None = None,
) -> dict[str, Any]:
    """Acknowledge an in-app product purchase.

    Purchases not acknowledged within 3 days are automatically refunded.

    Args:
        package_name: App package name
        product_id: In-app product SKU
        purchase_token: The purchase token from the client app
        developer_payload: Optional payload to associate with the purchase

    Returns:
        Result with success status and details
    """
    if blocked := _read_only_block("acknowledge_product_purchase"):
        return blocked
    client = get_client_from_context()

    result = client.acknowledge_product_purchase(
        package_name=package_name,
        product_id=product_id,
        token=purchase_token,
        developer_payload=developer_payload,
    )

    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def consume_product_purchase(
    package_name: str,
    product_id: str,
    purchase_token: str,
) -> dict[str, Any]:
    """Consume an in-app product purchase (for consumable products).

    Marks the product as consumed so the user can purchase it again.

    Args:
        package_name: App package name
        product_id: In-app product SKU
        purchase_token: The purchase token from the client app

    Returns:
        Result with success status and details
    """
    if blocked := _read_only_block("consume_product_purchase"):
        return blocked
    client = get_client_from_context()

    result = client.consume_product_purchase(
        package_name=package_name,
        product_id=product_id,
        token=purchase_token,
    )

    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def refund_order(
    package_name: str,
    order_id: str,
    revoke: bool = False,
) -> dict[str, Any]:
    """Refund an order, optionally revoking the user's entitlement.

    Args:
        package_name: App package name
        order_id: Order ID to refund
        revoke: If True, also revoke the user's entitlement (default: False)

    Returns:
        Result with success status and details
    """
    if blocked := _read_only_block("refund_order"):
        return blocked
    client = get_client_from_context()

    result = client.refund_order(package_name=package_name, order_id=order_id, revoke=revoke)

    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def cancel_subscription_purchase(
    package_name: str,
    purchase_token: str,
    cancellation_type: str = "USER_REQUESTED_STOP_RENEWALS",
) -> dict[str, Any]:
    """Cancel a subscription purchase.

    Args:
        package_name: App package name
        purchase_token: The purchase token from the client app
        cancellation_type: USER_REQUESTED_STOP_RENEWALS (default),
            DEVELOPER_REQUESTED_STOP_PAYMENTS, or CANCELLATION_TYPE_UNSPECIFIED

    Returns:
        Result with success status and details
    """
    if blocked := _read_only_block("cancel_subscription_purchase"):
        return blocked
    client = get_client_from_context()

    result = client.cancel_subscription_purchase(
        package_name=package_name,
        token=purchase_token,
        cancellation_type=cancellation_type,
    )

    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def defer_subscription_purchase(
    package_name: str,
    purchase_token: str,
    defer_duration: str,
    etag: str,
    validate_only: bool = False,
) -> dict[str, Any]:
    """Defer a subscription purchase's next renewal.

    Args:
        package_name: App package name
        purchase_token: The purchase token from the client app
        defer_duration: Duration to defer, e.g. "604800s" for 7 days
        etag: Current etag of the subscription purchase, from get_subscription_status
        validate_only: Return the new expiry without deferring anything

    Returns:
        Result with success status and new expiry details
    """
    if blocked := _read_only_block("defer_subscription_purchase"):
        return blocked
    client = get_client_from_context()

    result = client.defer_subscription_purchase(
        package_name=package_name,
        token=purchase_token,
        defer_duration=defer_duration,
        etag=etag,
        validate_only=validate_only,
    )

    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def revoke_subscription_purchase(
    package_name: str,
    purchase_token: str,
    refund_type: str = "full",
    product_id: str = "",
) -> dict[str, Any]:
    """Revoke (refund) a subscription purchase.

    Args:
        package_name: App package name
        purchase_token: The purchase token from the client app
        refund_type: "full" (default) or "prorated" for every item of the purchase, or
            "item" to refund and revoke one item of a subscription with add-ons
        product_id: The item, required with "item" and refused otherwise

    Returns:
        Result with success status and details
    """
    if blocked := _read_only_block("revoke_subscription_purchase"):
        return blocked
    if refund_type not in ("full", "prorated", "item"):
        return {"error": "refund_type must be 'full', 'prorated' or 'item'"}
    client = get_client_from_context()

    result = client.revoke_subscription_purchase(
        package_name=package_name,
        token=purchase_token,
        refund_type=refund_type,
        product_id=product_id,
    )

    return result.model_dump()


def _utc_time(value: str, field: str) -> str:
    """An RFC 3339 time with a zone, as UTC ``...Z``."""
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        parsed = None
    if parsed is None or parsed.tzinfo is None:
        raise PlayStoreClientError(
            f"{field} must be a time with its zone, like 2027-01-31T00:00:00Z"
        )
    return parsed.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


@mcp.tool(annotations=_WRITE_TOOL)
def schedule_subscription_plan_transition(
    package_name: str,
    purchase_token: str,
    product_id: str,
    earliest_transition_time: str,
    mode: Literal["tentative", "definite"] = "tentative",
    etag: str = "",
    confirm_token: str | None = None,
) -> dict[str, Any]:
    """Schedule a subscriber's move to the new plan of a subscription, at a renewal.

    The move happens at the first renewal on or after earliest_transition_time. Which
    plan it moves to is the transition target of the subscriber's base plan, set in
    Play Console (or in the base plan's transitionTargetConfig), not here.
    "tentative" can be undone with cancel_subscription_plan_transition until it
    happens. "definite" cannot be undone, so it needs two calls: the first changes
    nothing and returns the purchase's current line item and a confirm_token; call
    again with the token only if the user agrees.

    Args:
        package_name: App package name
        purchase_token: The purchase token from the client app
        product_id: The subscription product of the purchase that moves
        earliest_transition_time: RFC 3339 time with zone, e.g. 2027-01-31T00:00:00Z
        mode: "tentative" (default, can be cancelled) or "definite"
        etag: From get_subscription_status; Google refuses if the purchase changed since
        confirm_token: Token from the first call of a definite move, valid once for 10 minutes

    Returns:
        Result with success, and planTransitionDetails in details: target product, base
        plan, offer, price, state and expected time
    """
    if blocked := _read_only_block("schedule_subscription_plan_transition"):
        return blocked

    def _schedule() -> dict[str, Any]:
        when = _utc_time(earliest_transition_time, "earliest_transition_time")
        client = get_client_from_context()
        if mode == "definite":
            status = client.get_subscription_purchase(
                package_name=package_name, subscription_id=product_id, token=purchase_token
            )
            items = [i for i in status.line_items if i.get("productId") == product_id]
            if not items:
                return {
                    "error": (
                        f"The purchase has no item {product_id[:80]!r}. Items: "
                        + ", ".join(str(i.get("productId")) for i in status.line_items)
                    )
                }
            subject = {
                "package_name": package_name,
                "purchase_token": purchase_token,
                "product_id": product_id,
                "earliest_transition_time": when,
                "etag": etag,
                # A token from before the purchase changed is refused.
                "purchase_etag": status.etag,
            }
            preview = {
                "mode": "definite: cannot be undone",
                "product_id": product_id,
                "earliest_transition_time": when,
                "subscription_state": status.subscription_state,
                "current_items": clean_json(items),
            }
            pending = _confirm(
                "schedule_subscription_plan_transition", subject, confirm_token, lambda: preview
            )
            if pending is not None:
                return pending
        result = client.schedule_subscription_plan_transition(
            package_name, purchase_token, product_id, when, definite=mode == "definite", etag=etag
        )
        return result.model_dump()

    return _report_errors(_schedule)


@mcp.tool(annotations=_WRITE_TOOL)
def cancel_subscription_plan_transition(
    package_name: str, purchase_token: str, product_id: str, etag: str = ""
) -> dict[str, Any]:
    """Cancel a tentative plan transition that has not happened yet.

    Args:
        package_name: App package name
        purchase_token: The purchase token from the client app
        product_id: The subscription product whose transition is cancelled
        etag: From get_subscription_status; Google refuses if the purchase changed since
    """
    if blocked := _read_only_block("cancel_subscription_plan_transition"):
        return blocked
    client = get_client_from_context()
    return client.cancel_subscription_plan_transition(
        package_name, purchase_token, product_id, etag
    ).model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def activate_subscription_offer_targeting(
    package_name: str, purchase_token: str, offer_id: str
) -> dict[str, Any]:
    """Make this subscriber eligible for a discounted offer of their base plan.

    Undo with deactivate_subscription_offer_targeting.

    Args:
        package_name: App package name
        purchase_token: The purchase token from the client app
        offer_id: The discounted offer (list_subscription_offers)
    """
    if blocked := _read_only_block("activate_subscription_offer_targeting"):
        return blocked
    client = get_client_from_context()
    return client.set_subscription_offer_targeting(
        package_name, purchase_token, offer_id, active=True
    ).model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def deactivate_subscription_offer_targeting(
    package_name: str, purchase_token: str, offer_id: str
) -> dict[str, Any]:
    """Stop targeting a discounted offer at this subscriber.

    Args:
        package_name: App package name
        purchase_token: The purchase token from the client app
        offer_id: The discounted offer
    """
    if blocked := _read_only_block("deactivate_subscription_offer_targeting"):
        return blocked
    client = get_client_from_context()
    return client.set_subscription_offer_targeting(
        package_name, purchase_token, offer_id, active=False
    ).model_dump()


@mcp.tool(annotations=_READ_TOOL)
def get_product_purchase_v2(
    package_name: str,
    purchase_token: str,
) -> dict[str, Any]:
    """Get the status of an in-app product purchase using the v2 API.

    Unlike get_product_purchase, this identifies the purchase by token alone
    (no product ID) and returns line items and acknowledgement state.

    Args:
        package_name: App package name
        purchase_token: The purchase token from the client app

    Returns:
        Product purchase (v2) status
    """
    client = get_client_from_context()

    purchase = client.get_product_purchase_v2(package_name=package_name, token=purchase_token)

    return purchase.model_dump()


# =============================================================================
# In-App Products Tools
# =============================================================================


@mcp.tool(annotations=_READ_TOOL)
def list_in_app_products(package_name: str, include_details: bool = False) -> list[dict[str, Any]]:
    """List all in-app products for an app (Google's old catalog).

    If Google answers "Please migrate to the new publishing API", the products are
    in list_one_time_products.

    Regional prices and translations are left out by default, because a product can
    have about 170 and 80 of them. price_regions and listing_languages name what
    there is; get_in_app_product has it for one product.

    Args:
        package_name: App package name
        include_details: Include every regional price and translation

    Returns:
        List of in-app products with SKU, title, description, and pricing
    """
    client = get_client_from_context()

    products = client.list_in_app_products(package_name)
    if include_details:
        return [product.model_dump() for product in products]
    return [
        {
            **product.model_dump(exclude={"prices", "listings"}),
            "price_regions": sorted(product.prices),
            "listing_languages": sorted(product.listings),
        }
        for product in products
    ]


@mcp.tool(annotations=_READ_TOOL)
def get_in_app_product(
    package_name: str,
    sku: str,
) -> dict[str, Any]:
    """Get details of a specific in-app product.

    Args:
        package_name: App package name
        sku: Product SKU identifier

    Returns:
        In-app product details including title, description, and pricing
    """
    client = get_client_from_context()

    product = client.get_in_app_product(package_name, sku)
    return product.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def create_in_app_product(
    package_name: str,
    product: dict[str, Any],
    auto_convert_missing_prices: bool = False,
) -> dict[str, Any]:
    """Create a new in-app product in the catalog.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        product: In-app product resource body (e.g. sku, purchaseType, defaultPrice,
            listings, status, defaultLanguage)
        auto_convert_missing_prices: Fill missing regional prices from the default price

    Returns:
        The created in-app product
    """
    if blocked := _read_only_block("create_in_app_product"):
        return blocked
    client = get_client_from_context()

    result = client.create_in_app_product(
        package_name=package_name,
        product=product,
        auto_convert_missing_prices=auto_convert_missing_prices,
    )
    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def update_in_app_product(
    package_name: str,
    sku: str,
    product: dict[str, Any],
    auto_convert_missing_prices: bool = False,
    allow_missing: bool = False,
) -> dict[str, Any]:
    """Update (replace) an in-app product.

    Whatever the product lacks, such as a regional price or a translation, is lost.
    Start from play_api_get(method="inappproducts.get"), which has the API's names.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        sku: Product SKU identifier
        product: In-app product resource body
        auto_convert_missing_prices: Auto-convert prices for regions without a
            specified price based on the default price (default: False)
        allow_missing: Create the product if it does not exist

    Returns:
        The updated in-app product
    """
    if blocked := _read_only_block("update_in_app_product"):
        return blocked
    client = get_client_from_context()

    result = client.update_in_app_product(
        package_name=package_name,
        sku=sku,
        product=product,
        auto_convert_missing_prices=auto_convert_missing_prices,
        allow_missing=allow_missing,
    )
    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def patch_in_app_product(
    package_name: str,
    sku: str,
    product: dict[str, Any],
    auto_convert_missing_prices: bool = False,
) -> dict[str, Any]:
    """Partially update an existing in-app product.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        sku: Product SKU identifier
        product: Partial in-app product resource body with fields to change
        auto_convert_missing_prices: Fill missing regional prices from the default price

    Returns:
        The patched in-app product
    """
    if blocked := _read_only_block("patch_in_app_product"):
        return blocked
    client = get_client_from_context()

    result = client.patch_in_app_product(
        package_name=package_name,
        sku=sku,
        product=product,
        auto_convert_missing_prices=auto_convert_missing_prices,
    )
    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def delete_in_app_product(
    package_name: str,
    sku: str,
) -> dict[str, Any]:
    """Delete an in-app product from the catalog.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        sku: Product SKU identifier

    Returns:
        Result with success status
    """
    if blocked := _read_only_block("delete_in_app_product"):
        return blocked
    client = get_client_from_context()

    result = client.delete_in_app_product(package_name=package_name, sku=sku)
    return result.model_dump()


@mcp.tool(annotations=_READ_TOOL)
def batch_get_in_app_products(
    package_name: str,
    skus: list[str],
) -> list[dict[str, Any]]:
    """Get details for multiple in-app products at once.

    Args:
        package_name: App package name
        skus: List of product SKUs to retrieve

    Returns:
        List of in-app products, in the same order as requested
    """
    client = get_client_from_context()

    products = client.batch_get_in_app_products(package_name=package_name, skus=skus)
    return [product.model_dump() for product in products]


@mcp.tool(annotations=_WRITE_TOOL)
def batch_delete_in_app_products(
    package_name: str,
    skus: list[str],
) -> dict[str, Any]:
    """Delete multiple in-app products in a single operation.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        skus: List of product SKUs to delete

    Returns:
        Result with success status
    """
    if blocked := _read_only_block("batch_delete_in_app_products"):
        return blocked
    client = get_client_from_context()

    result = client.batch_delete_in_app_products(package_name=package_name, skus=skus)
    return result.model_dump()


# =============================================================================
# One-Time Product Catalog Tools
# =============================================================================


@mcp.tool(annotations=_READ_TOOL)
def get_one_time_product(
    package_name: str,
    product_id: str,
) -> dict[str, Any]:
    """Get details of a specific one-time product.

    Args:
        package_name: App package name
        product_id: One-time product ID

    Returns:
        One-time product details including listings and purchase options
    """
    client = get_client_from_context()

    product = client.get_one_time_product(package_name, product_id)
    return product.model_dump()


@mcp.tool(annotations=_READ_TOOL)
def list_one_time_products(
    package_name: str,
    include_details: bool = False,
) -> list[dict[str, Any]]:
    """List all one-time products for an app.

    Regional prices and translations are left out by default, because a product can
    have about 170 and 80 of them. Each purchase option has a regionalConfigCount, and
    listing_languages names the translations; get_one_time_product has it all.

    Args:
        package_name: App package name
        include_details: Include every regional price and translation

    Returns:
        List of one-time products
    """
    client = get_client_from_context()

    products = client.list_one_time_products(package_name)
    if include_details:
        return [product.model_dump() for product in products]
    return [
        {
            **product.model_dump(exclude={"listings"}),
            "purchase_options": [
                _summarize_regional_prices(option) for option in product.purchase_options
            ],
            "listing_languages": [listing.get("languageCode") for listing in product.listings],
        }
        for product in products
    ]


@mcp.tool(annotations=_READ_TOOL)
def batch_get_one_time_products(
    package_name: str,
    product_ids: list[str],
) -> list[dict[str, Any]]:
    """Get details for multiple one-time products at once.

    Args:
        package_name: App package name
        product_ids: List of one-time product IDs to retrieve

    Returns:
        List of one-time products
    """
    client = get_client_from_context()

    products = client.batch_get_one_time_products(
        package_name=package_name, product_ids=product_ids
    )
    return [product.model_dump() for product in products]


@mcp.tool(annotations=_WRITE_TOOL)
def patch_one_time_product(
    package_name: str,
    product_id: str,
    product: dict[str, Any],
    update_mask: str,
    regions_version: str = "",
    allow_missing: bool = False,
) -> dict[str, Any]:
    """Update a one-time product, or with allow_missing create it.

    A list in update_mask, such as listings, is replaced as a whole: send every
    language, starting from get_one_time_product.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        product_id: One-time product ID
        product: Partial OneTimeProduct resource body with fields to change
        update_mask: Comma-separated list of fields to update
        regions_version: Version of Play's region list that the prices were made for, e.g.
            2026/01. Default: the current one. Pass an older one if Google refuses
            older prices or currencies
        allow_missing: Create it if it does not exist; update_mask is then ignored

    Returns:
        The patched one-time product
    """
    if blocked := _read_only_block("patch_one_time_product"):
        return blocked
    client = get_client_from_context()

    result = client.patch_one_time_product(
        package_name=package_name,
        product_id=product_id,
        product=product,
        update_mask=update_mask,
        regions_version=regions_version,
        allow_missing=allow_missing,
    )
    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def delete_one_time_product(
    package_name: str,
    product_id: str,
) -> dict[str, Any]:
    """Delete a one-time product from the catalog.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        product_id: One-time product ID

    Returns:
        Result with success status
    """
    if blocked := _read_only_block("delete_one_time_product"):
        return blocked
    client = get_client_from_context()

    result = client.delete_one_time_product(package_name=package_name, product_id=product_id)
    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def batch_update_one_time_products(
    package_name: str,
    requests: list[dict[str, Any]],
) -> list[dict[str, Any]] | dict[str, Any]:
    """Update multiple one-time products in a single operation.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        requests: List of UpdateOneTimeProductRequest bodies (each with oneTimeProduct,
            updateMask, and optional regionsVersion (default: the current one) / allowMissing)

    Returns:
        List of updated one-time products, or an error object in read-only mode
    """
    if blocked := _read_only_block("batch_update_one_time_products"):
        return blocked
    client = get_client_from_context()

    products = client.batch_update_one_time_products(package_name=package_name, requests=requests)
    return [product.model_dump() for product in products]


@mcp.tool(annotations=_WRITE_TOOL)
def batch_delete_one_time_products(
    package_name: str,
    requests: list[dict[str, Any]],
) -> dict[str, Any]:
    """Delete multiple one-time products in a single operation.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        requests: List of DeleteOneTimeProductRequest bodies (each with productId
            and optional packageName / latencyTolerance)

    Returns:
        Result with success status
    """
    if blocked := _read_only_block("batch_delete_one_time_products"):
        return blocked
    client = get_client_from_context()

    result = client.batch_delete_one_time_products(package_name=package_name, requests=requests)
    return result.model_dump()


# =============================================================================
# One-Time Product Purchase Option Tools
# =============================================================================


@mcp.tool(annotations=_WRITE_TOOL)
def batch_delete_purchase_options(
    package_name: str,
    product_id: str,
    requests: list[dict[str, Any]],
) -> dict[str, Any]:
    """Delete multiple purchase options from a one-time product in a single operation.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        product_id: Parent one-time product ID
        requests: List of DeletePurchaseOptionRequest bodies (each with purchaseOptionId
            and optional latencyTolerance)

    Returns:
        Result with success status
    """
    if blocked := _read_only_block("batch_delete_purchase_options"):
        return blocked
    client = get_client_from_context()

    result = client.batch_delete_purchase_options(
        package_name=package_name, product_id=product_id, requests=requests
    )
    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def batch_update_purchase_option_states(
    package_name: str,
    product_id: str,
    requests: list[dict[str, Any]],
) -> list[dict[str, Any]] | dict[str, Any]:
    """Activate or deactivate multiple purchase options in a single operation.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        product_id: Parent one-time product ID
        requests: List of UpdatePurchaseOptionStateRequest bodies (each with a nested
            activatePurchaseOptionRequest or deactivatePurchaseOptionRequest)

    Returns:
        List of updated one-time products, or an error object in read-only mode
    """
    if blocked := _read_only_block("batch_update_purchase_option_states"):
        return blocked
    client = get_client_from_context()

    products = client.batch_update_purchase_option_states(
        package_name=package_name, product_id=product_id, requests=requests
    )
    return [product.model_dump() for product in products]


# =============================================================================
# One-Time Product Purchase Option Offer Tools
# =============================================================================


@mcp.tool(annotations=_READ_TOOL)
def list_purchase_option_offers(
    package_name: str,
    product_id: str,
    purchase_option_id: str,
    include_regions: bool = False,
) -> list[dict[str, Any]]:
    """List all offers for a one-time product purchase option.

    Regional settings are left out by default, because an offer has about 170 of
    them; a count is in their place.

    Args:
        package_name: App package name
        product_id: Parent one-time product ID ('-' wildcard lists across products)
        purchase_option_id: Parent purchase option ID ('-' wildcard lists across options)
        include_regions: Include the discount and availability in every region

    Returns:
        List of one-time product offers
    """
    client = get_client_from_context()

    offers = client.list_purchase_option_offers(
        package_name=package_name,
        product_id=product_id,
        purchase_option_id=purchase_option_id,
    )
    if include_regions:
        return [offer.model_dump() for offer in offers]
    return [
        {
            **offer.model_dump(exclude={"regional_pricing_and_availability_configs"}),
            "region_count": len(offer.regional_pricing_and_availability_configs),
        }
        for offer in offers
    ]


@mcp.tool(annotations=_READ_TOOL)
def batch_get_purchase_option_offers(
    package_name: str,
    product_id: str,
    purchase_option_id: str,
    requests: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Get details for multiple one-time product offers at once.

    Args:
        package_name: App package name
        product_id: Parent one-time product ID ('-' wildcard allowed)
        purchase_option_id: Parent purchase option ID ('-' wildcard allowed)
        requests: List of GetOneTimeProductOfferRequest bodies

    Returns:
        List of one-time product offers
    """
    client = get_client_from_context()

    offers = client.batch_get_purchase_option_offers(
        package_name=package_name,
        product_id=product_id,
        purchase_option_id=purchase_option_id,
        requests=requests,
    )
    return [offer.model_dump() for offer in offers]


@mcp.tool(annotations=_WRITE_TOOL)
def activate_purchase_option_offer(
    package_name: str,
    product_id: str,
    purchase_option_id: str,
    offer_id: str,
) -> dict[str, Any]:
    """Activate a one-time product offer, making it available to eligible buyers.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        product_id: Parent one-time product ID
        purchase_option_id: Parent purchase option ID
        offer_id: One-time product offer ID to activate

    Returns:
        The updated one-time product offer
    """
    if blocked := _read_only_block("activate_purchase_option_offer"):
        return blocked
    client = get_client_from_context()

    result = client.activate_purchase_option_offer(
        package_name=package_name,
        product_id=product_id,
        purchase_option_id=purchase_option_id,
        offer_id=offer_id,
    )
    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def deactivate_purchase_option_offer(
    package_name: str,
    product_id: str,
    purchase_option_id: str,
    offer_id: str,
) -> dict[str, Any]:
    """Deactivate a one-time product offer, making it unavailable to new buyers.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        product_id: Parent one-time product ID
        purchase_option_id: Parent purchase option ID
        offer_id: One-time product offer ID to deactivate

    Returns:
        The updated one-time product offer
    """
    if blocked := _read_only_block("deactivate_purchase_option_offer"):
        return blocked
    client = get_client_from_context()

    result = client.deactivate_purchase_option_offer(
        package_name=package_name,
        product_id=product_id,
        purchase_option_id=purchase_option_id,
        offer_id=offer_id,
    )
    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def cancel_purchase_option_offer(
    package_name: str,
    product_id: str,
    purchase_option_id: str,
    offer_id: str,
) -> dict[str, Any]:
    """Cancel a one-time product offer (e.g. a pre-order offer).

    Disabled in read-only mode.

    Args:
        package_name: App package name
        product_id: Parent one-time product ID
        purchase_option_id: Parent purchase option ID
        offer_id: One-time product offer ID to cancel

    Returns:
        The updated one-time product offer
    """
    if blocked := _read_only_block("cancel_purchase_option_offer"):
        return blocked
    client = get_client_from_context()

    result = client.cancel_purchase_option_offer(
        package_name=package_name,
        product_id=product_id,
        purchase_option_id=purchase_option_id,
        offer_id=offer_id,
    )
    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def batch_update_purchase_option_offers(
    package_name: str,
    product_id: str,
    purchase_option_id: str,
    requests: list[dict[str, Any]],
) -> list[dict[str, Any]] | dict[str, Any]:
    """Create or update multiple one-time product offers in a single operation.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        product_id: Parent one-time product ID ('-' wildcard allowed)
        purchase_option_id: Parent purchase option ID ('-' wildcard allowed)
        requests: List of UpdateOneTimeProductOfferRequest bodies (each with
            oneTimeProductOffer, updateMask, and optional allowMissing / latencyTolerance /
            regionsVersion, by default the current one)

    Returns:
        List of updated one-time product offers, or an error object in read-only mode
    """
    if blocked := _read_only_block("batch_update_purchase_option_offers"):
        return blocked
    client = get_client_from_context()

    offers = client.batch_update_purchase_option_offers(
        package_name=package_name,
        product_id=product_id,
        purchase_option_id=purchase_option_id,
        requests=requests,
    )
    return [offer.model_dump() for offer in offers]


@mcp.tool(annotations=_WRITE_TOOL)
def batch_update_purchase_option_offer_states(
    package_name: str,
    product_id: str,
    purchase_option_id: str,
    requests: list[dict[str, Any]],
) -> list[dict[str, Any]] | dict[str, Any]:
    """Activate, deactivate or cancel multiple one-time product offers in a single operation.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        product_id: Parent one-time product ID ('-' wildcard allowed)
        purchase_option_id: Parent purchase option ID ('-' wildcard allowed)
        requests: List of UpdateOneTimeProductOfferStateRequest bodies (each with a nested
            activate/deactivate/cancel one-time product offer request)

    Returns:
        List of updated one-time product offers, or an error object in read-only mode
    """
    if blocked := _read_only_block("batch_update_purchase_option_offer_states"):
        return blocked
    client = get_client_from_context()

    offers = client.batch_update_purchase_option_offer_states(
        package_name=package_name,
        product_id=product_id,
        purchase_option_id=purchase_option_id,
        requests=requests,
    )
    return [offer.model_dump() for offer in offers]


@mcp.tool(annotations=_WRITE_TOOL)
def batch_delete_purchase_option_offers(
    package_name: str,
    product_id: str,
    purchase_option_id: str,
    requests: list[dict[str, Any]],
) -> dict[str, Any]:
    """Delete multiple one-time product offers in a single operation.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        product_id: Parent one-time product ID ('-' wildcard allowed)
        purchase_option_id: Parent purchase option ID ('-' wildcard allowed)
        requests: List of DeleteOneTimeProductOfferRequest bodies (each with offerId
            and optional latencyTolerance)

    Returns:
        Result with success status
    """
    if blocked := _read_only_block("batch_delete_purchase_option_offers"):
        return blocked
    client = get_client_from_context()

    result = client.batch_delete_purchase_option_offers(
        package_name=package_name,
        product_id=product_id,
        purchase_option_id=purchase_option_id,
        requests=requests,
    )
    return result.model_dump()


# =============================================================================
# Subscription Catalog Tools
# =============================================================================


@mcp.tool(annotations=_READ_TOOL)
def get_subscription(
    package_name: str,
    product_id: str,
) -> dict[str, Any]:
    """Get details of a specific subscription product.

    Args:
        package_name: App package name
        product_id: Subscription product ID

    Returns:
        Subscription product details including base plans
    """
    client = get_client_from_context()

    subscription = client.get_subscription(package_name, product_id)
    return subscription.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def create_subscription(
    package_name: str,
    product_id: str,
    subscription: dict[str, Any],
    regions_version: str = "",
) -> dict[str, Any]:
    """Create a new subscription product in the catalog.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        product_id: Subscription product ID
        subscription: Subscription resource body (e.g. basePlans, listings)
        regions_version: Version of Play's region list that the prices were made for, e.g.
            2026/01. Default: the current one. Pass an older one if Google refuses
            older prices or currencies

    Returns:
        The created subscription product
    """
    if blocked := _read_only_block("create_subscription"):
        return blocked
    client = get_client_from_context()

    result = client.create_subscription(
        package_name=package_name,
        product_id=product_id,
        subscription=subscription,
        regions_version=regions_version,
    )
    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def patch_subscription(
    package_name: str,
    product_id: str,
    subscription: dict[str, Any],
    update_mask: str,
    regions_version: str = "",
    allow_missing: bool = False,
) -> dict[str, Any]:
    """Update the fields in update_mask of a subscription product.

    A list, such as listings or basePlans, is replaced as a whole: send every
    entry, starting from get_subscription.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        product_id: Subscription product ID
        subscription: Partial Subscription resource body with fields to change
        update_mask: Comma-separated list of fields to update
        regions_version: Version of Play's region list that the prices were made for, e.g.
            2026/01. Default: the current one. Pass an older one if Google refuses
            older prices or currencies
        allow_missing: Create it if it does not exist; update_mask is then ignored

    Returns:
        The patched subscription product
    """
    if blocked := _read_only_block("patch_subscription"):
        return blocked
    client = get_client_from_context()

    result = client.patch_subscription(
        package_name=package_name,
        product_id=product_id,
        subscription=subscription,
        update_mask=update_mask,
        regions_version=regions_version,
        allow_missing=allow_missing,
    )
    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def delete_subscription(
    package_name: str,
    product_id: str,
) -> dict[str, Any]:
    """Delete a subscription product from the catalog.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        product_id: Subscription product ID

    Returns:
        Result with success status
    """
    if blocked := _read_only_block("delete_subscription"):
        return blocked
    client = get_client_from_context()

    result = client.delete_subscription(package_name=package_name, product_id=product_id)
    return result.model_dump()


@mcp.tool(annotations=_READ_TOOL)
def batch_get_subscriptions(
    package_name: str,
    product_ids: list[str],
) -> list[dict[str, Any]]:
    """Get details for multiple subscription products at once.

    Args:
        package_name: App package name
        product_ids: List of subscription product IDs to retrieve

    Returns:
        List of subscription products
    """
    client = get_client_from_context()

    subscriptions = client.batch_get_subscriptions(
        package_name=package_name, product_ids=product_ids
    )
    return [sub.model_dump() for sub in subscriptions]


@mcp.tool(annotations=_WRITE_TOOL)
def batch_update_subscriptions(
    package_name: str,
    requests: list[dict[str, Any]],
) -> list[dict[str, Any]] | dict[str, Any]:
    """Update multiple subscription products in a single operation.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        requests: List of UpdateSubscriptionRequest bodies (each with subscription,
            updateMask, and optional regionsVersion (default: the current one))

    Returns:
        List of updated subscription products, or an error object in read-only mode
    """
    if blocked := _read_only_block("batch_update_subscriptions"):
        return blocked
    client = get_client_from_context()

    subscriptions = client.batch_update_subscriptions(package_name=package_name, requests=requests)
    return [sub.model_dump() for sub in subscriptions]


# =============================================================================
# Subscription Base Plan Tools
# =============================================================================


@mcp.tool(annotations=_WRITE_TOOL)
def activate_base_plan(
    package_name: str,
    product_id: str,
    base_plan_id: str,
) -> dict[str, Any]:
    """Activate a subscription base plan, making it available to new subscribers.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        product_id: Parent subscription product ID
        base_plan_id: Base plan ID to activate

    Returns:
        The updated subscription product
    """
    if blocked := _read_only_block("activate_base_plan"):
        return blocked
    client = get_client_from_context()

    result = client.activate_base_plan(
        package_name=package_name,
        product_id=product_id,
        base_plan_id=base_plan_id,
    )
    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def deactivate_base_plan(
    package_name: str,
    product_id: str,
    base_plan_id: str,
) -> dict[str, Any]:
    """Deactivate a subscription base plan, making it unavailable to new subscribers.

    Existing subscribers keep their subscription. Disabled in read-only mode.

    Args:
        package_name: App package name
        product_id: Parent subscription product ID
        base_plan_id: Base plan ID to deactivate

    Returns:
        The updated subscription product
    """
    if blocked := _read_only_block("deactivate_base_plan"):
        return blocked
    client = get_client_from_context()

    result = client.deactivate_base_plan(
        package_name=package_name,
        product_id=product_id,
        base_plan_id=base_plan_id,
    )
    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def delete_base_plan(
    package_name: str,
    product_id: str,
    base_plan_id: str,
) -> dict[str, Any]:
    """Delete a subscription base plan.

    Only inactive base plans with no active subscribers can be deleted.
    Disabled in read-only mode.

    Args:
        package_name: App package name
        product_id: Parent subscription product ID
        base_plan_id: Base plan ID to delete

    Returns:
        Result with success status
    """
    if blocked := _read_only_block("delete_base_plan"):
        return blocked
    client = get_client_from_context()

    result = client.delete_base_plan(
        package_name=package_name,
        product_id=product_id,
        base_plan_id=base_plan_id,
    )
    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def migrate_base_plan_prices(
    package_name: str,
    product_id: str,
    base_plan_id: str,
    request: dict[str, Any],
) -> dict[str, Any]:
    """Migrate subscribers to the current base plan prices.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        product_id: Parent subscription product ID
        base_plan_id: Base plan ID whose prices to migrate
        request: MigrateBasePlanPricesRequest body (regionalPriceMigrations, and optional
            regionsVersion, by default the current one)

    Returns:
        The MigrateBasePlanPricesResponse (raw dict), or an error object in read-only mode
    """
    if blocked := _read_only_block("migrate_base_plan_prices"):
        return blocked
    client = get_client_from_context()

    return client.migrate_base_plan_prices(
        package_name=package_name,
        product_id=product_id,
        base_plan_id=base_plan_id,
        request=request,
    )


@mcp.tool(annotations=_WRITE_TOOL)
def batch_migrate_base_plan_prices(
    package_name: str,
    product_id: str,
    requests: list[dict[str, Any]],
) -> dict[str, Any]:
    """Migrate prices for multiple base plans in a single operation.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        product_id: Parent subscription product ID
        requests: List of MigrateBasePlanPricesRequest bodies

    Returns:
        The BatchMigrateBasePlanPricesResponse (raw dict), or an error object in
        read-only mode
    """
    if blocked := _read_only_block("batch_migrate_base_plan_prices"):
        return blocked
    client = get_client_from_context()

    return client.batch_migrate_base_plan_prices(
        package_name=package_name,
        product_id=product_id,
        requests=requests,
    )


@mcp.tool(annotations=_WRITE_TOOL)
def batch_update_base_plan_states(
    package_name: str,
    product_id: str,
    requests: list[dict[str, Any]],
) -> list[dict[str, Any]] | dict[str, Any]:
    """Activate or deactivate multiple base plans in a single operation.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        product_id: Parent subscription product ID
        requests: List of UpdateBasePlanStateRequest bodies (each with a nested
            activateBasePlanRequest or deactivateBasePlanRequest)

    Returns:
        The updated subscriptions, one per request
    """
    if blocked := _read_only_block("batch_update_base_plan_states"):
        return blocked
    client = get_client_from_context()

    results = client.batch_update_base_plan_states(
        package_name=package_name,
        product_id=product_id,
        requests=requests,
    )
    return [result.model_dump() for result in results]


# =============================================================================
# Subscription Offer Tools
# =============================================================================


@mcp.tool(annotations=_READ_TOOL)
def get_subscription_offer(
    package_name: str,
    product_id: str,
    base_plan_id: str,
    offer_id: str,
) -> dict[str, Any]:
    """Get details of a specific subscription offer.

    Args:
        package_name: App package name
        product_id: Parent subscription product ID
        base_plan_id: Parent base plan ID
        offer_id: Subscription offer ID

    Returns:
        The subscription offer details
    """
    client = get_client_from_context()

    offer = client.get_subscription_offer(
        package_name=package_name,
        product_id=product_id,
        base_plan_id=base_plan_id,
        offer_id=offer_id,
    )
    return offer.model_dump()


@mcp.tool(annotations=_READ_TOOL)
def list_subscription_offers(
    package_name: str,
    product_id: str,
    base_plan_id: str,
    include_regions: bool = False,
) -> list[dict[str, Any]]:
    """List all offers for a subscription base plan.

    Regional settings are left out by default, because an offer has about 170 of
    them; a count is in their place. get_subscription_offer has them all.

    Args:
        package_name: App package name
        product_id: Parent subscription product ID
        base_plan_id: Parent base plan ID ('-' wildcard lists offers across base plans)
        include_regions: Include the price and availability in every region

    Returns:
        List of subscription offers
    """
    client = get_client_from_context()

    offers = client.list_subscription_offers(
        package_name=package_name,
        product_id=product_id,
        base_plan_id=base_plan_id,
    )
    if include_regions:
        return [offer.model_dump() for offer in offers]
    return [
        {
            **offer.model_dump(exclude={"regional_configs"}),
            "phases": [_summarize_regional_prices(phase) for phase in offer.phases],
            "region_count": len(offer.regional_configs),
        }
        for offer in offers
    ]


@mcp.tool(annotations=_WRITE_TOOL)
def create_subscription_offer(
    package_name: str,
    product_id: str,
    base_plan_id: str,
    offer_id: str,
    offer: dict[str, Any],
    regions_version: str = "",
) -> dict[str, Any]:
    """Create a new subscription offer.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        product_id: Parent subscription product ID
        base_plan_id: Parent base plan ID
        offer_id: Subscription offer ID
        offer: SubscriptionOffer resource body (e.g. phases, regionalConfigs, targeting)
        regions_version: Version of Play's region list that the prices were made for, e.g.
            2026/01. Default: the current one. Pass an older one if Google refuses
            older prices or currencies

    Returns:
        The created subscription offer
    """
    if blocked := _read_only_block("create_subscription_offer"):
        return blocked
    client = get_client_from_context()

    result = client.create_subscription_offer(
        package_name=package_name,
        product_id=product_id,
        base_plan_id=base_plan_id,
        offer_id=offer_id,
        offer=offer,
        regions_version=regions_version,
    )
    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def patch_subscription_offer(
    package_name: str,
    product_id: str,
    base_plan_id: str,
    offer_id: str,
    offer: dict[str, Any],
    update_mask: str,
    regions_version: str = "",
    allow_missing: bool = False,
) -> dict[str, Any]:
    """Update the fields in update_mask of a subscription offer.

    A list, such as phases or regionalConfigs, is replaced as a whole: send every
    entry, starting from get_subscription_offer.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        product_id: Parent subscription product ID
        base_plan_id: Parent base plan ID
        offer_id: Subscription offer ID
        offer: Partial SubscriptionOffer resource body with fields to change
        update_mask: Comma-separated list of fields to update
        regions_version: Version of Play's region list that the prices were made for, e.g.
            2026/01. Default: the current one. Pass an older one if Google refuses
            older prices or currencies
        allow_missing: Create it if it does not exist; update_mask is then ignored

    Returns:
        The patched subscription offer
    """
    if blocked := _read_only_block("patch_subscription_offer"):
        return blocked
    client = get_client_from_context()

    result = client.patch_subscription_offer(
        package_name=package_name,
        product_id=product_id,
        base_plan_id=base_plan_id,
        offer_id=offer_id,
        offer=offer,
        update_mask=update_mask,
        regions_version=regions_version,
        allow_missing=allow_missing,
    )
    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def activate_subscription_offer(
    package_name: str,
    product_id: str,
    base_plan_id: str,
    offer_id: str,
) -> dict[str, Any]:
    """Activate a subscription offer, making it available to eligible subscribers.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        product_id: Parent subscription product ID
        base_plan_id: Parent base plan ID
        offer_id: Subscription offer ID to activate

    Returns:
        The updated subscription offer
    """
    if blocked := _read_only_block("activate_subscription_offer"):
        return blocked
    client = get_client_from_context()

    result = client.activate_subscription_offer(
        package_name=package_name,
        product_id=product_id,
        base_plan_id=base_plan_id,
        offer_id=offer_id,
    )
    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def deactivate_subscription_offer(
    package_name: str,
    product_id: str,
    base_plan_id: str,
    offer_id: str,
) -> dict[str, Any]:
    """Deactivate a subscription offer, making it unavailable to new subscribers.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        product_id: Parent subscription product ID
        base_plan_id: Parent base plan ID
        offer_id: Subscription offer ID to deactivate

    Returns:
        The updated subscription offer
    """
    if blocked := _read_only_block("deactivate_subscription_offer"):
        return blocked
    client = get_client_from_context()

    result = client.deactivate_subscription_offer(
        package_name=package_name,
        product_id=product_id,
        base_plan_id=base_plan_id,
        offer_id=offer_id,
    )
    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def delete_subscription_offer(
    package_name: str,
    product_id: str,
    base_plan_id: str,
    offer_id: str,
) -> dict[str, Any]:
    """Delete a subscription offer.

    Only inactive offers with no active subscribers can be deleted.
    Disabled in read-only mode.

    Args:
        package_name: App package name
        product_id: Parent subscription product ID
        base_plan_id: Parent base plan ID
        offer_id: Subscription offer ID to delete

    Returns:
        Result with success status
    """
    if blocked := _read_only_block("delete_subscription_offer"):
        return blocked
    client = get_client_from_context()

    result = client.delete_subscription_offer(
        package_name=package_name,
        product_id=product_id,
        base_plan_id=base_plan_id,
        offer_id=offer_id,
    )
    return result.model_dump()


@mcp.tool(annotations=_READ_TOOL)
def batch_get_subscription_offers(
    package_name: str,
    product_id: str,
    base_plan_id: str,
    requests: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Get details for multiple subscription offers in a single operation.

    Args:
        package_name: App package name
        product_id: Parent subscription product ID
        base_plan_id: Parent base plan ID ('-' wildcard allowed)
        requests: List of GetSubscriptionOfferRequest bodies

    Returns:
        List of subscription offers
    """
    client = get_client_from_context()

    offers = client.batch_get_subscription_offers(
        package_name=package_name,
        product_id=product_id,
        base_plan_id=base_plan_id,
        requests=requests,
    )
    return [offer.model_dump() for offer in offers]


@mcp.tool(annotations=_WRITE_TOOL)
def batch_update_subscription_offers(
    package_name: str,
    product_id: str,
    base_plan_id: str,
    requests: list[dict[str, Any]],
) -> list[dict[str, Any]] | dict[str, Any]:
    """Update multiple subscription offers in a single operation.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        product_id: Parent subscription product ID
        base_plan_id: Parent base plan ID ('-' wildcard allowed)
        requests: List of UpdateSubscriptionOfferRequest bodies (each with
            subscriptionOffer, updateMask, and optional regionsVersion (default: the current one))

    Returns:
        List of updated subscription offers, or an error object in read-only mode
    """
    if blocked := _read_only_block("batch_update_subscription_offers"):
        return blocked
    client = get_client_from_context()

    offers = client.batch_update_subscription_offers(
        package_name=package_name,
        product_id=product_id,
        base_plan_id=base_plan_id,
        requests=requests,
    )
    return [offer.model_dump() for offer in offers]


@mcp.tool(annotations=_WRITE_TOOL)
def batch_update_subscription_offer_states(
    package_name: str,
    product_id: str,
    base_plan_id: str,
    requests: list[dict[str, Any]],
) -> list[dict[str, Any]] | dict[str, Any]:
    """Activate or deactivate multiple subscription offers in a single operation.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        product_id: Parent subscription product ID
        base_plan_id: Parent base plan ID ('-' wildcard allowed)
        requests: List of UpdateSubscriptionOfferStateRequest bodies (each with a
            nested activateSubscriptionOfferRequest or deactivateSubscriptionOfferRequest)

    Returns:
        The updated subscription offers, one per request
    """
    if blocked := _read_only_block("batch_update_subscription_offer_states"):
        return blocked
    client = get_client_from_context()

    offers = client.batch_update_subscription_offer_states(
        package_name=package_name,
        product_id=product_id,
        base_plan_id=base_plan_id,
        requests=requests,
    )
    return [offer.model_dump() for offer in offers]


# =============================================================================
# Store Listings Tools
# =============================================================================


@mcp.tool(annotations=_READ_TOOL)
def get_listing(
    package_name: str,
    language: str = "en-US",
) -> dict[str, Any]:
    """Get store listing for a specific language.

    Args:
        package_name: App package name
        language: Language code (e.g., en-US, es-ES, fr-FR)

    Returns:
        Store listing with title, descriptions, and video
    """
    client = get_client_from_context()

    listing = client.get_listing(package_name, language)
    return listing.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def update_listing(
    package_name: str,
    language: str,
    title: str | None = None,
    full_description: str | None = None,
    short_description: str | None = None,
    video: str | None = None,
) -> dict[str, Any]:
    """Update store listing for a specific language.

    Fields that are not given keep their value. A language without a listing
    gets a new one.

    Args:
        package_name: App package name
        language: Language code (e.g., en-US, es-ES, fr-FR)
        title: App title (max 50 characters, optional)
        full_description: Full description (max 4000 characters, optional)
        short_description: Short description (max 80 characters, optional)
        video: YouTube video URL (optional)

    Returns:
        Update result with success status
    """
    if blocked := _read_only_block("update_listing"):
        return blocked
    if title is full_description is short_description is video is None:
        return {"error": "Give at least one of title, full_description, short_description, video"}
    try:
        _validate_package_name(package_name)
        _validate_language(language)
    except PlayStoreClientError as e:
        return {"error": str(e)}
    client = get_client_from_context()

    result = client.update_listing(
        package_name=package_name,
        language=language,
        title=title,
        full_description=full_description,
        short_description=short_description,
        video=video,
    )
    return result.model_dump()


@mcp.tool(annotations=_READ_TOOL)
def list_all_listings(package_name: str) -> list[dict[str, Any]]:
    """List all store listings for all languages.

    Args:
        package_name: App package name

    Returns:
        List of store listings for all configured languages
    """
    client = get_client_from_context()

    listings = client.list_all_listings(package_name)
    return [listing.model_dump() for listing in listings]


@mcp.tool(annotations=_WRITE_TOOL)
def delete_listing(
    package_name: str, language: str, confirm_token: str | None = None
) -> dict[str, Any]:
    """Delete the store listing of one language and commit. Two calls are needed.

    The first call changes nothing: it returns the texts that would be lost and
    a confirm_token. Show them to the user, and call again with the token only
    if the user agrees. There is no undo.

    Args:
        package_name: App package name
        language: Language code of the listing (e.g. en-US)
        confirm_token: Token from the first call, valid once for 10 minutes
    """
    if blocked := _read_only_block("delete_listing"):
        return blocked

    def _delete() -> dict[str, Any]:
        _validate_package_name(package_name)
        _validate_language(language)
        client = get_client_from_context()
        listings = {item.language: item for item in client.list_all_listings(package_name)}
        if language not in listings:
            return {"error": f"There is no {language} listing. Languages: {', '.join(listings)}"}
        listing = listings[language]
        subject = {"package_name": package_name, "listing": listing.model_dump()}
        pending = _confirm("delete_listing", subject, confirm_token, lambda: subject)
        if pending is not None:
            return pending
        client.delete_listing(package_name, listing)
        return {"success": True, "package_name": package_name, "deleted_language": language}

    return _report_errors(_delete)


@mcp.tool(annotations=_WRITE_TOOL)
def delete_all_listings(package_name: str, confirm_token: str | None = None) -> dict[str, Any]:
    """Delete the store listings of every language and commit. Two calls are needed.

    The first call changes nothing: it returns the languages and titles that
    would be lost and a confirm_token. Offer to save the texts first with
    list_all_listings. Call again with the token only if the user agrees. There
    is no undo.

    Args:
        package_name: App package name
        confirm_token: Token from the first call, valid once for 10 minutes
    """
    if blocked := _read_only_block("delete_all_listings"):
        return blocked

    def _delete() -> dict[str, Any]:
        _validate_package_name(package_name)
        client = get_client_from_context()
        listings = client.list_all_listings(package_name)
        titles = {item.language: item.title for item in listings}
        if not titles:
            return {"error": "The app has no store listings"}
        pending = _confirm(
            "delete_all_listings",
            {"package_name": package_name, "listings": [item.model_dump() for item in listings]},
            confirm_token,
            lambda: {"package_name": package_name, "languages": titles},
        )
        if pending is not None:
            return pending
        client.delete_all_listings(package_name, listings)
        return {"success": True, "package_name": package_name, "deleted_languages": list(titles)}

    return _report_errors(_delete)


@mcp.tool(annotations=_WRITE_TOOL)
def update_app_details(
    package_name: str,
    contact_email: str | None = None,
    contact_phone: str | None = None,
    contact_website: str | None = None,
    default_language: str | None = None,
) -> dict[str, Any]:
    """Change the public contact details or default language of an app and commit.

    Fields that are not given keep their value.

    Args:
        package_name: App package name
        contact_email: Support email shown on the store page
        contact_phone: Support phone number ("" removes it)
        contact_website: Website ("" removes it)
        default_language: Default listing language (BCP-47, e.g. en-US)
    """
    if blocked := _read_only_block("update_app_details"):
        return blocked

    def _update() -> dict[str, Any]:
        _validate_package_name(package_name)
        given = {
            "contactEmail": contact_email,
            "contactPhone": contact_phone,
            "contactWebsite": contact_website,
            "defaultLanguage": default_language,
        }
        fields = {name: value for name, value in given.items() if value is not None}
        if not fields:
            return {
                "error": "Give at least one of contact_email, contact_phone, contact_website, "
                "default_language"
            }
        if contact_email is not None:
            _require_text(contact_email=contact_email)
        if default_language is not None:
            _validate_language(default_language, "default_language")
        details = get_client_from_context().update_app_details(package_name, fields)
        return {"success": True, "package_name": package_name, "details": details}

    return _report_errors(_update)


# =============================================================================
# Testers Management Tools
# =============================================================================


@mcp.tool(annotations=_READ_TOOL)
def get_testers(
    package_name: str,
    track: str,
) -> dict[str, Any]:
    """Get testers for a specific testing track.

    Args:
        package_name: App package name
        track: Track name (internal, alpha, beta)

    Returns:
        Tester information with list of email addresses
    """
    client = get_client_from_context()

    testers = client.get_testers(package_name, track)
    return testers.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def update_testers(
    package_name: str,
    track: str,
    google_groups: list[str],
) -> dict[str, Any]:
    """Update testers for a specific testing track.

    Args:
        package_name: App package name
        track: Track name (internal, alpha, beta)
        google_groups: List of Google Group email addresses

    Returns:
        Update result with success status
    """
    if blocked := _read_only_block("update_testers"):
        return blocked
    client = get_client_from_context()

    result = client.update_testers(package_name, track, google_groups)
    return result


# =============================================================================
# Orders Tools
# =============================================================================


@mcp.tool(annotations=_READ_TOOL)
def get_order(
    package_name: str,
    order_id: str,
) -> dict[str, Any]:
    """Get detailed order/transaction information.

    Args:
        package_name: App package name
        order_id: Order ID to retrieve

    Returns:
        Order details including product, purchase state, and token
    """
    client = get_client_from_context()

    order = client.get_order(package_name, order_id)
    return order.model_dump()


@mcp.tool(annotations=_READ_TOOL)
def batch_get_orders(
    package_name: str,
    order_ids: list[str],
) -> list[dict[str, Any]]:
    """Get detailed information for multiple orders at once.

    Args:
        package_name: App package name
        order_ids: List of order IDs to retrieve (1-1000)

    Returns:
        List of order details
    """
    client = get_client_from_context()

    orders = client.batch_get_orders(package_name=package_name, order_ids=order_ids)
    return [order.model_dump() for order in orders]


# =============================================================================
# External Transactions Tools
# =============================================================================


@mcp.tool(annotations=_READ_TOOL)
def get_external_transaction(
    package_name: str,
    external_transaction_id: str,
) -> dict[str, Any]:
    """Get an external (alternative billing) transaction.

    Args:
        package_name: App package name
        external_transaction_id: External transaction ID

    Returns:
        External transaction details including state, amounts, and create time
    """
    client = get_client_from_context()

    transaction = client.get_external_transaction(
        package_name=package_name,
        external_transaction_id=external_transaction_id,
    )
    return transaction.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def create_external_transaction(
    package_name: str,
    external_transaction_id: str,
    transaction: dict[str, Any],
) -> dict[str, Any]:
    """Create an external (alternative billing) transaction.

    Args:
        package_name: App package name
        external_transaction_id: External transaction ID to assign
        transaction: ExternalTransaction resource body

    Returns:
        The created external transaction
    """
    if blocked := _read_only_block("create_external_transaction"):
        return blocked
    client = get_client_from_context()

    result = client.create_external_transaction(
        package_name=package_name,
        external_transaction_id=external_transaction_id,
        transaction=transaction,
    )
    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def refund_external_transaction(
    package_name: str,
    external_transaction_id: str,
    refund: dict[str, Any],
) -> dict[str, Any]:
    """Refund an external (alternative billing) transaction.

    Args:
        package_name: App package name
        external_transaction_id: External transaction ID to refund
        refund: RefundExternalTransactionRequest body (e.g. refundTime plus
            fullRefund or partialRefund)

    Returns:
        The refunded external transaction
    """
    if blocked := _read_only_block("refund_external_transaction"):
        return blocked
    client = get_client_from_context()

    result = client.refund_external_transaction(
        package_name=package_name,
        external_transaction_id=external_transaction_id,
        refund=refund,
    )
    return result.model_dump()


# =============================================================================
# Device Tier Config Tools
# =============================================================================


@mcp.tool(annotations=_READ_TOOL)
def get_device_tier_config(
    package_name: str,
    device_tier_config_id: str,
) -> dict[str, Any]:
    """Get a device tier config.

    Args:
        package_name: App package name
        device_tier_config_id: Device tier config ID

    Returns:
        Device tier config details including device groups, tier set, and country sets
    """
    client = get_client_from_context()

    config = client.get_device_tier_config(
        package_name=package_name,
        device_tier_config_id=device_tier_config_id,
    )
    return config.model_dump()


@mcp.tool(annotations=_READ_TOOL)
def list_device_tier_configs(package_name: str) -> list[dict[str, Any]]:
    """List all device tier configs for an app.

    Args:
        package_name: App package name

    Returns:
        List of device tier configs with device groups, tier set, and country sets
    """
    client = get_client_from_context()

    configs = client.list_device_tier_configs(package_name)
    return [config.model_dump() for config in configs]


@mcp.tool(annotations=_WRITE_TOOL)
def create_device_tier_config(
    package_name: str,
    config: dict[str, Any],
    allow_unknown_devices: bool = False,
) -> dict[str, Any]:
    """Create a new device tier config.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        config: DeviceTierConfig resource body (deviceGroups, deviceTierSet,
            userCountrySets)
        allow_unknown_devices: Accept device IDs unknown to Play's catalog rather
            than rejecting them (default: False)

    Returns:
        The created device tier config
    """
    if blocked := _read_only_block("create_device_tier_config"):
        return blocked
    client = get_client_from_context()

    result = client.create_device_tier_config(
        package_name=package_name,
        config=config,
        allow_unknown_devices=allow_unknown_devices,
    )
    return result.model_dump()


# =============================================================================
# Account Access Tools (Users & Grants)
# =============================================================================


@mcp.tool(annotations=_READ_TOOL)
def list_users(developer_id: str) -> list[dict[str, Any]]:
    """List users with access to a developer account.

    Args:
        developer_id: Developer account ID

    Returns:
        List of users with their access state and account-level permissions
    """
    client = get_client_from_context()

    users = client.list_users(developer_id)
    return [user.model_dump() for user in users]


@mcp.tool(annotations=_WRITE_TOOL)
def create_user(developer_id: str, user: dict[str, Any]) -> dict[str, Any]:
    """Grant a user access to a developer account.

    Disabled in read-only mode.

    Args:
        developer_id: Developer account ID
        user: User resource body (email, developerAccountPermissions,
            expirationTime, grants)

    Returns:
        The created user
    """
    if blocked := _read_only_block("create_user"):
        return blocked
    client = get_client_from_context()

    result = client.create_user(developer_id=developer_id, user=user)
    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def update_user(
    developer_id: str,
    email: str,
    user: dict[str, Any],
    update_mask: str,
) -> dict[str, Any]:
    """Update a user's account access.

    Disabled in read-only mode.

    Args:
        developer_id: Developer account ID
        email: Email of the user to update
        user: User resource body with the fields to update
        update_mask: Comma-separated list of fields to update (e.g.
            "developerAccountPermissions,expirationTime")

    Returns:
        The updated user
    """
    if blocked := _read_only_block("update_user"):
        return blocked
    client = get_client_from_context()

    result = client.update_user(
        developer_id=developer_id,
        email=email,
        user=user,
        update_mask=update_mask,
    )
    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def delete_user(developer_id: str, email: str) -> dict[str, Any]:
    """Remove a user's access to a developer account.

    Disabled in read-only mode.

    Args:
        developer_id: Developer account ID
        email: Email of the user to remove

    Returns:
        Access result with success status
    """
    if blocked := _read_only_block("delete_user"):
        return blocked
    client = get_client_from_context()

    result = client.delete_user(developer_id=developer_id, email=email)
    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def create_grant(developer_id: str, email: str, grant: dict[str, Any]) -> dict[str, Any]:
    """Grant a user app-level access.

    Disabled in read-only mode.

    Args:
        developer_id: Developer account ID
        email: Email of the user to grant access to
        grant: Grant resource body (packageName, appLevelPermissions)

    Returns:
        The created grant
    """
    if blocked := _read_only_block("create_grant"):
        return blocked
    client = get_client_from_context()

    result = client.create_grant(developer_id=developer_id, email=email, grant=grant)
    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def update_grant(
    developer_id: str,
    email: str,
    package_name: str,
    grant: dict[str, Any],
    update_mask: str,
) -> dict[str, Any]:
    """Update a user's app-level access.

    Disabled in read-only mode.

    Args:
        developer_id: Developer account ID
        email: Email of the user the grant belongs to
        package_name: App package name the grant applies to
        grant: Grant resource body with the fields to update
        update_mask: Comma-separated list of fields to update (e.g.
            "appLevelPermissions")

    Returns:
        The updated grant
    """
    if blocked := _read_only_block("update_grant"):
        return blocked
    client = get_client_from_context()

    result = client.update_grant(
        developer_id=developer_id,
        email=email,
        package_name=package_name,
        grant=grant,
        update_mask=update_mask,
    )
    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def delete_grant(developer_id: str, email: str, package_name: str) -> dict[str, Any]:
    """Remove a user's app-level access.

    Disabled in read-only mode.

    Args:
        developer_id: Developer account ID
        email: Email of the user the grant belongs to
        package_name: App package name the grant applies to

    Returns:
        Access result with success status
    """
    if blocked := _read_only_block("delete_grant"):
        return blocked
    client = get_client_from_context()

    result = client.delete_grant(
        developer_id=developer_id,
        email=email,
        package_name=package_name,
    )
    return result.model_dump()


# =============================================================================
# Data Safety Tools
# =============================================================================


@mcp.tool(annotations=_WRITE_TOOL)
def set_data_safety(
    package_name: str,
    safety_labels: dict[str, Any],
) -> dict[str, Any]:
    """Write the data safety labels declaration of an app.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        safety_labels: SafetyLabelsUpdateRequest resource body. Contains a
            `safetyLabels` string with the contents of the Data Safety CSV

    Returns:
        The result of the update
    """
    if blocked := _read_only_block("set_data_safety"):
        return blocked
    client = get_client_from_context()

    result = client.set_data_safety(
        package_name=package_name,
        safety_labels=safety_labels,
    )
    return result.model_dump()


# =============================================================================
# App Recovery Tools
# =============================================================================


@mcp.tool(annotations=_READ_TOOL)
def list_app_recoveries(package_name: str, version_code: int) -> list[dict[str, Any]]:
    """List all app recovery actions for an app version.

    Args:
        package_name: App package name
        version_code: App version code the recovery actions target

    Returns:
        List of app recovery actions with ID, status, targeting, and create time
    """
    client = get_client_from_context()

    recoveries = client.list_app_recoveries(package_name, version_code)
    return [recovery.model_dump() for recovery in recoveries]


@mcp.tool(annotations=_WRITE_TOOL)
def create_app_recovery(
    package_name: str,
    recovery: dict[str, Any],
) -> dict[str, Any]:
    """Create a draft app recovery action.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        recovery: CreateDraftAppRecoveryRequest resource body (e.g.
            `remoteInAppUpdate` plus `targeting`)

    Returns:
        The created app recovery action
    """
    if blocked := _read_only_block("create_app_recovery"):
        return blocked
    client = get_client_from_context()

    result = client.create_app_recovery(
        package_name=package_name,
        recovery=recovery,
    )
    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def deploy_app_recovery(
    package_name: str,
    app_recovery_id: str,
) -> dict[str, Any]:
    """Deploy an app recovery action to users.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        app_recovery_id: App recovery action ID

    Returns:
        The result of the deploy action
    """
    if blocked := _read_only_block("deploy_app_recovery"):
        return blocked
    client = get_client_from_context()

    result = client.deploy_app_recovery(
        package_name=package_name,
        app_recovery_id=app_recovery_id,
    )
    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def cancel_app_recovery(
    package_name: str,
    app_recovery_id: str,
) -> dict[str, Any]:
    """Cancel an app recovery action.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        app_recovery_id: App recovery action ID

    Returns:
        The result of the cancel action
    """
    if blocked := _read_only_block("cancel_app_recovery"):
        return blocked
    client = get_client_from_context()

    result = client.cancel_app_recovery(
        package_name=package_name,
        app_recovery_id=app_recovery_id,
    )
    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def add_app_recovery_targeting(
    package_name: str,
    app_recovery_id: str,
    targeting: dict[str, Any],
) -> dict[str, Any]:
    """Add targeting to an app recovery action.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        app_recovery_id: App recovery action ID
        targeting: AddTargetingRequest resource body (e.g. a `targetingUpdate`
            object)

    Returns:
        The result of the add-targeting action
    """
    if blocked := _read_only_block("add_app_recovery_targeting"):
        return blocked
    client = get_client_from_context()

    result = client.add_app_recovery_targeting(
        package_name=package_name,
        app_recovery_id=app_recovery_id,
        targeting=targeting,
    )
    return result.model_dump()


# =============================================================================
# Generated APKs Tools
# =============================================================================


@mcp.tool(annotations=_READ_TOOL)
def list_generated_apks(
    package_name: str,
    version_code: int,
) -> list[dict[str, Any]]:
    """List the APKs Google Play generated from an app bundle version.

    Returns one entry per downloadable generated APK (split, standalone,
    universal, asset pack slice, or recovery), each with a download ID that can
    be passed to `download_generated_apk`.

    Args:
        package_name: App package name
        version_code: Version code of the app bundle

    Returns:
        List of downloadable generated APKs with their download IDs and types, and the
        module, split, variant, recovery action, signing certificate and devices they are for
    """
    client = get_client_from_context()

    downloads = client.list_generated_apks(
        package_name=package_name,
        version_code=version_code,
    )
    return [download.model_dump() for download in downloads]


@mcp.tool(annotations=_READ_TOOL)
def download_generated_apk(
    package_name: str,
    version_code: int,
    download_id: str,
    destination_path: str,
) -> dict[str, Any]:
    """Download a single generated APK to a local file.

    Args:
        package_name: App package name
        version_code: Version code of the app bundle
        download_id: Download ID of the generated APK (from `list_generated_apks`)
        destination_path: Local path to write the APK bytes to

    Returns:
        Download result with success status and destination path
    """
    client = get_client_from_context()

    result = client.download_generated_apk(
        package_name=package_name,
        version_code=version_code,
        download_id=download_id,
        destination_path=destination_path,
    )
    return result.model_dump()


# =============================================================================
# System APK Variants Tools
# =============================================================================


@mcp.tool(annotations=_READ_TOOL)
def get_system_apk_variant(
    package_name: str,
    version_code: int,
    variant_id: int,
) -> dict[str, Any]:
    """Get a previously created system APK variant.

    Args:
        package_name: App package name
        version_code: Version code of the app bundle
        variant_id: ID of the system APK variant

    Returns:
        System APK variant details including device spec and options
    """
    client = get_client_from_context()

    variant = client.get_system_apk_variant(
        package_name=package_name,
        version_code=version_code,
        variant_id=variant_id,
    )
    return variant.model_dump()


@mcp.tool(annotations=_READ_TOOL)
def list_system_apk_variants(
    package_name: str,
    version_code: int,
) -> list[dict[str, Any]]:
    """List previously created system APK variants for an app bundle version.

    Args:
        package_name: App package name
        version_code: Version code of the app bundle

    Returns:
        List of system APK variants with their IDs, device specs, and options
    """
    client = get_client_from_context()

    variants = client.list_system_apk_variants(
        package_name=package_name,
        version_code=version_code,
    )
    return [variant.model_dump() for variant in variants]


@mcp.tool(annotations=_WRITE_TOOL)
def create_system_apk_variant(
    package_name: str,
    version_code: int,
    variant: dict[str, Any],
) -> dict[str, Any]:
    """Create a system APK variant from an uploaded app bundle.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        version_code: Version code of the app bundle
        variant: Variant resource body (e.g. `deviceSpec` and `options`)

    Returns:
        The created system APK variant
    """
    if blocked := _read_only_block("create_system_apk_variant"):
        return blocked
    client = get_client_from_context()

    result = client.create_system_apk_variant(
        package_name=package_name,
        version_code=version_code,
        variant=variant,
    )
    return result.model_dump()


@mcp.tool(annotations=_READ_TOOL)
def download_system_apk_variant(
    package_name: str,
    version_code: int,
    variant_id: int,
    destination_path: str,
) -> dict[str, Any]:
    """Download a previously created system APK variant to a local file.

    Args:
        package_name: App package name
        version_code: Version code of the app bundle
        variant_id: ID of the system APK variant (from `list_system_apk_variants`)
        destination_path: Local path to write the APK bytes to

    Returns:
        Download result with success status and destination path
    """
    client = get_client_from_context()

    result = client.download_system_apk_variant(
        package_name=package_name,
        version_code=version_code,
        variant_id=variant_id,
        destination_path=destination_path,
    )
    return result.model_dump()


# =============================================================================
# Expansion Files Tools
# =============================================================================


@mcp.tool(annotations=_READ_TOOL)
def get_expansion_file(
    package_name: str,
    version_code: int,
    expansion_file_type: str = "main",
) -> dict[str, Any]:
    """Get APK expansion file information.

    Expansion files are used for large apps (especially games) that exceed
    the 100MB APK size limit.

    Args:
        package_name: App package name
        version_code: APK version code
        expansion_file_type: Type of expansion file (main or patch)

    Returns:
        Expansion file information including size and references
    """
    client = get_client_from_context()

    expansion_file = client.get_expansion_file(package_name, version_code, expansion_file_type)
    return expansion_file.model_dump()


# =============================================================================
# Edit Upload Tools (APKs, bundles, deobfuscation & expansion files)
# =============================================================================


@mcp.tool(annotations=_READ_TOOL)
def list_apks(package_name: str) -> list[dict[str, Any]]:
    """List the APKs currently uploaded for an app.

    Args:
        package_name: App package name

    Returns:
        List of APKs, each with its version code and binary sha1/sha256 hashes
    """
    client = get_client_from_context()

    apks = client.list_apks(package_name)
    return [apk.model_dump() for apk in apks]


@mcp.tool(annotations=_READ_TOOL)
def list_bundles(package_name: str) -> list[dict[str, Any]]:
    """List the Android App Bundles currently uploaded for an app.

    Args:
        package_name: App package name

    Returns:
        List of app bundles, each with its version code and sha1/sha256 hashes
    """
    client = get_client_from_context()

    bundles = client.list_bundles(package_name)
    return [bundle.model_dump() for bundle in bundles]


@mcp.tool(annotations=_WRITE_TOOL)
def upload_apk(package_name: str, apk_path: str, commit: bool = True) -> dict[str, Any]:
    """Upload an APK to a new edit, committing it unless commit=False.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        apk_path: Local path to the APK file
        commit: Commit the edit on success (default). Pass False to have Play
            validate the APK and then discard the edit, leaving no draft on the
            Console and no version code consumed

    Returns:
        The uploaded APK with its version code, binary sha1/sha256 hashes, and
        whether the edit was committed
    """
    if blocked := _read_only_block("upload_apk"):
        return blocked
    client = get_client_from_context()

    apk = client.upload_apk(package_name=package_name, apk_path=apk_path, commit=commit)
    return _upload_result(apk.model_dump(), commit=commit)


@mcp.tool(annotations=_WRITE_TOOL)
def upload_bundle(
    package_name: str,
    bundle_path: str,
    commit: bool = True,
    device_tier_config_id: str = "",
) -> dict[str, Any]:
    """Upload an Android App Bundle (.aab) to a new edit, committing it unless commit=False.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        bundle_path: Local path to the app bundle (.aab) file
        commit: Commit the edit on success (default). Pass False to have Play
            validate the bundle and then discard the edit, leaving no draft on
            the Console and no version code consumed — use this to tell a
            rejected artifact apart from a failing Play backend
        device_tier_config_id: Device tier config to build the APKs with: an ID from
            list_device_tier_configs, or "LATEST"

    Returns:
        The uploaded app bundle with its version code, sha1/sha256 hashes, and
        whether the edit was committed
    """
    if blocked := _read_only_block("upload_bundle"):
        return blocked
    client = get_client_from_context()

    bundle = client.upload_bundle(
        package_name=package_name,
        bundle_path=bundle_path,
        commit=commit,
        device_tier_config_id=device_tier_config_id,
    )
    return _upload_result(bundle.model_dump(), commit=commit)


@mcp.tool(annotations=_WRITE_TOOL)
def upload_deobfuscation_file(
    package_name: str,
    version_code: int,
    file_path: str,
    deobfuscation_file_type: str = "proguard",
) -> dict[str, Any]:
    """Upload a deobfuscation (ProGuard mapping or native symbols) file.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        version_code: APK version code the file applies to
        file_path: Local path to the deobfuscation file
        deobfuscation_file_type: Type of file - one of: proguard, nativeCode

    Returns:
        The uploaded deobfuscation file configuration with its symbol type
    """
    if blocked := _read_only_block("upload_deobfuscation_file"):
        return blocked
    client = get_client_from_context()

    deobfuscation_file = client.upload_deobfuscation_file(
        package_name=package_name,
        version_code=version_code,
        file_path=file_path,
        deobfuscation_file_type=deobfuscation_file_type,
    )
    return deobfuscation_file.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def upload_expansion_file(
    package_name: str,
    version_code: int,
    file_path: str,
    expansion_file_type: str = "main",
) -> dict[str, Any]:
    """Upload an APK expansion file (OBB) to a new edit and commit it.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        version_code: APK version code the file applies to
        file_path: Local path to the expansion file
        expansion_file_type: Type of expansion file - one of: main, patch

    Returns:
        The uploaded expansion file information including size and references
    """
    if blocked := _read_only_block("upload_expansion_file"):
        return blocked
    client = get_client_from_context()

    expansion_file = client.upload_expansion_file(
        package_name=package_name,
        version_code=version_code,
        file_path=file_path,
        expansion_file_type=expansion_file_type,
    )
    return expansion_file.model_dump()


# =============================================================================
# Store Listing Image Tools
# =============================================================================


@mcp.tool(annotations=_READ_TOOL)
def list_images(package_name: str, language: str, image_type: str) -> list[dict[str, Any]]:
    """List the store-listing images for a language and image type.

    Args:
        package_name: App package name
        language: Language localization code (BCP-47 tag, e.g. en-US)
        image_type: Image type - one of: phoneScreenshots, sevenInchScreenshots,
            tenInchScreenshots, tvScreenshots, wearScreenshots, icon, featureGraphic,
            tvBanner

    Returns:
        List of images, each with its ID, serving URL and sha1/sha256 hashes
    """
    client = get_client_from_context()

    images = client.list_images(package_name, language, image_type)
    return [image.model_dump() for image in images]


@mcp.tool(annotations=_WRITE_TOOL)
def upload_image(
    package_name: str,
    language: str,
    image_type: str,
    image_path: str,
    ai_generated: bool | None = None,
) -> dict[str, Any]:
    """Upload a store-listing image (PNG or JPEG) to a new edit and commit it.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        language: Language localization code (BCP-47 tag, e.g. en-US)
        image_type: Image type - one of: phoneScreenshots, sevenInchScreenshots,
            tenInchScreenshots, tvScreenshots, wearScreenshots, icon, featureGraphic,
            tvBanner
        image_path: Local path to the image file (PNG or JPEG)
        ai_generated: The developer's declaration whether AI made the image. Leave it out
            unless the user said so

    Returns:
        The uploaded image with its ID, serving URL and sha1/sha256 hashes
    """
    if blocked := _read_only_block("upload_image"):
        return blocked
    client = get_client_from_context()

    image = client.upload_image(
        package_name=package_name,
        language=language,
        image_type=image_type,
        image_path=image_path,
        ai_generated=ai_generated,
    )
    return image.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def delete_image(
    package_name: str, language: str, image_type: str, image_id: str
) -> dict[str, Any]:
    """Delete a single store-listing image by ID and commit the edit.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        language: Language localization code (BCP-47 tag, e.g. en-US)
        image_type: Image type - one of: phoneScreenshots, sevenInchScreenshots,
            tenInchScreenshots, tvScreenshots, wearScreenshots, icon, featureGraphic,
            tvBanner
        image_id: Unique identifier of the image to delete

    Returns:
        Delete result with success status and deleted count
    """
    if blocked := _read_only_block("delete_image"):
        return blocked
    client = get_client_from_context()

    result = client.delete_image(
        package_name=package_name,
        language=language,
        image_type=image_type,
        image_id=image_id,
    )
    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def delete_all_images(package_name: str, language: str, image_type: str) -> dict[str, Any]:
    """Delete all store-listing images for a language and image type; commit the edit.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        language: Language localization code (BCP-47 tag, e.g. en-US)
        image_type: Image type to clear all images for - one of: phoneScreenshots,
            sevenInchScreenshots, tenInchScreenshots, tvScreenshots, wearScreenshots,
            icon, featureGraphic, tvBanner

    Returns:
        Delete result with success status and the number of images deleted
    """
    if blocked := _read_only_block("delete_all_images"):
        return blocked
    client = get_client_from_context()

    result = client.delete_all_images(
        package_name=package_name,
        language=language,
        image_type=image_type,
    )
    return result.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def create_track(package_name: str, track: str, form_factor: str = "DEFAULT") -> dict[str, Any]:
    """Create a closed testing track and commit. Google supports no other type here.

    Args:
        package_name: App package name
        track: Name of the new track. Wear and Automotive tracks need the prefix
            "wear:" or "automotive:"
        form_factor: DEFAULT, WEAR or AUTOMOTIVE
    """
    if blocked := _read_only_block("create_track"):
        return blocked

    def _create() -> dict[str, Any]:
        client = get_client_from_context()
        created = client.create_track(package_name, track, form_factor.upper())
        return {
            "success": True,
            "package_name": package_name,
            "track": created.get("track", track),
        }

    return _report_errors(_create)


@mcp.tool(annotations=_WRITE_TOOL)
def update_release_notes(
    package_name: str, track: str, version_code: int, release_notes: dict[str, str]
) -> dict[str, Any]:
    """Change the "What's new" text of a release that is already on a track; commit.

    Only the given languages change. Status, rollout and other releases stay.

    Args:
        package_name: App package name
        track: Track of the release (e.g. production)
        version_code: A version code of the release
        release_notes: Text by language, e.g. {"en-US": "Bug fixes"}; at most
            500 characters each

    Returns:
        All release notes of the release after the change
    """
    if blocked := _read_only_block("update_release_notes"):
        return blocked

    def _update() -> dict[str, Any]:
        client = get_client_from_context()
        notes = client.update_release_notes(package_name, track, version_code, release_notes)
        return {
            "success": True,
            "package_name": package_name,
            "track": track,
            "version_code": version_code,
            "release_notes": notes,
        }

    return _report_errors(_update)


@mcp.tool(annotations=_WRITE_TOOL)
def set_expansion_file_reference(
    package_name: str,
    version_code: int,
    references_version: int,
    expansion_file_type: str = "main",
) -> dict[str, Any]:
    """Make an APK reuse the expansion file (OBB) of another APK; commit.

    Args:
        package_name: App package name
        version_code: APK to change
        references_version: APK whose expansion file it should use
        expansion_file_type: main or patch
    """
    if blocked := _read_only_block("set_expansion_file_reference"):
        return blocked

    def _set() -> dict[str, Any]:
        client = get_client_from_context()
        expansion_file = client.set_expansion_file_reference(
            package_name, version_code, references_version, expansion_file_type
        )
        return {"success": True, "package_name": package_name, "expansion_file": expansion_file}

    return _report_errors(_set)


@mcp.tool(annotations=_WRITE_TOOL)
def add_externally_hosted_apk(package_name: str, apk: dict[str, Any]) -> dict[str, Any]:
    """Register an APK hosted outside Google Play; commit.

    Only for organizations on managed Google Play whose app is restricted to the
    organization. Google refuses it for any other app.

    Args:
        package_name: App package name
        apk: ExternallyHostedApk resource with API field names: versionCode,
            versionName, externallyHostedUrl (https), fileSize, fileSha1Base64,
            fileSha256Base64, certificateBase64s, iconBase64, applicationLabel,
            minimumSdk, usesPermissions, ...
    """
    if blocked := _read_only_block("add_externally_hosted_apk"):
        return blocked

    def _add() -> dict[str, Any]:
        client = get_client_from_context()
        added = client.add_externally_hosted_apk(package_name, apk).get("externallyHostedApk", {})
        return {
            "success": True,
            "package_name": package_name,
            "version_code": added.get("versionCode", apk.get("versionCode")),
        }

    return _report_errors(_add)


@mcp.tool(annotations=_WRITE_TOOL)
def batch_update_in_app_products(
    package_name: str,
    products: list[dict[str, Any]],
    allow_missing: bool = False,
    auto_convert_missing_prices: bool = False,
) -> dict[str, Any]:
    """Update up to 100 managed in-app products in one request (legacy catalog).

    Each product replaces the stored one: whatever it lacks, such as a regional
    price or a translation, is lost. So start from the complete products of
    play_api_get(method="inappproducts.list"), not from list_in_app_products, which
    shortens them and uses other field names. For subscriptions use batch_update_subscriptions.

    Args:
        package_name: App package name
        products: InAppProduct resources with API field names; each needs its sku
        allow_missing: Create products that do not exist
        auto_convert_missing_prices: Fill missing regional prices from the
            default price
    """
    if blocked := _read_only_block("batch_update_in_app_products"):
        return blocked

    def _update() -> dict[str, Any]:
        client = get_client_from_context()
        updated = client.batch_update_in_app_products(
            package_name, products, allow_missing, auto_convert_missing_prices
        )
        return {
            "success": True,
            "package_name": package_name,
            "skus": [product.get("sku") for product in updated],
        }

    return _report_errors(_update)


@mcp.tool(annotations=_WRITE_TOOL)
def acknowledge_subscription_purchase(
    package_name: str,
    subscription_id: str,
    purchase_token: str,
    developer_payload: str | None = None,
    obfuscated_account_id: str | None = None,
    obfuscated_profile_id: str | None = None,
) -> dict[str, Any]:
    """Acknowledge a subscription purchase.

    Google refunds purchases that stay unacknowledged for three days. Acknowledge
    only after the user has been given access.

    Args:
        package_name: App package name
        subscription_id: Product ID of the purchased subscription
        purchase_token: Purchase token from the app
        developer_payload: Text to attach to the purchase
        obfuscated_account_id: Your app's account ID of the buyer in obfuscated form, never
            an email address or other personal data. For purchases made outside the app
        obfuscated_profile_id: The same for a profile within the account
    """
    if blocked := _read_only_block("acknowledge_subscription_purchase"):
        return blocked

    def _acknowledge() -> dict[str, Any]:
        client = get_client_from_context()
        client.acknowledge_subscription_purchase(
            package_name,
            subscription_id,
            purchase_token,
            developer_payload,
            obfuscated_account_id,
            obfuscated_profile_id,
        )
        return {"success": True, "package_name": package_name, "subscription_id": subscription_id}

    return _report_errors(_acknowledge)


_REFUND_PREFERENCES = ("APPROVE", "DECLINE", "NEUTRAL")


@mcp.tool(annotations=_WRITE_TOOL)
def review_refund(
    package_name: str,
    order_id: str,
    pending_refund_token: str,
    refund_preference: str,
    sample_content_provided: bool,
    consumption_percentage: float | None = None,
    usage_events: list[dict[str, Any]] | None = None,
    confirm_token: str | None = None,
) -> dict[str, Any]:
    """Tell Google whether a pending refund should be granted. Two calls are needed.

    This answers a refund review notification; it does not refund by itself
    (refund_order does). The first call changes nothing and returns a preview
    with a confirm_token. Call again with the token only if the user agrees.

    Every value must be true: never estimate usage or invent events.

    Args:
        package_name: App package name
        order_id: Order ID (GPA....)
        pending_refund_token: Token from the pending refund review notification
        refund_preference: APPROVE, DECLINE or NEUTRAL
        sample_content_provided: Whether the buyer had a free sample, a trial or
            information about the functionality before the purchase
        consumption_percentage: How much of the purchase was used, 0 to 100
        usage_events: ConsumptionUsageEvent resources with API field names, at
            most 1000. They are data about a customer: send only what is needed
        confirm_token: Token from the first call, valid once for 10 minutes
    """
    if blocked := _read_only_block("review_refund"):
        return blocked

    def _review() -> dict[str, Any]:
        _validate_package_name(package_name)
        _require_text(order_id=order_id, pending_refund_token=pending_refund_token)
        preference = refund_preference.upper()
        if preference not in _REFUND_PREFERENCES:
            return {"error": f"refund_preference must be one of: {', '.join(_REFUND_PREFERENCES)}"}
        review: dict[str, Any] = {
            "pendingRefundToken": pending_refund_token,
            "refundPreference": preference,
            "sampleContentProvided": sample_content_provided,
        }
        if consumption_percentage is not None:
            if not 0 <= consumption_percentage <= 100:
                return {"error": "consumption_percentage must be between 0 and 100"}
            review["consumptionPercentageMilliunits"] = round(consumption_percentage * 1000)
        if usage_events:
            if len(usage_events) > 1000:
                return {"error": "usage_events can have at most 1000 items"}
            review["consumptionUsageEvents"] = usage_events
        client = get_client_from_context()

        def _preview() -> dict[str, Any]:
            return {
                "package_name": package_name,
                "order": client.get_order(package_name, order_id).model_dump(
                    mode="json", exclude={"purchase_token"}
                ),
                "refund_preference": preference,
                "sample_content_provided": sample_content_provided,
                "consumption_percentage": consumption_percentage,
                "usage_event_count": len(usage_events or []),
            }

        subject = {"package_name": package_name, "order_id": order_id, "review": review}
        pending = _confirm("review_refund", subject, confirm_token, _preview)
        if pending is not None:
            return pending
        client.review_refund(package_name, order_id, review)
        return {
            "success": True,
            "package_name": package_name,
            "order_id": order_id,
            "refund_preference": preference,
        }

    return _report_errors(_review)


# =============================================================================
# Validation Tools
# =============================================================================


@mcp.tool(annotations=_READ_TOOL)
def validate_package_name(package_name: str) -> dict[str, Any]:
    """Validate package name format before using it in other operations.

    Args:
        package_name: Package name to validate (e.g., com.example.myapp)

    Returns:
        Validation result with any errors found
    """
    client = get_client_from_context()

    errors = client.validate_package_name(package_name)
    return {
        "valid": len(errors) == 0,
        "errors": [error.model_dump() for error in errors],
        "package_name": package_name,
    }


@mcp.tool(annotations=_READ_TOOL)
def validate_track(track: str) -> dict[str, Any]:
    """Validate track name before using it in deployment operations.

    Args:
        track: Track name to validate (internal, alpha, beta, production)

    Returns:
        Validation result with any errors found
    """
    client = get_client_from_context()

    errors = client.validate_track(track)
    return {
        "valid": len(errors) == 0,
        "errors": [error.model_dump() for error in errors],
        "track": track,
    }


@mcp.tool(annotations=_READ_TOOL)
def validate_listing_text(
    title: str | None = None,
    short_description: str | None = None,
    full_description: str | None = None,
) -> dict[str, Any]:
    """Validate store listing text lengths before updating.

    Args:
        title: App title (max 50 characters here; Play Console's own limit is
            30, see check_aso_metadata)
        short_description: Short description (max 80 characters)
        full_description: Full description (max 4000 characters)

    Returns:
        Validation result with any errors found
    """
    client = get_client_from_context()

    errors = client.validate_listing_text(title, short_description, full_description)
    return {
        "valid": len(errors) == 0,
        "errors": [error.model_dump() for error in errors],
    }


@mcp.tool(annotations=_READ_TOOL)
def check_aso_metadata(
    title: str | None = None,
    short_description: str | None = None,
    full_description: str | None = None,
) -> dict[str, Any]:
    """Check listing text against Google's published limits and style rules.

    Limits: title 30, short description 80, full description 4000 characters.
    Also warns about emoji, line breaks and repeated punctuation in the short
    description. Makes no API call; only the fields you pass are checked.

    Args:
        title: App name
        short_description: Short description
        full_description: Full description

    Returns:
        valid, errors, warnings and the length, limit and remaining
        characters of each field, with the Google help pages used
    """
    return aso.check_metadata(title, short_description, full_description)


@mcp.tool(annotations=_READ_TOOL)
def list_locale_coverage(
    package_name: str, target_locales: list[str] | None = None
) -> dict[str, Any]:
    """Show which locales have a Store listing and which are missing.

    Reads the listings through a temporary edit that is deleted, never
    committed.

    Args:
        package_name: App package name
        target_locales: Locales you want to cover (e.g. ["en-US", "vi"]); adds
            "missing" and "extra" to the result

    Returns:
        present locales, count, and incomplete ones with their empty fields
    """
    client = get_client_from_context()
    listings = [listing.model_dump() for listing in client.list_all_listings(package_name)]
    return {"package_name": package_name, **aso.locale_coverage(listings, target_locales)}


@mcp.tool(annotations=_READ_TOOL)
def list_store_image_specs() -> dict[str, Any]:
    """List the size, format and count requirements of Store listing images.

    Keys are the image_type values of upload_image and list_images. Makes no
    API call; the numbers come from Google's help page, cited in the result.
    """
    return aso.image_specs()


# =============================================================================
# Batch Operations Tools
# =============================================================================


@mcp.tool(annotations=_WRITE_TOOL)
def batch_deploy(
    package_name: str,
    file_path: str,
    tracks: list[str],
    release_notes: str | None = None,
    rollout_percentages: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Deploy an app to multiple tracks in a single operation.

    This is useful for deploying to internal and alpha tracks simultaneously,
    or for promoting to multiple testing tracks at once.

    Args:
        package_name: App package name
        file_path: Absolute path to APK or AAB file
        tracks: List of tracks to deploy to (e.g., ["internal", "alpha"])
        release_notes: Optional release notes for all tracks
        rollout_percentages: Optional dict mapping track names to rollout percentages

    Returns:
        Batch deployment result with individual results for each track
    """
    if blocked := _read_only_block("batch_deploy"):
        return blocked
    if err := _validate_deploy_file(file_path):
        return {"error": err}

    if rollout_percentages:
        for track_name, pct in rollout_percentages.items():
            if not (0.0 < pct <= 100.0):
                return {
                    "error": f"rollout_percentage for track '{track_name}' must be greater than 0.0 and at most 100.0"
                }

    client = get_client_from_context()

    result = client.batch_deploy(
        package_name=package_name,
        file_path=file_path,
        tracks=tracks,
        release_notes=release_notes,
        rollout_percentages=rollout_percentages,
    )
    return result.model_dump()


# =============================================================================
# Internal App Sharing Tools
# =============================================================================


@mcp.tool(annotations=_WRITE_TOOL)
def upload_internal_app_sharing_apk(
    package_name: str,
    apk_path: str,
) -> dict[str, Any]:
    """Upload an APK to internal app sharing.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        apk_path: Local path to the APK file

    Returns:
        The uploaded artifact with download URL, certificate fingerprint, and sha256
    """
    if blocked := _read_only_block("upload_internal_app_sharing_apk"):
        return blocked
    client = get_client_from_context()

    artifact = client.upload_internal_app_sharing_apk(
        package_name=package_name,
        apk_path=apk_path,
    )
    return artifact.model_dump()


@mcp.tool(annotations=_WRITE_TOOL)
def upload_internal_app_sharing_bundle(
    package_name: str,
    bundle_path: str,
) -> dict[str, Any]:
    """Upload an app bundle (.aab) to internal app sharing.

    Disabled in read-only mode.

    Args:
        package_name: App package name
        bundle_path: Local path to the app bundle (.aab) file

    Returns:
        The uploaded artifact with download URL, certificate fingerprint, and sha256
    """
    if blocked := _read_only_block("upload_internal_app_sharing_bundle"):
        return blocked
    client = get_client_from_context()

    artifact = client.upload_internal_app_sharing_bundle(
        package_name=package_name,
        bundle_path=bundle_path,
    )
    return artifact.model_dump()


# =============================================================================
# BigQuery tools (raw Firebase export: Analytics events, Crashlytics, Sessions,
# Performance Monitoring — whatever datasets are linked in the GCP project)
# =============================================================================


@mcp.tool(annotations=_READ_TOOL)
def bigquery_list_datasets(project_id: str) -> dict[str, Any]:
    """List BigQuery datasets visible to the configured service account in a GCP project.

    Args:
        project_id: GCP project id (e.g. the Firebase project's project id)
    """
    client = get_bigquery_client_from_context()
    raw = client.list_datasets(project_id)
    return {
        "projectId": project_id,
        "datasets": [d["datasetReference"]["datasetId"] for d in raw.get("datasets", [])],
    }


@mcp.tool(annotations=_READ_TOOL)
def bigquery_list_tables(project_id: str, dataset_id: str, max_results: int = 50) -> dict[str, Any]:
    """List tables in a BigQuery dataset (e.g. Firebase Analytics' daily events_YYYYMMDD tables).

    Args:
        project_id: GCP project id
        dataset_id: Dataset id (e.g. "analytics_<property_id>", "firebase_crashlytics")
        max_results: Max tables to return (default 50)
    """
    client = get_bigquery_client_from_context()
    raw = client.list_tables(project_id, dataset_id, max_results)
    return {
        "projectId": project_id,
        "datasetId": dataset_id,
        "totalItems": raw.get("totalItems", 0),
        "tables": [t["tableReference"]["tableId"] for t in raw.get("tables", [])],
    }


@mcp.tool(annotations=_READ_TOOL)
def bigquery_get_table_schema(project_id: str, dataset_id: str, table_id: str) -> dict[str, Any]:
    """Get a BigQuery table's schema (field names/types) plus row/byte counts.

    Args:
        project_id: GCP project id
        dataset_id: Dataset id
        table_id: Table id
    """
    client = get_bigquery_client_from_context()
    return client.get_table_schema(project_id, dataset_id, table_id)


@mcp.tool(annotations=_READ_TOOL)
def bigquery_execute_query(
    project_id: str,
    query: str,
    max_results: int = 100,
    max_bytes_billed: int = 1_000_000_000,
) -> dict[str, Any]:
    """Run a read-only standard-SQL query against BigQuery.

    The service account only has the bigquery.readonly scope (no
    INSERT/UPDATE/DELETE/DDL). max_bytes_billed is an extra cost guardrail —
    a query that would scan more bytes than this fails instead of running
    (default 1 GB).

    Args:
        project_id: GCP project id
        query: Standard SQL query, e.g.
            "SELECT event_name, COUNT(*) n FROM `proj.analytics_123.events_*`
             WHERE _TABLE_SUFFIX BETWEEN '20260701' AND '20260707'
             GROUP BY event_name ORDER BY n DESC"
        max_results: Max rows to return (default 100)
        max_bytes_billed: Cost guardrail in bytes (default 1 GB)
    """
    if error := _bigquery_bytes_error(max_bytes_billed):
        return error
    client = get_bigquery_client_from_context()
    raw = client.execute_query(project_id, query, max_results, max_bytes_billed)
    fields = [f["name"] for f in raw.get("schema", {}).get("fields", [])]
    rows = [
        {fields[i]: cell.get("v") for i, cell in enumerate(row.get("f", []))}
        for row in raw.get("rows", [])
    ]
    return {
        "totalRows": raw.get("totalRows"),
        "totalBytesProcessed": raw.get("totalBytesProcessed"),
        "totalBytesBilled": raw.get("totalBytesBilled"),
        "jobComplete": raw.get("jobComplete"),
        "rows": rows,
    }


@mcp.tool(annotations=_WRITE_TOOL)
def bigquery_delete_rows(
    project_id: str,
    dataset_id: str,
    table_ids: list[str],
    where: str,
    max_bytes_billed: int = 1_000_000_000,
    confirm_token: str | None = None,
) -> dict[str, Any]:
    """Delete the rows of BigQuery tables that match a condition. Two calls are needed.

    The first call changes nothing: it returns the statements, how many rows of each
    table match, and a confirm_token. Show them to the user, and call again with the
    token only if the user agrees. Find the tables with bigquery_execute_query first:
    a deletion cannot use a wildcard such as events_*. Rows that are still being
    streamed in (events_intraday_*) cannot be deleted.

    Each table is a statement of its own; after a failure the rest is not tried.
    BigQuery can restore deleted rows for 2 to 7 days (time travel, 7 by default)
    and Google keeps them 7 more days, so a leaked secret must still be revoked.

    Args:
        project_id: GCP project id
        dataset_id: Dataset, e.g. "analytics_123"
        table_ids: 1-50 tables, e.g. ["events_20260701", "events_20260702"]
        where: Condition in standard SQL without the word WHERE, e.g.
            "event_name = 'x' AND app_info.version = '1.0'"
        max_bytes_billed: Cost guardrail in bytes for each step: the count, and all
            deletions together (default 1 GB)
        confirm_token: Token from the first call, valid once for 10 minutes
    """
    if blocked := _read_only_block("bigquery_delete_rows"):
        return blocked
    if error := _bigquery_bytes_error(max_bytes_billed):
        return error

    def _delete() -> dict[str, Any]:
        client = get_bigquery_client_from_context()
        plan = client.plan_deletion(project_id, dataset_id, table_ids, where, max_bytes_billed)
        if not plan["matching_rows"]:
            return {"error": "No row matches, so there is nothing to delete", "plan": plan}
        pending = _confirm("bigquery_delete_rows", plan, confirm_token, lambda: plan)
        if pending is not None:
            return pending
        return client.run_deletion(project_id, plan, max_bytes_billed)

    return _report_errors(_delete)


# =============================================================================
# Firebase Remote Config
# =============================================================================


@mcp.tool(annotations=_READ_TOOL)
def get_remote_config(
    project_id: str, keys: list[str] | None = None, version: int | None = None
) -> dict[str, Any]:
    """Read the Firebase Remote Config that apps fetch: parameters and conditions.

    Args:
        project_id: Firebase project id
        keys: Only these parameters (default: all)
        version: An older version (`list_remote_config_versions`; default: the published one)

    Returns:
        parameters by key with defaultValue, conditionalValues and valueType;
        missing_keys; conditions in order of priority; version
    """

    def _get() -> dict[str, Any]:
        template = get_remote_config_client_from_context().get(project_id, version).content
        found = remote_config_client.parameters(template)
        wanted = list(found) if keys is None else keys
        return {
            "parameters": clean_json({key: found[key] for key in wanted if key in found}),
            "missing_keys": [key for key in wanted if key not in found],
            "conditions": clean_json(template.get("conditions", [])),
            "version": clean_json(template.get("version", {})),
        }

    return _report_errors(_get)


@mcp.tool(annotations=_READ_TOOL)
def list_remote_config_versions(project_id: str, max_results: int = 10) -> dict[str, Any]:
    """List who published the Firebase Remote Config, when and why, newest first.

    Args:
        project_id: Firebase project id
        max_results: 1-300 (default 10); `truncated` says if there are more
    """
    return _report_errors(
        lambda: get_remote_config_client_from_context().list_versions(project_id, max_results)
    )


@mcp.tool(annotations=_WRITE_TOOL)
def update_remote_config(
    project_id: str,
    changes: list[remote_config_client.ParameterChange],
    description: str | None = None,
    confirm_token: str | None = None,
) -> dict[str, Any]:
    """Change Firebase Remote Config values and publish them. Two calls are needed.

    The first call publishes nothing: Google checks the new config, and the result
    has the old and new values and a confirm_token. Show them to the user, and call
    again with the token only if the user agrees. Apps of all users get the values
    with their next fetch. Everything that is not named stays as it is. If somebody
    publishes in between, nothing is changed. `rollback_remote_config` undoes it.

    Args:
        project_id: Firebase project id
        changes: The parameters and their new values. An unknown key creates a
            parameter; the preview then has `new_parameter: true`.
        description: Why, for the version history
        confirm_token: Token from the first call, valid once for 10 minutes
    """
    if blocked := _read_only_block("update_remote_config"):
        return blocked

    def _update() -> dict[str, Any]:
        client = get_remote_config_client_from_context()
        current = client.get(project_id)
        content, summary = remote_config_client.changed_template(current.content, changes)
        template = remote_config_client.Template(current.etag, content)
        if confirm_token is None:
            client.publish(project_id, template, description, validate_only=True)
        preview = {"project_id": project_id, "changes": clean_json(summary)}
        pending = _confirm(
            "update_remote_config",
            {"etag": current.etag, "content": content, "description": description, **preview},
            confirm_token,
            lambda: preview,
        )
        if pending is not None:
            return pending
        version = client.publish(project_id, template, description)
        return {"success": True, **preview, "version": version}

    return _report_errors(_update)


@mcp.tool(annotations=_WRITE_TOOL)
def rollback_remote_config(
    project_id: str, version: int, confirm_token: str | None = None
) -> dict[str, Any]:
    """Publish an older version of the Firebase Remote Config again. Two calls are needed.

    The first call changes nothing: it returns every value that would change and a
    confirm_token. This undoes all changes since that version, not only the last one.
    Call again with the token only if the user agrees.

    Args:
        project_id: Firebase project id
        version: Version number from `list_remote_config_versions`
        confirm_token: Token from the first call, valid once for 10 minutes
    """
    if blocked := _read_only_block("rollback_remote_config"):
        return blocked

    def _rollback() -> dict[str, Any]:
        client = get_remote_config_client_from_context()
        current = client.get(project_id)
        target = client.get(project_id, version).content
        changes = remote_config_client.differences(current.content, target)
        if not changes["parameters"] and not changes["conditions_change"]:
            return {"error": f"Version {version} has the same content. Nothing was changed."}
        preview = {"project_id": project_id, "version": version, **clean_json(changes)}
        pending = _confirm(
            "rollback_remote_config",
            {"etag": current.etag, **preview},
            confirm_token,
            lambda: preview,
        )
        if pending is not None:
            return pending
        return {"success": True, "version": client.rollback(project_id, version)}

    return _report_errors(_rollback)


# =============================================================================
# Play Integrity API
# =============================================================================


@mcp.tool(annotations=_READ_TOOL)
def decode_integrity_token(package_name: str, integrity_token: str) -> dict[str, Any]:
    """Decode a Play Integrity token from the app on Google's server, and show the verdicts.

    Changes nothing. The Cloud project of the server's service account must be the one
    linked to the app in Play Console (Test and release > App integrity), with the
    Play Integrity API enabled. The token itself is not returned or logged.

    Args:
        package_name: App package name the token was requested for
        integrity_token: The token the app received from the Play Integrity API

    Returns:
        requestDetails (nonce or request hash, time), appIntegrity (recognized app?),
        deviceIntegrity (verdicts, recall bits), accountDetails (licensed?),
        environmentDetails, testingDetails
    """
    return _report_errors(
        lambda: {
            "payload": get_integrity_client_from_context().decode(package_name, integrity_token)
        }
    )


@mcp.tool(annotations=_READ_TOOL)
def decode_pc_integrity_token(package_name: str, integrity_token: str) -> dict[str, Any]:
    """Decode a Play Integrity token from Google Play Games for PC. Changes nothing.

    Args:
        package_name: App package name the token was requested for
        integrity_token: The token the game received on PC
    """
    return _report_errors(
        lambda: {
            "payload": get_integrity_client_from_context().decode(
                package_name, integrity_token, pc=True
            )
        }
    )


@mcp.tool(annotations=_WRITE_TOOL)
def write_device_recall(
    package_name: str,
    integrity_token: str,
    bit_first: bool,
    bit_second: bool,
    bit_third: bool,
    confirm_token: str | None = None,
) -> dict[str, Any]:
    """Store the three device recall bits for the device a Play Integrity token came from.

    The bits stay with that device for this app, also after a reinstall or a reset,
    until they are written again; the app reads them in later verdicts. What each bit
    means is up to the app (for example "used a free trial"). Google offers this method
    only to Play partners in its early access program; others get a refusal. Two calls
    are needed:
    the first changes nothing and returns a confirm_token; call again with it only if
    the user agrees.

    Args:
        package_name: App package name
        integrity_token: A recent token from that device (Play Integrity API)
        bit_first: New value of the first bit
        bit_second: New value of the second bit
        bit_third: New value of the third bit
        confirm_token: Token from the first call, valid once for 10 minutes
    """
    if blocked := _read_only_block("write_device_recall"):
        return blocked

    def _write() -> dict[str, Any]:
        bits = (bit_first, bit_second, bit_third)
        integrity_client.check_request(package_name, integrity_token)  # before the preview
        preview = {"package_name": package_name, "new_values": list(bits)}
        pending = _confirm(
            "write_device_recall",
            {**preview, "integrity_token": integrity_token},
            confirm_token,
            lambda: preview,
        )
        if pending is not None:
            return pending
        get_integrity_client_from_context().write_recall(package_name, integrity_token, bits)
        return {"success": True, **preview}

    return _report_errors(_write)


# =============================================================================
# Play Games Services: achievements and leaderboards (configuration)
# =============================================================================


@mcp.tool(annotations=_READ_TOOL)
def list_game_achievements(application_id: str, max_results: int = 200) -> dict[str, Any]:
    """List the achievements of a Play Games Services project, draft and published.

    Args:
        application_id: Play Games Services project ID (a number, not the package name)
        max_results: 1-10000 (default 200); `truncated` says if there are more
    """
    return _report_errors(
        lambda: get_games_client_from_context().list("achievement", application_id, max_results)
    )


@mcp.tool(annotations=_READ_TOOL)
def get_game_achievement(achievement_id: str) -> dict[str, Any]:
    """Read one achievement: type, state, points, names and descriptions per language.

    Args:
        achievement_id: From list_game_achievements
    """
    return _report_errors(
        lambda: clean_json(get_games_client_from_context().get("achievement", achievement_id))
    )


@mcp.tool(annotations=_WRITE_TOOL)
def create_game_achievement(
    application_id: str,
    name: dict[str, str],
    description: dict[str, str],
    achievement_type: Literal["STANDARD", "INCREMENTAL"] = "STANDARD",
    initial_state: Literal["REVEALED", "HIDDEN"] = "REVEALED",
    point_value: int = 5,
    steps_to_unlock: int | None = None,
) -> dict[str, Any]:
    """Create an achievement as a draft. Players see it after the game's changes are
    published in Play Console.

    Args:
        application_id: Play Games Services project ID (a number, not the package name)
        name: Name per language, e.g. {"en-US": "First win", "vi": "Thắng trận đầu"}
        description: Description per language, same languages as name
        achievement_type: STANDARD, or INCREMENTAL (needs steps_to_unlock)
        initial_state: REVEALED or HIDDEN
        point_value: Multiple of 5, 0-1000 (the game has 1000 points in all)
        steps_to_unlock: Only for INCREMENTAL, at least 2
    """
    if blocked := _read_only_block("create_game_achievement"):
        return blocked

    def _create() -> dict[str, Any]:
        body = games_client.achievement_body(
            name=name,
            description=description,
            achievement_type=achievement_type,
            initial_state=initial_state,
            point_value=point_value,
            steps_to_unlock=steps_to_unlock,
        )
        created = get_games_client_from_context().insert("achievement", application_id, body)
        return {"success": True, "achievement": created}

    return _report_errors(_create)


@mcp.tool(annotations=_WRITE_TOOL)
def update_game_achievement(
    achievement_id: str,
    name: dict[str, str] | None = None,
    description: dict[str, str] | None = None,
    initial_state: Literal["REVEALED", "HIDDEN"] | None = None,
    point_value: int | None = None,
    steps_to_unlock: int | None = None,
) -> dict[str, Any]:
    """Change the draft of an achievement. Only the given fields change.

    A given name or description replaces all its languages: include every language
    that should stay.

    Args:
        achievement_id: From list_game_achievements
        name: New name per language
        description: New description per language
        initial_state: REVEALED or HIDDEN
        point_value: Multiple of 5, 0-1000
        steps_to_unlock: Only for an INCREMENTAL achievement
    """
    if blocked := _read_only_block("update_game_achievement"):
        return blocked

    def _update() -> dict[str, Any]:
        client = get_games_client_from_context()
        current = client.get("achievement", achievement_id)
        body = games_client.changed_achievement(
            current,
            name=name,
            description=description,
            initial_state=initial_state,
            point_value=point_value,
            steps_to_unlock=steps_to_unlock,
        )
        return {"success": True, "achievement": client.update("achievement", achievement_id, body)}

    return _report_errors(_update)


@mcp.tool(annotations=_WRITE_TOOL)
def delete_game_achievement(
    achievement_id: str, confirm_token: str | None = None
) -> dict[str, Any]:
    """Delete an achievement. Two calls are needed.

    Google only deletes an achievement that was never published. The first call
    changes nothing and shows the achievement and a confirm_token; call again with it
    only if the user agrees.

    Args:
        achievement_id: From list_game_achievements
        confirm_token: Token from the first call, valid once for 10 minutes
    """
    if blocked := _read_only_block("delete_game_achievement"):
        return blocked
    return _report_errors(lambda: _delete_game_item("achievement", achievement_id, confirm_token))


def _delete_game_item(
    kind: games_client.Kind, item_id: str, confirm_token: str | None
) -> dict[str, Any]:
    client = get_games_client_from_context()
    current = clean_json(client.get(kind, item_id))
    operation = f"delete_game_{kind}"
    pending = _confirm(operation, current, confirm_token, lambda: {kind: current})
    if pending is not None:
        return pending
    client.delete(kind, item_id)
    return {"success": True, "deleted": item_id}


@mcp.tool(annotations=_READ_TOOL)
def list_game_leaderboards(application_id: str, max_results: int = 200) -> dict[str, Any]:
    """List the leaderboards of a Play Games Services project, draft and published.

    Args:
        application_id: Play Games Services project ID (a number, not the package name)
        max_results: 1-10000 (default 200); `truncated` says if there are more
    """
    return _report_errors(
        lambda: get_games_client_from_context().list("leaderboard", application_id, max_results)
    )


@mcp.tool(annotations=_READ_TOOL)
def get_game_leaderboard(leaderboard_id: str) -> dict[str, Any]:
    """Read one leaderboard: names, score order, format and limits.

    Args:
        leaderboard_id: From list_game_leaderboards
    """
    return _report_errors(
        lambda: clean_json(get_games_client_from_context().get("leaderboard", leaderboard_id))
    )


@mcp.tool(annotations=_WRITE_TOOL)
def create_game_leaderboard(
    application_id: str,
    name: dict[str, str],
    score_order: Literal["LARGER_IS_BETTER", "SMALLER_IS_BETTER"] = "LARGER_IS_BETTER",
    score_format: Literal["NUMERIC", "TIME_DURATION", "CURRENCY"] = "NUMERIC",
    decimal_places: int | None = None,
    currency_code: str | None = None,
    score_min: int | None = None,
    score_max: int | None = None,
) -> dict[str, Any]:
    """Create a leaderboard as a draft. Players see it after the game's changes are
    published in Play Console.

    Args:
        application_id: Play Games Services project ID (a number, not the package name)
        name: Name per language, e.g. {"en-US": "High scores"}
        score_order: LARGER_IS_BETTER or SMALLER_IS_BETTER
        score_format: NUMERIC, TIME_DURATION (milliseconds) or CURRENCY (micros)
        decimal_places: Only for NUMERIC, 0-9
        currency_code: Only and always for CURRENCY, e.g. "USD"
        score_min: Lowest score accepted
        score_max: Highest score accepted
    """
    if blocked := _read_only_block("create_game_leaderboard"):
        return blocked

    def _create() -> dict[str, Any]:
        body = games_client.leaderboard_body(
            name=name,
            score_order=score_order,
            format_=games_client.score_format(score_format, decimal_places, currency_code),
            score_min=score_min,
            score_max=score_max,
        )
        created = get_games_client_from_context().insert("leaderboard", application_id, body)
        return {"success": True, "leaderboard": created}

    return _report_errors(_create)


@mcp.tool(annotations=_WRITE_TOOL)
def update_game_leaderboard(
    leaderboard_id: str,
    name: dict[str, str] | None = None,
    score_order: Literal["LARGER_IS_BETTER", "SMALLER_IS_BETTER"] | None = None,
    score_format: Literal["NUMERIC", "TIME_DURATION", "CURRENCY"] | None = None,
    decimal_places: int | None = None,
    currency_code: str | None = None,
    score_min: int | None = None,
    score_max: int | None = None,
) -> dict[str, Any]:
    """Change the draft of a leaderboard. Only the given fields change.

    A given name replaces all its languages: include every language that should stay.
    decimal_places and currency_code go with score_format.

    Args:
        leaderboard_id: From list_game_leaderboards
        name: New name per language
        score_order: LARGER_IS_BETTER or SMALLER_IS_BETTER
        score_format: NUMERIC, TIME_DURATION or CURRENCY
        decimal_places: Only for NUMERIC, 0-9
        currency_code: Only and always for CURRENCY
        score_min: Lowest score accepted
        score_max: Highest score accepted
    """
    if blocked := _read_only_block("update_game_leaderboard"):
        return blocked

    def _update() -> dict[str, Any]:
        if score_format is None and (decimal_places is not None or currency_code is not None):
            return {"error": "decimal_places and currency_code need score_format"}
        client = get_games_client_from_context()
        current = client.get("leaderboard", leaderboard_id)
        body = games_client.changed_leaderboard(
            current,
            name=name,
            score_order=score_order,
            format_=None
            if score_format is None
            else games_client.score_format(score_format, decimal_places, currency_code),
            score_min=score_min,
            score_max=score_max,
        )
        return {"success": True, "leaderboard": client.update("leaderboard", leaderboard_id, body)}

    return _report_errors(_update)


@mcp.tool(annotations=_WRITE_TOOL)
def delete_game_leaderboard(
    leaderboard_id: str, confirm_token: str | None = None
) -> dict[str, Any]:
    """Delete a leaderboard. Two calls are needed.

    Google only deletes a leaderboard that was never published. The first call
    changes nothing and shows the leaderboard and a confirm_token; call again with it
    only if the user agrees.

    Args:
        leaderboard_id: From list_game_leaderboards
        confirm_token: Token from the first call, valid once for 10 minutes
    """
    if blocked := _read_only_block("delete_game_leaderboard"):
        return blocked
    return _report_errors(lambda: _delete_game_item("leaderboard", leaderboard_id, confirm_token))


# =============================================================================
# Firebase App Distribution
# =============================================================================


@mcp.tool(annotations=_READ_TOOL)
def appdist_list_releases(app_id: str, max_results: int = 25) -> dict[str, Any]:
    """List the App Distribution releases of an app, newest first.

    Args:
        app_id: Firebase app ID, like 1:1234567890:android:0a1b2c3d4e5f
        max_results: 1-1000 (default 25)

    Returns:
        releases with release_id, displayVersion, buildVersion, createTime, releaseNotes,
        tester counts, testingUri and firebaseConsoleUri
    """
    return _report_errors(
        lambda: get_app_distribution_client_from_context().list_releases(app_id, max_results)
    )


@mcp.tool(annotations=_WRITE_TOOL)
def appdist_upload_release(
    app_id: str,
    file_path: str,
    release_notes: str | None = None,
    tester_emails: list[str] | None = None,
    group_aliases: list[str] | None = None,
) -> dict[str, Any]:
    """Upload an APK or AAB to Firebase App Distribution, optionally with notes and testers.

    Testers named here get an e-mail invitation. An AAB needs the app linked to Google
    Play in Firebase. If Google is still processing the build after 5 minutes, the
    result says so: notes and testers are then not set, use appdist_update_release_notes
    and appdist_distribute_release once it is listed.

    Args:
        app_id: Firebase app ID, like 1:1234567890:android:0a1b2c3d4e5f
        file_path: Path of the .apk or .aab on the machine that runs this server
        release_notes: Text testers see
        tester_emails: Testers to invite
        group_aliases: Tester groups to give access (appdist_list_groups)
    """
    if blocked := _read_only_block("appdist_upload_release"):
        return blocked

    def _upload() -> dict[str, Any]:
        testers = app_distribution_client.emails(tester_emails, required=False)
        groups = app_distribution_client.aliases(group_aliases)
        client = get_app_distribution_client_from_context()
        result: dict[str, Any] = {"upload": client.upload(app_id, file_path)}
        wanted = [
            step
            for step, given in (
                ("release_notes", release_notes is not None),
                ("testers", bool(testers or groups)),
            )
            if given
        ]
        release = result["upload"].get("release")
        if not result["upload"]["done"] or release is None:
            # The build is with Google; the next steps wait until it is a release.
            result["not_done"] = wanted
            if result["upload"]["done"]:
                result["note"] = "Google sent no release; find it in appdist_list_releases."
            return result
        release_id = release["release_id"]
        steps: list[tuple[str, Callable[[], Any]]] = []
        if release_notes is not None:
            steps.append(
                ("release_notes", lambda: client.set_notes(app_id, release_id, release_notes))
            )
        if testers or groups:
            steps.append(
                ("testers", lambda: client.distribute(app_id, release_id, testers, groups))
            )
        for index, (step, run) in enumerate(steps):
            try:
                answer = run()
            except PlayStoreClientError as e:
                # The upload worked: say so, and which step did not.
                result["failed_step"] = step
                result["error"] = str(e)
                result["not_done"] = [name for name, _ in steps[index + 1 :]]
                return result
            if step == "release_notes":
                result["release"] = answer
            else:
                result["distributed_to"] = {"testers": len(testers), "groups": groups}
        result["success"] = True
        return result

    return _report_errors(_upload)


@mcp.tool(annotations=_READ_TOOL)
def appdist_get_upload_status(operation: str) -> dict[str, Any]:
    """Check an upload that appdist_upload_release left still processing.

    Args:
        operation: The `operation` name appdist_upload_release returned
    """
    return _report_errors(
        lambda: get_app_distribution_client_from_context().upload_status(operation)
    )


@mcp.tool(annotations=_WRITE_TOOL)
def appdist_distribute_release(
    app_id: str,
    release_id: str,
    tester_emails: list[str] | None = None,
    group_aliases: list[str] | None = None,
) -> dict[str, Any]:
    """Give testers or tester groups access to a release. Testers get an e-mail.

    Args:
        app_id: Firebase app ID, like 1:1234567890:android:0a1b2c3d4e5f
        release_id: From appdist_list_releases
        tester_emails: Testers to invite; new ones are created
        group_aliases: Tester groups (appdist_list_groups)
    """
    if blocked := _read_only_block("appdist_distribute_release"):
        return blocked

    def _distribute() -> dict[str, Any]:
        testers = app_distribution_client.emails(tester_emails, required=False)
        groups = app_distribution_client.aliases(group_aliases)
        get_app_distribution_client_from_context().distribute(app_id, release_id, testers, groups)
        return {"success": True, "testers": len(testers), "groups": groups}

    return _report_errors(_distribute)


@mcp.tool(annotations=_WRITE_TOOL)
def appdist_update_release_notes(app_id: str, release_id: str, text: str) -> dict[str, Any]:
    """Replace the release notes testers see for a release.

    Args:
        app_id: Firebase app ID, like 1:1234567890:android:0a1b2c3d4e5f
        release_id: From appdist_list_releases
        text: The new release notes
    """
    if blocked := _read_only_block("appdist_update_release_notes"):
        return blocked
    return _report_errors(
        lambda: {
            "success": True,
            "release": get_app_distribution_client_from_context().set_notes(
                app_id, release_id, text
            ),
        }
    )


@mcp.tool(annotations=_WRITE_TOOL)
def appdist_delete_releases(
    app_id: str, release_ids: list[str], confirm_token: str | None = None
) -> dict[str, Any]:
    """Delete App Distribution releases; testers can no longer install them. Two calls.

    The first call changes nothing and shows the releases and a confirm_token; call
    again with it only if the user agrees.

    Args:
        app_id: Firebase app ID, like 1:1234567890:android:0a1b2c3d4e5f
        release_ids: 1-100 IDs from appdist_list_releases
        confirm_token: Token from the first call, valid once for 10 minutes
    """
    if blocked := _read_only_block("appdist_delete_releases"):
        return blocked

    def _delete() -> dict[str, Any]:
        app_distribution_client.release_names(app_id, release_ids)  # before any request
        client = get_app_distribution_client_from_context()
        ids = list(dict.fromkeys(r.strip() for r in release_ids))
        releases = [client.get_release(app_id, r) for r in ids]
        preview = {
            "app_id": app_id,
            "releases": [
                {
                    key: release.get(key)
                    for key in ("release_id", "displayVersion", "buildVersion", "createTime")
                }
                for release in releases
            ],
        }
        pending = _confirm("appdist_delete_releases", preview, confirm_token, lambda: preview)
        if pending is not None:
            return pending
        client.delete_releases(app_id, ids)
        return {"success": True, "deleted": ids}

    return _report_errors(_delete)


@mcp.tool(annotations=_READ_TOOL)
def appdist_list_feedback(app_id: str, release_id: str, max_results: int = 25) -> dict[str, Any]:
    """List what testers reported for a release: text, tester, time, screenshot link.

    Args:
        app_id: Firebase app ID, like 1:1234567890:android:0a1b2c3d4e5f
        release_id: From appdist_list_releases
        max_results: 1-1000 (default 25)
    """
    return _report_errors(
        lambda: {
            **get_app_distribution_client_from_context().list_feedback(
                app_id, release_id, max_results
            ),
            "note": UNTRUSTED_CONTENT_NOTE,
        }
    )


@mcp.tool(annotations=_READ_TOOL)
def appdist_list_testers(project_number: str, max_results: int = 100) -> dict[str, Any]:
    """List the App Distribution testers of a Firebase project, with their groups.

    Args:
        project_number: Firebase project number (the digits after "1:" in an app ID)
        max_results: 1-1000 (default 100)
    """
    return _report_errors(
        lambda: {
            **get_app_distribution_client_from_context().list_testers(project_number, max_results),
            "note": UNTRUSTED_CONTENT_NOTE,
        }
    )


@mcp.tool(annotations=_WRITE_TOOL)
def appdist_add_testers(project_number: str, emails: list[str]) -> dict[str, Any]:
    """Add testers to a Firebase project. They get access only through a release or group.

    Args:
        project_number: Firebase project number
        emails: 1-999 e-mail addresses
    """
    if blocked := _read_only_block("appdist_add_testers"):
        return blocked
    return _report_errors(
        lambda: {
            "success": True,
            **get_app_distribution_client_from_context().add_testers(
                project_number, app_distribution_client.emails(emails)
            ),
        }
    )


@mcp.tool(annotations=_WRITE_TOOL)
def appdist_remove_testers(
    project_number: str, emails: list[str], confirm_token: str | None = None
) -> dict[str, Any]:
    """Remove testers from a Firebase project: they lose access to every release. Two calls.

    The first call changes nothing and returns a confirm_token; call again with it only
    if the user agrees.

    Args:
        project_number: Firebase project number
        emails: 1-999 e-mail addresses
        confirm_token: Token from the first call, valid once for 10 minutes
    """
    if blocked := _read_only_block("appdist_remove_testers"):
        return blocked

    def _remove() -> dict[str, Any]:
        addresses = app_distribution_client.emails(emails)
        app_distribution_client.project_name(project_number)  # before the preview
        preview = {"project_number": project_number, "emails": addresses}
        pending = _confirm("appdist_remove_testers", preview, confirm_token, lambda: preview)
        if pending is not None:
            return pending
        removed = get_app_distribution_client_from_context().remove_testers(
            project_number, addresses
        )
        return {"success": True, **removed}

    return _report_errors(_remove)


@mcp.tool(annotations=_READ_TOOL)
def appdist_list_groups(project_number: str, max_results: int = 100) -> dict[str, Any]:
    """List the tester groups of a Firebase project with tester and release counts.

    Args:
        project_number: Firebase project number
        max_results: 1-1000 (default 100)
    """
    return _report_errors(
        lambda: get_app_distribution_client_from_context().list_groups(project_number, max_results)
    )


@mcp.tool(annotations=_WRITE_TOOL)
def appdist_create_group(project_number: str, alias: str, display_name: str) -> dict[str, Any]:
    """Create a tester group.

    Args:
        project_number: Firebase project number
        alias: Group ID used by the other tools: lowercase letters, digits and "-"
        display_name: Name shown in the Firebase console
    """
    if blocked := _read_only_block("appdist_create_group"):
        return blocked
    return _report_errors(
        lambda: {
            "success": True,
            "group": get_app_distribution_client_from_context().create_group(
                project_number, alias, display_name
            ),
        }
    )


@mcp.tool(annotations=_WRITE_TOOL)
def appdist_delete_group(
    project_number: str, alias: str, confirm_token: str | None = None
) -> dict[str, Any]:
    """Delete a tester group; its testers lose the access they had through it. Two calls.

    The testers themselves stay. The first call changes nothing and shows the group
    and a confirm_token; call again with it only if the user agrees.

    Args:
        project_number: Firebase project number
        alias: Group ID (appdist_list_groups)
        confirm_token: Token from the first call, valid once for 10 minutes
    """
    if blocked := _read_only_block("appdist_delete_group"):
        return blocked

    def _delete() -> dict[str, Any]:
        client = get_app_distribution_client_from_context()
        group = client.get_group(project_number, alias)
        pending = _confirm("appdist_delete_group", group, confirm_token, lambda: {"group": group})
        if pending is not None:
            return pending
        client.delete_group(project_number, alias)
        return {"success": True, "deleted": alias}

    return _report_errors(_delete)


@mcp.tool(annotations=_WRITE_TOOL)
def appdist_add_group_members(
    project_number: str, alias: str, emails: list[str], create_missing_testers: bool = True
) -> dict[str, Any]:
    """Add testers to a group: they get every release the group has access to.

    Args:
        project_number: Firebase project number
        alias: Group ID (appdist_list_groups)
        emails: 1-999 e-mail addresses
        create_missing_testers: Add addresses that are not testers yet (default true)
    """
    if blocked := _read_only_block("appdist_add_group_members"):
        return blocked

    def _join() -> dict[str, Any]:
        addresses = app_distribution_client.emails(emails)
        get_app_distribution_client_from_context().join_group(
            project_number, alias, addresses, create_missing=create_missing_testers
        )
        return {"success": True, "group": alias, "added": len(addresses)}

    return _report_errors(_join)


@mcp.tool(annotations=_WRITE_TOOL)
def appdist_remove_group_members(
    project_number: str, alias: str, emails: list[str]
) -> dict[str, Any]:
    """Remove testers from a group; they stay testers of the project.

    Args:
        project_number: Firebase project number
        alias: Group ID (appdist_list_groups)
        emails: 1-999 e-mail addresses
    """
    if blocked := _read_only_block("appdist_remove_group_members"):
        return blocked

    def _leave() -> dict[str, Any]:
        addresses = app_distribution_client.emails(emails)
        get_app_distribution_client_from_context().leave_group(project_number, alias, addresses)
        return {"success": True, "group": alias, "removed": len(addresses)}

    return _report_errors(_leave)


# =============================================================================
# Firebase Test Lab
# =============================================================================


@mcp.tool(annotations=_READ_TOOL)
def testlab_list_devices(
    project_id: str,
    form_factor: Literal["PHONE", "TABLET", "WEARABLE", "TV", "AUTOMOTIVE", "DESKTOP", "XR"]
    | None = None,
    form: Literal["VIRTUAL", "PHYSICAL", "EMULATOR"] | None = None,
    max_results: int = 100,
) -> dict[str, Any]:
    """List the Android devices Test Lab can run tests on, with their version ids.

    Args:
        project_id: Google Cloud / Firebase project id
        form_factor: Only this kind of device
        form: Only virtual or only physical devices (physical ones cost more)
        max_results: 1-500 (default 100)
    """
    return _report_errors(
        lambda: get_test_lab_client_from_context().devices(
            project_id, form_factor, form, max_results
        )
    )


@mcp.tool(annotations=_WRITE_TOOL)
def testlab_run_test(
    project_id: str,
    devices: list[Device],
    results_gcs_path: str,
    app_gcs_path: str | None = None,
    app_file_path: str | None = None,
    test_type: Literal["robo", "instrumentation"] = "robo",
    test_apk_gcs_path: str | None = None,
    test_apk_file_path: str | None = None,
    timeout_seconds: int = 900,
    confirm_token: str | None = None,
) -> dict[str, Any]:
    """Start a Firebase Test Lab test of an app on one or more devices. Two calls.

    Test Lab bills device time beyond the free quota, more for physical devices. The
    first call starts nothing and uploads nothing: it shows the test, the local files
    to upload and a confirm_token; call again with it only if the user agrees. Then
    local files go to <results_gcs_path>inputs/<sha256>/<name> (an identical one
    already there is used, nothing is overwritten) and the test starts. Follow it
    with testlab_get_test.

    Args:
        project_id: Google Cloud / Firebase project id that runs and pays for the test
        devices: [{"model": "oriole", "version": "33", "locale": "en",
            "orientation": "portrait"}], ids from testlab_list_devices
        results_gcs_path: Cloud Storage folder for results, gs://bucket/folder/
        app_gcs_path: The app in Cloud Storage, gs://bucket/path/app.apk (or .aab)
        app_file_path: Or the app on this machine (.apk or .aab), uploaded first
        test_type: "robo" (Google explores the app) or "instrumentation"
        test_apk_gcs_path: The androidTest APK, only and always for instrumentation
        test_apk_file_path: Or the androidTest APK on this machine, uploaded first
        timeout_seconds: Per device, 60-3600 (default 900); at most 2700 on physical devices
        confirm_token: Token from the first call, valid once for 10 minutes
    """
    if blocked := _read_only_block("testlab_run_test"):
        return blocked

    def _source(gcs: str | None, file: str | None, field: str, *, apk_only: bool) -> Any:
        if (gcs is None) == (file is None):
            if gcs is None and field == "test_apk":
                return None
            raise PlayStoreClientError(f"Give one of {field}_gcs_path and {field}_file_path")
        if file is None:
            return gcs
        return test_lab_client.local_file(
            file, f"{field}_file_path", results_gcs_path, apk_only=apk_only
        )

    def _run() -> dict[str, Any]:
        app = _source(app_gcs_path, app_file_path, "app", apk_only=False)
        test_apk = _source(test_apk_gcs_path, test_apk_file_path, "test_apk", apk_only=True)
        local = [f for f in (app, test_apk) if isinstance(f, test_lab_client.LocalFile)]
        body = test_lab_client.matrix_body(
            project_id,
            test_type=test_type,
            app_gcs_path=app.to if isinstance(app, test_lab_client.LocalFile) else app,
            test_apk_gcs_path=(
                test_apk.to if isinstance(test_apk, test_lab_client.LocalFile) else test_apk
            ),
            devices=devices,
            results_gcs_path=results_gcs_path,
            timeout_seconds=timeout_seconds,
        )
        preview = {
            "project_id": project_id,
            "test_type": test_type,
            "devices": [device.model_dump() for device in devices],
            "timeout_seconds_per_device": timeout_seconds,
            "most_device_minutes": len(devices) * -(-timeout_seconds // 60),
            "app": app.to if isinstance(app, test_lab_client.LocalFile) else app,
            "results": results_gcs_path,
        }
        if local:
            preview["upload_first"] = [
                {"file": f.path, "size_bytes": f.size_bytes, "to": f.to} for f in local
            ]
        # The hashes bind the token to the files' content as they are now.
        subject = {"body": body, "files": [f.model_dump() for f in local]}
        pending = _confirm("testlab_run_test", subject, confirm_token, lambda: preview)
        if pending is not None:
            return pending
        client = get_test_lab_client_from_context()
        uploaded: list[dict[str, Any]] = []
        for f in local:
            try:
                uploaded.append(client.upload(f))
            except PlayStoreClientError as e:
                return {
                    "error": str(e),
                    "failed_step": f"upload {f.path}",
                    "uploaded": uploaded,
                    "not_done": "the test was not started. Asking again is safe: a file "
                    "that arrived whole is used, not uploaded twice",
                }
        if not uploaded:
            return {"success": True, **client.run(project_id, body)}
        try:
            return {"success": True, **client.run(project_id, body), "uploaded": uploaded}
        except PlayStoreClientError as e:
            return {"error": str(e), "failed_step": "start the test", "uploaded": uploaded}

    return _report_errors(_run)


@mcp.tool(annotations=_READ_TOOL)
def testlab_get_test(project_id: str, matrix_id: str) -> dict[str, Any]:
    """Read the state and outcome of a Test Lab test, per device, with the results link.

    Args:
        project_id: Google Cloud / Firebase project id
        matrix_id: From testlab_run_test
    """
    return _report_errors(lambda: get_test_lab_client_from_context().get(project_id, matrix_id))


@mcp.tool(annotations=_WRITE_TOOL)
def testlab_cancel_test(project_id: str, matrix_id: str) -> dict[str, Any]:
    """Cancel the unfinished devices of a Test Lab test.

    Args:
        project_id: Google Cloud / Firebase project id
        matrix_id: From testlab_run_test
    """
    if blocked := _read_only_block("testlab_cancel_test"):
        return blocked
    return _report_errors(
        lambda: {
            "success": True,
            **get_test_lab_client_from_context().cancel(project_id, matrix_id),
        }
    )


# =============================================================================
# Google Analytics Data API tools (GA4 aggregated reports — server-side
# rollups, distinct from BigQuery's raw per-event rows)
# =============================================================================


@mcp.tool(annotations=_READ_TOOL)
def analytics_run_report(
    property_id: str,
    dimensions: list[str],
    metrics: list[str],
    start_date: str = "7daysAgo",
    end_date: str = "today",
    limit: int = 100,
) -> dict[str, Any]:
    """Run a GA4 aggregated report (e.g. event counts by eventName over a date range).

    Args:
        property_id: GA4 property id (numeric, e.g. "521849462" — not the
            Firebase project id)
        dimensions: GA4 dimension names, e.g. ["eventName"]
        metrics: GA4 metric names, e.g. ["eventCount"]
        start_date: Start of date range, relative ("7daysAgo") or "YYYY-MM-DD"
        end_date: End of date range, relative ("today") or "YYYY-MM-DD"
        limit: Max rows to return (default 100)
    """
    client = get_analytics_client_from_context()
    raw = client.run_report(property_id, dimensions, metrics, start_date, end_date, limit)
    dim_names = [h["name"] for h in raw.get("dimensionHeaders", [])]
    met_names = [h["name"] for h in raw.get("metricHeaders", [])]
    rows = []
    for row in raw.get("rows", []):
        entry = {dim_names[i]: v["value"] for i, v in enumerate(row.get("dimensionValues", []))}
        entry.update({met_names[i]: v["value"] for i, v in enumerate(row.get("metricValues", []))})
        rows.append(entry)
    return {"propertyId": property_id, "rowCount": raw.get("rowCount"), "rows": rows}


@mcp.tool(annotations=_READ_TOOL)
def analytics_run_realtime_report(
    property_id: str,
    dimensions: list[str],
    metrics: list[str],
    limit: int = 100,
) -> dict[str, Any]:
    """Run a GA4 realtime report (active users/events in roughly the last 30 minutes).

    Args:
        property_id: GA4 property id (numeric, e.g. "521849462")
        dimensions: GA4 dimension names, e.g. ["eventName"]
        metrics: GA4 metric names, e.g. ["activeUsers"]
        limit: Max rows to return (default 100)
    """
    client = get_analytics_client_from_context()
    raw = client.run_realtime_report(property_id, dimensions, metrics, limit)
    dim_names = [h["name"] for h in raw.get("dimensionHeaders", [])]
    met_names = [h["name"] for h in raw.get("metricHeaders", [])]
    rows = []
    for row in raw.get("rows", []):
        entry = {dim_names[i]: v["value"] for i, v in enumerate(row.get("dimensionValues", []))}
        entry.update({met_names[i]: v["value"] for i, v in enumerate(row.get("metricValues", []))})
        rows.append(entry)
    return {"propertyId": property_id, "rowCount": raw.get("rowCount"), "rows": rows}


# =============================================================================
# AdMob (authorized by `play-store-mcp admob-login`)
# =============================================================================


@mcp.tool(annotations=_READ_TOOL)
def admob_list_accounts() -> dict[str, Any]:
    """List the AdMob accounts of the signed-in user, with currency and time zone.

    AdMob does not use the Play service account. The operator signs in once with
    `play-store-mcp admob-login`.
    """
    return _report_errors(lambda: get_admob_client_from_context().list_accounts())


@mcp.tool(annotations=_READ_TOOL)
def admob_list_resources(
    kind: str,
    account_id: str | None = None,
    parent_id: str | None = None,
    max_results: int = 100,
) -> dict[str, Any]:
    """List AdMob apps, ad units or mediation setup.

    Args:
        kind: "apps", "ad_units", "ad_sources", "mediation_groups", "adapters"
            (of one ad source) or "ad_unit_mappings" (of one ad unit)
        account_id: Publisher id like "pub-1234567890123456"; not needed if the user
            has one account
        parent_id: Only for "adapters" (the ad source id) and "ad_unit_mappings"
            (the ad unit id, "ca-app-pub-.../123")
        max_results: 1-1000 (default 100); `truncated` says if there are more
    """
    return _report_errors(
        lambda: get_admob_client_from_context().list_resources(
            kind, account_id, parent_id, max_results
        )
    )


@mcp.tool(annotations=_READ_TOOL)
def admob_report(
    report: str = "network",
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
    """Get ad revenue and performance from AdMob. Earnings are estimates.

    Money is in units of `currency`, not micros. Rates go from 0 to 1. A metric
    without a value is null, not 0.

    Args:
        report: "network" (AdMob Network), "mediation" (all ad sources) or "campaign"
            (your own ad campaigns, at most 30 days; no filters, sort_by or currency)
        dimensions: Rows are grouped by these. At most one of DATE, WEEK, MONTH; also APP,
            AD_UNIT, COUNTRY, FORMAT, PLATFORM, APP_VERSION_NAME, and for mediation
            AD_SOURCE, MEDIATION_GROUP. Default ["DATE"]; [] gives one total row.
        metrics: Such as ESTIMATED_EARNINGS, IMPRESSIONS, CLICKS, AD_REQUESTS,
            MATCH_RATE, SHOW_RATE and IMPRESSION_RPM (network), OBSERVED_ECPM
            (mediation). An unknown name is answered with the full list.
        start_date: First day, YYYY-MM-DD (default: 6 days before end_date)
        end_date: Last day, YYYY-MM-DD, inclusive (default: yesterday)
        filters: Dimension to allowed values, e.g. {"COUNTRY": ["US", "VN"]}. APP and
            AD_UNIT take AdMob ids (`admob_list_resources`), not package names.
        sort_by: A dimension or metric of this report; "-" in front sorts descending.
            Default: by time, else the largest first metric first.
        currency: Such as "USD" (default: the account's currency)
        max_rows: 1-10000 (default 100); `truncated` says if there are more
        account_id: Publisher id like "pub-1234567890123456"; not needed if the user
            has one account
    """
    return _report_errors(
        lambda: get_admob_client_from_context().report(
            report,
            dimensions,
            metrics,
            start_date,
            end_date,
            filters,
            sort_by,
            currency,
            max_rows,
            account_id,
        )
    )


def _admob_write(
    operation: str,
    build_write: Callable[[AdmobClient], admob_writes.Write],
    *,
    confirm: bool = False,
    confirm_token: str | None = None,
) -> dict[str, Any]:
    """Check, build and send an AdMob write; with ``confirm`` only after a preview."""

    def _send() -> dict[str, Any]:
        client = get_admob_client_from_context()
        client.check_write_access()
        write = build_write(client)
        if confirm:
            pending = _confirm(
                operation, write.arguments, confirm_token, lambda: {"request": write.arguments}
            )
            if pending is not None:
                return pending
        return {"success": True, "result": client.apply(write)}

    return _report_errors(_send)


@mcp.tool(annotations=_WRITE_TOOL)
def admob_create_app(
    platform: admob_writes.Platform,
    display_name: str | None = None,
    store_id: str | None = None,
    android_stores: list[admob_writes.AndroidStore] | None = None,
    account_id: str | None = None,
    confirm_token: str | None = None,
) -> dict[str, Any]:
    """Add an app to AdMob. The API cannot delete it again.

    With store_id two calls are needed, because the link to the store cannot be
    undone: the first call returns a preview and a confirm_token. Call again with
    the token only if the user agrees.

    Args:
        platform: "ANDROID" or "IOS"
        display_name: Name in AdMob; needed if the app is not in a store yet
        store_id: Links a published app: its package name, or the number in the App Store
        android_stores: Stores that have the app (default: Google Play)
        account_id: Publisher id like "pub-1234567890123456"; not needed if the user
            has one account
        confirm_token: Token from the first call, valid once for 10 minutes
    """
    if blocked := _read_only_block("admob_create_app"):
        return blocked
    return _admob_write(
        "admob_create_app",
        lambda client: admob_writes.create_app(
            client.account_name(account_id), platform, display_name, store_id, android_stores
        ),
        confirm=store_id is not None,
        confirm_token=confirm_token,
    )


@mcp.tool(annotations=_WRITE_TOOL)
def admob_create_ad_unit(
    app_id: str,
    display_name: str,
    ad_format: admob_writes.AdFormat,
    ad_types: list[admob_writes.AdType] | None = None,
    reward_amount: int | None = None,
    reward_item: str | None = None,
) -> dict[str, Any]:
    """Create an ad unit for an AdMob app. The result has its `adUnitId`.

    The API cannot change or delete an ad unit afterwards.

    Args:
        app_id: AdMob app id, "ca-app-pub-...~123" (`admob_list_resources`)
        display_name: Name in AdMob, at most 80 characters
        ad_format: APP_OPEN, BANNER, INTERSTITIAL, NATIVE, REWARDED or REWARDED_INTERSTITIAL
        ad_types: RICH_MEDIA (text, image), VIDEO, or both
        reward_amount: Only for REWARDED, together with reward_item
        reward_item: What the user gets, e.g. "coins"
    """
    if blocked := _read_only_block("admob_create_ad_unit"):
        return blocked
    return _admob_write(
        "admob_create_ad_unit",
        lambda _client: admob_writes.create_ad_unit(
            app_id, display_name, ad_format, ad_types, reward_amount, reward_item
        ),
    )


@mcp.tool(annotations=_WRITE_TOOL)
def admob_create_ad_unit_mappings(mappings: list[admob_writes.AdUnitMapping]) -> dict[str, Any]:
    """Connect ad units to the units of other ad networks, for mediation.

    Each result has the `name` that a mediation line needs. The API cannot change
    or delete a mapping afterwards.

    Args:
        mappings: 1 to 100 mappings, all for ad units of one AdMob account
    """
    if blocked := _read_only_block("admob_create_ad_unit_mappings"):
        return blocked
    return _admob_write(
        "admob_create_ad_unit_mappings",
        lambda _client: admob_writes.create_ad_unit_mappings(mappings),
    )


@mcp.tool(annotations=_WRITE_TOOL)
def admob_create_mediation_group(
    display_name: str,
    platform: admob_writes.Platform,
    ad_format: admob_writes.AdFormat,
    ad_unit_ids: list[str],
    lines: list[admob_writes.MediationLine],
    targeted_regions: list[str] | None = None,
    excluded_regions: list[str] | None = None,
    idfa_targeting: admob_writes.IdfaTargeting | None = None,
    enabled: bool = True,
    account_id: str | None = None,
) -> dict[str, Any]:
    """Create a mediation group. If enabled, it takes part in choosing ads at once.

    The API cannot rename, disable or delete a group afterwards.

    Args:
        display_name: At most 120 characters
        platform: "ANDROID" or "IOS"
        ad_format: Format of the ad units
        ad_unit_ids: Ad units of this group, "ca-app-pub-.../123"
        lines: The ad sources and their eCPM
        targeted_regions: Only these countries, e.g. ["US"] (default: all)
        excluded_regions: All countries but these; not together with targeted_regions
        idfa_targeting: Only for IOS: ALL, AVAILABLE or NOT_AVAILABLE
        enabled: False creates the group without serving ads
        account_id: Publisher id like "pub-1234567890123456"; not needed if the user
            has one account
    """
    if blocked := _read_only_block("admob_create_mediation_group"):
        return blocked
    return _admob_write(
        "admob_create_mediation_group",
        lambda client: admob_writes.create_mediation_group(
            client.account_name(account_id),
            display_name,
            platform,
            ad_format,
            ad_unit_ids,
            lines,
            targeted_regions=targeted_regions,
            excluded_regions=excluded_regions,
            idfa_targeting=idfa_targeting,
            enabled=enabled,
        ),
    )


@mcp.tool(annotations=_WRITE_TOOL)
def admob_update_mediation_group(
    mediation_group_id: str,
    change_lines: dict[str, admob_writes.MediationLineChange] | None = None,
    add_lines: list[admob_writes.MediationLine] | None = None,
    remove_line_ids: list[str] | None = None,
    ad_unit_ids: list[str] | None = None,
    account_id: str | None = None,
    confirm_token: str | None = None,
) -> dict[str, Any]:
    """Change the lines or ad units of a mediation group. This can affect ad revenue.

    Only what is given changes. Read the group first with
    `admob_list_resources("mediation_groups")`. Removing a line cannot be undone, so
    remove_line_ids needs two calls: the first returns a preview and a confirm_token.
    Call again with the token only if the user agrees. Disabling a line can be undone.

    Args:
        mediation_group_id: The number in `mediationGroupId`
        change_lines: Line id to its new values
        add_lines: New ad sources
        remove_line_ids: Lines to remove for good
        ad_unit_ids: Replaces the whole list of ad units, so include those to keep
        account_id: Publisher id like "pub-1234567890123456"; not needed if the user
            has one account
        confirm_token: Token from the first call, valid once for 10 minutes
    """
    if blocked := _read_only_block("admob_update_mediation_group"):
        return blocked
    return _admob_write(
        "admob_update_mediation_group",
        lambda client: admob_writes.update_mediation_group(
            client.account_name(account_id),
            mediation_group_id,
            change_lines,
            add_lines,
            remove_line_ids,
            ad_unit_ids,
        ),
        confirm=bool(remove_line_ids),
        confirm_token=confirm_token,
    )


@mcp.tool(annotations=_WRITE_TOOL)
def admob_create_mediation_experiment(
    mediation_group_id: str,
    display_name: str,
    treatment_percentage: int,
    treatment_lines: list[admob_writes.MediationLine],
    account_id: str | None = None,
) -> dict[str, Any]:
    """Start an A/B test of a mediation group, with real users.

    Variant A is the group as it is, variant B has the treatment lines.

    Args:
        mediation_group_id: The number in `mediationGroupId`
        display_name: Name of the experiment
        treatment_percentage: Share of the traffic for variant B, 1-99
        treatment_lines: The lines of variant B
        account_id: Publisher id like "pub-1234567890123456"; not needed if the user
            has one account
    """
    if blocked := _read_only_block("admob_create_mediation_experiment"):
        return blocked
    return _admob_write(
        "admob_create_mediation_experiment",
        lambda client: admob_writes.create_experiment(
            client.account_name(account_id),
            mediation_group_id,
            display_name,
            treatment_percentage,
            treatment_lines,
        ),
    )


@mcp.tool(annotations=_WRITE_TOOL)
def admob_stop_mediation_experiment(
    mediation_group_id: str,
    keep: Literal["A", "B"],
    account_id: str | None = None,
    confirm_token: str | None = None,
) -> dict[str, Any]:
    """End the A/B test of a mediation group and keep one variant. Two calls are needed.

    The first call changes nothing: it returns a preview and a confirm_token. Call
    again with the token only if the user agrees. There is no undo.

    Args:
        mediation_group_id: The number in `mediationGroupId`
        keep: "A" for the original lines, "B" for the treatment lines
        account_id: Publisher id like "pub-1234567890123456"; not needed if the user
            has one account
        confirm_token: Token from the first call, valid once for 10 minutes
    """
    if blocked := _read_only_block("admob_stop_mediation_experiment"):
        return blocked
    return _admob_write(
        "admob_stop_mediation_experiment",
        lambda client: admob_writes.stop_experiment(
            client.account_name(account_id), mediation_group_id, keep
        ),
        confirm=True,
        confirm_token=confirm_token,
    )


# =============================================================================
# Play bulk reports (Cloud Storage bucket pubsite_prod_rev_<id>, read-only)
# =============================================================================


def _report_errors(call: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """Run a call; setup, permission and input problems come back
    as {"error": ...} with the actionable message, not as a tool failure."""
    try:
        return call()
    except PlayStoreClientError as e:
        return {"error": str(e)}


@mcp.tool(annotations=_READ_TOOL)
def check_reports_access(bucket: str | None = None) -> dict[str, Any]:
    """Check that the Play reports bucket is configured and readable. Run this first.

    Lists one object in each report directory (stats/, reviews/, earnings/,
    sales/, financial-stats/, acquisition/) and reports which ones are
    readable, so a missing account-level permission shows up as a clear
    error instead of empty reports. Never raises.

    Installs, ratings history, store-listing visitors and search terms,
    earnings and sales are not in any Play REST API; Play Console only writes
    them as monthly files to the developer's bucket. Set PLAY_STORE_GCS_BUCKET
    from Play Console > Download reports > "Copy Cloud Storage URI". The
    service account needs "View app information" (and, for earnings/sales,
    "View financial data") set to Global; app-level grants do not reach the
    bucket.

    Args:
        bucket: Bucket name (gs://pubsite_prod_rev_... accepted); defaults to
            PLAY_STORE_GCS_BUCKET
    """
    return get_gcs_reports_client_from_context().check_access(bucket)


@mcp.tool(annotations=_READ_TOOL)
def list_report_objects(
    kind: str,
    month: str,
    package_name: str | None = None,
    bucket: str | None = None,
) -> dict[str, Any]:
    """List the bulk-report files for one report kind and month.

    Shows each object's name, size, last update time and the dimension /
    product id parsed from its name. Use it to see which dimensions exist
    before calling get_stats_report.

    Args:
        kind: installs, ratings, crashes, store_performance, subscriptions,
            retained_installers, buyers_7d, reviews, earnings or sales
        month: Month as YYYY-MM
        package_name: App package name (required except for earnings and sales)
        bucket: Bucket name; defaults to PLAY_STORE_GCS_BUCKET
    """
    client = get_gcs_reports_client_from_context()

    def _list() -> dict[str, Any]:
        name = client.resolve_bucket(bucket)
        found, truncated = client.find_report_objects(name, kind, month, package_name)
        result = {
            "bucket": name,
            "kind": kind,
            "objects": found,
            "truncated": truncated,
            **listing_warning(truncated),
        }
        if any(i.get("package_ambiguous") for i in found):
            result["note"] = (
                "Objects marked package_ambiguous may belong to a sibling app whose "
                "package name extends this one (e.g. com.a.app_pro); get_stats_report "
                "checks each file's Package Name column."
            )
        return result

    return _report_errors(_list)


@mcp.tool(annotations=_READ_TOOL)
def get_report_freshness(
    package_name: str, month: str, bucket: str | None = None
) -> dict[str, Any]:
    """Which bulk reports exist for an app and month, and how fresh they are.

    For every report kind: number of objects, their latest update time, the
    dimensions present, and what the Play help page says about when that
    month can be complete. A kind with no object is marked absent: a missing
    file means "not published", never "zero".

    Args:
        package_name: App package name
        month: Month as YYYY-MM
        bucket: Bucket name; defaults to PLAY_STORE_GCS_BUCKET
    """
    client = get_gcs_reports_client_from_context()
    return _report_errors(lambda: client.freshness(bucket, package_name, month))


@mcp.tool(annotations=_READ_TOOL)
def get_stats_report(
    kind: str,
    package_name: str,
    month: str,
    dimension: str | None = None,
    product_id: str | None = None,
    group_by: str | None = None,
    max_rows: int = 100,
    bucket: str | None = None,
) -> dict[str, Any]:
    """Read one month of a Play statistics bulk report (installs, ratings, ...).

    This is the only source of install counts and store-listing traffic:
    the Play APIs expose neither. Kinds and their dimensions:
    installs / ratings (app_version, carrier, country, device, language,
    os_version), crashes (app_version, device, os_version),
    store_performance (country, traffic_source: the traffic_source file has
    Search term, UTM source and UTM campaign columns), subscriptions
    (country; one file per product id), retained_installers and buyers_7d
    (discontinued after August 2021).

    Columns are returned as the file has them (normalized to snake_case).
    aggregates gives, per numeric column, the row-level sum/mean/min/max and
    first_day_total / last_day_total (all rows of that day added up, e.g.
    every country). Use sum for daily counts and last_day_total for
    "Current"/"Total" snapshots; averages and rates cannot be added up, so
    read them per row or per group. group_by gives, per value of a column
    (e.g. group_by="search_term" on store_performance traffic_source) and
    per numeric column, the sum (for counts), the unweighted mean (for rates
    and averages) and the row count. Rows whose Package Name is another app are left out;
    a subscriptions file that turns out to be a sibling app's (product ids
    and package names can both contain "_") is listed in skipped_objects.
    Setup and permission problems come back as {"error": ...}.

    Args:
        kind: Report kind (see above)
        package_name: App package name
        month: Month as YYYY-MM
        dimension: File breakdown; required when several exist (see
            available_dimensions in the result)
        product_id: Subscriptions only: read one product's file
        group_by: Column to group by (normalized name, e.g. "country")
        max_rows: Raw rows to include (1-1000, default 100)
        bucket: Bucket name; defaults to PLAY_STORE_GCS_BUCKET
    """
    max_rows = max(1, min(max_rows, 1000))
    client = get_gcs_reports_client_from_context()
    return _report_errors(
        lambda: client.stats_report(
            bucket,
            kind,
            package_name,
            month,
            dimension=dimension,
            product_id=product_id,
            group_by=group_by,
            max_rows=max_rows,
        )
    )


@mcp.tool(annotations=_READ_TOOL)
def get_review_history(
    package_name: str,
    month: str,
    min_rating: int | None = None,
    max_rating: int | None = None,
    max_rows: int = 100,
    bucket: str | None = None,
) -> dict[str, Any]:
    """Reviews for any past month from the bulk reviews export.

    get_reviews uses the Reviews API (reviews.list), which only returns
    reviews from the last 7 days, only reviews with text, and allows 200 GET
    requests per hour. This reads the monthly reviews_<package>_YYYYMM.csv
    export instead: rating distribution, average, reply counts, and the
    newest reviews (optionally filtered by star rating).

    Args:
        package_name: App package name
        month: Month as YYYY-MM
        min_rating: Keep reviews with at least this many stars (1-5)
        max_rating: Keep reviews with at most this many stars (1-5)
        max_rows: Reviews to include (1-1000, default 100)
        bucket: Bucket name; defaults to PLAY_STORE_GCS_BUCKET
    """
    max_rows = max(1, min(max_rows, 1000))
    client = get_gcs_reports_client_from_context()
    return _report_errors(
        lambda: (
            client.review_history(
                bucket,
                package_name,
                month,
                min_rating=min_rating,
                max_rating=max_rating,
                max_rows=max_rows,
            )
            | {"untrusted_content_note": UNTRUSTED_CONTENT_NOTE}
        )
    )


@mcp.tool(annotations=_READ_TOOL)
def get_financial_report(
    kind: str,
    month: str,
    package_name: str | None = None,
    bucket: str | None = None,
) -> dict[str, Any]:
    """Totals from the monthly earnings or estimated sales report (account-wide zip).

    earnings: sums "Amount (Merchant Currency)" per Merchant Currency and per
    Transaction Type (Charge, Google fee, Tax, refunds, ...). Typically
    published by the 5th of the following month; adjustment files for the
    same month are included. sales: sums "Charged Amount" (buyer currency)
    per Currency of Sale and per Financial Status; low latency.

    Totals are never summed across currencies, and no per-buyer data (order
    numbers, city, postcode) is returned. Needs "View financial data" set to
    Global for the service account.

    Args:
        kind: "earnings" or "sales"
        month: Month as YYYY-MM
        package_name: Only rows whose Package ID is this app; omit for the
            whole account (then by_package breaks totals down per app)
        bucket: Bucket name; defaults to PLAY_STORE_GCS_BUCKET
    """
    client = get_gcs_reports_client_from_context()
    return _report_errors(
        lambda: client.financial_report(bucket, kind, month, package_name=package_name)
    )


# =============================================================================
# HTTP Endpoints for Streamable Transport
# =============================================================================


@mcp.custom_route("/health", methods=["GET"])
async def health_check(request: Request) -> JSONResponse:  # noqa: ARG001
    """Health check endpoint for monitoring and load balancers."""
    return JSONResponse({"status": "healthy", "service": "play-store-mcp"})


def _env_token(name: str) -> str | None:
    """Read a secret token from the environment, ignoring surrounding whitespace.

    Tokens often come from ``$(cat file)`` or k8s secrets with a trailing newline;
    an unstripped token could never match and the server would give no hint why.
    """
    value = (os.environ.get(name) or "").strip()
    return value or None


def _bearer_matches(header_value: bytes, token: str) -> bool:
    """Constant-time check of an ``Authorization`` header against ``token``.

    The scheme is case-insensitive (RFC 7235) and surrounding whitespace is
    ignored. Works on bytes so non-ASCII header bytes give a clean mismatch.
    """
    scheme, _, value = header_value.strip().partition(b" ")
    if scheme.lower() != b"bearer":
        return False
    return secrets.compare_digest(value.strip(), token.encode("utf-8"))


def _authorize_credentials_request(request: Request) -> JSONResponse | None:
    """Authorize a POST to the /credentials management endpoint.

    If PLAY_STORE_MCP_ADMIN_TOKEN is set, an ``Authorization: Bearer <token>``
    header matching it (constant-time comparison) is required, and the request
    is accepted from any host. This is the correct mode behind a reverse proxy,
    where ``request.client.host`` is the proxy address and cannot be trusted as
    a "localhost" signal.

    If no admin token is configured but PLAY_STORE_MCP_AUTH_TOKEN is, that token
    is required instead: a loopback peer is NOT proof of a local caller when the
    server sits behind a same-host tunnel or proxy (cloudflared, ngrok, ssh -R).

    Only when neither token is configured does the endpoint fall back to accepting
    loopback (localhost) peers only — the historical behavior.

    Returns an error ``JSONResponse`` if the request is not authorized, else None.
    """
    required_token = _env_token("PLAY_STORE_MCP_ADMIN_TOKEN") or _env_token(
        "PLAY_STORE_MCP_AUTH_TOKEN"
    )
    if required_token:
        # Compare as bytes: Starlette decodes header values as latin-1, so encode
        # back to the raw bytes; a crafted header gives a clean 401, never a 500.
        provided = request.headers.get("authorization", "").encode("latin-1", errors="replace")
        if not _bearer_matches(provided, required_token):
            return JSONResponse(
                {"success": False, "error": "Missing or invalid admin token"},
                status_code=401,
            )
        return None

    # No admin token configured: only allow loopback peers.
    client_host = request.client.host if request.client else None
    try:
        is_loopback = client_host is not None and ipaddress.ip_address(client_host).is_loopback
    except ValueError:
        is_loopback = False
    if not is_loopback:
        return JSONResponse(
            {
                "success": False,
                "error": (
                    "This endpoint is only accessible from localhost. Set "
                    "PLAY_STORE_MCP_ADMIN_TOKEN and send an 'Authorization: Bearer' header "
                    "to allow authenticated access (required when running behind a proxy, "
                    "where the peer address is the proxy and not the real client)."
                ),
            },
            status_code=403,
        )
    return None


def _parse_base64_credentials_payload(
    credentials_base64: str,
) -> tuple[PlayStoreClient | None, JSONResponse | None]:
    """Decode a base64-encoded service account JSON payload into a new client.

    Returns (client, None) on success, or (None, error_response) on failure.
    """
    try:
        decoded = base64.b64decode(credentials_base64).decode("utf-8")
        credentials_dict = json.loads(decoded)
    except (binascii.Error, UnicodeDecodeError) as e:
        return None, JSONResponse(
            {"success": False, "error": f"Invalid base64 encoding: {e}"},
            status_code=400,
        )
    except json.JSONDecodeError:
        return None, JSONResponse(
            {"success": False, "error": "Invalid JSON in base64-decoded credentials"},
            status_code=400,
        )
    return PlayStoreClient(credentials_json=credentials_dict), None


def _parse_inline_credentials_payload(
    credentials: Any,
) -> tuple[PlayStoreClient | None, JSONResponse | None]:
    """Parse an inline ``credentials`` value (JSON string or object) into a new client.

    Returns (client, None) on success, or (None, error_response) on failure.
    """
    if isinstance(credentials, str):
        # Validate it's valid JSON
        try:
            json.loads(credentials)
        except json.JSONDecodeError:
            return None, JSONResponse(
                {"success": False, "error": "Invalid JSON in credentials string"},
                status_code=400,
            )
        return PlayStoreClient(credentials_json=credentials), None
    if isinstance(credentials, dict):
        return PlayStoreClient(credentials_json=credentials), None
    return None, JSONResponse(
        {"success": False, "error": "credentials must be a string or object"},
        status_code=400,
    )


def _verify_credentials_live(client: PlayStoreClient) -> None:
    """Prove the key works by minting an access token before it replaces the shared clients.

    ``_get_service()`` only runs ``build()`` against the static discovery document —
    no network call — so a well-formed but revoked / disabled / wrong-project key
    would otherwise be accepted and swapped in over working credentials.
    Raises PlayStoreClientError when Google rejects the key.
    """
    credentials = client._credentials
    if credentials is None:  # _get_service was stubbed (unit tests); nothing to refresh
        return
    import google.auth.exceptions  # noqa: PLC0415 - local: only needed on this admin path
    import google.auth.transport.requests  # noqa: PLC0415

    try:
        credentials.refresh(google.auth.transport.requests.Request())
    except google.auth.exceptions.GoogleAuthError as e:
        raise PlayStoreClientError(f"Google rejected the credentials: {type(e).__name__}") from e


def _parse_credentials_request_body(
    body: Any,
) -> tuple[PlayStoreClient | None, JSONResponse | None]:
    """Parse a /credentials POST body into a new ``PlayStoreClient``.

    Returns (client, None) on success, or (None, error_response) on failure.
    """
    if not isinstance(body, dict):
        return None, JSONResponse(
            {"success": False, "error": "Request body must be a JSON object"},
            status_code=400,
        )
    credentials = body.get("credentials")
    credentials_base64 = body.get("credentials_base64")

    if not credentials and not credentials_base64:
        return None, JSONResponse(
            {
                "success": False,
                "error": "Missing 'credentials' or 'credentials_base64' in request body",
            },
            status_code=400,
        )

    if credentials_base64:
        return _parse_base64_credentials_payload(credentials_base64)
    return _parse_inline_credentials_payload(credentials)


@mcp.custom_route("/credentials", methods=["POST"])
async def update_credentials(request: Request) -> JSONResponse:
    """Update Google Play Store credentials via HTTP POST.

    Management endpoint - restricted to localhost only.

    This endpoint allows local clients to provide credentials when using
    streamable-http transport. Accepts JSON credentials in the request body.

    Request body should be one of:
    - {"credentials": {...}} - Service account JSON object
    - {"credentials": "..."} - Service account JSON string
    - {"credentials_base64": "..."} - Base64-encoded service account JSON

    Returns:
        JSON response with success status
    """
    # Management endpoint: authorize by admin token (if configured) or localhost.
    auth_error = _authorize_credentials_request(request)
    if auth_error is not None:
        return auth_error

    try:
        body = await request.json()

        new_client, parse_error = _parse_credentials_request_body(body)
        if parse_error is not None:
            return parse_error

        if (
            new_client is None
        ):  # pragma: no cover - defensive; branches above always assign or return
            return JSONResponse(
                {"success": False, "error": "No credentials could be parsed from the request"},
                status_code=400,
            )

        # Validate credentials by attempting to build the service. This does
        # blocking network I/O, so run it off the event loop.
        try:
            await asyncio.to_thread(new_client._get_service)
            await asyncio.to_thread(_verify_credentials_live, new_client)
        except PlayStoreClientError:
            logger.warning("Credential validation failed for /credentials request")
            return JSONResponse(
                {"success": False, "error": "Invalid credentials"},
                status_code=401,
            )

        # Replace every cached client, not just the Play one. Rotation is often
        # a response to a leaked key, so any client left holding the previous
        # credentials would keep using the compromised key until restart.
        rotated = new_client._credentials_json
        _shared_state["client"] = new_client
        _shared_state["crashlytics_client"] = CrashlyticsClient(credentials_json=rotated)
        _shared_state["reporting_client"] = ReportingClient(credentials_json=rotated)
        _shared_state["bigquery_client"] = BigQueryClient(credentials_json=rotated)
        _shared_state["remote_config_client"] = RemoteConfigClient(credentials_json=rotated)
        _shared_state["analytics_client"] = AnalyticsDataClient(credentials_json=rotated)
        _shared_state["gcs_reports_client"] = GcsReportsClient(credentials_json=rotated)
        for key, client_class in _NEW_API_CLIENTS.items():
            _shared_state[key] = client_class(credentials_json=rotated)  # type: ignore[literal-required]
        _shared_state["credentials_updated"] = True

        logger.info("Credentials updated successfully via HTTP endpoint")

        return JSONResponse(
            {"success": True, "message": "Credentials updated successfully"},
            status_code=200,
        )

    except json.JSONDecodeError:
        return JSONResponse(
            {"success": False, "error": "Invalid JSON in request body"},
            status_code=400,
        )
    except Exception:
        logger.exception("Error updating credentials")
        return JSONResponse(
            {"success": False, "error": "Internal server error"},
            status_code=500,
        )


# =============================================================================
# Entry Point
# =============================================================================


def _dns_rebinding_disabled() -> bool:
    """Return True when DNS-rebinding (Host-header) protection is disabled."""
    return bool(os.environ.get("PLAY_STORE_MCP_DISABLE_DNS_REBINDING"))


def _is_wildcard_bind(host: str) -> bool:
    """Return True if host binds all interfaces (unspecified address) or is unset."""
    if not host:
        return True
    try:
        return ipaddress.ip_address(host).is_unspecified
    except ValueError:
        return False


def _is_loopback_bind(host: str) -> bool:
    """Return True if host only binds a loopback interface (reachable from this machine only)."""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        # Unset, wildcard-like or arbitrary hostnames may resolve to a routable
        # interface; treat them as network-exposed.
        return False


def _allow_unauthenticated() -> bool:
    """Return True when the operator explicitly opted out of HTTP bearer-token auth."""
    return os.environ.get("PLAY_STORE_MCP_ALLOW_UNAUTHENTICATED", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


# Paths served without the MCP bearer token: /health for load balancers and the
# Docker HEALTHCHECK, and /credentials, which enforces its own authorization
# (PLAY_STORE_MCP_ADMIN_TOKEN in the same Authorization header, else loopback-only).
_AUTH_EXEMPT_PATHS = frozenset({"/health", "/credentials"})


class _BearerTokenAuthMiddleware:
    """Pure-ASGI middleware requiring ``Authorization: Bearer <token>`` on HTTP requests.

    Pure ASGI (not BaseHTTPMiddleware) so streaming SSE responses are not buffered.
    The comparison is constant-time and done on bytes, mirroring
    _authorize_credentials_request.
    """

    def __init__(self, app: Any, token: str) -> None:
        self.app = app
        self._token = token

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        kind = scope["type"]
        if kind not in ("http", "websocket") or (
            kind == "http" and scope.get("path", "") in _AUTH_EXEMPT_PATHS
        ):
            # lifespan (and any future non-request scope) passes through.
            await self.app(scope, receive, send)
            return
        provided = b""
        for name, value in scope.get("headers", []):
            if name.lower() == b"authorization":
                provided = value
                break
        if provided and _bearer_matches(provided, self._token):
            await self.app(scope, receive, send)
            return
        if kind == "websocket":
            # Fail closed: reject the handshake (policy violation) without a token.
            await send({"type": "websocket.close", "code": 1008})
            return
        response = JSONResponse(
            {"success": False, "error": "Missing or invalid bearer token"},
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
        )
        await response(scope, receive, send)


def _run_http(transport: str, host: str, port: int) -> None:
    """Serve a network transport with bearer-token auth and DNS-rebinding protection.

    If PLAY_STORE_MCP_AUTH_TOKEN is set, every HTTP request (except /health and
    /credentials, see _AUTH_EXEMPT_PATHS) must carry ``Authorization: Bearer
    <token>``. Binding a non-loopback address without a token refuses to start
    unless PLAY_STORE_MCP_ALLOW_UNAUTHENTICATED is set, since every tool
    (refund_order, deploy_app, ...) runs with the server's service account.

    fastmcp has no constructor-level transport security; we attach Starlette
    TrustedHostMiddleware (which is exactly Host-header validation) unless
    PLAY_STORE_MCP_DISABLE_DNS_REBINDING is set.

    Downloads are always confined to a base directory by the client (defaulting
    to the working directory when PLAY_STORE_MCP_DOWNLOAD_DIR is unset), so a
    network transport is safe to start either way. When the variable is unset we
    only warn — a network-exposed deployment should point it at a writable
    directory to control where APK/AAB downloads land, rather than defaulting to
    the process working directory (which may be read-only on some hosts).
    """
    if not os.environ.get("PLAY_STORE_MCP_DOWNLOAD_DIR"):
        logger.warning(
            "PLAY_STORE_MCP_DOWNLOAD_DIR is not set; APK/AAB downloads will be confined to "
            "the server's working directory. Set it to a writable directory to control where "
            "downloads are written on a network-exposed deployment.",
            transport=transport,
        )
    admin_token = _env_token("PLAY_STORE_MCP_ADMIN_TOKEN")
    if admin_token and len(admin_token) < _MIN_ADMIN_TOKEN_LENGTH:
        logger.warning(
            "PLAY_STORE_MCP_ADMIN_TOKEN is shorter than recommended; a weak token makes "
            "the /credentials endpoint's Bearer-token check easier to brute-force. Use a "
            "long random value, e.g. `openssl rand -hex 32`.",
            token_length=len(admin_token),
            recommended_minimum=_MIN_ADMIN_TOKEN_LENGTH,
        )
    # Marks the process as serving remote callers: uploads then require
    # PLAY_STORE_MCP_UPLOAD_DIR (see PlayStoreClient._confine_upload_path).
    os.environ["PLAY_STORE_MCP_HTTP_MODE"] = "1"
    auth_token = _env_token("PLAY_STORE_MCP_AUTH_TOKEN")
    if not auth_token and not _is_loopback_bind(host):
        if not _allow_unauthenticated():
            message = (
                f"Refusing to serve {transport} on non-loopback host {host!r} without "
                "authentication: anyone who can reach the port could call every tool with "
                "the server's service account. Set PLAY_STORE_MCP_AUTH_TOKEN (e.g. "
                "`openssl rand -hex 32`) and send 'Authorization: Bearer <token>', or set "
                "PLAY_STORE_MCP_ALLOW_UNAUTHENTICATED=1 if an authenticating proxy fronts "
                "this server, or if it holds no server-side credentials and callers supply "
                "their own via X-Google-Credentials."
            )
            logger.error(message, host=host, transport=transport)
            raise SystemExit(message)
        logger.warning(
            "Serving without authentication on a non-loopback host "
            "(PLAY_STORE_MCP_ALLOW_UNAUTHENTICATED is set)",
            host=host,
        )
    if auth_token and len(auth_token) < _MIN_ADMIN_TOKEN_LENGTH:
        logger.warning(
            "PLAY_STORE_MCP_AUTH_TOKEN is shorter than recommended; use a long random "
            "value, e.g. `openssl rand -hex 32`.",
            token_length=len(auth_token),
            recommended_minimum=_MIN_ADMIN_TOKEN_LENGTH,
        )
    middleware: list[Middleware] = []
    if not _dns_rebinding_disabled():
        allowed = ["localhost", "127.0.0.1", "[::1]"]
        if _is_wildcard_bind(host):
            # Wildcard bind: the reachable Host header is unknown, so protection
            # stays localhost-only. Remote deployments should terminate at a
            # reverse proxy and set PLAY_STORE_MCP_DISABLE_DNS_REBINDING.
            logger.warning(
                "DNS-rebinding protection allows only localhost on a wildcard bind; "
                "set PLAY_STORE_MCP_DISABLE_DNS_REBINDING=1 for remote access behind a proxy",
                host=host,
            )
        else:
            allowed.append(host)
        middleware.append(Middleware(TrustedHostMiddleware, allowed_hosts=allowed))
    if auth_token:
        middleware.append(Middleware(_BearerTokenAuthMiddleware, token=auth_token))
    # transport is constrained to the non-stdio argparse choices ("sse" /
    # "streamable-http"), both valid http_app transports; argparse types it as str.
    app = mcp.http_app(transport=transport, middleware=middleware)  # type: ignore[arg-type]
    uvicorn.run(app, host=host, port=port)


def main(argv: list[str] | None = None) -> None:
    """Run the Play Store MCP Server, or the command named by the first argument."""
    arguments = sys.argv[1:] if argv is None else argv
    if arguments[:1] == ["doctor"]:
        raise SystemExit(doctor.main(arguments[1:]))
    if arguments[:1] == ["admob-login"]:
        raise SystemExit(admob_auth.main(arguments[1:]))
    parser = argparse.ArgumentParser(
        description="Play Store MCP Server",
        epilog=(
            "Run 'play-store-mcp doctor' to check credentials and API access, and "
            "'play-store-mcp admob-login' to sign in to AdMob."
        ),
    )
    parser.add_argument("--version", action="version", version=f"play-store-mcp {__version__}")
    parser.add_argument(
        "--transport",
        choices=["stdio", "sse", "streamable-http"],
        default=os.environ.get("MCP_TRANSPORT", "stdio"),
        help="Transport protocol (default: stdio, or set MCP_TRANSPORT env var)",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("MCP_HOST", "127.0.0.1"),
        help="Host to bind to for network transports (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("MCP_PORT", "8000")),
        help="Port to bind to for network transports (default: 8000)",
    )
    parser.add_argument(
        "--credentials",
        default=os.environ.get("GOOGLE_PLAY_STORE_CREDENTIALS"),
        help="Path to service account JSON key or JSON content (default: GOOGLE_PLAY_STORE_CREDENTIALS env var)",
    )
    parser.add_argument(
        "--allow-writes",
        action="store_true",
        help="Enable tools that change data (or set PLAY_STORE_MCP_ALLOW_WRITES=1; default: off)",
    )
    parser.add_argument(
        "--read-only",
        action="store_true",
        help=(
            "Keep write operations disabled even if they are allowed elsewhere "
            "(or set PLAY_STORE_MCP_READ_ONLY=1)"
        ),
    )
    parser.add_argument(
        "--auth-token",
        default=None,
        help=(
            "Require 'Authorization: Bearer <token>' on network transports "
            "(prefer the PLAY_STORE_MCP_AUTH_TOKEN env var; CLI args are visible in ps)"
        ),
    )
    parser.add_argument(
        "--allow-unauthenticated",
        action="store_true",
        default=False,
        help=(
            "Allow a non-loopback bind without an auth token, e.g. behind an "
            "authenticating proxy (or set PLAY_STORE_MCP_ALLOW_UNAUTHENTICATED=1)"
        ),
    )
    args = parser.parse_args(arguments)

    if args.credentials:
        os.environ["GOOGLE_PLAY_STORE_CREDENTIALS"] = args.credentials
    if args.auth_token is not None:
        if not args.auth_token.strip():
            parser.error("--auth-token was given an empty value (auth would silently stay off)")
        os.environ["PLAY_STORE_MCP_AUTH_TOKEN"] = args.auth_token.strip()
    if args.allow_unauthenticated:
        os.environ["PLAY_STORE_MCP_ALLOW_UNAUTHENTICATED"] = "1"

    writes_allowed = args.allow_writes or _env_allow_writes()
    set_read_only(args.read_only or _env_read_only() or not writes_allowed)

    logger.info(
        "Starting Play Store MCP Server",
        transport=args.transport,
        host=args.host if args.transport != "stdio" else None,
        port=args.port if args.transport != "stdio" else None,
        read_only=READ_ONLY,
    )

    if args.transport == "stdio":
        mcp.run(transport="stdio")
    else:
        _run_http(args.transport, args.host, args.port)


if __name__ == "__main__":
    main()
