"""Smoke-test a built play-store-mcp binary over stdio, without credentials.

Usage: python packaging/macos/smoke.py <path-to-binary>

Checks that the binary starts an MCP server, lists the classic tool surface,
dispatches a tool call (which must fail cleanly with the missing-credentials
message, proving the call reached the server code), and that code-mode
exposes its three meta-tools. Exits non-zero on any failure.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

from fastmcp import Client
from fastmcp.client.transports import StdioTransport

MIN_TOOLS = 100
CODE_MODE_TOOLS = {"search", "get_schema", "execute"}


def _env(code_mode: str) -> dict[str, str]:
    # Deliberately no GOOGLE_* variables: the smoke test must not need a key.
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", str(Path.cwd())),
        "CODE_MODE": code_mode,
        "PLAY_STORE_MCP_READ_ONLY": "1",
    }


async def _check(binary: str) -> list[str]:
    errors: list[str] = []
    started = time.perf_counter()
    transport = StdioTransport(command=binary, args=["--transport", "stdio"], env=_env("0"))
    async with Client(transport) as client:
        ready = time.perf_counter() - started
        tools = await client.list_tools()
        if len(tools) < MIN_TOOLS:
            errors.append(f"expected >= {MIN_TOOLS} tools, got {len(tools)}")
        result = await client.call_tool(
            "validate_package_name", {"package_name": "com.example.app"}, raise_on_error=False
        )
        text = result.content[0].text if result.content else ""
        if not result.is_error or "No credentials" not in text:
            errors.append(f"tool dispatch did not reach the server: {text[:200]!r}")
    print(f"classic surface: {len(tools)} tools, ready in {ready:.2f}s")

    transport = StdioTransport(command=binary, args=["--transport", "stdio"], env=_env("1"))
    async with Client(transport) as client:
        names = {t.name for t in await client.list_tools()}
        if names != CODE_MODE_TOOLS:
            errors.append(f"code-mode tools {sorted(names)} != {sorted(CODE_MODE_TOOLS)}")
    print(f"code-mode surface: {sorted(names)}")
    return errors


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    errors = asyncio.run(_check(sys.argv[1]))
    for err in errors:
        print(f"SMOKE FAIL: {err}", file=sys.stderr)
    if not errors:
        print("SMOKE OK")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
