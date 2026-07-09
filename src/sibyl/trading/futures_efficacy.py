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
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.research.strategy_tournament import (
    _load_returns,
    probabilistic_sharpe_ratio,
)

logger = logging.getLogger(__name__)

DEFAULT_CHECKPOINT_PATH = "data/paper_futures_state.json"
DEFAULT_RETURNS_PATH = "data/futures_returns.json"
# Wave-3 (protocol §3 Family B): dated CONTRACT-shape twin of the returns
# series, for the MOP-vs-vanilla PAIRED comparison. Differs from the flat
# array on gap days BY DESIGN: the PSR array keeps a frozen-gap's spanning
# multi-day return (absolute performance is still honest over a longer
# holding period), while the paired series WITHHOLDS it (a multi-day unit
# date-paired against a single-day MOP return would be apples-to-oranges) —
# the same 1-business-day rule the sleeve returns writer uses.
DEFAULT_DATED_RETURNS_PATH = "data/research/futures_paper_book.jsonl"
DEFAULT_LEDGER_PATH = "data/futures_daily_equity.jsonl"
DEFAULT_PARQUET_DIR = "data/futures"

# Mark-provenance labels on a daily-equity row. 'parquet_settle' = the paper
# book could mark that day against a real adjusted settle (the continuous
# parquet covered the date); 'frozen' = it could not (parquet missing / stale /
# non-trading day) — the day's equity is a stale-mark artifact, not a real
# observation, and MUST NOT become a 0.0 return (the ADR-021 fake-zero-vol
# anti-pattern: flat fake points deflate measured vol and inflate the PSR).
MARK_PARQUET_SETTLE = "parquet_settle"
MARK_FROZEN = "frozen"


def _parse_iso_date(ts: str) -> str:
    """Parse an ISO-8601 ``ts`` to its UTC-naive calendar date ``YYYY-MM-DD``.

    Tolerates a trailing ``Z`` (``datetime.fromisoformat`` accepts it from
    py3.11 but normalize defensively for older mixed inputs). Raises on
    anything unparseable so the caller can skip the row.
    """
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).date().isoformat()


def _parquet_settle_dates(parquet_dir: str | Path) -> set[str]:
    """The SET of ``observation_date``s across ``<parquet_dir>/*_continuous.parquet``.

    The real settles the FuturesPriceFeed could have marked against, as per-date
    MEMBERSHIP (panel-approved 2026-07-02): the previous max-date coverage check
    (``d <= latest observation_date``) mislabelled a mid-series gap — a date
    ABSENT from the parquet (non-trading day, ingest hole) was stamped
    ``parquet_settle`` once the parquet advanced past it, even though no real
    settle ever existed for that day. A date absent from the parquet is 'frozen'
    even when below the max. Fail-soft: no dir / no files / unreadable → empty
    set (provenance then resolves to 'frozen' — the same fail-closed direction
    as the PSR gate).
    """
    dates: set[str] = set()
    try:
        pdir = Path(parquet_dir)
        if not pdir.is_dir():
            return dates
        import pandas as pd

        for path in pdir.glob("*_continuous.parquet"):
            try:
                df = pd.read_parquet(path, columns=["observation_date"])
            except Exception:  # noqa: BLE001 — one bad file must not blind the rest
                logger.warning("could not read observation_date from %s", path, exc_info=True)
                continue
            if df.empty:
                continue
            dates.update(str(d)[:10] for d in df["observation_date"].dropna().unique())
    except Exception:  # noqa: BLE001 — fail-soft, provenance degrades to 'frozen'
        logger.warning("_parquet_settle_dates failed for %s", parquet_dir, exc_info=True)
        return set()
    return dates


def append_daily_equity(
    checkpoint_path: str = DEFAULT_CHECKPOINT_PATH,
    ledger_path: str = DEFAULT_LEDGER_PATH,
    parquet_dir: str = DEFAULT_PARQUET_DIR,
) -> int:
    """Absorb the book's ``pnl_history`` into a durable daily-equity ledger.

    Reads the paper futures checkpoint's intraday ``pnl_history`` (one entry
    per poll cycle), resamples to DAILY = the LAST ``equity_cents`` per
    calendar date, and appends to ``ledger_path`` — a jsonl file with one
    ``{"date": "YYYY-MM-DD", "equity_cents": N, "mark_source": ...}`` row per
    day, kept sorted by date ascending. Only dates NOT already in the ledger
    are appended (dedup by date), so the ledger is the durable store: a book
    reset / contract-roll wipes ``pnl_history`` but every previously-recorded
    date survives here (existing rows are preserved verbatim, including their
    original ``mark_source``; legacy rows without one stay without one).

    Mark provenance: each NEW row is stamped ``mark_source='parquet_settle'``
    when the row's date is a MEMBER of the continuous-settle parquet's actual
    ``observation_date`` set (the paper book could mark against a real settle)
    or ``'frozen'`` when it is not (parquet missing/stale — the 50¢-seed/
    frozen-book failure mode — or a non-trading day / mid-series ingest hole;
    per-date membership, NOT a max-date coverage check, so a gap below the
    parquet max is still honest-frozen). Best-effort at absorb time: a day
    absorbed long after the fact is compared against the CURRENT parquet, which
    may have healed since — the targeted failure (parquet missing NOW freezing
    today's marks) is caught.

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

        # Read the existing ledger; dedup by date. Whole rows are kept so a
        # rewrite never strips an existing row's mark_source.
        existing: dict[str, dict] = {}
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
                        existing[str(d)] = {**row, "date": str(d), "equity_cents": int(e)}
                except (ValueError, TypeError):
                    continue

        new_dates = [d for d in daily if d not in existing]
        if not new_dates:
            return 0

        # Provenance for the NEW rows: per-date MEMBERSHIP against the actual
        # parquet dates — a date ABSENT from the parquet (non-trading day, ingest
        # hole) is 'frozen' even when below the parquet max; only a day the
        # parquet actually observed could have been marked at a real settle.
        settle_dates = _parquet_settle_dates(parquet_dir)
        for d in new_dates:
            source = MARK_PARQUET_SETTLE if d in settle_dates else MARK_FROZEN
            existing[d] = {"date": d, "equity_cents": daily[d], "mark_source": source}

        # Merge + rewrite sorted by date ascending (the file is small, and a
        # full rewrite keeps it canonically sorted regardless of input order).
        ledger.parent.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps(existing[d]) for d in sorted(existing)]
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
    parquet_dir: str = DEFAULT_PARQUET_DIR,
    dated_out_path: str = DEFAULT_DATED_RETURNS_PATH,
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

    Frozen-mark days are DROPPED, not zeroed (ADR-021): a day whose equity is a
    stale-mark artifact (``mark_source='frozen'``) carries no information — the
    old behavior emitted it as a flat 0.0 return, deflating measured vol and
    inflating the PSR the efficacy gate reads. The frozen day is excluded from
    the equity series entirely, so its neighbors form ONE multi-day return
    (honest: a return over a longer holding period) and a frozen day yields NO
    return point. Legacy rows without a ``mark_source`` are kept — unknown
    provenance is not evidence of a frozen mark, and dropping the accumulated
    soak retroactively would clamp futures for a plumbing reason.

    Fail-soft: a missing checkpoint, an unreadable ledger, or <2 usable ledger
    points writes ``[]`` and returns 0. Never raises — a returns-derivation
    failure must not break the allocation run; the downstream gate then fails
    closed on the empty file.

    Returns:
        Number of daily returns written.
    """
    # Step 1: fold the latest book history into the durable ledger.
    append_daily_equity(checkpoint_path, ledger_path, parquet_dir)

    # Step 2: derive returns from the durable ledger.
    returns: list[float] = []
    dated_rows: list[tuple[str, int]] = []
    try:
        equities: list[int] = []
        n_frozen = 0
        ledger = Path(ledger_path)
        if ledger.exists():
            rows = []
            for line in ledger.read_text().splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                    if row.get("date") is None or row.get("equity_cents") is None:
                        continue
                    if row.get("mark_source") == MARK_FROZEN:
                        n_frozen += 1  # stale-mark artifact — no return point
                        continue
                    rows.append((str(row["date"]), int(row["equity_cents"])))
                except (ValueError, TypeError):
                    continue
            rows.sort(key=lambda r: r[0])
            equities = [e for _, e in rows]
            dated_rows = rows
        if n_frozen:
            logger.info(
                "write_futures_returns: %d frozen-mark day(s) dropped from %s",
                n_frozen,
                ledger_path,
            )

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

    # Wave-3: the dated CONTRACT-shape twin for the §3 Family-B paired
    # comparison (MOP vs this vanilla book). Same frozen-drop rows as above;
    # gap-spanning returns WITHHELD (see DEFAULT_DATED_RETURNS_PATH note).
    # Fail-soft — the paired series must never break the allocation run.
    try:
        from sibyl.trading.sleeves.returns_writer import _business_days_between

        dated = Path(dated_out_path)
        dated.parent.mkdir(parents=True, exist_ok=True)
        lines: list[str] = []
        # zip(rows, rows[1:]) is the consecutive-pairs idiom: lengths differ by
        # exactly 1 BY CONSTRUCTION, so strict=False is required, not a hole.
        for (prev_date, prev), (cur_date, cur) in zip(dated_rows, dated_rows[1:], strict=False):
            if prev <= 0:
                continue
            if _business_days_between(prev_date, cur_date) != 1:
                continue  # gap-spanning unit — withheld from the PAIRED series
            lines.append(json.dumps({"date": cur_date, "return": round((cur - prev) / prev, 8)}))
        tmp = dated.with_suffix(".jsonl.tmp")
        tmp.write_text(("\n".join(lines) + "\n") if lines else "")
        tmp.replace(dated)
    except Exception:  # noqa: BLE001 — paired twin is best-effort; PSR series already written
        logger.warning(
            "write_futures_returns: could not write dated series %s", dated_out_path, exc_info=True
        )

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


def latest_equity_date(
    ledger_path: str = DEFAULT_LEDGER_PATH, *, exclude_frozen: bool = False
) -> str | None:
    """MAX ``date`` in the daily-equity ledger — the last day the return series
    reflects, i.e. the ``window_anchor`` for the strategy series point.

    With ``exclude_frozen=True``, frozen-mark rows are ignored: the anchor is
    the last NON-frozen mark date — the last day that actually contributed a
    return point (frozen days are dropped from the series, so anchoring on them
    would advance the anchor with zero new information; legacy rows without a
    ``mark_source`` count as non-frozen, matching ``write_futures_returns``).
    Fail-soft: missing/unreadable ledger → None (the caller then skips
    persisting)."""
    latest: str | None = None
    try:
        ledger = Path(ledger_path)
        if not ledger.exists():
            return None
        for line in ledger.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
                d = row.get("date")
            except (ValueError, TypeError):
                continue
            if exclude_frozen and row.get("mark_source") == MARK_FROZEN:
                continue
            if d is not None and (latest is None or str(d) > latest):
                latest = str(d)
    except Exception:  # noqa: BLE001 — fail-soft
        logger.warning("latest_equity_date: could not read %s", ledger_path, exc_info=True)
        return None
    return latest


# Latest persisted anchor for the futures PSR series — the idempotency probe
# persist_futures_psr_point uses to SKIP a re-run that carries no new non-frozen
# mark date (``metric='psr'`` is the natural-key discriminator, migration 046).
_LAST_PSR_ANCHOR_SELECT = (
    "SELECT max(window_anchor) AS last_anchor FROM model_performance_series "
    "WHERE model_id = %s AND model_version = %s AND domain = %s AND metric = 'psr'"
)


def _has_new_anchor(
    db: Any, anchor_date: str, model_id: str, model_version: int, domain: str
) -> bool:
    """True when ``anchor_date`` advances past the last persisted PSR point.

    Compares against the ':sim'-suffixed series identity (the writer always
    persists ``sim=True``). Fail-OPEN on lookup error / no support: the
    natural-key upsert is the durable idempotency backstop, so writing anyway
    is safe — only the skip optimization is lost.
    """
    try:
        from sibyl.monitoring.scoreboard import STRATEGY_SIM_SUFFIX

        series_id = (
            model_id if model_id.endswith(STRATEGY_SIM_SUFFIX) else model_id + STRATEGY_SIM_SUFFIX
        )
        rows = db.fetch_all_dicts(_LAST_PSR_ANCHOR_SELECT, (series_id, int(model_version), domain))
        last = rows[0].get("last_anchor") if rows else None
        if last is None:
            return True
        last_date = last.date().isoformat() if isinstance(last, datetime) else str(last)[:10]
        return anchor_date > last_date
    except Exception:  # noqa: BLE001 — fail-open; the upsert stays idempotent
        logger.debug("_has_new_anchor: lookup failed — writing anyway", exc_info=True)
        return True


def persist_futures_psr_point(
    *,
    min_returns: int,
    returns_path: str = DEFAULT_RETURNS_PATH,
    ledger_path: str = DEFAULT_LEDGER_PATH,
    model_id: str = "futures_paper_book",
    model_version: int = 1,
    domain: str = "futures",
    n_trials: int = 1,
    db: Any = None,
) -> dict | None:
    """Persist ONE per-strategy PSR point to ``model_performance_series`` +
    mirror the headline to ``data/futures/rolling_ic.jsonl`` (ADR-015/021).

    Called from the allocate path right after :func:`write_futures_returns`, so
    the point reflects exactly the series the efficacy gate reads. ``sim=True``
    always — these are PAPER-book fills (real parquet marks, simulated
    execution), so the series identity carries the ':sim' discriminator.
    ``min_returns`` MUST be the same floor ``futures_psr_passes`` uses
    (``OrchestratorConfig.futures_min_returns``) — the writer refuses below it.

    ``window_anchor`` = the ledger's last NON-frozen mark date (panel-approved
    2026-07-02) — the last day that actually contributed a return point. Frozen
    days are DROPPED from the return series, so anchoring on the raw latest
    equity date advanced the anchor daily during a parquet freeze and grew a new
    (identical-content) series row per run. Idempotency guard: when no new
    non-frozen date exists since the last persisted point for this series, the
    write is SKIPPED entirely (returns None) — a re-run over an unchanged series
    is a no-op, not an upsert-churn. Fail-soft: any error → None + warning
    (observe-only, never breaks the allocation run); an error in the
    last-anchor lookup falls back to writing (the natural-key upsert is the
    durable idempotency backstop).
    """
    try:
        from sibyl.monitoring.scoreboard import ScoreboardConfig, persist_strategy_series_point

        rets = _load_returns(returns_path)
        anchor_date = latest_equity_date(ledger_path, exclude_frozen=True)
        if anchor_date is None:
            logger.debug(
                "persist_futures_psr_point: no non-frozen equity dates — no anchor, no point"
            )
            return None
        psr = probabilistic_sharpe_ratio(rets, n_trials=n_trials) if len(rets) >= 2 else None
        if db is None:
            from sibyl.db import get_db

            db = get_db()
        if not _has_new_anchor(db, anchor_date, model_id, model_version, domain):
            logger.debug(
                "persist_futures_psr_point: no new non-frozen mark date since the last "
                "persisted point (anchor=%s) — skipping write",
                anchor_date,
            )
            return None
        return persist_strategy_series_point(
            db,
            model_id=model_id,
            model_version=model_version,
            domain=domain,
            metric_kind="psr",
            n_observations=len(rets),
            min_observations=min_returns,
            window_anchor=datetime.fromisoformat(anchor_date).replace(tzinfo=UTC),
            window_days=len(rets),  # one return per (non-frozen) day — the series span
            sim=True,  # paper-book execution; marks are real, fills are simulated
            psr=psr,
            # n_trials=1 here ⇒ DSR ≡ PSR; a duplicated number is not a second metric.
            dsr=None,
            data_root=ScoreboardConfig().data_root,
        )
    except Exception:  # noqa: BLE001 — observe-only, never break the allocation run
        logger.warning("persist_futures_psr_point: failed (non-fatal)", exc_info=True)
        return None
