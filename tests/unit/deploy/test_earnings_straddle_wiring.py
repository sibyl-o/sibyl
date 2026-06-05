"""Wiring guards for the earnings-straddle dx config + systemd units."""

from __future__ import annotations

import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
CONFIG = REPO_ROOT / "configs" / "paper_alpaca_earnings_straddle.toml"

# Mirror of EARNINGS_UNIVERSE in tests/unit/scripts/test_earnings_calendar_service.py — keep in sync.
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
    assert instruments == EARNINGS_UNIVERSE
    assert not ({"SPY", "QQQ", "IWM"} & instruments), "ETFs have no single-name earnings"


def test_paper_slice_matches_iron_condor():
    assert _cfg()["risk"]["initial_balance_cents"] == 5000000


DEPLOY = REPO_ROOT / "deploy" / "systemd"


def test_dx_unit_wires_config_producer_and_feeds():
    unit = (DEPLOY / "sibyl-dx-paper-earnings-straddle.service").read_text()
    assert "configs/paper_alpaca_earnings_straddle.toml" in unit
    assert "sibyl-earnings-calendar.service" in unit  # producer dependency
    assert "sibyl-options-chain.service" in unit
    assert "sibyl-options-data.service" in unit
    assert "SyslogIdentifier=sibyl-dx-paper-earnings-straddle" in unit


def test_producer_unit_writes_shared_tmp():
    svc = (DEPLOY / "sibyl-earnings-calendar.service").read_text()
    assert "earnings_calendar_service.py --once" in svc
    assert "PrivateTmp" not in svc  # must share /tmp/sibyl-dx
    assert "/tmp/sibyl-dx" in svc


def test_producer_timer_is_persistent_daily():
    timer = (DEPLOY / "sibyl-earnings-calendar.timer").read_text()
    assert "Persistent=true" in timer  # reboot-survival (gmk tmpfs /tmp)
    assert "OnCalendar=" in timer
