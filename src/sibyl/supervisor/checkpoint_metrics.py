"""Shared interpretation of the trader's PnL/risk checkpoint for supervision."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

PAPER_STATE_DOMAINS = {
    "paper_economics_state.json": "economics",
    "paper_mm_economics_state.json": "economics",
    "paper_crypto_state.json": "crypto",
    "paper_nfl_state.json": "nfl",
    "paper_nhl_state.json": "nhl",
    "paper_mlb_state.json": "mlb",
    # paper_weather_fx_state.json + paper_equities_state.json retired 2026-06-04
    # (orphan zombie books — see ops_dashboard._PAPER_STATE_REGISTRY note).
    "paper_weather_state.json": "weather",
    "paper_state_weather_v2.json": "weather",
    "paper_vrp_state.json": "crypto",
}


def known_paper_state_paths(data_dir: Path) -> list[Path]:
    """Existing supervisor checkpoints; inventory does not imply process liveness."""
    return sorted(
        path for filename in PAPER_STATE_DOMAINS if (path := data_dir / filename).exists()
    )


def checkpoint_metrics(state: Mapping[str, Any]) -> dict[str, Any]:
    """Read NAV, loss from initial capital and the halt latch without changing state.

    PnLTracker stores cash after opening trades, so NAV is initial capital plus
    realized and unrealized PnL. Older summaries lacking realized PnL retain
    their cash-based interpretation. The supervisor's configured emergency
    threshold is a fraction of initial equity (configs/supervisor.toml), so
    preserve that policy rather than substituting the trading risk gate's
    high-water-mark drawdown. The nested halt snapshot is authoritative.
    """
    initial = state.get("initial_equity_cents", 100_000)
    realized = state.get("realized_pnl_cents", 0)
    unrealized = state.get("unrealized_pnl_cents", 0)
    equity = (
        initial + realized + unrealized
        if "realized_pnl_cents" in state
        else state.get("cash_cents", initial) + unrealized
    )
    kill_switch = state.get("kill_switch") or {}
    return {
        "initial_equity_cents": initial,
        "equity_cents": equity,
        "realized_pnl_cents": realized,
        "unrealized_pnl_cents": unrealized,
        "drawdown_pct": max(0.0, (initial - equity) / initial) if initial > 0 else 0.0,
        "kill_switch": bool(kill_switch.get("triggered", state.get("kill_switch_active", False))),
    }
