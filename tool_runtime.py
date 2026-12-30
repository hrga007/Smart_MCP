"""Run blocking tools outside the MCP event loop, preserving request context."""
from __future__ import annotations

import asyncio
import functools


def background_tool(mcp, **options):
    """Register an async adapter while retaining the ordinary Python function."""
    def register(fn):
        @functools.wraps(fn)
        async def invoke(*args, **kwargs):
            return await asyncio.to_thread(fn, *args, **kwargs)

        mcp.tool(**options)(invoke)
        return fn
    return register
