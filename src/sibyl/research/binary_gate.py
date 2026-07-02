"""Binary-domain backtest promotion gate (ADR-021 flywheel — crypto first).

The equities entry gate (:mod:`sibyl.research.gate_eval`) trains an E0-embargoed
challenger variant per fold and scores its cross-sectional rank-IC. Binary domains
(crypto scalar-brackets, sports moneylines) don't work that way: their challengers'
predictions are ALREADY LOGGED at decision time in ``validator_outcomes.jsonl`` and
scored against the settled outcome. That makes the backtest gate both *simpler* and
*leakage-safe by construction*:

* no fold-training — a challenger is scored on the predictions it actually made, so
  there is no train-through-window to embargo (the equities E0 problem cannot arise);
* the metric is Brier-**skill** ``1 - brier``, which is higher-is-better exactly like
  rank-IC, so the Δ-vs-incumbent machinery in :mod:`sibyl.research.backtest_gate`
  (effective-sample lower bound over overlapping folds + BH-FDR) applies *unchanged*
  — no sign flip.

PAIRED FOLD SCORING (the disjoint-universe fix)
-----------------------------------------------
Each fold scores the challenger AND the frozen incumbent over the SAME settled
window, but **only on the intersection of contracts BOTH models scored**. Scoring
each model on its own logged universe (the pre-2026-07 behavior) measured contract
*easiness*, not model *skill*: a challenger that happened to log predictions on a
calmer set of contracts posted a better Brier with no real edge, and the Δ series
compared two unrelated measurements. On the intersection the shared-contract luck
cancels, so Δ-skill is a real relative-edge estimate — the same paired principle as
:mod:`sibyl.monitoring.scoreboard_pairs` (live gate), so entry and live confirmation
measure one quantity.

A fold is FAIL-CLOSED (``delta_skill=None``, dropped from the Δ series, never scored
as a tie) when the paired intersection is too thin to trust:
``overlap < max(MIN_OVERLAP_ABS, MIN_OVERLAP_FRAC * min(n_challenger_universe,
n_incumbent_universe))`` — both floors are panel-required. The absolute floor stops a
handful of shared contracts from deciding a fold; the fractional floor stops a large
universe from being judged on an unrepresentative sliver of it. Contracts whose two
rows disagree on the settled outcome are non-comparable → dropped + noted (the crypto
analog of the equities universe-mismatch drop).

Folds do NOT use the equities forward-realization anchor: binary outcomes in a window
are already settled, so the latest fold is ``as_of_end`` itself, stepping back
``step_days``. Overlapping windows share settled outcomes, so ``effective_n_folds``
(``horizon_days = window_days``) still de-inflates the independent-observation count.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pandas as pd

from sibyl.research.backtest_gate import (
    DEFAULT_IC_DELTA_MARGIN,
    DEFAULT_MIN_FOLDS,
    DeltaICVerdict,
    evaluate_delta_ic,
)

logger = logging.getLogger(__name__)

DEFAULT_WINDOW_DAYS = 30
DEFAULT_N_FOLDS = 6
DEFAULT_STEP_DAYS = 30  # non-overlapping monthly windows by default (crypto settles daily)

# Paired-overlap fail-closed floors (panel-required, BOTH apply):
# the scored intersection must reach max(MIN_OVERLAP_ABS,
# MIN_OVERLAP_FRAC * min(n_challenger_universe, n_incumbent_universe)).
MIN_OVERLAP_ABS = 30
MIN_OVERLAP_FRAC = 0.3


@dataclass(frozen=True)
class BinaryFoldOutcome:
    fold_as_of: str
    challenger_skill: float | None  # 1 - brier over the PAIRED intersection (higher better)
    incumbent_skill: float | None
    delta_skill: float | None  # challenger - incumbent (positive = challenger better)
    n_obs: int  # matched contracts actually scored (the paired intersection)
    note: str = ""


@dataclass(frozen=True)
class BinaryChallengerGateReport:
    challenger_id: str
    incumbent_id: str
    domain: str
    folds: list[BinaryFoldOutcome]
    verdict: DeltaICVerdict

    @property
    def promote_to_shadow(self) -> bool:
        """Point-pass ONLY (pre-FDR).

        HONESTY (2026-07-02): NO caller currently applies the family BH-FDR budget
        to these reports — the tournament's stage-2 confirm
        (``EquityTournament._backtest_gate_confirms``) reads this flag directly, and
        ``backtest_gate.benjamini_hochberg`` has no production call site. Until that
        campaign-level correction is wired, a point-pass is an UNCORRECTED
        single-hypothesis result, not a family-corrected discovery.
        TODO(adr-021): wire ``benjamini_hochberg`` across the concurrent challenger
        family at the tournament promote step and gate on the corrected verdict.
        """
        return self.verdict.point_pass

    def to_dict(self) -> dict[str, Any]:
        return {
            "challenger_id": self.challenger_id,
            "incumbent_id": self.incumbent_id,
            "domain": self.domain,
            "n_folds": self.verdict.n_folds,
            "n_effective_folds": self.verdict.n_effective_folds,
            "mean_delta_skill": self.verdict.mean_delta_ic,
            "ci_low": self.verdict.ci_low,
            "p_value": self.verdict.p_value,
            "point_pass": self.verdict.point_pass,
            "reason": self.verdict.reason,
            "folds": [
                {"as_of": f.fold_as_of, "delta_skill": f.delta_skill, "n_obs": f.n_obs}
                for f in self.folds
            ],
        }


def _binary_folds(as_of_end: str, n_folds: int, step_days: int) -> list[str]:
    """Fold window-end dates, most-recent first, stepping back ``step_days``.

    Unlike the equities gate there is NO forward-realization offset: binary outcomes in
    a trailing window are already settled, so the latest fold ends at ``as_of_end``.
    """
    end = pd.Timestamp(as_of_end).normalize()
    return [(end - pd.Timedelta(days=step_days * i)).date().isoformat() for i in range(n_folds)]


def _parse_ts(value: Any) -> datetime | None:
    """Parse an outcome-row timestamp; naive values are assumed UTC."""
    if not value:
        return None
    try:
        ts = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return ts


def _latest_probs_by_model(
    rows: Iterable[dict[str, Any]],
    *,
    challenger_id: str,
    incumbent_id: str,
    domain: str,
    window_start: datetime,
    window_end: datetime,
) -> dict[str, dict[str, tuple[float, bool]]]:
    """Latest ``(prob, outcome)`` per settled contract, per model, inside the window.

    Duplicate ``(model_id, contract_id)`` rows collapse last-write-wins (rows are
    chronological appends — the same rule as ``scoreboard_pairs``). Rows with a
    missing/unparseable ``settled_at``, a non-numeric prob, or no outcome are skipped.
    """
    by_model: dict[str, dict[str, tuple[float, bool]]] = {
        challenger_id: {},
        incumbent_id: {},
    }
    for row in rows:
        if (row.get("domain") or "") != domain:
            continue
        m = row.get("model_id")
        if m not in by_model:
            continue
        settled_ts = _parse_ts(row.get("settled_at"))
        if settled_ts is None or not (window_start <= settled_ts <= window_end):
            continue
        cid = row.get("contract_id")
        prob = row.get("signal_predicted_prob")
        outcome = row.get("actual_outcome_yes")
        if not cid or isinstance(prob, bool) or not isinstance(prob, int | float):
            continue
        if outcome is None:
            continue
        by_model[str(m)][str(cid)] = (float(prob), bool(outcome))
    return by_model


def evaluate_binary_fold(
    challenger_id: str,
    incumbent_id: str,
    *,
    fold_as_of: str,
    domain: str = "crypto",
    window_days: int = DEFAULT_WINDOW_DAYS,
    outcomes_path: str = "data/validator_outcomes.jsonl",
    min_overlap_abs: int = MIN_OVERLAP_ABS,
    min_overlap_frac: float = MIN_OVERLAP_FRAC,
    _load_rows_fn: Any = None,
) -> BinaryFoldOutcome:
    """PAIRED challenger-vs-incumbent Brier-skill over one settled window.

    Loads BOTH models' settled outcome rows for the fold window, intersects on
    ``contract_id`` (contracts BOTH models scored), and computes each model's Brier
    over the INTERSECTION only — never each model's own universe (disjoint universes
    measure easiness, not skill). ``delta_skill = challenger_skill − incumbent_skill``
    with ``skill = 1 − brier``.

    Fail-closed (``delta_skill=None``, fold dropped — never scored as a tie) when:

    * any load/scoring error occurs;
    * ``challenger_id == incumbent_id`` (a self-comparison is Δ≡0 by construction);
    * the scored intersection is below BOTH panel-required floors:
      ``overlap < max(min_overlap_abs, min_overlap_frac * min(n_challenger_universe,
      n_incumbent_universe))``.

    ``_load_rows_fn`` is the injectable test seam: it receives
    ``(outcomes_path, domain, window_start, window_end)`` and returns candidate rows
    (default: the bounded :func:`~sibyl.trading.validator_outcome_ledger.load_outcomes`
    read — only in-window rows are materialized). The fold re-applies the
    domain/window/model filters itself, so a seam may return raw rows.
    """
    if challenger_id == incumbent_id:
        return BinaryFoldOutcome(
            fold_as_of, None, None, None, 0, note="self_comparison: challenger == incumbent"
        )
    try:
        as_of_ts = datetime.fromisoformat(fold_as_of)
        if as_of_ts.tzinfo is None:
            as_of_ts = as_of_ts.replace(tzinfo=UTC)
        window_start = as_of_ts - timedelta(days=window_days)

        if _load_rows_fn is None:
            from sibyl.trading.validator_outcome_ledger import load_outcomes

            rows: Iterable[dict[str, Any]] = load_outcomes(
                outcomes_path,
                domain=domain,
                settled_since=window_start,
                settled_until=as_of_ts,
            )
        else:
            rows = _load_rows_fn(outcomes_path, domain, window_start, as_of_ts)

        by_model = _latest_probs_by_model(
            rows,
            challenger_id=challenger_id,
            incumbent_id=incumbent_id,
            domain=domain,
            window_start=window_start,
            window_end=as_of_ts,
        )
    except Exception as exc:  # noqa: BLE001 — a fold that can't be scored is DROPPED
        logger.warning("binary gate fold %s for %s failed: %s", fold_as_of, challenger_id, exc)
        return BinaryFoldOutcome(fold_as_of, None, None, None, 0, note=f"fold_error: {exc}")

    chal_map = by_model[challenger_id]
    inc_map = by_model[incumbent_id]
    n_chal, n_inc = len(chal_map), len(inc_map)

    matched: list[tuple[float, float, float]] = []  # (chal_prob, inc_prob, y)
    n_outcome_disagreement = 0
    for cid in sorted(chal_map.keys() & inc_map.keys()):
        c_prob, c_outcome = chal_map[cid]
        i_prob, i_outcome = inc_map[cid]
        # Two rows disagreeing on how one contract settled cannot be paired honestly.
        if c_outcome != i_outcome:
            n_outcome_disagreement += 1
            continue
        matched.append((c_prob, i_prob, 1.0 if c_outcome else 0.0))

    overlap = len(matched)
    floor = max(float(min_overlap_abs), min_overlap_frac * min(n_chal, n_inc))
    if overlap < floor:
        note = (
            f"insufficient_overlap: {overlap} matched < floor {floor:.1f} "
            f"(= max({min_overlap_abs}, {min_overlap_frac} * min(n_chal={n_chal}, "
            f"n_inc={n_inc}))); outcome_disagreements={n_outcome_disagreement}"
        )
        logger.info("binary gate fold %s: %s", fold_as_of, note)
        return BinaryFoldOutcome(fold_as_of, None, None, None, overlap, note=note)

    c_sse = sum((c - y) ** 2 for c, _i, y in matched)
    i_sse = sum((i - y) ** 2 for _c, i, y in matched)
    c_skill = 1.0 - c_sse / overlap
    i_skill = 1.0 - i_sse / overlap
    note = (
        f"paired: overlap={overlap} n_chal={n_chal} n_inc={n_inc} "
        f"outcome_disagreements={n_outcome_disagreement}"
    )
    return BinaryFoldOutcome(fold_as_of, c_skill, i_skill, c_skill - i_skill, overlap, note=note)


def evaluate_binary_challenger_gate(
    challenger_id: str,
    incumbent_id: str,
    *,
    as_of_end: str,
    domain: str = "crypto",
    window_days: int = DEFAULT_WINDOW_DAYS,
    n_folds: int = DEFAULT_N_FOLDS,
    step_days: int = DEFAULT_STEP_DAYS,
    margin: float = DEFAULT_IC_DELTA_MARGIN,
    min_folds: int = DEFAULT_MIN_FOLDS,
    outcomes_path: str = "data/validator_outcomes.jsonl",
    min_overlap_abs: int = MIN_OVERLAP_ABS,
    min_overlap_frac: float = MIN_OVERLAP_FRAC,
    _fold_fn: Any = None,
) -> BinaryChallengerGateReport:
    """Run the challenger over overlapping settled windows → Δ-skill series → verdict.

    Each fold is a PAIRED comparison over the contracts BOTH models scored (see
    :func:`evaluate_binary_fold`); thin-overlap folds fail closed to ``None`` and are
    dropped from the Δ series, so ``min_folds`` guards the number of *trustworthy*
    paired folds. The verdict's ``promote_to_shadow`` is the POINT-pass only (see the
    property's honesty note about the unwired family BH-FDR budget). ``_fold_fn`` is
    an injectable test seam.
    """
    fold_fn = _fold_fn or evaluate_binary_fold
    folds = _binary_folds(as_of_end, n_folds, step_days)
    outcomes: list[BinaryFoldOutcome] = [
        fold_fn(
            challenger_id,
            incumbent_id,
            fold_as_of=f,
            domain=domain,
            window_days=window_days,
            outcomes_path=outcomes_path,
            min_overlap_abs=min_overlap_abs,
            min_overlap_frac=min_overlap_frac,
        )
        for f in folds
    ]
    verdict = evaluate_delta_ic(
        [o.delta_skill for o in outcomes],
        step_days=step_days,
        horizon_days=window_days,  # overlapping windows share settled outcomes → de-inflate
        margin=margin,
        min_folds=min_folds,
    )
    logger.info(
        "binary gate: %s vs %s (%s) folds=%d valid=%d mean_Δskill=%s ci_low=%s pass=%s",
        challenger_id,
        incumbent_id,
        domain,
        len(outcomes),
        verdict.n_folds,
        f"{verdict.mean_delta_ic:.4f}" if verdict.mean_delta_ic is not None else "None",
        f"{verdict.ci_low:.4f}" if verdict.ci_low is not None else "None",
        verdict.point_pass,
    )
    return BinaryChallengerGateReport(challenger_id, incumbent_id, domain, outcomes, verdict)
