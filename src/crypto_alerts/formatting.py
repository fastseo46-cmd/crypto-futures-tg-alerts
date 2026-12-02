"""Formatting helpers for Russian HTML Telegram alerts and digests."""

from __future__ import annotations

import html
from datetime import datetime, timezone

from crypto_alerts.models import ExchangeName


def escape_html(text: str) -> str:
    """Escape dynamic strings for Telegram HTML parse mode."""
    return html.escape(text, quote=False)


def format_usd(value: float, *, signed: bool = False) -> str:
    """Format USD amounts compactly ($1.24M, $450.2K, -$32.1K)."""
    abs_val = abs(value)
    sign = ""
    if value < 0:
        sign = "-"
    elif signed and value > 0:
        sign = "+"

    if abs_val >= 1_000_000_000:
        return f"{sign}${abs_val / 1_000_000_000:.2f}B"
    if abs_val >= 1_000_000:
        return f"{sign}${abs_val / 1_000_000:.2f}M"
    if abs_val >= 1_000:
        return f"{sign}${abs_val / 1_000:.1f}K"
    return f"{sign}${abs_val:,.0f}"


def format_pct(value: float, *, signed: bool = True) -> str:
    """Format percentages cleanly."""
    if signed:
        return f"{value:+.2f}%"
    return f"{value:.2f}%"


def format_price(price: float) -> str:
    """Format price with precision appropriate to magnitude."""
    if price <= 0:
        return "0"
    if price >= 1000:
        return f"{price:,.2f}"
    if price >= 1:
        return f"{price:,.4f}".rstrip("0").rstrip(".")
    if price >= 0.01:
        return f"{price:.5f}".rstrip("0").rstrip(".")
    return f"{price:.8f}".rstrip("0").rstrip(".")


def exchange_badge(exchange: ExchangeName) -> str:
    """Return readable exchange label."""
    return "Bybit" if exchange == ExchangeName.BYBIT else "Binance"


def format_utc_time(ts_ms: int) -> str:
    """Format millisecond timestamp as HH:MM:SS UTC."""
    dt = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)
    return dt.strftime("%H:%M:%S UTC")
