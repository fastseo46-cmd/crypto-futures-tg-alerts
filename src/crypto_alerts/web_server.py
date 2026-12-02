"""HTTP server serving the Telegram Mini App, live JSON API, and healthcheck."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from pathlib import Path

from aiohttp import web

from crypto_alerts.metrics_engine import MetricsEngine
from crypto_alerts.telegram.router import TelegramRouter

logger = logging.getLogger(__name__)

WEBAPP_DIR = Path(__file__).resolve().parent / "webapp"
VALID_METRICS = frozenset({"spikes", "oi", "liquidations", "volume", "cvd"})


async def start_health_server(
    host: str,
    port: int,
    engine: MetricsEngine,
    router: TelegramRouter,
    status_provider: Callable[[], dict[str, str]],
    start_time: float,
) -> web.AppRunner:
    """Start aiohttp server for Mini App UI, /api/* live endpoints, and /health."""

    async def _webapp_index(_request: web.Request) -> web.FileResponse:
        return web.FileResponse(WEBAPP_DIR / "index.html")

    async def _health_handler(_request: web.Request) -> web.Response:
        uptime_sec = int(time.monotonic() - start_time)
        payload = {
            "status": "ok",
            "uptime_sec": uptime_sec,
            "exchanges": status_provider(),
            "metrics": engine.stats_snapshot(),
            "telegram": router.stats(),
        }
        return web.json_response(payload)

    async def _api_overview(request: web.Request) -> web.Response:
        category = request.query.get("category", "all")
        q = request.query.get("q", "")
        data = engine.webapp_overview(category_filter=category, query=q)
        data["exchanges"] = status_provider()
        data["uptime_sec"] = int(time.monotonic() - start_time)
        return web.json_response(data)

    async def _api_metric(request: web.Request) -> web.Response:
        metric_name = request.match_info["metric"].lower()
        if metric_name not in VALID_METRICS:
            return web.json_response({"error": f"Unknown metric: {metric_name}"}, status=404)
        category = request.query.get("category", "all")
        q = request.query.get("q", "")
        return web.json_response(
            engine.webapp_metric(metric_name, category_filter=category, query=q)
        )

    async def _api_coin(request: web.Request) -> web.Response:
        symbol = request.match_info["symbol"]
        detail = engine.webapp_coin_detail(symbol)
        if detail is None:
            return web.json_response({"error": f"Symbol {symbol} not found"}, status=404)
        return web.json_response(detail)

    app = web.Application()
    app.router.add_get("/", _webapp_index)
    app.router.add_get("/webapp", _webapp_index)
    app.router.add_get("/webapp/", _webapp_index)
    app.router.add_static("/webapp/", WEBAPP_DIR)

    app.router.add_get("/health", _health_handler)
    app.router.add_get("/ping", _health_handler)

    app.router.add_get("/api/overview", _api_overview)
    app.router.add_get("/api/metrics/{metric}", _api_metric)
    app.router.add_get("/api/coin/{symbol}", _api_coin)

    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host=host, port=port)
    await site.start()
    logger.info("HTTP Mini App & healthcheck listening on http://%s:%d/", host, port)
    return runner
