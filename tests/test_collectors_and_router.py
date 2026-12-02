"""Tests for exchange payload parsers, Telegram router/commands, and health server."""

from __future__ import annotations

import asyncio
import json
import time

import aiohttp
import pytest

from crypto_alerts.collectors.binance_collector import BinanceCollector
from crypto_alerts.collectors.bybit_collector import BybitCollector
from crypto_alerts.config import TelegramRoutingConfig, ThresholdsConfig
from crypto_alerts.metrics_engine import MINUTE_MS, MetricsEngine, MinuteFlowBar
from crypto_alerts.models import (
    ExchangeName,
    LiquidationEvent,
    LiquidationSide,
    MetricType,
    OpenInterestSample,
    TelegramTarget,
)
from crypto_alerts.telegram.commands import TelegramCommandPoller
from crypto_alerts.telegram.router import TelegramRouter
from crypto_alerts.web_server import start_health_server


@pytest.mark.asyncio
async def test_bybit_collector_parses_ticker_delta_liquidation_and_trades() -> None:
    engine = MetricsEngine(
        ThresholdsConfig(
            liq_single_min_usd=10_000.0,
            liq_spike_single_usd=50_000.0,
        )
    )
    collector = BybitCollector(engine)
    emitted = []

    async def on_alert(alert) -> None:
        emitted.append(alert)

    # 1. Ticker snapshot + partial delta merge
    await collector._handle_message(
        json.dumps(
            {
                "topic": "tickers.BTCUSDT",
                "type": "snapshot",
                "ts": 1_700_000_000_000,
                "data": {
                    "symbol": "BTCUSDT",
                    "lastPrice": "50000",
                    "openInterest": "1000",
                    "openInterestValue": "50000000",
                },
            }
        ),
        on_alert,
    )
    await collector._handle_message(
        json.dumps(
            {
                "topic": "tickers.BTCUSDT",
                "type": "delta",
                "ts": 1_700_000_020_000,
                "data": {
                    "symbol": "BTCUSDT",
                    "openInterest": "1005",
                    "openInterestValue": "50250000",
                },
            }
        ),
        on_alert,
    )
    st = engine.get_state(ExchangeName.BYBIT, "BTCUSDT")
    assert st.latest_oi_usd == 50_250_000.0
    assert st.last_price == 50_000.0

    # 2. Liquidation array payload: Bybit S="Buy" => LONG liquidated
    await collector._handle_message(
        json.dumps(
            {
                "topic": "allLiquidation.BTCUSDT",
                "type": "snapshot",
                "ts": 1_700_000_021_000,
                "data": [
                    {
                        "T": 1_700_000_021_000,
                        "s": "BTCUSDT",
                        "S": "Buy",
                        "v": "1.2",
                        "p": "50000",
                    }
                ],
            }
        ),
        on_alert,
    )
    assert len(emitted) == 1
    assert emitted[0].metric == MetricType.LIQUIDATION
    assert emitted[0].is_spike is True  # $60k >= $50k
    assert "ЛОНГА" in emitted[0].body_html

    # 3. Public trade payload
    await collector._handle_message(
        json.dumps(
            {
                "topic": "publicTrade.BTCUSDT",
                "type": "snapshot",
                "ts": 1_700_000_022_000,
                "data": [
                    {
                        "T": 1_700_000_022_000,
                        "s": "BTCUSDT",
                        "S": "Buy",
                        "v": "0.5",
                        "p": "50000",
                    }
                ],
            }
        ),
        on_alert,
    )
    assert st.session_cvd_usd == 25_000.0


@pytest.mark.asyncio
async def test_binance_collector_parses_force_order_and_kline() -> None:
    engine = MetricsEngine(
        ThresholdsConfig(
            liq_single_min_usd=10_000.0,
            liq_spike_single_usd=50_000.0,
        )
    )
    collector = BinanceCollector(engine)
    emitted = []

    async def on_alert(alert) -> None:
        emitted.append(alert)

    # Binance forceOrder S="BUY" means SHORT liquidated
    await collector._handle_ws_message(
        json.dumps(
            {
                "stream": "!forceOrder@arr",
                "data": {
                    "e": "forceOrder",
                    "E": 1_700_000_000_000,
                    "o": {
                        "s": "ETHUSDT",
                        "S": "BUY",
                        "ap": "3000",
                        "z": "20",
                        "T": 1_700_000_000_000,
                    },
                },
            }
        ),
        {"ETHUSDT"},
        on_alert,
    )
    assert len(emitted) == 1
    assert emitted[0].is_spike is True
    assert "ШОРТА" in emitted[0].body_html

    # Binance kline_1m
    await collector._handle_ws_message(
        json.dumps(
            {
                "e": "kline",
                "E": 1_700_000_060_000,
                "s": "ETHUSDT",
                "k": {
                    "t": 1_700_000_040_000,
                    "o": "3000",
                    "c": "3010",
                    "q": "400000",
                    "Q": "300000",
                    "x": False,
                },
            }
        ),
        {"ETHUSDT"},
        on_alert,
    )
    st = engine.get_state(ExchangeName.BINANCE, "ETHUSDT")
    assert st.last_price == 3010.0
    assert st.session_cvd_usd == 200_000.0  # 300k buy - 100k sell


@pytest.mark.asyncio
async def test_telegram_commands_and_health_server() -> None:
    engine = MetricsEngine(ThresholdsConfig())
    engine.warmup_bars(
        ExchangeName.BYBIT,
        "BTCUSDT",
        [MinuteFlowBar(1_700_000_040_000, 50000.0, 50100.0, 500_000.0, 300_000.0)],
    )
    router = TelegramRouter(
        TelegramRoutingConfig(
            bot_token="",
            targets={MetricType.OI: TelegramTarget(-1001, 5)},
            default_target=None,
        )
    )
    poller = TelegramCommandPoller(
        router=router,
        engine=engine,
        status_provider=lambda: {"Bybit": "WS 1/1"},
        start_time=time.monotonic() - 10,
    )

    chatid_reply = poller._build_reply("/chatid", "", TelegramTarget(-100999, 12), "OI Chat")
    assert chatid_reply is not None
    assert "-100999" in chatid_reply
    assert "12" in chatid_reply

    coin_reply = poller._build_reply("/coin", "BTC", TelegramTarget(-100999), "OI Chat")
    assert coin_reply is not None
    assert "#BTCUSDT" in coin_reply

    status_reply = poller._build_reply("/status", "", TelegramTarget(-100999), "OI Chat")
    assert status_reply is not None
    assert "WS 1/1" in status_reply

    # Healthcheck HTTP endpoint
    runner = await start_health_server(
        host="127.0.0.1",
        port=0,
        engine=engine,
        router=router,
        status_provider=lambda: {"Bybit": "WS 1/1"},
        start_time=time.monotonic(),
    )
    try:
        site = next(iter(runner.sites))
        port = site._server.sockets[0].getsockname()[1]
        async with aiohttp.ClientSession() as session:
            async with session.get(f"http://127.0.0.1:{port}/health") as resp:
                assert resp.status == 200
                body = await resp.json()
                assert body["status"] == "ok"
                assert body["exchanges"]["Bybit"] == "WS 1/1"
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_miniapp_endpoints_and_webapp_button() -> None:
    engine = MetricsEngine(ThresholdsConfig(liq_single_min_usd=5_000.0))
    now_ms = int(time.time() * 1000)
    base_min = (now_ms // MINUTE_MS) * MINUTE_MS - 10 * MINUTE_MS
    engine.warmup_bars(
        ExchangeName.BYBIT,
        "1000PEPEUSDT",
        [
            MinuteFlowBar(base_min + i * MINUTE_MS, 0.01, 0.0102, 120_000.0, 80_000.0)
            for i in range(6)
        ],
    )
    engine.apply_oi_sample(
        OpenInterestSample(ExchangeName.BYBIT, "1000PEPEUSDT", now_ms - 5 * MINUTE_MS, 10_000_000.0, 100_000_000.0, 0.01)
    )
    engine.apply_oi_sample(
        OpenInterestSample(ExchangeName.BYBIT, "1000PEPEUSDT", now_ms, 10_300_000.0, 103_000_000.0, 0.0102)
    )
    engine.apply_liquidation(
        LiquidationEvent(ExchangeName.BYBIT, "1000PEPEUSDT", now_ms, LiquidationSide.SHORT, 3_000_000.0, 0.0102, 30_600.0)
    )

    router = TelegramRouter(
        TelegramRoutingConfig(
            bot_token="tok",
            targets={},
            default_target=None,
            webapp_url="https://demo.onrender.com",
        )
    )
    poller = TelegramCommandPoller(
        router=router,
        engine=engine,
        status_provider=lambda: {"Bybit": "WS 1/1"},
        start_time=time.monotonic(),
    )
    priv_markup = poller._build_reply_markup("/start", "private")
    assert priv_markup["inline_keyboard"][0][0]["web_app"]["url"] == "https://demo.onrender.com"
    grp_markup = poller._build_reply_markup("/start", "supergroup")
    assert grp_markup["inline_keyboard"][0][0]["url"] == "https://demo.onrender.com"

    runner = await start_health_server(
        host="127.0.0.1",
        port=0,
        engine=engine,
        router=router,
        status_provider=lambda: {"Bybit": "WS 1/1"},
        start_time=time.monotonic(),
    )
    try:
        site = next(iter(runner.sites))
        port = site._server.sockets[0].getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{base}/") as resp:
                assert resp.status == 200
                html_text = await resp.text()
                assert "ALT &amp; MEME PULSE" in html_text

            async with session.get(f"{base}/webapp/app.js") as resp:
                assert resp.status == 200

            async with session.get(f"{base}/api/overview?category=meme") as resp:
                assert resp.status == 200
                ov = await resp.json()
                assert ov["meme_coins"] == 1
                assert ov["badges"]["liquidations"] >= 1

            for metric_name in ("spikes", "oi", "liquidations", "volume", "cvd"):
                async with session.get(f"{base}/api/metrics/{metric_name}") as resp:
                    assert resp.status == 200
                    payload = await resp.json()
                    assert payload["metric"] == metric_name

            async with session.get(f"{base}/api/coin/1000PEPEUSDT") as resp:
                assert resp.status == 200
                detail = await resp.json()
                assert detail["symbol"] == "1000PEPEUSDT"
                assert detail["category"] == "meme"
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_telegram_router_429_retry_and_thread_payload(monkeypatch) -> None:
    from aiohttp import web

    received: list[dict] = []
    attempts = 0

    async def _mock_send_message(request: web.Request) -> web.Response:
        nonlocal attempts
        attempts += 1
        data = await request.json()
        if attempts == 1:
            return web.json_response(
                {"ok": False, "parameters": {"retry_after": 0.05}},
                status=429,
            )
        received.append(data)
        return web.json_response({"ok": True, "result": {"message_id": 1}})

    app = web.Application()
    app.router.add_post("/bottok/sendMessage", _mock_send_message)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()

    try:
        port = site._server.sockets[0].getsockname()[1]
        monkeypatch.setattr(
            "crypto_alerts.telegram.router.TG_API_BASE",
            f"http://127.0.0.1:{port}/bot",
        )
        router = TelegramRouter(
            TelegramRoutingConfig(
                bot_token="tok",
                targets={MetricType.OI: TelegramTarget(-1001, thread_id=77)},
                default_target=None,
            )
        )
        async with aiohttp.ClientSession() as session:
            ok = await router.send_direct(
                session, TelegramTarget(-1001, thread_id=77), "<b>Test</b>"
            )
        assert ok is True
        assert attempts == 2
        assert received == [
            {
                "chat_id": -1001,
                "text": "<b>Test</b>",
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
                "message_thread_id": 77,
            }
        ]
    finally:
        await runner.cleanup()
