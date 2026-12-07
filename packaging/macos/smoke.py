"""Smoke-test a built play-store-mcp binary over stdio, without credentials.

Usage: python packaging/macos/smoke.py <path-to-binary>

Checks that the binary starts an MCP server, lists the classic tool surface,
dispatches a read tool call (which must fail cleanly with the
missing-credentials message, proving the call reached the server code), that
read-only mode blocks a write tool, and that code-mode exposes its three
meta-tools. Every step has a timeout.

The server runs isolated from this machine's credentials: an empty temporary
directory is its HOME, gcloud config dir, TMPDIR (so a killed onefile binary's
unpack directory is cleaned up too) and working directory (so no .env or key
file in the repo is picked up), and the GCE metadata server probe is disabled.

Exit status: 0 all checks passed, 1 a check failed, 2 usage error.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

import anyio
from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from mcp.shared.exceptions import MCPError

MIN_TOOLS = 100
CODE_MODE_TOOLS = {"search", "get_schema", "execute"}
INIT_TIMEOUT_S = 60.0  # first launch unpacks the onefile archive
CALL_TIMEOUT_S = 30.0
TOTAL_TIMEOUT_S = 180.0
READ_ONLY_MARKER = "read-only mode"
NO_CREDENTIALS_MARKER = "No credentials"

# What a broken binary or a dead server can raise through the MCP client:
# protocol/connection errors, a failed spawn, client-side runtime errors and
# task-group failures wrapping any of those.
_SERVER_FAILURES: tuple[type[BaseException], ...] = (
    MCPError,
    anyio.ClosedResourceError,
    anyio.BrokenResourceError,
    anyio.EndOfStream,
    OSError,
    RuntimeError,
    ValueError,
    ExceptionGroup,
)


def _env(code_mode: str, home: str) -> dict[str, str]:
    # Deliberately no GOOGLE_* variables, an empty HOME / gcloud config and no
    # metadata server, so Application Default Credentials cannot be found:
    # the smoke test must not need (or touch) a key.
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": home,
        "CLOUDSDK_CONFIG": str(Path(home) / "gcloud"),
        "TMPDIR": home,
        "NO_GCE_CHECK": "True",
        "CODE_MODE": code_mode,
        "PLAY_STORE_MCP_READ_ONLY": "1",
    }


def _client(binary: str, code_mode: str, home: str) -> Client:
    transport = StdioTransport(
        command=binary,
        args=["--transport", "stdio"],
        env=_env(code_mode, home),
        cwd=home,
        keep_alive=False,  # the server exits with the client, before HOME is removed
    )
    return Client(transport, timeout=CALL_TIMEOUT_S, init_timeout=INIT_TIMEOUT_S)


def _text(result: object) -> str:
    content = getattr(result, "content", None) or []
    return getattr(content[0], "text", "") if content else ""


def _blocked_by_read_only(result: object) -> bool:
    """True if a tool result is the server's read-only refusal.

    Either a tool error, or a structured ``{"error": "...read-only mode..."}``
    result (this server's convention), mentioning read-only mode. A success
    that merely mentions read-only mode elsewhere does not count.
    """
    text = _text(result)
    if getattr(result, "is_error", False):
        return READ_ONLY_MARKER in text
    data = getattr(result, "structured_content", None)
    if data is None:
        try:
            data = json.loads(text)
        except ValueError:
            return False
    if isinstance(data, dict) and set(data) == {"result"}:
        data = data["result"]
    error = data.get("error") if isinstance(data, dict) else None
    return isinstance(error, str) and READ_ONLY_MARKER in error


async def _check_classic(binary: str, home: str, errors: list[str], version: str | None) -> None:
    started = time.perf_counter()
    async with _client(binary, "0", home) as client:
        ready = time.perf_counter() - started
        reported = client.server_info.version if client.server_info else None
        if version is not None and reported != version:
            errors.append(f"expected version {version}, the server reports {reported}")
        tools = await client.list_tools()
        if len(tools) < MIN_TOOLS:
            errors.append(f"expected >= {MIN_TOOLS} tools, got {len(tools)}")

        result = await client.call_tool(
            "validate_package_name", {"package_name": "com.example.app"}, raise_on_error=False
        )
        text = _text(result)
        if not result.is_error or NO_CREDENTIALS_MARKER not in text:
            errors.append(f"tool dispatch did not reach the server: {text[:200]!r}")

        result = await client.call_tool(
            "reply_to_review",
            {"package_name": "com.example.app", "review_id": "smoke", "reply_text": "smoke"},
            raise_on_error=False,
        )
        if not _blocked_by_read_only(result):
            errors.append(f"read-only mode did not block a write tool: {_text(result)[:200]!r}")
    print(f"classic surface: {len(tools)} tools, ready in {ready:.2f}s")


async def _check_code_mode(binary: str, home: str, errors: list[str]) -> None:
    async with _client(binary, "1", home) as client:
        names = {t.name for t in await client.list_tools()}
    if names != CODE_MODE_TOOLS:
        errors.append(f"code-mode tools {sorted(names)} != {sorted(CODE_MODE_TOOLS)}")
    print(f"code-mode surface: {sorted(names)}")


async def _check(binary: str, version: str | None) -> list[str]:
    errors: list[str] = []
    with tempfile.TemporaryDirectory(prefix="play-store-mcp-smoke-") as home:
        await _check_classic(binary, home, errors, version)
        await _check_code_mode(binary, home, errors)
    return errors


def run(
    binary: str, total_timeout: float = TOTAL_TIMEOUT_S, version: str | None = None
) -> list[str]:
    """Run every check; return the failures (empty list means the binary is good).

    With ``version``, a server that reports another one fails too.
    """
    if not Path(binary).is_file() or not os.access(binary, os.X_OK):
        return [f"not an executable file: {binary}"]
    try:
        return asyncio.run(asyncio.wait_for(_check(binary, version), timeout=total_timeout))
    except TimeoutError:
        return [f"timed out after {total_timeout:.0f}s"]
    except _SERVER_FAILURES as exc:
        return [f"server failed: {type(exc).__name__}: {exc}"]


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    errors = run(args[0])
    for err in errors:
        print(f"SMOKE FAIL: {err}", file=sys.stderr)
    if not errors:
        print("SMOKE OK")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
