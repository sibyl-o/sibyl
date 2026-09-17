"""Autonomous promotion gate for SPORTS domains (mlb / nhl / nfl).

Implements the "Phase 2" gate that ``scripts/retrain_sports_weekly.sh`` scoped
but never built (see that script's header, lines 18-32). After a scheduled
retrain produces a fresh candidate model, compare it against the current
production model and promote the candidate to ``production`` iff it clears the
documented thresholds AND passes validation-integrity checks.

Why auto-promote to ``production`` is safe here
-----------------------------------------------
Sports domains are **paper-only** — they have no live-capital routing (unlike
equities via Public.com). ADR-005's PROMOTE asymmetry makes paper→shadow
autonomous and reserves operator sign-off for *live capital*. For a paper-only
domain, the ``production`` pointer merely selects which model the paper flywheel
loads, so a gated autonomous flip is the paper-autonomous step, not a
live-capital decision. It is also fully reversible (``registry.promote`` is a
status flip).

The gap this closes
-------------------
Three independent reasons a better sports model never reached production:

1. The trainer writes a *fixed* dir (``models/<domain>_v1``); production may be
   pinned to a different version (``mlb_v2``) → the retrain output is orphaned,
   or to the *same* version (``nhl_v1``) → the retrain blind-overwrites the
   production artifact with zero evaluation. ``retrain_sports_weekly.sh`` now
   writes a *versioned* candidate dir so each retrain is a fresh, gate-eligible
   model and production is never mutated except through this gate.
2. ``_auto_register_model`` preserves a stale ``deprecated`` status on
   re-register — sidestepped because versioned dirs always mint a new model_id
   (registered ``experimental``).
3. No gate existed — this module is it.

Fail-closed
-----------
Any missing/non-finite metric, a too-small validation set, a missing model
artifact, or any exception leaves production unchanged. A candidate is promoted
only on an unambiguous, finite, out-of-sample win.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from math import isfinite
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from sibyl.autopilot.serving_restart import restart_after_promotion

if TYPE_CHECKING:
    from sibyl.models.registry import ModelEntry, ModelRegistry

logger = structlog.get_logger(__name__)


# Documented thresholds (scripts/retrain_sports_weekly.sh, operator playbook):
#   "if newest experimental beats prod by >= +0.015 AUC, +0.01 acc".
DEFAULT_MIN_ACC_GAIN = 0.01
DEFAULT_MIN_AUC_GAIN = 0.015
# Brier is a calibration loss (lower is better). Don't promote a model that
# trades discrimination for materially worse calibration.
DEFAULT_MAX_BRIER_REGRESSION = 0.005
# A candidate whose validation set is tiny hasn't really been measured
# out-of-sample — its metrics can't be trusted to gate a production flip. This
# also doubles as the live-computability guard: a model whose features are
# all-NaN at score time cannot post real OOS metrics that beat production.
DEFAULT_MIN_VAL_SAMPLES = 100
# When there is no incumbent (bootstrap), refuse to enthrone a coin-flip model.
DEFAULT_MIN_BOOTSTRAP_AUC = 0.53
# ADR-025 §4 codification (2026-07-16): don't displace an incumbent whose live
# forward-gate window is still ACCRUING — a mid-window flip destroys the only
# live evidence the ADR-025 check can ever collect for that incumbent (the
# mlb_honest2_20260711 lesson: displaced after 1 day, leaving no valid window,
# which forced the look-1 market-baseline waiver). An incumbent with ZERO clean
# settled live games does NOT bind (off-season / pre-first-settle: there is no
# in-flight window to protect, and holding would wedge legitimate off-season
# promotions like NFL's pre-Sep-9 upgrade). Env override:
# SIBYL_SPORTS_MIN_INCUMBENT_LIVE_N (0 disables).
DEFAULT_MIN_INCUMBENT_LIVE_N = 50
_MIN_INCUMBENT_ENV = "SIBYL_SPORTS_MIN_INCUMBENT_LIVE_N"

# Metric key fallbacks (mirror models_cli.py's list rendering).
_ACC_KEYS = ("win_accuracy", "accuracy", "hit_rate")
_AUC_KEYS = ("win_auc", "auc", "roc_auc")
_BRIER_KEYS = ("win_brier", "brier", "brier_score")

# The date on which a domain's metrics stopped meaning what they used to.
#
# A floor is only sound across metrics computed on the SAME basis. ADR-025
# (`docs/adr/025-mlb-nhl-leakage-rebaseline.md`) deleted MLB's leaking cumulative
# extractors and NHL's PP/PK/plus-minus blocks on 2026-07-11 and force-promoted
# honest rebaselines, so every entry registered before that date carries
# leak-fitted numbers describing a basis that no longer exists:
#
#     sibyl_autopilot_mlb_1781403127  2026-06-14  auc 0.6309   leak era
#     mlb_v1                          2026-05-10  auc 0.5935   leak era
#     ── ADR-025 rebaseline ──────────────────────────────────────────────
#     mlb_20260712                    2026-07-12  auc 0.5606   honest
#
# Those rows are still registered as `deprecated` WITH their metrics, so an
# unguarded search for the best predecessor selects 0.6309 and gates MLB forever
# against a number that was never real. ADR-025 states the rule for its own
# invalid round-1 artifact — it "must never be cited as a bar" — but states it
# only in prose; this table is that sentence made enforceable, and it is the same
# hazard ADR-028 addressed for equities by retiring Rank IC 0.139.
#
# Absent from this map means unaffected: a domain that never rebaselined keeps
# its full history.
_METRICS_BASIS_EPOCH: dict[str, str] = {
    "mlb": "2026-07-11",
    "nhl": "2026-07-11",
}


@dataclass
class SportsPromotionDecision:
    """Outcome of a single sports promotion evaluation.

    Attributes:
        promote: True iff the candidate should become production.
        reason: Short audit-log-friendly explanation.
        deltas: candidate-minus-production per metric (acc/auc/brier), when
            both sides are available. Empty in the bootstrap / reject-early case.
        new_features: features the candidate carries that production lacks —
            surfaced for the audit log (e.g. a newly-fixed feature like
            ``home_starter_whiff_pct``). Advisory only; does not gate.
    """

    promote: bool
    reason: str
    deltas: dict[str, float] = field(default_factory=dict)
    new_features: list[str] = field(default_factory=list)
    serving_restart: dict[str, Any] | None = None


def _metric(metrics: dict[str, object] | None, *keys: str) -> float | None:
    """First finite float among ``keys`` in ``metrics``, else None."""
    if not metrics:
        return None
    for k in keys:
        v = metrics.get(k)
        if v is None:
            continue
        try:
            f = float(v)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if f != f or f in (float("inf"), float("-inf")):  # NaN / inf guard
            continue
        return f
    return None


def evaluate_sports_promotion(
    prod_metrics: dict[str, object] | None,
    cand_metrics: dict[str, object] | None,
    *,
    n_val_cand: int | None = None,
    min_acc_gain: float = DEFAULT_MIN_ACC_GAIN,
    min_auc_gain: float = DEFAULT_MIN_AUC_GAIN,
    max_brier_regression: float = DEFAULT_MAX_BRIER_REGRESSION,
    min_val_samples: int = DEFAULT_MIN_VAL_SAMPLES,
    min_bootstrap_auc: float = DEFAULT_MIN_BOOTSTRAP_AUC,
) -> SportsPromotionDecision:
    """Pure promotion decision for a sports candidate vs the incumbent.

    Args:
        prod_metrics: incumbent production model's metrics dict (None if there
            is no production model yet — the bootstrap case).
        cand_metrics: candidate model's metrics dict.
        n_val_cand: candidate's validation-set size (gates against a tiny,
            untrustworthy holdout). None skips the check.
        min_acc_gain / min_auc_gain: absolute gains the candidate must clear.
        max_brier_regression: how much *worse* (higher) the candidate's Brier
            may be before the promotion is refused.
        min_val_samples: minimum trustworthy validation size.
        min_bootstrap_auc: floor AUC to enthrone a candidate when no incumbent.

    Returns:
        SportsPromotionDecision (fail-closed: any ambiguity → promote=False).
    """
    acc_c = _metric(cand_metrics, *_ACC_KEYS)
    auc_c = _metric(cand_metrics, *_AUC_KEYS)
    brier_c = _metric(cand_metrics, *_BRIER_KEYS)

    # --- validation integrity / live-computability proxy -----------------
    missing = [
        name
        for name, val in (("accuracy", acc_c), ("auc", auc_c), ("brier", brier_c))
        if val is None
    ]
    if missing:
        return SportsPromotionDecision(
            promote=False,
            reason=f"candidate missing finite metric(s): {', '.join(missing)} — fail-closed",
        )
    if n_val_cand is not None and n_val_cand < min_val_samples:
        return SportsPromotionDecision(
            promote=False,
            reason=(
                f"candidate validated on too few samples (n_val={n_val_cand} "
                f"< {min_val_samples}) — fail-closed"
            ),
        )

    # --- bootstrap: genuinely no incumbent (prod_metrics is None) ---------
    if prod_metrics is None:
        if auc_c < min_bootstrap_auc:  # type: ignore[operator]
            return SportsPromotionDecision(
                promote=False,
                reason=(
                    f"no incumbent, but candidate AUC {auc_c:.4f} < bootstrap floor "
                    f"{min_bootstrap_auc:.2f} (looks like a coin flip) — fail-closed"
                ),
            )
        return SportsPromotionDecision(
            promote=True,
            reason=f"no incumbent production model — bootstrapping (AUC={auc_c:.4f})",
        )

    # An incumbent EXISTS — read its metrics. If they're unreadable we cannot
    # gate honestly, so keep the incumbent (operator can intervene) rather than
    # flip blind. (Distinct from the prod_metrics-is-None bootstrap above: a
    # present-but-unreadable incumbent must never be silently displaced.)
    acc_p = _metric(prod_metrics, *_ACC_KEYS)
    auc_p = _metric(prod_metrics, *_AUC_KEYS)
    brier_p = _metric(prod_metrics, *_BRIER_KEYS)
    if acc_p is None or auc_p is None or brier_p is None:
        return SportsPromotionDecision(
            promote=False,
            reason="incumbent metrics unreadable — cannot gate, keeping incumbent (fail-closed)",
        )

    d_acc = acc_c - acc_p  # type: ignore[operator]
    d_auc = auc_c - auc_p  # type: ignore[operator]
    d_brier = brier_c - brier_p  # type: ignore[operator]
    deltas = {"accuracy": d_acc, "auc": d_auc, "brier": d_brier}

    reasons: list[str] = []
    if d_acc < min_acc_gain:
        reasons.append(f"Δacc {d_acc:+.4f} < {min_acc_gain:+.4f}")
    if d_auc < min_auc_gain:
        reasons.append(f"ΔAUC {d_auc:+.4f} < {min_auc_gain:+.4f}")
    if d_brier > max_brier_regression:
        reasons.append(
            f"ΔBrier {d_brier:+.4f} > {max_brier_regression:+.4f} (calibration regressed)"
        )

    if reasons:
        return SportsPromotionDecision(
            promote=False,
            reason="held: " + "; ".join(reasons),
            deltas=deltas,
        )
    return SportsPromotionDecision(
        promote=True,
        reason=(
            f"promote: Δacc {d_acc:+.4f} ≥ {min_acc_gain:+.4f}, "
            f"ΔAUC {d_auc:+.4f} ≥ {min_auc_gain:+.4f}, "
            f"ΔBrier {d_brier:+.4f} ≤ {max_brier_regression:+.4f}"
        ),
        deltas=deltas,
    )


def _artifacts_ok(entry: ModelEntry) -> bool:
    """Require the complete nonempty bundle the sports serving loaders read.

    A metadata/feature JSON or a research-only multi-target model is not a
    substitute for the three separate heads. This checks completeness, not
    XGBoost deserialization or feature-schema compatibility.
    """
    path = getattr(entry, "path", None) or getattr(entry, "model_dir", None)
    if not path:
        return False
    p = Path(path)
    if not p.is_dir():
        return False
    required = (
        "win_prob_model.json",
        "spread_model.json",
        "total_model.json",
        "feature_names.json",
    )
    return all((p / name).is_file() and (p / name).stat().st_size > 0 for name in required)


def _feature_names(entry: ModelEntry | None) -> set[str]:
    """Best-effort feature-name set from the registry entry (advisory audit)."""
    if entry is None:
        return set()
    fi = getattr(entry, "feature_importance", None)
    if isinstance(fi, dict):
        return set(fi.keys())
    return set()


def _resolve_min_incumbent_live_n(param: int | None) -> int:
    """Explicit parameter wins; else the env knob; else the default (50).
    0 disables the precondition entirely."""
    if param is not None:
        return max(0, param)
    raw = os.environ.get(_MIN_INCUMBENT_ENV, "").strip()
    if raw:
        try:
            return max(0, int(raw))
        except ValueError:
            logger.warning(
                "sports_promotion.bad_min_incumbent_env",
                value=raw,
                using=DEFAULT_MIN_INCUMBENT_LIVE_N,
            )
    return DEFAULT_MIN_INCUMBENT_LIVE_N


def _count_incumbent_live_games(domain: str, model_id: str, version: int) -> int | None:
    """Count the incumbent's CLEAN settled live games from the alpha-event
    ledger. None = could not count (DB unreachable / query error / identity
    mismatch) — the caller treats unknown as fail-closed.

    mlb: full ``reduce_pregame_events`` reduction (game start is deterministic
    from the ticker), which also excludes any pre-guard lookahead rows.
    Other sports: DISTINCT settled event count — rows written after the
    live_trader game-start guard (+ _RECORD_ONCE_DOMAINS) are already pre-game
    and once-per-contract, so the distinct-event count is the game count.

    Zero-vs-mismatch: a stale registry version would query a phantom
    ``(model_id, model_version)`` identity, count 0, and silently zero-exempt
    the precondition. So a clean count of 0 is cross-checked against OTHER
    versions of the same model_id — if settled rows exist under a different
    version, the pinned identity is suspect and the count is unverifiable
    (None → fail-closed), not zero. This deliberately also holds a
    freshly-bumped version whose predecessor version has history (rare here —
    retrains mint new model_ids — and conservative: in-season it self-heals
    within a day). Genuine 0s stay zero-exempt: no settled rows at all
    (off-season / pre-first-settle), or pinned-version rows that ALL reduce
    away as lookahead with no other version in the ledger (the mlb_honest2
    case, panel-ruled displaceable).
    """
    try:
        from sibyl.db import SibylDatabase

        db = SibylDatabase.from_env()
        if domain == "mlb":
            from sibyl.autopilot.live_secondary import reduce_pregame_events

            rows = db.fetch_all_dicts(
                "SELECT event_ticker, predicted_prob AS p, outcome AS y, predicted_at "
                "FROM alpha_event_ledger "
                "WHERE domain = %s AND model_id = %s AND model_version = %s "
                "AND NOT is_backtest AND outcome IS NOT NULL AND settled_at IS NOT NULL "
                "ORDER BY predicted_at ASC, contract_id ASC",
                (domain, model_id, version),
            )
            events, _, _ = reduce_pregame_events(
                [(r["event_ticker"], r["p"], r["y"], r["predicted_at"]) for r in rows]
            )
            if not events:
                # Clean count is 0 — either genuinely (no rows, or all rows
                # reduce away as lookahead: the mlb_honest2 case) or because
                # the pinned version is stale and the real rows live under a
                # different version. The OTHER-version probe separates them.
                if _has_settled_rows_other_versions(db, domain, model_id, version):
                    logger.warning(
                        "sports_promotion.incumbent_version_mismatch",
                        domain=domain,
                        incumbent=model_id,
                        pinned_version=version,
                    )
                    return None
                return 0
            return len(events)
        row = db.fetch_one_dict(
            "SELECT COUNT(DISTINCT event_ticker) AS n FROM alpha_event_ledger "
            "WHERE domain = %s AND model_id = %s AND model_version = %s "
            "AND NOT is_backtest AND outcome IS NOT NULL AND settled_at IS NOT NULL "
            "AND event_ticker IS NOT NULL",
            (domain, model_id, version),
        )
        if row is None:
            return None
        n = int(row["n"])
        if n == 0 and _has_settled_rows_other_versions(db, domain, model_id, version):
            logger.warning(
                "sports_promotion.incumbent_version_mismatch",
                domain=domain,
                incumbent=model_id,
                pinned_version=version,
            )
            return None
        return n
    except Exception as e:  # noqa: BLE001 — unknown count is the caller's fail-closed signal
        logger.warning(
            "sports_promotion.incumbent_live_count_failed",
            domain=domain,
            incumbent=model_id,
            error=str(e),
        )
        return None


def _has_settled_rows_other_versions(db, domain: str, model_id: str, version: int) -> bool:
    """Existence probe over OTHER versions of the same model_id: settled,
    non-backtest, ticker-carrying ledger rows under any ``model_version`` other
    than the pinned one. True ⇒ the pinned identity's 0 count is suspect
    (registry/ledger version drift) and must fail closed rather than
    zero-exempt. Excluding the pinned version (rather than probing
    version-agnostically) keeps the honest cases exempt: a single-version
    model whose rows all reduce away as lookahead probes False here."""
    row = db.fetch_one_dict(
        "SELECT 1 AS one FROM alpha_event_ledger "
        "WHERE domain = %s AND model_id = %s AND model_version != %s "
        "AND NOT is_backtest AND outcome IS NOT NULL AND settled_at IS NOT NULL "
        "AND event_ticker IS NOT NULL "
        "LIMIT 1",
        (domain, model_id, version),
    )
    return row is not None


def _incumbent_window_hold(
    domain: str,
    prod: ModelEntry,
    threshold: int,
    counter: Callable[[str, str, int], int | None],
) -> str | None:
    """ADR-025 §4 min-incumbent-window precondition. Returns a hold reason
    when the incumbent's live forward-gate window is mid-accrual (0 < n <
    threshold) or unverifiable (None), else None (promotion may proceed)."""
    if threshold <= 0:
        return None
    # The ledger keys identity on (model_id, model_version). VERSION 0 IS A
    # REAL IDENTITY on gmk (mlb_20260712 v0 has its ledger rows keyed
    # model_version=0 — verified live 2026-07-16), so only an unresolvable or
    # negative version is unverifiable here. The phantom-identity bypass the
    # panel flagged (stale version → count 0 → zero-exempt) is closed inside
    # the counter instead, via the version-agnostic zero-vs-mismatch probe.
    version_raw = getattr(prod, "version", None)
    try:
        version = int(version_raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        version = -1
    if version < 0:
        return (
            f"incumbent '{prod.model_id}' has no usable registry version "
            f"({version_raw!r}) — ledger identity unverifiable, "
            f"min-incumbent-window >= {threshold} cannot be checked — fail-closed"
        )
    n = counter(domain, prod.model_id, version)
    if n is None:
        return (
            f"incumbent '{prod.model_id}' live-window size UNKNOWN (ledger unreadable); "
            f"min-incumbent-window >= {threshold} cannot be verified — fail-closed"
        )
    if n == 0:
        # Off-season / pre-first-settle: no live window is in flight, so there
        # is nothing for this precondition to protect. Does not bind.
        logger.info(
            "sports_promotion.incumbent_window_empty", domain=domain, incumbent=prod.model_id
        )
        return None
    if n < threshold:
        return (
            f"incumbent '{prod.model_id}' has only {n} clean settled live games "
            f"(< {threshold}) — its ADR-025 forward-gate window is still accruing "
            f"(set {_MIN_INCUMBENT_ENV}=0 to disable)"
        )
    return None


def auto_promote_domain(
    domain: str,
    *,
    candidate_id: str | None = None,
    registry: ModelRegistry | None = None,
    dry_run: bool = False,
    min_acc_gain: float = DEFAULT_MIN_ACC_GAIN,
    min_auc_gain: float = DEFAULT_MIN_AUC_GAIN,
    max_brier_regression: float = DEFAULT_MAX_BRIER_REGRESSION,
    min_val_samples: int = DEFAULT_MIN_VAL_SAMPLES,
    min_incumbent_live_n: int | None = None,
    incumbent_live_counter: Callable[[str, str, int], int | None] | None = None,
) -> SportsPromotionDecision:
    """Gate the freshest sports candidate for ``domain`` and (maybe) promote it.

    Resolves the candidate (explicit ``candidate_id`` or the newest non-
    production/shadow model for the domain), checks artifact integrity, runs the
    pure gate vs the current production model, applies the ADR-025 §4
    min-incumbent-window precondition (a metric-winning candidate is still HELD
    while the incumbent's live forward-gate window is mid-accrual), logs the
    decision loudly, and — unless ``dry_run`` — flips the winner to
    ``production`` (demoting the incumbent via ``registry.promote``).

    Never raises on a registry/IO problem: returns a non-promoting decision so a
    retrain unit calling this can't be wedged and production can't be flipped on
    a partial read.
    """
    try:
        if registry is None:
            from sibyl.models.registry import ModelRegistry

            registry = ModelRegistry()

        cand = _resolve_candidate(registry, domain, candidate_id)
        if cand is None:
            decision = SportsPromotionDecision(
                promote=False,
                reason=(
                    f"no candidate found for '{domain}'"
                    + (f" (id={candidate_id})" if candidate_id else "")
                ),
            )
            logger.warning(
                "sports_promotion.no_candidate", domain=domain, candidate_id=candidate_id
            )
            return decision

        if not _artifacts_ok(cand):
            decision = SportsPromotionDecision(
                promote=False,
                reason=f"candidate '{cand.model_id}' has no usable model artifacts — fail-closed",
            )
            logger.warning("sports_promotion.bad_artifacts", domain=domain, candidate=cand.model_id)
            return decision

        # `prod` stays the INCUMBENT (may be None after a revocation); the gate
        # FLOOR is a separate question, because a revoked predecessor still binds.
        prod = registry.get_production(domain)
        from sibyl.domains.shared.sports_validation import read_validation, validation_metrics

        candidate_evidence = read_validation(cand, require_native=True)
        floor_metrics, floor_source = gate_floor_metrics(
            registry,
            domain,
            min_acc_gain=min_acc_gain,
            min_auc_gain=min_auc_gain,
            candidate_evidence=candidate_evidence,
        )
        if isinstance(floor_metrics, _FloorIncomparable):
            # A rebaseline invalidated every prior model for this domain. That is
            # NOT a bootstrap: bootstrapping asks only for AUC >= the floor with
            # no comparison, and promoting uncontested is precisely how a worse
            # model took the tier last time. Refuse and make it the operator's
            # call to establish a baseline.
            decision = SportsPromotionDecision(
                promote=False,
                reason=f"no comparable gate floor — {floor_source}",
            )
            logger.warning(
                "sports_promotion.floor_incomparable",
                domain=domain,
                candidate=cand.model_id,
                floor_source=floor_source,
            )
            return decision
        decision = evaluate_sports_promotion(
            floor_metrics,
            dict(validation_metrics(candidate_evidence)),
            n_val_cand=len(candidate_evidence["game_ids"]),
            min_acc_gain=min_acc_gain,
            min_auc_gain=min_auc_gain,
            max_brier_regression=max_brier_regression,
            min_val_samples=min_val_samples,
        )
        decision.new_features = sorted(_feature_names(cand) - _feature_names(prod))
        # The floor is part of the verdict: "promoted" against a revoked
        # predecessor and "promoted" against nothing are different claims.
        decision.reason = f"{decision.reason} [floor: {floor_source}]"
        logger.info(
            "sports_promotion.gate_floor",
            domain=domain,
            floor_source=floor_source,
            has_production_incumbent=prod is not None,
        )

        # ADR-025 §4 precondition — applied on dry-run too, so the reported
        # decision is exactly what a live run would do.
        if decision.promote and prod is not None:
            hold = _incumbent_window_hold(
                domain,
                prod,
                _resolve_min_incumbent_live_n(min_incumbent_live_n),
                incumbent_live_counter or _count_incumbent_live_games,
            )
            if hold is not None:
                # Preserve the metric gate's evidence in the held decision —
                # the audit log should show BOTH what won and why it was held.
                decision = SportsPromotionDecision(
                    promote=False,
                    reason=f"metric gate passed ({decision.reason}) but {hold}",
                    deltas=decision.deltas,
                    new_features=decision.new_features,
                )

        logger.info(
            "sports_promotion.decision",
            domain=domain,
            candidate=cand.model_id,
            incumbent=prod.model_id if prod else None,
            promote=decision.promote,
            reason=decision.reason,
            deltas=decision.deltas,
            new_features=decision.new_features[:25],
            dry_run=dry_run,
        )

        if decision.promote and not dry_run:
            registry.promote(cand.model_id, "production")
            # Propagation (P0-4b): the serving daemon resolved @production ONCE
            # at startup, so without this the flip reaches the live path only
            # on the next incidental restart. Fail-soft by construction — the
            # registry flip is the durable decision and must never be undone
            # by a restart problem.
            # MUST route through restart_after_promotion, never call
            # try_restart_serving directly: this function's outer
            # `except Exception` is FAIL-CLOSED BY CONTRACT, so anything
            # escaping here would report the promotion as FAILED even though
            # `registry.promote()` on the line above already committed it —
            # a durable flip logged as a failure. restart_after_promotion is
            # the BaseException-tight boundary and returns a plain dict, so
            # nothing below touches an object whose attribute access could
            # itself raise outside that boundary.
            restart = restart_after_promotion(domain, dry_run=dry_run)
            decision.serving_restart = restart
            logger.info(
                "sports_promotion.promoted",
                domain=domain,
                candidate=cand.model_id,
                demoted=prod.model_id if prod else None,
                restart=restart,
            )
        return decision
    except Exception as e:  # noqa: BLE001 — fail-closed by contract
        logger.error("sports_promotion.error", domain=domain, error=str(e))
        return SportsPromotionDecision(
            promote=False, reason=f"error during promotion evaluation: {e} — fail-closed"
        )


class _FloorIncomparable:
    """History exists, but none of it is on the current measurement basis.

    Deliberately distinct from ``None`` (no prior model of any kind). Both mean
    "no floor", but they warrant opposite responses: a genuinely new domain
    SHOULD bootstrap, while a domain whose entire history was invalidated by a
    rebaseline must NOT — bootstrapping it is exactly how a worse model gets
    enthroned, the incident this module exists to prevent. Collapsing the two
    into ``None`` leaves the gate unable to tell them apart downstream.
    """

    def __bool__(self) -> bool:
        # Deliberately NOT False. `None` is the PERMISSIVE outcome here (it routes
        # to bootstrap), so a falsy sentinel would collapse into it for any caller
        # written as `if not floor_metrics: bootstrap()` — silently promoting the
        # very case this object exists to block. Raising means such a caller fails
        # loudly instead; a truthy sentinel would at least crash in `_metric`, but
        # an explicit error names the mistake.
        raise TypeError(
            "FLOOR_INCOMPARABLE has no truth value — test it with "
            "`isinstance(x, _FloorIncomparable)`"
        )

    def __repr__(self) -> str:
        return "FLOOR_INCOMPARABLE"


FLOOR_INCOMPARABLE = _FloorIncomparable()

# Three outcomes, not two: a dict is a usable floor, ``None`` is a genuine
# first-ever bootstrap, and FLOOR_INCOMPARABLE means a floor SHOULD exist but
# none of the domain's history is on the current measurement basis.
FloorMetrics = dict | _FloorIncomparable | None


def _registered_date(entry: object) -> date | None:
    """``registered_at`` as a real date, or None when it cannot be parsed.

    Never compare registration timestamps as strings. Lexicographic order
    coincides with chronological order only for zero-padded ISO-8601, and every
    deviation fails silently in a dangerous direction: a unix timestamp
    ("1781403127") sorts BELOW "2026-07-11" and would drop every honest model,
    emptying the on-basis pool; an unpadded "2026-6-14" sorts ABOVE it and would
    admit a leak-era model as current-basis.
    """
    raw = getattr(entry, "registered_at", None)
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    try:
        return date.fromisoformat(str(raw).replace("T", " ", 1)[:10])
    except ValueError:
        return None


def _complete(metrics: object) -> bool:
    """True when all three gated metrics are present and finite.

    The gate is a conjunction of accuracy, AUC and Brier, so a floor missing one
    of them silently drops that leg and a candidate clears a bar nobody checked.
    """
    if not isinstance(metrics, dict):
        return False
    return all(
        (v := _metric(metrics, *keys)) is not None and isfinite(v)
        for keys in (_ACC_KEYS, _AUC_KEYS, _BRIER_KEYS)
    )


def _high_water(pool: list) -> tuple[dict, str]:
    """The componentwise best of each gated metric across ``pool``, plus provenance.

    The gate requires a candidate to clear accuracy AND AUC AND Brier, so the
    hardest honest floor is the best of each — and those may come from different
    models. Ranking on one metric and adopting that model's whole blob would
    leave the other two legs as soft as that one model happened to be.

    A per-metric maximum can in principle describe a profile no single model
    achieved, so the source string names which model set each component and says
    plainly when one model dominated outright. On the MLB pool today
    mlb_20260712 dominates all three, so the composite IS one real model.
    """
    best: dict[str, float] = {}
    origin: dict[str, str] = {}
    for name, keys, pick in (
        (_ACC_KEYS[0], _ACC_KEYS, max),
        (_AUC_KEYS[0], _AUC_KEYS, max),
        (_BRIER_KEYS[0], _BRIER_KEYS, min),
    ):
        scored = [
            (v, getattr(e, "model_id", "?"))
            for e in pool
            if (v := _metric(getattr(e, "metrics", None), *keys)) is not None and isfinite(v)
        ]
        if scored:
            value, mid = pick(scored, key=lambda t: t[0])
            best[name], origin[name] = value, mid
    holders = set(origin.values())
    if len(holders) == 1:
        return best, f"{holders.pop()} (dominates every gated metric)"
    parts = ", ".join(f"{k.rsplit('_', 1)[-1]}<-{v}" for k, v in sorted(origin.items()))
    return best, f"componentwise high-water over {len(pool)} on-basis models ({parts})"


def gate_floor_metrics(
    registry: ModelRegistry,
    domain: str,
    *,
    min_acc_gain: float = DEFAULT_MIN_ACC_GAIN,
    min_auc_gain: float = DEFAULT_MIN_AUC_GAIN,
    candidate_evidence: dict[str, Any] | None = None,
) -> tuple[FloorMetrics, str]:
    """The metrics a candidate must beat, and where they came from.

    **A revoked predecessor still binds.** Revoking a model for failing its gate
    must never LOWER the bar for its successor — but emptying the production
    tier is precisely what opens the bootstrap branch below, which asks only for
    ``AUC >= min_bootstrap_auc`` instead of a comparison.

    That happened. ``mlb_20260712`` was revoked 2026-08-08 for failing its
    pre-registered ADR-025 gate; the weekly retrain fired ~15h later and
    enthroned ``mlb_20260809`` — worse on accuracy (0.5387 vs 0.5512), AUC
    (0.5445 vs 0.5606) and Brier (0.2488 vs 0.2472) — without ever facing the
    comparative gate. The punishment for failing a gate was that the next
    candidate did not have to face one.

    Returns ``(metrics, source)``. ``metrics`` is None ONLY for a genuine
    bootstrap: a domain with no prior model of any kind. A predecessor whose
    metrics blob is empty still returns that blob, because an unreadable floor
    is not an absent floor and must not fall through to bootstrap.
    """
    candidates = list(registry.list_all(domain=domain, status="deprecated"))
    prod = registry.get_production(domain)
    if prod is not None:
        # Production is ranked INTO the pool, not treated as automatically
        # binding. An enthroned model worse than a deprecated sibling must not
        # lower the bar either — the same defect as a revocation lowering it,
        # arriving through the other door. MLB sits in exactly that state:
        # mlb_20260809 serves at auc 0.5445 while mlb_20260712 stands at 0.5606.
        candidates.append(prod)

    # Bootstrap is decided on EXISTENCE, not on measurability. A domain with
    # incumbents whose metrics are all unreadable has history — it simply cannot
    # be measured — and calling that "true bootstrap" would promote a challenger
    # at AUC >= min_bootstrap_auc against an incumbent it never faced.
    if not candidates:
        return None, "no prior model for this domain (true bootstrap)"

    prior = [e for e in candidates if getattr(e, "metrics", None) is not None]
    if not prior:
        return (
            FLOOR_INCOMPARABLE,
            f"{len(candidates)} prior model(s), none carrying metrics — "
            f"auto-promotion blocked, operator must establish a baseline",
        )

    epoch = _METRICS_BASIS_EPOCH.get(domain)
    if epoch is not None:
        cutoff = date.fromisoformat(epoch)
        # An unparseable timestamp cannot be placed on the basis timeline, and
        # guessing is fail-OPEN: silently treating it as pre-epoch drops that
        # model from the pool, which LOWERS the floor and lets a worse candidate
        # through. (If mlb_20260712's date were malformed the floor would fall to
        # 0.5445 and a model strictly worse than 0712 would promote — the original
        # incident, reproduced by a typo.) Refuse instead, and name the offenders.
        undated = [getattr(e, "model_id", "?") for e in prior if _registered_date(e) is None]
        if undated:
            return (
                FLOOR_INCOMPARABLE,
                f"cannot establish metrics basis: unparseable registered_at on "
                f"{sorted(undated)} — auto-promotion blocked",
            )
        on_basis = [e for e in prior if _registered_date(e) >= cutoff]  # type: ignore[operator]
        if not on_basis:
            # Do NOT return None. None routes the caller into the bootstrap
            # branch — the precise path that enthroned mlb_20260809. A domain
            # whose whole history was invalidated by a rebaseline is the LAST one
            # that should be allowed to promote uncontested.
            return (
                FLOOR_INCOMPARABLE,
                f"{len(prior)} prior model(s), none on the current basis (all "
                f"predate {epoch}) — auto-promotion blocked, operator must "
                f"establish a baseline",
            )
        prior = on_basis

    # A predecessor missing a gated leg must never bind the floor — not even as a
    # fallback. The gate is a conjunction, so a floor lacking Brier leaves Brier
    # unchecked, and a candidate promotes on an axis nobody examined. When NOTHING
    # on-basis is complete there is no honest floor to state, which is what the
    # sentinel is for.
    complete = [e for e in prior if _complete(getattr(e, "metrics", None))]
    if not complete:
        return (
            FLOOR_INCOMPARABLE,
            f"{len(prior)} on-basis prior model(s), none with complete gated "
            f"metrics — auto-promotion blocked, operator must establish a baseline",
        )

    if candidate_evidence is not None:
        from types import SimpleNamespace

        from sibyl.domains.shared.sports_validation import (
            read_validation,
            require_common_games,
            validation_metrics,
        )

        measured = []
        for entry in complete:
            evidence = read_validation(entry)
            require_common_games(candidate_evidence, evidence)
            measured.append(
                SimpleNamespace(model_id=entry.model_id, metrics=validation_metrics(evidence))
            )
        metrics, source = _high_water(measured)
    else:
        metrics, source = _high_water(complete)
    # A componentwise floor assembled from several models can demand a score no
    # candidate could reach — the freeze mode of this design. Detect the
    # arithmetically impossible case and hand it to an operator rather than
    # letting promotions fail forever with no signal.
    unreachable = [
        f"{name}+{gain:g}>1"
        for name, gain in ((_ACC_KEYS[0], min_acc_gain), (_AUC_KEYS[0], min_auc_gain))
        if (v := metrics.get(name)) is not None and v + gain > 1.0
    ]
    if unreachable:
        return (
            FLOOR_INCOMPARABLE,
            f"floor is unreachable by construction ({', '.join(unreachable)}) — "
            f"operator must rebaseline",
        )
    return metrics, source


def _resolve_candidate(
    registry: ModelRegistry, domain: str, candidate_id: str | None
) -> ModelEntry | None:
    """Explicit candidate by id, else the newest non-prod/shadow model for the
    domain (by ``registered_at``)."""
    if candidate_id:
        entry = registry.get(candidate_id)
        if entry is None or entry.domain != domain:
            return None
        return entry

    candidates = [
        e
        for e in registry.list_all(domain=domain)
        # paper_active (WS1) is an active serving tier, not a promotion challenger.
        if e.status not in ("production", "shadow_production", "paper_active")
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda e: getattr(e, "registered_at", "") or "")
