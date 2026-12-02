"""Token classification helpers for distinguishing memecoins from general altcoins."""

from __future__ import annotations

from crypto_alerts.models import CoinCategory

MEME_TOKENS = frozenset(
    {
        "PEPE",
        "DOGE",
        "SHIB",
        "WIF",
        "BONK",
        "FLOKI",
        "POPCAT",
        "PNUT",
        "BRETT",
        "MEME",
        "TURBO",
        "NEIRO",
        "BOME",
        "MEW",
        "PENGU",
        "TRUMP",
        "MELANIA",
        "FARTCOIN",
        "MOODENG",
        "ACT",
        "SPX",
        "GOAT",
        "CHILLGUY",
        "NOT",
        "DOGS",
        "HMSTR",
        "CATI",
        "PEOPLE",
        "ORDI",
        "SATS",
        "RATS",
        "CAT",
        "CHEEMS",
        "WHY",
        "MOG",
        "PONKE",
        "SLERF",
        "COQ",
        "TOSHI",
        "BABYDOGE",
        "GIGA",
        "BAN",
        "AI16Z",
        "VINE",
        "MYRO",
        "DEGEN",
        "HIPPO",
        "GRIFFAIN",
        "SWARMS",
        "ZEREBRO",
        "BANANA",
        "KOMA",
        "BROCCOLI",
        "TUT",
        "MUBARAK",
    }
)


def classify_symbol(symbol: str) -> CoinCategory:
    """Classify a USDT futures symbol as MEME or ALT."""
    base = symbol.upper()
    if base.endswith("USDT"):
        base = base[:-4]
    for prefix in ("10000000", "1000000", "10000", "1000"):
        if base.startswith(prefix) and len(base) > len(prefix):
            base = base[len(prefix) :]
            break
    if base in MEME_TOKENS or any(
        tok in base for tok in ("PEPE", "DOGE", "SHIB", "INU", "MEME", "FART", "CAT")
    ):
        return CoinCategory.MEME
    return CoinCategory.ALT
