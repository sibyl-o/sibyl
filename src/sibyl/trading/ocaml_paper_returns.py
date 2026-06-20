"""Returns tap for OCaml paper books → StrategyTournament.

ROOT CAUSE this addresses: the OCaml paper book persists only a *snapshot*
checkpoint (``ocaml/lib/trading/checkpoint.ml``: ``total_equity_cents`` + one
``saved_at``), not an equity *curve* like the Python futures book's
``pnl_history``. So its continuous-PnL ``StrategyTournament`` PSR scorer can
never produce a number — there is no return series to score.
:func:`~sibyl.trading.futures_efficacy.write_futures_returns` works only because
``paper_futures_state.json`` already carries ``pnl_history``.

Rather than a one-shot mirror, this closes the gap with a **stateful
accumulator**: each invocation samples the current OCaml checkpoint's
``(date, equity, cycle_count)``, folds it into a persistent equity-history file
(one point per calendar day, deduped), and derives the daily fractional-return
series the tournament reads.

**Reset-aware.** The OCaml book's ``cycle_count`` is monotonic within a run and
restarts from a low value on a fresh process; a return is computed across a
day-pair ONLY when ``cycle_count`` did not decrease (no restart) AND the prior
equity was positive — so a paper reset starts a *new* return segment instead of
fabricating a spurious return across the discontinuity.

**Fail-soft throughout.** A missing/corrupt checkpoint, an unreadable history, or
fewer than two usable equity points writes ``[]`` and returns 0 — never raises,
so a tap failure cannot break a scheduled run, and the downstream PSR gate fails
closed on the empty file.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_CHECKPOINT_PATH = "/tmp/sibyl-dx-checkpoint.json"
DEFAULT_HISTORY_PATH = "data/ocaml_paper_equity_history.json"
DEFAULT_RETURNS_PATH = "data/ocaml_paper_returns.json"


@dataclass(frozen=True)
class EquityObservation:
    """One sampled point of the OCaml paper book's equity curve."""

    date: str  # ISO calendar date (YYYY-MM-DD), the dedup key
    equity_cents: int
    cycle_count: int
    saved_at: str  # full ISO8601 timestamp from the checkpoint


def _parse_iso_date(saved_at: str) -> str | None:
    """Calendar-date (YYYY-MM-DD) of an ISO8601 timestamp, or None if unparseable.

    Accepts a trailing ``Z`` (UTC) which ``datetime.fromisoformat`` rejected
    before 3.11 — normalize it defensively regardless of runtime.
    """
    try:
        normalized = saved_at.replace("Z", "+00:00") if saved_at.endswith("Z") else saved_at
        return datetime.fromisoformat(normalized).date().isoformat()
    except (ValueError, TypeError, AttributeError):
        return None


def read_checkpoint_equity(
    checkpoint_path: str = DEFAULT_CHECKPOINT_PATH,
) -> EquityObservation | None:
    """Read one equity observation from an OCaml paper checkpoint, or None.

    Fail-soft: a missing file, malformed JSON, or any missing/ill-typed field
    yields ``None`` so the caller can still derive returns from prior history.
    """
    path = Path(checkpoint_path)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text())
        saved_at = str(payload["saved_at"])
        equity_cents = int(payload["total_equity_cents"])
        cycle_count = int(payload["cycle_count"])
    except (OSError, json.JSONDecodeError, KeyError, ValueError, TypeError) as exc:
        logger.warning("read_checkpoint_equity: %s is unreadable (%s)", checkpoint_path, exc)
        return None
    date = _parse_iso_date(saved_at)
    if date is None:
        logger.warning(
            "read_checkpoint_equity: unparseable saved_at %r in %s", saved_at, checkpoint_path
        )
        return None
    return EquityObservation(
        date=date, equity_cents=equity_cents, cycle_count=cycle_count, saved_at=saved_at
    )


def _load_history(history_path: str) -> dict[str, dict]:
    """Load the equity-history map ``{date: {equity_cents, cycle_count, saved_at}}``.

    Fail-soft to ``{}`` on any read/parse error — a corrupt history must not
    abort the run; it is rebuilt forward from subsequent observations.
    """
    path = Path(history_path)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            return {}
        return data
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("_load_history: %s is corrupt (%s); starting fresh", history_path, exc)
        return {}


def _atomic_write_json(path: Path, obj: object) -> None:
    """Write JSON via tmp + rename so a crash never leaves a torn history file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, sort_keys=True))
    tmp.replace(path)


def update_equity_history(history_path: str, obs: EquityObservation) -> dict[str, dict]:
    """Fold ``obs`` into the persistent equity history (dedup by calendar date).

    The latest observation for a given day wins (intraday re-runs overwrite, not
    append). Persisted atomically. Returns the updated in-memory map.
    """
    history = _load_history(history_path)
    history[obs.date] = {
        "equity_cents": obs.equity_cents,
        "cycle_count": obs.cycle_count,
        "saved_at": obs.saved_at,
    }
    _atomic_write_json(Path(history_path), history)
    return history


def derive_daily_returns(history: dict[str, dict]) -> list[float]:
    """Daily fractional returns from the equity history, in date order.

    A return is emitted for a consecutive day-pair ONLY when the book did not
    restart between them (``cycle_count`` non-decreasing) and the prior equity
    was strictly positive — otherwise the pair spans a reset/degenerate boundary
    and is skipped (a new segment begins). Non-finite results are dropped.
    """
    rows = []
    for date in sorted(history):
        entry = history[date]
        try:
            rows.append((int(entry["equity_cents"]), int(entry["cycle_count"])))
        except (KeyError, ValueError, TypeError):
            continue  # malformed row → treat as a gap

    returns: list[float] = []
    for (prev_equity, prev_cycle), (cur_equity, cur_cycle) in zip(rows, rows[1:]):
        if cur_cycle < prev_cycle:
            continue  # book restarted — do not bridge the discontinuity
        if prev_equity <= 0:
            continue  # undefined / degenerate base
        r = cur_equity / prev_equity - 1.0
        if r == r and abs(r) != float("inf"):  # finite (NaN/inf guard)
            returns.append(r)
    return returns


def write_ocaml_paper_returns(
    checkpoint_path: str = DEFAULT_CHECKPOINT_PATH,
    history_path: str = DEFAULT_HISTORY_PATH,
    out_path: str = DEFAULT_RETURNS_PATH,
) -> int:
    """Sample the checkpoint, update history, derive + persist the return series.

    Writes a JSON array of daily fractional returns to ``out_path`` — the path a
    ``StrategyTournament`` PSR scorer reads via ``score_round_for_strategy_pnl``.
    Fewer than two derivable returns writes ``[]``. Fail-soft: never raises.

    Returns the number of returns written.
    """
    try:
        obs = read_checkpoint_equity(checkpoint_path)
        if obs is not None:
            history = update_equity_history(history_path, obs)
        else:
            # Checkpoint glitch: still derive from whatever history we have, so a
            # transient read failure doesn't zero out a real return series.
            history = _load_history(history_path)
        returns = derive_daily_returns(history)
    except Exception:  # noqa: BLE001 — fail-soft, never break a scheduled run
        logger.warning("write_ocaml_paper_returns: derivation failed", exc_info=True)
        returns = []

    if len(returns) < 2:
        returns = []

    try:
        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(returns))
    except OSError:
        logger.warning("write_ocaml_paper_returns: could not write %s", out_path, exc_info=True)
        return 0

    return len(returns)
