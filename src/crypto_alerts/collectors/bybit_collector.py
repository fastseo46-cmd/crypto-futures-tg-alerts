"""Bybit V5 Linear perpetuals collector (tickers OI, allLiquidation, publicTrade)."""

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
    ExchangeName,
    LiquidationEvent,
    LiquidationSide,
    OpenInterestSample,
    TradeTick,
)

logger = logging.getLogger(__name__)

BYBIT_WS_URL = "wss://stream.bybit.com/v5/public/linear"
BYBIT_KLINE_URL = "https://api.bybit.com/v5/market/kline"
BYBIT_OI_URL = "https://api.bybit.com/v5/market/open-interest"
MAX_TOPICS_PER_WS = 240
SUBSCRIBE_CHUNK_SIZE = 10


def _chunked(items: list[str], size: int) -> list[list[str]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


class BybitCollector:
    """Streams live OI, liquidations, and taker trades from Bybit V5 public linear WS."""

    def __init__(self, engine: MetricsEngine) -> None:
        self.engine = engine
        self._ticker_cache: dict[str, dict[str, float]] = {}
        self._connected_shards: int = 0
        self._desired_shards: int = 0
        self._last_msg_ms: int = 0

    @property
    def status_text(self) -> str:
        return f"WS {self._connected_shards}/{self._desired_shards}"

    async def warmup(
        self,
        session: aiohttp.ClientSession,
        symbols: list[str],
    ) -> None:
        """Warm up 1m Volume baseline and 5m OI history from Bybit REST API."""
        sem = asyncio.Semaphore(5)

        async def _warm_one(sym: str) -> None:
            async with sem:
                timeout = aiohttp.ClientTimeout(total=12)
                close_by_min: dict[int, float] = {}
                try:
                    async with session.get(
                        BYBIT_KLINE_URL,
                        params={"category": "linear", "symbol": sym, "interval": "1", "limit": "35"},
                        timeout=timeout,
                    ) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            raw_list = data.get("result", {}).get("list", [])
                            bars: list[MinuteFlowBar] = []
                            # Exclude newest incomplete candle (index 0)
                            for row in raw_list[1:]:
                                start_ms = int(row[0])
                                open_px = float(row[1])
                                close_px = float(row[4])
                                turnover = float(row[6])
                                close_by_min[start_ms] = close_px
                                bars.append(
                                    MinuteFlowBar(
                                        minute_ms=start_ms,
                                        open_price=open_px,
                                        close_price=close_px,
                                        vol_usd=turnover,
                                        buy_usd=turnover * 0.5,
                                    )
                                )
                            self.engine.warmup_bars(ExchangeName.BYBIT, sym, bars)
                except Exception as exc:
                    logger.debug("Bybit kline warmup failed for %s: %s", sym, exc)

                try:
                    async with session.get(
                        BYBIT_OI_URL,
                        params={
                            "category": "linear",
                            "symbol": sym,
                            "intervalTime": "5min",
                            "limit": "12",
                        },
                        timeout=timeout,
                    ) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            raw_oi = data.get("result", {}).get("list", [])
                            fallback_px = (
                                max(close_by_min.items(), key=lambda kv: kv[0])[1]
                                if close_by_min
                                else 0.0
                            )
                            oi_points: list[OIPoint] = []
                            for row in raw_oi:
                                ts_ms = int(row["timestamp"])
                                oi_contracts = float(row["openInterest"])
                                px = close_by_min.get((ts_ms // 60_000) * 60_000, fallback_px)
                                if px > 0 and oi_contracts > 0:
                                    oi_points.append(
                                        OIPoint(
                                            ts_ms=ts_ms,
                                            oi_contracts=oi_contracts,
                                            oi_usd=oi_contracts * px,
                                            price=px,
                                        )
                                    )
                            self.engine.warmup_oi(ExchangeName.BYBIT, sym, oi_points)
                except Exception as exc:
                    logger.debug("Bybit OI warmup failed for %s: %s", sym, exc)

                await asyncio.sleep(0.03)

        await asyncio.gather(*(_warm_one(sym) for sym in symbols))
        logger.info("Bybit warmup complete for %d symbols.", len(symbols))

    async def run(
        self,
        session: aiohttp.ClientSession,
        symbols: list[str],
        on_alert: Callable[[AlertMessage], Awaitable[None]],
        stop_event: asyncio.Event,
    ) -> None:
        """Run WebSocket shards for the provided Bybit symbols until stop_event is set."""
        if not symbols:
            return

        topics: list[str] = []
        for sym in symbols:
            topics.extend(
                [
                    f"tickers.{sym}",
                    f"allLiquidation.{sym}",
                    f"publicTrade.{sym}",
                ]
            )

        topic_shards = _chunked(topics, MAX_TOPICS_PER_WS)
        self._desired_shards = len(topic_shards)
        self._connected_shards = 0

        await asyncio.gather(
            *(
                self._run_ws_shard(session, shard_idx, shard_topics, on_alert, stop_event)
                for shard_idx, shard_topics in enumerate(topic_shards)
            )
        )

    async def _run_ws_shard(
        self,
        session: aiohttp.ClientSession,
        shard_idx: int,
        topics: list[str],
        on_alert: Callable[[AlertMessage], Awaitable[None]],
        stop_event: asyncio.Event,
    ) -> None:
        backoff = 1.0
        while not stop_event.is_set():
            connected = False
            heartbeat_task: asyncio.Task[None] | None = None
            stop_watcher: asyncio.Task[None] | None = None
            try:
                async with session.ws_connect(
                    BYBIT_WS_URL,
                    heartbeat=None,
                    timeout=aiohttp.ClientWSTimeout(ws_close=10),
                ) as ws:
                    connected = True
                    self._connected_shards += 1
                    backoff = 1.0
                    logger.info(
                        "Bybit WS shard #%d connected (%d topics).", shard_idx, len(topics)
                    )
                    stop_watcher = asyncio.create_task(close_ws_on_stop(ws, stop_event))

                    for chunk in _chunked(topics, SUBSCRIBE_CHUNK_SIZE):
                        if stop_event.is_set():
                            break
                        await ws.send_json({"op": "subscribe", "args": chunk})
                        await asyncio.sleep(0.04)

                    async def _ping_loop() -> None:
                        while not stop_event.is_set() and not ws.closed:
                            await sleep_or_stop(stop_event, 20.0)
                            if stop_event.is_set() or ws.closed:
                                break
                            try:
                                await ws.send_json({"op": "ping"})
                            except Exception:
                                break

                    heartbeat_task = asyncio.create_task(_ping_loop())

                    async for msg in ws:
                        if stop_event.is_set():
                            break
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            await self._handle_message(msg.data, on_alert)
                        elif msg.type in {
                            aiohttp.WSMsgType.CLOSED,
                            aiohttp.WSMsgType.ERROR,
                        }:
                            break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not stop_event.is_set():
                    logger.warning("Bybit WS shard #%d error: %s", shard_idx, exc)
            finally:
                for task in (heartbeat_task, stop_watcher):
                    if task is not None:
                        task.cancel()
                        try:
                            await task
                        except BaseException:
                            pass
                if connected:
                    self._connected_shards = max(0, self._connected_shards - 1)

            if stop_event.is_set():
                break
            await sleep_or_stop(stop_event, backoff)
            backoff = min(60.0, backoff * 2.0)

    async def _handle_message(
        self,
        raw: str,
        on_alert: Callable[[AlertMessage], Awaitable[None]],
    ) -> None:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return

        topic = payload.get("topic")
        if not topic:
            return

        self._last_msg_ms = int(time.time() * 1000)
        ts_ms = int(payload.get("ts") or self._last_msg_ms)
        data = payload.get("data")
        if data is None:
            return

        alerts: list[AlertMessage] = []
        if topic.startswith("tickers."):
            alerts.extend(self._process_ticker(topic, ts_ms, data))
        elif topic.startswith("allLiquidation."):
            alerts.extend(self._process_liquidation(ts_ms, data))
        elif topic.startswith("publicTrade."):
            alerts.extend(self._process_trades(ts_ms, data))

        for alert in alerts:
            await on_alert(alert)

    def _process_ticker(self, topic: str, ts_ms: int, data: dict) -> list[AlertMessage]:
        symbol = str(data.get("symbol") or topic.split(".", 1)[1]).upper()
        cache = self._ticker_cache.setdefault(symbol, {})
        has_oi_update = False

        for field_name in ("lastPrice", "markPrice", "openInterest", "openInterestValue"):
            raw_val = data.get(field_name)
            if raw_val not in (None, ""):
                try:
                    cache[field_name] = float(raw_val)
                    if field_name in {"openInterest", "openInterestValue"}:
                        has_oi_update = True
                except (TypeError, ValueError):
                    pass

        if not has_oi_update:
            return []

        price = cache.get("lastPrice") or cache.get("markPrice") or 0.0
        oi_contracts = cache.get("openInterest") or 0.0
        oi_usd = cache.get("openInterestValue") or (oi_contracts * price if price > 0 else 0.0)
        if oi_usd <= 0 and oi_contracts <= 0:
            return []

        return self.engine.apply_oi_sample(
            OpenInterestSample(
                exchange=ExchangeName.BYBIT,
                symbol=symbol,
                ts_ms=ts_ms,
                oi_contracts=oi_contracts,
                oi_usd=oi_usd,
                price=price,
            )
        )

    def _process_liquidation(
        self,
        ts_ms: int,
        data: list | dict,
    ) -> list[AlertMessage]:
        items = data if isinstance(data, list) else [data]
        alerts: list[AlertMessage] = []
        for item in items:
            symbol = str(item.get("s") or item.get("symbol") or "").upper()
            side_raw = str(item.get("S") or item.get("side") or "")
            qty_raw = item.get("v") if "v" in item else item.get("size")
            price_raw = item.get("p") if "p" in item else item.get("price")
            ev_ts = int(item.get("T") or item.get("updatedTime") or ts_ms)
            if not symbol or side_raw not in {"Buy", "Sell"}:
                continue
            try:
                qty = float(qty_raw)
                price = float(price_raw)
            except (TypeError, ValueError):
                continue
            if qty <= 0 or price <= 0:
                continue

            # Bybit V5: S is position side ("Buy" = Long liquidated, "Sell" = Short liquidated)
            side = LiquidationSide.LONG if side_raw == "Buy" else LiquidationSide.SHORT
            alerts.extend(
                self.engine.apply_liquidation(
                    LiquidationEvent(
                        exchange=ExchangeName.BYBIT,
                        symbol=symbol,
                        ts_ms=ev_ts,
                        side=side,
                        qty=qty,
                        price=price,
                        usd_value=qty * price,
                    )
                )
            )
        return alerts

    def _process_trades(self, ts_ms: int, data: list | dict) -> list[AlertMessage]:
        items = data if isinstance(data, list) else [data]
        alerts: list[AlertMessage] = []
        for item in items:
            symbol = str(item.get("s") or "").upper()
            side_raw = str(item.get("S") or "")
            if not symbol or side_raw not in {"Buy", "Sell"}:
                continue
            try:
                price = float(item["p"])
                qty = float(item["v"])
                ev_ts = int(item.get("T") or ts_ms)
            except (KeyError, TypeError, ValueError):
                continue
            if price <= 0 or qty <= 0:
                continue

            alerts.extend(
                self.engine.apply_trade_tick(
                    TradeTick(
                        exchange=ExchangeName.BYBIT,
                        symbol=symbol,
                        ts_ms=ev_ts,
                        price=price,
                        qty=qty,
                        is_buyer_maker_sell=(side_raw == "Sell"),
                    )
                )
            )
        return alerts
