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
challenger round does, with the same arguments, plus one (``as_of``, below):

- ``weather_fitness.load_weather_fitness_rows`` over ``[registered_at, end)`` by
  ``settled_at``, for each daily look's ``end`` (below), AS OF ``end``: only the venue's
  legs and verdicts captured by the look instant count. Settled rows, venue-decided
  under the settler's finality policy, exactly-one-YES events, the LATEST pre-cutoff
  pass per event (the COMPLETE snapshot: gap-filled legs share its ``predicted_at``),
  and the rest-of-ladder cell as the tournament builds it;
- ``weather_fitness._challenger_events(pop, registered_at)``: events predicted before the
  registration, and events with a priced cell that has no quote, are left out;
- ``weather_fitness._paired_entry`` per event: the incumbent's event Brier (as the family's
  identity θ scores it, ADR-026 amendment 2026-10-08) and θ's.

The one addition is the strictness the ADR-021 gate asks for: an event predicted AT the
registration instant is excluded too (the round admits it).

THE STATISTIC is RSI PR-3b's, not a fork: ``weather_paired_gate.own_bootstrap_t_lb``, the
studentized bootstrap-t lower bound of the mean per-event gain ``b_incumbent - b_θ``
(positive = θ better), on ``PAIRED_GATE_V1``'s event bootstrap with its own seed rule.
A single pre-registered test, so the tail is ``alpha`` with no family correction: the
family's correction was spent at selection, and this confirmation is forward on data
disjoint from it.

ONE LOOK DECIDES (look-1). The looks are a daily grid anchored at the frozen flip:
``T_k = registered_at + k * 24h`` for every ``T_k <= as_of``, each loaded at its own
finality clock (``window_end = T_k``). Look-1 is the FIRST ``T_k`` whose window holds at
least ``min_n`` events on at least ``PAIRED_GATE_V1.min_dates`` target dates, and the
verdict is computed on look-1's sample only, however late it is asked: a later look
re-reports it and never re-decides. For weather ``min_n = superiority_n``, so every look
past 60 events would test the same fixed margin; deciding on whichever look happened to
pass is optional stopping, and the grid's single look-1 removes it. The look time is set
by the sample's SIZE, never by the gains: an event's INCLUSION does read that event's own
verdict (the tournament's filters: exactly one YES, no contradictory capture, not
quarantined, settled in the window), so look-1 can move with outcomes, but no rule reads
another event's gain, so there is no optional-stopping inflation; it is the tournament's
population, by construction. Before look-1 the verdict is INSUFFICIENT,
even when ``[registered_at, as_of)`` already holds 60 events between two grid points.
A look-1 whose bound is undefined or not finite is a final non-pass.

The grid is recomputed from the ledger on every call (stateless). A retroactive edit
inside look-1's window (a quarantine flip, a ``settled_at`` rewrite) can therefore move
look-1; its window and ``event_set_sha256`` are recorded in ``verdict_inputs`` so a
reader holding the first record can see that happen (the canary archives the first
look-1 decision for exactly that; this module never reads an archive). A venue capture
made AFTER a look cannot move it: each look reads the venue as of its own instant, so
the first record, every later recompute and a reproduction are the same function of the
ledger (a late leg captured days after the look, #2395, stays out of it).

THE BAR is the platform's graduated rule (``decide_live_confirmation``) over the FROZEN
pre-registration: ``delta_ci_low > margin`` at look-1. Below either floor (``min_n``
events, ``PAIRED_GATE_V1.min_dates`` distinct target dates) the verdict is
INSUFFICIENT, never FAIL.

What is frozen, and where. The pre-registration freezes ``min_n``, ``superiority_n``,
``epsilon_degradation``, ``margin``, the incumbent, the flip instant the grid is anchored
at, and the metric kind, whose name carries the look rule (``..._look1``), and the
decision reads THOSE (``PreRegistration.gate_config``), never the live config. The statistic's own
constants (``delta`` context, ``alpha``, ``n_boot``, the seed rule, ``min_dates``) are
``PAIRED_GATE_V1``, whose digest travels in every comparison's ``verdict_inputs`` and is
bound into RSI PR-3b's pinned bar-v3 digest: an in-place edit of V1 trips that pin, and a
change is a new spec version, never a silent move of an open trial's bar.

The incumbent is the family's parent, fixed at the flip: a θ transforms ``weather_v2``'s
recorded cells, so a trial frozen with any other incumbent is refused (fail-closed), never
paired on cells that are not its incumbent's.

Deterministic: the same ledger gives the same look-1, and the same verdict at every
``as_of`` from look-1 on, whatever order the database returns its rows in (events and
their rows are put in a canonical order before the positional bootstrap). Fail-closed:
every reason this cannot MEASURE is returned as a string (INSUFFICIENT with that reason).
An unexpected fault after the reads (inside the bootstrap, say) raises out of here, and
``live_confirmation``'s weather branch converts any raise to INSUFFICIENT with its reason.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

#: The live gate's quantity for weather, frozen into the pre-registration at the flip:
#: the mean per-event Brier gain of θ over the incumbent on the tournament's cells, at
#: LOOK-1 only. The look rule is part of the name: a different rule is a different kind,
#: which the branch's frozen-metric guard refuses for a trial frozen under this one.
WEATHER_LIVE_METRIC_KIND = "weather_event_brier_look1"

#: The look grid's step, from the flip.
LOOK_STEP = timedelta(days=1)
LOOK_STEP_ISO = "P1D"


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
    for_reproduction: bool = False,
) -> Any:
    """The paired comparison for one promoted θ at LOOK-1, or a ``str``: why it cannot
    be measured.

    ``for_reproduction`` is for the release scorecard's M4 ONLY
    (``scripts/check_v111_weather.py``): a read-only replay of an ARCHIVED look-1, which
    must reproduce whatever the θ's status is now (only look-1 counts). It skips the
    retirement refusal and nothing else. The live gate never passes it, and a test scans
    ``src/`` to keep it that way.

    Before look-1 it is the latest daily look's comparison (below a floor, so the
    decision is INSUFFICIENT); ``verdict_inputs`` says which (``look1_reached``, the
    ``window`` decided on). Returns a
    :class:`~sibyl.monitoring.scoreboard_pairs.PairedComparison` whose
    ``delta_ci_low`` is PR-3b's lower bound (``None`` when the bound is undefined or not
    finite: never a pass). ``sufficient`` says only that a bound exists and the DATE floor
    holds. The EVENT floor is not judged here: ``decide_live_confirmation`` compares
    ``n_matched`` with the FROZEN ``min_n`` itself (``low_sample`` carries ``n < min_n``
    for the record, computed with the ``min_n`` passed in).
    """
    from sibyl.monitoring.scoreboard_pairs import PairedComparison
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
    if row.status == "deprecated" and not for_reproduction:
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

    # --- THE LOOKS: a daily grid from the flip; look-1 decides, once -------------------
    ends: list[datetime] = []
    end = registered_at + LOOK_STEP
    while end <= as_of:
        ends.append(end)
        end += LOOK_STEP
    if not ends:
        return (
            f"look-1 not reached: the first daily look is at {end.isoformat()}, after "
            f"as_of {as_of.isoformat()}"
        )
    look: _Look | None = None
    look1 = False
    grid_index = 0
    for grid_index, end in enumerate(ends, start=1):
        measured = _measure(db, predictor, registered_at, end)
        if isinstance(measured, str):
            return measured
        look = measured
        # The look time is set by the sample's SIZE, never by the gains (see the module
        # docstring for what event inclusion does read).
        look1 = len(look.gains) >= min_n and len(look.dates) >= spec.min_dates
        if look1:
            break
    assert look is not None  # `ends` is non-empty
    gains, keys, dates = look.gains, look.keys, look.dates
    n = len(gains)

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
            # The window the verdict was decided on: look-1's once reached, else the
            # latest daily look. `as_of` is only when it was asked.
            "window": [registered_at.isoformat(), look.end.isoformat()],
            "as_of": as_of.isoformat(),
            "look1_reached": look1,
            "look_grid_index": grid_index,
            "look_step": LOOK_STEP_ISO,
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
            "excluded_pre_registration": look.n_pre,
            "excluded_at_registration": look.n_at_flip,
            "excluded_unquoted": look.n_unquoted,
            "excluded_population": dict(look.excluded),
        },
    )


@dataclass(frozen=True)
class _Look:
    """One daily look's paired sample: window ``[registered_at, end)``."""

    end: datetime
    keys: list[str]
    gains: list[float]
    dates: set[date]
    n_pre: int
    n_at_flip: int
    n_unquoted: int
    excluded: dict[str, int]


def _measure(db: Any, predictor: Any, registered_at: datetime, end: datetime) -> _Look | str:
    """The tournament's population over ``[registered_at, end)``, loaded at ``end``'s
    finality clock, and its per-event gains; or a ``str``, why it cannot be measured."""
    from sibyl.research import weather_fitness as wf
    from sibyl.research import weather_paired_gate as pg
    from sibyl.research import weather_predictor as wp

    try:
        # AS OF the look: the venue's legs and verdicts captured by ``end`` only, so a
        # capture made after the look (a late leg, days later) cannot move it.
        pop = wf.load_weather_fitness_rows(
            db, window_start=registered_at, window_end=end, as_of=end
        )
    except wf.ProbabilityConventionError as exc:
        return f"FAIL-CLOSED probability convention: {exc}"
    except Exception as exc:  # noqa: BLE001 — a failed read is no evidence, not a verdict
        return f"FAIL-CLOSED cohort unreadable: {type(exc).__name__}: {exc}"
    if pop.lookup_failed:
        return "FAIL-CLOSED venue verdict lookup failed: unscoreable, not empty"
    events, n_pre, n_unquoted = wf._challenger_events(pop, registered_at)
    at_flip = [e for e in events if e[1][0].predicted_at <= registered_at]
    events = [e for e in events if e[1][0].predicted_at > registered_at]
    # CANONICAL ORDER. The cohort statement has no ORDER BY, and the bootstrap resamples by
    # POSITION (its seed hashes the sorted keys), so the bound must not depend on the order
    # the database returns rows in: events by key, and each event's rows by (rest cell
    # last, contract id), which also makes the per-event Brier sums bit-exact.
    events = sorted(
        ((key, sorted(rows, key=lambda r: (r.is_rest, r.contract_id))) for key, rows in events),
        key=lambda e: e[0],
    )

    gains: list[float] = []
    keys: list[str] = []
    for key, event_rows in events:
        try:
            entry, _p, _cells = wf._paired_entry(predictor, key, event_rows)
        except wp.PredictorOutputError as exc:
            return f"FAIL-CLOSED predictor output: {exc}"
        keys.append(key)
        gains.append(float(entry[1]) - float(entry[2]))
    return _Look(
        end=end,
        keys=keys,
        gains=gains,
        dates={d for d in (pg.parse_target_date(k) for k in keys) if d is not None},
        n_pre=n_pre,
        n_at_flip=len(at_flip),
        n_unquoted=n_unquoted,
        excluded=dict(pop.excluded),
    )
