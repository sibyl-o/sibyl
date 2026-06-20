"""Futures-sleeve efficacy gate (Lever 2).

The futures sleeve gets ~20-30% of the production book via
:meth:`PortfolioOrchestrator.allocate_book_split`, yet its continuous-PnL
:class:`~sibyl.research.strategy_tournament.FuturesTournament` PSR scorer has
never produced a number — the paper futures book has placed ~1 trade and no
returns file exists. Routing real capital to an *unmeasured* sleeve dilutes
v7's validated edge the moment live routing turns on.

This module closes that gap with two fail-direction-asymmetric pieces:

1. :func:`write_futures_returns` — derive the paper futures book's daily
   fractional-return series and write it to the ``FuturesTournament``
   returns_path. The equity curve is first absorbed into a **durable,
   append-only daily-equity ledger** (``data/futures_daily_equity.jsonl``, via
   :func:`append_daily_equity`) and the returns are computed from THAT, not
   directly from the book's volatile ``pnl_history``. This matters because a
   book RESET / contract-roll WIPES ``pnl_history`` in
   ``data/paper_futures_state.json``, so deriving the ~30-point PSR soak from
   the live book alone can never accumulate — the gate would clamp futures for
   a *plumbing* reason rather than a genuine "no edge." The ledger dedups by
   calendar date and retains all prior dates across resets. **Fail-soft**: a
   missing checkpoint or <2 ledger points writes ``[]`` and returns 0 — never
   raises.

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
from datetime import datetime
from pathlib import Path

from sibyl.research.strategy_tournament import (
    _load_returns,
    probabilistic_sharpe_ratio,
)

logger = logging.getLogger(__name__)

DEFAULT_CHECKPOINT_PATH = "data/paper_futures_state.json"
DEFAULT_RETURNS_PATH = "data/futures_returns.json"
DEFAULT_LEDGER_PATH = "data/futures_daily_equity.jsonl"


def _parse_iso_date(ts: str) -> str:
    """Parse an ISO-8601 ``ts`` to its UTC-naive calendar date ``YYYY-MM-DD``.

    Tolerates a trailing ``Z`` (``datetime.fromisoformat`` accepts it from
    py3.11 but normalize defensively for older mixed inputs). Raises on
    anything unparseable so the caller can skip the row.
    """
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).date().isoformat()


def append_daily_equity(
    checkpoint_path: str = DEFAULT_CHECKPOINT_PATH,
    ledger_path: str = DEFAULT_LEDGER_PATH,
) -> int:
    """Absorb the book's ``pnl_history`` into a durable daily-equity ledger.

    Reads the paper futures checkpoint's intraday ``pnl_history`` (one entry
    per poll cycle), resamples to DAILY = the LAST ``equity_cents`` per
    calendar date, and appends to ``ledger_path`` — a jsonl file with one
    ``{"date": "YYYY-MM-DD", "equity_cents": N}`` row per day, kept sorted by
    date ascending. Only dates NOT already in the ledger are appended (dedup by
    date), so the ledger is the durable store: a book reset / contract-roll
    wipes ``pnl_history`` but every previously-recorded date survives here.

    Fail-soft: a missing checkpoint, an unreadable/unparseable file, or any IO
    error returns 0 and never raises — a ledger-update failure must not break
    the allocation run.

    Returns:
        Number of NEW daily rows appended.
    """
    try:
        ckpt = Path(checkpoint_path)
        if not ckpt.exists():
            return 0
        data = json.loads(ckpt.read_text())
        history = data.get("pnl_history", []) or []

        # Resample intraday history → last equity_cents per calendar date.
        daily: dict[str, int] = {}
        for entry in history:
            ts = entry.get("ts")
            eq = entry.get("equity_cents")
            if ts is None or eq is None:
                continue
            try:
                day = _parse_iso_date(str(ts))
            except (ValueError, TypeError):
                continue
            # Later entries overwrite earlier ones → last equity per date.
            daily[day] = int(eq)

        if not daily:
            return 0

        # Read the existing ledger; dedup by date.
        existing: dict[str, int] = {}
        ledger = Path(ledger_path)
        if ledger.exists():
            for line in ledger.read_text().splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                    d = row.get("date")
                    e = row.get("equity_cents")
                    if d is not None and e is not None:
                        existing[str(d)] = int(e)
                except (ValueError, TypeError):
                    continue

        new_dates = [d for d in daily if d not in existing]
        if not new_dates:
            return 0

        # Merge + rewrite sorted by date ascending (the file is small, and a
        # full rewrite keeps it canonically sorted regardless of input order).
        for d in new_dates:
            existing[d] = daily[d]
        ledger.parent.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps({"date": d, "equity_cents": existing[d]}) for d in sorted(existing)]
        ledger.write_text("\n".join(lines) + "\n")
        return len(new_dates)
    except Exception:  # noqa: BLE001 — fail-soft, never break the allocation run
        logger.warning(
            "append_daily_equity: could not update ledger %s from %s",
            ledger_path,
            checkpoint_path,
            exc_info=True,
        )
        return 0


def write_futures_returns(
    checkpoint_path: str = DEFAULT_CHECKPOINT_PATH,
    out_path: str = DEFAULT_RETURNS_PATH,
    ledger_path: str = DEFAULT_LEDGER_PATH,
) -> int:
    """Derive + persist the paper futures book's daily fractional returns.

    Two steps:

    1. :func:`append_daily_equity` absorbs the book's latest ``pnl_history``
       into the durable daily-equity ledger at ``ledger_path``.
    2. Returns are then computed from that DURABLE LEDGER (consecutive-day
       fractional changes) — NOT directly from ``pnl_history`` — so a book
       reset that wipes ``pnl_history`` does not wipe the soak. The series is
       written as a json array of floats to ``out_path``, the path the
       ``FuturesTournament`` PSR scorer and :func:`futures_psr_passes` read.

    Fail-soft: a missing checkpoint, an unreadable ledger, or <2 ledger points
    writes ``[]`` and returns 0. Never raises — a returns-derivation failure
    must not break the allocation run; the downstream gate then fails closed on
    the empty file.

    Returns:
        Number of daily returns written.
    """
    # Step 1: fold the latest book history into the durable ledger.
    append_daily_equity(checkpoint_path, ledger_path)

    # Step 2: derive returns from the durable ledger.
    returns: list[float] = []
    try:
        equities: list[int] = []
        ledger = Path(ledger_path)
        if ledger.exists():
            rows = []
            for line in ledger.read_text().splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                    if row.get("date") is not None and row.get("equity_cents") is not None:
                        rows.append((str(row["date"]), int(row["equity_cents"])))
                except (ValueError, TypeError):
                    continue
            rows.sort(key=lambda r: r[0])
            equities = [e for _, e in rows]

        for i in range(1, len(equities)):
            prev = equities[i - 1]
            if prev <= 0:  # guard div-by-zero / nonsensical equity
                continue
            returns.append((equities[i] - prev) / prev)
    except Exception:  # noqa: BLE001 — fail-soft, never break the allocation run
        logger.warning(
            "write_futures_returns: could not derive returns from ledger %s",
            ledger_path,
            exc_info=True,
        )
        returns = []

    if len(returns) < 1:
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
