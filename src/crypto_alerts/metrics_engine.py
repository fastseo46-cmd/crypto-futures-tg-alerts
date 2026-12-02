"""Stateful real-time metrics engine for OI, Liquidations, Volume, CVD, and Spikes."""

from __future__ import annotations

import math
import time
from collections import deque
from dataclasses import dataclass, field

from crypto_alerts.classification import classify_symbol
from crypto_alerts.config import ThresholdsConfig
from crypto_alerts.formatting import (
    escape_html,
    exchange_badge,
    format_pct,
    format_price,
    format_usd,
    format_utc_time,
)
from crypto_alerts.models import (
    AlertMessage,
    CandleFlowSnapshot,
    CoinCategory,
    ExchangeName,
    LiquidationEvent,
    LiquidationSide,
    MetricType,
    OpenInterestSample,
    TradeTick,
)

MINUTE_MS = 60_000
OI_HISTORY_STEP_MS = 15_000


@dataclass(slots=True)
class MinuteFlowBar:
    """Aggregated 1-minute trade volume and taker delta bucket."""

    minute_ms: int
    open_price: float
    close_price: float
    vol_usd: float = 0.0
    buy_usd: float = 0.0

    @property
    def sell_usd(self) -> float:
        return max(0.0, self.vol_usd - self.buy_usd)

    @property
    def delta_usd(self) -> float:
        return self.buy_usd - self.sell_usd

    @property
    def dominance(self) -> float:
        if self.vol_usd <= 0:
            return 0.0
        return abs(self.delta_usd) / self.vol_usd


@dataclass(slots=True)
class OIPoint:
    """Sampled Open Interest point for rolling change calculation."""

    ts_ms: int
    oi_usd: float
    oi_contracts: float
    price: float


@dataclass(slots=True)
class SymbolState:
    """Per-(exchange, symbol) rolling metrics state."""

    exchange: ExchangeName
    symbol: str
    category: CoinCategory = CoinCategory.ALT
    last_price: float = 0.0
    last_update_ms: int = 0

    # Open Interest
    latest_oi_usd: float = 0.0
    latest_oi_contracts: float = 0.0
    oi_history: deque[OIPoint] = field(default_factory=lambda: deque(maxlen=240))
    oi_5m_pct_history: deque[float] = field(default_factory=lambda: deque(maxlen=60))
    last_oi_5m_recorded_ms: int = 0

    # Volume & CVD
    active_bar: MinuteFlowBar | None = None
    history_bars: deque[MinuteFlowBar] = field(default_factory=lambda: deque(maxlen=120))
    session_cvd_usd: float = 0.0
    last_candle_start_ms: int = 0
    last_candle_vol_usd: float = 0.0
    last_candle_buy_usd: float = 0.0

    # Liquidations
    liq_window: deque[LiquidationEvent] = field(default_factory=deque)
    liq_24h_long_usd: float = 0.0
    liq_24h_short_usd: float = 0.0
    liq_recent_minutes: deque[tuple[int, float, float]] = field(
        default_factory=lambda: deque(maxlen=60)
    )
    last_cluster_alert_usd: float = 0.0


class MetricsEngine:
    """Tracks metrics across exchanges/symbols and emits alerts and digests."""

    def __init__(self, thresholds: ThresholdsConfig) -> None:
        self.thresholds = thresholds
        self._states: dict[tuple[ExchangeName, str], SymbolState] = {}
        self._cooldowns: dict[tuple[str, ...], int] = {}
        self._recent_events: deque[dict] = deque(maxlen=180)
        self._recent_liquidations: deque[dict] = deque(maxlen=150)
        self._cascade_count: int = 0
        self._stats = {
            "oi_samples": 0,
            "liquidations": 0,
            "trade_updates": 0,
            "alerts_emitted": 0,
            "spikes_emitted": 0,
        }

    def get_state(self, exchange: ExchangeName, symbol: str) -> SymbolState:
        """Return or initialize state for an exchange/symbol pair."""
        norm = symbol.upper()
        key = (exchange, norm)
        state = self._states.get(key)
        if state is None:
            state = SymbolState(
                exchange=exchange,
                symbol=norm,
                category=classify_symbol(norm),
            )
            self._states[key] = state
        return state

    def stats_snapshot(self) -> dict[str, int]:
        """Return operational counters."""
        return {
            **self._stats,
            "tracked_streams": len(self._states),
        }

    def _can_emit(self, cooldown_key: tuple[str, ...], now_ms: int) -> bool:
        cooldown_ms = self.thresholds.alert_cooldown_sec * 1000
        last_ms = self._cooldowns.get(cooldown_key)
        if last_ms is not None and (now_ms - last_ms) < cooldown_ms:
            return False
        self._cooldowns[cooldown_key] = now_ms
        return True

    def _record_alert(
        self,
        alert: AlertMessage,
        *,
        summary: str = "",
        extra: dict | None = None,
    ) -> AlertMessage:
        self._stats["alerts_emitted"] += 1
        if alert.is_spike:
            self._stats["spikes_emitted"] += 1
        if alert.symbol is not None and alert.exchange is not None:
            category = classify_symbol(alert.symbol).value
            event_rec = {
                "metric": alert.metric.value,
                "is_spike": alert.is_spike,
                "exchange": alert.exchange.value,
                "symbol": alert.symbol,
                "category": category,
                "summary": summary or alert.title,
                "ts_ms": alert.ts_ms,
                **(extra or {}),
            }
            self._recent_events.appendleft(event_rec)
        return alert

    # ------------------------------------------------------------------
    # Warmup (no alerts emitted)
    # ------------------------------------------------------------------
    def warmup_bars(
        self,
        exchange: ExchangeName,
        symbol: str,
        bars: list[MinuteFlowBar],
    ) -> None:
        """Seed completed 1m bars from REST warmup without firing alerts."""
        if not bars:
            return
        state = self.get_state(exchange, symbol)
        bars_sorted = sorted(bars, key=lambda b: b.minute_ms)
        state.history_bars.clear()
        state.session_cvd_usd = 0.0
        for bar in bars_sorted:
            state.history_bars.append(bar)
            state.session_cvd_usd += bar.delta_usd
            state.last_price = bar.close_price or state.last_price
            state.last_update_ms = max(state.last_update_ms, bar.minute_ms + MINUTE_MS)

    def warmup_oi(
        self,
        exchange: ExchangeName,
        symbol: str,
        points: list[OIPoint],
    ) -> None:
        """Seed Open Interest baseline history from REST warmup."""
        if not points:
            return
        state = self.get_state(exchange, symbol)
        for pt in sorted(points, key=lambda p: p.ts_ms):
            if pt.oi_usd <= 0:
                continue
            state.oi_history.append(pt)
            state.latest_oi_usd = pt.oi_usd
            state.latest_oi_contracts = pt.oi_contracts
            if pt.price > 0:
                state.last_price = pt.price
            state.last_update_ms = max(state.last_update_ms, pt.ts_ms)

    # ------------------------------------------------------------------
    # Open Interest ingestion & evaluation
    # ------------------------------------------------------------------
    def apply_oi_sample(self, sample: OpenInterestSample) -> list[AlertMessage]:
        """Ingest an Open Interest update and check for notable moves / spikes."""
        self._stats["oi_samples"] += 1
        state = self.get_state(sample.exchange, sample.symbol)
        price = sample.price if sample.price > 0 else state.last_price
        oi_usd = sample.oi_usd
        if oi_usd <= 0 and sample.oi_contracts > 0 and price > 0:
            oi_usd = sample.oi_contracts * price
        if oi_usd <= 0:
            return []

        state.latest_oi_usd = oi_usd
        if sample.oi_contracts > 0:
            state.latest_oi_contracts = sample.oi_contracts
        if price > 0:
            state.last_price = price
        state.last_update_ms = max(state.last_update_ms, sample.ts_ms)

        if (
            not state.oi_history
            or (sample.ts_ms - state.oi_history[-1].ts_ms) >= OI_HISTORY_STEP_MS
        ):
            state.oi_history.append(
                OIPoint(
                    ts_ms=sample.ts_ms,
                    oi_usd=oi_usd,
                    oi_contracts=sample.oi_contracts,
                    price=price,
                )
            )

        oi_5m = self._compute_oi_change(state, sample.ts_ms, lookback_ms=5 * MINUTE_MS)
        if oi_5m is None:
            return []

        pct_5m, delta_usd_5m, price_pct_5m = oi_5m
        if (sample.ts_ms - state.last_oi_5m_recorded_ms) >= MINUTE_MS:
            state.oi_5m_pct_history.append(pct_5m)
            state.last_oi_5m_recorded_ms = sample.ts_ms

        zscore = self._compute_oi_zscore(state, pct_5m)
        if abs(delta_usd_5m) < self.thresholds.oi_min_usd:
            return []

        is_spike = abs(pct_5m) >= self.thresholds.oi_spike_pct or (
            zscore is not None
            and abs(zscore) >= self.thresholds.oi_spike_zscore
            and abs(pct_5m) >= self.thresholds.oi_event_pct
        )
        is_event = abs(pct_5m) >= self.thresholds.oi_event_pct

        if not is_spike and not is_event:
            return []

        direction = "UP" if pct_5m > 0 else "DOWN"
        tier = "spike" if is_spike else "event"
        if not self._can_emit(("oi", tier, sample.exchange.value, state.symbol, direction), sample.ts_ms):
            return []

        regime = _describe_oi_price_regime(pct_5m, price_pct_5m)
        header = (
            f"⚡ <b>ВСПЛЕСК ОТКРЫТОГО ИНТЕРЕСА</b> | #{escape_html(state.symbol)}"
            if is_spike
            else f"📊 <b>Открытый интерес</b> | #{escape_html(state.symbol)}"
        )
        z_line = f"\n📐 Z-score: <b>{zscore:+.2f}σ</b>" if zscore is not None else ""
        price_str = f" (${format_price(price)})" if price > 0 else ""
        body = (
            f"{header}\n"
            f"🏦 Биржа: <b>{exchange_badge(sample.exchange)}</b>\n"
            f"📈 Изменение OI (5м): <b>{format_pct(pct_5m)}</b> ({format_usd(delta_usd_5m, signed=True)})\n"
            f"💰 Текущий OI: <b>{format_usd(oi_usd)}</b>\n"
            f"🏷 Цена (5м): <b>{format_pct(price_pct_5m)}</b>{price_str}"
            f"{z_line}\n"
            f"💡 Интерпретация: <i>{regime}</i>\n"
            f"🕒 {format_utc_time(sample.ts_ms)}"
        )
        return [
            self._record_alert(
                AlertMessage(
                    metric=MetricType.OI,
                    is_spike=is_spike,
                    exchange=sample.exchange,
                    symbol=state.symbol,
                    title=header,
                    body_html=body,
                    ts_ms=sample.ts_ms,
                ),
                summary=f"OI 5м {format_pct(pct_5m)} ({format_usd(delta_usd_5m, signed=True)}) • {regime}",
                extra={
                    "pct": round(pct_5m, 2),
                    "value_usd": round(delta_usd_5m, 2),
                    "oi_usd": round(oi_usd, 2),
                    "price": price,
                    "price_pct": round(price_pct_5m, 2),
                    "zscore": round(zscore, 2) if zscore is not None else None,
                    "regime": regime,
                },
            )
        ]

    def _compute_oi_change(
        self,
        state: SymbolState,
        now_ms: int,
        lookback_ms: int,
    ) -> tuple[float, float, float] | None:
        if len(state.oi_history) < 2:
            return None
        target_ms = now_ms - lookback_ms
        # Pick the sample closest to target_ms, requiring at least 60% of lookback elapsed
        min_elapsed = int(lookback_ms * 0.6)
        candidates = [pt for pt in state.oi_history if (now_ms - pt.ts_ms) >= min_elapsed]
        if not candidates:
            return None
        ref = min(candidates, key=lambda pt: abs(pt.ts_ms - target_ms))
        if ref.oi_usd <= 0:
            return None
        delta_usd = state.latest_oi_usd - ref.oi_usd
        pct = (delta_usd / ref.oi_usd) * 100.0
        price_pct = 0.0
        if ref.price > 0 and state.last_price > 0:
            price_pct = ((state.last_price - ref.price) / ref.price) * 100.0
        return pct, delta_usd, price_pct

    def _compute_oi_zscore(self, state: SymbolState, current_pct: float) -> float | None:
        hist = list(state.oi_5m_pct_history)
        if len(hist) < 12:
            return None
        mean = sum(hist) / len(hist)
        variance = sum((x - mean) ** 2 for x in hist) / len(hist)
        std = math.sqrt(variance)
        if std < 0.05:
            return None
        return (current_pct - mean) / std

    # ------------------------------------------------------------------
    # Liquidations ingestion & evaluation
    # ------------------------------------------------------------------
    def apply_liquidation(self, event: LiquidationEvent) -> list[AlertMessage]:
        """Ingest a forced liquidation and emit single / cascade alerts."""
        self._stats["liquidations"] += 1
        state = self.get_state(event.exchange, event.symbol)
        if event.price > 0:
            state.last_price = event.price
        state.last_update_ms = max(state.last_update_ms, event.ts_ms)

        if event.side == LiquidationSide.LONG:
            state.liq_24h_long_usd += event.usd_value
        else:
            state.liq_24h_short_usd += event.usd_value

        if event.usd_value >= max(1_000.0, self.thresholds.liq_single_min_usd * 0.25):
            self._recent_liquidations.appendleft(
                {
                    "exchange": event.exchange.value,
                    "symbol": state.symbol,
                    "category": state.category.value,
                    "side": event.side.value,
                    "usd_value": round(event.usd_value, 2),
                    "price": event.price,
                    "qty": event.qty,
                    "ts_ms": event.ts_ms,
                    "is_spike": event.usd_value >= self.thresholds.liq_spike_single_usd,
                    "is_cascade": False,
                }
            )

        state.liq_window.append(event)
        cutoff = event.ts_ms - (self.thresholds.liq_cluster_window_sec * 1000)
        while state.liq_window and state.liq_window[0].ts_ms < cutoff:
            state.liq_window.popleft()

        cluster_long = sum(
            e.usd_value for e in state.liq_window if e.side == LiquidationSide.LONG
        )
        cluster_short = sum(
            e.usd_value for e in state.liq_window if e.side == LiquidationSide.SHORT
        )
        cluster_total = cluster_long + cluster_short
        cluster_count = len(state.liq_window)

        alerts: list[AlertMessage] = []
        dominant_side = (
            LiquidationSide.LONG if cluster_long >= cluster_short else LiquidationSide.SHORT
        )

        # 1. Cascade cluster spike check
        if (
            cluster_total >= self.thresholds.liq_cluster_spike_usd
            and cluster_count >= 2
            and event.usd_value >= max(1_000.0, self.thresholds.liq_single_min_usd * 0.25)
        ):
            if self._can_emit(
                ("liq_cluster", event.exchange.value, state.symbol, dominant_side.value),
                event.ts_ms,
            ):
                side_ru = "ЛОНГОВ 🔻" if dominant_side == LiquidationSide.LONG else "ШОРТОВ 🟢"
                header = f"💥 <b>КАСКАД ЛИКВИДАЦИЙ {side_ru}</b> | #{escape_html(state.symbol)}"
                body = (
                    f"{header}\n"
                    f"🏦 Биржа: <b>{exchange_badge(event.exchange)}</b>\n"
                    f"🔥 За {self.thresholds.liq_cluster_window_sec}с: "
                    f"<b>{format_usd(cluster_total)}</b> ({cluster_count} ордеров)\n"
                    f"📉 Лонги: <b>{format_usd(cluster_long)}</b> | "
                    f"📈 Шорты: <b>{format_usd(cluster_short)}</b>\n"
                    f"💵 Последняя: {format_usd(event.usd_value)} @ ${format_price(event.price)}\n"
                    f"🕒 {format_utc_time(event.ts_ms)}"
                )
                self._cascade_count += 1
                self._recent_liquidations.appendleft(
                    {
                        "exchange": event.exchange.value,
                        "symbol": state.symbol,
                        "category": state.category.value,
                        "side": dominant_side.value,
                        "usd_value": round(cluster_total, 2),
                        "price": event.price,
                        "qty": cluster_count,
                        "ts_ms": event.ts_ms,
                        "is_spike": True,
                        "is_cascade": True,
                        "long_usd": round(cluster_long, 2),
                        "short_usd": round(cluster_short, 2),
                    }
                )
                alerts.append(
                    self._record_alert(
                        AlertMessage(
                            metric=MetricType.LIQUIDATION,
                            is_spike=True,
                            exchange=event.exchange,
                            symbol=state.symbol,
                            title=header,
                            body_html=body,
                            ts_ms=event.ts_ms,
                        ),
                        summary=f"Каскад {dominant_side.value} {format_usd(cluster_total)} ({cluster_count} орд.)",
                        extra={
                            "side": dominant_side.value,
                            "value_usd": round(cluster_total, 2),
                            "price": event.price,
                            "is_cascade": True,
                        },
                    )
                )
                return alerts

        # 2. Single liquidation (spike vs regular event)
        is_single_spike = event.usd_value >= self.thresholds.liq_spike_single_usd
        is_single_notable = event.usd_value >= self.thresholds.liq_single_min_usd
        if is_single_spike or is_single_notable:
            # Allow large individual liquidations without aggressive cooldown unless huge spam
            side_ru = "ЛОНГА 🔴" if event.side == LiquidationSide.LONG else "ШОРТА 🟢"
            if is_single_spike:
                header = f"⚡💥 <b>КРУПНАЯ ЛИКВИДАЦИЯ {side_ru}</b> | #{escape_html(state.symbol)}"
            else:
                header = f"💥 <b>Ликвидация {side_ru}</b> | #{escape_html(state.symbol)}"
            body = (
                f"{header}\n"
                f"🏦 Биржа: <b>{exchange_badge(event.exchange)}</b>\n"
                f"💸 Объем: <b>{format_usd(event.usd_value)}</b>\n"
                f"🎯 Цена: <b>${format_price(event.price)}</b> "
                f"(кол-во: {event.qty:,.4g})\n"
                f"🕒 {format_utc_time(event.ts_ms)}"
            )
            alerts.append(
                self._record_alert(
                    AlertMessage(
                        metric=MetricType.LIQUIDATION,
                        is_spike=is_single_spike,
                        exchange=event.exchange,
                        symbol=state.symbol,
                        title=header,
                        body_html=body,
                        ts_ms=event.ts_ms,
                    ),
                    summary=f"Ликвидация {event.side.value} {format_usd(event.usd_value)} @ ${format_price(event.price)}",
                    extra={
                        "side": event.side.value,
                        "value_usd": round(event.usd_value, 2),
                        "price": event.price,
                    },
                )
            )
        return alerts

    # ------------------------------------------------------------------
    # Volume & CVD ingestion & evaluation
    # ------------------------------------------------------------------
    def apply_candle_snapshot(self, snap: CandleFlowSnapshot) -> list[AlertMessage]:
        """Ingest cumulative 1m candle stats (Binance kline_1m) for Volume & CVD."""
        self._stats["trade_updates"] += 1
        state = self.get_state(snap.exchange, snap.symbol)
        if snap.close_price > 0:
            state.last_price = snap.close_price
        state.last_update_ms = max(state.last_update_ms, snap.ts_ms)

        if state.active_bar is None and snap.candle_start_ms <= state.last_candle_start_ms:
            return []

        closed_bar: MinuteFlowBar | None = None
        if state.active_bar is None or snap.candle_start_ms > state.active_bar.minute_ms:
            if state.active_bar is not None:
                closed_bar = state.active_bar
            state.active_bar = MinuteFlowBar(
                minute_ms=snap.candle_start_ms,
                open_price=snap.open_price or snap.close_price,
                close_price=snap.close_price,
                vol_usd=snap.quote_vol_usd,
                buy_usd=snap.taker_buy_usd,
            )
            state.last_candle_start_ms = snap.candle_start_ms
            state.last_candle_vol_usd = 0.0
            state.last_candle_buy_usd = 0.0
        elif snap.candle_start_ms < state.active_bar.minute_ms:
            return []

        bar = state.active_bar
        bar.close_price = snap.close_price
        if bar.open_price <= 0:
            bar.open_price = snap.open_price or snap.close_price
        bar.vol_usd = max(bar.vol_usd, snap.quote_vol_usd)
        bar.buy_usd = max(bar.buy_usd, snap.taker_buy_usd)

        diff_vol = max(0.0, snap.quote_vol_usd - state.last_candle_vol_usd)
        diff_buy = max(0.0, snap.taker_buy_usd - state.last_candle_buy_usd)
        diff_sell = max(0.0, diff_vol - diff_buy)
        state.session_cvd_usd += diff_buy - diff_sell

        state.last_candle_vol_usd = snap.quote_vol_usd
        state.last_candle_buy_usd = snap.taker_buy_usd

        alerts: list[AlertMessage] = []
        if closed_bar is not None:
            alerts.extend(self._evaluate_flow(state, closed_bar, snap.ts_ms))
            state.history_bars.append(closed_bar)
            alerts.extend(self._evaluate_cvd_divergence(state, snap.ts_ms))

        alerts.extend(self._evaluate_flow(state, bar, snap.ts_ms))
        if snap.is_closed:
            state.history_bars.append(bar)
            state.active_bar = None
            state.last_candle_vol_usd = 0.0
            state.last_candle_buy_usd = 0.0
            alerts.extend(self._evaluate_cvd_divergence(state, snap.ts_ms))

        return alerts

    def apply_trade_tick(self, tick: TradeTick) -> list[AlertMessage]:
        """Ingest an individual taker trade (Bybit publicTrade) for Volume & CVD."""
        self._stats["trade_updates"] += 1
        state = self.get_state(tick.exchange, tick.symbol)
        if tick.price > 0:
            state.last_price = tick.price
        state.last_update_ms = max(state.last_update_ms, tick.ts_ms)

        minute_ms = (tick.ts_ms // MINUTE_MS) * MINUTE_MS
        closed_bar: MinuteFlowBar | None = None
        if state.active_bar is None or minute_ms > state.active_bar.minute_ms:
            if state.active_bar is not None:
                closed_bar = state.active_bar
            state.active_bar = MinuteFlowBar(
                minute_ms=minute_ms,
                open_price=tick.price,
                close_price=tick.price,
            )
        elif minute_ms < state.active_bar.minute_ms:
            # Late trade for older minute: fold directly into session CVD only
            usd = tick.usd_value
            state.session_cvd_usd += -usd if tick.is_buyer_maker_sell else usd
            return []

        bar = state.active_bar
        usd = tick.usd_value
        bar.close_price = tick.price
        bar.vol_usd += usd
        if tick.is_buyer_maker_sell:
            state.session_cvd_usd -= usd
        else:
            bar.buy_usd += usd
            state.session_cvd_usd += usd

        alerts: list[AlertMessage] = []
        if closed_bar is not None:
            alerts.extend(self._evaluate_flow(state, closed_bar, tick.ts_ms))
            state.history_bars.append(closed_bar)
            alerts.extend(self._evaluate_cvd_divergence(state, tick.ts_ms))

        alerts.extend(self._evaluate_flow(state, bar, tick.ts_ms))
        return alerts

    def _evaluate_flow(
        self,
        state: SymbolState,
        bar: MinuteFlowBar,
        now_ms: int,
    ) -> list[AlertMessage]:
        # Evaluate on current bar, or on closed_bar if current bar just rolled over
        alerts: list[AlertMessage] = []
        recent = list(state.history_bars)[-30:]
        non_zero = [b for b in recent if b.vol_usd > 0]
        if len(non_zero) < 5:
            return alerts

        avg_vol = sum(b.vol_usd for b in non_zero) / len(non_zero)
        delta_samples = [abs(b.delta_usd) for b in non_zero if abs(b.delta_usd) > 0]
        if len(delta_samples) >= 5:
            avg_abs_delta = max(sum(delta_samples) / len(delta_samples), avg_vol * 0.05, 1.0)
        else:
            # Neutral REST warmup bars (e.g. Bybit) lack taker delta; estimate baseline from avg volume
            avg_abs_delta = max(avg_vol * 0.15, 1.0)

        # Evaluate Volume surge / spike
        if bar.vol_usd >= self.thresholds.vol_min_1m_usd and avg_vol > 0:
            vol_mult = bar.vol_usd / avg_vol
            is_vol_spike = vol_mult >= self.thresholds.vol_spike_multiplier
            is_vol_event = vol_mult >= self.thresholds.vol_event_multiplier
            if is_vol_spike or is_vol_event:
                tier = "spike" if is_vol_spike else "event"
                if self._can_emit(
                    ("volume", tier, state.exchange.value, state.symbol), now_ms
                ):
                    price_chg = (
                        ((bar.close_price - bar.open_price) / bar.open_price) * 100.0
                        if bar.open_price > 0
                        else 0.0
                    )
                    header = (
                        f"⚡📊 <b>ВСПЛЕСК ОБЪЕМА (x{vol_mult:.1f})</b> | #{escape_html(state.symbol)}"
                        if is_vol_spike
                        else f"📊 <b>Аномальный объем (x{vol_mult:.1f})</b> | #{escape_html(state.symbol)}"
                    )
                    body = (
                        f"{header}\n"
                        f"🏦 Биржа: <b>{exchange_badge(state.exchange)}</b>\n"
                        f"💵 Объем за 1м: <b>{format_usd(bar.vol_usd)}</b> "
                        f"(средний: {format_usd(avg_vol)})\n"
                        f"⚖️ Покупки: {format_usd(bar.buy_usd)} | Продажи: {format_usd(bar.sell_usd)}\n"
                        f"📉 Дельта: <b>{format_usd(bar.delta_usd, signed=True)}</b> "
                        f"| Цена 1м: <b>{format_pct(price_chg)}</b> (${format_price(bar.close_price)})\n"
                        f"🕒 {format_utc_time(now_ms)}"
                    )
                    alerts.append(
                        self._record_alert(
                            AlertMessage(
                                metric=MetricType.VOLUME,
                                is_spike=is_vol_spike,
                                exchange=state.exchange,
                                symbol=state.symbol,
                                title=header,
                                body_html=body,
                                ts_ms=now_ms,
                            ),
                            summary=f"Объем 1м {format_usd(bar.vol_usd)} (x{vol_mult:.1f}) • Цена {format_pct(price_chg)}",
                            extra={
                                "value_usd": round(bar.vol_usd, 2),
                                "mult": round(vol_mult, 2),
                                "pct": round(price_chg, 2),
                                "price": bar.close_price,
                            },
                        )
                    )

        # Evaluate CVD (aggressive taker delta) surge / spike
        abs_delta = abs(bar.delta_usd)
        if (
            abs_delta >= self.thresholds.cvd_min_1m_usd
            and bar.dominance >= self.thresholds.cvd_min_dominance
        ):
            delta_mult = abs_delta / avg_abs_delta
            is_cvd_spike = delta_mult >= self.thresholds.cvd_spike_multiplier
            is_cvd_event = delta_mult >= self.thresholds.cvd_event_multiplier
            if is_cvd_spike or is_cvd_event:
                side_dir = "BUY" if bar.delta_usd > 0 else "SELL"
                tier = "spike" if is_cvd_spike else "event"
                if self._can_emit(
                    ("cvd", tier, state.exchange.value, state.symbol, side_dir), now_ms
                ):
                    flow_5m = self._window_delta_usd(state, minutes=5)
                    flow_15m = self._window_delta_usd(state, minutes=15)
                    side_label = "ПОКУПКИ 🟢" if bar.delta_usd > 0 else "ПРОДАЖИ 🔴"
                    header = (
                        f"⚡⚖️ <b>ВСПЛЕСК CVD ({side_label})</b> | #{escape_html(state.symbol)}"
                        if is_cvd_spike
                        else f"⚖️ <b>Импульс CVD ({side_label})</b> | #{escape_html(state.symbol)}"
                    )
                    body = (
                        f"{header}\n"
                        f"🏦 Биржа: <b>{exchange_badge(state.exchange)}</b>\n"
                        f"🔥 Дельта 1м: <b>{format_usd(bar.delta_usd, signed=True)}</b> "
                        f"(<b>x{delta_mult:.1f}</b>, доминация {bar.dominance * 100:.0f}%)\n"
                        f"📊 Объем 1м: {format_usd(bar.vol_usd)} | Цена: ${format_price(bar.close_price)}\n"
                        f"🧭 CVD 5м: <b>{format_usd(flow_5m, signed=True)}</b> | "
                        f"15м: <b>{format_usd(flow_15m, signed=True)}</b>\n"
                        f"🕒 {format_utc_time(now_ms)}"
                    )
                    alerts.append(
                        self._record_alert(
                            AlertMessage(
                                metric=MetricType.CVD,
                                is_spike=is_cvd_spike,
                                exchange=state.exchange,
                                symbol=state.symbol,
                                title=header,
                                body_html=body,
                                ts_ms=now_ms,
                            ),
                            summary=f"CVD 1м {format_usd(bar.delta_usd, signed=True)} (x{delta_mult:.1f}, {bar.dominance * 100:.0f}%)",
                            extra={
                                "side": side_dir,
                                "value_usd": round(bar.delta_usd, 2),
                                "mult": round(delta_mult, 2),
                                "dominance": round(bar.dominance * 100.0, 1),
                                "price": bar.close_price,
                            },
                        )
                    )

        return alerts

    def _evaluate_cvd_divergence(
        self,
        state: SymbolState,
        now_ms: int,
    ) -> list[AlertMessage]:
        if not self.thresholds.cvd_divergence_enabled or len(state.history_bars) < 15:
            return []
        bars_15 = list(state.history_bars)[-15:]
        open_px = bars_15[0].open_price
        close_px = bars_15[-1].close_price
        if open_px <= 0 or close_px <= 0:
            return []

        price_pct = ((close_px - open_px) / open_px) * 100.0
        vol_15m = sum(b.vol_usd for b in bars_15)
        delta_15m = sum(b.delta_usd for b in bars_15)
        if vol_15m <= 0:
            return []

        ratio = delta_15m / vol_15m
        min_delta_15m = self.thresholds.cvd_min_1m_usd * 2.0

        div_type: str | None = None
        if price_pct >= 0.8 and delta_15m <= -min_delta_15m and ratio <= -0.10:
            div_type = "BEARISH"
        elif price_pct <= -0.8 and delta_15m >= min_delta_15m and ratio >= 0.10:
            div_type = "BULLISH"

        if div_type is None:
            return []
        if not self._can_emit(
            ("cvd_div", state.exchange.value, state.symbol, div_type), now_ms
        ):
            return []

        if div_type == "BEARISH":
            header = f"🎭 <b>Медвежья дивергенция CVD</b> | #{escape_html(state.symbol)}"
            note = "Цена растет, но по рынку идут агрессивные продажи (лимитное поглощение)."
        else:
            header = f"🎭 <b>Бычья дивергенция CVD</b> | #{escape_html(state.symbol)}"
            note = "Цена снижается, но по рынку идут агрессивные покупки (скрытый набор)."

        body = (
            f"{header}\n"
            f"🏦 Биржа: <b>{exchange_badge(state.exchange)}</b>\n"
            f"🏷 Цена 15м: <b>{format_pct(price_pct)}</b> (${format_price(close_px)})\n"
            f"⚖️ CVD 15м: <b>{format_usd(delta_15m, signed=True)}</b> "
            f"(от объема {format_usd(vol_15m)})\n"
            f"💡 <i>{note}</i>\n"
            f"🕒 {format_utc_time(now_ms)}"
        )
        return [
            self._record_alert(
                AlertMessage(
                    metric=MetricType.CVD,
                    is_spike=False,
                    exchange=state.exchange,
                    symbol=state.symbol,
                    title=header,
                    body_html=body,
                    ts_ms=now_ms,
                ),
                summary=f"Дивергенция {div_type}: цена {format_pct(price_pct)}, CVD 15м {format_usd(delta_15m, signed=True)}",
                extra={
                    "side": div_type,
                    "value_usd": round(delta_15m, 2),
                    "pct": round(price_pct, 2),
                    "price": close_px,
                },
            )
        ]

    # ------------------------------------------------------------------
    # Aggregation helpers & periodic digests / commands
    # ------------------------------------------------------------------
    def _window_vol_usd(self, state: SymbolState, minutes: int) -> float:
        bars = list(state.history_bars)[-minutes:]
        total = sum(b.vol_usd for b in bars)
        if state.active_bar is not None:
            total += state.active_bar.vol_usd
        return total

    def _window_delta_usd(self, state: SymbolState, minutes: int) -> float:
        bars = list(state.history_bars)[-minutes:]
        total = sum(b.delta_usd for b in bars)
        if state.active_bar is not None:
            total += state.active_bar.delta_usd
        return total

    def build_digest(self, metric: MetricType, now_ms: int | None = None) -> AlertMessage | None:
        """Build a periodic top-movers summary message for OI, Volume, or CVD."""
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        if not self._states:
            return None

        if metric == MetricType.OI:
            rows: list[tuple[float, SymbolState, float]] = []
            for st in self._states.values():
                chg = self._compute_oi_change(st, ts, lookback_ms=15 * MINUTE_MS)
                if chg is None:
                    chg = self._compute_oi_change(st, ts, lookback_ms=5 * MINUTE_MS)
                if chg is None:
                    continue
                pct, delta_usd, _ = chg
                rows.append((pct, st, delta_usd))
            if not rows:
                return None
            top_up = sorted(rows, key=lambda r: r[0], reverse=True)[:5]
            top_down = sorted(rows, key=lambda r: r[0])[:5]
            lines = ["📊 <b>Дайджест Открытого Интереса (топ за ~15м)</b>\n", "<b>Рост OI:</b>"]
            for pct, st, delta_usd in top_up:
                lines.append(
                    f"• <b>{escape_html(st.symbol)}</b> ({exchange_badge(st.exchange)}): "
                    f"<b>{format_pct(pct)}</b> ({format_usd(delta_usd, signed=True)}) | OI {format_usd(st.latest_oi_usd)}"
                )
            lines.append("\n<b>Снижение OI:</b>")
            for pct, st, delta_usd in top_down:
                lines.append(
                    f"• <b>{escape_html(st.symbol)}</b> ({exchange_badge(st.exchange)}): "
                    f"<b>{format_pct(pct)}</b> ({format_usd(delta_usd, signed=True)}) | OI {format_usd(st.latest_oi_usd)}"
                )
            lines.append(f"\n🕒 {format_utc_time(ts)}")
            return AlertMessage(
                metric=MetricType.OI,
                is_spike=False,
                exchange=None,
                symbol=None,
                title="Дайджест OI",
                body_html="\n".join(lines),
                ts_ms=ts,
            )

        if metric == MetricType.VOLUME:
            vol_rows: list[tuple[float, SymbolState]] = []
            for st in self._states.values():
                v15 = self._window_vol_usd(st, 15)
                if v15 > 0:
                    vol_rows.append((v15, st))
            if not vol_rows:
                return None
            top_vol = sorted(vol_rows, key=lambda r: r[0], reverse=True)[:8]
            lines = ["📊 <b>Дайджест Объемов (топ за 15м)</b>\n"]
            for idx, (v15, st) in enumerate(top_vol, start=1):
                d15 = self._window_delta_usd(st, 15)
                lines.append(
                    f"{idx}. <b>{escape_html(st.symbol)}</b> ({exchange_badge(st.exchange)}): "
                    f"<b>{format_usd(v15)}</b> | Δ {format_usd(d15, signed=True)}"
                )
            lines.append(f"\n🕒 {format_utc_time(ts)}")
            return AlertMessage(
                metric=MetricType.VOLUME,
                is_spike=False,
                exchange=None,
                symbol=None,
                title="Дайджест Объемов",
                body_html="\n".join(lines),
                ts_ms=ts,
            )

        if metric == MetricType.CVD:
            cvd_rows: list[tuple[float, SymbolState]] = []
            for st in self._states.values():
                d15 = self._window_delta_usd(st, 15)
                if d15 != 0:
                    cvd_rows.append((d15, st))
            if not cvd_rows:
                return None
            top_buy = sorted(cvd_rows, key=lambda r: r[0], reverse=True)[:5]
            top_sell = sorted(cvd_rows, key=lambda r: r[0])[:5]
            lines = ["⚖️ <b>Дайджест CVD (топ за 15м)</b>\n", "<b>Агрессивные покупки (+CVD):</b>"]
            for d15, st in top_buy:
                lines.append(
                    f"• <b>{escape_html(st.symbol)}</b> ({exchange_badge(st.exchange)}): "
                    f"<b>{format_usd(d15, signed=True)}</b> (сессия: {format_usd(st.session_cvd_usd, signed=True)})"
                )
            lines.append("\n<b>Агрессивные продажи (-CVD):</b>")
            for d15, st in top_sell:
                lines.append(
                    f"• <b>{escape_html(st.symbol)}</b> ({exchange_badge(st.exchange)}): "
                    f"<b>{format_usd(d15, signed=True)}</b> (сессия: {format_usd(st.session_cvd_usd, signed=True)})"
                )
            lines.append(f"\n🕒 {format_utc_time(ts)}")
            return AlertMessage(
                metric=MetricType.CVD,
                is_spike=False,
                exchange=None,
                symbol=None,
                title="Дайджест CVD",
                body_html="\n".join(lines),
                ts_ms=ts,
            )

        return None

    def format_coin_report(self, symbol_query: str, now_ms: int | None = None) -> str:
        """Build an instant multi-exchange report for a requested symbol."""
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        norm = symbol_query.strip().upper()
        if not norm.endswith("USDT") and f"{norm}USDT" in {s for _, s in self._states}:
            norm = f"{norm}USDT"

        matches = [st for (_, sym), st in self._states.items() if sym == norm]
        if not matches:
            return f"❌ Монета <b>{escape_html(norm)}</b> сейчас не отслеживается."

        lines = [f"📌 <b>Сводка по #{escape_html(norm)}</b>\n"]
        for st in sorted(matches, key=lambda s: s.exchange.value):
            v15 = self._window_vol_usd(st, 15)
            d15 = self._window_delta_usd(st, 15)
            oi_5m = self._compute_oi_change(st, ts, 5 * MINUTE_MS)
            oi_line = (
                f"{format_usd(st.latest_oi_usd)} ({format_pct(oi_5m[0])} за 5м)"
                if oi_5m is not None
                else format_usd(st.latest_oi_usd)
            )
            lines.append(
                f"🏦 <b>{exchange_badge(st.exchange)}</b> | Цена: <b>${format_price(st.last_price)}</b>\n"
                f"• OI: {oi_line}\n"
                f"• Объем 15м: {format_usd(v15)}\n"
                f"• CVD 15м: <b>{format_usd(d15, signed=True)}</b> | Сессия: {format_usd(st.session_cvd_usd, signed=True)}\n"
                f"• Ликвидации (с запуска): L {format_usd(st.liq_24h_long_usd)} / S {format_usd(st.liq_24h_short_usd)}\n"
            )
        lines.append(f"🕒 {format_utc_time(ts)}")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Mini App (WebApp) JSON API snapshots
    # ------------------------------------------------------------------
    def _filtered_states(
        self,
        category_filter: str = "all",
        query: str = "",
    ) -> list[SymbolState]:
        cat = category_filter.strip().lower()
        q = query.strip().upper()
        result: list[SymbolState] = []
        for st in self._states.values():
            if cat in {"meme", "alt"} and st.category.value != cat:
                continue
            if q and q not in st.symbol:
                continue
            result.append(st)
        return result

    def _filter_records(
        self,
        records: deque[dict],
        *,
        category_filter: str = "all",
        query: str = "",
        metric: str | None = None,
        spikes_only: bool = False,
        limit: int = 40,
    ) -> list[dict]:
        cat = category_filter.strip().lower()
        q = query.strip().upper()
        out: list[dict] = []
        for rec in records:
            if metric is not None and rec.get("metric") != metric:
                continue
            if spikes_only and not rec.get("is_spike"):
                continue
            if cat in {"meme", "alt"} and rec.get("category") != cat:
                continue
            if q and q not in str(rec.get("symbol", "")):
                continue
            out.append(rec)
            if len(out) >= limit:
                break
        return out

    def _current_bar_metrics(self, state: SymbolState) -> tuple[float, float, float, float]:
        """Return (vol_1m, delta_1m, buy_1m, vol_mult) for live/latest bar."""
        bar = state.active_bar or (state.history_bars[-1] if state.history_bars else None)
        if bar is None:
            return 0.0, 0.0, 0.0, 0.0
        recent = list(state.history_bars)[-30:]
        non_zero = [b for b in recent if b.vol_usd > 0]
        avg_vol = (sum(b.vol_usd for b in non_zero) / len(non_zero)) if non_zero else 0.0
        mult = (bar.vol_usd / avg_vol) if avg_vol > 0 else 1.0
        return bar.vol_usd, bar.delta_usd, bar.buy_usd, mult

    def webapp_overview(
        self,
        category_filter: str = "all",
        query: str = "",
    ) -> dict:
        """Return badge counts and overview metadata for the Mini App header/tabs."""
        states = self._filtered_states(category_filter, query)
        unique_syms = {st.symbol: st.category.value for st in states}
        meme_count = sum(1 for c in unique_syms.values() if c == CoinCategory.MEME.value)
        alt_count = len(unique_syms) - meme_count

        spikes = self._filter_records(
            self._recent_events, category_filter=category_filter, query=query, spikes_only=True, limit=180
        )
        badge_counts = {
            "spikes": len(spikes),
            "oi": len(
                self._filter_records(
                    self._recent_events,
                    category_filter=category_filter,
                    query=query,
                    metric=MetricType.OI.value,
                    limit=180,
                )
            ),
            "liquidations": len(
                self._filter_records(
                    self._recent_liquidations,
                    category_filter=category_filter,
                    query=query,
                    limit=150,
                )
            ),
            "volume": len(
                self._filter_records(
                    self._recent_events,
                    category_filter=category_filter,
                    query=query,
                    metric=MetricType.VOLUME.value,
                    limit=180,
                )
            ),
            "cvd": len(
                self._filter_records(
                    self._recent_events,
                    category_filter=category_filter,
                    query=query,
                    metric=MetricType.CVD.value,
                    limit=180,
                )
            ),
        }
        return {
            "tracked_coins": len(unique_syms),
            "meme_coins": meme_count,
            "alt_coins": alt_count,
            "tracked_streams": len(states),
            "badges": badge_counts,
            "stats": self.stats_snapshot(),
        }

    def webapp_metric(
        self,
        metric_name: str,
        *,
        category_filter: str = "all",
        query: str = "",
        now_ms: int | None = None,
    ) -> dict:
        """Return rich KPIs, leaderboard rows, and recent events for a metric tab."""
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        states = self._filtered_states(category_filter, query)

        if metric_name == "spikes":
            events = self._filter_records(
                self._recent_events,
                category_filter=category_filter,
                query=query,
                spikes_only=True,
                limit=60,
            )
            by_metric = {"oi": 0, "liquidation": 0, "volume": 0, "cvd": 0}
            for ev in events:
                m = ev.get("metric")
                if m in by_metric:
                    by_metric[m] += 1
            return {
                "metric": "spikes",
                "ts_ms": ts,
                "kpis": {
                    "total_spikes": len(events),
                    "by_metric": by_metric,
                    "hottest_symbol": events[0]["symbol"] if events else None,
                },
                "events": events,
            }

        if metric_name == "oi":
            rows = []
            total_oi = 0.0
            for st in states:
                if st.latest_oi_usd <= 0:
                    continue
                total_oi += st.latest_oi_usd
                chg5 = self._compute_oi_change(st, ts, 5 * MINUTE_MS)
                chg15 = self._compute_oi_change(st, ts, 15 * MINUTE_MS)
                pct_5m = chg5[0] if chg5 else 0.0
                delta_5m = chg5[1] if chg5 else 0.0
                price_5m = chg5[2] if chg5 else 0.0
                pct_15m = chg15[0] if chg15 else pct_5m
                zscore = self._compute_oi_zscore(st, pct_5m)
                rows.append(
                    {
                        "symbol": st.symbol,
                        "exchange": st.exchange.value,
                        "category": st.category.value,
                        "price": st.last_price,
                        "oi_usd": round(st.latest_oi_usd, 2),
                        "oi_5m_pct": round(pct_5m, 2),
                        "oi_5m_usd": round(delta_5m, 2),
                        "oi_15m_pct": round(pct_15m, 2),
                        "price_5m_pct": round(price_5m, 2),
                        "zscore": round(zscore, 2) if zscore is not None else None,
                        "regime": _describe_oi_price_regime(pct_5m, price_5m),
                        "spark": [round(p.oi_usd, 2) for p in list(st.oi_history)[-16:]],
                    }
                )
            rows.sort(key=lambda r: (abs(r["oi_5m_pct"]), r["oi_usd"]), reverse=True)
            top_up = max(rows, key=lambda r: r["oi_5m_pct"], default=None)
            top_down = min(rows, key=lambda r: r["oi_5m_pct"], default=None)
            return {
                "metric": "oi",
                "ts_ms": ts,
                "kpis": {
                    "total_oi_usd": round(total_oi, 2),
                    "top_gainer": top_up,
                    "top_loser": top_down,
                },
                "rows": rows[:35],
                "events": self._filter_records(
                    self._recent_events,
                    category_filter=category_filter,
                    query=query,
                    metric=MetricType.OI.value,
                    limit=25,
                ),
            }

        if metric_name == "liquidations":
            events = self._filter_records(
                self._recent_liquidations,
                category_filter=category_filter,
                query=query,
                limit=60,
            )
            long_usd = sum(st.liq_24h_long_usd for st in states)
            short_usd = sum(st.liq_24h_short_usd for st in states)
            biggest = max(events, key=lambda e: e.get("usd_value", 0.0), default=None)
            return {
                "metric": "liquidations",
                "ts_ms": ts,
                "kpis": {
                    "total_long_usd": round(long_usd, 2),
                    "total_short_usd": round(short_usd, 2),
                    "total_usd": round(long_usd + short_usd, 2),
                    "cascade_count": self._cascade_count,
                    "biggest": biggest,
                },
                "events": events,
            }

        if metric_name == "volume":
            rows = []
            total_15m = 0.0
            for st in states:
                v15 = self._window_vol_usd(st, 15)
                if v15 <= 0 and st.active_bar is None:
                    continue
                total_15m += v15
                vol_1m, delta_1m, buy_1m, mult = self._current_bar_metrics(st)
                bars_tail = list(st.history_bars)[-12:]
                if st.active_bar is not None:
                    bars_tail = bars_tail[-11:] + [st.active_bar]
                rows.append(
                    {
                        "symbol": st.symbol,
                        "exchange": st.exchange.value,
                        "category": st.category.value,
                        "price": st.last_price,
                        "vol_1m_usd": round(vol_1m, 2),
                        "vol_15m_usd": round(v15, 2),
                        "vol_mult": round(mult, 2),
                        "buy_ratio": round((buy_1m / vol_1m) * 100.0, 1) if vol_1m > 0 else 50.0,
                        "delta_1m_usd": round(delta_1m, 2),
                        "spark": [round(b.vol_usd, 2) for b in bars_tail],
                    }
                )
            rows.sort(key=lambda r: (r["vol_mult"], r["vol_15m_usd"]), reverse=True)
            hottest = rows[0] if rows else None
            top_v15 = max(rows, key=lambda r: r["vol_15m_usd"], default=None)
            return {
                "metric": "volume",
                "ts_ms": ts,
                "kpis": {
                    "total_15m_vol_usd": round(total_15m, 2),
                    "hottest": hottest,
                    "top_v15": top_v15,
                },
                "rows": rows[:35],
                "events": self._filter_records(
                    self._recent_events,
                    category_filter=category_filter,
                    query=query,
                    metric=MetricType.VOLUME.value,
                    limit=25,
                ),
            }

        if metric_name == "cvd":
            rows = []
            net_15m = 0.0
            for st in states:
                d5 = self._window_delta_usd(st, 5)
                d15 = self._window_delta_usd(st, 15)
                v15 = self._window_vol_usd(st, 15)
                if v15 <= 0 and d15 == 0:
                    continue
                net_15m += d15
                vol_1m, delta_1m, _, _ = self._current_bar_metrics(st)
                dom_15m = (abs(d15) / v15 * 100.0) if v15 > 0 else 0.0
                bars_tail = list(st.history_bars)[-12:]
                if st.active_bar is not None:
                    bars_tail = bars_tail[-11:] + [st.active_bar]
                rows.append(
                    {
                        "symbol": st.symbol,
                        "exchange": st.exchange.value,
                        "category": st.category.value,
                        "price": st.last_price,
                        "delta_1m_usd": round(delta_1m, 2),
                        "cvd_5m_usd": round(d5, 2),
                        "cvd_15m_usd": round(d15, 2),
                        "session_cvd_usd": round(st.session_cvd_usd, 2),
                        "vol_15m_usd": round(v15, 2),
                        "dominance_15m": round(dom_15m, 1),
                        "spark": [round(b.delta_usd, 2) for b in bars_tail],
                    }
                )
            rows.sort(key=lambda r: abs(r["cvd_15m_usd"]), reverse=True)
            top_buy = max(rows, key=lambda r: r["cvd_15m_usd"], default=None)
            top_sell = min(rows, key=lambda r: r["cvd_15m_usd"], default=None)
            return {
                "metric": "cvd",
                "ts_ms": ts,
                "kpis": {
                    "net_cvd_15m_usd": round(net_15m, 2),
                    "top_buy": top_buy,
                    "top_sell": top_sell,
                },
                "rows": rows[:35],
                "events": self._filter_records(
                    self._recent_events,
                    category_filter=category_filter,
                    query=query,
                    metric=MetricType.CVD.value,
                    limit=25,
                ),
            }

        raise ValueError(f"Unknown metric: {metric_name!r}")

    def webapp_coin_detail(self, symbol: str, now_ms: int | None = None) -> dict | None:
        """Return full multi-exchange breakdown and chart series for one coin."""
        ts = now_ms if now_ms is not None else int(time.time() * 1000)
        norm = symbol.strip().upper()
        if not norm.endswith("USDT") and f"{norm}USDT" in {s for _, s in self._states}:
            norm = f"{norm}USDT"

        matches = [st for (_, sym), st in self._states.items() if sym == norm]
        if not matches:
            return None

        exchanges = []
        for st in sorted(matches, key=lambda s: s.exchange.value):
            chg5 = self._compute_oi_change(st, ts, 5 * MINUTE_MS)
            chg15 = self._compute_oi_change(st, ts, 15 * MINUTE_MS)
            vol_1m, delta_1m, buy_1m, mult = self._current_bar_metrics(st)
            bars = list(st.history_bars)[-24:]
            if st.active_bar is not None:
                bars = bars[-23:] + [st.active_bar]
            exchanges.append(
                {
                    "exchange": st.exchange.value,
                    "price": st.last_price,
                    "oi_usd": round(st.latest_oi_usd, 2),
                    "oi_5m_pct": round(chg5[0], 2) if chg5 else 0.0,
                    "oi_5m_usd": round(chg5[1], 2) if chg5 else 0.0,
                    "oi_15m_pct": round(chg15[0], 2) if chg15 else 0.0,
                    "regime": _describe_oi_price_regime(chg5[0], chg5[2]) if chg5 else "Сбор данных",
                    "vol_1m_usd": round(vol_1m, 2),
                    "vol_15m_usd": round(self._window_vol_usd(st, 15), 2),
                    "vol_mult": round(mult, 2),
                    "delta_1m_usd": round(delta_1m, 2),
                    "cvd_5m_usd": round(self._window_delta_usd(st, 5), 2),
                    "cvd_15m_usd": round(self._window_delta_usd(st, 15), 2),
                    "session_cvd_usd": round(st.session_cvd_usd, 2),
                    "liq_long_usd": round(st.liq_24h_long_usd, 2),
                    "liq_short_usd": round(st.liq_24h_short_usd, 2),
                    "bars": [
                        {
                            "t": b.minute_ms,
                            "c": b.close_price,
                            "v": round(b.vol_usd, 2),
                            "d": round(b.delta_usd, 2),
                        }
                        for b in bars
                    ],
                    "oi_series": [
                        {"t": p.ts_ms, "oi": round(p.oi_usd, 2)}
                        for p in list(st.oi_history)[-24:]
                    ],
                }
            )

        return {
            "symbol": norm,
            "category": matches[0].category.value,
            "ts_ms": ts,
            "exchanges": exchanges,
            "recent_events": self._filter_records(
                self._recent_events, query=norm, limit=15
            ),
            "recent_liquidations": self._filter_records(
                self._recent_liquidations, query=norm, limit=15
            ),
        }


def _describe_oi_price_regime(oi_pct: float, price_pct: float) -> str:
    if oi_pct >= 0 and price_pct >= 0:
        return "OI↑ Цена↑ — набор лонгов"
    if oi_pct >= 0 and price_pct < 0:
        return "OI↑ Цена↓ — набор шортов"
    if oi_pct < 0 and price_pct >= 0:
        return "OI↓ Цена↑ — закрытие шортов / шорт-сквиз"
    return "OI↓ Цена↓ — закрытие лонгов / капитуляция"
