"""The weather LIVE gate (RSI S2'): confirm a promoted θ on post-flip evidence only.

WHY THIS EXISTS. A θ of the ``weather_logit_blend`` family that clears RSI PR-3b's paired
tournament gate is promoted to ``shadow_production`` and nothing else (G7). The ADR-021
live gate (``autopilot.live_confirmation``) then decides whether it may go further, and
until this module weather had no live read at all: ``LIVE_GATE_DOMAINS`` left it out, so
every weather shadow was ``insufficient_deferred_domain`` forever.

WHAT IT SCORES. A θ is a pure, digest-committed transform of cells the ``weather_baseline``
cohort already records BEFORE settlement: the incumbent's P(YES) per leg and the leg's
YES mid at one pass. So the live gate needs no serving path. It applies the promoted θ
to the cohort's cells recorded STRICTLY after the trial's frozen registration (the
``shadow_production`` flip), paired against the incumbent on exactly those cells.

The population IS the tournament's, by construction. This calls the same functions a
challenger round does, with the same arguments:

- ``weather_fitness.load_weather_fitness_rows`` over ``[registered_at, as_of)`` by
  ``settled_at``: settled rows, venue-decided under the settler's finality policy,
  exactly-one-YES events, the LATEST pre-cutoff pass per event (the COMPLETE snapshot:
  gap-filled legs share its ``predicted_at``), and the rest-of-ladder cell as the
  tournament builds it;
- ``weather_fitness._challenger_events(pop, registered_at)``: events predicted before the
  registration, and events with a priced cell that has no quote, are left out;
- ``weather_fitness._paired_entry`` per event: the incumbent's and θ's event Brier.

The one addition is the strictness the ADR-021 gate asks for: an event predicted AT the
registration instant is excluded too (the round admits it).

THE STATISTIC is RSI PR-3b's, not a fork: ``weather_paired_gate.own_bootstrap_t_lb``, the
studentized bootstrap-t lower bound of the mean per-event gain ``b_incumbent - b_θ``
(positive = θ better), on ``PAIRED_GATE_V1``'s event bootstrap with its own seed rule.
A single pre-registered test, so the tail is ``alpha`` with no family correction: the
family's correction was spent at selection, and this confirmation is forward on data
disjoint from it.

THE BAR is the platform's graduated rule (``decide_live_confirmation``) over the FROZEN
pre-registration: for weather ``min_n = superiority_n``, so the first decisive look already
asks for superiority, ``delta_ci_low > margin``. Two floors come before it, and below
either the verdict is INSUFFICIENT, never FAIL: ``min_n`` events, and
``PAIRED_GATE_V1.min_dates`` distinct target dates.

What is frozen, and where. The pre-registration freezes ``min_n``, ``superiority_n``,
``epsilon_degradation``, ``margin`` and the incumbent at the flip, and the decision reads
THOSE (``PreRegistration.gate_config``), never the live config. The statistic's own
constants (``delta`` context, ``alpha``, ``n_boot``, the seed rule, ``min_dates``) are
``PAIRED_GATE_V1``, whose digest travels in every comparison's ``verdict_inputs`` and is
bound into RSI PR-3b's pinned bar-v3 digest: an in-place edit of V1 trips that pin, and a
change is a new spec version, never a silent move of an open trial's bar.

The incumbent is the family's parent, fixed at the flip: a θ transforms ``weather_v2``'s
recorded cells, so a trial frozen with any other incumbent is refused (fail-closed), never
paired on cells that are not its incumbent's.

Deterministic: the same ledger and the same ``as_of`` give the same verdict. Fail-closed:
every reason this cannot MEASURE is returned as a string (INSUFFICIENT with that reason).
An unexpected fault after the reads (inside the bootstrap, say) raises out of here, and
``live_confirmation``'s weather branch converts any raise to INSUFFICIENT with its reason.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

#: The live gate's quantity for weather, frozen into the pre-registration at the flip:
#: the mean per-event Brier gain of θ over the incumbent on the tournament's cells.
WEATHER_LIVE_METRIC_KIND = "weather_event_brier"


def weather_live_comparison(
    db: Any,
    *,
    challenger_id: str,
    challenger_version: int,
    incumbent_id: str,
    incumbent_version: int,
    registered_at: datetime,
    as_of: datetime,
    min_n: int,
    registry: Any = None,
) -> Any:
    """The paired comparison for one promoted θ, or a ``str``: why it cannot be measured.

    Returns a :class:`~sibyl.monitoring.scoreboard_pairs.PairedComparison` whose
    ``delta_ci_low`` is PR-3b's lower bound (``None`` when the bound is undefined or not
    finite: never a pass). ``sufficient`` says only that a bound exists and the DATE floor
    holds. The EVENT floor is not judged here: ``decide_live_confirmation`` compares
    ``n_matched`` with the FROZEN ``min_n`` itself (``low_sample`` carries ``n < min_n``
    for the record, computed with the ``min_n`` passed in).
    """
    from sibyl.monitoring.scoreboard_pairs import PairedComparison
    from sibyl.research import weather_fitness as wf
    from sibyl.research import weather_paired_gate as pg
    from sibyl.research import weather_predictor as wp

    spec = pg.PAIRED_GATE_V1

    # --- WHICH θ: a family row whose digest the running code reproduces ----------------
    try:
        reg = registry if registry is not None else wp.scoring_registry()
        rows = wp._family_rows(reg)
        committed = wp.family_predictors(reg)
    except Exception as exc:  # noqa: BLE001 — an unreadable registry is no evidence
        return f"FAIL-CLOSED registry unreadable: {type(exc).__name__}: {exc}"
    row = rows.get(challenger_id)
    if row is None:
        return (
            f"{challenger_id!r} is not a {wp.FAMILY_TAG} registry row: the weather live gate "
            "confirms only a θ of the committed family"
        )
    if row.status == "deprecated":
        return f"RETIRED: {challenger_id!r} was retired"
    digest = str((row.metrics or {}).get("config_hash") or "")
    predictor = committed.get(digest)
    if not digest or predictor is None:
        return (
            f"FAIL-CLOSED digest {str(digest)[:16]!r} of {challenger_id!r} is not one the "
            "committed family reproduces: the running code cannot serve this θ"
        )
    try:
        recomputed = wp.predictor_digest(predictor)
    except (wp.PredictorOutputError, ValueError) as exc:
        return f"FAIL-CLOSED predictor spec: {exc}"
    if recomputed != digest or wp.challenger_name(recomputed) != challenger_id:
        return (
            f"FAIL-CLOSED predictor digest mismatch: registered {str(digest)[:16]!r} under "
            f"{challenger_id!r}, the running code computes {recomputed[:16]!r} "
            f"({wp.challenger_name(recomputed)!r})"
        )
    problem = wp.family_row_problem(rows, challenger_id, digest)
    if problem is not None:
        return f"UNREGISTERED: {problem}"
    if incumbent_id != wp.PARENT_MODEL_ID:
        return (
            f"FAIL-CLOSED the frozen incumbent {incumbent_id!r} is not the family's parent "
            f"{wp.PARENT_MODEL_ID!r}: θ transforms {wp.PARENT_MODEL_ID}'s recorded cells, so "
            "no other incumbent can be paired on them"
        )

    # --- THE POPULATION: the tournament's, over [registered_at, as_of) ------------------
    try:
        pop = wf.load_weather_fitness_rows(db, window_start=registered_at, window_end=as_of)
    except wf.ProbabilityConventionError as exc:
        return f"FAIL-CLOSED probability convention: {exc}"
    except Exception as exc:  # noqa: BLE001 — a failed read is no evidence, not a verdict
        return f"FAIL-CLOSED cohort unreadable: {type(exc).__name__}: {exc}"
    if pop.lookup_failed:
        return "FAIL-CLOSED venue verdict lookup failed: unscoreable, not empty"
    events, n_pre, n_unquoted = wf._challenger_events(pop, registered_at)
    at_flip = [e for e in events if e[1][0].predicted_at <= registered_at]
    events = [e for e in events if e[1][0].predicted_at > registered_at]

    # --- THE PAIRS -------------------------------------------------------------------
    gains: list[float] = []
    keys: list[str] = []
    for key, event_rows in events:
        try:
            entry, _p, _cells = wf._paired_entry(predictor, key, event_rows)
        except wp.PredictorOutputError as exc:
            return f"FAIL-CLOSED predictor output: {exc}"
        keys.append(key)
        gains.append(float(entry[1]) - float(entry[2]))
    n = len(gains)
    dates = {d for d in (pg.parse_target_date(k) for k in keys) if d is not None}

    lb: float | None = None
    seed: int | None = None
    if n >= 2:
        seed = pg.bootstrap_seed(wp.FAMILY_TAG, registered_at.isoformat(), keys, spec)
        idx = pg.bootstrap_indices(seed, n, spec.n_boot)
        raw = pg.own_bootstrap_t_lb(np.asarray(gains, dtype=float), idx, spec.alpha)
        # A bound that is undefined (zero se) or not finite (a resample too degenerate
        # to bound) cannot pass, and an infinity must not reach the JSON audit trail.
        lb = raw if raw is not None and math.isfinite(raw) else None
    mean = (sum(gains) / n) if n else None
    below_dates = len(dates) < spec.min_dates

    return PairedComparison(
        domain="weather",
        metric_kind=WEATHER_LIVE_METRIC_KIND,
        higher_is_better=False,
        challenger_id=challenger_id,
        challenger_version=int(challenger_version),
        incumbent_id=incumbent_id,
        incumbent_version=int(incumbent_version),
        match_key=("event_key", "predicted_at"),
        n_matched=n,
        # Structurally 0: θ and the incumbent are scored on the SAME cells, so no pair
        # can be dropped for one side's universe. The events the tournament's rule leaves
        # out (unquoted priced cells, pre-registration passes) are left out for BOTH sides
        # alike; they are counted in `verdict_inputs`, never as a mismatch, and so can
        # never trip the frozen `max_mismatch_frac`.
        n_dropped_universe_mismatch=0,
        mean_delta=mean,
        delta_ci_low=lb,
        delta_ci_high=None,
        # The date floor is held TWICE on purpose, in `low_sample` and in `sufficient`:
        # `decide_live_confirmation` reads both, so dropping either alone still holds;
        # dropping both lets a sample short of `min_dates` decide
        # (`test_the_target_date_floor` is the red for that).
        low_sample=n < min_n or below_dates,
        sufficient=lb is not None and not below_dates,
        min_n=int(min_n),
        verdict_inputs={
            "window": [registered_at.isoformat(), as_of.isoformat()],
            "predictor_digest": digest,
            "n_events": n,
            "n_dates": len(dates),
            "min_dates": spec.min_dates,
            "tail": spec.alpha,
            "n_boot": spec.n_boot,
            "seed": seed,
            "event_set_sha256": pg.event_set_sha256(keys) if keys else None,
            "spec": spec.version,
            "spec_digest": spec.digest(),
            "excluded_pre_registration": n_pre,
            "excluded_at_registration": len(at_flip),
            "excluded_unquoted": n_unquoted,
            "excluded_population": dict(pop.excluded),
        },
    )
