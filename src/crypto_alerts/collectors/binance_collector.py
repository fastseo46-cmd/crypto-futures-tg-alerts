"""Binance USDS-M Futures collector (forceOrder, kline_1m for Volume/CVD, REST OI)."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable

import aiohttp

from crypto_alerts.collectors._ws_utils import close_ws_on_stop, sleep_or_stop
from crypto_alerts.metrics_engine import MetricsEngine, MinuteFlowBar, OIPoint
from crypto_alerts.models import (
    AlertMessage,
    CandleFlowSnapshot,
    ExchangeName,
    LiquidationEvent,
    LiquidationSide,
    OpenInterestSample,
)

logger = logging.getLogger(__name__)

BINANCE_WS_URL = "wss://fstream.binance.com/ws"
BINANCE_KLINES_URL = "https://fapi.binance.com/fapi/v1/klines"
BINANCE_OI_URL = "https://fapi.binance.com/fapi/v1/openInterest"
BINANCE_OI_HIST_URL = "https://fapi.binance.com/futures/data/openInterestHist"
SUBSCRIBE_BATCH_SIZE = 50


class BinanceCollector:
    """Streams live liquidations + Volume/CVD from WS and polls OI from REST."""

    def __init__(self, engine: MetricsEngine) -> None:
        self.engine = engine
        self._ws_connected: bool = False
        self._geo_blocked: bool = False
        self._oi_poll_ok: bool = False
        self._rest_rate_limited: bool = False

    @property
    def status_text(self) -> str:
        if self._geo_blocked:
            return "Blocked (HTTP 451)"
        ws = "WS OK" if self._ws_connected else "WS reconnecting"
        if self._rest_rate_limited:
            oi = "OI paused (IP limit)"
        elif self._oi_poll_ok:
            oi = "OI OK"
        else:
            oi = "OI pending"
        return f"{ws}, {oi}"

    async def warmup(
        self,
        session: aiohttp.ClientSession,
        symbols: list[str],
    ) -> None:
        """Warm up 1m Volume + exact Taker Buy/CVD history and 5m OI history."""
        if not symbols:
            return
        sem = asyncio.Semaphore(4)

        async def _warm_one(sym: str) -> None:
            if self._geo_blocked or self._rest_rate_limited:
                return
            async with sem:
                if self._geo_blocked or self._rest_rate_limited:
                    return
                timeout = aiohttp.ClientTimeout(total=12)
                try:
                    async with session.get(
                        BINANCE_KLINES_URL,
                        params={"symbol": sym, "interval": "1m", "limit": "35"},
                        timeout=timeout,
                    ) as resp:
                        if resp.status == 451:
                            self._geo_blocked = True
                            return
                        if resp.status in {418, 429}:
                            self._rest_rate_limited = True
                            return
                        if resp.status == 200:
                            raw = await resp.json()
                            # Exclude the final candle (currently forming)
                            bars: list[MinuteFlowBar] = []
                            for row in raw[:-1]:
                                bars.append(
                                    MinuteFlowBar(
                                        minute_ms=int(row[0]),
                                        open_price=float(row[1]),
                                        close_price=float(row[4]),
                                        vol_usd=float(row[7]),
                                        buy_usd=float(row[10]),
                                    )
                                )
                            self.engine.warmup_bars(ExchangeName.BINANCE, sym, bars)
                except Exception as exc:
                    logger.debug("Binance kline warmup failed for %s: %s", sym, exc)

                if not self._rest_rate_limited:
                    try:
                        async with session.get(
                            BINANCE_OI_HIST_URL,
                            params={"symbol": sym, "period": "5m", "limit": "12"},
                            timeout=timeout,
                        ) as resp:
                            if resp.status in {418, 429}:
                                self._rest_rate_limited = True
                            elif resp.status == 200:
                                raw_oi = await resp.json()
                                state = self.engine.get_state(ExchangeName.BINANCE, sym)
                                fallback_px = state.last_price
                                oi_points: list[OIPoint] = []
                                for row in raw_oi:
                                    contracts = float(row.get("sumOpenInterest") or 0.0)
                                    oi_usd = float(row.get("sumOpenInterestValue") or 0.0)
                                    ts_ms = int(row["timestamp"])
                                    px = (oi_usd / contracts) if contracts > 0 else fallback_px
                                    oi_points.append(
                                        OIPoint(
                                            ts_ms=ts_ms,
                                            oi_contracts=contracts,
                                            oi_usd=oi_usd,
                                            price=px,
                                        )
                                    )
                                self.engine.warmup_oi(ExchangeName.BINANCE, sym, oi_points)
                    except Exception as exc:
                        logger.debug("Binance OI hist warmup failed for %s: %s", sym, exc)

                await asyncio.sleep(0.04)

        await asyncio.gather(*(_warm_one(sym) for sym in symbols))
        if self._geo_blocked:
            logger.warning("Binance warmup aborted: HTTP 451 geo-block.")
        elif self._rest_rate_limited:
            logger.warning("Binance REST warmup paused due to shared IP limit (WS streams remain active).")
        else:
            logger.info("Binance warmup complete for %d symbols.", len(symbols))

    async def run(
        self,
        session: aiohttp.ClientSession,
        symbols: list[str],
        on_alert: Callable[[AlertMessage], Awaitable[None]],
        stop_event: asyncio.Event,
    ) -> None:
        """Run Binance WebSocket stream and REST Open Interest poller concurrently."""
        if not symbols or self._geo_blocked:
            return

        tracked_set = {s.upper() for s in symbols}
        await asyncio.gather(
            self._run_ws(session, symbols, tracked_set, on_alert, stop_event),
            self._run_oi_poller(session, symbols, on_alert, stop_event),
        )

    async def _run_ws(
        self,
        session: aiohttp.ClientSession,
        symbols: list[str],
        tracked_set: set[str],
        on_alert: Callable[[AlertMessage], Awaitable[None]],
        stop_event: asyncio.Event,
    ) -> None:
        streams = ["!forceOrder@arr"] + [f"{sym.lower()}@kline_1m" for sym in symbols]
        backoff = 1.0

        while not stop_event.is_set() and not self._geo_blocked:
            stop_watcher: asyncio.Task[None] | None = None
            try:
                async with session.ws_connect(
                    BINANCE_WS_URL,
                    heartbeat=30.0,
                    timeout=aiohttp.ClientWSTimeout(ws_close=10),
                ) as ws:
                    self._ws_connected = True
                    backoff = 1.0
                    logger.info("Binance Futures WS connected (%d streams).", len(streams))
                    stop_watcher = asyncio.create_task(close_ws_on_stop(ws, stop_event))

                    for req_id, idx in enumerate(range(0, len(streams), SUBSCRIBE_BATCH_SIZE), start=1):
                        if stop_event.is_set():
                            break
                        batch = streams[idx : idx + SUBSCRIBE_BATCH_SIZE]
                        await ws.send_json({"method": "SUBSCRIBE", "params": batch, "id": req_id})
                        await asyncio.sleep(0.15)

                    async for msg in ws:
                        if stop_event.is_set():
                            break
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            await self._handle_ws_message(msg.data, tracked_set, on_alert)
                        elif msg.type in {
                            aiohttp.WSMsgType.CLOSED,
                            aiohttp.WSMsgType.ERROR,
                        }:
                            break
            except asyncio.CancelledError:
                raise
            except aiohttp.WSServerHandshakeError as exc:
                if exc.status == 451:
                    self._geo_blocked = True
                    logger.warning(
                        "Binance WS blocked (HTTP 451). Use a European region host (e.g. Frankfurt)."
                    )
                    break
                logger.warning("Binance WS handshake error: %s", exc)
            except Exception as exc:
                if not stop_event.is_set():
                    logger.warning("Binance WS error: %s", exc)
            finally:
                if stop_watcher is not None:
                    stop_watcher.cancel()
                    try:
                        await stop_watcher
                    except BaseException:
                        pass
                self._ws_connected = False

            if stop_event.is_set() or self._geo_blocked:
                break
            await sleep_or_stop(stop_event, backoff)
            backoff = min(60.0, backoff * 2.0)

    async def _handle_ws_message(
        self,
        raw: str,
        tracked_set: set[str],
        on_alert: Callable[[AlertMessage], Awaitable[None]],
    ) -> None:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return

        # Support both raw (/ws) and combined (/stream) envelope
        if isinstance(payload, dict) and "data" in payload and "stream" in payload:
            payload = payload["data"]

        if not isinstance(payload, dict):
            return

        event_type = payload.get("e")
        alerts: list[AlertMessage] = []

        if event_type == "forceOrder":
            order = payload.get("o", {})
            symbol = str(order.get("s", "")).upper()
            if symbol in tracked_set:
                side_raw = str(order.get("S", ""))
                try:
                    qty = float(order.get("z") or order.get("l") or order.get("q") or 0.0)
                    price = float(order.get("ap") or order.get("p") or 0.0)
                    ev_ts = int(order.get("T") or payload.get("E") or time.time() * 1000)
                except (TypeError, ValueError):
                    qty, price, ev_ts = 0.0, 0.0, 0

                if qty > 0 and price > 0 and side_raw in {"BUY", "SELL"}:
                    # Binance forceOrder S is order side: SELL closes a LONG, BUY closes a SHORT
                    side = (
                        LiquidationSide.LONG if side_raw == "SELL" else LiquidationSide.SHORT
                    )
                    alerts.extend(
                        self.engine.apply_liquidation(
                            LiquidationEvent(
                                exchange=ExchangeName.BINANCE,
                                symbol=symbol,
                                ts_ms=ev_ts,
                                side=side,
                                qty=qty,
                                price=price,
                                usd_value=qty * price,
                            )
                        )
                    )

        elif event_type == "kline":
            k = payload.get("k", {})
            symbol = str(k.get("s") or payload.get("s") or "").upper()
            if symbol in tracked_set:
                try:
                    alerts.extend(
                        self.engine.apply_candle_snapshot(
                            CandleFlowSnapshot(
                                exchange=ExchangeName.BINANCE,
                                symbol=symbol,
                                ts_ms=int(payload.get("E") or time.time() * 1000),
                                candle_start_ms=int(k["t"]),
                                open_price=float(k["o"]),
                                close_price=float(k["c"]),
                                quote_vol_usd=float(k["q"]),
                                taker_buy_usd=float(k["Q"]),
                                is_closed=bool(k.get("x", False)),
                            )
                        )
                    )
                except (KeyError, TypeError, ValueError):
                    pass

        for alert in alerts:
            await on_alert(alert)

    async def _run_oi_poller(
        self,
        session: aiohttp.ClientSession,
        symbols: list[str],
        on_alert: Callable[[AlertMessage], Awaitable[None]],
        stop_event: asyncio.Event,
    ) -> None:
        interval = self.engine.thresholds.oi_poll_interval_sec
        sem = asyncio.Semaphore(5)

        while not stop_event.is_set() and not self._geo_blocked:
            cycle_start = time.monotonic()
            rate_limit_wait = 0.0
            rate_limit_status: int | None = None

            async def _poll_one(sym: str) -> None:
                nonlocal rate_limit_wait, rate_limit_status
                if stop_event.is_set() or self._geo_blocked or rate_limit_wait > 0:
                    return
                async with sem:
                    if stop_event.is_set() or self._geo_blocked or rate_limit_wait > 0:
                        return
                    try:
                        async with session.get(
                            BINANCE_OI_URL,
                            params={"symbol": sym},
                            timeout=aiohttp.ClientTimeout(total=10),
                        ) as resp:
                            if resp.status == 451:
                                self._geo_blocked = True
                                return
                            if resp.status in {418, 429}:
                                default_wait = 300.0 if resp.status == 418 else 90.0
                                retry_after = float(resp.headers.get("Retry-After") or default_wait)
                                rate_limit_wait = max(rate_limit_wait, retry_after)
                                rate_limit_status = resp.status
                                self._rest_rate_limited = True
                                return
                            if resp.status != 200:
                                return
                            self._rest_rate_limited = False
                            data = await resp.json()
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.debug("Binance OI poll error for %s: %s", sym, exc)
                        return

                    try:
                        contracts = float(data["openInterest"])
                        ts_ms = int(data.get("time") or time.time() * 1000)
                    except (KeyError, TypeError, ValueError):
                        return

                    state = self.engine.get_state(ExchangeName.BINANCE, sym)
                    price = state.last_price
                    if contracts > 0 and price > 0:
                        self._oi_poll_ok = True
                        alerts = self.engine.apply_oi_sample(
                            OpenInterestSample(
                                exchange=ExchangeName.BINANCE,
                                symbol=sym,
                                ts_ms=ts_ms,
                                oi_contracts=contracts,
                                oi_usd=contracts * price,
                                price=price,
                            )
                        )
                        for alert in alerts:
                            await on_alert(alert)

                    await asyncio.sleep(0.03)

            await asyncio.gather(*(_poll_one(sym) for sym in symbols))

            if rate_limit_wait > 0:
                logger.warning(
                    "Binance OI REST rate limit HTTP %s; backing off %.0fs (WS streams unaffected).",
                    rate_limit_status,
                    rate_limit_wait,
                )
                await sleep_or_stop(stop_event, rate_limit_wait)
            else:
                elapsed = time.monotonic() - cycle_start
                remaining = max(1.0, interval - elapsed)
                await sleep_or_stop(stop_event, remaining)
