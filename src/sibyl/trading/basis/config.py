"""src/sibyl/trading/basis/config.py — pre-registered basis_harvest parameters.

Every threshold here is PRE-REGISTERED (spec 2026-07-03). Do not tune
post-hoc; changing a value is a spec amendment, not a config tweak.
Fail-closed: a zero/negative fee or missing contract table refuses to load.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[4]
DEFAULT_CONFIG_PATH = _REPO_ROOT / "configs" / "basis_harvest.toml"


@dataclass(frozen=True)
class ContractSpec:
    """One CME micro root (MBT/MET) + its paired Kraken spot symbol."""

    kraken_symbol: str  # e.g. "XBTUSD" (lob_store capture symbol)
    contract_size_coin: float  # 0.1 for both micros
    tick_cents_per_contract: int  # MBT 50, MET 3
    slippage_cents_per_contract: int  # >= 1 tick (pre-registered)
    futures_fee_per_side_cents: int  # IBKR+CME+NFA per contract-side; MUST be > 0


@dataclass(frozen=True)
class BasisHarvestConfig:
    entry_buffer_bps: int = 150
    brr_gate_bps: int = 20
    spot_taker_fee_bps: int = 26
    im_floor_fraction: float = 0.25
    im_vol_k: float = 4.0  # IM = max(floor, k * sigma_daily * sqrt(5))
    margin_stress_multiplier: float = 2.0
    debit_spread_bps: int = 150  # margin-loan rate = DTB3 + this
    transfer_lag_hours: float = 24.0
    dd_stop_entries_pct: float = 7.0
    dd_flatten_pct: float = 10.0
    roll_days_before_ltd: int = 2
    futures_quote_max_age_s: float = 1500.0  # delayed feed: 15 min + margin
    kraken_match_tolerance_s: float = 120.0
    # Amendment #1805: the print-time tracking-gate window gets its OWN knob —
    # sharing kraken_match_tolerance_s would let a future retune of LIVE quote
    # matching silently redefine the pre-registered gate MEASUREMENT window.
    brr_print_match_tolerance_s: float = 120.0
    brr_max_age_s: float = 36.0 * 3600.0  # RR-type indices (BRR): once-daily 4pm-London print
    # RTI-type (ETHUSD_RTI) two-tier staleness. The __NEXT_DATA__ page-cache
    # lag is UNMEASURED, so the 1h soft budget is PROVISIONAL (revisit after a
    # week of observed payload ages — the WARN lines carry the data): past it
    # the orchestrator only WARNS; the cycle fail-closes (rti_stale) only past
    # the hard budget.
    rti_max_age_s: float = 3600.0  # soft: WARN past this (provisional)
    rti_max_age_hard_s: float = 3.0 * 3600.0  # hard: SKIP cycle (rti_stale) past this
    dtb3_max_age_days: int = 7
    sleeve_equity_usd: float = 100_000.0
    min_open_interest: int = 0  # 0 = OI floor disabled when feed lacks OI
    # BRR sanity band — maximum tolerated |BRR/spot − 1| before the cycle skips
    # with ``brr_sanity``. The BRR is a once-daily 4 pm London print; BTC moves
    # 2–5 % intraday, so the pre-registered 2 % (0.02) default in validate_brr()
    # false-trips on every normal-market cycle after spot drifts past the band.
    # Amendment #1908: widened to 0.20 (20 %) — still catches egregious parse
    # errors (the Phase-0 ~75 % deviation) while tolerating up to a full day of
    # BTC volatility between consecutive BRR publications.
    brr_sanity_band: float = 0.20
    # Skip-streak dead-man (2026-08-06→10 silent-outage guard): consecutive
    # ERROR-skip cycles (skipped_reason set) before the CLI exits 2.
    deadman_error_skip_threshold: int = 3
    contracts: dict[str, ContractSpec] = field(default_factory=dict)


def load_basis_config(path: Path | None = None) -> BasisHarvestConfig:
    """Load + validate the pre-registered config. Raises ValueError on any
    fail-closed violation (zero fee, missing contracts, bad tick)."""
    cfg_path = path or DEFAULT_CONFIG_PATH
    with open(cfg_path, "rb") as f:
        raw = tomllib.load(f)["basis_harvest"]
    contracts_raw = raw.pop("contracts", {})
    contracts = {root: ContractSpec(**spec) for root, spec in contracts_raw.items()}
    if not contracts:
        raise ValueError("basis_harvest config has no [basis_harvest.contracts.*] tables")
    for root, spec in contracts.items():
        if spec.futures_fee_per_side_cents <= 0:
            raise ValueError(
                f"{root}: futures_fee_per_side_cents must be > 0 (costs never silently zero)"
            )
        if spec.slippage_cents_per_contract < spec.tick_cents_per_contract:
            raise ValueError(f"{root}: slippage below one tick violates the pre-registered floor")
    cfg = BasisHarvestConfig(**raw, contracts=contracts)
    if not (0.0 < cfg.brr_sanity_band < 1.0):
        raise ValueError(
            f"brr_sanity_band must be in (0, 1) (got {cfg.brr_sanity_band}); "
            "0.20 = 20 % is the pre-registered amendment value"
        )
    if cfg.deadman_error_skip_threshold <= 0:
        raise ValueError(
            f"deadman_error_skip_threshold must be > 0 (got {cfg.deadman_error_skip_threshold})"
        )
    if cfg.rti_max_age_s <= 0 or cfg.rti_max_age_hard_s <= 0:
        raise ValueError(
            f"rti_max_age_s ({cfg.rti_max_age_s}) and rti_max_age_hard_s "
            f"({cfg.rti_max_age_hard_s}) must be > 0"
        )
    if cfg.rti_max_age_hard_s < cfg.rti_max_age_s:
        raise ValueError(
            f"rti_max_age_hard_s ({cfg.rti_max_age_hard_s}) must be >= rti_max_age_s "
            f"({cfg.rti_max_age_s}) — the WARN tier sits inside the SKIP tier"
        )
    return cfg
