"""Festina dormant-book detector — catch the silent "0 orders" failure class.

A *dormant* book = the conviction gate admits ZERO names for N consecutive weekly
runs, so the executor places nothing. This is exactly the failure that hid from
2026-06-09 to 2026-06-19 for three weeks: ``sibyl-festina-execute`` exits 0 whether
it places orders or not, so an empty book raised no alarm. This module turns
"0 gate-clearing candidates for N runs" into an explicit verdict the alert monitor
acts on.

Why candidate-count, not literal order-count: in ``--additive`` mode a fully-held,
unchanged book also places 0 orders and is perfectly healthy. The structural
dormancy signal is "the strategy wants to hold nothing" — i.e. nothing clears the
gate — which is unambiguous and matches the bug we actually saw.

Detection envelope (two complementary checks): :func:`assess_dormancy` watches the
*conviction gate* — an empty TARGET book (the 2026-06-09 normalization/source
regression). :func:`execution_gap` covers the *downstream* case the gate can't see —
a non-empty target that placed ZERO orders (every gate-clearing name rounding to 0
shares or below ``min_trade_dollars``). The latter is ADVISORY: a non-empty target
with no orders can't be distinguished from an ``--additive`` no-op (targets already
fully held) from the ledger alone. Together: "wants to hold nothing" AND "wants to
hold something but placed nothing".

Pure + dependency-free so it's trivially testable; the CLI (`festina dormancy-check`)
supplies the runs and fires the webhook.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class RunCandidacy:
    """Per-run gate summary."""

    run_id: int
    n_candidates: int  # names with composite >= min_conviction
    max_composite: float  # NaN if the run had no scored composites


@dataclass(frozen=True)
class DormancyVerdict:
    is_dormant: bool
    window: int  # how many consecutive runs must be empty to alarm
    min_conviction: float
    runs: tuple[RunCandidacy, ...]  # most-recent first, up to `window`

    def summary_line(self) -> str:
        """One parseable line for logs + alert bodies."""
        status = "DORMANT" if self.is_dormant else "OK"
        runs = " ".join(
            f"r{r.run_id}:{r.n_candidates}cand@max{r.max_composite:+.3f}"
            if not math.isnan(r.max_composite)
            else f"r{r.run_id}:0cand@max(nan)"
            for r in self.runs
        )
        return (
            f"dormancy={status} window={self.window} "
            f"min_conviction={self.min_conviction:g} runs=[{runs}]"
        )


def candidates_clearing_gate(scores: Mapping[str, Any], min_conviction: float) -> tuple[int, float]:
    """Return ``(n_names with composite >= min_conviction, max composite)``.

    ``scores`` is a festina_runs ``scores`` payload: ``{ticker: {composite: float, ...}}``.
    Missing / non-numeric / non-finite composites are ignored (defensive against a
    malformed JSONB row — a monitor must never crash on bad data). ``max`` is NaN when
    no finite composite exists (an empty or unscored run).

    The candidate condition (``c > 0 and c >= min_conviction``) mirrors the executor's
    allocator exactly: ``_initial_exclusions`` drops ``eff <= 0`` OR ``eff < min_conviction``
    (with the default ``uncertainty_penalty_lambda=0``, ``eff == composite``). Matching it
    matters at ``min_conviction=0``, where ``>=`` alone would count a zero the executor drops.
    """
    comps: list[float] = []
    for p in scores.values():
        if not isinstance(p, Mapping):
            continue
        c = p.get("composite")
        # bool is an int subclass — exclude it; guard non-numeric before isfinite.
        if not isinstance(c, (int, float)) or isinstance(c, bool) or not math.isfinite(c):
            continue
        comps.append(float(c))
    if not comps:
        return 0, float("nan")
    return sum(1 for c in comps if c > 0.0 and c >= min_conviction), max(comps)


def assess_dormancy(
    runs: Sequence[Mapping[str, Any]],
    *,
    min_conviction: float = 0.3,
    window: int = 2,
) -> DormancyVerdict:
    """Dormant iff the most-recent ``window`` runs ALL admit zero gate-clearing names.

    ``runs`` are festina_runs dicts (each with ``run_id`` + ``scores``); order does
    not matter — they are sorted by ``run_id`` descending and the most-recent
    ``window`` are examined.

    The full-window guard (``len >= window``) means a freshly-deployed system with
    only one empty run does NOT alarm until ``window`` runs exist — a single
    genuinely-low-conviction week is not yet dormancy. ``window`` consecutive empty
    weeks is the high-signal, low-false-positive threshold.
    """
    ordered = sorted(runs, key=lambda r: int(r.get("run_id", 0)), reverse=True)[:window]
    cand: list[RunCandidacy] = []
    for r in ordered:
        n, mx = candidates_clearing_gate(r.get("scores") or {}, min_conviction)
        cand.append(RunCandidacy(run_id=int(r.get("run_id", 0)), n_candidates=n, max_composite=mx))

    is_dormant = len(cand) >= window and all(c.n_candidates == 0 for c in cand)
    return DormancyVerdict(
        is_dormant=is_dormant,
        window=window,
        min_conviction=min_conviction,
        runs=tuple(cand),
    )


def run_ids_with_orders(ledger_lines: Sequence[str]) -> set[int]:
    """Parse a festina order-ledger (JSONL) into the set of run_ids that placed orders.

    Each line is one order record with a ``run_id``. Malformed lines and the synthetic
    ``run_id == -1`` (manual pre-gate cleanup, not a festina run) are skipped.
    """
    import json

    out: set[int] = set()
    for line in ledger_lines:
        line = line.strip()
        if not line:
            continue
        try:
            rid = int(json.loads(line).get("run_id"))
        except (ValueError, TypeError, json.JSONDecodeError):
            continue
        if rid >= 0:
            out.add(rid)
    return out


def execution_gap(runs: Sequence[RunCandidacy], placed_run_ids: set[int]) -> bool:
    """True if the examined runs placed ZERO orders despite ≥1 having a non-empty target.

    This catches a book emptied *downstream* of the conviction gate — every name clears
    the gate but they all round to zero shares or fall below ``min_trade_dollars`` — which
    the gate-based :func:`assess_dormancy` cannot see. ADVISORY, not a hard verdict: a
    non-empty target with no orders can also be an ``--additive`` no-op (the targets are
    already fully held), which the ledger alone can't distinguish from a real failure.
    """
    if not runs:
        return False
    any_nonempty = any(r.n_candidates > 0 for r in runs)
    none_placed = all(r.run_id not in placed_run_ids for r in runs)
    return any_nonempty and none_placed


__all__ = [
    "DormancyVerdict",
    "RunCandidacy",
    "assess_dormancy",
    "candidates_clearing_gate",
    "execution_gap",
    "run_ids_with_orders",
]
