"""Smoke-test a built play-store-mcp binary over stdio, without credentials.

Usage: python packaging/macos/smoke.py <path-to-binary>

Checks that the binary starts an MCP server, lists the classic tool surface,
dispatches a read tool call (which must fail cleanly with the
missing-credentials message, proving the call reached the server code), that
read-only mode blocks a write tool, and that code-mode exposes its three
meta-tools. Every step has a timeout. The server runs with an empty temporary
HOME and gcloud config dir, so no credentials on this machine can leak in.
Exits non-zero on any failure.
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

from fastmcp import Client
from fastmcp.client.transports import StdioTransport

MIN_TOOLS = 100
CODE_MODE_TOOLS = {"search", "get_schema", "execute"}
INIT_TIMEOUT_S = 60.0  # first launch unpacks the onefile archive
CALL_TIMEOUT_S = 30.0
TOTAL_TIMEOUT_S = 180.0
READ_ONLY_MARKER = "read-only mode"


def _env(code_mode: str, home: str) -> dict[str, str]:
    # Deliberately no GOOGLE_* variables and an empty HOME / gcloud config, so
    # Application Default Credentials cannot be found: the smoke test must not
    # need (or touch) a key.
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": home,
        "CLOUDSDK_CONFIG": str(Path(home) / "gcloud"),
        "TMPDIR": tempfile.gettempdir(),
        "CODE_MODE": code_mode,
        "PLAY_STORE_MCP_READ_ONLY": "1",
    }


def _client(binary: str, code_mode: str, home: str) -> Client:
    transport = StdioTransport(
        command=binary, args=["--transport", "stdio"], env=_env(code_mode, home)
    )
    return Client(transport, timeout=CALL_TIMEOUT_S, init_timeout=INIT_TIMEOUT_S)


def _text(result: object) -> str:
    content = getattr(result, "content", None) or []
    return getattr(content[0], "text", "") if content else ""


async def _check_classic(binary: str, home: str, errors: list[str]) -> None:
    started = time.perf_counter()
    async with _client(binary, "0", home) as client:
        ready = time.perf_counter() - started
        tools = await client.list_tools()
        if len(tools) < MIN_TOOLS:
            errors.append(f"expected >= {MIN_TOOLS} tools, got {len(tools)}")

        result = await client.call_tool(
            "validate_package_name", {"package_name": "com.example.app"}, raise_on_error=False
        )
        text = _text(result)
        if not result.is_error or "No credentials" not in text:
            errors.append(f"tool dispatch did not reach the server: {text[:200]!r}")

        result = await client.call_tool(
            "reply_to_review",
            {"package_name": "com.example.app", "review_id": "smoke", "reply_text": "smoke"},
            raise_on_error=False,
        )
        text = _text(result)
        if READ_ONLY_MARKER not in text:
            errors.append(f"read-only mode did not block a write tool: {text[:200]!r}")
    print(f"classic surface: {len(tools)} tools, ready in {ready:.2f}s")


async def _check_code_mode(binary: str, home: str, errors: list[str]) -> None:
    async with _client(binary, "1", home) as client:
        names = {t.name for t in await client.list_tools()}
    if names != CODE_MODE_TOOLS:
        errors.append(f"code-mode tools {sorted(names)} != {sorted(CODE_MODE_TOOLS)}")
    print(f"code-mode surface: {sorted(names)}")


async def _check(binary: str) -> list[str]:
    errors: list[str] = []
    with tempfile.TemporaryDirectory(prefix="play-store-mcp-smoke-") as home:
        await _check_classic(binary, home, errors)
        await _check_code_mode(binary, home, errors)
    return errors


def run(binary: str, total_timeout: float = TOTAL_TIMEOUT_S) -> list[str]:
    """Run every check; return the failures (empty list means the binary is good)."""
    if not Path(binary).is_file() or not os.access(binary, os.X_OK):
        return [f"not an executable file: {binary}"]
    try:
        return asyncio.run(asyncio.wait_for(_check(binary), timeout=total_timeout))
    except TimeoutError:
        return [f"timed out after {total_timeout:.0f}s"]
    except Exception as exc:  # noqa: BLE001 - any crash is a smoke failure
        return [f"{type(exc).__name__}: {exc}"]


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    errors = run(sys.argv[1])
    for err in errors:
        print(f"SMOKE FAIL: {err}", file=sys.stderr)
    if not errors:
        print("SMOKE OK")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
