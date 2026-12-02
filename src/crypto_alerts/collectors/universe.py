"""Dynamic altcoin & memecoin symbol universe selection for Bybit and Binance."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import aiohttp

from crypto_alerts.classification import classify_symbol
from crypto_alerts.config import AppConfig
from crypto_alerts.models import CoinCategory, ExchangeName

logger = logging.getLogger(__name__)

BYBIT_TICKERS_URL = "https://api.bybit.com/v5/market/tickers"
BINANCE_EXCHANGE_INFO_URL = "https://fapi.binance.com/fapi/v1/exchangeInfo"
BINANCE_TICKER_24H_URL = "https://fapi.binance.com/fapi/v1/ticker/24hr"


@dataclass(slots=True)
class TickerCandidate:
    """Exchange ticker metadata used to rank altcoins & memecoins."""

    symbol: str
    turnover_24h: float
    abs_change_pct: float
    category: CoinCategory


@dataclass(slots=True)
class UniverseResult:
    """Resolved symbols per exchange, category map, and non-fatal warnings."""

    symbols_by_exchange: dict[ExchangeName, list[str]]
    categories: dict[str, CoinCategory] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def _rank_candidates(
    candidates: list[TickerCandidate],
    valid_set: set[str],
    config: AppConfig,
) -> list[str]:
    if config.coins_mode == "only":
        chosen = [
            s
            for s in config.only_symbols
            if s not in config.exclude_symbols and (not valid_set or s in valid_set)
        ]
        return list(dict.fromkeys(chosen))

    filtered = [
        c
        for c in candidates
        if c.symbol not in config.exclude_symbols
        and c.turnover_24h >= config.min_turnover_24h_usd
    ]
    if config.coins_mode == "memes":
        meme_only = [c for c in filtered if c.category == CoinCategory.MEME]
        if meme_only:
            filtered = meme_only

    if config.coins_mode in {"alts", "memes"}:
        # Score by volatility/activity + bonus for memecoins, weighted toward healthy liquidity
        filtered.sort(
            key=lambda c: (
                (1.45 if c.category == CoinCategory.MEME else 1.0)
                * (max(1.0, c.abs_change_pct) ** 0.55)
                * (max(c.turnover_24h, 1.0) ** 0.40)
            ),
            reverse=True,
        )
    else:
        filtered.sort(key=lambda c: c.turnover_24h, reverse=True)

    selected = [c.symbol for c in filtered[: config.top_coins_count]]

    if config.coins_mode != "memes":
        for extra in config.extra_symbols:
            if extra in config.exclude_symbols:
                continue
            if (not valid_set or extra in valid_set) and extra not in selected:
                selected.append(extra)
    return selected


async def _fetch_bybit_universe(
    session: aiohttp.ClientSession,
    config: AppConfig,
) -> tuple[list[str], str | None]:
    try:
        async with session.get(
            BYBIT_TICKERS_URL,
            params={"category": "linear"},
            timeout=aiohttp.ClientTimeout(total=15),
        ) as resp:
            if resp.status in {403, 451}:
                return [], (
                    f"Bybit вернул HTTP {resp.status} (блокировка по региону/IP). "
                    "Рекомендуется регион сервера в Европе (например Frankfurt)."
                )
            resp.raise_for_status()
            payload = await resp.json()
    except Exception as exc:
        logger.warning("Failed to fetch Bybit tickers universe: %s", exc)
        fallback = list(
            config.only_symbols if config.coins_mode == "only" else config.extra_symbols
        )
        return fallback, f"Bybit REST недоступен при старте ({exc}); взят резервный список монет."

    rows = payload.get("result", {}).get("list", [])
    candidates: list[TickerCandidate] = []
    valid_set: set[str] = set()
    for row in rows:
        sym = str(row.get("symbol", "")).upper()
        if not sym.endswith("USDT"):
            continue
        valid_set.add(sym)
        try:
            turnover = float(row.get("turnover24h") or 0.0)
        except (TypeError, ValueError):
            turnover = 0.0
        try:
            abs_chg = abs(float(row.get("price24hPcnt") or 0.0) * 100.0)
        except (TypeError, ValueError):
            abs_chg = 0.0
        candidates.append(
            TickerCandidate(
                symbol=sym,
                turnover_24h=turnover,
                abs_change_pct=abs_chg,
                category=classify_symbol(sym),
            )
        )

    return _rank_candidates(candidates, valid_set, config), None


async def _fetch_binance_universe(
    session: aiohttp.ClientSession,
    config: AppConfig,
    peer_symbols: list[str] | None = None,
) -> tuple[list[str], str | None]:
    timeout = aiohttp.ClientTimeout(total=15)
    valid_set: set[str] = set()
    try:
        async with session.get(BINANCE_EXCHANGE_INFO_URL, timeout=timeout) as resp:
            if resp.status == 451:
                return [], (
                    "Binance Futures вернул HTTP 451 (US/региональная блокировка IP). "
                    "Для Binance используйте европейский регион хостинга (например Render Frankfurt)."
                )
            resp.raise_for_status()
            info = await resp.json()

        for item in info.get("symbols", []):
            if (
                item.get("status") == "TRADING"
                and item.get("contractType") == "PERPETUAL"
                and item.get("quoteAsset") == "USDT"
            ):
                valid_set.add(str(item["symbol"]).upper())

        if config.coins_mode == "only":
            return _rank_candidates([], valid_set, config), None

        async with session.get(BINANCE_TICKER_24H_URL, timeout=timeout) as resp:
            if resp.status == 451:
                return [], "Binance Futures вернул HTTP 451 (региональная блокировка IP)."
            resp.raise_for_status()
            tickers = await resp.json()
    except Exception as exc:
        logger.warning("Failed to fetch Binance universe: %s", exc)
        if config.coins_mode == "only":
            fallback = list(config.only_symbols)
        elif peer_symbols:
            fallback = [s for s in peer_symbols if not valid_set or s in valid_set]
        else:
            fallback = list(config.extra_symbols)
        return fallback, f"Binance REST ограничен ({exc}); для WS взят общий список монет ({len(fallback)})."

    candidates: list[TickerCandidate] = []
    for row in tickers:
        sym = str(row.get("symbol", "")).upper()
        if sym not in valid_set:
            continue
        try:
            quote_vol = float(row.get("quoteVolume") or 0.0)
        except (TypeError, ValueError):
            quote_vol = 0.0
        try:
            abs_chg = abs(float(row.get("priceChangePercent") or 0.0))
        except (TypeError, ValueError):
            abs_chg = 0.0
        candidates.append(
            TickerCandidate(
                symbol=sym,
                turnover_24h=quote_vol,
                abs_change_pct=abs_chg,
                category=classify_symbol(sym),
            )
        )

    return _rank_candidates(candidates, valid_set, config), None


async def resolve_universe(
    session: aiohttp.ClientSession,
    config: AppConfig,
) -> UniverseResult:
    """Resolve tracked USDT futures symbols for each configured exchange."""
    symbols_by_exchange: dict[ExchangeName, list[str]] = {}
    categories: dict[str, CoinCategory] = {}
    warnings: list[str] = []

    for exchange in config.exchanges:
        if exchange == ExchangeName.BYBIT:
            syms, warn = await _fetch_bybit_universe(session, config)
        elif exchange == ExchangeName.BINANCE:
            syms, warn = await _fetch_binance_universe(
                session,
                config,
                peer_symbols=symbols_by_exchange.get(ExchangeName.BYBIT),
            )
        else:
            continue

        if warn:
            warnings.append(warn)
            logger.warning(warn)
        if syms:
            symbols_by_exchange[exchange] = syms
            for s in syms:
                categories[s] = classify_symbol(s)
            memes = sum(1 for s in syms if categories[s] == CoinCategory.MEME)
            logger.info(
                "Universe %s: %d symbols (%d memes, %d alts) [%s...]",
                exchange.value,
                len(syms),
                memes,
                len(syms) - memes,
                ", ".join(syms[:6]),
            )
        else:
            logger.warning("Universe %s resolved 0 symbols; exchange stream skipped.", exchange.value)

    return UniverseResult(
        symbols_by_exchange=symbols_by_exchange,
        categories=categories,
        warnings=warnings,
    )
