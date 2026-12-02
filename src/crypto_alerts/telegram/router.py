"""Rate-limited Telegram multi-chat / multi-topic alert router."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

import aiohttp

from crypto_alerts.config import TelegramRoutingConfig
from crypto_alerts.formatting import escape_html
from crypto_alerts.models import AlertMessage, ExchangeName, MetricType, TelegramTarget

logger = logging.getLogger(__name__)

TG_API_BASE = "https://api.telegram.org/bot"
MAX_QUEUE_SIZE = 500
SOFT_DROP_THRESHOLD = 450


@dataclass(slots=True)
class _QueuedMessage:
    target: TelegramTarget
    text: str
    is_spike: bool


class TelegramRouter:
    """Dispatches alerts to separate Telegram chats or forum topics with rate limiting."""

    def __init__(self, config: TelegramRoutingConfig) -> None:
        self.config = config
        self._queue: asyncio.Queue[_QueuedMessage] = asyncio.Queue(maxsize=MAX_QUEUE_SIZE)
        self._last_sent_by_chat: dict[int, float] = {}
        self._sent_count: int = 0
        self._dropped_count: int = 0
        self._error_count: int = 0

    @property
    def is_configured(self) -> bool:
        return bool(self.config.bot_token)

    def stats(self) -> dict[str, int]:
        return {
            "tg_sent": self._sent_count,
            "tg_dropped": self._dropped_count,
            "tg_errors": self._error_count,
            "tg_queue": self._queue.qsize(),
        }

    async def enqueue_alert(self, alert: AlertMessage) -> int:
        """Route an AlertMessage to all configured destination chats/topics."""
        destinations = self.config.resolve_destinations(alert.metric, alert.is_spike)
        if not destinations:
            return 0

        queued = 0
        for target in destinations:
            if not alert.is_spike and self._queue.qsize() >= SOFT_DROP_THRESHOLD:
                self._dropped_count += 1
                continue
            item = _QueuedMessage(target=target, text=alert.body_html, is_spike=alert.is_spike)
            try:
                self._queue.put_nowait(item)
                queued += 1
            except asyncio.QueueFull:
                self._dropped_count += 1
                logger.warning("Telegram queue full; dropped message to chat %s", target.chat_id)
        return queued

    async def send_direct(
        self,
        session: aiohttp.ClientSession,
        target: TelegramTarget,
        text: str,
        *,
        reply_markup: dict | None = None,
    ) -> bool:
        """Send a single HTML message directly via Telegram Bot API with 429 retry."""
        if not self.config.bot_token:
            logger.info("[DRY-RUN TG -> %s] %s", target.chat_id, text.splitlines()[0])
            return True

        url = f"{TG_API_BASE}{self.config.bot_token}/sendMessage"
        payload: dict[str, object] = {
            "chat_id": target.chat_id,
            "text": text[:4096],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if target.thread_id is not None:
            payload["message_thread_id"] = target.thread_id
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup

        for attempt in range(3):
            try:
                async with session.post(
                    url,
                    json=payload,
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as resp:
                    if resp.status == 200:
                        self._sent_count += 1
                        return True
                    body = await resp.json(content_type=None)
                    if resp.status == 429:
                        retry_after = float(
                            body.get("parameters", {}).get("retry_after", 3)
                        )
                        logger.warning("Telegram 429 rate limit; sleeping %.1fs", retry_after)
                        await asyncio.sleep(retry_after + 0.3)
                        continue
                    self._error_count += 1
                    logger.warning(
                        "Telegram sendMessage failed (HTTP %d, chat=%s): %s",
                        resp.status,
                        target.chat_id,
                        body,
                    )
                    return False
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if attempt == 2:
                    self._error_count += 1
                    logger.warning("Telegram sendMessage exception: %s", exc)
                    return False
                await asyncio.sleep(1.0 + attempt)
        return False

    async def send_startup_notice(
        self,
        session: aiohttp.ClientSession,
        symbols_by_exchange: dict[ExchangeName, list[str]],
        warnings: list[str],
    ) -> None:
        """Notify unique configured chats that the monitor is online."""
        unique_targets: dict[tuple[int, int | None], TelegramTarget] = {}
        for target in self.config.targets.values():
            unique_targets[target.key()] = target
        if self.config.default_target is not None:
            unique_targets[self.config.default_target.key()] = self.config.default_target

        if not unique_targets:
            logger.warning(
                "No Telegram chat IDs configured (TG_CHAT_* / TG_DEFAULT_CHAT_ID). "
                "Send /chatid to the bot in your chats to obtain IDs."
            )
            return

        ex_lines = [
            f"• <b>{ex.value.upper()}</b>: {len(syms)} монет"
            for ex, syms in symbols_by_exchange.items()
        ]
        warn_block = (
            "\n⚠️ <b>Предупреждения:</b>\n"
            + "\n".join(f"• {escape_html(w)}" for w in warnings)
            if warnings
            else ""
        )
        route_lines = []
        labels = {
            MetricType.OI: "Открытый интерес",
            MetricType.LIQUIDATION: "Ликвидации",
            MetricType.VOLUME: "Объем",
            MetricType.CVD: "CVD",
            MetricType.SPIKE: "Всплески (все метрики)",
        }
        for metric, label in labels.items():
            dests = self.config.resolve_destinations(metric, is_spike=(metric == MetricType.SPIKE))
            dest_str = ", ".join(
                f"{d.chat_id}" + (f" (topic {d.thread_id})" if d.thread_id else "")
                for d in dests
            )
            route_lines.append(f"• {label}: <code>{dest_str or 'не задан'}</code>")

        text = (
            "🟢 <b>Монитор фьючерсов запущен</b>\n\n"
            + "\n".join(ex_lines)
            + "\n\n<b>Маршрутизация чатов:</b>\n"
            + "\n".join(route_lines)
            + warn_block
            + "\n\nКоманды: /status /top /coin /chatid /help"
        )

        # Send startup banner once to default or spikes/first unique target
        primary = (
            self.config.default_target
            or self.config.targets.get(MetricType.SPIKE)
            or next(iter(unique_targets.values()))
        )
        await self.send_direct(session, primary, text)

    async def configure_menu_button(self, session: aiohttp.ClientSession) -> None:
        """Register Telegram Menu Button to open the Mini App when an HTTPS URL is configured."""
        webapp_url = self.config.webapp_url
        if not self.config.bot_token or not webapp_url.startswith("https://"):
            return
        url = f"{TG_API_BASE}{self.config.bot_token}/setChatMenuButton"
        payload = {
            "menu_button": {
                "type": "web_app",
                "text": "Дашборд",
                "web_app": {"url": webapp_url},
            }
        }
        try:
            async with session.post(
                url,
                json=payload,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status == 200:
                    logger.info("Telegram Mini App menu button configured: %s", webapp_url)
                else:
                    logger.warning("setChatMenuButton failed (HTTP %d)", resp.status)
        except Exception as exc:
            logger.debug("setChatMenuButton error: %s", exc)

    async def run_worker(
        self,
        session: aiohttp.ClientSession,
        stop_event: asyncio.Event,
    ) -> None:
        """Drain outgoing alert queue respecting per-chat and global pacing."""
        while not stop_event.is_set() or not self._queue.empty():
            try:
                item = await asyncio.wait_for(self._queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue

            try:
                now = time.monotonic()
                last = self._last_sent_by_chat.get(item.target.chat_id, 0.0)
                wait_for_chat = 1.1 - (now - last)
                if wait_for_chat > 0:
                    await asyncio.sleep(wait_for_chat)

                await self.send_direct(session, item.target, item.text)
                self._last_sent_by_chat[item.target.chat_id] = time.monotonic()
                await asyncio.sleep(0.05)
            finally:
                self._queue.task_done()
