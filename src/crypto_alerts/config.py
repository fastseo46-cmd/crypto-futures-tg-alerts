"""Configuration parsing from environment variables and optional .env files."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from crypto_alerts.models import ExchangeName, MetricType, TelegramTarget

DEFAULT_EXCLUDE_MAJORS = (
    "BTCUSDT,ETHUSDT,BNBUSDT,SOLUSDT,XRPUSDT,ADAUSDT,TRXUSDT,LTCUSDT,"
    "BCHUSDT,USDCUSDT,FDUSDUSDT,USDEUSDT,PAXGUSDT,XAUUSDT,XAGUSDT,XAUTUSDT,"
    "STONKUSDT,SOXLUSDT,SOXSUSDT,SNXXUSDT,SPYUSDT,QQQUSDT,TSLAUSDT,NVDAUSDT,"
    "AAPLUSDT,MSFTUSDT,AMZNUSDT,METAUSDT,GOOGLUSDT,COINUSDT,MSTRUSDT,HOODUSDT,"
    "GLDUSDT,SLVUSDT"
)

DEFAULT_EXTRA_ALTS_MEMES = (
    "1000PEPEUSDT,WIFUSDT,DOGEUSDT,1000BONKUSDT,POPCATUSDT,"
    "PNUTUSDT,FARTCOINUSDT,SUIUSDT,APTUSDT,TIAUSDT"
)


def load_dotenv(path: str | Path = ".env") -> None:
    """Load key=value pairs from a .env file without overriding existing env vars."""
    env_path = Path(path)
    if not env_path.is_file():
        return

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def _env_str(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_int(name: str, default: int) -> int:
    raw = _env_str(name)
    return int(raw) if raw else default


def _env_opt_int(name: str) -> int | None:
    raw = _env_str(name)
    return int(raw) if raw else None


def _env_float(name: str, default: float) -> float:
    raw = _env_str(name)
    return float(raw) if raw else default


def _env_bool(name: str, default: bool) -> bool:
    raw = _env_str(name).lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _env_csv(name: str, default: str = "") -> tuple[str, ...]:
    raw = _env_str(name, default)
    if not raw:
        return ()
    return tuple(item.strip().upper() for item in raw.split(",") if item.strip())


def _env_int_set(name: str) -> frozenset[int]:
    raw = _env_str(name)
    if not raw:
        return frozenset()
    return frozenset(int(item.strip()) for item in raw.split(",") if item.strip())


def _parse_target(chat_var: str, thread_var: str) -> TelegramTarget | None:
    chat_id = _env_opt_int(chat_var)
    if chat_id is None:
        return None
    return TelegramTarget(chat_id=chat_id, thread_id=_env_opt_int(thread_var))


def _resolve_webapp_url() -> str:
    for var in ("WEBAPP_URL", "RENDER_EXTERNAL_URL"):
        val = _env_str(var)
        if val:
            return val.rstrip("/")
    koyeb_domain = _env_str("KOYEB_PUBLIC_DOMAIN")
    if koyeb_domain:
        return f"https://{koyeb_domain.rstrip('/')}"
    space_host = _env_str("SPACE_HOST")
    if space_host:
        return f"https://{space_host.rstrip('/')}"
    return ""


@dataclass(frozen=True, slots=True)
class TelegramRoutingConfig:
    """Routing table mapping metrics to Telegram chats and optional topic threads."""

    bot_token: str
    targets: dict[MetricType, TelegramTarget]
    default_target: TelegramTarget | None
    duplicate_spikes_to_metric_chat: bool = True
    commands_enabled: bool = True
    allowed_command_chats: frozenset[int] = frozenset()
    webapp_url: str = ""

    def resolve_destinations(
        self,
        metric: MetricType,
        is_spike: bool,
    ) -> list[TelegramTarget]:
        """Resolve deduplicated Telegram targets for a metric/spike event."""
        resolved: list[TelegramTarget] = []
        seen: set[tuple[int, int | None]] = set()

        def _add(target: TelegramTarget | None) -> None:
            if target is not None and target.key() not in seen:
                seen.add(target.key())
                resolved.append(target)

        metric_target = self.targets.get(metric) or self.default_target
        spike_target = self.targets.get(MetricType.SPIKE)

        if is_spike:
            if spike_target is not None:
                _add(spike_target)
                if self.duplicate_spikes_to_metric_chat:
                    _add(metric_target)
            else:
                _add(metric_target)
        else:
            _add(metric_target)

        return resolved


@dataclass(frozen=True, slots=True)
class ThresholdsConfig:
    """Thresholds and intervals tuned for altcoin & memecoin futures."""

    oi_poll_interval_sec: int = 30
    oi_event_pct: float = 1.2
    oi_spike_pct: float = 2.5
    oi_spike_zscore: float = 2.5
    oi_min_usd: float = 50_000.0
    oi_digest_interval_min: int = 15

    liq_single_min_usd: float = 5_000.0
    liq_spike_single_usd: float = 25_000.0
    liq_cluster_window_sec: int = 60
    liq_cluster_spike_usd: float = 40_000.0

    vol_min_1m_usd: float = 35_000.0
    vol_event_multiplier: float = 2.5
    vol_spike_multiplier: float = 4.0
    vol_digest_interval_min: int = 15

    cvd_min_1m_usd: float = 20_000.0
    cvd_min_dominance: float = 0.35
    cvd_event_multiplier: float = 2.5
    cvd_spike_multiplier: float = 3.8
    cvd_divergence_enabled: bool = True
    cvd_digest_interval_min: int = 15

    alert_cooldown_sec: int = 180
    warmup_enabled: bool = True


@dataclass(frozen=True, slots=True)
class AppConfig:
    """Complete application configuration."""

    telegram: TelegramRoutingConfig
    exchanges: tuple[ExchangeName, ...]
    coins_mode: str = "alts"
    top_coins_count: int = 40
    min_turnover_24h_usd: float = 10_000_000.0
    extra_symbols: tuple[str, ...] = field(
        default_factory=lambda: tuple(DEFAULT_EXTRA_ALTS_MEMES.split(","))
    )
    exclude_symbols: frozenset[str] = field(
        default_factory=lambda: frozenset(DEFAULT_EXCLUDE_MAJORS.split(","))
    )
    only_symbols: tuple[str, ...] = (
        "1000PEPEUSDT",
        "WIFUSDT",
        "DOGEUSDT",
        "1000BONKUSDT",
        "POPCATUSDT",
    )
    universe_refresh_min: int = 60
    thresholds: ThresholdsConfig = field(default_factory=ThresholdsConfig)
    host: str = "0.0.0.0"
    port: int = 8080
    log_level: str = "INFO"

    @classmethod
    def from_env(cls, env_file: str | Path | None = ".env") -> AppConfig:
        """Build configuration from environment variables (loading .env if present)."""
        if env_file is not None:
            load_dotenv(env_file)

        bot_token = _env_str("TG_BOT_TOKEN")
        targets: dict[MetricType, TelegramTarget] = {}
        mapping = {
            MetricType.OI: ("TG_CHAT_OI", "TG_THREAD_OI"),
            MetricType.LIQUIDATION: ("TG_CHAT_LIQUIDATIONS", "TG_THREAD_LIQUIDATIONS"),
            MetricType.VOLUME: ("TG_CHAT_VOLUME", "TG_THREAD_VOLUME"),
            MetricType.CVD: ("TG_CHAT_CVD", "TG_THREAD_CVD"),
            MetricType.SPIKE: ("TG_CHAT_SPIKES", "TG_THREAD_SPIKES"),
        }
        for metric, (chat_var, thread_var) in mapping.items():
            target = _parse_target(chat_var, thread_var)
            if target is not None:
                targets[metric] = target

        default_target = _parse_target("TG_DEFAULT_CHAT_ID", "TG_DEFAULT_THREAD_ID")

        raw_exchanges = _env_str("EXCHANGES", "bybit,binance").lower()
        exchanges: list[ExchangeName] = []
        for item in raw_exchanges.split(","):
            name = item.strip()
            if name:
                exchanges.append(ExchangeName(name))
        if not exchanges:
            exchanges = [ExchangeName.BYBIT, ExchangeName.BINANCE]

        coins_mode = _env_str("COINS_MODE", "alts").lower()
        if coins_mode not in {"alts", "memes", "top", "only"}:
            raise ValueError(
                f"COINS_MODE must be 'alts', 'memes', 'top', or 'only', got {coins_mode!r}"
            )

        telegram = TelegramRoutingConfig(
            bot_token=bot_token,
            targets=targets,
            default_target=default_target,
            duplicate_spikes_to_metric_chat=_env_bool("DUPLICATE_SPIKES_TO_METRIC_CHAT", True),
            commands_enabled=_env_bool("TG_COMMANDS_ENABLED", True),
            allowed_command_chats=_env_int_set("TG_ALLOWED_COMMAND_CHATS"),
            webapp_url=_resolve_webapp_url(),
        )

        thresholds = ThresholdsConfig(
            oi_poll_interval_sec=max(10, _env_int("OI_POLL_INTERVAL_SEC", 30)),
            oi_event_pct=_env_float("OI_EVENT_PCT", 1.2),
            oi_spike_pct=_env_float("OI_SPIKE_PCT", 2.5),
            oi_spike_zscore=_env_float("OI_SPIKE_ZSCORE", 2.5),
            oi_min_usd=_env_float("OI_MIN_USD", 50_000.0),
            oi_digest_interval_min=max(0, _env_int("OI_DIGEST_INTERVAL_MIN", 15)),
            liq_single_min_usd=_env_float("LIQ_SINGLE_MIN_USD", 5_000.0),
            liq_spike_single_usd=_env_float("LIQ_SPIKE_SINGLE_USD", 25_000.0),
            liq_cluster_window_sec=max(10, _env_int("LIQ_CLUSTER_WINDOW_SEC", 60)),
            liq_cluster_spike_usd=_env_float("LIQ_CLUSTER_SPIKE_USD", 40_000.0),
            vol_min_1m_usd=_env_float("VOL_MIN_1M_USD", 35_000.0),
            vol_event_multiplier=_env_float("VOL_EVENT_MULTIPLIER", 2.5),
            vol_spike_multiplier=_env_float("VOL_SPIKE_MULTIPLIER", 4.0),
            vol_digest_interval_min=max(0, _env_int("VOL_DIGEST_INTERVAL_MIN", 15)),
            cvd_min_1m_usd=_env_float("CVD_MIN_1M_USD", 20_000.0),
            cvd_min_dominance=_env_float("CVD_MIN_DOMINANCE", 0.35),
            cvd_event_multiplier=_env_float("CVD_EVENT_MULTIPLIER", 2.5),
            cvd_spike_multiplier=_env_float("CVD_SPIKE_MULTIPLIER", 3.8),
            cvd_divergence_enabled=_env_bool("CVD_DIVERGENCE_ENABLED", True),
            cvd_digest_interval_min=max(0, _env_int("CVD_DIGEST_INTERVAL_MIN", 15)),
            alert_cooldown_sec=max(10, _env_int("ALERT_COOLDOWN_SEC", 180)),
            warmup_enabled=_env_bool("WARMUP_ENABLED", True),
        )

        return cls(
            telegram=telegram,
            exchanges=tuple(dict.fromkeys(exchanges)),
            coins_mode=coins_mode,
            top_coins_count=max(1, _env_int("TOP_COINS_COUNT", 40)),
            min_turnover_24h_usd=_env_float("MIN_TURNOVER_24H_USD", 10_000_000.0),
            extra_symbols=_env_csv("EXTRA_SYMBOLS", DEFAULT_EXTRA_ALTS_MEMES),
            exclude_symbols=frozenset(_env_csv("EXCLUDE_SYMBOLS", DEFAULT_EXCLUDE_MAJORS)),
            only_symbols=_env_csv(
                "ONLY_SYMBOLS",
                "1000PEPEUSDT,WIFUSDT,DOGEUSDT,1000BONKUSDT,POPCATUSDT",
            ),
            universe_refresh_min=max(5, _env_int("UNIVERSE_REFRESH_MIN", 60)),
            thresholds=thresholds,
            host=_env_str("HOST", "0.0.0.0"),
            port=_env_int("PORT", 8080),
            log_level=_env_str("LOG_LEVEL", "INFO").upper(),
        )
