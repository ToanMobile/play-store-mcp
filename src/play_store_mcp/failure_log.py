"""Opt-in log of failed tool calls.

MCP clients record that a tool call completed, not what it answered, so a tool
that returns ``{"error": ...}`` looks like a success in every client log. When
``PLAY_STORE_MCP_FAILURE_LOG`` is on, this middleware appends each failed call
to a JSON-lines file. It sits above the tools, so it also sees argument
validation failures and, with code-mode on, the inner calls made by ``execute``.

Ported from lusky3/play-store-mcp (MIT, #191), with these changes: list results
and ``ok: false`` are recognised, every value below a secret-named argument is
removed from the error text, an existing file is made private, and code-mode
source is never written.
"""

from __future__ import annotations

import builtins
import contextlib
import json
import os
import re
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog
from fastmcp.server.middleware import Middleware

if TYPE_CHECKING:
    import mcp.types as mt
    from fastmcp.server.middleware import CallNext, MiddlewareContext
    from fastmcp.tools import ToolResult

if sys.platform != "win32":
    import fcntl

logger = structlog.get_logger(__name__)

ENABLE_ENV = "PLAY_STORE_MCP_FAILURE_LOG"
PATH_ENV = "PLAY_STORE_MCP_FAILURE_LOG_PATH"

MAX_BYTES = 5 * 1024 * 1024
MAX_STRING = 500
MAX_ERROR = 2000
MAX_ITEMS = 20
MAX_DEPTH = 5
# Secrets at least this long are removed wherever they occur in an error.
_MIN_SUBSTRING = 8

# Argument names are compared lowercased with separators removed, so
# purchase_token, purchaseToken and PURCHASE-TOKEN all match "token".
_SECRET_MARKERS = (
    "token",
    "secret",
    "password",
    "passwd",
    "credential",
    "apikey",
    "privatekey",
    "accesskey",
    "authorization",
    # Tester and user addresses are personal data, not needed to debug a failure.
    "email",
)
_REDACTED = "[redacted]"
# Code-mode's ``execute`` takes its program in this argument. The program holds
# the inner calls' arguments as literals, where names cannot be matched.
_CODE_ARGUMENT = "code"
_OMITTED = "[omitted: the text can quote the program]"
# pydantic: "[type=..., input_value=<repr, shortened>, input_type=str]"
_INPUT_ECHO_RE = re.compile(r"input_value=.*?(?=, input_type=\w+\])", re.DOTALL)
# Purchase tokens sit in the URL that Google's errors echo.
_URL_TOKEN_RE = re.compile(r"(/tokens/|[?&](?:access_|page)?token=)[^/:?&\s\"'<>]+", re.IGNORECASE)


def redact_url_tokens(text: str) -> str:
    """``text`` without the purchase, access and page tokens in its URLs."""
    return _URL_TOKEN_RE.sub(rf"\1{_REDACTED}", text)


def enabled() -> bool:
    """Return True if PLAY_STORE_MCP_FAILURE_LOG is set to a truthy value (default off)."""
    return os.environ.get(ENABLE_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def log_path() -> Path:
    """Return the configured log path, else $XDG_STATE_HOME (or ~/.local/state)."""
    configured = os.environ.get(PATH_ENV, "").strip()
    if configured:
        return Path(configured).expanduser()
    state_home = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(state_home) if state_home else Path.home() / ".local" / "state"
    return base / "play-store-mcp" / "tool-failures.jsonl"


def _is_secret(key: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]", "", key.lower())
    return any(marker in normalized for marker in _SECRET_MARKERS)


def _sanitize(value: Any, depth: int = 0) -> Any:
    """Redact secret-named keys and truncate long values, recursively."""
    if depth > MAX_DEPTH:
        return "[truncated: nested too deeply]"
    if isinstance(value, dict):
        return {
            str(key): _REDACTED if _is_secret(str(key)) else _sanitize(item, depth + 1)
            for key, item in value.items()
        }
    if isinstance(value, list | tuple):
        items = [_sanitize(item, depth + 1) for item in value[:MAX_ITEMS]]
        if len(value) > MAX_ITEMS:
            items.append(f"[{len(value) - MAX_ITEMS} more items]")
        return items
    if value is None or isinstance(value, bool | int | float):
        return value
    return redact_url_tokens(_truncate(str(value), MAX_STRING))


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else f"{text[:limit]}...[{len(text) - limit} more chars]"


def _loggable_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    """Sanitized arguments, with code-mode source replaced by its length."""
    code = arguments.get(_CODE_ARGUMENT)
    if isinstance(code, str):
        arguments = {**arguments, _CODE_ARGUMENT: f"[source omitted: {len(code)} chars]"}
    cleaned: dict[str, Any] = _sanitize(arguments)
    return cleaned


def _secret_values(value: Any, *, secret: bool = False) -> list[str]:
    """Every string and number held, at any depth, below a secret-named argument."""
    if isinstance(value, dict):
        pairs = [(item, secret or _is_secret(str(key))) for key, item in value.items()]
    elif isinstance(value, list | tuple):
        pairs = [(item, secret) for item in value]
    elif secret and isinstance(value, str | int | float) and not isinstance(value, bool):
        return [str(value)]
    else:
        return []
    return [found for item, is_secret in pairs for found in _secret_values(item, secret=is_secret)]


def _code_error(text: str) -> str:
    """What can be said about a failed code-mode program without quoting it.

    The text can hold any part of the program or a value computed from it. The
    inner tool calls are logged on their own, with their arguments redacted, so
    only the name of a built-in exception is kept.
    """
    for name in re.findall(r"\b[A-Z][A-Za-z]+\b", text):
        builtin = getattr(builtins, name, None)
        if isinstance(builtin, type) and issubclass(builtin, BaseException):
            return f"{name}: {_OMITTED}"
    return _OMITTED


def _scrub_error(text: str, arguments: dict[str, Any]) -> str:
    """Remove secret argument values from an error message, then truncate it."""
    if isinstance(arguments.get(_CODE_ARGUMENT), str):
        return _code_error(text)
    # Validation errors echo inputs shortened in the middle, which no longer
    # match the value they came from, so the echo is removed as a whole.
    text = _INPUT_ECHO_RE.sub(f"input_value={_REDACTED}", text)
    # Longest first, so a secret containing another one is removed whole.
    for secret in sorted(set(_secret_values(arguments)), key=len, reverse=True):
        if len(secret) >= _MIN_SUBSTRING:
            text = text.replace(secret, _REDACTED)
        elif secret.strip():
            # A short value is removed as a word, not from inside other words.
            text = re.sub(rf"(?<!\w){re.escape(secret)}(?!\w)", _REDACTED, text)
    return _truncate(redact_url_tokens(text), MAX_ERROR)


def _failed(content: Any) -> str | None:
    """The error a returned object reports, or None if it is not a failure."""
    if not isinstance(content, dict):
        return None
    error = content.get("error")
    if not error and content.get("success") is not False and content.get("ok") is not False:
        return None
    return str(error or content.get("message") or content.get("hint") or "reported a failure")


def _result_failure(result: ToolResult) -> tuple[str, str] | None:
    """Return (kind, error) if a tool result reports a failure, else None."""
    if result.is_error:
        return "error_result", " ".join(getattr(block, "text", "") for block in result.content)
    content = result.structured_content
    candidates: list[Any] = [content]
    if isinstance(content, dict) and set(content) == {"result"}:
        # FastMCP wraps a tool's list result as {"result": [...]}.
        inner = content["result"]
        candidates = inner if isinstance(inner, list) else [inner]
    for candidate in candidates:
        error = _failed(candidate)
        if error is not None:
            return "returned_error", error
    return None


def _needs_rotation(path: Path, extra: int) -> bool:
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return False
    return size > 0 and size + extra > MAX_BYTES


def _rotate(path: Path, extra: int) -> None:
    """Move a full log to ``<name>.1``, once, however many servers share it."""
    directory = os.open(path.parent, os.O_RDONLY) if sys.platform != "win32" else None
    try:
        if sys.platform != "win32" and directory is not None:
            fcntl.flock(directory, fcntl.LOCK_EX)
        # Another server may have rotated it while this one waited.
        if _needs_rotation(path, extra):
            with contextlib.suppress(FileNotFoundError):
                path.replace(path.with_name(path.name + ".1"))
    finally:
        if directory is not None:
            os.close(directory)


class FailureLogMiddleware(Middleware):
    """Append failed tool calls to a JSON-lines file when the failure log is enabled."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._unwritable: set[Path] = set()

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        if not enabled():
            return await call_next(context)
        params = context.message
        started = time.monotonic()
        try:
            result = await call_next(context)
        except Exception as exc:
            # FastMCP wraps a tool's own exception in ToolError; name the original.
            cause = exc.__cause__ or exc
            self._record(params, "raised", str(exc), started, error_type=type(cause).__name__)
            raise
        self._record_result(params, result, started)
        return result

    def _record_result(
        self, params: mt.CallToolRequestParams, result: ToolResult, started: float
    ) -> None:
        failure = _result_failure(result)
        if failure is not None:
            self._record(params, *failure, started)

    def _record(
        self,
        params: mt.CallToolRequestParams,
        kind: str,
        error: str,
        started: float,
        *,
        error_type: str | None = None,
    ) -> None:
        """Write one failure record. Best-effort: never breaks the tool call."""
        try:
            arguments = params.arguments or {}
            record = {
                "ts": datetime.now(UTC).isoformat(),
                "tool": params.name,
                "kind": kind,
                "error_type": error_type,
                "error": _scrub_error(error, arguments),
                "duration_ms": round((time.monotonic() - started) * 1000),
                "arguments": _loggable_arguments(arguments),
            }
            line = json.dumps(record, ensure_ascii=False, default=str) + "\n"
            self._append(log_path(), line.encode("utf-8", errors="replace"))
        except (OSError, RuntimeError, TypeError, ValueError, RecursionError) as exc:
            logger.warning("Could not record tool failure", error=type(exc).__name__)

    def _append(self, path: Path, line: bytes) -> None:
        """Append a line, rotating to ``<name>.1`` once the file would exceed MAX_BYTES."""
        with self._lock:
            if path in self._unwritable:
                return
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                if _needs_rotation(path, len(line)):
                    _rotate(path, len(line))
                # 0o600: arguments may hold app data the operator didn't mean to share.
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                with os.fdopen(fd, "ab") as fh:
                    # The mode above only applies to a file it creates.
                    if sys.platform != "win32":
                        os.fchmod(fd, 0o600)
                    fh.write(line)
            except OSError as exc:
                self._unwritable.add(path)
                logger.warning(
                    "Tool failure log is not writable; disabling it for this path",
                    path=str(path),
                    error=str(exc),
                )
