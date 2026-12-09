"""What the clients of Play Integrity, Play Games, App Distribution and Test Lab share.

Each one authenticates with the server's service account at its own scope, builds
its service from the discovery document bundled with google-api-python-client, and
sends every request through ``client._send``: retries, "may have been applied" for
a write without a clear answer, and Google's reason in the error.
"""

from __future__ import annotations

import os
import threading
from typing import Any, ClassVar

import google_auth_httplib2
import structlog
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from play_store_mcp.client import (
    _NETWORK_ERRORS,
    DEFAULT_HTTP_TIMEOUT,
    DEFAULT_UPLOAD_TIMEOUT,
    HTTP_TIMEOUT_ENV,
    UPLOAD_TIMEOUT_ENV,
    MalformedAnswerError,
    PlayStoreClientError,
    _execute_once,
    _failure_reason,
    _http_error_detail,
    _new_http,
    _outcome_unknown,
    _run_with_backoff,
    _send,
    _timeout_from_env,
    _UnknownOutcomeError,
)
from play_store_mcp.credentials import load_service_account_credentials

logger = structlog.get_logger(__name__)


class GoogleApiClient:
    """A client for one Google API, built lazily on the first call."""

    API_NAME: ClassVar[str]
    API_VERSION: ClassVar[str]
    SCOPES: ClassVar[list[str]]
    LABEL: ClassVar[str]

    def __init__(
        self,
        credentials_path: str | None = None,
        credentials_json: str | dict[str, Any] | None = None,
    ) -> None:
        self._credentials_path = credentials_path or os.environ.get(
            "GOOGLE_APPLICATION_CREDENTIALS"
        )
        self._credentials_json = credentials_json or os.environ.get("GOOGLE_PLAY_STORE_CREDENTIALS")
        self._service: Any = None
        self._credentials: Any = None
        self._upload_http: Any = None
        self._lock = threading.Lock()  # httplib2 is not thread-safe
        self._upload_lock = threading.Lock()  # an upload must not hold up other calls
        self._build_lock = threading.Lock()

    def _get_service(self) -> Any:
        if self._service is not None:
            return self._service
        with self._build_lock:
            if self._service is None:
                try:
                    # google-auth raises ValueError for a key with missing fields or a
                    # bad PEM; its message names the problem, never the key.
                    self._credentials = load_service_account_credentials(
                        credentials_json=self._credentials_json,
                        credentials_path=self._credentials_path,
                        scopes=self.SCOPES,
                        api_label=self.LABEL,
                    )
                    timeout = _timeout_from_env(HTTP_TIMEOUT_ENV, DEFAULT_HTTP_TIMEOUT)
                    http = google_auth_httplib2.AuthorizedHttp(
                        self._credentials, http=_new_http(timeout)
                    )
                    self._service = build(
                        self.API_NAME, self.API_VERSION, http=http, cache_discovery=False
                    )
                except PlayStoreClientError:
                    raise
                except Exception as e:
                    raise PlayStoreClientError(f"Failed to set up the {self.LABEL}: {e}") from e
                timeout = _timeout_from_env(UPLOAD_TIMEOUT_ENV, DEFAULT_UPLOAD_TIMEOUT)
                self._upload_http = google_auth_httplib2.AuthorizedHttp(
                    self._credentials, http=_new_http(timeout)
                )
        return self._service

    def _call(self, request: Any, what: str, *, changes: bool = False) -> Any:
        """Send ``request``; ``what`` completes "Failed to ..." in an error."""
        answer = _send(request, self._lock, what, changes=changes)
        if not isinstance(answer, dict):
            raise PlayStoreClientError(f"Failed to {what}: the answer is not an object")
        return answer

    def _upload(self, request: Any, what: str) -> Any:
        """Send a media upload once, over a transport with the long upload timeout.

        An upload is never repeated here: Google may have received it.
        """
        self._get_service()  # also builds the upload transport, under the build lock

        def send() -> Any:
            with self._upload_lock:
                return _execute_once(request, upload_http=self._upload_http)

        try:
            answer = _run_with_backoff(
                send, retry_server_errors=False, retry_connection_errors=False
            )
        except HttpError as e:
            if not _outcome_unknown(e):
                raise PlayStoreClientError(f"Failed to {what}: {_http_error_detail(e)}") from e
            raise _UnknownOutcomeError(e) from e
        except _NETWORK_ERRORS as e:
            if not _outcome_unknown(e):  # it never left this machine
                raise PlayStoreClientError(f"Failed to {what}: {_failure_reason(e)}") from e
            raise _UnknownOutcomeError(e) from e
        if not isinstance(answer, dict):
            raise _UnknownOutcomeError(MalformedAnswerError("malformed answer, not an object"))
        return answer


def page_size(max_results: int, limit: int) -> int:
    """``max_results`` if it is between 1 and ``limit``."""
    if not 1 <= max_results <= limit:
        raise PlayStoreClientError(f"max_results must be between 1 and {limit}")
    return max_results


def segment(value: str, name: str) -> str:
    """``value`` stripped, if it can be one segment of a resource name."""
    value = (value or "").strip()
    if not value or value in (".", "..") or any(c in value for c in "/?#%\\ \t\r\n"):
        raise PlayStoreClientError(f"{name} is empty or has characters that are not allowed")
    return value
