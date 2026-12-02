"""Shared WebSocket lifecycle helpers for exchange collectors."""

from __future__ import annotations

import asyncio

import aiohttp


async def sleep_or_stop(stop_event: asyncio.Event, seconds: float) -> None:
    """Sleep for `seconds` unless `stop_event` triggers earlier."""
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass


async def close_ws_on_stop(
    ws: aiohttp.ClientWebSocketResponse,
    stop_event: asyncio.Event,
) -> None:
    """Close an open WebSocket as soon as `stop_event` is set."""
    await stop_event.wait()
    if not ws.closed:
        await ws.close()
