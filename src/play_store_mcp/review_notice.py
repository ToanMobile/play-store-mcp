"""Say in a tool's result when its change was saved but not sent for review."""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastmcp.server.middleware import Middleware
from fastmcp.tools import ToolResult

from play_store_mcp.client import review_notices

if TYPE_CHECKING:
    import mcp.types as mt
    from fastmcp.server.middleware import CallNext, MiddlewareContext


class ReviewNoticeMiddleware(Middleware):
    """Add ``review_notice`` to the result of every tool that commits an edit.

    About twenty tools do, and each would otherwise report plain success.
    """

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        notices: list[str] = []
        token = review_notices.set(notices)
        try:
            result = await call_next(context)
        finally:
            review_notices.reset(token)
        if not notices or not isinstance(result.structured_content, dict):
            return result
        return ToolResult(
            structured_content={**result.structured_content, "review_notice": notices[0]},
            meta=result.meta,
        )
