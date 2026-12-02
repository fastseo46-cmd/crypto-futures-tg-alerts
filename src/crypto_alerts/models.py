"""Domain models for market feeds, metrics state, and outgoing alerts."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class ExchangeName(StrEnum):
    """Supported derivatives exchanges."""

    BYBIT = "bybit"
    BINANCE = "binance"


class MetricType(StrEnum):
    """Alert categories mapped to Telegram destinations."""

    OI = "oi"
    LIQUIDATION = "liquidation"
    VOLUME = "volume"
    CVD = "cvd"
    SPIKE = "spike"


class LiquidationSide(StrEnum):
    """Position side that was liquidated."""

    LONG = "LONG"
    SHORT = "SHORT"


class CoinCategory(StrEnum):
    """Market segment classification for tracked futures contracts."""

    MEME = "meme"
    ALT = "alt"


@dataclass(frozen=True, slots=True)
class TelegramTarget:
    """Telegram chat and optional forum topic destination."""

    chat_id: int
    thread_id: int | None = None

    def key(self) -> tuple[int, int | None]:
        """Return a hashable deduplication key."""
        return (self.chat_id, self.thread_id)


@dataclass(frozen=True, slots=True)
class OpenInterestSample:
    """Normalized open interest snapshot for one exchange/symbol."""

    exchange: ExchangeName
    symbol: str
    ts_ms: int
    oi_contracts: float
    oi_usd: float
    price: float


@dataclass(frozen=True, slots=True)
class LiquidationEvent:
    """Normalized forced liquidation order."""

    exchange: ExchangeName
    symbol: str
    ts_ms: int
    side: LiquidationSide
    qty: float
    price: float
    usd_value: float


@dataclass(frozen=True, slots=True)
class CandleFlowSnapshot:
    """Cumulative 1-minute candle snapshot (used for Binance kline_1m)."""

    exchange: ExchangeName
    symbol: str
    ts_ms: int
    candle_start_ms: int
    open_price: float
    close_price: float
    quote_vol_usd: float
    taker_buy_usd: float
    is_closed: bool


@dataclass(frozen=True, slots=True)
class TradeTick:
    """Normalized executed taker trade (used for Bybit publicTrade)."""

    exchange: ExchangeName
    symbol: str
    ts_ms: int
    price: float
    qty: float
    is_buyer_maker_sell: bool  # True if taker sold (Sell), False if taker bought (Buy)

    @property
    def usd_value(self) -> float:
        """Return notional trade value in USD."""
        return self.price * self.qty


@dataclass(frozen=True, slots=True)
class AlertMessage:
    """Generated alert ready for Telegram routing."""

    metric: MetricType
    is_spike: bool
    exchange: ExchangeName | None
    symbol: str | None
    title: str
    body_html: str
    ts_ms: int
    dedup_key: str | None = None
