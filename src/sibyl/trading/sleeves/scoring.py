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
    record: bool = True,
) -> tuple[RoundResult | None, str | None]:
    """Register (if new) + score one sleeve's round.

    Returns ``(result, degraded)``. ``result is None`` => nothing recordable
    (<2 returns — no PSR, no fake zero). ``degraded`` non-None => tournament
    registration failed, so the round was NOT recorded on the board — but the
    MEASUREMENT still happened: ``result`` carries the PSR the kill evaluator
    needs. Registration failure must degrade, never abort the caller: on
    2026-08-04 an 11th family arm hit max_active=10 here and the raised
    ValueError aborted the whole kill loop, discarding every arm's verdict.

    ``record=False`` = pure measurement: no registration, no ``record_round``
    (panel review 2026-08-05: ``record_round`` appends blindly, so the kill
    loop's score-from-disk path must not re-record a round — and the python
    arm keeps its own tournament state per W1-G, so registering it on THIS
    board was only ever a side effect).
    """
    name = sleeve_model_id(strategy)
    degraded: str | None = None
    registered = name in tournament.state.challengers
    if record and not registered:
        try:
            tournament.register_challenger(ChallengerSpec(name=name, parent_model_id=name))
            registered = True
        except Exception as exc:  # noqa: BLE001 — degrade, never abort (see docstring)
            degraded = f"{name}: tournament registration failed: {exc}"
            logger.error(
                "sleeve %s: tournament registration failed — scoring proceeds, "
                "round NOT recorded on the board: %s",
                name,
                exc,
            )
    result = score_round_for_strategy_pnl(
        challenger_name=name,
        as_of=as_of,
        domain="options",
        returns_path=returns_path,
        n_trials=max(1, int(n_trials)),
    )
    if result.ic is None:  # <2 returns -> no PSR -> record nothing (no fake zero)
        return None, degraded
    if record and registered:
        tournament.record_round(result)
    return result, degraded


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
