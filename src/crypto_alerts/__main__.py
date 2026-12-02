"""CLI entrypoint for `python -m crypto_alerts`."""

from __future__ import annotations

import asyncio
import logging

from crypto_alerts.app import CryptoAlertsApp
from crypto_alerts.config import AppConfig


def main() -> None:
    config = AppConfig.from_env()
    logging.basicConfig(
        level=getattr(logging, config.log_level, logging.INFO),
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
    app = CryptoAlertsApp(config)
    try:
        asyncio.run(app.run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
