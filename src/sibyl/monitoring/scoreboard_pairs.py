"""Paired challenger-vs-incumbent read-path over ``model_performance_series``.

ADR-021 Phase-2 PR-B — the foundation the Phase-2 promotion gate (PR-C) consumes.

THE PROBLEM WITH THE MARGINAL SERIES
------------------------------------
``model_performance_series`` is a per-(model, version) MARGINAL quality series:
each row is one model's metric over one window, with its own bootstrap CI. A gate
that promotes "challenger CI clears incumbent CI" off those marginal rows is
**gameable**: the two models may have been scored on DIFFERENT events. A challenger
that happened to shadow a calmer window (fewer hard names, lower-vol crypto hour)
posts a better marginal number with no real edge. Comparing marginal CIs of two
models scored on disjoint event sets is not a comparison — it is two unrelated
measurements.

THE FIX — PAIR ON IDENTICAL UNITS
---------------------------------
The gate needs a PAIRED comparison: the per-unit DELTA (challenger − incumbent) over
the EXACT SAME units, with a CI bootstrapped by resampling the MATCHED UNITS (not
the model names). On identical units the shared-window luck cancels, so a positive,
CI-clear mean delta is real relative edge.

This module is the read-path that produces that paired view. The matching key is
PER-DOMAIN (the panel's Phase-2 kickoff marching order):

* **equities (implemented here):** the unit is a weekly REBALANCE. Two models are
  paired at a rebalance only when they scored it on the IDENTICAL UNIVERSE —
  enforced by ``universe_hash`` equality (migration 042). A rebalance where the
  universe_hash differs, or is NULL on either side, is DROPPED and counted: the
  upstream festina/tournament path does NOT guarantee same-universe scoring, so the
  comparability must be enforced HERE, at read time. The incumbent metric is read
  AT THE MATCHED rebalance (``window_anchor``) — never a trailing or cherry-picked
  incumbent window.

* **crypto (implemented — live-gate parity with the #1174 entry gate):** the unit
  is a settled CONTRACT both models scored, read from ``validator_outcomes.jsonl``
  — the SAME per-challenger live-settled evidence the crypto backtest ENTRY gate
  (:mod:`sibyl.research.binary_gate`) scores, so entry and live confirmation
  measure one quantity. The metric is the per-contract Brier (lower-is-better →
  delta = incumbent − challenger, identical in sign to the entry gate's
  Δ Brier-skill). Ledger rows carry ``model_id`` only (no version), so the pairing
  keys on model_id; the versions pass through as trial provenance. Two rows
  claiming DIFFERENT settled outcomes for one contract are non-comparable →
  dropped + counted (the crypto analog of the universe-mismatch drop).

* **binary sports / weather — DEFERRED to a follow-up.** Their natural unit is
  per-PREDICTION (``contract_id`` + ``settled_at`` for binary sports;
  ``scalar_bracket_event_id`` for weather), read from ``alpha_event_ledger`` rather
  than the rolled-up series. The abstraction (the same ``PairedComparison`` shape +
  a per-domain matcher) is defined here so they plug in cleanly, but the matchers
  raise ``NotImplementedError`` with a TODO — they are NOT built yet.

SIGN CONVENTION
---------------
``mean_delta`` is sign-normalized so **positive always means the challenger is
better**. For a higher-is-better metric (rank IC) the delta is
``challenger − incumbent``; for a lower-is-better metric (Brier, RPS, log-loss) it
is ``incumbent − challenger``. The orientation is looked up per metric_kind, so the
gate (PR-C) reads one rule — "positive delta, CI above 0 ⇒ challenger wins" —
regardless of domain.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import numpy as np

from sibyl.monitoring.scoreboard import (
    _bracket_sort_key,
    _earlier,
    _scalar_event_id,
    _to_bool,
)
from sibyl.monitoring.scoreboard_metrics import (
    DEFAULT_BOOTSTRAP_N,
    DEFAULT_BOOTSTRAP_SEED,
    DEFAULT_CONFIDENCE,
    DEFAULT_MIN_N_FOR_CI,
    EQUITIES_COMPOSITE_METRIC_KIND,
    EQUITIES_GATE_HORIZON_BUCKET,
    bootstrap_mean_ci,
    circular_block_bootstrap_means,
    partition_sum_coherent,
    ranked_probability_score,
)

logger = logging.getLogger(__name__)

# Higher-is-better orientation per metric_kind. The DELTA is sign-normalized to this
# so a positive mean_delta always means "challenger better". LOWER-is-better metrics
# (Brier/RPS/log-loss) flip the subtraction (equities = rank-IC, crypto = Brier).
_HIGHER_IS_BETTER: dict[str, bool] = {
    "rank_ic": True,
    "ic": True,
    "hit_rate": True,
    "edge_vs_market": True,
    "brier": False,
    "rps": False,
    "log_loss": False,
    "calibration_mae": False,
    "daily_return": True,
}


def _higher_is_better(metric_kind: str) -> bool:
    return _HIGHER_IS_BETTER.get(metric_kind, True)


class _DbLike(Protocol):
    """The slice of ``SibylDatabase`` the paired read needs (lets tests inject a fake)."""

    def fetch_all_dicts(
        self, query: str, params: tuple[Any, ...] | None = ...
    ) -> list[dict[str, Any]]: ...


@dataclass(frozen=True)
class PairedComparisonConfig:
    """Named knobs for the paired bootstrap (ADR-021 Phase-2 PR-B).

    ``bootstrap_n`` / ``bootstrap_seed`` / ``confidence`` drive the resampling of the
    MATCHED UNITS (rebalance deltas) — the seed makes the delta CI reproducible so
    "the challenger's delta CI clears 0" is a decidable test, not a coin flip.
    ``max_ci_halfwidth`` (optional) flags ``low_sample`` when the delta CI is wide
    even at ``n_matched >= min_n`` (underpowered despite the count).
    ``block_len`` (Phase-5 W1-E): circular-block-bootstrap block length for
    autocorrelated per-DATE units; None → the matcher's ``default_block_len(n)``
    policy.
    """

    bootstrap_n: int = DEFAULT_BOOTSTRAP_N
    bootstrap_seed: int = DEFAULT_BOOTSTRAP_SEED
    confidence: float = DEFAULT_CONFIDENCE
    max_ci_halfwidth: float | None = None
    block_len: int | None = None


@dataclass(frozen=True)
class PairedComparison:
    """Result of a paired challenger-vs-incumbent comparison over identical units.

    ``mean_delta`` is sign-normalized: POSITIVE = challenger better (see module
    docstring). ``delta_ci_low/high`` bootstrap-resample the MATCHED UNITS (NOT the
    model names), so the CI reflects across-unit variability of the relative edge.
    ``sufficient`` is False when ``n_matched < min_n`` — a clearly-flagged
    INSUFFICIENT result the gate must refuse to act on (no decisive delta).
    """

    domain: str
    metric_kind: str
    higher_is_better: bool
    challenger_id: str
    challenger_version: int
    incumbent_id: str
    incumbent_version: int
    # The columns the units were matched on (the per-domain natural key).
    match_key: tuple[str, ...]
    n_matched: int
    # Rebalances dropped because universe_hash differed / was NULL on either side
    # (the same-universe ENFORCEMENT the gate relies on — surfaced, never silent).
    n_dropped_universe_mismatch: int
    mean_delta: float | None
    delta_ci_low: float | None
    delta_ci_high: float | None
    # True when underpowered: n_matched < min_n, OR the delta CI half-width exceeds
    # the configured ceiling. The gate down-weights / refuses a low_sample pair.
    low_sample: bool
    sufficient: bool
    min_n: int
    # Crypto only (ADR-021 #24): ledger rows excluded because they lack a numeric
    # ``yes_prob`` — pre-fix rows whose signal_predicted_prob is SIDE-RELATIVE and
    # therefore unscoreable against actual_outcome_yes. Counted, never guessed.
    n_legacy_rows_excluded: int = 0
    # Phase-5 W1-E (strategy matcher): one-sided p = fraction of bootstrap
    # mean-deltas <= 0 (small = the challenger's edge over the control is
    # unlikely to be resampling luck). None for the matchers that don't set it.
    p_value: float | None = None
    # The minimal dict the PR-C gate scores on (mirrors the fields above).
    verdict_inputs: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain": self.domain,
            "metric_kind": self.metric_kind,
            "higher_is_better": self.higher_is_better,
            "challenger_id": self.challenger_id,
            "challenger_version": self.challenger_version,
            "incumbent_id": self.incumbent_id,
            "incumbent_version": self.incumbent_version,
            "match_key": list(self.match_key),
            "n_matched": self.n_matched,
            "n_dropped_universe_mismatch": self.n_dropped_universe_mismatch,
            "n_legacy_rows_excluded": self.n_legacy_rows_excluded,
            "mean_delta": self.mean_delta,
            "delta_ci_low": self.delta_ci_low,
            "delta_ci_high": self.delta_ci_high,
            "p_value": self.p_value,
            "low_sample": self.low_sample,
            "sufficient": self.sufficient,
            "min_n": self.min_n,
            "verdict_inputs": dict(self.verdict_inputs),
        }


# Equities: the unit is a weekly rebalance, matched on (window_anchor,
# horizon_bucket, window_days). universe_hash is the comparability ENFORCEMENT
# (checked after the join so a mismatch can be COUNTED, not silently un-joined).
_EQUITIES_MATCH_KEY = ("window_anchor", "horizon_bucket", "window_days")

# metric_kind + horizon_bucket are bound as parameters (the EQUITIES_COMPOSITE_METRIC_KIND
# + EQUITIES_GATE_HORIZON_BUCKET constants) so the read can NEVER drift from the
# persist/prereg key — that drift is exactly how a challenger and the incumbent would
# silently fail to join. The horizon_bucket filter (#22) constrains the comparison to
# the PRODUCTION horizon; the 21d/63d proxy series (#1159) are diagnostic-only and must
# NOT be pooled into the gate's delta set (different forward horizons are different
# quantities).
_EQUITIES_ROWS_SELECT = (
    "SELECT window_anchor, horizon_bucket, window_days, universe_hash, rank_ic, "
    "n_observations, low_sample "
    "FROM model_performance_series "
    "WHERE model_id = %s AND model_version = %s AND domain = 'equities' "
    "AND metric_kind = %s AND horizon_bucket = %s AND rank_ic IS NOT NULL "
    "ORDER BY window_anchor"
)


def _rebalance_key(row: dict[str, Any]) -> tuple[Any, Any, Any]:
    """The rebalance identity a challenger and incumbent are paired on."""
    return (row.get("window_anchor"), row.get("horizon_bucket"), row.get("window_days"))


# Crypto: the unit is a settled contract both models scored in
# validator_outcomes.jsonl. The metric_kind matches the persist/prereg key the same
# way EQUITIES_COMPOSITE_METRIC_KIND does — the entry gate (binary_gate) scores
# 1 − brier, so the paired Brier delta (incumbent − challenger) is the SAME quantity
# with the same sign convention (positive = challenger better).
CRYPTO_METRIC_KIND = "brier"
_CRYPTO_MATCH_KEY = ("contract_id",)

# The verdict_inputs["reason"] a self-comparison reports (a challenger paired against
# itself is Δ≡0 by construction — a guaranteed, meaningless non-inferiority "pass").
SELF_COMPARISON_REASON = "self_comparison"

# #35 (2026-08-05): the self-comparison guard keys on the (model_id, model_version)
# TUPLE — but two DISTINCT identities can still emit numerically identical forecasts.
# The live case: with the v18 density OFF, crypto's bracket ladder is a pure
# lognormal(spot, vol, tte) with zero learned parameters, so production and shadow
# produce the same ladder, Δ≡0 at any n, and ``ci_low > -epsilon`` auto-passes
# non-inferiority on ANY gate consuming this verdict while the comparison stays
# vacuous. Identical numbers are not a COMPARISON — refuse (INSUFFICIENT), never PASS.
#
# SEMANTICS (deliberate, panel 2026-08-05): the check runs in the gate's own LOSS
# space (per-event RPS / per-contract Brier deltas), not forecast space. Loss deltas
# are non-injective — materially different forecasts CAN produce sub-epsilon loss
# deltas — and such a set is refused too, BY DESIGN: if the metric the gate acts on
# cannot tell the two identities apart, there is nothing for the gate to act on.
# This makes the threshold a minimum-effect floor as much as an identity test; the
# ``zero_fraction`` diagnostic in verdict_inputs separates the two cases (the #35
# vacuity signature is zero_fraction ≈ 1.0; a genuine-but-negligible edge is not).
NUMERICAL_IDENTITY_REASON = "numerically_identical"

# Genuine model differences move per-event RPS / per-contract Brier deltas at
# ≥1e-3; the observed vacuous residual (a per-artifact vol-fallback difference,
# visible only near the money) is ≤~2e-6. 1e-4 splits the two by an order of
# magnitude each way.
NUMERICAL_IDENTITY_EPSILON = 1e-4


def _numerically_identical(deltas: list[float], eps: float = NUMERICAL_IDENTITY_EPSILON) -> bool:
    """True when every matched delta is indistinguishable from zero."""
    return bool(deltas) and max(abs(d) for d in deltas) < eps


def _parse_row_ts(value: Any) -> datetime | None:
    """Parse an outcome-row timestamp field; naive values are assumed UTC."""
    if not value:
        return None
    try:
        ts = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return ts


def _insufficient(
    *,
    domain: str,
    metric_kind: str,
    higher_is_better: bool,
    challenger_id: str,
    challenger_version: int,
    incumbent_id: str,
    incumbent_version: int,
    match_key: tuple[str, ...],
    n_matched: int,
    n_dropped: int,
    min_n: int,
    mean_delta: float | None = None,
    delta_ci_low: float | None = None,
    delta_ci_high: float | None = None,
    reason: str = "insufficient_matched_units",
    n_legacy_excluded: int = 0,
) -> PairedComparison:
    """Build a clearly-flagged INSUFFICIENT result (no decisive delta).

    ``mean_delta`` may still be reported descriptively (so an operator sees which
    way the thin sample leaned), but ``sufficient=False`` + ``low_sample=True`` tell
    the gate to refuse to act. ``n_legacy_excluded`` (crypto) counts ledger rows
    excluded for lacking ``yes_prob`` — surfaced so an all-legacy window reads as
    "excluded N unreliable rows", never a bare n=0.
    """
    verdict_inputs = {
        "n_matched": n_matched,
        "n_dropped_universe_mismatch": n_dropped,
        "legacy_rows_excluded": n_legacy_excluded,
        "mean_delta": mean_delta,
        "delta_ci_low": delta_ci_low,
        "delta_ci_high": delta_ci_high,
        "low_sample": True,
        "sufficient": False,
        "min_n": min_n,
        "reason": reason,
    }
    return PairedComparison(
        domain=domain,
        metric_kind=metric_kind,
        higher_is_better=higher_is_better,
        challenger_id=challenger_id,
        challenger_version=challenger_version,
        incumbent_id=incumbent_id,
        incumbent_version=incumbent_version,
        match_key=match_key,
        n_matched=n_matched,
        n_dropped_universe_mismatch=n_dropped,
        mean_delta=mean_delta,
        delta_ci_low=delta_ci_low,
        delta_ci_high=delta_ci_high,
        low_sample=True,
        sufficient=False,
        min_n=min_n,
        n_legacy_rows_excluded=n_legacy_excluded,
        verdict_inputs=verdict_inputs,
    )


def _equities_paired_comparison(
    challenger_rows: Sequence[dict[str, Any]],
    incumbent_rows: Sequence[dict[str, Any]],
    *,
    challenger_id: str,
    challenger_version: int,
    incumbent_id: str,
    incumbent_version: int,
    min_n: int,
    config: PairedComparisonConfig,
) -> PairedComparison:
    """Pure equities paired comparison (DB-free; the read lives in the caller).

    Joins challenger ↔ incumbent rebalance rows on ``_EQUITIES_MATCH_KEY``, ENFORCES
    same-universe (``universe_hash`` must be equal AND non-NULL on both — else the
    rebalance is dropped + counted), takes the per-rebalance IC delta
    (challenger − incumbent, IC is higher-better), and bootstraps the mean delta CI
    over the MATCHED REBALANCES.
    """
    metric_kind = EQUITIES_COMPOSITE_METRIC_KIND
    higher_is_better = True

    # Index the incumbent rows by rebalance identity. The migration-041 natural key
    # guarantees at most one row per (window_anchor, horizon_bucket, window_days) per
    # model (regime_id is NULL), so this is a unique map — and reading the incumbent
    # AT the matched window_anchor is the FROZEN-incumbent guarantee (never a
    # trailing/cherry-picked incumbent window).
    incumbent_by_key: dict[tuple[Any, Any, Any], dict[str, Any]] = {}
    for r in incumbent_rows:
        incumbent_by_key[_rebalance_key(r)] = r

    deltas: list[float] = []
    n_dropped = 0
    for cr in challenger_rows:
        key = _rebalance_key(cr)
        ir = incumbent_by_key.get(key)
        if ir is None:
            continue  # incumbent did not score this rebalance — no pair, no drop count
        # SAME-UNIVERSE ENFORCEMENT: drop (and COUNT) any rebalance where the two
        # models scored different name sets, or either side has no universe_hash. A
        # NULL hash is non-comparable by construction (we cannot prove identity).
        ch = cr.get("universe_hash")
        ih = ir.get("universe_hash")
        if ch is None or ih is None or ch != ih:
            n_dropped += 1
            continue
        c_ic = cr.get("rank_ic")
        i_ic = ir.get("rank_ic")
        if c_ic is None or i_ic is None:
            continue
        # IC is higher-is-better → challenger − incumbent (positive = challenger up).
        deltas.append(float(c_ic) - float(i_ic))

    n_matched = len(deltas)
    if n_matched < min_n:
        mean_delta = float(np.mean(deltas)) if deltas else None
        logger.info(
            "paired_comparison equities INSUFFICIENT: challenger=%s v%s incumbent=%s v%s "
            "n_matched=%d (<%d) dropped_universe_mismatch=%d",
            challenger_id,
            challenger_version,
            incumbent_id,
            incumbent_version,
            n_matched,
            min_n,
            n_dropped,
        )
        return _insufficient(
            domain="equities",
            metric_kind=metric_kind,
            higher_is_better=higher_is_better,
            challenger_id=challenger_id,
            challenger_version=challenger_version,
            incumbent_id=incumbent_id,
            incumbent_version=incumbent_version,
            match_key=_EQUITIES_MATCH_KEY,
            n_matched=n_matched,
            n_dropped=n_dropped,
            min_n=min_n,
            mean_delta=mean_delta,
        )

    arr = np.asarray(deltas, dtype=float)
    mean_delta = float(np.mean(arr))
    # Bootstrap the mean delta by resampling the MATCHED REBALANCES (rebalances, NOT
    # names): across-rebalance variability is the honest uncertainty of the edge.
    ci_low, ci_high = bootstrap_mean_ci(
        arr,
        bootstrap_n=config.bootstrap_n,
        seed=config.bootstrap_seed,
        confidence=config.confidence,
    )
    low_sample = False
    if (
        config.max_ci_halfwidth is not None
        and ci_low is not None
        and ci_high is not None
        and (ci_high - ci_low) / 2.0 > config.max_ci_halfwidth
    ):
        low_sample = True

    verdict_inputs = {
        "n_matched": n_matched,
        "n_dropped_universe_mismatch": n_dropped,
        "mean_delta": mean_delta,
        "delta_ci_low": ci_low,
        "delta_ci_high": ci_high,
        "low_sample": low_sample,
        "sufficient": True,
        "min_n": min_n,
    }
    logger.info(
        "paired_comparison equities: challenger=%s v%s incumbent=%s v%s n_matched=%d "
        "dropped_universe_mismatch=%d mean_delta=%.5f ci=[%s, %s] low_sample=%s",
        challenger_id,
        challenger_version,
        incumbent_id,
        incumbent_version,
        n_matched,
        n_dropped,
        mean_delta,
        f"{ci_low:.5f}" if ci_low is not None else "n/a",
        f"{ci_high:.5f}" if ci_high is not None else "n/a",
        low_sample,
    )
    return PairedComparison(
        domain="equities",
        metric_kind=metric_kind,
        higher_is_better=higher_is_better,
        challenger_id=challenger_id,
        challenger_version=challenger_version,
        incumbent_id=incumbent_id,
        incumbent_version=incumbent_version,
        match_key=_EQUITIES_MATCH_KEY,
        n_matched=n_matched,
        n_dropped_universe_mismatch=n_dropped,
        mean_delta=mean_delta,
        delta_ci_low=ci_low,
        delta_ci_high=ci_high,
        low_sample=low_sample,
        sufficient=True,
        min_n=min_n,
        verdict_inputs=verdict_inputs,
    )


def _crypto_paired_comparison(
    outcome_rows: Sequence[dict[str, Any]],
    *,
    challenger_id: str,
    challenger_version: int,
    incumbent_id: str,
    incumbent_version: int,
    min_n: int,
    config: PairedComparisonConfig,
    since: datetime | None = None,
) -> PairedComparison:
    """Pure crypto paired comparison over validator-outcome rows (file read in caller).

    Pairs challenger ↔ incumbent per SETTLED ``contract_id`` both models scored,
    takes the per-contract Brier delta sign-normalized to positive-=-challenger-better
    (Brier is lower-better → delta = incumbent − challenger, exactly the entry gate's
    Δ Brier-skill), and bootstraps the mean delta CI over the MATCHED CONTRACTS.
    The scored probability is the row's ``yes_prob`` (the calibrated P(YES) —
    ADR-021 #24); rows lacking it are EXCLUDED and counted in
    ``n_legacy_rows_excluded`` (forward-only: pre-fix rows carry only the
    side-relative signal_predicted_prob, which is unscoreable against
    ``actual_outcome_yes``).

    ``since`` (the live-trial's frozen ``registered_at``) makes the comparison
    OUT-OF-SAMPLE: only rows whose ``decided_at`` AND ``settled_at`` are both
    ``>= since`` participate — post-registration PREDICTIONS, not just
    post-registration settles (panel rule), so stage 2 can never re-score the same
    pre-flip rows stage 1 already passed. Rows missing either timestamp cannot prove
    they are OOS and are EXCLUDED when the filter is active (fail-closed). The
    ``min_n`` floor applies to the count AFTER this filter.

    Ledger rows carry ``model_id`` only — the versions are trial provenance, never a
    filter. Duplicate ``(model_id, contract_id)`` rows collapse last-write-wins (rows
    are chronological appends, same rule as ``cohort_prediction_correlation``). Rows
    recording DIFFERENT settled outcomes for one contract are non-comparable →
    dropped + counted (the crypto analog of the universe-mismatch drop).
    """
    metric_kind = CRYPTO_METRIC_KIND
    higher_is_better = False

    # Latest (prob, outcome) per contract, per model. Only SETTLED rows with a
    # numeric YES-prob participate (bool excluded — int subclass coercion).
    # ADR-021 #24 fail-closed read: the scored probability is ``yes_prob`` (the
    # calibrated P(YES)), NEVER the legacy side-relative signal_predicted_prob.
    # Rows without a numeric yes_prob are EXCLUDED + COUNTED — their probability
    # convention cannot be proven, so guessing would fabricate a Brier delta.
    by_model: dict[str, dict[str, tuple[float, bool]]] = {
        challenger_id: {},
        incumbent_id: {},
    }
    n_legacy_excluded = 0
    for row in outcome_rows:
        if (row.get("domain") or "") != "crypto":
            continue
        m = row.get("model_id")
        if m not in by_model:
            continue
        if since is not None:
            decided_ts = _parse_row_ts(row.get("decided_at"))
            settled_ts = _parse_row_ts(row.get("settled_at"))
            # OOS window: BOTH the prediction and the settle must post-date the
            # trial registration; unprovable rows are excluded (fail-closed).
            if decided_ts is None or settled_ts is None:
                continue
            if decided_ts < since or settled_ts < since:
                continue
        cid = row.get("contract_id")
        outcome = row.get("actual_outcome_yes")
        if not cid or outcome is None:
            continue
        prob = row.get("yes_prob")
        if isinstance(prob, bool) or not isinstance(prob, int | float):
            n_legacy_excluded += 1
            continue
        by_model[str(m)][str(cid)] = (float(prob), bool(outcome))

    deltas: list[float] = []
    n_dropped = 0
    chal_map = by_model[challenger_id]
    inc_map = by_model[incumbent_id]
    for cid in sorted(chal_map.keys() & inc_map.keys()):
        c_prob, c_outcome = chal_map[cid]
        i_prob, i_outcome = inc_map[cid]
        # SAME-OUTCOME ENFORCEMENT: two rows disagreeing on how one contract
        # settled cannot be paired honestly — drop + COUNT, never silently pick.
        if c_outcome != i_outcome:
            n_dropped += 1
            continue
        y = 1.0 if c_outcome else 0.0
        # Brier is lower-is-better → incumbent − challenger (positive = challenger up).
        deltas.append((i_prob - y) ** 2 - (c_prob - y) ** 2)

    n_matched = len(deltas)
    if n_matched < min_n:
        mean_delta = float(np.mean(deltas)) if deltas else None
        logger.info(
            "paired_comparison crypto INSUFFICIENT: challenger=%s v%s incumbent=%s v%s "
            "n_matched=%d (<%d) dropped_outcome_mismatch=%d legacy_rows_excluded=%d",
            challenger_id,
            challenger_version,
            incumbent_id,
            incumbent_version,
            n_matched,
            min_n,
            n_dropped,
            n_legacy_excluded,
        )
        return _insufficient(
            domain="crypto",
            metric_kind=metric_kind,
            higher_is_better=higher_is_better,
            challenger_id=challenger_id,
            challenger_version=challenger_version,
            incumbent_id=incumbent_id,
            incumbent_version=incumbent_version,
            match_key=_CRYPTO_MATCH_KEY,
            n_matched=n_matched,
            n_dropped=n_dropped,
            min_n=min_n,
            mean_delta=mean_delta,
            n_legacy_excluded=n_legacy_excluded,
        )

    arr = np.asarray(deltas, dtype=float)
    mean_delta = float(np.mean(arr))
    # Bootstrap the mean delta by resampling the MATCHED CONTRACTS: across-contract
    # variability is the honest uncertainty of the relative edge.
    ci_low, ci_high = bootstrap_mean_ci(
        arr,
        bootstrap_n=config.bootstrap_n,
        seed=config.bootstrap_seed,
        confidence=config.confidence,
    )
    low_sample = False
    if (
        config.max_ci_halfwidth is not None
        and ci_low is not None
        and ci_high is not None
        and (ci_high - ci_low) / 2.0 > config.max_ci_halfwidth
    ):
        low_sample = True

    verdict_inputs = {
        "n_matched": n_matched,
        "n_dropped_universe_mismatch": n_dropped,
        "legacy_rows_excluded": n_legacy_excluded,
        "mean_delta": mean_delta,
        "delta_ci_low": ci_low,
        "delta_ci_high": ci_high,
        "low_sample": low_sample,
        "sufficient": True,
        "min_n": min_n,
    }
    logger.info(
        "paired_comparison crypto: challenger=%s v%s incumbent=%s v%s n_matched=%d "
        "dropped_outcome_mismatch=%d legacy_rows_excluded=%d mean_delta=%.5f "
        "ci=[%s, %s] low_sample=%s",
        challenger_id,
        challenger_version,
        incumbent_id,
        incumbent_version,
        n_matched,
        n_dropped,
        n_legacy_excluded,
        mean_delta,
        f"{ci_low:.5f}" if ci_low is not None else "n/a",
        f"{ci_high:.5f}" if ci_high is not None else "n/a",
        low_sample,
    )
    return PairedComparison(
        domain="crypto",
        metric_kind=metric_kind,
        higher_is_better=higher_is_better,
        challenger_id=challenger_id,
        challenger_version=challenger_version,
        incumbent_id=incumbent_id,
        incumbent_version=incumbent_version,
        match_key=_CRYPTO_MATCH_KEY,
        n_matched=n_matched,
        n_dropped_universe_mismatch=n_dropped,
        mean_delta=mean_delta,
        delta_ci_low=ci_low,
        delta_ci_high=ci_high,
        low_sample=low_sample,
        sufficient=True,
        min_n=min_n,
        n_legacy_rows_excluded=n_legacy_excluded,
        verdict_inputs=verdict_inputs,
    )


# Ledger-backed crypto pairing (Phase 1 shadow-forecaster, #1198 Task 5). The unit
# is a settled SCALAR-BRACKET EVENT (event_ticker) both identities scored
# COMPLETELY — the same partition ``compute_scalar_bracket_scoreboard`` scores,
# but here read per-(model_id, model_version) IDENTITY pair rather than rolled up
# into one series. The metric is event-level RPS (lower-is-better), matching the
# scoreboard's authoritative crypto metric (never per-bracket Brier — that would
# be denser-ladder biased across a scalar partition).
CRYPTO_LEDGER_METRIC_KIND = "rps"
_CRYPTO_LEDGER_MATCH_KEY = ("scalar_bracket_event_id",)

# Mirrors ``scoreboard._SCALAR_LEDGER_SELECT``'s shape (same columns, same
# "fetch the WHOLE partition, not just the settled subset" discipline — a
# partition with 2-of-N brackets resolved would otherwise look complete and
# score PREMATURELY), but bounds the read by a TIME window (``window_days``)
# instead of an event-count LIMIT: this reader compares two identities over a
# calendar window, not one identity's N-most-recent-events backfill.
_CRYPTO_LEDGER_PAIR_SELECT = (
    "SELECT predicted_prob, outcome, contract_id, floor_strike, cap_strike, "
    "strike_type, predicted_at, settled_at, horizon_bucket, market_price_cents, "
    "event_ticker AS scalar_bracket_event_id "
    "FROM alpha_event_ledger "
    "WHERE model_id = %s AND model_version = %s AND domain = 'crypto' "
    "AND COALESCE(is_backtest, FALSE) = FALSE "
    "AND event_ticker IN ("
    "  SELECT event_ticker FROM alpha_event_ledger "
    "  WHERE model_id = %s AND model_version = %s AND domain = 'crypto' "
    "  AND settled_at IS NOT NULL AND COALESCE(is_backtest, FALSE) = FALSE "
    "  AND settled_at >= %s AND event_ticker IS NOT NULL "
    "  GROUP BY event_ticker"
    ") "
    "ORDER BY settled_at NULLS LAST"
)

# The OOS predicate spliced in when ``since`` is given (Task 1, #1198
# gate-wiring). The two query levels take DIFFERENT predicates on purpose:
#
# * OUTER WHERE gets ``predicted_at >= since`` ONLY. The outer fetch MUST
#   return the WHOLE partition, INCLUDING still-open brackets
#   (``settled_at IS NULL``) — that is exactly how
#   ``_crypto_ledger_scoreable_events``'s completeness gate detects an
#   INCOMPLETE partition (an open bracket has ``outcome IS NULL`` →
#   ``any(o is None)`` → the event is skipped, never scored). Adding
#   ``settled_at >= since`` here would drop those NULL-settled rows
#   (``NULL >= since`` is unknown → excluded), so a 3-bracket event with 1
#   open bracket would return only its 2 settled brackets, look complete, and
#   be scored PREMATURELY on incomplete evidence — on the mandatory promotion
#   gate. ``predicted_at`` is the correct outer bound: brackets of one event
#   are forecast at one tick, so ``predicted_at >= since`` includes/excludes
#   whole partitions per identity (an event straddling registration collapses
#   to <2 brackets and is rejected, never mis-scored).
# * SUBQUERY WHERE gets BOTH ``predicted_at >= since AND settled_at >= since``.
#   The subquery already filters ``settled_at IS NOT NULL``, so both bounds are
#   safe there, and together they enforce that the SETTLED bracket doing the
#   event_ticker whitelisting was itself forecast AND settled post-registration.
_CRYPTO_LEDGER_OUTER_SINCE_PREDICATE = "AND predicted_at >= %s "
_CRYPTO_LEDGER_SUBQUERY_SINCE_PREDICATE = "AND predicted_at >= %s AND settled_at >= %s "


def _crypto_ledger_pair_sql(since: datetime | None) -> str:
    """Ledger pair-fetch SQL, with the ``since`` OOS predicate spliced into
    the two query levels (asymmetrically — see the predicate constants above).

    ``since is None`` returns the literal ``_CRYPTO_LEDGER_PAIR_SELECT``
    module constant, unchanged — so the no-``since`` path is byte-identical
    to the pre-filter implementation (regression-locked by
    ``test_since_none_reproduces_todays_behavior``).
    """
    if since is None:
        return _CRYPTO_LEDGER_PAIR_SELECT
    return (
        "SELECT predicted_prob, outcome, contract_id, floor_strike, cap_strike, "
        "strike_type, predicted_at, settled_at, horizon_bucket, market_price_cents, "
        "event_ticker AS scalar_bracket_event_id "
        "FROM alpha_event_ledger "
        "WHERE model_id = %s AND model_version = %s AND domain = 'crypto' "
        "AND COALESCE(is_backtest, FALSE) = FALSE "
        f"{_CRYPTO_LEDGER_OUTER_SINCE_PREDICATE}"
        "AND event_ticker IN ("
        "  SELECT event_ticker FROM alpha_event_ledger "
        "  WHERE model_id = %s AND model_version = %s AND domain = 'crypto' "
        "  AND settled_at IS NOT NULL AND COALESCE(is_backtest, FALSE) = FALSE "
        "  AND settled_at >= %s AND event_ticker IS NOT NULL "
        f"{_CRYPTO_LEDGER_SUBQUERY_SINCE_PREDICATE}"
        "  GROUP BY event_ticker"
        ") "
        "ORDER BY settled_at NULLS LAST"
    )


def _crypto_ledger_scoreable_events(
    rows: Sequence[dict[str, Any]],
) -> dict[str, tuple[float, frozenset[str]]]:
    """Group ONE identity's ledger rows into scalar-bracket events and score the
    event-level RPS for every COMPLETE partition.

    Mirrors ``compute_scalar_bracket_scoreboard``'s pipeline exactly (imported
    helpers, not re-derived): group by event id, dedup to the decision-time
    snapshot (earliest ``predicted_at`` per bracket), gate on completeness (M>=2
    brackets, every bracket settled, EXACTLY ONE settled YES, every bracket
    carries a ``predicted_prob``), order ascending by price, score RPS.

    Returns ``{event_id: (rps, bracket_contract_ids)}`` for events that pass the
    gate. The bracket-set frozenset is the COMPOSITION the RPS was scored over —
    the caller enforces cross-identity composition IDENTITY on it (the crypto
    analog of the equities ``universe_hash`` check): the shadow forecaster fails
    soft PER CONTRACT, so one identity can record M−1 brackets of an event while
    the other records M, BOTH independently passing this completeness gate — and
    RPS over different M (or different brackets) is not comparable. An
    incomplete or degenerate event is simply absent from the result — the caller
    diffs this identity's keys against the OTHER identity's to count
    challenger-only / incumbent-only (unpaired) events; nothing is silently
    fabricated.
    """
    events: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        eid = _scalar_event_id(r)
        if eid is None:
            continue
        events.setdefault(eid, []).append(r)

    scored: dict[str, tuple[float, frozenset[str]]] = {}
    for eid, erows in events.items():
        by_bracket: dict[str, dict[str, Any]] = {}
        for r in erows:
            cid = str(r.get("contract_id") or "")
            if not cid:
                continue
            cur = by_bracket.get(cid)
            if cur is None or _earlier(r.get("predicted_at"), cur.get("predicted_at")):
                by_bracket[cid] = r
        brows = list(by_bracket.values())

        outcomes = [_to_bool(b.get("outcome")) for b in brows]
        n_yes = sum(1 for o in outcomes if o)
        if len(brows) < 2 or any(o is None for o in outcomes) or n_yes != 1:
            continue
        if any(b.get("predicted_prob") is None for b in brows):
            continue

        brows.sort(key=_bracket_sort_key)
        probs = np.asarray([float(b["predicted_prob"]) for b in brows], dtype=float)
        # Partition-sum firewall (P0b) — sibling to the ``n_yes != 1`` gate above,
        # applied here TOO so the gate's data path matches the rolled-up scoreboard.
        # An un-normalized partition (Σp≉1) is simply absent from this identity's
        # scored set, so the caller's intersection-pairing naturally UNPAIRS the
        # event (it can never be scored for one identity but not the other) — the
        # firewall preserves the paired symmetry for free rather than half-scoring.
        if not partition_sum_coherent(probs):
            continue
        realized_idx = next(i for i, b in enumerate(brows) if _to_bool(b.get("outcome")))
        rps = ranked_probability_score(probs, realized_idx)
        if rps is None:
            continue
        scored[eid] = (rps, frozenset(by_bracket.keys()))
    return scored


def crypto_paired_comparison_ledger(
    db: _DbLike,
    *,
    challenger: tuple[str, int],
    incumbent: tuple[str, int],
    window_days: int,
    since: datetime | None = None,
    min_n: int = DEFAULT_MIN_N_FOR_CI,
    config: PairedComparisonConfig | None = None,
) -> PairedComparison | None:
    """Ledger-backed crypto paired comparison, keyed ``(model_id, model_version)``.

    THE FIX this closes: ``paired_comparison(domain="crypto")`` (above) pairs on
    ``validator_outcomes.jsonl`` keyed ``model_id`` ALONE — two versions of one
    model_id can never be told apart, which is fine for the JSONL's
    single-challenger-at-a-time trial flow but wrong for the Phase-1 shadow
    forecaster: production and ``shadow_production`` frequently share a
    ``model_id`` lineage across versions. This reader pairs on the FULL
    ``(model_id, model_version)`` tuple straight from ``alpha_event_ledger``,
    which is exactly what the in-process shadow forecaster populates with
    PERFECT same-tick pairing (both identities score the identical context).

    THE UNIT is a settled scalar-bracket EVENT (``event_ticker``) — NOT a
    bracket row and NOT a rolled-up series point. An event pairs only when BOTH
    identities scored a COMPLETE partition for it (``_crypto_ledger_scoreable_events``,
    the same completeness gate ``compute_scalar_bracket_scoreboard`` uses) AND
    over the IDENTICAL bracket set — the composition check is the crypto-ledger
    analog of the equities ``universe_hash`` enforcement: the shadow forecaster
    fails soft per contract, so the two identities can each pass the
    completeness gate over DIFFERENT bracket subsets of one event, and RPS over
    different partitions is not comparable. Events either identity scored
    incompletely, that only one identity has any row for, or whose bracket
    composition differs between the two identities, are UNPAIRED — excluded
    from the RPS and COUNTED (``n_dropped_universe_mismatch`` carries the
    total; the challenger-only / incumbent-only / composition-mismatch split is
    in ``verdict_inputs`` since this module's shared result shape has no
    dedicated slots for the split).

    ``since`` (the live-trial's frozen ``registered_at``, Task 1 of #1198's
    gate-wiring) makes the comparison OUT-OF-SAMPLE. The two query levels take
    ASYMMETRIC bounds (this is load-bearing — see the predicate-constant
    comment above ``_crypto_ledger_pair_sql``):

    * the OUTER fetch adds ``predicted_at >= since`` ONLY, so it still returns
      still-open brackets (``settled_at IS NULL``) — the completeness gate
      NEEDS them to reject an incomplete partition rather than score its
      settled subset prematurely;
    * the event-ticker SUBQUERY adds BOTH ``predicted_at >= since AND
      settled_at >= since`` (safe there — the subquery already filters
      ``settled_at IS NOT NULL``), so the settled bracket that whitelists an
      event is itself post-registration on both legs.

    ``predicted_at`` is the PRIMARY bound: an incumbent forecast MADE before
    trial registration must never count even if it happens to SETTLE after
    (without it, day-one could pair stale pre-registration incumbent forecasts
    against post-registration shadow rows and pass on pre-trial evidence).
    Because a partition's brackets are all forecast at one tick, the outer
    ``predicted_at`` bound includes/excludes WHOLE partitions per identity — an
    event straddling registration collapses to <2 brackets and is rejected,
    never mis-scored. ``window_days`` stays an independent, additional bound --
    both apply simultaneously when both are present. ``since=None`` (the
    default) reproduces the pre-filter behavior exactly -- identical SQL text,
    identical 5-positional-param binding.

    The metric is event-level RPS (lower-is-better → delta = incumbent −
    challenger, positive = challenger better, the same sign convention as every
    other comparison in this module). ``mean_delta`` and the bootstrap CI are
    computed over the MATCHED EVENTS (never bracket rows — they are not
    independent within a partition).

    SELF-COMPARISON GUARD: identical ``(model_id, model_version)`` — the FULL
    tuple, not model_id alone — refuses with the INSUFFICIENT shape
    (``reason=SELF_COMPARISON_REASON``). Distinct versions of the same model_id
    are DISTINCT identities here (unlike the JSONL path above): that
    discrimination is the entire point of this reader.

    EMPTY WINDOW (zero ledger rows for BOTH identities over ``window_days``) →
    returns ``None`` — a missing comparison, never a fabricated one. Once either
    identity has SOME data but the paired/matched set is thin, the function
    still returns the normal INSUFFICIENT ``PairedComparison`` (matching the
    module's established "flag it, don't hide it" convention) rather than
    ``None``, so a caller can distinguish "nothing to look at" from "looked, and
    it's not enough yet".

    ``verdict_inputs["source"] = "alpha_ledger"`` marks the provenance (the
    JSONL-backed ``paired_comparison(domain="crypto")`` carries no such key) so
    a future gate wiring the two sources together can tell them apart.

    Wiring this into ``live_confirmation``'s mandatory gate is EXPLICITLY OUT OF
    SCOPE here — a deliberate follow-up PR (small, but a gate-source swap
    deserves its own review).
    """
    config = config or PairedComparisonConfig()
    challenger_id, challenger_version = challenger[0], int(challenger[1])
    incumbent_id, incumbent_version = incumbent[0], int(incumbent[1])

    if challenger_id == incumbent_id and challenger_version == incumbent_version:
        logger.warning(
            "crypto_paired_comparison_ledger SELF-COMPARISON refused: %s v%s vs itself",
            challenger_id,
            challenger_version,
        )
        refusal = _insufficient(
            domain="crypto",
            metric_kind=CRYPTO_LEDGER_METRIC_KIND,
            higher_is_better=False,
            challenger_id=challenger_id,
            challenger_version=challenger_version,
            incumbent_id=incumbent_id,
            incumbent_version=incumbent_version,
            match_key=_CRYPTO_LEDGER_MATCH_KEY,
            n_matched=0,
            n_dropped=0,
            min_n=min_n,
            reason=SELF_COMPARISON_REASON,
        )
        # Every result this reader emits carries the provenance stamp — a
        # consumer keying off ``source`` must classify refusals correctly too.
        refusal.verdict_inputs["source"] = "alpha_ledger"
        return refusal

    cutoff = datetime.now(UTC) - timedelta(days=window_days)
    sql = _crypto_ledger_pair_sql(since)
    if since is None:
        challenger_params: tuple[Any, ...] = (
            challenger_id,
            challenger_version,
            challenger_id,
            challenger_version,
            cutoff,
        )
        incumbent_params: tuple[Any, ...] = (
            incumbent_id,
            incumbent_version,
            incumbent_id,
            incumbent_version,
            cutoff,
        )
    else:
        # ``since`` bound 3x per call, in placeholder order (see
        # ``_crypto_ledger_pair_sql``): outer predicted_at, then subquery
        # predicted_at + subquery settled_at. The outer WHERE takes NO
        # settled_at bound (it must keep open brackets so the completeness gate
        # can reject an incomplete partition), so the full per-identity tuple is
        # (id, version, since_outer_pred, id, version, cutoff, since_sub_pred,
        # since_sub_settled).
        challenger_params = (
            challenger_id,
            challenger_version,
            since,
            challenger_id,
            challenger_version,
            cutoff,
            since,
            since,
        )
        incumbent_params = (
            incumbent_id,
            incumbent_version,
            since,
            incumbent_id,
            incumbent_version,
            cutoff,
            since,
            since,
        )
    challenger_rows = db.fetch_all_dicts(sql, challenger_params)
    incumbent_rows = db.fetch_all_dicts(sql, incumbent_params)

    if not challenger_rows and not incumbent_rows:
        logger.info(
            "crypto_paired_comparison_ledger: empty window — 0 ledger rows for both "
            "%s v%s and %s v%s over the last %d days; no comparison to make",
            challenger_id,
            challenger_version,
            incumbent_id,
            incumbent_version,
            window_days,
        )
        return None

    chal_events = _crypto_ledger_scoreable_events(challenger_rows)
    inc_events = _crypto_ledger_scoreable_events(incumbent_rows)

    # BRACKET-COMPOSITION ENFORCEMENT (the crypto-ledger analog of the equities
    # ``universe_hash`` check): an event pairs ONLY when both identities scored
    # the IDENTICAL bracket set. The shadow forecaster fails soft PER CONTRACT,
    # so one identity can record M−1 brackets while the other records M — each
    # side still passes the completeness gate on its own (one YES, no NULLs
    # among ITS recorded brackets), but RPS over different partition sizes (or
    # different brackets) is not the same quantity. Drop + COUNT, never compare.
    n_composition_mismatch = 0
    paired_ids: list[str] = []
    for eid in sorted(chal_events.keys() & inc_events.keys()):
        if chal_events[eid][1] != inc_events[eid][1]:
            n_composition_mismatch += 1
            continue
        paired_ids.append(eid)
    n_challenger_only = len(chal_events.keys() - inc_events.keys())
    n_incumbent_only = len(inc_events.keys() - chal_events.keys())
    # ``n_dropped_universe_mismatch`` (the shared result shape's generic
    # non-comparable-units counter) aggregates THREE drop reasons on this path:
    # challenger-only events, incumbent-only events, and both-sided events whose
    # bracket COMPOSITION differed. The per-reason split is in verdict_inputs.
    n_unpaired = n_challenger_only + n_incumbent_only + n_composition_mismatch

    # RPS is lower-is-better → incumbent − challenger (positive = challenger up),
    # the same orientation as every other delta in this module.
    deltas = [inc_events[eid][0] - chal_events[eid][0] for eid in paired_ids]

    n_matched = len(deltas)
    if n_matched < min_n:
        mean_delta = float(np.mean(deltas)) if deltas else None
        logger.info(
            "crypto_paired_comparison_ledger INSUFFICIENT: challenger=%s v%s "
            "incumbent=%s v%s n_matched=%d (<%d) challenger_only=%d incumbent_only=%d "
            "composition_mismatch=%d",
            challenger_id,
            challenger_version,
            incumbent_id,
            incumbent_version,
            n_matched,
            min_n,
            n_challenger_only,
            n_incumbent_only,
            n_composition_mismatch,
        )
        result = _insufficient(
            domain="crypto",
            metric_kind=CRYPTO_LEDGER_METRIC_KIND,
            higher_is_better=False,
            challenger_id=challenger_id,
            challenger_version=challenger_version,
            incumbent_id=incumbent_id,
            incumbent_version=incumbent_version,
            match_key=_CRYPTO_LEDGER_MATCH_KEY,
            n_matched=n_matched,
            n_dropped=n_unpaired,
            min_n=min_n,
            mean_delta=mean_delta,
        )
        result.verdict_inputs["n_challenger_only_events"] = n_challenger_only
        result.verdict_inputs["n_incumbent_only_events"] = n_incumbent_only
        result.verdict_inputs["n_bracket_composition_mismatch"] = n_composition_mismatch
        result.verdict_inputs["source"] = "alpha_ledger"
        return result

    max_abs_delta = max(abs(d) for d in deltas)
    if _numerically_identical(deltas):
        # #35: two labels, one forecast. A Δ≡0 set at ANY n would auto-pass
        # non-inferiority (ci_low > -epsilon is true for a [0,0] CI) — the
        # verbatim failure SELF_COMPARISON_REASON exists to prevent, reached
        # via numerics instead of labels. Refuse; the honest verdict is that
        # nothing was compared. zero_fraction ≈ 1.0 = the #35 vacuity
        # signature; lower = a genuine-but-unmeasurable edge (also refused).
        logger.warning(
            "crypto_paired_comparison_ledger NUMERICALLY IDENTICAL refused: %s v%s vs "
            "%s v%s — max|Δrps|=%.3g over %d matched events (< %g)",
            challenger_id,
            challenger_version,
            incumbent_id,
            incumbent_version,
            max_abs_delta,
            n_matched,
            NUMERICAL_IDENTITY_EPSILON,
        )
        result = _insufficient(
            domain="crypto",
            metric_kind=CRYPTO_LEDGER_METRIC_KIND,
            higher_is_better=False,
            challenger_id=challenger_id,
            challenger_version=challenger_version,
            incumbent_id=incumbent_id,
            incumbent_version=incumbent_version,
            match_key=_CRYPTO_LEDGER_MATCH_KEY,
            n_matched=n_matched,
            n_dropped=n_unpaired,
            min_n=min_n,
            mean_delta=float(np.mean(deltas)),
            reason=NUMERICAL_IDENTITY_REASON,
        )
        result.verdict_inputs["max_abs_delta"] = max_abs_delta
        result.verdict_inputs["zero_fraction"] = sum(1 for x in deltas if x == 0.0) / len(deltas)
        result.verdict_inputs["source"] = "alpha_ledger"
        return result
    if max_abs_delta < 10 * NUMERICAL_IDENTITY_EPSILON:
        # Drift observability (panel 2026-08-05): the vacuous residual is bounded
        # by TODAY'S vol-fallback gap — a future pair drifting toward the
        # threshold must be visible before it crosses back into auto-pass.
        logger.warning(
            "crypto_paired_comparison_ledger near identity threshold: max|Δrps|=%.3g "
            "(< 10x %g) over %d events — verify the identities genuinely differ",
            max_abs_delta,
            NUMERICAL_IDENTITY_EPSILON,
            n_matched,
        )

    arr = np.asarray(deltas, dtype=float)
    mean_delta = float(np.mean(arr))
    # Bootstrap the mean delta by resampling the MATCHED EVENTS: across-event
    # variability is the honest uncertainty of the relative edge.
    ci_low, ci_high = bootstrap_mean_ci(
        arr,
        bootstrap_n=config.bootstrap_n,
        seed=config.bootstrap_seed,
        confidence=config.confidence,
    )
    low_sample = False
    if (
        config.max_ci_halfwidth is not None
        and ci_low is not None
        and ci_high is not None
        and (ci_high - ci_low) / 2.0 > config.max_ci_halfwidth
    ):
        low_sample = True

    verdict_inputs = {
        "n_matched": n_matched,
        "n_dropped_universe_mismatch": n_unpaired,
        "n_challenger_only_events": n_challenger_only,
        "n_incumbent_only_events": n_incumbent_only,
        "n_bracket_composition_mismatch": n_composition_mismatch,
        "mean_delta": mean_delta,
        "delta_ci_low": ci_low,
        "delta_ci_high": ci_high,
        "low_sample": low_sample,
        "sufficient": True,
        "min_n": min_n,
        "source": "alpha_ledger",
    }
    logger.info(
        "crypto_paired_comparison_ledger: challenger=%s v%s incumbent=%s v%s n_matched=%d "
        "challenger_only=%d incumbent_only=%d composition_mismatch=%d mean_delta=%.5f "
        "ci=[%s, %s] low_sample=%s",
        challenger_id,
        challenger_version,
        incumbent_id,
        incumbent_version,
        n_matched,
        n_challenger_only,
        n_incumbent_only,
        n_composition_mismatch,
        mean_delta,
        f"{ci_low:.5f}" if ci_low is not None else "n/a",
        f"{ci_high:.5f}" if ci_high is not None else "n/a",
        low_sample,
    )
    return PairedComparison(
        domain="crypto",
        metric_kind=CRYPTO_LEDGER_METRIC_KIND,
        higher_is_better=False,
        challenger_id=challenger_id,
        challenger_version=challenger_version,
        incumbent_id=incumbent_id,
        incumbent_version=incumbent_version,
        match_key=_CRYPTO_LEDGER_MATCH_KEY,
        n_matched=n_matched,
        n_dropped_universe_mismatch=n_unpaired,
        mean_delta=mean_delta,
        delta_ci_low=ci_low,
        delta_ci_high=ci_high,
        low_sample=low_sample,
        sufficient=True,
        min_n=min_n,
        verdict_inputs=verdict_inputs,
    )


# ---------------------------------------------------------------------------
# WS1 PR-3 — binary domains (mlb/nfl/nhl/economics): per-contract Brier pairing
# from alpha_event_ledger, keyed on the FULL (model_id, model_version) tuple.
# ---------------------------------------------------------------------------

BINARY_LEDGER_METRIC_KIND = "brier"
_BINARY_LEDGER_MATCH_KEY = ("contract_id",)
BINARY_LEDGER_DOMAINS = frozenset({"mlb", "nfl", "nhl", "economics"})


def _binary_ledger_rows_sql(since: datetime | None, *, incumbent: bool) -> str:
    """Per-identity settled-row fetch for the binary ledger comparator.

    ``predicted_at`` is the PRIMARY OOS bound (same argument as the crypto
    matcher: a forecast MADE before trial registration must never count even
    if it settles after); ``settled_at >= since`` rides along so the settle is
    post-registration too. Quarantined rows (lookahead-contamination class,
    migration 052) are excluded with the canonical predicate.

    The INCUMBENT side additionally excludes ``record_only`` rows (panel GLM
    M1): a model promoted to production WITHOUT a version bump keeps its old
    cohort-mirror rows under the same (model_id, model_version) — without this
    filter, first-by-predicted_at would shadow its production records with its
    own challenger-era mirrors. The CHALLENGER side stays unfiltered (mirror
    rows are record_only by construction; a future in-process shadow path
    would be too).
    """
    where_since = "AND predicted_at >= %s AND settled_at >= %s " if since is not None else ""
    where_incumbent = "AND NOT COALESCE(record_only, FALSE) " if incumbent else ""
    return (
        "SELECT contract_id, event_ticker, predicted_prob, outcome, predicted_at, settled_at "
        "FROM alpha_event_ledger "
        "WHERE model_id = %s AND model_version = %s AND domain = %s "
        "AND NOT is_backtest "
        "AND NOT COALESCE(quarantined, FALSE) "
        f"{where_incumbent}"
        "AND outcome IS NOT NULL AND settled_at IS NOT NULL "
        "AND predicted_prob IS NOT NULL "
        f"{where_since}"
        "ORDER BY predicted_at ASC, contract_id ASC"
    )


def _date_cluster_bootstrap_mean_ci(
    deltas: list[float],
    cluster_keys: list[Any],
    *,
    bootstrap_n: int,
    seed: int,
    confidence: float,
) -> tuple[float | None, float | None]:
    """Cluster bootstrap of the mean delta, resampling DATE clusters.

    Same-day games are cross-sectionally correlated (weather, slates,
    league-wide effects) — an iid bootstrap over per-game deltas understates
    the CI and manufactures false significance (panel consensus, WS1 PR-3).
    Resampling whole settle-date clusters with replacement keeps within-day
    correlation intact. Degenerates gracefully: with one cluster per unit it
    IS the iid bootstrap; with a single cluster no CI is computable → (None,
    None) (the caller's low_sample/insufficient handling takes over).
    """
    if len(deltas) < 2:
        return None, None
    clusters: dict[Any, list[float]] = {}
    for key, delta in zip(cluster_keys, deltas, strict=True):
        clusters.setdefault(key, []).append(delta)
    groups = list(clusters.values())
    if len(groups) < 2:
        return None, None
    rng = np.random.default_rng(seed)
    n_groups = len(groups)
    means: list[float] = []
    for _ in range(bootstrap_n):
        picks = rng.integers(0, n_groups, size=n_groups)
        sample: list[float] = []
        for gi in picks:
            sample.extend(groups[int(gi)])
        means.append(float(np.mean(sample)))
    lo = (1.0 - confidence) / 2.0 * 100.0
    hi = 100.0 - lo
    return float(np.percentile(means, lo)), float(np.percentile(means, hi))


def _binary_ledger_contracts(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """{contract_id -> first-recorded row} for one identity.

    These domains are record-once at the ledger (natural-key ON CONFLICT), so
    duplicates should not exist — the first-by-predicted_at keep is defensive,
    matching the pre-game-guard semantics (the FIRST genuine forecast is the
    scored one, never a later revision).
    """
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        cid = r.get("contract_id")
        if not cid or cid in out:
            continue
        out[str(cid)] = r
    return out


def binary_paired_comparison_ledger(
    db: _DbLike,
    *,
    domain: str,
    challenger: tuple[str, int],
    incumbent: tuple[str, int],
    since: datetime | None = None,
    min_n: int = DEFAULT_MIN_N_FOR_CI,
    config: PairedComparisonConfig | None = None,
) -> PairedComparison | None:
    """Ledger-backed BINARY paired comparison (mlb/nfl/nhl/economics).

    THE UNIT is a settled binary CONTRACT both identities predicted PRE-GATE in
    ``alpha_event_ledger`` (match_key = ``contract_id``): unlike crypto there is
    no same-tick requirement — the game/release outcome is fixed, so any
    pre-game (game-start-guarded at record time, #1337-45) forecast pair on the
    same contract is a fair comparison. Brier is lower-is-better → delta =
    incumbent − challenger (positive = challenger better, the module's sign
    convention).

    EVENT DEDUP (the correlated-bet trap, .claude/rules/kalshi-betting.md):
    Kalshi binaries list each contest as TWO contracts, and although the
    scanner-level dedup means normally only one side flows, a pair set with
    both sides of one game would double-count the SAME outcome and narrow the
    bootstrap CI dishonestly. After pairing, at most ONE contract per
    ``event_ticker`` is kept (min contract_id, deterministic); the rest are
    counted in ``verdict_inputs["n_event_dedup_dropped"]``.

    OUTCOME INTEGRITY: a paired contract whose two rows disagree on ``outcome``
    is a data-integrity failure — dropped and counted
    (``n_outcome_mismatch``), never scored.

    INFORMATION-SET FAIRNESS (the lookahead predicate): the INCUMBENT's rows
    are game-start-guarded at record time (#1337-45), but challenger writers
    (cohort daemons) have no resolver-backed guard — so a pair is admissible
    ONLY when ``challenger.predicted_at <= incumbent.predicted_at``: the
    challenger provably forecast on an equal-or-earlier information set than a
    known-pre-game moment. Conservative (a legitimate challenger row between
    the incumbent's forecast and game start is dropped — unprovable without a
    resolver), counted in ``verdict_inputs["n_lookahead_risk_dropped"]``,
    never guessed.

    SELF-COMPARISON GUARD on the FULL (model_id, model_version) tuple —
    distinct versions of one lineage are distinct identities here (the whole
    point of ledger pairing).

    EMPTY (zero rows for BOTH identities) → ``None`` — a missing comparison,
    never a fabricated one. Thin-but-present → the normal INSUFFICIENT
    ``PairedComparison`` (flag it, don't hide it).

    ``verdict_inputs["source"] = "alpha_ledger"`` marks provenance, matching
    the crypto ledger comparator.
    """
    config = config or PairedComparisonConfig()
    d = (domain or "").lower()
    if d not in BINARY_LEDGER_DOMAINS:
        raise ValueError(f"binary_paired_comparison_ledger: unsupported domain {domain!r}")
    challenger_id, challenger_version = challenger[0], int(challenger[1])
    incumbent_id, incumbent_version = incumbent[0], int(incumbent[1])

    if challenger_id == incumbent_id and challenger_version == incumbent_version:
        logger.warning(
            "binary_paired_comparison_ledger SELF-COMPARISON refused: %s v%s vs itself (%s)",
            challenger_id,
            challenger_version,
            d,
        )
        return _insufficient(
            domain=d,
            metric_kind=BINARY_LEDGER_METRIC_KIND,
            higher_is_better=False,
            challenger_id=challenger_id,
            challenger_version=challenger_version,
            incumbent_id=incumbent_id,
            incumbent_version=incumbent_version,
            match_key=_BINARY_LEDGER_MATCH_KEY,
            n_matched=0,
            n_dropped=0,
            min_n=min_n,
            reason=SELF_COMPARISON_REASON,
        )

    since_ts: datetime | None = None
    if since is not None:
        since_ts = since if isinstance(since, datetime) else _parse_row_ts(since)
        if since_ts is None:
            # OOS bound requested but unparseable — reading the whole ledger
            # would readmit pre-registration rows; fail closed.
            logger.warning(
                "binary_paired_comparison_ledger %s: unparseable since=%r — failing "
                "closed to INSUFFICIENT (refusing to widen the OOS window)",
                d,
                since,
            )
            return _insufficient(
                domain=d,
                metric_kind=BINARY_LEDGER_METRIC_KIND,
                higher_is_better=False,
                challenger_id=challenger_id,
                challenger_version=challenger_version,
                incumbent_id=incumbent_id,
                incumbent_version=incumbent_version,
                match_key=_BINARY_LEDGER_MATCH_KEY,
                n_matched=0,
                n_dropped=0,
                min_n=min_n,
                reason="invalid_since_timestamp",
            )
        if since_ts.tzinfo is None:
            since_ts = since_ts.replace(tzinfo=UTC)

    def _params(model_id: str, version: int) -> tuple[Any, ...]:
        base: tuple[Any, ...] = (model_id, version, d)
        return base + ((since_ts, since_ts) if since_ts is not None else ())

    chal_rows = db.fetch_all_dicts(
        _binary_ledger_rows_sql(since_ts, incumbent=False),
        _params(challenger_id, challenger_version),
    )
    inc_rows = db.fetch_all_dicts(
        _binary_ledger_rows_sql(since_ts, incumbent=True),
        _params(incumbent_id, incumbent_version),
    )
    if not chal_rows and not inc_rows:
        # Nothing to look at (vs "looked, not enough") — a missing comparison.
        return None

    chal_by_cid = _binary_ledger_contracts(chal_rows)
    inc_by_cid = _binary_ledger_contracts(inc_rows)
    shared = sorted(set(chal_by_cid) & set(inc_by_cid))
    n_challenger_only = len(set(chal_by_cid) - set(inc_by_cid))
    n_incumbent_only = len(set(inc_by_cid) - set(chal_by_cid))

    # Outcome-integrity + information-set fairness + event dedup.
    n_outcome_mismatch = 0
    n_lookahead_risk_dropped = 0
    by_event: dict[str, str] = {}
    n_event_dedup_dropped = 0
    paired_cids: list[str] = []
    for cid in shared:
        c, i = chal_by_cid[cid], inc_by_cid[cid]
        if bool(c.get("outcome")) != bool(i.get("outcome")):
            n_outcome_mismatch += 1
            continue
        # Fairness predicate: challenger must have forecast no later than the
        # (game-start-guarded) incumbent row. Unparseable timestamps on either
        # side → inadmissible (fail-closed), counted with the lookahead drops.
        c_at = _parse_row_ts(c.get("predicted_at"))
        i_at = _parse_row_ts(i.get("predicted_at"))
        if c_at is None or i_at is None or c_at > i_at:
            n_lookahead_risk_dropped += 1
            continue
        event = str(c.get("event_ticker") or cid)
        if event in by_event:
            n_event_dedup_dropped += 1
            continue
        by_event[event] = cid
        paired_cids.append(cid)

    n_unpaired = (
        n_challenger_only + n_incumbent_only + n_outcome_mismatch + n_lookahead_risk_dropped
    )

    def _brier(row: dict[str, Any]) -> float:
        p = float(row["predicted_prob"])
        y = 1.0 if bool(row["outcome"]) else 0.0
        return (p - y) ** 2

    deltas = [_brier(inc_by_cid[cid]) - _brier(chal_by_cid[cid]) for cid in paired_cids]
    # Settle-DATE cluster keys for the correlated-games bootstrap (falls back
    # to the contract itself when the timestamp is unparseable — that pair
    # then forms its own singleton cluster, the conservative direction).
    cluster_keys: list[Any] = []
    for cid in paired_cids:
        ts = _parse_row_ts(inc_by_cid[cid].get("settled_at"))
        cluster_keys.append(ts.date() if ts is not None else cid)

    n_matched = len(deltas)
    if n_matched < min_n:
        mean_delta = float(np.mean(deltas)) if deltas else None
        logger.info(
            "binary_paired_comparison_ledger %s INSUFFICIENT: challenger=%s v%s "
            "incumbent=%s v%s n_matched=%d (<%d) challenger_only=%d incumbent_only=%d "
            "outcome_mismatch=%d event_dedup=%d",
            d,
            challenger_id,
            challenger_version,
            incumbent_id,
            incumbent_version,
            n_matched,
            min_n,
            n_challenger_only,
            n_incumbent_only,
            n_outcome_mismatch,
            n_event_dedup_dropped,
        )
        result = _insufficient(
            domain=d,
            metric_kind=BINARY_LEDGER_METRIC_KIND,
            higher_is_better=False,
            challenger_id=challenger_id,
            challenger_version=challenger_version,
            incumbent_id=incumbent_id,
            incumbent_version=incumbent_version,
            match_key=_BINARY_LEDGER_MATCH_KEY,
            n_matched=n_matched,
            n_dropped=n_unpaired,
            min_n=min_n,
            mean_delta=mean_delta,
        )
        result.verdict_inputs["n_challenger_only_contracts"] = n_challenger_only
        result.verdict_inputs["n_incumbent_only_contracts"] = n_incumbent_only
        result.verdict_inputs["n_outcome_mismatch"] = n_outcome_mismatch
        result.verdict_inputs["n_lookahead_risk_dropped"] = n_lookahead_risk_dropped
        result.verdict_inputs["n_event_dedup_dropped"] = n_event_dedup_dropped
        result.verdict_inputs["source"] = "alpha_ledger"
        return result

    max_abs_delta = max(abs(x) for x in deltas)
    if _numerically_identical(deltas):
        # #35's guard, binary flavor: sports/equities paths are believed
        # genuinely model-driven, so this should never fire — but "believed"
        # is exactly what the crypto ladder was, and a Δ≡0 set here would
        # auto-pass the same non-inferiority check. Refuse, and the doctor
        # parity probe will say WHY. See the loss-space SEMANTICS note on
        # NUMERICAL_IDENTITY_REASON.
        logger.warning(
            "binary_paired_comparison_ledger %s NUMERICALLY IDENTICAL refused: %s v%s "
            "vs %s v%s — max|Δbrier|=%.3g over %d matched contracts (< %g)",
            d,
            challenger_id,
            challenger_version,
            incumbent_id,
            incumbent_version,
            max_abs_delta,
            n_matched,
            NUMERICAL_IDENTITY_EPSILON,
        )
        result = _insufficient(
            domain=d,
            metric_kind=BINARY_LEDGER_METRIC_KIND,
            higher_is_better=False,
            challenger_id=challenger_id,
            challenger_version=challenger_version,
            incumbent_id=incumbent_id,
            incumbent_version=incumbent_version,
            match_key=_BINARY_LEDGER_MATCH_KEY,
            n_matched=n_matched,
            n_dropped=n_unpaired,
            min_n=min_n,
            mean_delta=float(np.mean(deltas)),
            reason=NUMERICAL_IDENTITY_REASON,
        )
        result.verdict_inputs["max_abs_delta"] = max_abs_delta
        result.verdict_inputs["zero_fraction"] = sum(1 for x in deltas if x == 0.0) / len(deltas)
        result.verdict_inputs["source"] = "alpha_ledger"
        return result
    if max_abs_delta < 10 * NUMERICAL_IDENTITY_EPSILON:
        logger.warning(
            "binary_paired_comparison_ledger %s near identity threshold: max|Δbrier|=%.3g "
            "(< 10x %g) over %d contracts — verify the identities genuinely differ",
            d,
            max_abs_delta,
            NUMERICAL_IDENTITY_EPSILON,
            n_matched,
        )

    arr = np.asarray(deltas, dtype=float)
    mean_delta = float(np.mean(arr))
    # DATE-CLUSTER bootstrap (never iid): same-day games are correlated.
    ci_low, ci_high = _date_cluster_bootstrap_mean_ci(
        deltas,
        cluster_keys,
        bootstrap_n=config.bootstrap_n,
        seed=config.bootstrap_seed,
        confidence=config.confidence,
    )
    low_sample = False
    if ci_low is None or ci_high is None:
        # A single date cluster: no honest CI is computable — underpowered.
        low_sample = True
    elif config.max_ci_halfwidth is not None and (ci_high - ci_low) / 2.0 > config.max_ci_halfwidth:
        low_sample = True

    n_clusters = len(set(cluster_keys))
    verdict_inputs = {
        "n_matched": n_matched,
        "n_dropped_universe_mismatch": n_unpaired,
        "n_challenger_only_contracts": n_challenger_only,
        "n_incumbent_only_contracts": n_incumbent_only,
        "n_outcome_mismatch": n_outcome_mismatch,
        "n_lookahead_risk_dropped": n_lookahead_risk_dropped,
        "n_event_dedup_dropped": n_event_dedup_dropped,
        "n_date_clusters": n_clusters,
        "bootstrap": "date_cluster",
        "source": "alpha_ledger",
    }
    logger.info(
        "binary_paired_comparison_ledger %s: challenger=%s v%s incumbent=%s v%s "
        "n_matched=%d challenger_only=%d incumbent_only=%d outcome_mismatch=%d "
        "event_dedup=%d mean_delta=%.5f ci=[%s, %s] low_sample=%s",
        d,
        challenger_id,
        challenger_version,
        incumbent_id,
        incumbent_version,
        n_matched,
        n_challenger_only,
        n_incumbent_only,
        n_outcome_mismatch,
        n_event_dedup_dropped,
        mean_delta,
        f"{ci_low:.5f}" if ci_low is not None else "n/a",
        f"{ci_high:.5f}" if ci_high is not None else "n/a",
        low_sample,
    )
    return PairedComparison(
        domain=d,
        metric_kind=BINARY_LEDGER_METRIC_KIND,
        higher_is_better=False,
        challenger_id=challenger_id,
        challenger_version=challenger_version,
        incumbent_id=incumbent_id,
        incumbent_version=incumbent_version,
        match_key=_BINARY_LEDGER_MATCH_KEY,
        n_matched=n_matched,
        n_dropped_universe_mismatch=n_unpaired,
        mean_delta=mean_delta,
        delta_ci_low=ci_low,
        delta_ci_high=ci_high,
        low_sample=low_sample,
        sufficient=True,
        min_n=min_n,
        verdict_inputs=verdict_inputs,
    )


def paired_comparison(
    db: _DbLike,
    *,
    domain: str,
    challenger_id: str,
    challenger_version: int,
    incumbent_id: str,
    incumbent_version: int,
    min_n: int = DEFAULT_MIN_N_FOR_CI,
    config: PairedComparisonConfig | None = None,
    outcomes_path: str | None = None,
    since: str | datetime | None = None,
) -> PairedComparison:
    """Paired challenger-vs-incumbent comparison on IDENTICAL units (per domain).

    Reads ``model_performance_series`` for both models, matches them on the
    per-domain natural key, takes the sign-normalized per-unit delta (positive =
    challenger better), and bootstraps the mean-delta CI over the MATCHED UNITS.

    SELF-COMPARISON GUARD (enforced HERE, in the shared utility): a challenger
    compared against itself pairs every unit against an identical prediction —
    Δ≡0 by construction, which would sail through a non-inferiority bar as a
    guaranteed, meaningless pass. Identical ``(model_id, model_version)`` — or, for
    crypto, identical ``model_id`` alone, because the ledger pairing keys on
    ``model_id`` only — returns the INSUFFICIENT shape
    (``reason=SELF_COMPARISON_REASON``), never a computed result.

    ``EQUITIES``: the unit is a weekly rebalance, matched on
    ``(window_anchor, horizon_bucket, window_days)`` with ``universe_hash`` equality
    ENFORCED (mismatched / NULL-on-either-side rebalances dropped + counted in
    ``n_dropped_universe_mismatch``). ``n_matched < min_n`` → a clearly-flagged
    INSUFFICIENT result (``sufficient=False``).

    ``CRYPTO``: the unit is a settled contract both models scored in
    ``validator_outcomes.jsonl`` (``outcomes_path`` overrides the ledger default —
    the ``db`` handle is unused on this branch); the metric is the per-contract
    Brier delta (lower-better → incumbent − challenger). Outcome-disagreeing pairs
    are dropped + counted in the same ``n_dropped_universe_mismatch`` field.
    ``since`` (crypto-only for now — the live gate passes the trial's frozen
    ``registered_at``) restricts the pairing to OUT-OF-SAMPLE rows whose
    ``decided_at`` AND ``settled_at`` both post-date it, and bounds the ledger read
    to that window (the full ~10^5-row file is never materialized). An unparseable
    ``since`` fails closed to INSUFFICIENT (never silently widens the window).

    ``binary`` sports / ``weather`` are DEFERRED: per-prediction pairing off
    ``alpha_event_ledger`` (match_key = contract_id+settled_at for binary sports,
    scalar_bracket_event_id for weather). The abstraction is in place; the matchers
    raise ``NotImplementedError``.

    The INCUMBENT identity is supplied by the CALLER (the PR-C gate resolves it —
    typically the FROZEN pre-registered incumbent); this function is identity-
    agnostic and never picks the incumbent itself.
    """
    config = config or PairedComparisonConfig()
    d = (domain or "").lower()

    if d == "equities":
        if challenger_id == incumbent_id and int(challenger_version) == int(incumbent_version):
            logger.warning(
                "paired_comparison equities SELF-COMPARISON refused: %s v%s vs itself",
                challenger_id,
                challenger_version,
            )
            return _insufficient(
                domain=d,
                metric_kind=EQUITIES_COMPOSITE_METRIC_KIND,
                higher_is_better=True,
                challenger_id=challenger_id,
                challenger_version=int(challenger_version),
                incumbent_id=incumbent_id,
                incumbent_version=int(incumbent_version),
                match_key=_EQUITIES_MATCH_KEY,
                n_matched=0,
                n_dropped=0,
                min_n=min_n,
                reason=SELF_COMPARISON_REASON,
            )
        challenger_rows = db.fetch_all_dicts(
            _EQUITIES_ROWS_SELECT,
            (
                challenger_id,
                int(challenger_version),
                EQUITIES_COMPOSITE_METRIC_KIND,
                EQUITIES_GATE_HORIZON_BUCKET,
            ),
        )
        incumbent_rows = db.fetch_all_dicts(
            _EQUITIES_ROWS_SELECT,
            (
                incumbent_id,
                int(incumbent_version),
                EQUITIES_COMPOSITE_METRIC_KIND,
                EQUITIES_GATE_HORIZON_BUCKET,
            ),
        )
        # Panel review (#22): the gate horizon is a constant. If the production backtest
        # horizon ever drifts from EQUITIES_GATE_HORIZON_BUCKET, BOTH reads return zero
        # rows and the gate fails-closed to INSUFFICIENT FOREVER — fail-safe but silent,
        # a debugging goose-chase. Make the drift LOUD: zero rows for an incumbent that
        # should have a soaked series almost certainly means the horizon constant is
        # stale, not that the model never scored.
        if not incumbent_rows and not challenger_rows:
            logger.warning(
                "equities paired comparison: ZERO rows at horizon_bucket=%r for both "
                "challenger %s v%s and incumbent %s v%s — the production backtest horizon "
                "may have drifted from EQUITIES_GATE_HORIZON_BUCKET (update the constant). "
                "Gate will report INSUFFICIENT.",
                EQUITIES_GATE_HORIZON_BUCKET,
                challenger_id,
                challenger_version,
                incumbent_id,
                incumbent_version,
            )
        return _equities_paired_comparison(
            challenger_rows,
            incumbent_rows,
            challenger_id=challenger_id,
            challenger_version=int(challenger_version),
            incumbent_id=incumbent_id,
            incumbent_version=int(incumbent_version),
            min_n=min_n,
            config=config,
        )

    if d == "crypto":
        # Ledger pairing keys on model_id only (no version), so identical model_id
        # is ALWAYS a self-comparison here regardless of version provenance.
        if challenger_id == incumbent_id:
            logger.warning(
                "paired_comparison crypto SELF-COMPARISON refused: %s vs itself "
                "(ledger pairing keys on model_id only)",
                challenger_id,
            )
            return _insufficient(
                domain=d,
                metric_kind=CRYPTO_METRIC_KIND,
                higher_is_better=False,
                challenger_id=challenger_id,
                challenger_version=int(challenger_version),
                incumbent_id=incumbent_id,
                incumbent_version=int(incumbent_version),
                match_key=_CRYPTO_MATCH_KEY,
                n_matched=0,
                n_dropped=0,
                min_n=min_n,
                reason=SELF_COMPARISON_REASON,
            )

        since_ts: datetime | None = None
        if since is not None:
            since_ts = since if isinstance(since, datetime) else _parse_row_ts(since)
            if since_ts is None:
                # An OOS bound was REQUESTED but can't be parsed: silently reading
                # the whole ledger would readmit the pre-registration rows the
                # window exists to exclude — fail closed to INSUFFICIENT instead.
                logger.warning(
                    "paired_comparison crypto: unparseable since=%r — failing closed "
                    "to INSUFFICIENT (refusing to widen the OOS window)",
                    since,
                )
                return _insufficient(
                    domain=d,
                    metric_kind=CRYPTO_METRIC_KIND,
                    higher_is_better=False,
                    challenger_id=challenger_id,
                    challenger_version=int(challenger_version),
                    incumbent_id=incumbent_id,
                    incumbent_version=int(incumbent_version),
                    match_key=_CRYPTO_MATCH_KEY,
                    n_matched=0,
                    n_dropped=0,
                    min_n=min_n,
                    reason="invalid_since_timestamp",
                )
            if since_ts.tzinfo is None:
                since_ts = since_ts.replace(tzinfo=UTC)

        # The crypto ledger is the validator-outcomes JSONL, not the rolled-up
        # series (its model_performance_series RPS rows carry only the production
        # identity — no challenger rows to pair). Reuse the ledger's canonical
        # reader; never a second hand-rolled parser. The read is BOUNDED: with an
        # OOS window the ~10^5-row file is filtered during the parse (settled_at >=
        # since is a superset of the decided_at+settled_at rule enforced per-row in
        # _crypto_paired_comparison).
        from sibyl.trading.validator_outcome_ledger import (
            DEFAULT_OUTCOMES_PATH,
            load_outcomes,
        )

        rows = load_outcomes(
            outcomes_path or DEFAULT_OUTCOMES_PATH,
            domain="crypto",
            settled_since=since_ts,
        )
        return _crypto_paired_comparison(
            rows,
            challenger_id=challenger_id,
            challenger_version=int(challenger_version),
            incumbent_id=incumbent_id,
            incumbent_version=int(incumbent_version),
            min_n=min_n,
            config=config,
            since=since_ts,
        )

    if d in ("nfl", "mlb", "nhl", "economics", "weather_binary"):
        # IMPLEMENTED for mlb/nfl/nhl/economics as a LEDGER-source comparator —
        # ``binary_paired_comparison_ledger`` above (WS1 PR-3), which
        # live_confirmation calls DIRECTLY (mirroring the crypto ledger
        # comparator's wiring). This legacy dispatch intentionally still raises:
        # its callers pass no db-ledger context and the rolled-up brier series
        # row remains non-pairable per-event.
        raise NotImplementedError(
            f"paired_comparison for binary domain {domain!r}: use "
            "binary_paired_comparison_ledger (alpha_event_ledger pairing on "
            "contract_id) — wired via live_confirmation, not this dispatch."
        )

    if d == "weather":
        # DEFERRED (follow-up): per-event pairing from alpha_event_ledger on
        # match_key = scalar_bracket_event_id, RPS delta (lower-is-better → delta =
        # incumbent − challenger). Abstraction ready; matcher NOT built yet.
        raise NotImplementedError(
            f"paired_comparison for scalar-bracket domain {domain!r} is deferred to "
            "a follow-up (per-event ledger pairing on scalar_bracket_event_id)."
        )

    raise ValueError(f"paired_comparison: unknown domain {domain!r}")


# ---------------------------------------------------------------------------
# Phase-5 W1-E — continuous-PnL strategies: per-DATE paired daily returns
# vs the 1/N control (file-based; the returns JSONLs are the SoT here,
# not model_performance_series — marginal PSR rows are not pairable units).
# ---------------------------------------------------------------------------

STRATEGY_PAIRED_METRIC_KIND = "daily_return"
STRATEGY_CONTROL_ID = "control_1n"
_STRATEGY_MATCH_KEY = ("date",)


def default_block_len(n: int) -> int:
    """Panel-settled block-length policy: max(3, round(n ** (1/3)))."""
    return max(3, round(float(n ** (1.0 / 3.0))))


def _load_daily_returns(path: Path | str) -> dict[str, float]:
    """{date -> return} from a returns JSONL (r_strategies CONTRACT shape).

    Fail-soft {} on a missing/unreadable file; a corrupt line is skipped (the
    matcher then honestly reports fewer matched units, never a guessed one).
    """
    p = Path(path)
    if not p.exists():
        return {}
    out: dict[str, float] = {}
    try:
        lines = p.read_text().splitlines()
    except OSError:
        return {}
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
            val = float(r["return"])
        except (ValueError, KeyError, TypeError):
            continue
        # json.loads accepts a bare NaN/Infinity literal — a non-finite return
        # would poison mean_delta while the bootstrap silently drops it
        # (inconsistent stats) and break strict JSON consumers of the artifact.
        # Skip the pair; the matcher honestly reports fewer matched units.
        if not math.isfinite(val):
            continue
        out[str(r["date"])] = val
    return out


def strategy_paired_daily(
    *,
    challenger_returns_path: Path | str,
    control_returns_path: Path | str,
    challenger_id: str,
    control_id: str = STRATEGY_CONTROL_ID,
    domain: str = "options",
    min_n: int = DEFAULT_MIN_N_FOR_CI,
    config: PairedComparisonConfig | None = None,
) -> PairedComparison:
    """Per-DATE paired daily-return comparison: challenger sleeve vs the 1/N control.

    The unit is a shared DATE (both series emitted a return that day — a
    withheld day on either side drops the unit, never guesses it). Delta =
    challenger − control (higher-is-better). The mean-delta CI and the
    one-sided p-value (fraction of bootstrap mean-deltas <= 0) come from the
    SAME circular-block-bootstrap draws — daily returns are autocorrelated, so
    iid resampling would understate both. block_len: ``config.block_len`` when
    set, else ``default_block_len(n_matched)``.

    ``n_matched < min_n`` → ``sufficient=False`` + ``low_sample=True`` but the
    descriptive stats are still recorded (the artifact publishes them with
    ``published: false``). Self-comparison (challenger_id == control_id) is
    refused with the module's standard INSUFFICIENT shape. Observe-only:
    nothing reads this to gate or disable anything in wave 1.
    """
    config = config or PairedComparisonConfig()
    if challenger_id == control_id:
        logger.warning("strategy_paired_daily SELF-COMPARISON refused: %s vs itself", challenger_id)
        return _insufficient(
            domain=domain,
            metric_kind=STRATEGY_PAIRED_METRIC_KIND,
            higher_is_better=True,
            challenger_id=challenger_id,
            challenger_version=1,
            incumbent_id=control_id,
            incumbent_version=1,
            match_key=_STRATEGY_MATCH_KEY,
            n_matched=0,
            n_dropped=0,
            min_n=min_n,
            reason=SELF_COMPARISON_REASON,
        )
    chall = _load_daily_returns(challenger_returns_path)
    ctrl = _load_daily_returns(control_returns_path)
    shared = sorted(set(chall) & set(ctrl))
    deltas = np.asarray([chall[d] - ctrl[d] for d in shared], dtype=float)
    n_matched = int(deltas.size)
    if n_matched < 2:
        return _insufficient(
            domain=domain,
            metric_kind=STRATEGY_PAIRED_METRIC_KIND,
            higher_is_better=True,
            challenger_id=challenger_id,
            challenger_version=1,
            incumbent_id=control_id,
            incumbent_version=1,
            match_key=_STRATEGY_MATCH_KEY,
            n_matched=n_matched,
            n_dropped=0,
            min_n=min_n,
        )
    block_len = config.block_len if config.block_len is not None else default_block_len(n_matched)
    means = circular_block_bootstrap_means(
        deltas,
        block_len=block_len,
        bootstrap_n=config.bootstrap_n,
        seed=config.bootstrap_seed,
    )
    mean_delta = float(deltas.mean())
    # Variance of the paired-EXCESS series on shared dates — the single authoritative
    # source for the decision-look evaluability condition §4(ii) (nonzero variance),
    # computed on the SAME matched deltas as n_matched so the two can never drift.
    excess_variance = float(deltas.var())
    if means is None:
        ci_low: float | None = None
        ci_high: float | None = None
        p_value: float | None = None
        falsification_p: float | None = None
    else:
        alpha = 1 - config.confidence
        ci_low = float(np.percentile(means, 100 * alpha / 2))
        ci_high = float(np.percentile(means, 100 * (1 - alpha / 2)))
        # Both tails from the SAME bootstrap draws (§3 "unchanged machinery"):
        # p_value == validation_p (excess robustly POSITIVE → small); its mirror
        # falsification_p (excess robustly NEGATIVE → small) is exposed in
        # verdict_inputs for the decision-look falsification screen (prereg §3/§4).
        p_value = float((means <= 0.0).mean())
        falsification_p = float((means >= 0.0).mean())
    sufficient = n_matched >= min_n
    low_sample = not sufficient
    if (
        config.max_ci_halfwidth is not None
        and ci_low is not None
        and ci_high is not None
        and (ci_high - ci_low) / 2 > config.max_ci_halfwidth
    ):
        low_sample = True
    verdict_inputs = {
        "n_matched": n_matched,
        "mean_delta": mean_delta,
        "delta_ci_low": ci_low,
        "delta_ci_high": ci_high,
        "p_value": p_value,  # == validation_p (prereg §3)
        "falsification_p": falsification_p,  # mirror tail for the §4 falsification screen
        "excess_variance": excess_variance,  # §4(ii) evaluability, same-deltas as n_matched
        "block_len": block_len,
        "low_sample": low_sample,
        "sufficient": sufficient,
        "min_n": min_n,
    }
    return PairedComparison(
        domain=domain,
        metric_kind=STRATEGY_PAIRED_METRIC_KIND,
        higher_is_better=True,
        challenger_id=challenger_id,
        challenger_version=1,
        incumbent_id=control_id,
        incumbent_version=1,
        match_key=_STRATEGY_MATCH_KEY,
        n_matched=n_matched,
        n_dropped_universe_mismatch=0,
        mean_delta=mean_delta,
        delta_ci_low=ci_low,
        delta_ci_high=ci_high,
        low_sample=low_sample,
        sufficient=sufficient,
        min_n=min_n,
        p_value=p_value,
        verdict_inputs=verdict_inputs,
    )
