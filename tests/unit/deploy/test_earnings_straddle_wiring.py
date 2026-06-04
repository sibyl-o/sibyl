"""Wiring guards for the earnings-straddle dx config + systemd units."""

from __future__ import annotations

import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
CONFIG = REPO_ROOT / "configs" / "paper_alpaca_earnings_straddle.toml"

EXPECTED_UNIVERSE = {
    "AAPL", "MSFT", "NVDA", "GOOGL", "AMZN",
    "META", "TSLA", "AMD", "NFLX", "CRM",
}


def _cfg() -> dict:
    with open(CONFIG, "rb") as f:
        return tomllib.load(f)


def test_config_is_paper_earnings_straddle():
    cfg = _cfg()
    assert cfg["exchange"]["paper_mode"] is True
    assert cfg["general"]["mode"] == "paper"
    assert cfg["strategy"]["name"] == "earnings_straddle"


def test_universe_is_single_names_only():
    instruments = set(_cfg()["general"]["instruments"])
    assert instruments == EXPECTED_UNIVERSE
    assert not ({"SPY", "QQQ", "IWM"} & instruments), "ETFs have no single-name earnings"


def test_paper_slice_matches_iron_condor():
    assert _cfg()["risk"]["initial_balance_cents"] == 5000000
