"""Producer default-ticker coverage for the earnings-straddle universe."""

from __future__ import annotations

import importlib.util
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
PRODUCER = REPO_ROOT / "scripts" / "earnings_calendar_service.py"

# Must be a superset of the dx config's `instruments` list so every tradable
# name actually gets an earnings date written to the IPC calendar.
EARNINGS_UNIVERSE = {
    "AAPL",
    "MSFT",
    "NVDA",
    "GOOGL",
    "AMZN",
    "META",
    "TSLA",
    "AMD",
    "NFLX",
    "CRM",
}


def _load_producer():
    spec = importlib.util.spec_from_file_location("earnings_calendar_service", PRODUCER)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_default_tickers_cover_earnings_straddle_universe():
    mod = _load_producer()
    tickers = set(mod.get_portfolio_tickers())
    missing = EARNINGS_UNIVERSE - tickers
    assert not missing, f"producer default tickers missing: {sorted(missing)}"
