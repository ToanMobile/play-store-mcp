"""``play-store-mcp doctor``: check credentials and access to each API.

Sends only GET requests, plus the token requests that authorize them. Prints the service account's e-mail address, which is
what has to be invited in Play Console, and never any key material.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from typing import TYPE_CHECKING, Any

import structlog

from play_store_mcp import admob_auth
from play_store_mcp.admob_client import AdmobClient
from play_store_mcp.client import _NETWORK_ERRORS, SCOPES, PlayStoreClient, PlayStoreClientError
from play_store_mcp.credentials import load_service_account_credentials
from play_store_mcp.default_package import DEFAULT_PACKAGE_ENV, configured_package
from play_store_mcp.gcs_reports_client import BUCKET_ENV, GcsReportsClient
from play_store_mcp.reporting_client import ReportingClient

if TYPE_CHECKING:
    from collections.abc import Callable

OK, FAIL, SKIP = "ok", "fail", "skip"
_MARKS = {OK: "[ OK ]", FAIL: "[FAIL]", SKIP: "[SKIP]"}
# ValueError: a key with missing fields or a damaged private key.
_ERRORS: tuple[type[Exception], ...] = (PlayStoreClientError, ValueError, *_NETWORK_ERRORS)
_MAX_LISTED_APPS = 10

Result = tuple[str, str]


def _check_credentials() -> Result:
    credentials = load_service_account_credentials(
        credentials_json=os.environ.get("GOOGLE_PLAY_STORE_CREDENTIALS"),
        credentials_path=os.environ.get("GOOGLE_APPLICATION_CREDENTIALS"),
        scopes=SCOPES,
        api_label="Play Developer API",
    )
    return OK, f"service account {credentials.service_account_email}"


def _check_reporting(package: str | None) -> Result:
    found = ReportingClient().search_apps(max_results=1000)
    names = [str(app.get("packageName")) for app in found["apps"] if app.get("packageName")]
    if not names:
        return FAIL, (
            "the API answers but lists no app: invite the service account in Play Console > "
            "Users and permissions with 'View app information'"
        )
    if package and package not in names and not found["truncated"]:
        return FAIL, f"no access to {package}; visible apps: {_listed(names)}"
    return OK, f"{len(names)} app(s) visible: {_listed(names)}"


def _listed(names: list[str]) -> str:
    more = len(names) - _MAX_LISTED_APPS
    return ", ".join(names[:_MAX_LISTED_APPS]) + (f" and {more} more" if more > 0 else "")


def _check_publisher(package: str | None) -> Result:
    if not package:
        return SKIP, f"pass --package or set {DEFAULT_PACKAGE_ENV} to check an app"
    client = PlayStoreClient()
    try:
        client.get_reviews(package, max_results=1)
    except PlayStoreClientError as e:
        # Reviews can be refused to an account that may use everything else.
        try:
            client.list_track_releases(package, "production")
        except _ERRORS:
            raise e from None
        return OK, f"can read releases of {package}, but not its reviews: {e}"
    return OK, f"can read {package}"


def _check_bucket(bucket: str | None) -> Result:
    if not bucket and not os.environ.get(BUCKET_ENV, "").strip():
        return SKIP, (
            f"pass --bucket or set {BUCKET_ENV} (Play Console > Download reports > Copy Cloud "
            "Storage URI) for installs, ratings history, Store visitors and earnings"
        )
    result = GcsReportsClient().check_access(bucket)
    if not result["ok"]:
        errors = [d["error"] for d in result.get("directories", {}).values() if d.get("error")]
        detail = result.get("error") or result.get("note") or (errors or ["not readable"])[0]
        return FAIL, " ".join(str(part) for part in (detail, result.get("hint")) if part)
    blocked = sorted(name for name, entry in result["directories"].items() if entry.get("error"))
    return OK, "readable" + (f"; no access to {', '.join(blocked)}" if blocked else "")


def _check_admob() -> Result:
    if not admob_auth.is_configured():
        return SKIP, f"optional; run '{admob_auth.LOGIN_COMMAND}' for ad revenue"
    ids = [str(a.get("publisherId")) for a in AdmobClient().list_accounts()["accounts"]]
    if not ids:
        return FAIL, "the signed-in Google account has no AdMob account; sign in with another one"
    access = "read and change" if admob_auth.allows_writes() else "read"
    return OK, f"can {access} {_listed(ids)}"


def _run(check: Callable[[], Result]) -> Result:
    try:
        return check()
    except _ERRORS as e:
        return FAIL, str(e) or type(e).__name__


def run_checks(package: str | None, bucket: str | None) -> list[dict[str, str]]:
    """Run every check; after a credentials failure the Play checks are skipped."""
    checks: list[tuple[str, Callable[[], Result]]] = [
        ("Credentials", _check_credentials),
        ("Reporting API (vitals)", lambda: _check_reporting(package)),
        ("Publisher API", lambda: _check_publisher(package)),
        ("Bulk reports bucket", lambda: _check_bucket(bucket)),
    ]
    results: list[dict[str, str]] = []
    for name, check in checks:
        if results and results[0]["status"] == FAIL:
            status, detail = SKIP, "needs working credentials"
        else:
            status, detail = _run(check)
        results.append({"check": name, "status": status, "detail": detail})
    status, detail = _run(_check_admob)  # has its own sign-in
    results.append({"check": "AdMob", "status": status, "detail": detail})
    return results


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="play-store-mcp doctor",
        description="Check the service account and its access to each Google Play API.",
    )
    parser.add_argument("--package", help=f"App to check (default: {DEFAULT_PACKAGE_ENV})")
    parser.add_argument("--bucket", help=f"Bulk reports bucket (default: {BUCKET_ENV})")
    parser.add_argument("--json", action="store_true", help="Print the results as JSON")
    return parser


def main(argv: list[str]) -> int:
    """Run the command; returns the process exit code (1 if any check failed)."""
    args = _parser().parse_args(argv)
    # The clients log each failure with a traceback; the report says it in a line.
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.CRITICAL))
    invalid_default = not configured_package() and os.environ.get(DEFAULT_PACKAGE_ENV, "").strip()
    results = run_checks(args.package or configured_package(), args.bucket)
    if invalid_default:
        detail = f"{DEFAULT_PACKAGE_ENV} is not a package name, so it is ignored"
        results.append({"check": "Default package", "status": FAIL, "detail": detail})
    failed = any(result["status"] == FAIL for result in results)
    if args.json:
        report: dict[str, Any] = {"ok": not failed, "checks": results}
        sys.stdout.write(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    else:
        for result in results:
            sys.stdout.write(f"{_MARKS[result['status']]} {result['check']}: {result['detail']}\n")
    return 1 if failed else 0
