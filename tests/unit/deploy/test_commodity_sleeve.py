"""Guards for the commodity/FX TSMOM paper sleeve (config + unit + dashboard)."""

from __future__ import annotations

import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
CONFIG = REPO_ROOT / "configs" / "paper_futures_commodity.toml"

CORE_ROOTS = {"CL", "NG", "GC", "SI", "HG", "ZC", "ZS", "6E"}
_MONTH_CODES = set("FGHJKMNQUVXZ")


def _cfg() -> dict:
    with open(CONFIG, "rb") as f:
        return tomllib.load(f)


def test_config_is_paper_futures_commodity():
    cfg = _cfg()
    assert cfg["paper_mode"] is True
    assert cfg["trader"]["domain"] == "futures"
    assert cfg["trader"]["checkpoint_path"] == "data/paper_futures_commodity_state.json"


def test_enabled_roots_are_the_core_eight():
    assert set(_cfg()["strategy"]["futures"]["enabled_roots"]) == CORE_ROOTS


def test_conservative_risk_posture():
    cfg = _cfg()
    fut = cfg["strategy"]["futures"]
    risk = cfg["risk"]
    assert fut["target_vol_annualized"] == 0.07  # the real risk control
    assert fut["base_capital_cents"] == 50_000_000  # $500k
    assert risk["bankroll_cents"] == 50_000_000
    assert risk["max_position_pct"] == 0.50  # aggregate brake (vol target is the real control)
    assert risk["max_total_exposure_pct"] == 1.0  # framework caps exposure at (0, 1]
    assert fut["series_source"] == "parquet"
    assert fut["beta_hedge_enabled"] is False


def test_risk_values_pass_position_limit_validator():
    """The trader constructs a LimitConfig at startup (factory maps
    max_total_exposure_pct -> LimitConfig.max_exposure_pct), whose __post_init__
    enforces (0, 1]. tomllib-loading the config does NOT exercise that validator,
    so this constructs it to catch an out-of-range cap (the 2.0 that crash-looped
    the service on first deploy)."""
    from sibyl.risk.position_limits import LimitConfig

    risk = _cfg()["risk"]
    # Must not raise ValueError("max_exposure_pct must be in (0, 1] …"):
    LimitConfig(
        max_position_pct=risk["max_position_pct"],
        max_exposure_pct=risk["max_total_exposure_pct"],
    )


def test_contract_ids_cover_roots_in_tsmom_format():
    """Each pinned ID must be ROOT+MONTHCODE+YY (the shape TSMOMStrategy emits:
    f'{root}{front.contract_month}'), one per enabled root. Format-only — robust to
    contract rolls (the gmk smoke catches an actual roll mismatch)."""
    cfg = _cfg()
    ids = cfg["trader"]["contract_ids"]
    assert len(ids) == len(set(ids)), "duplicate contract_ids"
    roots = set(cfg["strategy"]["futures"]["enabled_roots"])
    assert len(ids) == len(roots)
    seen = set()
    for cid in ids:
        root, month, year = cid[:-3], cid[-3], cid[-2:]
        assert root in roots, f"{cid}: root {root!r} not in enabled_roots"
        assert month in _MONTH_CODES, f"{cid}: bad month code {month!r}"
        assert year.isdigit(), f"{cid}: bad year {year!r}"
        seen.add(root)
    assert seen == roots, f"missing contract_ids for roots: {roots - seen}"


UNIT = REPO_ROOT / "deploy" / "systemd-user" / "sibyl-paper-futures-commodity.service"


def test_service_runs_the_sleeve_config():
    unit = UNIT.read_text()
    assert "--config configs/paper_futures_commodity.toml" in unit
    assert "--strategy futures" in unit
    assert "--domain futures" in unit
    assert "SyslogIdentifier=sibyl-paper-futures-commodity" in unit
    assert "WantedBy=default.target" in unit


def test_dashboard_registers_the_commodity_book():
    from sibyl.monitoring.ops_dashboard import _PAPER_STATE_REGISTRY

    entry = _PAPER_STATE_REGISTRY.get("paper_futures_commodity_state.json")
    assert entry is not None, "commodity sleeve not registered for the dashboard"
    domain, label = entry
    assert domain == "futures"
    assert "Commodity" in label or "commodity" in label
