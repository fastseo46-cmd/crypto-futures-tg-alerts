"""Tests for config loading and Telegram multi-chat/topic routing."""

from __future__ import annotations

from pathlib import Path

from crypto_alerts.classification import classify_symbol
from crypto_alerts.collectors.universe import TickerCandidate, _rank_candidates
from crypto_alerts.config import AppConfig, TelegramRoutingConfig
from crypto_alerts.models import CoinCategory, ExchangeName, MetricType, TelegramTarget


def test_resolve_destinations_separate_chats_and_spike_duplication() -> None:
    cfg = TelegramRoutingConfig(
        bot_token="tok",
        targets={
            MetricType.OI: TelegramTarget(-1001),
            MetricType.LIQUIDATION: TelegramTarget(-1002),
            MetricType.SPIKE: TelegramTarget(-1005),
        },
        default_target=TelegramTarget(-1009),
        duplicate_spikes_to_metric_chat=True,
    )

    assert cfg.resolve_destinations(MetricType.OI, is_spike=False) == [TelegramTarget(-1001)]
    assert cfg.resolve_destinations(MetricType.VOLUME, is_spike=False) == [TelegramTarget(-1009)]
    assert cfg.resolve_destinations(MetricType.OI, is_spike=True) == [
        TelegramTarget(-1005),
        TelegramTarget(-1001),
    ]


def test_resolve_destinations_deduplicates_identical_target() -> None:
    shared = TelegramTarget(-1001, thread_id=42)
    cfg = TelegramRoutingConfig(
        bot_token="tok",
        targets={
            MetricType.CVD: shared,
            MetricType.SPIKE: shared,
        },
        default_target=None,
        duplicate_spikes_to_metric_chat=True,
    )

    assert cfg.resolve_destinations(MetricType.CVD, is_spike=True) == [shared]


def test_resolve_destinations_no_duplication_when_disabled() -> None:
    cfg = TelegramRoutingConfig(
        bot_token="tok",
        targets={
            MetricType.LIQUIDATION: TelegramTarget(-1002),
            MetricType.SPIKE: TelegramTarget(-1005),
        },
        default_target=None,
        duplicate_spikes_to_metric_chat=False,
    )

    assert cfg.resolve_destinations(MetricType.LIQUIDATION, is_spike=True) == [
        TelegramTarget(-1005)
    ]


def test_app_config_from_env_file(tmp_path: Path, monkeypatch) -> None:
    for key in list(
        [
            "TG_BOT_TOKEN",
            "TG_CHAT_OI",
            "TG_THREAD_OI",
            "TG_CHAT_LIQUIDATIONS",
            "TG_CHAT_SPIKES",
            "EXCHANGES",
            "TOP_COINS_COUNT",
            "COINS_MODE",
        ]
    ):
        monkeypatch.delenv(key, raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "TG_BOT_TOKEN=abc:123",
                "TG_CHAT_OI=-100111",
                "TG_THREAD_OI=7",
                "TG_CHAT_LIQUIDATIONS=-100222",
                "TG_CHAT_SPIKES=-100555",
                "EXCHANGES=binance",
                "TOP_COINS_COUNT=20",
            ]
        ),
        encoding="utf-8",
    )

    cfg = AppConfig.from_env(env_file)
    assert cfg.telegram.bot_token == "abc:123"
    assert cfg.telegram.targets[MetricType.OI] == TelegramTarget(-100111, 7)
    assert cfg.telegram.targets[MetricType.LIQUIDATION] == TelegramTarget(-100222, None)
    assert cfg.exchanges == (ExchangeName.BINANCE,)
    assert cfg.top_coins_count == 20


def test_alts_and_memes_classification_and_major_exclusion(monkeypatch) -> None:
    for key in ("COINS_MODE", "TOP_COINS_COUNT", "EXCLUDE_SYMBOLS", "EXTRA_SYMBOLS"):
        monkeypatch.delenv(key, raising=False)
    cfg = AppConfig.from_env(None)
    assert cfg.coins_mode == "alts"
    assert "BTCUSDT" in cfg.exclude_symbols
    assert "ETHUSDT" in cfg.exclude_symbols
    assert "SOLUSDT" in cfg.exclude_symbols

    assert classify_symbol("1000PEPEUSDT") == CoinCategory.MEME
    assert classify_symbol("WIFUSDT") == CoinCategory.MEME
    assert classify_symbol("FARTCOINUSDT") == CoinCategory.MEME
    assert classify_symbol("ARBUSDT") == CoinCategory.ALT

    candidates = [
        TickerCandidate("BTCUSDT", 10_000_000_000.0, 2.0, CoinCategory.ALT),
        TickerCandidate("ETHUSDT", 5_000_000_000.0, 1.5, CoinCategory.ALT),
        TickerCandidate("1000PEPEUSDT", 400_000_000.0, 14.0, CoinCategory.MEME),
        TickerCandidate("ARBUSDT", 120_000_000.0, 5.0, CoinCategory.ALT),
        TickerCandidate("DEADUSDT", 200_000.0, 30.0, CoinCategory.ALT),
    ]
    valid = {c.symbol for c in candidates}
    ranked = _rank_candidates(candidates, valid, cfg)
    assert "BTCUSDT" not in ranked
    assert "ETHUSDT" not in ranked
    assert "DEADUSDT" not in ranked
    assert ranked[0] == "1000PEPEUSDT"
    assert "ARBUSDT" in ranked
