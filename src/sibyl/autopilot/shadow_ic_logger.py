"""ADR-021 A5 — the shadow live-IC logger (feeds the starved shadow→production gate).

The shadow→production gate (:mod:`sibyl.autopilot.live_confirmation` →
:func:`sibyl.monitoring.scoreboard_pairs.paired_comparison`) reads
``model_performance_series`` for the shadow vs the frozen incumbent, matched on the
per-rebalance natural key with ``universe_hash`` equality. Nothing feeds the SHADOW
model's series today — the shadow model is a registry label that is never *scored* on
live data — so the gate reads ``n_matched = 0`` and returns INSUFFICIENT forever. That
makes a promotion to ``shadow_production`` inert: it accrues no evidence toward
production.

This module closes that axle. At each **settle-able, out-of-sample** rebalance it scores
BOTH the production and the current ``shadow_production`` model and persists one
cross-sectional rank-IC point per model per horizon into ``model_performance_series`` —
so a real forward live-settled track record accrues and the (already-built) gate finally
has paired evidence.

Two properties keep the series honest:

* **E0-safe (out-of-sample only).** A model is scored at a rebalance ONLY when
  ``as_of > model.trained_at`` — the model never trained on that window. Backfilling a
  fully-trained model at dates it trained through is the exact train-on-demand leak E0
  fixed; the logger refuses it.
* **Comparable units.** Each point is keyed by the scorer's OWN cohort
  ``universe_hash`` (``RoundResult.universe_hash`` = sha256 of the tickers that actually
  entered the IC), so the live gate pairs a rebalance ONLY when both models scored the
  identical name set — identical units or drop. A meta-feature shadow (v8) scores the
  byte-identical cohort as v7 (measured: jaccard 1.0), so every rebalance pairs; a future
  shadow whose extra feature has different data requirements would diverge, get a
  different hash, and be correctly dropped rather than compared on mismatched universes.

Horizons: the 63d bucket settles within weeks (an early canary — real points accrue
immediately); the 252d bucket matches the model's true label horizon (authoritative gate,
accrues over the year). A model trained < horizon days ago has ZERO settle-able points for
that horizon — correct: you cannot have an H-day live track record for a model younger
than H days.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import pandas as pd

logger = logging.getLogger(__name__)

# The forward horizons scored per rebalance: 63d canary (fast, noisy — early live
# evidence) + 252d authoritative (the model's true label horizon).
DEFAULT_HORIZONS: tuple[int, ...] = (63, 252)
# Weekly rebalance cadence (the anchor grid the gate joins on).
DEFAULT_STEP_DAYS = 7
# Trading-day buffer so the horizon-end return is realized before we score.
DEFAULT_SETTLE_BUFFER_DAYS = 5


def settleable_oos_rebalances(
    *,
    as_of_end: str,
    trained_at: str,
    horizon_days: int,
    step_days: int = DEFAULT_STEP_DAYS,
    settle_buffer_days: int = DEFAULT_SETTLE_BUFFER_DAYS,
    max_points: int | None = None,
) -> list[str]:
    """Rebalance dates that are BOTH settle-able and out-of-sample for one model.

    * *settle-able*: ``as_of + horizon_days + settle_buffer <= as_of_end`` (the forward
      return is realized), and
    * *out-of-sample*: ``as_of > trained_at`` (the model never saw that window — E0).

    Returns ISO dates, most-recent first, stepping back ``step_days``, capped at
    ``max_points``. Empty when the model is younger than ``horizon_days`` (no OOS window
    has settled yet) — the honest answer, not an error.
    """
    end = pd.Timestamp(as_of_end).normalize()
    cutoff = pd.Timestamp(trained_at).tz_localize(None).normalize()
    latest = end - pd.Timedelta(days=horizon_days + settle_buffer_days)
    out: list[str] = []
    cur = latest
    while cur > cutoff:
        out.append(cur.date().isoformat())
        if max_points is not None and len(out) >= max_points:
            break
        cur = cur - pd.Timedelta(days=step_days)
    return out


@dataclass(frozen=True)
class ShadowICLogSummary:
    production_id: str | None
    shadow_id: str | None
    # {model_id: {horizon_bucket: n_points_written}}
    points_written: dict[str, dict[str, int]] = field(default_factory=dict)
    skipped_no_ic: int = 0
    skipped_no_cutoff: int = 0
    # Errors that fail-soft dropped a point. Surfaced (not just logged) so a run that
    # scores/persists NOTHING because of a systemic fault (wrong cwd, missing DB creds)
    # is VISIBLE as an error, not a benign "wrote 0, reason=ok".
    skipped_score_error: int = 0
    skipped_persist_error: int = 0
    reason: str = ""

    @property
    def total_written(self) -> int:
        return sum(n for by_h in self.points_written.values() for n in by_h.values())

    def to_dict(self) -> dict[str, Any]:
        return {
            "production_id": self.production_id,
            "shadow_id": self.shadow_id,
            "points_written": self.points_written,
            "total_written": self.total_written,
            "skipped_no_ic": self.skipped_no_ic,
            "skipped_no_cutoff": self.skipped_no_cutoff,
            "skipped_score_error": self.skipped_score_error,
            "skipped_persist_error": self.skipped_persist_error,
            "reason": self.reason,
        }


def record_shadow_ic_series(
    db: Any,
    registry: Any,
    *,
    domain: str = "equities",
    as_of_end: str | None = None,
    horizons: tuple[int, ...] = DEFAULT_HORIZONS,
    step_days: int = DEFAULT_STEP_DAYS,
    data_dir: str = "data/equities",
    max_points_per_horizon: int | None = None,
    _score_fn: Any = None,
    _persist_fn: Any = None,
) -> ShadowICLogSummary:
    """Accrue live-settled rank-IC points for the production + shadow models.

    For each of the production and current ``shadow_production`` model, and each horizon,
    score every settle-able OOS rebalance and persist one ``model_performance_series``
    rank-IC point keyed by the scorer's OWN cohort ``universe_hash`` — so a rebalance is
    gate-pairable only when both models scored the identical name set (identical units or
    drop). Best-effort per point: a scoring/persist error drops that point, never the run.
    Returns a :class:`ShadowICLogSummary`. ``_score_fn`` / ``_persist_fn`` are injectable
    test seams (defaults: the real tournament scorer / equities persist).
    """
    if domain != "equities":
        # This logger feeds the EQUITIES live gate only: the rank-IC series it accrues
        # is cross-sectional. The other live-gated domains (crypto, the binary-
        # ledger domains, and weather's baseline cohort; live_confirmation.
        # LIVE_GATE_DOMAINS) are paired from their own ledgers, not from here.
        return ShadowICLogSummary(None, None, reason="non_equities_domain")

    if _score_fn is None:
        from sibyl.research.tournament import score_round_for_challenger as _score_fn
    if _persist_fn is None:
        from sibyl.monitoring.scoreboard import persist_equities_rank_ic_point as _persist_fn
    as_of_end = as_of_end or datetime.now(UTC).date().isoformat()

    production = registry.get_production(domain)
    shadow = registry.get_shadow_production(domain)
    prod_id = getattr(production, "model_id", None)
    shadow_id = getattr(shadow, "model_id", None)
    if shadow is None:
        # No shadow ⇒ nothing to soak. We still could accrue the incumbent's series, but
        # without a shadow there is no pairing to feed, so this is a clean no-op.
        return ShadowICLogSummary(prod_id, None, reason="no_shadow_model")

    points: dict[str, dict[str, int]] = {}
    skipped_no_ic = 0
    skipped_no_cutoff = 0
    skipped_score_error = 0
    skipped_persist_error = 0

    for model in (production, shadow):
        if model is None:
            continue
        model_id = model.model_id
        trained_at = getattr(model, "trained_at", None)
        if not trained_at:
            # No training timestamp ⇒ we cannot prove a rebalance is OOS ⇒ refuse to
            # score (fail-closed: never risk a leaked point).
            skipped_no_cutoff += 1
            logger.warning("shadow-ic: %s has no trained_at; skipping (cannot prove OOS)", model_id)
            continue
        by_h: dict[str, int] = {}
        for horizon in horizons:
            bucket = f"{horizon}d"
            rebalances = settleable_oos_rebalances(
                as_of_end=as_of_end,
                trained_at=trained_at,
                horizon_days=horizon,
                step_days=step_days,
                max_points=max_points_per_horizon,
            )
            written = 0
            for as_of in rebalances:
                try:
                    result = _score_fn(
                        challenger_name=model_id,
                        model_dir=model.path,
                        as_of=as_of,
                        horizon_days=horizon,
                        data_dir=data_dir,
                    )
                except Exception as exc:  # noqa: BLE001 — one bad rebalance ≠ abort run
                    skipped_score_error += 1
                    logger.warning(
                        "shadow-ic: score %s @%s h=%d failed: %s", model_id, as_of, horizon, exc
                    )
                    continue
                cohort_hash = getattr(result, "universe_hash", None)
                if getattr(result, "ic", None) is None or not cohort_hash:
                    # No cohort scored (or a legacy scorer that doesn't emit the hash) ⇒
                    # nothing gate-pairable to persist.
                    skipped_no_ic += 1
                    continue
                try:
                    _persist_fn(
                        db,
                        model_id=model_id,
                        model_version=int(model.version),
                        rank_ic=result.ic,
                        n_observations=int(getattr(result, "n_observations", 0) or 0),
                        window_anchor=pd.Timestamp(as_of, tz="UTC").to_pydatetime(),
                        horizon_bucket=bucket,
                        window_days=horizon,
                        universe_hash=cohort_hash,
                    )
                    written += 1
                except Exception as exc:  # noqa: BLE001 — persist fail-soft (mirror scoreboard)
                    skipped_persist_error += 1
                    logger.warning(
                        "shadow-ic: persist %s @%s h=%d failed: %s", model_id, as_of, horizon, exc
                    )
            if written:
                by_h[bucket] = written
        if by_h:
            points[model_id] = by_h

    summary = ShadowICLogSummary(
        production_id=prod_id,
        shadow_id=shadow_id,
        points_written=points,
        skipped_no_ic=skipped_no_ic,
        skipped_no_cutoff=skipped_no_cutoff,
        skipped_score_error=skipped_score_error,
        skipped_persist_error=skipped_persist_error,
        reason="ok",
    )
    log = (
        logger.warning
        if (summary.total_written == 0 and (skipped_score_error or skipped_persist_error))
        else logger.info
    )
    log(
        "shadow-ic: prod=%s shadow=%s wrote=%d no_ic=%d score_err=%d persist_err=%d",
        prod_id,
        shadow_id,
        summary.total_written,
        skipped_no_ic,
        skipped_score_error,
        skipped_persist_error,
    )
    return summary
