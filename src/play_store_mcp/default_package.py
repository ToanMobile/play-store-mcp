"""Optional default app for read tools (``PLAY_STORE_MCP_DEFAULT_PACKAGE``).

With the variable set, ``package_name`` becomes optional on every tool that only
reads. Write tools keep requiring it: a deploy, refund or reply must name the
app it acts on. A request that carries its own credentials never gets the
default, which belongs to whoever runs the server.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import structlog
from fastmcp.server.dependencies import get_http_headers
from fastmcp.server.transforms import GetToolNext, Transform
from fastmcp.tools.base import Tool
from fastmcp.tools.tool_transform import ArgTransform

from play_store_mcp.client import _PACKAGE_NAME_PATTERN

if TYPE_CHECKING:
    from collections.abc import Sequence

    from fastmcp.utilities.versions import VersionSpec

logger = structlog.get_logger(__name__)

DEFAULT_PACKAGE_ENV = "PLAY_STORE_MCP_DEFAULT_PACKAGE"
_CREDENTIAL_HEADERS = ("x-google-credentials", "x-google-credentials-base64")


def configured_package() -> str | None:
    """The configured default package, or None if unset or not a package name."""
    value = os.environ.get(DEFAULT_PACKAGE_ENV, "").strip()
    if not value:
        return None
    if not _PACKAGE_NAME_PATTERN.fullmatch(value):
        logger.warning("Ignoring invalid default package name", env=DEFAULT_PACKAGE_ENV)
        return None
    return value


def default_package() -> str | None:
    """The default package for the current request (None if it has its own credentials)."""
    headers = get_http_headers() or {}
    if any(name in headers for name in _CREDENTIAL_HEADERS):
        return None
    return configured_package()


class DefaultPackageTransform(Transform):
    """Give ``package_name`` a default on read tools that require it."""

    @staticmethod
    def _apply(tool: Tool, package: str) -> Tool:
        read_only = tool.annotations is not None and tool.annotations.read_only_hint is True
        if not read_only or "package_name" not in tool.parameters.get("required", []):
            return tool
        return Tool.from_tool(tool, transform_args={"package_name": ArgTransform(default=package)})

    async def list_tools(self, tools: Sequence[Tool]) -> Sequence[Tool]:
        package = default_package()
        return [self._apply(tool, package) for tool in tools] if package else tools

    async def get_tool(
        self, name: str, call_next: GetToolNext, *, version: VersionSpec | None = None
    ) -> Tool | None:
        tool = await call_next(name, version=version)
        package = default_package()
        return self._apply(tool, package) if tool is not None and package else tool
