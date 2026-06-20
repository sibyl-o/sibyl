"""Futures-sleeve efficacy gate (Lever 2).

The futures sleeve gets ~20-30% of the production book via
:meth:`PortfolioOrchestrator.allocate_book_split`, yet its continuous-PnL
:class:`~sibyl.research.strategy_tournament.FuturesTournament` PSR scorer has
never produced a number — the paper futures book has placed ~1 trade and no
returns file exists. Routing real capital to an *unmeasured* sleeve dilutes
v7's validated edge the moment live routing turns on.

This module closes that gap with two fail-direction-asymmetric pieces:

1. :func:`write_futures_returns` — derive the paper futures book's daily
   fractional-return series from its persisted ``pnl_history`` (the equity
   curve already lives in ``data/paper_futures_state.json``; no new
   LiveTrader/PnLTracker hook is needed) and write it to the
   ``FuturesTournament`` returns_path. **Fail-soft**: a missing checkpoint or
   <2 equity points writes ``[]`` and returns 0 — never raises.

2. :func:`futures_psr_passes` — the allocation-time gate. Loads that returns
   file, requires ``min_returns`` observations, and computes the Probabilistic
   Sharpe Ratio (reusing
   :func:`~sibyl.research.strategy_tournament.probabilistic_sharpe_ratio` — the
   same selection-bias-discounted metric the tournament uses, NOT a
   reimplementation). **Fail-CLOSED**: missing / too-short / any exception →
   ``(False, ...)`` so the orchestrator clamps the futures share to its floor.

The asymmetry is deliberate. The system convention is fail-OPEN, but for
capital allocation to an *unproven* sleeve the safe failure is
fail-to-floor-allocation (0.0 by default) — strictly more conservative than
today's 0.30. The proven v7 equities book absorbs the freed weight, so total
invested capital is unchanged; only the futures slice is gated.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from sibyl.research.strategy_tournament import (
    _load_returns,
    probabilistic_sharpe_ratio,
)

logger = logging.getLogger(__name__)

DEFAULT_CHECKPOINT_PATH = "data/paper_futures_state.json"
DEFAULT_RETURNS_PATH = "data/futures_returns.json"


def write_futures_returns(
    checkpoint_path: str = DEFAULT_CHECKPOINT_PATH,
    out_path: str = DEFAULT_RETURNS_PATH,
) -> int:
    """Derive + persist the paper futures book's daily fractional returns.

    Reads the paper futures checkpoint's ``pnl_history`` equity curve (via
    :meth:`PortfolioOrchestrator.extract_returns_from_checkpoints`), extracts
    the ``"futures"`` daily-return series, and writes it as a json array of
    floats to ``out_path`` — the path the ``FuturesTournament`` PSR scorer and
    :func:`futures_psr_passes` read.

    Fail-soft: a missing checkpoint, an unreadable file, or <2 equity points
    writes ``[]`` and returns 0. Never raises — a returns-derivation failure
    must not break the allocation run; the downstream gate then fails closed on
    the empty file.

    Returns:
        Number of daily returns written.
    """
    returns: list[float] = []
    try:
        # Lazy import: avoid a portfolio_orchestrator <-> futures_efficacy
        # import cycle (the orchestrator lazily imports this module).
        from sibyl.trading.portfolio_orchestrator import PortfolioOrchestrator

        df = PortfolioOrchestrator.extract_returns_from_checkpoints({"futures": checkpoint_path})
        if "futures" in df.columns:
            returns = [float(x) for x in df["futures"].tolist()]
    except Exception:  # noqa: BLE001 — fail-soft, never break the allocation run
        logger.warning(
            "write_futures_returns: could not derive returns from %s",
            checkpoint_path,
            exc_info=True,
        )
        returns = []

    if len(returns) < 2:
        returns = []

    try:
        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(returns))
    except OSError:
        logger.warning("write_futures_returns: could not write %s", out_path, exc_info=True)
        return 0

    return len(returns)


def futures_psr_passes(
    returns_path: str,
    min_returns: int,
    min_psr: float,
    n_trials: int = 1,
) -> tuple[bool, float | None, int]:
    """Decide whether the futures sleeve has earned its book share.

    Loads the daily-return series from ``returns_path`` (reusing
    :func:`~sibyl.research.strategy_tournament._load_returns`), requires at
    least ``min_returns`` observations, then computes the Probabilistic Sharpe
    Ratio and compares it to ``min_psr``.

    Fail-CLOSED: a missing / unreadable / too-short series, or any unexpected
    exception, returns ``(False, ...)`` so the orchestrator clamps the futures
    share to its floor. This is the SAFE failure for capital allocation to an
    unproven sleeve.

    Args:
        returns_path: Path to the futures daily-returns file (json array or
            jsonl, per ``_load_returns``).
        min_returns: Minimum number of daily returns required to evaluate.
        min_psr: PSR threshold the sleeve must meet or beat to pass.
        n_trials: Multiple-testing count fed to the PSR (selection-bias
            penalty). Defaults to 1.

    Returns:
        ``(passes, psr, n_returns)``:
          * ``passes`` — True only when ``len(rets) >= min_returns`` AND
            ``psr >= min_psr``.
          * ``psr`` — the computed PSR, or ``None`` when too few returns to
            evaluate (or on error).
          * ``n_returns`` — number of returns loaded.
    """
    try:
        rets = _load_returns(returns_path)
        n = len(rets)
        if n < min_returns:
            return (False, None, n)
        psr = probabilistic_sharpe_ratio(rets, n_trials=n_trials)
        return (psr >= min_psr, psr, n)
    except Exception:  # noqa: BLE001 — fail-CLOSED to floor allocation
        logger.warning(
            "futures_psr_passes: error evaluating %s; failing closed",
            returns_path,
            exc_info=True,
        )
        return (False, None, 0)
