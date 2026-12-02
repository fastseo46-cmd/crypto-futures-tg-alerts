"""Tests for MetricsEngine analytics, CVD math, and spike detection."""

from __future__ import annotations

from crypto_alerts.config import ThresholdsConfig
from crypto_alerts.metrics_engine import MINUTE_MS, MetricsEngine, MinuteFlowBar
from crypto_alerts.models import (
    CandleFlowSnapshot,
    ExchangeName,
    LiquidationEvent,
    LiquidationSide,
    MetricType,
    OpenInterestSample,
    TradeTick,
)


def _thresholds() -> ThresholdsConfig:
    return ThresholdsConfig(
        oi_event_pct=1.0,
        oi_spike_pct=2.0,
        oi_min_usd=100_000.0,
        liq_single_min_usd=25_000.0,
        liq_spike_single_usd=100_000.0,
        liq_cluster_window_sec=60,
        liq_cluster_spike_usd=150_000.0,
        vol_min_1m_usd=200_000.0,
        vol_event_multiplier=2.5,
        vol_spike_multiplier=4.0,
        cvd_min_1m_usd=100_000.0,
        cvd_min_dominance=0.35,
        cvd_event_multiplier=2.5,
        cvd_spike_multiplier=3.8,
        cvd_divergence_enabled=True,
        alert_cooldown_sec=180,
    )


def test_open_interest_event_spike_and_cooldown() -> None:
    engine = MetricsEngine(_thresholds())
    t0 = 1_700_000_000_000

    assert (
        engine.apply_oi_sample(
            OpenInterestSample(ExchangeName.BYBIT, "BTCUSDT", t0, 1000.0, 10_000_000.0, 50_000.0)
        )
        == []
    )
    # +1.2% (+$120k) after 5 minutes -> OI event (not spike)
    alerts = engine.apply_oi_sample(
        OpenInterestSample(
            ExchangeName.BYBIT, "BTCUSDT", t0 + 5 * MINUTE_MS, 1012.0, 10_120_000.0, 50_500.0
        )
    )
    assert len(alerts) == 1
    assert alerts[0].metric == MetricType.OI
    assert alerts[0].is_spike is False
    assert "набор лонгов" in alerts[0].body_html

    # +3.0% (+$300k) relative to t0+15s sample -> OI spike
    alerts_spike = engine.apply_oi_sample(
        OpenInterestSample(
            ExchangeName.BYBIT, "BTCUSDT", t0 + 5 * MINUTE_MS + 16_000, 1030.0, 10_300_000.0, 50_800.0
        )
    )
    assert len(alerts_spike) == 1
    assert alerts_spike[0].metric == MetricType.OI
    assert alerts_spike[0].is_spike is True

    # Immediate repeat within cooldown is suppressed
    assert (
        engine.apply_oi_sample(
            OpenInterestSample(
                ExchangeName.BYBIT,
                "BTCUSDT",
                t0 + 5 * MINUTE_MS + 32_000,
                1040.0,
                10_400_000.0,
                50_900.0,
            )
        )
        == []
    )


def test_liquidation_single_and_cascade() -> None:
    engine = MetricsEngine(_thresholds())
    t0 = 1_700_000_000_000

    # Below threshold -> no alert
    assert (
        engine.apply_liquidation(
            LiquidationEvent(ExchangeName.BINANCE, "ETHUSDT", t0, LiquidationSide.LONG, 5.0, 3000.0, 15_000.0)
        )
        == []
    )

    # Notable single -> regular event
    a1 = engine.apply_liquidation(
        LiquidationEvent(ExchangeName.BINANCE, "ETHUSDT", t0 + 1000, LiquidationSide.LONG, 15.0, 3000.0, 45_000.0)
    )
    assert len(a1) == 1
    assert a1[0].metric == MetricType.LIQUIDATION
    assert a1[0].is_spike is False

    # Second + third inside 60s push cluster over $150k -> cascade spike
    a2 = engine.apply_liquidation(
        LiquidationEvent(ExchangeName.BINANCE, "ETHUSDT", t0 + 5000, LiquidationSide.LONG, 40.0, 3000.0, 120_000.0)
    )
    assert len(a2) == 1
    assert a2[0].metric == MetricType.LIQUIDATION
    assert a2[0].is_spike is True
    assert "КАСКАД ЛИКВИДАЦИЙ" in a2[0].body_html


def test_volume_and_cvd_spikes_via_binance_candle_snapshots() -> None:
    engine = MetricsEngine(_thresholds())
    base_min = 1_700_000_040_000
    # Warm up 10 bars with $100k volume and +$10k delta each
    bars = [
        MinuteFlowBar(
            minute_ms=base_min + i * MINUTE_MS,
            open_price=100.0,
            close_price=100.2,
            vol_usd=100_000.0,
            buy_usd=55_000.0,
        )
        for i in range(10)
    ]
    engine.warmup_bars(ExchangeName.BINANCE, "SOLUSDT", bars)
    state = engine.get_state(ExchangeName.BINANCE, "SOLUSDT")
    assert state.session_cvd_usd == 100_000.0  # 10 * (+$10k)

    live_min = base_min + 10 * MINUTE_MS
    # Tick 1: $500k total (5x avg!), $450k buy -> delta = +$400k (40x avg delta, 80% dominance!)
    alerts = engine.apply_candle_snapshot(
        CandleFlowSnapshot(
            exchange=ExchangeName.BINANCE,
            symbol="SOLUSDT",
            ts_ms=live_min + 20_000,
            candle_start_ms=live_min,
            open_price=100.2,
            close_price=101.5,
            quote_vol_usd=500_000.0,
            taker_buy_usd=450_000.0,
            is_closed=False,
        )
    )
    metrics = {(a.metric, a.is_spike) for a in alerts}
    assert (MetricType.VOLUME, True) in metrics
    assert (MetricType.CVD, True) in metrics
    assert state.session_cvd_usd == 500_000.0

    # Tick 2 in same cumulative candle: total grows to $550k, buy stays $450k (so +$50k sells)
    # Cooldown prevents duplicate spike; session CVD reflects -50k sell delta accurately
    alerts2 = engine.apply_candle_snapshot(
        CandleFlowSnapshot(
            exchange=ExchangeName.BINANCE,
            symbol="SOLUSDT",
            ts_ms=live_min + 59_000,
            candle_start_ms=live_min,
            open_price=100.2,
            close_price=101.3,
            quote_vol_usd=550_000.0,
            taker_buy_usd=450_000.0,
            is_closed=True,
        )
    )
    assert alerts2 == []
    assert state.session_cvd_usd == 450_000.0


def test_bybit_trade_ticks_and_cvd_divergence() -> None:
    engine = MetricsEngine(_thresholds())
    base_min = 1_700_000_040_000
    # 15 bars where price rises +1.5% but every bar has negative delta (-$20k/min = -$300k)
    bars = [
        MinuteFlowBar(
            minute_ms=base_min + i * MINUTE_MS,
            open_price=100.0 + i * 0.1,
            close_price=100.1 + i * 0.1,
            vol_usd=100_000.0,
            buy_usd=40_000.0,
        )
        for i in range(15)
    ]
    engine.warmup_bars(ExchangeName.BYBIT, "BTCUSDT", bars)

    # Minute 15 receives a trade, then minute 16 triggers candle close & divergence check
    engine.apply_trade_tick(
        TradeTick(
            exchange=ExchangeName.BYBIT,
            symbol="BTCUSDT",
            ts_ms=base_min + 15 * MINUTE_MS + 1000,
            price=101.6,
            qty=100.0,
            is_buyer_maker_sell=True,
        )
    )
    alerts = engine.apply_trade_tick(
        TradeTick(
            exchange=ExchangeName.BYBIT,
            symbol="BTCUSDT",
            ts_ms=base_min + 16 * MINUTE_MS + 1000,
            price=101.6,
            qty=1.0,
            is_buyer_maker_sell=True,
        )
    )
    assert any("Медвежья дивергенция CVD" in a.body_html for a in alerts)


def test_digest_and_coin_report() -> None:
    engine = MetricsEngine(_thresholds())
    base_min = 1_700_000_040_000
    engine.warmup_bars(
        ExchangeName.BYBIT,
        "BTCUSDT",
        [
            MinuteFlowBar(base_min + i * MINUTE_MS, 50000.0, 50100.0, 1_000_000.0, 600_000.0)
            for i in range(5)
        ],
    )
    vol_digest = engine.build_digest(MetricType.VOLUME, now_ms=base_min + 5 * MINUTE_MS)
    cvd_digest = engine.build_digest(MetricType.CVD, now_ms=base_min + 5 * MINUTE_MS)
    assert vol_digest is not None and "BTCUSDT" in vol_digest.body_html
    assert cvd_digest is not None and "BTCUSDT" in cvd_digest.body_html

    report = engine.format_coin_report("BTC", now_ms=base_min + 5 * MINUTE_MS)
    assert "#BTCUSDT" in report
    assert "Bybit" in report


def test_neutral_warmup_does_not_inflate_cvd_multiplier() -> None:
    engine = MetricsEngine(_thresholds())
    base_min = 1_700_000_040_000
    # Simulate Bybit REST warmup where buy_usd = 0.5 * vol_usd (delta = 0) and avg_vol = $200k
    bars = [
        MinuteFlowBar(base_min + i * MINUTE_MS, 3.0, 3.0, 200_000.0, 100_000.0)
        for i in range(10)
    ]
    engine.warmup_bars(ExchangeName.BYBIT, "NEARUSDT", bars)

    # A $20k live buy delta against $200k avg volume should NOT falsely trigger a 3.8x spike
    alerts = engine.apply_trade_tick(
        TradeTick(
            exchange=ExchangeName.BYBIT,
            symbol="NEARUSDT",
            ts_ms=base_min + 10 * MINUTE_MS + 1000,
            price=3.0,
            qty=7_000.0,
            is_buyer_maker_sell=False,
        )
    )
    assert [a for a in alerts if a.metric == MetricType.CVD] == []
