"""Lightweight Telegram long-polling command handler (/chatid, /status, /top, /coin, /help)."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Callable

import aiohttp

from crypto_alerts.formatting import escape_html
from crypto_alerts.metrics_engine import MetricsEngine
from crypto_alerts.models import MetricType, TelegramTarget
from crypto_alerts.telegram.router import TG_API_BASE, TelegramRouter

logger = logging.getLogger(__name__)


def _read_rss_mb() -> float | None:
    try:
        with open("/proc/self/status", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    kb = int(line.split()[1])
                    return kb / 1024.0
    except OSError:
        return None
    return None


class TelegramCommandPoller:
    """Polls getUpdates and responds to interactive diagnostic and screening commands."""

    def __init__(
        self,
        router: TelegramRouter,
        engine: MetricsEngine,
        status_provider: Callable[[], dict[str, str]],
        start_time: float,
    ) -> None:
        self.router = router
        self.engine = engine
        self.status_provider = status_provider
        self.start_time = start_time
        self._offset: int = 0

    async def run(
        self,
        session: aiohttp.ClientSession,
        stop_event: asyncio.Event,
    ) -> None:
        """Run Telegram getUpdates long-polling loop."""
        cfg = self.router.config
        if not cfg.bot_token or not cfg.commands_enabled:
            return

        url = f"{TG_API_BASE}{cfg.bot_token}/getUpdates"
        backoff = 2.0

        while not stop_event.is_set():
            try:
                async with session.get(
                    url,
                    params={
                        "offset": self._offset,
                        "timeout": 25,
                        "allowed_updates": '["message","channel_post"]',
                    },
                    timeout=aiohttp.ClientTimeout(total=35),
                ) as resp:
                    if resp.status == 409:
                        logger.warning(
                            "Telegram getUpdates conflict (409): another bot instance is running."
                        )
                        await asyncio.sleep(10)
                        continue
                    if resp.status != 200:
                        await asyncio.sleep(backoff)
                        backoff = min(30.0, backoff * 2.0)
                        continue
                    payload = await resp.json()
                    backoff = 2.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Telegram getUpdates poll error: %s", exc)
                await asyncio.sleep(backoff)
                backoff = min(30.0, backoff * 2.0)
                continue

            for upd in payload.get("result", []):
                self._offset = max(self._offset, int(upd["update_id"]) + 1)
                msg = upd.get("message") or upd.get("channel_post")
                if not isinstance(msg, dict):
                    continue
                await self._handle_message(session, msg)

    async def _handle_message(
        self,
        session: aiohttp.ClientSession,
        msg: dict,
    ) -> None:
        text = str(msg.get("text") or "").strip()
        if not text.startswith("/"):
            return

        chat = msg.get("chat", {})
        chat_id = chat.get("id")
        if chat_id is None:
            return
        chat_id = int(chat_id)
        thread_id = msg.get("message_thread_id")
        target = TelegramTarget(
            chat_id=chat_id,
            thread_id=int(thread_id) if thread_id is not None else None,
        )

        allowed = self.router.config.allowed_command_chats
        if allowed and chat_id not in allowed:
            return

        parts = text.split(maxsplit=1)
        cmd = parts[0].split("@", 1)[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        chat_type = str(chat.get("type") or "")

        reply = self._build_reply(cmd, arg, target, str(chat.get("title") or chat.get("username") or ""))
        if reply:
            reply_markup = self._build_reply_markup(cmd, chat_type)
            await self.router.send_direct(session, target, reply, reply_markup=reply_markup)

    def _build_reply_markup(self, cmd: str, chat_type: str) -> dict | None:
        webapp_url = self.router.config.webapp_url
        if cmd in {"/start", "/help", "/app", "/menu"} and webapp_url.startswith("https://"):
            if chat_type == "private":
                return {
                    "inline_keyboard": [
                        [{"text": "📊 Открыть Mini App (Альт & Мем)", "web_app": {"url": webapp_url}}]
                    ]
                }
            return {
                "inline_keyboard": [
                    [{"text": "🌐 Открыть дашборд", "url": webapp_url}]
                ]
            }
        return None

    def _build_reply(
        self,
        cmd: str,
        arg: str,
        target: TelegramTarget,
        chat_title: str,
    ) -> str | None:
        if cmd == "/chatid":
            thread_line = (
                f"\n🧵 Topic ID (<code>TG_THREAD_*</code>): <code>{target.thread_id}</code>"
                if target.thread_id is not None
                else "\n🧵 Topic ID: <i>не в ветке (оставьте пустым)</i>"
            )
            title_line = f"\n💬 Чат: <b>{escape_html(chat_title)}</b>" if chat_title else ""
            return (
                f"🆔 Chat ID: <code>{target.chat_id}</code>"
                f"{thread_line}"
                f"{title_line}"
            )

        if cmd in {"/start", "/help", "/app", "/menu"}:
            webapp_url = self.router.config.webapp_url
            app_note = (
                f"\n\n📱 <b>Mini App:</b> нажмите кнопку ниже для интерактивной панели по каждой метрике."
                if webapp_url.startswith("https://")
                else "\n\n📱 <i>Mini App станет доступен в Telegram сразу после деплоя на HTTPS (Render/Koyeb/HF Spaces) или указания WEBAPP_URL.</i>"
            )
            return (
                "🤖 <b>Alt &amp; Meme Pulse — Аналитика фьючерсов</b>\n\n"
                "Отслеживаются активные <b>альткоины и мемкоины</b> (Bybit + Binance):\n"
                "• ⚡ Всплески по всем метрикам\n"
                "• 📊 Открытый интерес (OI)\n"
                "• 💥 Ликвидации и каскады\n"
                "• 📈 Объем торгов\n"
                "• ⚖️ Кумулятивная дельта объемов (CVD)\n\n"
                "<b>Команды:</b>\n"
                "• /app — открыть Mini App\n"
                "• /chatid — показать ID этого чата и темы\n"
                "• /status — состояние бирж и счетчики\n"
                "• /top — текущие лидеры по OI, Объему и CVD\n"
                "• /coin PEPE — мгновенная сводка по монете"
                f"{app_note}"
            )

        if cmd == "/status":
            uptime_sec = int(time.monotonic() - self.start_time)
            hours, rem = divmod(uptime_sec, 3600)
            mins, secs = divmod(rem, 60)
            est = self.engine.stats_snapshot()
            tst = self.router.stats()
            ex_status = self.status_provider()
            ex_lines = "\n".join(
                f"• <b>{k}</b>: {escape_html(v)}" for k, v in ex_status.items()
            )
            rss = _read_rss_mb()
            mem_line = f"\n🧠 RAM: <b>{rss:.1f} MB</b>" if rss is not None else ""
            return (
                f"🟢 <b>Статус сервиса</b>\n"
                f"⏱ Аптайм: <b>{hours}ч {mins}м {secs}с</b> | PID: {os.getpid()}"
                f"{mem_line}\n\n"
                f"<b>Подключения к биржам:</b>\n{ex_lines}\n\n"
                f"<b>Статистика движка:</b>\n"
                f"• Потоков монет: {est['tracked_streams']}\n"
                f"• Сделок/свечей: {est['trade_updates']:,} | OI замеров: {est['oi_samples']:,}\n"
                f"• Ликвидаций обработано: {est['liquidations']:,}\n"
                f"• Алертов: {est['alerts_emitted']} (всплесков: {est['spikes_emitted']})\n"
                f"• Telegram отправлено: {tst['tg_sent']} | Очередь: {tst['tg_queue']} | Ошибок: {tst['tg_errors']}"
            )

        if cmd == "/coin":
            if not arg:
                return "Использование: <code>/coin BTC</code> или <code>/coin SOLUSDT</code>"
            return self.engine.format_coin_report(arg)

        if cmd == "/top":
            sections: list[str] = []
            for metric in (MetricType.OI, MetricType.VOLUME, MetricType.CVD):
                digest = self.engine.build_digest(metric)
                if digest is not None:
                    sections.append(digest.body_html)
            if not sections:
                return "⏳ Данных пока недостаточно — подождите 1–2 минуты после запуска."
            return "\n\n──────────────\n\n".join(sections)

        return None
