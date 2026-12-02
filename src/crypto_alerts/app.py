"""Main application supervisor coordinating collectors, engine, digests, and Telegram."""

from __future__ import annotations

import asyncio
import logging
import signal
import time

import aiohttp

from crypto_alerts.collectors.binance_collector import BinanceCollector
from crypto_alerts.collectors.bybit_collector import BybitCollector
from crypto_alerts.collectors.universe import resolve_universe
from crypto_alerts.config import AppConfig
from crypto_alerts.metrics_engine import MetricsEngine
from crypto_alerts.models import AlertMessage, ExchangeName, MetricType
from crypto_alerts.telegram.commands import TelegramCommandPoller
from crypto_alerts.telegram.router import TelegramRouter
from crypto_alerts.web_server import start_health_server

logger = logging.getLogger(__name__)


class CryptoAlertsApp:
    """Orchestrates market collectors, metrics engine, Telegram delivery, and healthcheck."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.start_time = time.monotonic()
        self.engine = MetricsEngine(config.thresholds)
        self.router = TelegramRouter(config.telegram)
        self.bybit = BybitCollector(self.engine)
        self.binance = BinanceCollector(self.engine)
        self.commands = TelegramCommandPoller(
            router=self.router,
            engine=self.engine,
            status_provider=self.exchange_statuses,
            start_time=self.start_time,
        )
        self._symbols_by_exchange: dict[ExchangeName, list[str]] = {}

    def exchange_statuses(self) -> dict[str, str]:
        statuses: dict[str, str] = {}
        if ExchangeName.BYBIT in self._symbols_by_exchange:
            n = len(self._symbols_by_exchange[ExchangeName.BYBIT])
            statuses["Bybit"] = f"{self.bybit.status_text} ({n} пар)"
        if ExchangeName.BINANCE in self._symbols_by_exchange:
            n = len(self._symbols_by_exchange[ExchangeName.BINANCE])
            statuses["Binance"] = f"{self.binance.status_text} ({n} пар)"
        if not statuses:
            statuses["Exchanges"] = "инициализация..."
        return statuses

    async def run(self) -> None:
        """Start healthcheck server, warm up metrics, and run forever until shutdown."""
        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    loop.add_signal_handler(sig, stop_event.set)
                except NotImplementedError:
                    # Windows event loops may not support add_signal_handler
                    pass

        runner = await start_health_server(
            host=self.config.host,
            port=self.config.port,
            engine=self.engine,
            router=self.router,
            status_provider=self.exchange_statuses,
            start_time=self.start_time,
        )

        connector = aiohttp.TCPConnector(limit=64, ttl_dns_cache=300)
        try:
            async with aiohttp.ClientSession(connector=connector) as session:
                universe = await resolve_universe(session, self.config)
                self._symbols_by_exchange = universe.symbols_by_exchange

                if self.config.thresholds.warmup_enabled:
                    warmup_tasks = []
                    if ExchangeName.BYBIT in self._symbols_by_exchange:
                        warmup_tasks.append(
                            self.bybit.warmup(
                                session, self._symbols_by_exchange[ExchangeName.BYBIT]
                            )
                        )
                    if ExchangeName.BINANCE in self._symbols_by_exchange:
                        warmup_tasks.append(
                            self.binance.warmup(
                                session, self._symbols_by_exchange[ExchangeName.BINANCE]
                            )
                        )
                    if warmup_tasks:
                        await asyncio.gather(*warmup_tasks)

                await self.router.configure_menu_button(session)
                await self.router.send_startup_notice(
                    session,
                    self._symbols_by_exchange,
                    universe.warnings,
                )

                async def _on_alert(alert: AlertMessage) -> None:
                    await self.router.enqueue_alert(alert)

                core_tasks = [
                    asyncio.create_task(self.router.run_worker(session, stop_event)),
                    asyncio.create_task(self.commands.run(session, stop_event)),
                    asyncio.create_task(self._run_digests(stop_event)),
                    asyncio.create_task(
                        self._run_collectors_with_refresh(session, _on_alert, stop_event)
                    ),
                ]

                await stop_event.wait()
                for task in core_tasks:
                    task.cancel()
                await asyncio.gather(*core_tasks, return_exceptions=True)
        finally:
            await runner.cleanup()

    async def _run_collectors_with_refresh(
        self,
        session: aiohttp.ClientSession,
        on_alert,
        stop_event: asyncio.Event,
    ) -> None:
        """Run exchange collectors and periodically refresh top-N symbol universe."""
        refresh_sec = self.config.universe_refresh_min * 60

        while not stop_event.is_set():
            cycle_stop = asyncio.Event()
            collector_tasks: list[asyncio.Task[None]] = []
            if ExchangeName.BYBIT in self._symbols_by_exchange:
                collector_tasks.append(
                    asyncio.create_task(
                        self.bybit.run(
                            session,
                            self._symbols_by_exchange[ExchangeName.BYBIT],
                            on_alert,
                            cycle_stop,
                        )
                    )
                )
            if ExchangeName.BINANCE in self._symbols_by_exchange:
                collector_tasks.append(
                    asyncio.create_task(
                        self.binance.run(
                            session,
                            self._symbols_by_exchange[ExchangeName.BINANCE],
                            on_alert,
                            cycle_stop,
                        )
                    )
                )

            if self.config.coins_mode != "top":
                await stop_event.wait()
                cycle_stop.set()
                await asyncio.gather(*collector_tasks, return_exceptions=True)
                break

            # Wait until refresh interval or shutdown, checking for symbol list changes
            while not stop_event.is_set():
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=refresh_sec)
                    break
                except asyncio.TimeoutError:
                    new_universe = await resolve_universe(session, self.config)
                    if new_universe.symbols_by_exchange and (
                        new_universe.symbols_by_exchange != self._symbols_by_exchange
                    ):
                        logger.info("Top symbol universe changed; cycling collectors...")
                        self._symbols_by_exchange = new_universe.symbols_by_exchange
                        cycle_stop.set()
                        await asyncio.gather(*collector_tasks, return_exceptions=True)
                        if self.config.thresholds.warmup_enabled:
                            if ExchangeName.BYBIT in self._symbols_by_exchange:
                                await self.bybit.warmup(
                                    session, self._symbols_by_exchange[ExchangeName.BYBIT]
                                )
                            if ExchangeName.BINANCE in self._symbols_by_exchange:
                                await self.binance.warmup(
                                    session, self._symbols_by_exchange[ExchangeName.BINANCE]
                                )
                        break

            if stop_event.is_set():
                cycle_stop.set()
                await asyncio.gather(*collector_tasks, return_exceptions=True)

    async def _run_digests(self, stop_event: asyncio.Event) -> None:
        """Periodically emit summary digests for OI, Volume, and CVD."""
        intervals: dict[MetricType, int] = {
            MetricType.OI: self.config.thresholds.oi_digest_interval_min * 60,
            MetricType.VOLUME: self.config.thresholds.vol_digest_interval_min * 60,
            MetricType.CVD: self.config.thresholds.cvd_digest_interval_min * 60,
        }
        now = time.monotonic()
        next_due = {
            metric: (now + sec) for metric, sec in intervals.items() if sec > 0
        }
        if not next_due:
            await stop_event.wait()
            return

        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=15.0)
                break
            except asyncio.TimeoutError:
                pass

            now = time.monotonic()
            for metric, due_ts in list(next_due.items()):
                if now >= due_ts:
                    next_due[metric] = now + intervals[metric]
                    digest = self.engine.build_digest(metric)
                    if digest is not None:
                        await self.router.enqueue_alert(digest)
