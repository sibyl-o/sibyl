"""Score sleeve return series into the options StrategyTournament + scoreboard.

Template: scripts/run_r_strategies.py::score_into_tournament (the proven
R-strategy path). PSR lands in RoundResult.ic; the scoreboard point goes through
persist_strategy_series_point(domain="options", metric_kind="psr", sim=True) —
paper fills, honestly discriminated. min_observations=30 (the canonical futures
floor): points are REFUSED (not faked) until ~6 weeks of dailies accrue.
"""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from sibyl.monitoring.scoreboard import persist_strategy_series_point
from sibyl.research.strategy_tournament import StrategyTournament, score_round_for_strategy_pnl
from sibyl.research.tournament import ChallengerSpec, RoundResult

logger = logging.getLogger(__name__)

MODEL_ID_PREFIX = "ocaml_"
MIN_OBSERVATIONS = 30  # canonical floor (futures_psr_passes / panel hygiene)
WINDOW_DAYS = 90


def sleeve_model_id(strategy: str) -> str:
    return f"{MODEL_ID_PREFIX}{strategy}"


def score_sleeve(
    tournament: StrategyTournament,
    *,
    strategy: str,
    returns_path: str,
    as_of: str,
    n_trials: int,
) -> RoundResult | None:
    """Register (if new) + score one sleeve's round; None => nothing recorded."""
    name = sleeve_model_id(strategy)
    if name not in tournament.state.challengers:
        tournament.register_challenger(ChallengerSpec(name=name, parent_model_id=name))
    result = score_round_for_strategy_pnl(
        challenger_name=name,
        as_of=as_of,
        domain="options",
        returns_path=returns_path,
        n_trials=max(1, int(n_trials)),
    )
    if result.ic is None:  # <2 returns -> no PSR -> record nothing (no fake zero)
        return None
    tournament.record_round(result)
    return result


def persist_sleeve_point(
    db: Any,
    *,
    strategy: str,
    round_result: RoundResult,
    window_anchor: datetime,
    n_observations: int,
    dsr: float | None = None,
    data_root: Path = Path("data"),
) -> dict[str, Any] | None:
    """One per-sleeve PSR point -> model_performance_series (sim, fail-closed).

    ``dsr`` (Phase-5 W1-B) = the GLOBAL-counter-deflated DSR
    (strategy_tournament.global_deflated_sharpe over PG strategy_trials) — a
    reported-not-gating column beside the family-deflated ``psr``. None (db
    down / degenerate series) is stored as NULL, never fabricated. ``data_root``
    is injectable so tests keep the rolling-ic sidecar mirror out of the repo.
    """
    return persist_strategy_series_point(
        db,
        model_id=sleeve_model_id(strategy),
        model_version=1,
        domain="options",
        metric_kind="psr",
        n_observations=int(n_observations),
        min_observations=MIN_OBSERVATIONS,
        window_anchor=window_anchor,
        window_days=WINDOW_DAYS,
        sim=True,
        psr=round_result.ic,
        dsr=dsr,
        low_sample=int(n_observations) < MIN_OBSERVATIONS,
        data_root=data_root,
    )
