"""Say in a tool's result when its change was saved but not sent for review."""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastmcp.server.middleware import Middleware
from fastmcp.tools import ToolResult
from mcp.types import TextContent

from play_store_mcp.client import review_notices

if TYPE_CHECKING:
    import mcp.types as mt
    from fastmcp.server.middleware import CallNext, MiddlewareContext


class ReviewNoticeMiddleware(Middleware):
    """Add ``review_notice`` to the result of every tool that commits an edit.

    About twenty tools do, and each would otherwise report plain success. In code
    mode the result of the program gets the notice too, whatever it returns.
    """

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        outer = review_notices.get()
        notices: list[str] = []
        token = review_notices.set(notices)
        try:
            result = await call_next(context)
        finally:
            review_notices.reset(token)
        if not notices:
            return result
        if outer is not None:
            outer.extend(notices)
        if isinstance(result.structured_content, dict):
            return ToolResult(
                structured_content={**result.structured_content, "review_notice": notices[0]},
                meta=result.meta,
            )
        notice = TextContent(type="text", text=f"review_notice: {notices[0]}")
        return ToolResult(content=[*result.content, notice], meta=result.meta)
