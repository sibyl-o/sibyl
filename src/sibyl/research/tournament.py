"""Equity challenger tournament — N variants competing on weekly walk-forward IC.

Closes the loop with the research_queue: HYPOTHESIS tickets that survive
the feature-engineer screen become TOURNAMENT_RUN tickets, which the
weekly tournament routine drains. Each round computes IC + DSR + cohort
stats per challenger and writes a leaderboard.

Promotion eligibility (separate concern, evaluated in the routine):
    1. Walk-forward IC > v7 baseline + 0.01
    2. Sustained ≥ 4 consecutive weeks
    3. PBO < 0.10
    4. Adversarial validation AUC < 0.65 (no distribution shift exploit)
    5. Human Telegram /promote sign-off

This module owns the *spec management* + *IC/DSR math* + *leaderboard
persistence*. It does **not** allocate paper $$$ (that's a separate PR
that touches LiveTrader).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import statistics
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np

if TYPE_CHECKING:  # import-time cost stays out of the trading path
    from sibyl.autopilot.equities_gate import BarResolution
    from sibyl.models.registry import ModelRegistry

from sibyl.research.weather_paired_gate import PAIRED_GATE_V1, PairedGateSpec
from sibyl.research.weather_venue_spec import EDGE_CLAIM_V4, VENUE_PNL_GATE_V1
from sibyl.trading.festina._stats import rank_correlation

logger = logging.getLogger(__name__)


class _InstanceOnlyFlag:
    """A derived boolean that REFUSES class-level access instead of lying.

    ``STATIC_BASELINE_RELIABLE`` was a plain class attribute for a long time, so
    ``Tournament.STATIC_BASELINE_RELIABLE`` was a legitimate, and False, read.
    Turning it into a ``property`` silently changes that read to the descriptor
    OBJECT — which is truthy, so a class-level check would flip from "do not
    auto-prune" to "auto-prune" for every domain, including the binary ones
    whose safety depends on it being False.

    Raising is the only option that cannot be mistaken for an answer: a silent
    truthy value re-creates, inside this fix, exactly the failure it addresses.
    """

    def __init__(self, func: Any) -> None:
        self._func = func
        self.__doc__ = func.__doc__

    def __set_name__(self, owner: type, name: str) -> None:
        self._name = name

    def __get__(self, obj: Any, objtype: type | None = None) -> Any:
        if obj is None:
            raise AttributeError(
                f"{self._name} is instance-only — it is DERIVED from whether this "
                "instance's bar resolved with provenance. Class-level access "
                "would yield a truthy descriptor and silently enable auto-prune. "
                "Construct the tournament and read it from the instance."
            )
        return self._func(obj)

    def __set__(self, obj: Any, value: Any) -> None:
        """Refuse assignment — and this is what makes it a DATA descriptor.

        Without `__set__` this is a NON-data descriptor, so `t.FLAG = True`
        succeeds by writing the instance `__dict__`, which then WINS over the
        descriptor on every later read. The hand-set flag would be back, exactly
        the thing this class exists to prevent, and silently. Defining `__set__`
        closes the write and makes reads take precedence over `__dict__` too.
        """
        raise AttributeError(
            f"{self._name} is derived and read-only — it reflects whether this "
            "instance's bar resolved with provenance. Assigning to it would "
            "restore the hand-set flag that vouched for a retired measurement "
            "for four weeks. Change the BAR, not the badge."
        )


def _tournament_adr005_bypass() -> bool:
    """True if SIBYL_TOURNAMENT_BYPASS_ADR005_GATE is truthy (env escape hatch,
    mirrors hedger_gate.py / rl_deploy_gate.py)."""
    return os.environ.get("SIBYL_TOURNAMENT_BYPASS_ADR005_GATE", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def _posterior_gate_enabled() -> bool:
    """True if SIBYL_TOURNAMENT_POSTERIOR_GATE is truthy — enables the ADR-016
    carry-forward NIG posterior confidence floor in the auto-promote gate.

    Default OFF: the gate is byte-identical to the point check until an operator
    opts in (computing the posterior is harmless; *reading* it into the decision
    is the behaviour change, so it ships dark)."""
    return os.environ.get("SIBYL_TOURNAMENT_POSTERIOR_GATE", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


# Default leaderboard location — under data/research/ which is gitignored
# for runtime state files (matches existing patterns like data/festina/).
# The bare path is the equities legacy default, kept for backward compat
# with operators / scripts that read tournament_state.json directly. New
# per-domain instances derive their own path from the ``domain`` field
# via :func:`default_state_path`.
DEFAULT_STATE_PATH = Path("data/research/tournament_state.json")
# Leaderboard mirrors the state path's back-compat rule: the bare path is the
# equities legacy default (the one the research-digest readers hardcode); every
# other domain derives its own via :func:`default_leaderboard_path`.
DEFAULT_LEADERBOARD_PATH = Path("data/research/tournament_leaderboard.json")
MAX_ACTIVE_CHALLENGERS = 10

# Upper bound on the DSR / posterior-Šidák multiple-testing count
# (``Tournament._effective_n_trials``). The #35 all-time ``cumulative_trials``
# count grew without bound and eventually made any challenger un-promotable (a
# ratchet); #58 corrects only for the CONCURRENT active roster instead, clamped
# to ``[1, DSR_TRIALS_CAP]``. 500 sits well above the genuinely-independent
# strategy count a single market regime sustains (DSR literature uses ~100-200),
# so it almost never binds at today's scale yet keeps the hurdle finite if the
# active cap is ever raised. Operator-reviewable (#58 / pre-#50). A richer,
# history-aware scheme is deferred to the binding flip (#50) when settlement
# volume can calibrate it — the per-challenger lifetime-family alternative was
# rejected for the advisory phase (full-panel review: new-entrant loophole +
# departed-challenger over-count + registration-proxy ambiguity).
DSR_TRIALS_CAP = 500

#: Spec field value marking a roster entry as the BAR rather than a candidate.
BASELINE_ROLE = "baseline"

#: Archived reason for a bar reference. Deliberately NOT phrased as a failure: a
#: bar reading is telemetry (what production scored this round), not failed
#: research, and the verdict archive exists to accumulate the latter. Recording
#: these under an IC-failure verdict made 100% of the first live run's IC
#: rejections phantom — and phantom rejections that look MARGINAL ("tied the
#: bar, missed delta") are exactly the kind that invite a wrong tuning response.
BASELINE_REASON = "bar_reference_not_a_candidate"

#: Legacy naming convention for baseline entries, kept as a FALLBACK so the
#: already-seeded rosters keep working with no migration. New specs should set
#: ``role`` explicitly: keying behaviour on a name string is how the
#: self-comparison bug survived in the first place.
_BASELINE_NAME_SUFFIX = "_baseline"


# A domain must be a safe single path component: it is interpolated straight
# into a ``data/research/tournament_*_{domain}.json`` filename. All real domains
# are lowercase constants (equities/crypto/rstrat/futures/commodity/mlb/nhl/nfl/
# weather/economics/options). This is a defense-in-depth boundary check — reject
# anything with a path separator, ``..``, or other unexpected char so a stray
# domain can never traverse out of ``data/research/`` or collide via a separator.
# ``re.ASCII``: the ranges are already ASCII, but the flag pins that intent so a
# later refactor to ``\w``/``\d`` can't silently start matching Unicode digits.
_SAFE_DOMAIN = re.compile(r"[a-z0-9_-]+", re.ASCII)


def _validate_domain_token(domain: str) -> str:
    """Return ``domain`` unchanged if it is a safe ``[a-z0-9_-]+`` filename token;
    raise ``ValueError`` otherwise (empty, path separator, ``..``, uppercase…)."""
    if not domain or not _SAFE_DOMAIN.fullmatch(domain):
        raise ValueError(f"unsafe tournament domain {domain!r}: expected a [a-z0-9_-]+ token")
    return domain


#: Weather's state file for the paired-gate epoch (RSI PR-3b, ``weather-venue-bar-v3``).
#: Three earlier files are kept as history, NOT read:
#: ``tournament_state_weather.json`` holds 16 rounds scored against our own settler's
#: labels (IC 0.650-0.756, 2026-08-03..09-21); any round in
#: ``tournament_state_weather_venue_v1.json`` was scored on the cell-mean rule; and
#: ``tournament_state_weather_venue_v2.json`` holds the event-rule rounds judged under v2.
#: ``_measured_baseline_ic`` and ``aggregate_rounds`` average every round of a
#: challenger in the state, so reading an older file would set the bar from a
#: discredited label source, average two scoring rules into one mean, or judge v2's
#: rounds (which carry no family matrix) under v3's gates. NOTHING carries the baseline
#: challenger into a new file: the v3 file started empty, and its first weekly round
#: (as_of 2026-09-28T06:51Z) ran without one and exited 0, with no bar to judge against
#: (``NO_BASELINE_BAR``), until the baseline was seeded by hand at 23:00Z that day. The
#: weekly round now REFUSES, rc 1, on a state with no ACTIVE baseline
#: (``scripts/tournament_round.py``, ``baseline_refusal``); the remedy is
#: ``scripts/seed_tournament_challengers.py --domain weather``, or reactivating the
#: inactive one the refusal names. The family re-enters the
#: file free, because its budget is counted from the registry.
WEATHER_VENUE_STATE_PATH = Path("data/research/tournament_state_weather_venue_v3.json")


@dataclass(frozen=True)
class PromotionBar:
    """One pre-registered promotion bar (RSI PR-2): every threshold a domain's gates
    read, as ONE committed, versioned value.

    Forward-only. A changed field is a NEW version, never an edit in place: verdicts
    already archived under a version were judged against exactly these fields, and
    ``digest()`` — archived on every verdict and folded into its idempotency key — is
    what lets a reader tell two versions apart after the fact. The text fields are
    part of the identity on purpose: what the bar claims (``edge_claim``), what it
    may anchor (``anchor``) and what it still lacks (``paired_gate``) are as much the
    registration as the numbers.
    """

    version: str
    ic_delta: float
    streak_required: int
    dsr_floor: float
    min_pred_std: float
    fallback_baseline_ic: float | None
    basis: str
    edge_claim: str
    anchor: str
    paired_gate: str

    def digest(self) -> str:
        """First 16 hex of sha256 over the sorted-key JSON of EVERY field."""
        payload = json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode()).hexdigest()[:16]


#: weather-venue-bar-v1. ONE delta feeds the lead streak, the soft human-review flag
#: and the strict auto-promotion gate. Until this bar the streak and the soft flag
#: read the class's 0.003 while the strict gate read the base 0.02, so a challenger
#: could hold a four-round "lead" and the soft flag while the strict gate rejected
#: it at ``mean_ic_below_bar``. 0.02 is the value the strict gate already applied,
#: so the strict gate does not move and the streak and soft flag can only tighten
#: (ic > bar+0.02 implies ic > bar+0.003). No static fallback: the old 0.80 came
#: from the retired jsonl label regime, and with no scored baseline round there is
#: no bar at all (``NO_BASELINE_BAR``, archived INSUFFICIENT).
#:
#: Superseded by :data:`WEATHER_PROMOTION_BAR_V2` and kept unchanged: a verdict archived
#: while v1 was in force carries this bar's digest, and this constant is the registration
#: that digest identifies (``WEATHER_PROMOTION_BAR_V1.digest()`` recomputes it).
WEATHER_PROMOTION_BAR_V1 = PromotionBar(
    version="weather-venue-bar-v1",
    ic_delta=0.02,
    streak_required=4,
    dsr_floor=0.6,
    min_pred_std=0.05,
    fallback_baseline_ic=None,
    basis=(
        "ic = 1 - leg Brier vs venue verdict; bar = mean ic of the single venue-scored baseline"
    ),
    edge_claim="beats_incumbent_only: not evidence of edge over the venue",
    anchor=(
        "not M4-countable: ADR-026 'The four preconditions (R1-R4)' voids it until weather "
        "R2 PASS; R2 is measured by docs/adr/026-r2-weather.sql (scorecard row: #2318)"
    ),
    paired_gate="absent: shadow promotion refused until RSI PR-3b",
)

#: weather-venue-bar-v2 (RSI PR-3a). v1 with the scoring basis changed and every
#: threshold unchanged: ``ic`` is 1 - the event-weighted mean cell Brier and a round's
#: ``n_observations`` counts events, not cells
#: (:func:`sibyl.research.weather_fitness.score_round_for_weather_venue`). The event
#: term keeps the per-leg [0, 1] scale, so ``ic_delta`` 0.02 is still a difference in
#: mean cell Brier; on production the incumbent's Brier moved from 0.1973 (cell mean)
#: to 0.2015 (event rule) — gmk, read-only, 2026-09-24 23:15:31Z. Its rounds live in
#: their own state file (:data:`WEATHER_VENUE_STATE_PATH`), so no mean mixes the two
#: rules.
WEATHER_PROMOTION_BAR_V2 = PromotionBar(
    version="weather-venue-bar-v2",
    ic_delta=0.02,
    streak_required=4,
    dsr_floor=0.6,
    min_pred_std=0.05,
    fallback_baseline_ic=None,
    basis=(
        "ic = 1 - event-weighted mean cell Brier vs venue verdict; n_observations = events; "
        "bar = mean ic of the single venue-scored baseline"
    ),
    edge_claim="beats_incumbent_only: not evidence of edge over the venue",
    anchor=(
        "not M4-countable: ADR-026 'The four preconditions (R1-R4)' voids it until weather "
        "R2 PASS; R2 is measured by docs/adr/026-r2-weather.sql (scorecard row: #2318)"
    ),
    paired_gate="absent: shadow promotion refused until RSI PR-3b",
)

#: The paired gate's thresholds (``weather_paired_gate.PAIRED_GATE_V1``) under the bar
#: that names them, looked up by the digest the bar's ``paired_gate`` text carries.
#: A bar that names none (v1, v2) keeps the ``PAIRED_GATE_ABSENT`` latch.
_PAIRED_GATE_SPECS: dict[str, PairedGateSpec] = {PAIRED_GATE_V1.digest(): PAIRED_GATE_V1}

#: weather-venue-bar-v3 (RSI PR-3b): the paired, event-level gate replaces the latch.
#: The streak is 3 rounds of the PAIRED gate (G3), not the base lead over every other
#: challenger, which at most one of twelve correlated θ can hold in a round (D2).
#: ``PromotionBar``'s schema is unchanged, so v1's and v2's digests are too: the whole
#: ``PairedGateSpec`` enters v3's identity through its digest in ``paired_gate``. The
#: text also says what the base gates do NOT guard (FOLD 10).
WEATHER_PROMOTION_BAR_V3 = PromotionBar(
    version="weather-venue-bar-v3",
    ic_delta=0.02,
    streak_required=3,
    dsr_floor=0.6,
    min_pred_std=0.05,
    fallback_baseline_ic=None,
    basis=(
        "ic = 1 - event-weighted mean cell Brier vs venue verdict; n_observations = events; "
        "bar = mean ic of the single venue-scored baseline; dsr_floor NON-DISCRIMINATING on "
        "the 1-Brier basis (measured 2026-09-25T20:31:08Z: the identity passes at 0.9534); "
        "mean_ic gate unpaired, binds on matched rounds only"
    ),
    edge_claim="beats_incumbent_only: not evidence of edge over the venue",
    anchor=(
        "not M4-countable: ADR-026 'The four preconditions (R1-R4)' voids it until weather "
        "R2 PASS; R2 is measured by docs/adr/026-r2-weather.sql (scorecard row: #2318)"
    ),
    paired_gate=(
        f"{PAIRED_GATE_V1.version}:{PAIRED_GATE_V1.digest()}: the paired, K-corrected lower "
        "bound (G2) is the ONLY edge and multiplicity guard; shadow promotion only"
    ),
)

#: weather-venue-bar-v4 (ADR-026 "Amendment 2026-10-19"): NOT REGISTERED and NOT IN FORCE.
#: The comparator is the VENUE at the decision-time tradable touch, net of the whole-cent
#: taker fee; the statistic is per-event net P&L in cents of the event's one position
#: (``weather_venue_bar``). ``PromotionBar``'s schema is unchanged, so v1-v3's digests are
#: too: the gate's thresholds enter through ``VENUE_PNL_GATE_V1``'s digest in
#: ``paired_gate``, as v3 names ``PAIRED_GATE_V1``. That spec is NOT in
#: ``_PAIRED_GATE_SPECS``, so a WeatherTournament handed this bar keeps the
#: ``PAIRED_GATE_ABSENT`` latch: nothing promotes through it by accident. The base IC
#: fields are zeroed because no base gate reads a Brier against the venue under v4.
#: Registration waits for the whole build list (``weather_venue_spec.registration_blockers``).
WEATHER_PROMOTION_BAR_V4 = PromotionBar(
    version="weather-venue-bar-v4",
    ic_delta=0.0,
    streak_required=1,
    dsr_floor=0.0,
    min_pred_std=0.0,
    fallback_baseline_ic=None,
    basis=(
        "G = per-event net P&L in cents of the event's ONE position at the decision-time "
        "tradable touch (YES at the ask, NO at 100 - bid), whole-cent taker fee, 1 contract; "
        "the venue scores 0; the base IC gates do not apply"
    ),
    edge_claim=EDGE_CLAIM_V4,
    anchor=(
        "not registered, earns no v1.1.1 credit (ADR-026 Amendment 2026-10-19): a PASS opens "
        "a shadow paper book and look-1, never an incumbent flip; venue_edge is per-theta, "
        "written only by a confirmed look-1"
    ),
    paired_gate=(
        f"{VENUE_PNL_GATE_V1.version}:{VENUE_PNL_GATE_V1.digest()}: BOTH the date-cluster "
        "bootstrap-t and the empirical-Bernstein range bound on date sums must exceed 0 at "
        "ONE pooled look; selection only, unconfirmed"
    ),
)

#: The weather bar in force. Bar v3, by name: bar v4 is not registered.
WEATHER_PROMOTION_BAR = WEATHER_PROMOTION_BAR_V3


def paired_gate_spec(bar: PromotionBar) -> PairedGateSpec | None:
    """The paired gate ``bar`` names, or None when it names none (the latch holds)."""
    head = bar.paired_gate.split(":", 2)
    if len(head) < 2:
        return None
    spec = _PAIRED_GATE_SPECS.get(head[1])
    return spec if spec is not None and spec.version == head[0] else None


def default_state_path(domain: str) -> Path:
    """Per-domain default state file. Equities keeps its legacy path; weather
    starts a fresh epoch (see :data:`WEATHER_VENUE_STATE_PATH`)."""
    _validate_domain_token(domain)
    if domain == "equities":
        return DEFAULT_STATE_PATH
    if domain == "weather":
        return WEATHER_VENUE_STATE_PATH
    return Path(f"data/research/tournament_state_{domain}.json")


def default_leaderboard_path(domain: str) -> Path:
    """Per-domain default leaderboard file, mirroring :func:`default_state_path`.

    Equities keeps the legacy bare ``tournament_leaderboard.json`` — the path the
    research-digest readers (``digest_renderer``, ``weekly_lessons_synthesis``)
    hardcode. Every other domain gets ``tournament_leaderboard_{domain}.json`` so
    two tournaments can never overwrite one shared file (the last-writer-wins
    trap: a second domain that copied ``write_leaderboard(board, <bare path>)``
    would silently clobber the equities board).
    """
    _validate_domain_token(domain)
    if domain == "equities":
        return DEFAULT_LEADERBOARD_PATH
    return Path(f"data/research/tournament_leaderboard_{domain}.json")


class ReasonCode(StrEnum):
    """Stable identity for a rejection/promotion rule (#2005).

    The archive keys idempotency on the REASON, and until now that meant
    normalising a human-readable f-string: a prefix allowlist plus a
    numeric-collapsing regex inferring identity from display text. That
    inference missed four families across three review passes --
    ``backtest_gate_error`` (round 1), the SIGN on ``mean_ic``/``ci_low`` and
    the categorical tail of ``backtest_gate_hold`` (round 2), then
    ``degenerate: pred_std`` and the ADR-016 posterior floor, found only by
    reading source. Enumerating by hand does not converge.

    A code is declared AT the emission site, so a new rule cannot silently
    inherit another's identity, and rewording a message cannot change a key.
    """

    NO_MEAN_IC = "no_mean_ic"
    #: No bar could be resolved at all — distinct from MEAN_IC_BELOW_BAR, which
    #: asserts a comparison actually happened. Collapsing the two would record a
    #: measurement that was never taken.
    NO_BASELINE_BAR = "no_baseline_bar"
    MEAN_IC_BELOW_BAR = "mean_ic_below_bar"
    STREAK_BELOW_REQUIRED = "streak_below_required"
    DSR_BELOW_FLOOR = "dsr_below_floor"
    DSR_UNCOMPUTABLE = "dsr_uncomputable"
    PRED_STD_DEGENERATE = "pred_std_degenerate"
    POSTERIOR_FLOOR = "posterior_floor"
    LOST_TO_BASELINE = "lost_to_baseline"
    BASELINE_NOT_A_CANDIDATE = "baseline_not_a_candidate"
    INCUMBENT_SELF_PROMOTION = "incumbent_self_promotion"
    ALREADY_SHADOW = "already_shadow"
    STRICT_GATES_PASS = "strict_gates_pass"
    #: Every strict gate passed, and promotion is REFUSED anyway because the gate
    #: that makes a pass meaningful does not exist yet (weather: the paired,
    #: event-level gate of RSI PR-3b). Archived INSUFFICIENT, never PASS or FAIL.
    PAIRED_GATE_ABSENT = "paired_gate_absent"
    #: RSI PR-3b's paired gate (``weather_paired_gate``). Each value is that module's
    #: code string, pinned by a test, so the pure module needs no import of this one.
    PAIRED_MISSING = "paired_missing"
    #: A paired streak still accumulating (F5): every counted round passed, fewer than the
    #: bar's. INSUFFICIENT; a streak BROKEN by a failing round stays STREAK_BELOW_REQUIRED.
    PAIRED_STREAK_INCOMPLETE = "paired_streak_incomplete"
    ROUND_TOO_SMALL = "round_too_small"
    PAIRED_LB_BELOW_DELTA = "paired_lb_below_delta"
    FAMILY_COUNT_UNREADABLE = "family_count_unreadable"
    EVIDENCE_FLOOR_UNMET = "evidence_floor_unmet"
    EVENT_RECORDS_DISAGREE = "event_records_disagree"
    CLIMATOLOGY_FLOOR = "climatology_floor"
    R2_NOT_PASS = "r2_not_pass"
    R2_UNMEASURED = "r2_unmeasured"
    #: Every gate passed, and another passer of the same run was promoted instead:
    #: at most one weather promotion per run (D3). INSUFFICIENT.
    NOT_SELECTED = "not_selected"
    #: RSI S3-pre, weather only (tau's freeze ruling on the S3 design, v3.1 F1-F3). Every
    #: code below is decided BEFORE the ranking and is INSUFFICIENT: no judgement on the
    #: challenger. The shadow tier holds a θ whose single pre-registered look-1 is in
    #: flight; no new θ enters shadow until the canary empties the tier.
    SHADOW_OCCUPIED = "shadow_occupied"
    #: The registry could not be read (the shadow tier, or a passer's status): no
    #: promotion on an unknown (fail-closed).
    REGISTRY_UNREADABLE = "registry_unreadable"
    #: The passer is not ``experimental`` (paper_active, production, deprecated, ...):
    #: an auto-promote to shadow_production moves only an experimental θ.
    NOT_EXPERIMENTAL = "not_experimental"
    #: RSI S3a-1 (b), weather only: the flip itself is CONDITIONAL
    #: (``ModelRegistry.transition``). Refused when, at the write, the θ is no longer
    #: ``experimental`` at the version read, or the shadow tier is held (a status change or
    #: a concurrent writer after the reads above). Nothing moved. INSUFFICIENT.
    TRANSITION_REFUSED = "transition_refused"
    #: The pre-registration write failed inside the flip's transaction, so the flip rolled
    #: back with it: the θ stays experimental and is retried next round. INSUFFICIENT.
    PREREGISTRATION_FAILED = "preregistration_failed"
    #: The flip's write itself failed: an outage, a lost connection, 072 not yet applied
    #: (undefined_table). Infrastructure, never a judgement: nothing moved, INSUFFICIENT
    #: (the base loop's untyped "registry.promote failed" archives FAIL, a false verdict on
    #: a θ that PASSED the gate). A unique violation stays TRANSITION_REFUSED.
    REGISTRY_WRITE_FAILED = "registry_write_failed"
    PAIRED_GATE_PASS = "paired_gate_pass"
    BACKTEST_GATE_HOLD = "backtest_gate_hold"
    BACKTEST_GATE_PASS = "backtest_gate_pass"
    BACKTEST_GATE_ERROR = "backtest_gate_error"
    BACKTEST_GATE_SKIPPED = "backtest_gate_skipped"
    ADR005_HOLD = "adr005_hold"
    ADR005_EVAL_ERROR = "adr005_eval_error"
    SPEC_ERROR = "spec_error"
    REGISTER_ERROR = "register_error"
    REGISTRY_PROMOTE_FAILED = "registry_promote_failed"
    ARTIFACT_REGISTERED = "artifact_registered"
    ARTIFACT_ALREADY_REGISTERED = "artifact_already_registered"


class Reason(str):
    """A reason string that CARRIES its stable code.

    Deliberately a ``str`` subclass. Every existing consumer -- logs, the
    ``reason_code`` column, ``AutoPromoteDecision.reason`` comparisons, the
    ``== BASELINE_REASON`` check -- keeps working untouched, so this is not a
    breaking refactor of ~20 emission sites and their readers. What it adds is
    ``.code``: an identity declared where the rejection is decided rather than
    reverse-engineered from display text downstream.

    ``DSR_UNCOMPUTABLE`` is a SEPARATE code from ``DSR_BELOW_FLOOR`` on purpose:
    "could not be computed" and "computed and too low" are different causal
    stories, and collapsing them would destroy a distinction the archive exists
    to record. That was decided by argument in an earlier review; here it is
    decided by construction.

    TWO TRAPS, both deliberate, both load-bearing on the ``str`` inheritance
    that makes this non-breaking (panel #2020 flagged both; neither is fixed by
    overriding, because the override would destroy the compatibility that is
    this class's entire reason to exist):

    1. ``==`` and ``hash`` are ``str``'s, so two DIFFERENT codes sharing detail
       text compare equal and collapse to one entry in a ``set``/``dict``.
       Overriding ``__eq__`` would break ``decision.reason == BASELINE_REASON``.
       So: NEVER key a container on a ``Reason``. Key on ``reason.code``.
    2. Every ``str`` operation returning a new object -- ``.strip()``, ``+``,
       slicing, an f-string -- yields a plain ``str`` and DROPS ``.code``,
       after which the key path silently falls back to the legacy normaliser
       and produces a DIFFERENT key for the same rule, forking the archive.
       No live path does this today (emission goes straight to ``_verdict_key``
       with no string op between), and ``test_reason_code_survives_to_the_key``
       pins that. Do not insert one.

    ``.code`` DOES survive ``pickle``, ``copy`` and ``deepcopy`` (3.11+ restores
    slot state after ``__getnewargs__``); that was measured, not assumed.
    """

    __slots__ = ("code",)

    def __new__(cls, code: ReasonCode, detail: str = "") -> Reason:
        obj = super().__new__(cls, detail or code.value)
        obj.code = code  # type: ignore[attr-defined]
        return obj


@dataclass
class ChallengerSpec:
    """Spec for one v7 variant. Inherits v7 base; only mutations differ."""

    name: str  # e.g., "v7-mom12-no-decay"
    parent_model_id: str = "equities_v7"
    feature_subset: list[str] | None = None  # None = inherit all v7 features
    feature_additions: list[str] = field(default_factory=list)
    # Approach C-A: pointwise {name, formula} features computed in the shared
    # builder (train==score). Each name also joins the trainer allowlist. Empty
    # for every non-formula challenger (the common case). Validated at emission
    # (formula_features.validate_pointwise_formula); flag-gated.
    formula_features: list[dict[str, str]] = field(default_factory=list)
    hyperparams: dict[str, Any] = field(default_factory=dict)
    source_ticket_id: int | None = None  # HYPOTHESIS ticket that spawned this
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    notes: str = ""
    # Free-form tags. ``dl_expert`` is load-bearing (D2): auto_promote_eligible
    # gates challengers tagged "dl_expert" behind the ADR-005 §5 preconditions
    # (≥5 DL experts in registry + sufficient settlement signal) before flipping
    # them to shadow_production. Plain LightGBM/XGBoost challengers carry an empty
    # list and are unaffected.
    tags: list[str] = field(default_factory=list)
    # Per-challenger inference path (plan item #2). When set, the binary
    # scorer only consumes validator_outcome rows whose ``model_id``
    # matches this string — so each challenger scores its *own*
    # predictions instead of every prediction in the domain. Leaving it
    # None preserves the legacy "all-outcomes" behavior used by baseline
    # specs from ``seed_tournament_challengers.py``.
    model_id_filter: str | None = None
    # RSI PR-4, weather only: the executable challenger. ``predictor`` is the family
    # and its θ, and ``predictor_digest`` their identity (weather_predictor). The
    # tournament, never the caller, stamps ``registered_at``
    # (WeatherTournament.register_challenger), so a round can tell which events were
    # forward of θ. All three stay None for every other domain and for the weather
    # baseline.
    predictor: dict[str, Any] | None = None
    predictor_digest: str | None = None
    registered_at: str | None = None

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("ChallengerSpec.name is required")
        # Allow underscores, hyphens, alphanumerics — matches the model_id convention
        if not all(c.isalnum() or c in "-_" for c in self.name):
            raise ValueError(f"invalid challenger name: {self.name!r}")


@dataclass
class RoundResult:
    """One walk-forward round for one challenger."""

    challenger_name: str
    round_at: str  # ISO timestamp (round date)
    ic: float | None  # Spearman rank IC; None if degenerate input
    n_observations: int
    n_tickers: int
    cohort_label: str = ""  # e.g., "2026-Q1", "earnings-week"
    notes: str = ""
    # Degeneracy signal (D2-guard): population std of the challenger's
    # predicted probabilities over the round window. A hollow/saturated
    # expert pins every prediction near a constant (typically ~0.5) and
    # scores a *deceptively good* Brier IC of ~0.75 — so IC alone cannot
    # detect it. None for rounds where the metric wasn't computed
    # (insufficient data, legacy rows). See ``is_auto_promotable``.
    pred_std: float | None = None
    # |distinct preds| / n_observations — except weather, whose n_observations counts
    # events: there it is over the scored cells (weather_fitness).
    pred_distinct_frac: float | None = None
    # Forward-label horizon (trading days) for this round, so the leaderboard
    # can de-inflate the DSR for cross-round label overlap. None for
    # rounds/domains that don't set it (-> leaderboard falls back to the raw
    # valid-round count, which still fixes the ticker-count bug).
    label_horizon_days: int | None = None
    # sha256 (truncated) of the SORTED set of tickers that actually entered this
    # round's IC — the cohort the scorer materialized, NOT the input universe. Two
    # models scored at the same rebalance produce the SAME hash iff they scored the
    # identical cohort, which is exactly the pairing key the live-confirmation gate
    # (scoreboard_pairs.paired_comparison) requires: identical units or drop. None
    # when no cohort was scored (ic is None).
    universe_hash: str | None = None
    # RSI PR-4, weather only. On a predictor challenger's SCORED round, the registered
    # θ's digest, so a replay can show that one θ scored every counted round.
    # ``paired`` holds the challenger and the baseline scored on the SAME events of
    # one population load:
    # {"baseline_brier", "events": [[event_key, b_base, b_ch, n_cells]]}.
    # These are the pairs RSI PR-3b's gate bootstraps. Both are None on every other
    # round, the baseline's included.
    predictor_digest: str | None = None
    paired: dict[str, Any] | None = None


@dataclass
class LeaderboardEntry:
    """Aggregated multi-round metrics per challenger."""

    challenger_name: str
    n_rounds: int
    mean_ic: float | None
    std_ic: float | None
    ic_ir: float | None  # mean_ic / std_ic (Sharpe-like)
    deflated_sharpe: float | None  # DSR-adjusted, see deflated_sharpe_ratio()
    last_ic: float | None
    consecutive_lead_rounds: int
    eligible_for_shadow_soak: bool
    last_updated: str
    # P2-3: surface the HYPOTHESIS ticket that spawned this challenger
    # so operators can trace a winning entry back to its synthesis
    # lesson. None for legacy / hand-registered challengers.
    source_ticket_id: int | None = None
    # D2-guard: mean per-round prediction std (degeneracy signal). A
    # positively-measured value below ``AUTO_PROMOTE_MIN_PRED_STD`` blocks
    # auto-promotion of a hollow expert whose Brier IC looks fine. None =
    # not measured (legacy/insufficient data) → does not block.
    pred_std: float | None = None


@dataclass
class AutoPromoteDecision:
    """Outcome of one strict-gate auto-promote check."""

    challenger_name: str
    model_id: str | None
    promoted: bool
    reason: str  # rejection rule, or "auto:strict_gates" on pass
    #: The registry version the weather flip was BOUND to (the version the loop read,
    #: ``_flip_to_shadow``), carried by the trial the flip froze and by this promotion's
    #: verdict: the M4 chain's identity. None for a rejection. Weather-only by
    #: construction: only ``WeatherTournament._flip_to_shadow`` fills the flip's identity,
    #: and only its ``_verdict_detail`` archives the stamps.
    model_version: int | None = None
    #: The id of the live trial THIS flip created (``promotion_trial_registry.trial_id``,
    #: the pre-registration's own ``RETURNING``; on the PG registry, inside the flip's own
    #: transaction): M4 binds a promotion to that trial, so one registered later, or an
    #: earlier flip's (a conflict), is never borrowed. None for a rejection, a conflict,
    #: or when no trial was frozen.
    trial_id: int | None = None


# ---------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------


def deflated_sharpe_ratio(
    sample_sharpe: float,
    n_observations: int,
    n_trials: int,
    skew: float = 0.0,
    kurtosis: float = 3.0,
) -> float:
    """Bailey & Lopez de Prado (2014) Deflated Sharpe Ratio.

    Penalizes the best-of-N-trials selection bias. Returns the
    probability that the *true* Sharpe exceeds 0 given the observed
    sample Sharpe and the trial count. Rule of thumb: DSR < 0.5 is
    "selection bias eats this", DSR > 0.95 is "real signal".

    Pure Python (no scipy) so it stays in the festina/research layer
    without bumping the layer's dependency footprint.
    """
    if n_observations < 2 or n_trials < 1:
        return 0.0
    # Expected max-of-N standard normals (Bailey & López de Prado eq. 6).
    # Approximation: sqrt(2 ln N) - (gamma + ln ln N) / (2 sqrt(2 ln N))
    if n_trials == 1:
        sr_zero = 0.0
    else:
        ln_n = math.log(n_trials)
        gamma = 0.5772156649  # Euler-Mascheroni
        denom = 2.0 * math.sqrt(2.0 * ln_n) if ln_n > 0 else 1.0
        sr_zero = math.sqrt(2.0 * ln_n) - (gamma + math.log(max(ln_n, 1e-9))) / denom
    # Variance of the sharpe estimator (eq. 7), w/ skew + kurtosis correction
    var_sr = (1.0 - skew * sample_sharpe + (kurtosis - 1) / 4.0 * sample_sharpe**2) / (
        n_observations - 1
    )
    # NaN-BLIND GUARDS (panel #2020, confirmed reachable). `var_sr <= 0` is
    # False for NaN, so a non-finite sample_sharpe used to fall through to
    # erfc and return NaN -- and NaN then PASSED the promotion gate, because
    # `nan < dsr_floor` is also False. The fail direction was OPEN on a gate
    # whose entire job is to refuse. Reachable: one NaN daily return makes
    # statistics.stdev NaN, `std <= 0` is NaN-blind too, so per_period_sharpe
    # returns NaN and it arrives here. Refuse non-finite input up front and
    # never emit a non-finite DSR -- 0.0 is the conservative pole (reject).
    if not math.isfinite(sample_sharpe):
        return 0.0
    if not math.isfinite(var_sr) or var_sr <= 0:
        return 1.0 if sample_sharpe > sr_zero else 0.0
    z = (sample_sharpe - sr_zero) / math.sqrt(var_sr)
    # Standard normal CDF via erfc (no scipy needed)
    result = 0.5 * math.erfc(-z / math.sqrt(2.0))
    return result if math.isfinite(result) else 0.0


def compute_round_ic(predictions: list[float], realized: list[float]) -> tuple[float | None, int]:
    """Spearman rank IC + observation count for a single round."""
    if len(predictions) != len(realized):
        raise ValueError(
            f"length mismatch: predictions={len(predictions)} realized={len(realized)}"
        )
    return rank_correlation(predictions, realized), len(predictions)


def aggregate_rounds(rounds: list[RoundResult]) -> tuple[float | None, float | None, float | None]:
    """Compute (mean_ic, std_ic, ic_ir) over a list of rounds.

    Skips rounds with `ic is None` (degenerate). Returns all-None if
    fewer than 2 valid rounds remain.
    """
    valid = [r.ic for r in rounds if r.ic is not None]
    if len(valid) < 2:
        return (None, None, None)
    mean_ic = statistics.fmean(valid)
    std_ic = statistics.stdev(valid)
    ic_ir = mean_ic / std_ic if std_ic > 0 else None
    return mean_ic, std_ic, ic_ir


# ---------------------------------------------------------------------
# Tournament state persistence
# ---------------------------------------------------------------------


@dataclass
class TournamentState:
    """JSON-persisted state. One file per tournament instance."""

    challengers: dict[str, dict[str, Any]] = field(default_factory=dict)
    rounds: list[dict[str, Any]] = field(default_factory=list)
    last_updated: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    schema_version: int = 1
    # Monotonic count of distinct challengers ever registered; never decremented
    # on prune. RETAINED for reporting/history. As of #58 it NO LONGER drives the
    # DSR/Šidák multiple-testing count (that all-time count grew unbounded → an
    # un-promotability ratchet); ``Tournament._effective_n_trials`` now corrects
    # for the concurrent active roster instead.
    cumulative_trials: int = 0
    #: RSI PR-3b: the weather family matrix of each round, by ``round_at`` (FOLD 6;
    #: ``weather_paired_gate.FamilyMatrix``). Written only when non-empty, so every
    #: other domain's state file stays byte-identical.
    family_matrices: dict[str, dict[str, Any]] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> TournamentState:
        if not path.exists():
            return cls()
        raw = json.loads(path.read_text())
        return cls(
            challengers=raw.get("challengers", {}),
            rounds=raw.get("rounds", []),
            last_updated=raw.get("last_updated", datetime.now(UTC).isoformat()),
            schema_version=raw.get("schema_version", 1),
            cumulative_trials=raw.get("cumulative_trials", 0),
            family_matrices=raw.get("family_matrices", {}),
        )

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.last_updated = datetime.now(UTC).isoformat()
        payload = asdict(self)
        if not payload["family_matrices"]:
            del payload["family_matrices"]
        # Atomic write via rename
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2, default=str))
        tmp.rename(path)


# ---------------------------------------------------------------------
# ADR-021 two-stage entry gate — challenger artifact registration (T3)
# ---------------------------------------------------------------------


#: RSI PR-4's fields. They are persisted only when SET, so every other domain's state
#: file, and a weather baseline's entry, stays byte-identical to what it was before
#: them. Loaders take a record with or without them (dataclass defaults are None).
_OMIT_WHEN_NONE_SPEC = ("predictor", "predictor_digest", "registered_at")
_OMIT_WHEN_NONE_ROUND = ("predictor_digest", "paired")


def spec_record(spec: ChallengerSpec) -> dict[str, Any]:
    """``asdict(spec)`` without RSI PR-4's fields where they are None."""
    return {k: v for k, v in asdict(spec).items() if not (k in _OMIT_WHEN_NONE_SPEC and v is None)}


def round_record(result: RoundResult) -> dict[str, Any]:
    """``asdict(result)`` without RSI PR-4's fields where they are None."""
    return {
        k: v for k, v in asdict(result).items() if not (k in _OMIT_WHEN_NONE_ROUND and v is None)
    }


def _challenger_spec_from_dict(stored: dict[str, Any]) -> ChallengerSpec:
    """Rebuild a :class:`ChallengerSpec` from its persisted dict.

    ``register_challenger`` stores ``spec_record(spec) | {"active": True}``, so drop
    any key that isn't a spec field (e.g. ``active``) before reconstructing.
    """
    names = {f.name for f in fields(ChallengerSpec)}
    return ChallengerSpec(**{k: v for k, v in stored.items() if k in names})


def _train_and_register_full_data(spec: ChallengerSpec, model_id: str, registry: Any) -> None:
    """Train the SHIPPED challenger artifact on ALL available history and register it.

    T3 (ADR-021 flywheel transmission): a gate-confirmed winner must have a
    registered ModelEntry before ``registry.promote`` has anything to flip to
    shadow. The artifact trained here is FULL-DATA (``data_end_date=None``) — the
    fold variants under ``models/_gate/`` are deliberately embargoed and must
    NEVER be the shipped model. Writes ``models/<model_id>/`` then registers an
    ``experimental`` entry keyed by the challenger's own ``model_id`` (never the
    parent). Raises on any failure so the caller fails CLOSED (never promotes an
    unregistered artifact).
    """
    from sibyl.domains.equities.challenger_trainer import train_challenger_model
    from sibyl.models.registry import ModelEntry

    output_dir = Path("models") / model_id
    train_challenger_model(
        spec=spec,
        parent_model_dir="models/equities_v7",
        output_dir=str(output_dir),
        data_dir="data/equities",
        data_end_date=None,  # FULL history — the shipped artifact, NOT a fold variant
    )
    features: list[str] = []
    feature_path = output_dir / "feature_names.json"
    if feature_path.exists():
        features = json.loads(feature_path.read_text())
    now = datetime.now(UTC).isoformat()
    registry.register(
        ModelEntry(
            model_id=model_id,
            domain="equities",
            version=1,
            path=str(output_dir),
            status="experimental",
            trained_at=now,
            registered_at=now,
            n_features=len(features),
            features=features,
            description=(
                f"flywheel challenger {model_id} — full-data retrain, "
                "backtest-gate-confirmed (ADR-021 T3)"
            ),
            parent_version=(spec.parent_model_id or None),
        )
    )


#: The domains whose shadow flip happens in THIS module (``auto_promote_eligible``), and
#: the incumbent each freezes into its live-gate trial when the challenger's spec names no
#: parent (:meth:`Tournament._pre_register_live_trial`). Weather's is the family's parent,
#: ``weather_predictor.PARENT_MODEL_ID`` (a test pins the two equal; importing it here
#: would be circular).
_LIVE_TRIAL_FALLBACK_INCUMBENT: dict[str, str] = {
    "crypto": "crypto_v16b",
    "weather": "weather_v2",
}


# ---------------------------------------------------------------------
# Tournament class
# ---------------------------------------------------------------------


class Tournament:
    """Generic challenger tournament — domain-agnostic harness.

    Backed by a single JSON file at ``state_path``. No DB tables added
    (so no extra migrations) — promotion-relevant rows go to
    ``model_registry.json`` via the existing registry once a challenger
    graduates to shadow_production.

    Field naming is historic: ``baseline_ic`` / ``mean_ic`` etc. literally
    just hold metric values (Spearman rank IC for equities, but a Brier
    score or AUC could be plugged in for other domains). The numbers are
    higher-is-better; domains whose natural metric is lower-is-better
    (e.g. Brier) should pass the negated value or use a transform like
    ``1 - brier`` so the existing comparison logic still applies.

    Per-domain subclasses (:class:`EquityTournament`, :class:`CryptoTournament`)
    fill in domain + baseline + state path defaults. Use
    :class:`Tournament` directly only when you want to override every
    parameter.

    Workflow per round (driven by ``scripts/tournament_rank.py`` cron):
        1. Domain backtester runs each challenger's spec against the
           week's walk-forward fold.
        2. Per challenger, caller invokes ``record_round()`` with the
           computed metric value.
        3. Caller invokes ``compute_leaderboard()`` to write JSON +
           identify promotion-eligible challengers.
    """

    # Whether the static ``baseline_ic`` is a trustworthy auto-PRUNE threshold
    # absent a measured baseline challenger. False by default (conservative — a
    # new domain must not auto-deactivate challengers against an unverified
    # constant). The binary-domain subclasses leave it False — their ``1−Brier``
    # constants (0.55–0.80) sit far above live skill and would over-prune
    # (re-audit 2026-06-10). ``EquityTournament`` DERIVES it from whether its bar
    # resolved with provenance; it is no longer a hand-set literal, because a
    # hand-set ``True`` kept vouching for ``0.139`` for four months after ADR-028
    # retired the measurement. Promotion gating uses ``_baseline_reference_ic()``.
    #
    # Exposed as a PROPERTY so a subclass can derive it. A plain class attribute
    # can only be overridden by another constant, which is the shape that let a
    # hand-set ``True`` outlive the number it vouched for.
    _STATIC_BASELINE_RELIABLE: bool = False

    #: Whether the promote loop's own status read FAILS OPEN (a ``registry.get`` that
    #: raises is treated as registered, and the candidate is promoted). True here: every
    #: domain keeps that behaviour (``test_registry_get_raising_fails_open``).
    #: ``WeatherTournament`` sets it False (RSI S3-pre round 2): for weather a read that
    #: fails withholds (``REGISTRY_UNREADABLE``), loudly.
    _STATUS_READ_FAILS_OPEN: bool = True

    @_InstanceOnlyFlag
    def STATIC_BASELINE_RELIABLE(self) -> bool:  # noqa: N802 — long-standing public name
        return self._STATIC_BASELINE_RELIABLE

    def __init__(
        self,
        *,
        domain: str = "equities",
        state_path: Path | str | None = None,
        baseline_ic: float | None = None,
        promotion_ic_delta: float = 0.01,
        promotion_streak_required: int = 4,
        max_active: int = MAX_ACTIVE_CHALLENGERS,
    ) -> None:
        if not domain:
            raise ValueError("Tournament.domain is required (cannot be empty)")
        self.domain = domain
        self.state_path = Path(state_path) if state_path is not None else default_state_path(domain)
        self.baseline_ic = baseline_ic
        self.promotion_ic_delta = promotion_ic_delta
        self.promotion_streak_required = promotion_streak_required
        self.max_active = max_active
        self.state = TournamentState.load(self.state_path)

    # ---- spec management ---------------------------------------------

    def register_challenger(self, spec: ChallengerSpec) -> None:
        """Add a challenger; raise if already exists or capacity exceeded."""
        if spec.name in self.state.challengers:
            raise ValueError(f"challenger {spec.name!r} already registered")
        active = sum(1 for c in self.state.challengers.values() if c.get("active", True))
        if active >= self.max_active:
            raise ValueError(
                f"max_active={self.max_active} challengers already registered "
                f"(use deactivate first or raise the cap)"
            )
        # Monotonic multiple-testing count: bootstrap legacy state from the
        # current dict size, then count this registration if the name is new.
        self.state.cumulative_trials = max(
            self.state.cumulative_trials, len(self.state.challengers)
        )
        if spec.name not in self.state.challengers:
            self.state.cumulative_trials += 1
        self.state.challengers[spec.name] = spec_record(spec) | {"active": True}
        self.state.save(self.state_path)
        logger.info("registered challenger %s (active=%d)", spec.name, active + 1)

    def deactivate_challenger(
        self,
        name: str,
        *,
        reason: str = "pruned",
        registry: Any = None,
        _db: Any = None,
    ) -> None:
        """Deactivate a challenger and archive WHY and WHEN.

        Until now this flipped ``active`` and recorded neither, so a pruned loser
        left no trace of the reason or the date — the single most common way a
        negative result vanished.

        ``registry`` is how the archive reaches a database. It is NOT optional in
        practice: the archive refuses the ambient pool, so with neither
        ``registry`` nor ``_db`` the write silently no-ops. An earlier revision
        omitted it here and the deactivation archive was dead on arrival in
        production — a producer that could never fire. ``test_deactivation_
        without_a_registry_or_db_archives_nothing`` pins that failure mode so it
        cannot return silently.

        The flip is the contract; the archive write happens AFTER it and is
        best-effort, so an archive outage can never leave a loser active. Every
        keyword defaults, so existing callers still work.
        """
        if name not in self.state.challengers:
            raise KeyError(name)
        self.state.challengers[name]["active"] = False
        self.state.save(self.state_path)
        logger.info("deactivated challenger %s (%s)", name, reason)
        self._record_verdicts(
            [
                AutoPromoteDecision(
                    challenger_name=name, model_id=None, promoted=False, reason=reason
                )
            ],
            [],
            _db=_db,
            _registry=registry,
            _stage="deactivation",
            _outcome="ABANDONED",
        )

    # Auto-deactivation: a challenger scored in at least this many rounds that
    # is still losing to baseline (no leading streak, mean IC below baseline)
    # has had a fair shot. Pruning it frees a max_active slot so the
    # HYPOTHESIS backlog can register fresh challengers instead of jamming on
    # register_failed:max_active forever (flywheel audit 2026-06-09 #2 — the
    # equities roster sat full at 10/10 with no deactivation policy, blocking
    # 40 queued hypotheses).
    AUTO_DEACTIVATE_MIN_ROUNDS = 4

    def prune_underperformers(
        self,
        *,
        min_rounds: int | None = None,
        protect_names: Iterable[str] = (),
        registry: Any = None,
    ) -> list[str]:
        """Deactivate active challengers that have had a fair shot and lost.

        A challenger is pruned when it has at least ``min_rounds`` scored
        rounds, a consecutive-lead streak of 0, and a mean IC strictly below
        ``baseline_ic`` (it is not beating the production reference and is not
        on a leading streak). The current leaderboard #1 and any
        ``protect_names`` (e.g. a pinned baseline challenger) are never
        pruned, so the board never empties. Returns the deactivated names.
        """
        min_rounds = min_rounds if min_rounds is not None else self.AUTO_DEACTIVATE_MIN_ROUNDS
        # Auto-deactivate only against a TRUSTWORTHY bar. Prefer the measured
        # baseline challenger; absent that, fall back to the static baseline_ic
        # ONLY where it is a real IC threshold (equities v7 = 0.139,
        # STATIC_BASELINE_RELIABLE=True). The binary-domain subclasses store an
        # aspirational ``1−Brier`` constant (crypto 0.75 / economics 0.65; weather
        # has none since weather-venue-bar-v1) that sits far above live skill
        # (~0.51), so pruning against it would wrongly deactivate near-baseline
        # challengers — and prune is wired into the generic weekly round runner
        # for ALL domains (re-audit 2026-06-10). No measured baseline + unreliable static bar →
        # no auto-prune; the max_active cap + manual prune still bound the board.
        if self._measured_baseline_ic() is None and not self.STATIC_BASELINE_RELIABLE:
            logger.info(
                "prune skipped: no measured baseline and static bar (%s) is not a "
                "reliable prune threshold for this domain",
                self.baseline_ic,
            )
            return []
        # A resolvable bar is a PRECONDITION for deactivating anything. Resolve it
        # ONCE, here, rather than per-entry inside the loop: a bar that changed
        # mid-sweep would deactivate challengers against different thresholds and
        # the log would show only the last one. `None` reaching this point means
        # the guard above passed on a measured baseline that has since gone away,
        # or a subclass set STATIC_BASELINE_RELIABLE without a resolvable bar —
        # either way, refusing is the only safe direction. A missed prune costs
        # compute; a wrong prune destroys a challenger's history.
        bar = self._baseline_reference_ic()
        if bar is None:
            logger.error(
                "prune REFUSED for domain=%s: no bar could be resolved (measured "
                "baseline absent and static bar has no provenance). Nothing was "
                "deactivated. This is fail-closed, not a no-op: fix the bar's "
                "provenance before auto-prune can run again.",
                self.domain,
            )
            return []
        leaderboard = self.compute_leaderboard()
        if not leaderboard:
            return []
        protected = set(protect_names)
        protected.add(leaderboard[0].challenger_name)  # keep the best — never empty the board
        pruned: list[str] = []
        for entry in leaderboard:
            if entry.challenger_name in protected:
                continue
            if entry.n_rounds < min_rounds:
                continue  # not enough rounds yet — give it a fair shot
            if entry.consecutive_lead_rounds > 0:
                continue  # currently leading — keep
            if entry.mean_ic is None or entry.mean_ic >= bar:
                continue  # beating (or matching) baseline — keep
            # `registry` is forwarded so the deactivation actually reaches the
            # archive; without it the write silently no-ops (see
            # deactivate_challenger's docstring).
            self.deactivate_challenger(
                entry.challenger_name, reason=Reason(ReasonCode.LOST_TO_BASELINE), registry=registry
            )
            pruned.append(entry.challenger_name)
        if pruned:
            # Stamp the BAR, not just the names. When a bar is later found to
            # have been wrong — which is exactly what ADR-028 did to 0.139 — the
            # only way to answer "which deactivations used the bad bar?" is if
            # the bar travelled with the decision. Names alone cannot be
            # re-adjudicated after the fact.
            logger.info(
                "pruned %d underperforming challenger(s) against bar=%.6f (source=%s): %s",
                len(pruned),
                bar,
                "measured_baseline"
                if self._measured_baseline_ic() is not None
                else self._static_bar_source(),
                pruned,
            )
        return pruned

    def _static_bar_source(self) -> str:
        """Where the static bar came from, for the prune audit trail.

        Overridden by subclasses that resolve their bar from an artifact. The
        base answer is honest about the bar being a constructor argument with no
        provenance attached.
        """
        return "static_constructor_arg"

    def list_challengers(self, *, active_only: bool = True) -> list[ChallengerSpec]:
        out = []
        for raw in self.state.challengers.values():
            if active_only and not raw.get("active", True):
                continue
            spec_kwargs = {k: raw[k] for k in raw if k in ChallengerSpec.__dataclass_fields__}
            out.append(ChallengerSpec(**spec_kwargs))
        return out

    # ---- rounds ------------------------------------------------------

    def record_round(self, result: RoundResult) -> None:
        if result.challenger_name not in self.state.challengers:
            raise KeyError(
                f"unknown challenger {result.challenger_name!r}; call register_challenger() first"
            )
        self.state.rounds.append(round_record(result))
        self.state.save(self.state_path)
        logger.info(
            "recorded round for %s: ic=%s n_obs=%d",
            result.challenger_name,
            f"{result.ic:.4f}" if result.ic is not None else "None",
            result.n_observations,
        )

    def rounds_for(self, challenger_name: str) -> list[RoundResult]:
        return [r for r in self._recorded_rounds(challenger_name) if self._round_counts(r)]

    def _recorded_rounds(self, challenger_name: str) -> list[RoundResult]:
        """Every stored record of the challenger, in recorded order, before any filter."""
        return [
            RoundResult(**{k: r[k] for k in r if k in RoundResult.__dataclass_fields__})
            for r in self.state.rounds
            if r["challenger_name"] == challenger_name
        ]

    def _round_counts(self, result: RoundResult) -> bool:
        """Whether a recorded round is evidence about its challenger at all.

        Every round counts here. ``WeatherTournament`` excludes a predictor
        challenger's rounds from before its registration and scored rounds under
        another θ's digest (RSI PR-4). This method, not ``record_round``, is what the
        mean and the streak consult, so a round written into the state file by hand
        is judged the same way.
        """
        return True

    # ---- multiple-testing count (#58, supersedes the #35 ratchet) -----

    def _effective_n_trials(self, concurrent: int) -> int:
        """``n_trials`` for the DSR deflation / posterior-Šidák correction =
        the CONCURRENT count of hypotheses being tested against the incumbent
        right now, clamped to ``[1, DSR_TRIALS_CAP]``.

        ``concurrent`` is the active-challenger count at the DSR site and the
        leaderboard size at the Šidák site — i.e. each correction is fed the
        number of *simultaneous* comparisons it actually models, NOT the all-time
        ``cumulative_trials`` (#35) that ratcheted toward un-promotability.

        Deliberately simple for the ADVISORY, data-starved phase (#58): it is
        mildly LENIENT relative to the full historical testing burden, but
        auditable and free of the failure modes a history-aware per-challenger
        scheme introduced (full-panel review). A richer scheme is deferred to the
        #50 binding flip, when real settlement volume can calibrate it.
        """
        return max(min(concurrent, DSR_TRIALS_CAP), 1)

    # ---- leaderboard -------------------------------------------------

    def compute_leaderboard(self) -> list[LeaderboardEntry]:
        """Aggregate metrics per active challenger; sort by mean IC desc."""
        entries: list[LeaderboardEntry] = []
        # Bar references excluded: they cannot be promoted, so they are not
        # hypotheses and must not deflate every real challenger.
        n_active = self._promotable_active_count()
        for spec in self.list_challengers(active_only=True):
            rounds = self.rounds_for(spec.name)
            mean_ic, std_ic, ic_ir = aggregate_rounds(rounds)
            sample_sharpe = ic_ir if ic_ir is not None else 0.0
            # DSR n_observations = the number of (effectively independent)
            # ROUNDS the IC-Sharpe is estimated from — NOT the sum of per-round
            # ticker counts (which overstated it ~1000x and made the overfitting
            # gate far too lenient). Deflate the round count for forward-label
            # overlap when horizons are known; else fall back to the raw
            # valid-round count. No fudge factor.
            valid = [r for r in rounds if r.ic is not None]
            horizons = [r.label_horizon_days for r in valid if r.label_horizon_days is not None]
            if len(valid) >= 2 and len(horizons) == len(valid):
                from sibyl.learning.sample_weights import effective_sample_size

                starts = np.array(
                    [datetime.fromisoformat(r.round_at).toordinal() for r in valid],
                    dtype=np.int64,
                )
                cal = np.array([(int(h) * 7 + 4) // 5 for h in horizons], dtype=np.int64)
                eff_n = effective_sample_size(starts, starts + cal)
            else:
                eff_n = float(len(valid))
            dsr = deflated_sharpe_ratio(
                sample_sharpe=sample_sharpe,
                n_observations=max(int(round(eff_n)), 2),
                # Concurrent active roster, capped (#58) — NOT the all-time
                # cumulative_trials ratchet (#35) that made any challenger
                # eventually un-promotable.
                n_trials=self._effective_n_trials(n_active),
            )
            consecutive = self._consecutive_lead_streak(spec.name)
            eligible = self._is_promotion_eligible(
                mean_ic=mean_ic,
                consecutive=consecutive,
                deflated_sharpe=dsr,
            )
            # D2-guard: mean of the per-round prediction std (degeneracy
            # signal), over rounds that measured it. None when no round did.
            measured_stds = [r.pred_std for r in rounds if r.pred_std is not None]
            pred_std = sum(measured_stds) / len(measured_stds) if measured_stds else None
            entries.append(
                LeaderboardEntry(
                    challenger_name=spec.name,
                    n_rounds=len(rounds),
                    mean_ic=mean_ic,
                    std_ic=std_ic,
                    ic_ir=ic_ir,
                    deflated_sharpe=dsr,
                    last_ic=rounds[-1].ic if rounds else None,
                    consecutive_lead_rounds=consecutive,
                    eligible_for_shadow_soak=eligible,
                    last_updated=datetime.now(UTC).isoformat(),
                    source_ticket_id=spec.source_ticket_id,
                    pred_std=pred_std,
                )
            )
        entries.sort(
            key=lambda e: e.mean_ic if e.mean_ic is not None else float("-inf"),
            reverse=True,
        )
        return entries

    def write_leaderboard(self, leaderboard: list[LeaderboardEntry], out_path: Path | str) -> None:
        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        rows = [asdict(e) for e in leaderboard]
        tmp = out.with_suffix(out.suffix + ".tmp")
        tmp.write_text(json.dumps(rows, indent=2, default=str))
        tmp.rename(out)
        logger.info("wrote leaderboard with %d entries to %s", len(rows), out)

    def save_leaderboard(self, leaderboard: list[LeaderboardEntry] | None = None) -> Path:
        """Persist the leaderboard to this tournament's per-domain default path.

        The domain-safe primitive: prefer this over ``write_leaderboard(board,
        <literal path>)`` so a per-domain tournament always writes its OWN file
        (``default_leaderboard_path(self.domain)``) and can never clobber
        another domain's board. Computes the leaderboard when not supplied.
        Returns the path written.
        """
        board = leaderboard if leaderboard is not None else self.compute_leaderboard()
        out = default_leaderboard_path(self.domain)
        self.write_leaderboard(board, out)
        return out

    # ---- internal ----------------------------------------------------

    #: Minimum days between two rounds for BOTH to count toward a promotion
    #: streak. ADR-005's bar is "≥4 consecutive WEEKS of sustained
    #: out-performance"; this function counts ROUNDS, and until #2006 nothing
    #: tied the two together — the weekly cadence lived only in the systemd
    #: timer. Four `tournament_round.py --all-active` runs in one morning
    #: therefore satisfied a month-long gate.
    #:
    #: 6, not 7: the timer has jitter and DST moves an hour, so a strict 7 would
    #: reject legitimately-weekly rounds. 6 admits weekly cadence and rejects
    #: anything that could plausibly be a same-week re-run.
    #:
    #: This is a MINIMUM only. Whether a LONG gap (a skipped week) should reset
    #: the streak is a separate policy question for ADR-005 and is deliberately
    #: NOT decided here — a minimum leaves that behaviour exactly as it was.
    #:
    #: PER-CLASS, and 0 disables it. Verified against the live state files
    #: rather than assumed: the binary/equities domains stamp ``round_at`` with
    #: a full aware TIMESTAMP and run weekly, so two runs in one morning make
    #: two distinct cohorts — that is where the bug lives. The sleeve boards
    #: (``tournament_state_options``/``_options_python``/``_rstrat``) stamp a
    #: DATE and run Mon–Fri by design, so two runs on one day already collapse
    #: into one ``rounds_by_at`` key with no spacing rule at all.
    #: ``StrategyTournament`` therefore overrides this to 0 — see its own note.
    MIN_ROUND_SPACING_DAYS: int = 6

    @classmethod
    def _rounds_are_spaced(cls, newer_at: str, older_at: str) -> bool:
        """True when two ``round_at`` stamps are far enough apart to count as
        separate evidence.

        The spacing is the statistical content of the claim, not decoration:
        four rounds in one morning are four correlated draws from ONE regime;
        four weekly rounds are four semi-independent observations. Counting the
        former as "4 consecutive weeks" is self-deception, and the realistic
        trigger is benign — a missed cron, then a hand-run catch-up round.

        An unparseable stamp returns False (does not count). Refusing to credit
        a round we cannot place in time is the conservative direction.
        """
        if cls.MIN_ROUND_SPACING_DAYS <= 0:
            # Rule disabled for this board. Short-circuit BEFORE parsing: with a
            # 0 minimum every gap qualifies anyway, and falling through would
            # let the unparseable-stamp guard below skip rounds that a board
            # with no spacing rule should still count.
            return True
        try:
            newer = datetime.fromisoformat(str(newer_at))
            older = datetime.fromisoformat(str(older_at))
        except (TypeError, ValueError):
            return False
        # PANEL-FOUND: an earlier revision refused a naive/aware MIX outright,
        # reasoning that a promotion gate should not guess a timezone. But with
        # the ordering above a refusal skips a WIN, silently truncating a real
        # streak -- and every writer in this codebase stamps UTC (the domain
        # boards carry explicit `+00:00`; the sleeve boards carry a bare date).
        # Assuming UTC for a naive stamp is therefore reading the data as
        # written, not guessing. A worst-case error is hours; the threshold is
        # days.
        newer = newer.replace(tzinfo=UTC) if newer.tzinfo is None else newer
        older = older.replace(tzinfo=UTC) if older.tzinfo is None else older
        # total_seconds(), not `.days`: timedelta.days floors toward negative
        # infinity, so abs((-6.9 days).days) is 7 -- a 6.9-day gap would read as
        # 7 in one direction and 6 in the other.
        return abs((newer - older).total_seconds()) >= cls.MIN_ROUND_SPACING_DAYS * 86400

    def _lead_cohorts(self) -> dict[str, dict[str, RoundResult]]:
        """Every recorded round grouped by ``round_at``, the last-recorded record of each
        challenger winning: the lead streak's input."""
        rounds_by_at: dict[str, dict[str, RoundResult]] = {}
        for raw in self.state.rounds:
            r = RoundResult(**{k: raw[k] for k in raw if k in RoundResult.__dataclass_fields__})
            rounds_by_at.setdefault(r.round_at, {})[r.challenger_name] = r
        return rounds_by_at

    def _consecutive_lead_streak(self, challenger_name: str) -> int:
        """How many of the most-recent rounds did this challenger lead by ≥promotion_ic_delta?"""
        # Walk rounds chronologically newest-first per round_at timestamp.
        rounds_by_at = self._lead_cohorts()
        sorted_ats = sorted(rounds_by_at.keys(), reverse=True)
        streak = 0
        last_counted_at: str | None = None
        for at in sorted_ats:
            cohort = rounds_by_at[at]
            this_r = cohort.get(challenger_name)
            # A round that is not evidence (_round_counts) ENDS the streak like a
            # missing one; it is never skipped over, so it cannot join two leads.
            if this_r is None or this_r.ic is None or not self._round_counts(this_r):
                break
            # Competitors are NOT filtered by _round_counts: one that should not count
            # can only make this lead harder to earn, never easier.
            best_other = max(
                (r.ic for n, r in cohort.items() if n != challenger_name and r.ic is not None),
                default=None,
            )
            # Lead iff IC > baseline + delta AND > all other challengers.
            # An unresolvable bar ends the streak rather than extending it: a
            # lead is a claim measured AGAINST something, and without a bar
            # there is nothing to have led.
            _bar = self._baseline_reference_ic()
            if _bar is None or not (
                this_r.ic > _bar + self.promotion_ic_delta
                and (best_other is None or this_r.ic > best_other)
            ):
                break
            # PANEL-FOUND (7/7): the spacing check MUST come after the win/lose
            # decision above. An earlier revision skipped a too-close round
            # BEFORE evaluating it, so a LOSING round sitting within the window
            # of a counted win was never examined -- it was laundered, and the
            # streak sailed past it. That made the gate LOOSER, the exact
            # opposite of this fix's purpose, and it was reachable through the
            # same benign trigger the fix cites: a missed cron, then a catch-up
            # round that happens to lose.
            #
            # Ordered this way a loss ALWAYS breaks the streak, and spacing only
            # decides whether a WIN is fresh evidence or a re-run of evidence
            # already counted.
            if last_counted_at is not None and not self._rounds_are_spaced(last_counted_at, at):
                continue
            streak += 1
            last_counted_at = at
        return streak

    @staticmethod
    def _outcome_for(decision: AutoPromoteDecision) -> str:
        """Archive outcome for one decision.

        A bar reference is **INSUFFICIENT, not FAIL**. Refusing it structurally
        while still filing it under FAIL would only RELABEL the phantom failure,
        not remove it: the archive's reader selects
        ``WHERE outcome IN ('FAIL','ABANDONED')``, so the bar would still surface
        in the synthesizer's "already tried and failed" evidence — telling the
        model that production's own baseline is a dead idea. INSUFFICIENT is the
        honest verdict: no judgement was rendered, because it was never a
        candidate. The row is still written, so bar drift stays auditable.
        """
        if decision.reason == BASELINE_REASON:
            return "INSUFFICIENT"
        return "PASS" if decision.promoted else "FAIL"

    @staticmethod
    def _is_baseline(name: str, spec: Any) -> bool:
        """True when this roster entry IS the bar, not a candidate for it.

        Prefers an explicit ``role``; falls back to the historical ``_baseline``
        suffix so already-seeded rosters keep working without a migration. An
        explicit role always wins, so an entry can opt out of the convention.
        """
        role = spec.get("role") if isinstance(spec, dict) else None
        declared = str(role).strip().lower() if role is not None else ""
        if declared:
            # A NON-EMPTY role is an assertion and wins, so an entry can opt out
            # of the naming convention. Case-normalised so a `role: "Baseline"`
            # typo cannot silently draft the bar into candidacy while also
            # removing it from the bar lookup.
            return declared == BASELINE_ROLE
        # PANEL-FOUND (7/7). An earlier revision keyed on `"role" in spec`, so
        # `role: ""` or `role: "   "` read as "explicitly not a baseline" and
        # DISABLED the suffix fallback. That fails in the dangerous direction:
        # a `*_baseline` entry with a blank role became a candidate, and with
        # `ic_delta_required <= 0` it is promotable — the precise hole this
        # method exists to close. Blank is MISSING DATA, not an assertion.
        return name.endswith(_BASELINE_NAME_SUFFIX)

    #: The bar comes from an artifact outside the tournament (equities: the model's
    #: metadata), not from a constructor constant or a measured baseline. The round script
    #: never refuses such a domain for want of a baseline: it scores, prune and promotion
    #: stay off while the artifact is unreadable, and seeding a baseline would REPLACE the
    #: gate bar with the incumbent's own score (_baseline_reference_ic prefers a measured
    #: baseline).
    BAR_IS_EXTERNAL: bool = False
    #: Every run must score an ACTIVE baseline: weather's weekly family record counts runs
    #: by the baseline's round instants, so a run with no baseline round is uncounted even
    #: while an inactive baseline's past rounds still set a bar.
    REQUIRES_ACTIVE_BASELINE: bool = False

    def baseline_names(self) -> list[str]:
        """Every roster entry that IS the bar (:meth:`_is_baseline`), active or not, sorted."""
        return sorted(
            name for name, spec in self.state.challengers.items() if self._is_baseline(name, spec)
        )

    def active_baseline_names(self) -> list[str]:
        """The ACTIVE baseline entries, sorted: the ones a round scores, so the only ones
        that can give a new state its measured bar."""
        return [
            name
            for name in self.baseline_names()
            if self.state.challengers[name].get("active", True)
        ]

    def _promotable_active_count(self) -> int:
        """Active challengers that could actually be promoted — the honest
        multiple-testing family.

        A bar reference cannot be selected, so its false-positive probability is
        ZERO and it does not belong in a FWER family. Counting it made both the
        DSR deflation and the Sidak correction over-strict for every genuine
        challenger in the round: a one-sided, systematic Type-II tax (33% on a
        4-entry board). Floored at 1 so a roster of only baselines still yields
        a valid trial count.
        """
        n = sum(
            1
            for name, spec in self.state.challengers.items()
            if spec.get("active", True) and not self._is_baseline(name, spec)
        )
        return max(n, 1)

    def _measured_baseline_ic(self) -> float | None:
        """Mean IC of the in-roster ``<parent>_baseline`` challenger over its
        scored rounds, or ``None`` if no baseline challenger has scored yet.

        This is the *measured* live-production bar (vs the static constructor
        constant). ``None`` means there is no trustworthy bar to compare against.
        """
        # SORTED, not dict-insertion order. The old scan returned the first
        # `*_baseline` it happened to encounter, so which model defined the bar
        # depended on roster insertion order — correct today only because each
        # domain has its own state file, i.e. one roster merge away from taking
        # one domain's bar from another domain's IC.
        names = sorted(
            name for name, spec in self.state.challengers.items() if self._is_baseline(name, spec)
        )
        if len(names) > 1:
            # FAIL CLOSED, not warn-and-guess. An ambiguous bar is chosen
            # alphabetically, which has no statistical meaning, and it sets the
            # threshold for EVERY genuine challenger. Returning None falls back
            # to the static constructor constant — the older, more conservative
            # bar — rather than promoting anyone against a bar picked by sort
            # order. (An earlier revision logged `names[0]` while the loop below
            # could return a LATER name's IC, so the warning could also lie.)
            logger.error(
                "tournament[%s]: %d baseline entries on one roster (%s) — the bar is "
                "AMBIGUOUS. Refusing to guess; falling back to the static baseline_ic. "
                "Exactly one baseline per roster is required.",
                self.domain,
                len(names),
                ", ".join(names),
            )
            return None
        for name in names:
            ics = [r.ic for r in self.rounds_for(name) if r.ic is not None]
            if ics:
                return sum(ics) / len(ics)
        return None

    def _baseline_reference_ic(self) -> float | None:
        """The IC bar a challenger must clear — the LIVE baseline, not a guess.

        Prefers the measured mean IC of the in-roster baseline challenger
        (canonical name ``<parent>_baseline``, e.g. ``crypto_v16b_baseline``)
        over the static constructor constant. The crypto gate hardcoded
        ``baseline_ic=0.75`` (1−0.25 Brier) while the live v16b baseline
        challenger actually scores ~0.51 in the same rounds — an impossible bar
        that blocked every v17 expert from promoting (flywheel audit #5).
        Deriving the bar from the baseline challenger's own scored rounds makes
        "beat production" mean beating production's MEASURED performance in the
        same window, for every domain. Falls back to the static ``baseline_ic``
        until a baseline challenger has rounds.

        Returns ``None`` when there is neither a measured baseline nor a static
        bar with provenance. That is a REFUSAL, not a zero: callers must decide
        what to do without a bar rather than receive a number that compares
        against nothing. Before ADR-028 this could not happen, because the base
        class shipped ``baseline_ic = 0.139`` as a default and every caller got a
        confident answer derived from a retired measurement.
        """
        measured = self._measured_baseline_ic()
        return measured if measured is not None else self.baseline_ic

    def baseline_reference_ic(self) -> float | None:
        """The effective bar now (:meth:`_baseline_reference_ic`): the measured mean over
        every baseline entry's rounds, active or not, else the static bar; None when
        there is no bar."""
        return self._baseline_reference_ic()

    def _is_promotion_eligible(
        self,
        *,
        mean_ic: float | None,
        consecutive: int,
        deflated_sharpe: float,
    ) -> bool:
        if mean_ic is None:
            return False
        bar = self._baseline_reference_ic()
        if bar is None:
            return False  # no bar, no promotion — fail closed
        if mean_ic < bar + self.promotion_ic_delta:
            return False
        if consecutive < self.promotion_streak_required:
            return False
        if deflated_sharpe < 0.5:
            return False
        return True

    # ---- auto-promotion (strict gates, Telegram informs not gates) ---

    # Strict gate defaults — significantly tighter than _is_promotion_eligible
    # which is the soft "consider for human review" line. The strict gates
    # are what we trust to ship a model into shadow_production without
    # operator approval; soft gates are the "queue for /promote" gate.
    AUTO_PROMOTE_DSR_FLOOR = 0.6
    AUTO_PROMOTE_STREAK_REQUIRED = 4
    AUTO_PROMOTE_IC_DELTA_REQUIRED = 0.02

    #: Process-wide latch so the verdict-archive suppression notice is emitted
    #: ONCE rather than on every call (the unit suite reaches it thousands of
    #: times). See ``_record_verdicts``.
    _test_mode_suppression_logged: bool = False
    # D2-guard floor: minimum prediction std for auto-promotion. A hollow
    # expert (validation showed std ~0.012-0.015 when saturated) scores a
    # deceptively-good Brier IC of ~0.75; a healthy expert spans std
    # ~0.18-0.34. 0.05 sits 3-4x above the hollow band and well below the
    # healthy band, so it rejects degeneracy without clipping real signal.
    AUTO_PROMOTE_MIN_PRED_STD = 0.05
    # ADR-016: when SIBYL_TOURNAMENT_POSTERIOR_GATE is on, a leader must ALSO
    # clear P(IC > baseline+delta) >= this family-wise confidence (Šidák-split
    # across active challengers) under a carry-forward NIG posterior. Conjunctive
    # with the IC point check below — it can only make promotion harder.
    AUTO_PROMOTE_P_THRESHOLD = 0.90

    def model_id_for(self, challenger_name: str) -> str:
        """Registry model_id for a challenger. Base: identity. Subclasses whose
        registry rows are namespaced (rstrat_<name>, ocaml_<name>) override so
        auto_promote_eligible promotes the id that actually exists (wave-2 P0
        B2 — the bare-stem lookup hard-failed with no_registered_artifact)."""
        return challenger_name

    def is_auto_promotable(
        self,
        entry: LeaderboardEntry,
        *,
        dsr_floor: float | None = None,
        streak_required: int | None = None,
        ic_delta_required: float | None = None,
        min_pred_std: float | None = None,
        n_active: int | None = None,
    ) -> tuple[bool, str]:
        """Strict gate decision for one leaderboard entry.

        Returns ``(is_eligible, reason)``. Reason is the rule that
        rejected the entry (or 'auto:strict_gates' on pass) — useful for
        the audit trail and CLI output so the operator can see why a
        leader didn't auto-graduate.

        The D2 degeneracy-guard rejects a leader whose *measured*
        prediction std is below ``min_pred_std`` even when IC/DSR/streak
        pass — a hollow expert pinned near a constant scores a deceptive
        Brier IC of ~0.75 and would otherwise win the IC gate. The guard
        fails *open* on an unmeasured (None) ``pred_std``: legacy and
        insufficient-data entries are already blocked by the IC/DSR gates,
        and any DL expert that has actually been scored carries a measured
        std, so None never masks a live degenerate.
        """
        # THE safety boundary, and it lives HERE rather than in the caller.
        # A bar reference is never a candidate for itself. Putting this check in
        # `auto_promote_eligible`'s loop alone would leave the invariant one
        # refactor from vanishing: a subclass that reimplements that loop, a
        # dry-run tool, or any direct caller of this predicate would bypass it,
        # and with `ic_delta_required <= 0` the IC comparison below stops
        # rejecting the bar while the later `model_id == parent_model_id` guard
        # cannot match a `<parent>_baseline` name — so production would be
        # shadow-promoted under a second name. Enforced at the gate, every
        # caller inherits it for free.
        if self._is_baseline(
            entry.challenger_name, self.state.challengers.get(entry.challenger_name)
        ):
            return False, Reason(ReasonCode.BASELINE_NOT_A_CANDIDATE, BASELINE_REASON)

        dsr_floor = dsr_floor if dsr_floor is not None else self.AUTO_PROMOTE_DSR_FLOOR
        streak_required = (
            streak_required if streak_required is not None else self.AUTO_PROMOTE_STREAK_REQUIRED
        )
        ic_delta_required = (
            ic_delta_required
            if ic_delta_required is not None
            else self.AUTO_PROMOTE_IC_DELTA_REQUIRED
        )
        min_pred_std = min_pred_std if min_pred_std is not None else self.AUTO_PROMOTE_MIN_PRED_STD

        if entry.mean_ic is None:
            return False, Reason(ReasonCode.NO_MEAN_IC)
        baseline_ref = self._baseline_reference_ic()
        if baseline_ref is None:
            return (
                False,
                Reason(
                    ReasonCode.NO_BASELINE_BAR,
                    "no baseline bar could be resolved — refusing to promote "
                    "against an unknown threshold",
                ),
            )
        if entry.mean_ic < baseline_ref + ic_delta_required:
            return (
                False,
                Reason(
                    ReasonCode.MEAN_IC_BELOW_BAR,
                    f"mean_ic {entry.mean_ic:.4f} below baseline+delta "
                    f"({baseline_ref:.4f}+{ic_delta_required:.4f})",
                ),
            )
        # ADR-016 conjunctive posterior floor (dark by default). ADDS a
        # confidence requirement on top of the IC point check above — never
        # removes it — so the combined gate is provably never looser than today.
        # A cold or errored posterior defers to the (already-passed) point check.
        if _posterior_gate_enabled():
            ok, _p, p_reason = self._posterior_floor(
                entry, baseline_ref + ic_delta_required, n_active
            )
            if not ok:
                return False, p_reason
        if entry.consecutive_lead_rounds < streak_required:
            return (
                False,
                Reason(
                    ReasonCode.STREAK_BELOW_REQUIRED,
                    f"streak {entry.consecutive_lead_rounds} below required {streak_required}",
                ),
            )
        # Defence in depth: deflated_sharpe_ratio no longer emits a non-finite
        # value, but this gate must not depend on its caller for a fail-CLOSED
        # property. `nan < floor` is False, so an unguarded comparison would
        # let a NaN through the one check meant to stop it.
        # Bound to a local so the narrowing is LOCAL: a `_dsr_uncomputable`
        # boolean left the `<` comparison resting on a non-local invariant that
        # the type checker could not see and a reader had to reconstruct.
        dsr_value = entry.deflated_sharpe
        if dsr_value is None or not math.isfinite(dsr_value):
            dsr_str = "None" if dsr_value is None else f"{dsr_value:.3f}"
            # Prose says UNCOMPUTABLE, not "below floor" -- NaN is neither
            # computed nor below anything. Saying "below floor" for a value
            # that was never computed is the review-corrupting kind of wrong
            # comment. Safe to word honestly now: since #2005 the archive key
            # comes from the CODE, so message text no longer moves it.
            return False, Reason(
                ReasonCode.DSR_UNCOMPUTABLE,
                f"DSR {dsr_str} uncomputable (floor {dsr_floor:.3f})",
            )
        if dsr_value < dsr_floor:
            return False, Reason(
                ReasonCode.DSR_BELOW_FLOOR,
                f"DSR {dsr_value:.3f} below floor {dsr_floor:.3f}",
            )
        # D2 degeneracy-guard — fail-open on None (see docstring).
        if entry.pred_std is not None and entry.pred_std < min_pred_std:
            return (
                False,
                Reason(
                    ReasonCode.PRED_STD_DEGENERATE,
                    f"degenerate: pred_std {entry.pred_std:.4f} below floor "
                    f"{min_pred_std:.4f} (hollow expert — pinned predictions)",
                ),
            )
        return True, Reason(ReasonCode.STRICT_GATES_PASS, "auto:strict_gates")

    def _posterior_floor(
        self, entry: LeaderboardEntry, bar: float, n_active: int | None
    ) -> tuple[bool, float, str]:
        """ADR-016 carry-forward NIG posterior confidence floor for one entry.

        Reconstructs the posterior by folding this challenger's round history
        (the persisted ``TournamentState.rounds`` SoT — no separate state) and
        requires ``P(IC > bar) >= AUTO_PROMOTE_P_THRESHOLD`` Šidák-split across
        the active roster. Fail-soft: any error (or a cold posterior) defers to
        the already-passed point check, so a posterior fault can never move the
        gate beyond today's behaviour.
        """
        baseline_ref = self._baseline_reference_ic()
        if baseline_ref is None:
            # Explicit, not via the except below. Passing None would raise inside
            # the posterior and be swallowed as "posterior_error", which reads in
            # the log like a numerical fault in the posterior rather than a
            # missing bar. The gate outcome is identical; the DIAGNOSIS is not.
            return True, float("nan"), "no_baseline_bar:defer_to_point_check"
        try:
            from sibyl.research import tournament_posteriors as _tp

            rounds = [
                (r.round_at, r.ic, r.n_observations) for r in self.rounds_for(entry.challenger_name)
            ]
            return _tp.posterior_confidence(
                self.domain,
                baseline_ref,
                rounds,
                bar=bar,
                n_active=max(1, n_active or 1),
                p_family=self.AUTO_PROMOTE_P_THRESHOLD,
            )
        except Exception:  # noqa: BLE001 — never let a posterior fault move the gate
            logger.debug("posterior floor errored; deferring to point check", exc_info=True)
            return True, float("nan"), "posterior_error:defer_to_point_check"

    # ---- ADR-021 two-stage entry gate (stage 2 + T3 registration) ----

    def _backtest_gate_confirms(
        self, spec: ChallengerSpec, *, _gate_fn: Any = None
    ) -> tuple[bool, str]:
        """Stage-2 confirmatory gate: does the challenger beat the FROZEN incumbent
        on fold-embargoed Δ-IC (``backtest_gate.py``)?

        The cheap ``is_auto_promotable`` point gate (stage 1) can pass a challenger
        whose measured metric is a lucky single-fold reading. This runs the challenger
        over overlapping folds and requires the Δ-vs-incumbent lower bound to clear the
        margin. Per-ontology dispatch — **equities** trains an E0-embargoed variant per
        fold and scores rank-IC (``gate_eval``); **crypto** scores the pre-logged
        validator_outcomes Brier-skill per model (``binary_gate``, leakage-safe by
        construction). Every other domain fails-OPEN (no gate yet — they run their own).
        Fail-CLOSED on any gate error (a gate that can't run must not wave a challenger
        through). Both report types share ``.promote_to_shadow`` + ``.verdict.reason``.
        """
        today = datetime.now(UTC).date().isoformat()
        try:
            if self.domain == "equities":
                from sibyl.research.gate_eval import evaluate_challenger_gate

                gate_fn = _gate_fn or evaluate_challenger_gate
                report = gate_fn(spec, as_of_end=today)
            elif self.domain == "crypto":
                from sibyl.research.binary_gate import evaluate_binary_challenger_gate

                gate_fn = _gate_fn or evaluate_binary_challenger_gate
                incumbent = spec.parent_model_id or "crypto_v16b"
                report = gate_fn(spec.name, incumbent, as_of_end=today, domain="crypto")
            else:
                return True, Reason(
                    ReasonCode.BACKTEST_GATE_SKIPPED, "backtest_gate:skipped_ungated_domain"
                )
        except Exception as exc:  # noqa: BLE001 — fail-closed: gate error ⇒ hold
            logger.warning("backtest gate errored for %s — holding: %s", spec.name, exc)
            return False, Reason(ReasonCode.BACKTEST_GATE_ERROR, f"backtest_gate_error:{exc}")
        if report.promote_to_shadow:
            return True, Reason(
                ReasonCode.BACKTEST_GATE_PASS, f"backtest_gate_pass:{report.verdict.reason}"
            )
        return False, Reason(
            ReasonCode.BACKTEST_GATE_HOLD, f"backtest_gate_hold:{report.verdict.reason}"
        )

    def _ensure_shadow_artifact(
        self, spec: ChallengerSpec, model_id: str, registry: Any, *, _register_fn: Any = None
    ) -> tuple[bool, str]:
        """T3: guarantee a gate-confirmed winner has a REGISTERED artifact.

        If ``registry.get(model_id)`` already returns an entry, no-op. Otherwise
        train a full-data challenger and register it (``_train_and_register_full_data``,
        injectable for tests). Fail-CLOSED: a train/register error returns
        ``(False, "register_error:…")`` so the caller never promotes an
        unregistered model (the parent must never become the target).
        """
        if hasattr(registry, "get"):
            try:
                if registry.get(model_id) is not None:
                    return True, Reason(ReasonCode.ARTIFACT_ALREADY_REGISTERED)
            except Exception:  # noqa: BLE001 — infra hiccup: let register/backstop handle
                logger.debug("registry.get(%s) errored; attempting register", model_id)
        # The full-data retrain path (_train_and_register_full_data) is equities-specific
        # (it trains a LightGBM cross-sectional variant). A non-equities challenger
        # (crypto/etc.) is a real LOGGED model that must ALREADY be registered — refuse to
        # fabricate an equities artifact for it. Fail-CLOSED (never promotes unregistered).
        if self.domain != "equities" and _register_fn is None:
            return False, (
                f"no_registered_artifact:{model_id} — non-equities needs prior registration"
            )
        try:
            register_fn = _register_fn or _train_and_register_full_data
            register_fn(spec, model_id, registry)
        except Exception as exc:  # noqa: BLE001 — fail-closed: never promote unregistered
            logger.warning("T3 registration failed for %s — holding: %s", model_id, exc)
            return False, Reason(ReasonCode.REGISTER_ERROR, f"register_error:{exc}")
        return True, Reason(ReasonCode.ARTIFACT_REGISTERED)

    def _pre_register_live_trial(
        self,
        model_id: str,
        spec: dict[str, Any],
        registry: Any,
        *,
        _db: Any = None,
        challenger_version: int | None = None,
    ) -> int | None:
        """Pre-register the ADR-021 live-gate trial at the shadow_production flip, for
        ``challenger_version`` (the version the flip is bound to; None: read here), and
        return the id of the trial THIS call's INSERT created (its own ``RETURNING``), or
        None: every early return, every failure, and a conflict. A conflict means an
        EARLIER flip already froze this (model, version); its trial is never stamped on
        this promotion, which M4 then fails by name (PR-B round 4).

        Crypto and weather: equities challengers earn shadow via the retrain loop,
        which pre-registers there (``retrain_loop._pre_register_shadow_trial``); the
        crypto and weather flips happen HERE (tournament auto-promote), so the trial
        must be frozen here or the live gate stays NO_PRE_REGISTRATION forever
        (weather's did, until RSI S2'). The FROZEN incumbent is
        ``spec.parent_model_id`` (the baseline the entry gate compared against) or the
        domain's fallback: ``crypto_v16b`` (matching ``_backtest_gate_confirms``), and
        for weather the family's parent ``weather_v2``, whose recorded cells every θ
        transforms. ``pre_register_trial`` is INSERT ... ON CONFLICT DO NOTHING, so a
        repeated flip keeps the FIRST frozen bar. Fail-soft end to end: a registration
        failure never blocks the flip (a missing pre-registration only makes the live
        gate INSUFFICIENT, never a wrong promotion). WEATHER on the PG registry does not
        come here: its single look-1 needs the trial, so the flip writes it in the same
        transaction and moves nothing without it (``WeatherTournament._flip_to_shadow``);
        only the JSON backend's best-effort path does.
        """
        if _LIVE_TRIAL_FALLBACK_INCUMBENT.get(self.domain) is None:
            return None
        # Test fixtures (SIBYL_TEST_MODE=1) must never reach a real PG registry DB;
        # tests exercise this path by injecting ``_db`` explicitly.
        if _db is None and os.environ.get("SIBYL_TEST_MODE") == "1":
            return None
        try:
            from sibyl.autopilot.live_confirmation import pre_register_trial_id
            from sibyl.autopilot.retrain_loop import _resolve_registry_db

            db = _resolve_registry_db(registry, _db)
            if db is None:
                logger.warning(
                    "live-gate: no DB to pre-register %s shadow trial for %s; "
                    "the live gate will report no_pre_registration",
                    self.domain,
                    model_id,
                )
                return None
            return pre_register_trial_id(
                db,
                **self._live_trial_params(
                    model_id, spec, registry, challenger_version=challenger_version
                ),
            )
        except Exception:  # noqa: BLE001 — pre-registration is never load-bearing
            logger.warning(
                "live-gate: failed to pre-register %s shadow trial for %s; continuing",
                self.domain,
                model_id,
                exc_info=True,
            )
            return None

    def _archive_db(self, _db: Any, _registry: Any, n: int, what: str) -> Any:
        """The DB an archive write goes to, or None (and why, logged) when there is none.

        Shared by every ``research_verdicts`` writer here, so the suppression and the
        resolution are ONE rule. Under SIBYL_TEST_MODE, skip only when NOTHING was
        injected: an injected ``_db`` or ``_registry`` is a test double by definition, so
        honouring it is what lets a test exercise the real production resolution path.
        """
        if _db is None and _registry is None and os.environ.get("SIBYL_TEST_MODE") == "1":
            # Logged, not silent: a SIBYL_TEST_MODE leak into a production
            # environment would otherwise disable all archiving with no trace,
            # and "the archive is empty" would read as "nothing failed".
            # ONCE per process, not per call — the unit suite reaches this
            # thousands of times and a per-call INFO would bury the signal it
            # exists to give.
            if not Tournament._test_mode_suppression_logged:
                Tournament._test_mode_suppression_logged = True
                logger.info(
                    "verdict archive: SUPPRESSED for this process (SIBYL_TEST_MODE=1 and no "
                    "db/registry injected). If this appears in production, archiving is OFF.",
                )
            logger.debug(
                "verdict archive: suppressed under SIBYL_TEST_MODE (%d %s not recorded)", n, what
            )
            return None
        # NEVER the ambient pool. `db.get_db()` wraps its singleton under pytest
        # and raises AmbientDbWriteUnderTest — a BaseException chosen precisely
        # so a fail-soft `except Exception` writer like this one CANNOT swallow
        # it. Resolving from the registry the caller already owns is the
        # established pattern (`_pre_register_live_trial`) and never connects in
        # a test: a JSON-backed registry simply yields None.
        try:
            from sibyl.autopilot.retrain_loop import _resolve_registry_db

            db = _resolve_registry_db(_registry, _db)
        except Exception:  # noqa: BLE001 — never break the promotion path
            logger.debug("verdict archive: could not resolve a DB", exc_info=True)
            return None
        if db is None:
            logger.debug("verdict archive: no DB handle; skipping %d %s", n, what)
        return db

    def _live_trial_params(
        self,
        model_id: str,
        spec: dict[str, Any],
        registry: Any,
        *,
        challenger_version: int | None = None,
    ) -> dict[str, Any]:
        """The trial :func:`pre_register_trial` freezes: the challenger at its registry
        version (or ``challenger_version``, the one a conditional flip is bound to), the
        FROZEN incumbent (``spec.parent_model_id`` or the domain's fallback) at its
        version, and the domain's live-gate config. Raises on any error."""
        from sibyl.autopilot.retrain_loop import AutopilotConfig, _live_gate_config

        incumbent_id = spec.get("parent_model_id") or _LIVE_TRIAL_FALLBACK_INCUMBENT[self.domain]
        # validator_outcomes pairing keys on model_id only (rows carry no
        # version) — the versions here are trial provenance, never a filter.
        incumbent_version = 1
        if hasattr(registry, "get"):
            inc_entry = registry.get(incumbent_id)
            if inc_entry is not None:
                inc_v = getattr(inc_entry, "version", None)
                incumbent_version = int(inc_v) if inc_v is not None else 1
            if challenger_version is None:
                ch_entry = registry.get(model_id)
                if ch_entry is not None:
                    ch_v = getattr(ch_entry, "version", None)
                    challenger_version = int(ch_v) if ch_v is not None else None
        domain_cfg = AutopilotConfig.load("configs/autopilot.toml").for_domain(self.domain)
        return {
            "model_id": model_id,
            # ``is None``, never ``or``: version 0 is a real version (crypto_v16b is v0).
            "model_version": challenger_version if challenger_version is not None else 1,
            "domain": self.domain,
            "incumbent_id": incumbent_id,
            "incumbent_version": incumbent_version,
            "config": _live_gate_config(domain_cfg),
        }

    def _flip_to_shadow(
        self,
        model_id: str,
        spec: dict[str, Any],
        registry: Any,
        *,
        current: Any,
        reason: str,
        _prereg_db: Any = None,
        identity: dict[str, Any] | None = None,
    ) -> Reason | None:
        """Move the selected challenger into shadow_production. None when it moved, else
        the Reason it did not; an outage raises (the loop's ``registry.promote failed``).

        Every domain but weather keeps today's order: ``promote`` (which deprecates the
        tier's holder), then the fail-soft pre-registration, which never blocks the flip.
        ``current`` (the row the loop read) is unused here; weather binds its version.
        ``identity`` is left empty here: only weather's verdict records the flip's
        identity (its version and trial id), which ADR-026 M4 reads.
        """
        registry.promote(model_id, to_status="shadow_production")
        self._pre_register_live_trial(model_id, spec, registry, _db=_prereg_db)
        return None

    def _record_verdicts(
        self,
        decisions: list[AutoPromoteDecision],
        leaderboard: list[LeaderboardEntry],
        *,
        _db: Any = None,
        _registry: Any = None,
        _stage: str = "auto_promote",
        _outcome: str | None = None,
    ) -> None:
        """Archive one terminal verdict per decision (migration 063).

        Recorded at ONE seam over the completed decision list rather than at each
        rejection branch: ``auto_promote_eligible`` already builds a decision for
        every inspected entry, so a future rejection rule is captured
        automatically instead of being silently dropped the way all ten of
        today's ``promoted=False`` reasons are.

        Fail-soft: returns None on every path and never raises into the caller,
        so it cannot change WHICH challenger is promoted. This is an archive
        write, not a gate — the store must never reach one (spec §6.1).

        **It is NOT free of latency.** An earlier docstring called this
        "control-flow-free", which is true only in the exception dimension: the
        write is synchronous, so a slow or hanging database DOES block the
        caller. Panel review flagged the overclaim. Two mitigations are in
        place — the regime is computed once per batch rather than per row, and
        one bad row can no longer abandon the rest — but making the write truly
        off-path (a queue, or a thread) is deliberately NOT attempted here: it
        would add a failure mode of its own to a promotion path, and the honest
        move is to state the cost rather than hide it behind async machinery.
        Callers that cannot tolerate archive latency should pass ``_db=None``
        and archive out of band.
        """
        # Under SIBYL_TEST_MODE, skip only when NOTHING was injected. An injected
        # `_db` or `_registry` is a test double by definition, so honouring it is
        # what lets a test exercise the real production resolution path — an
        # `_db is None` check alone short-circuited before the registry was ever
        # consulted, which hid the fact that the archive was dead on arrival for
        # deactivations.
        db = self._archive_db(_db, _registry, len(decisions), "verdicts")
        if db is None:
            return

        try:
            from sibyl.research.verdicts import record_verdict

            by_name = {e.challenger_name: e for e in leaderboard}
            regime = self._current_regime()

            for decision in decisions:
                # EVERYTHING per-row is inside this try, key construction
                # included. An earlier revision built the key OUTSIDE it, so a
                # decision with a None reason raised from `.split(...)` and
                # aborted the batch anyway — the "one bad row" claim was false
                # for the most likely caller bug.
                try:
                    spec = self.state.challengers.get(decision.challenger_name) or {}
                    entry = by_name.get(decision.challenger_name)
                    key = self._verdict_key(decision, entry, spec, _stage)
                    record_verdict(
                        db,
                        subject_kind="challenger",
                        subject_id=decision.challenger_name,
                        domain=self.domain,
                        definition={
                            "parent_model_id": spec.get("parent_model_id"),
                            "feature_subset": spec.get("feature_subset"),
                            "feature_additions": spec.get("feature_additions") or [],
                            "hyperparams": spec.get("hyperparams") or {},
                        },
                        outcome=_outcome or self._outcome_for(decision),
                        stage=_stage,
                        reason_code=decision.reason,
                        reason_detail={
                            "model_id": decision.model_id,
                            "mean_ic": getattr(entry, "mean_ic", None),
                            "deflated_sharpe": getattr(entry, "deflated_sharpe", None),
                            "streak": getattr(entry, "streak", None),
                            "n_rounds": getattr(entry, "n_rounds", None),
                            **self._verdict_detail(decision),
                        },
                        bar=self._verdict_bar(),
                        n_observations=getattr(entry, "n_observations", None),
                        regime=regime,
                        idempotency_key=key,
                        source="tournament",
                        written_by="auto:tournament",
                        write_trigger=f"tournament.py:{_stage}",
                    )
                except ValueError:
                    # A CALL-SITE BUG, not a transient failure. `record_verdict`
                    # raises this only for an invalid `outcome`, and documents it
                    # as something fail-soft must not swallow. It is not
                    # re-raised — the outer try would catch it, abandon the rest
                    # of the batch, and still log quietly, which is strictly
                    # worse — but it is logged at ERROR so an entire class of
                    # verdicts cannot vanish with no operator-visible signal.
                    logger.error(
                        "verdict archive: INVALID OUTCOME for %s/%s (stage=%s) — call-site bug; "
                        "this verdict was NOT recorded",
                        self.domain,
                        decision.challenger_name,
                        _stage,
                        exc_info=True,
                    )
                except Exception:  # noqa: BLE001 — one bad row, not the batch
                    # Building the row failed (its key, detail or bar): record_verdict
                    # was never reached, so nothing else reports it. A lost verdict
                    # must be loud (RSI F1); it was DEBUG, where it vanished.
                    logger.error(
                        "verdict archive: row for %s/%s (stage=%s) failed to build; "
                        "this verdict was NOT recorded",
                        self.domain,
                        decision.challenger_name,
                        _stage,
                        exc_info=True,
                    )
        except Exception:  # noqa: BLE001 — archive failures never break a cycle
            logger.debug("verdict archive: write pass failed", exc_info=True)

    #: Reason families whose TAIL interpolates an exception or a computed value
    #: and therefore varies between otherwise-identical runs. ONLY these are
    #: truncated for keying; every other reason is stable and is keyed whole.
    #: Verified against the source, not assumed:
    #:
    #:   spec_error:{exc}                       — exception text
    #:   register_error:{exc}                   — exception text
    #:   registry.promote failed: {exc}         — exception text
    #:   adr005_gate:eval_error:{gate_exc}      — exception text
    #:
    #: ``backtest_gate_hold`` was here and was REMOVED (panel-found, 3 legs).
    #: Its tail is not one rule with a varying float — ``verdict.reason`` is
    #: built at three sites in ``backtest_gate.py`` and is CATEGORICAL:
    #:
    #:   "hold: Δ-IC lower bound {ci_low:.4f} <= margin {margin:.3f}"
    #:   "insufficient_folds ({n} < {min_folds})"
    #:   "insufficient_folds:{n}<{min_folds}"
    #:
    #: Truncating to the bare prefix mapped an insufficient-data hold and a
    #: statistical-margin hold onto ONE key, so the second was eaten by
    #: ON CONFLICT DO NOTHING — a LOST verdict, the opposite failure from the
    #: duplicate this class of bug usually causes. It now falls through to the
    #: numeric rule, which keeps the category and drops only the measurement.
    #:
    #: ``adr005_gate`` is deliberately ABSENT for the same reason. Its tail
    #: ``pre.reason`` is a FINITE
    #: stable set (insufficient_dl_experts | insufficient_diversity |
    #: insufficient_settlement_signal), so truncating it would collapse three
    #: genuinely different hold reasons into one key and lose two of them to
    #: ON CONFLICT DO NOTHING. Only the eval_error variant is truncated.
    #:
    #: LONGEST FIRST, so ``adr005_gate:eval_error`` is reached before any shorter
    #: entry could shadow it.
    _VARIABLE_REASON_PREFIXES: tuple[str, ...] = (
        "adr005_gate:eval_error",
        "registry.promote failed",
        "backtest_gate_error",
        "register_error",
        "spec_error",
    )

    #: Any run of digits (with optional decimal part) collapses to a placeholder
    #: for keying. This is the GENERIC half of the rule and exists because the
    #: allowlist above is not sufficient on its own: SIX reason families
    #: interpolate MEASURED VALUES rather than exception text and carry no colon
    #: prefix at all —
    #:
    #:   f"mean_ic {entry.mean_ic:.4f} below baseline+delta ({base}+{delta})"
    #:   f"streak {entry.consecutive_lead_rounds} below required {required}"
    #:   f"DSR {dsr_str} below floor {dsr_floor:.3f}"
    #:   f"degenerate: pred_std {entry.pred_std:.4f} below floor {min_pred_std:.4f} …"
    #:   f"backtest_gate_hold:{report.verdict.reason}"   (categorical + floats)
    #:   the ADR-016 posterior-floor reason
    #:
    #: The count went 4 → 6 during review: ``pred_std`` and the posterior floor
    #: were BOTH missed when the families were enumerated by hand, for the third
    #: time. That is the argument for the generic rule rather than a longer list.
    #:
    #: The optional ``[+-]`` is load-bearing, not decoration. ``mean_ic`` is a
    #: rank IC and ``ci_low`` a confidence bound — both are routinely NEGATIVE,
    #: and a bare ``\d+`` leaves the sign behind, so ``mean_ic -0.01 …`` and
    #: ``mean_ic 0.01 …`` keyed differently and admitted a duplicate on any
    #: re-run where the measurement crossed zero. The sign is NOT added to the
    #: lookbehind: that would break ``2026-08-29`` into ``#-08-29``.
    #:
    #: They were missed by two review rounds because they are returned as tuples
    #: from ``is_auto_promotable``, not written as ``reason=f"..."``, and the
    #: miss only surfaced when the FIRST production round wrote 18 rows whose
    #: keys would all have changed on the next run. Enumerating families clearly
    #: does not scale; normalising the numbers does, and it needs no maintenance
    #: when a new numeric reason is added.
    #:
    #: Bounded to STANDALONE numeric tokens. A bare ``\\d+`` also rewrites digits
    #: embedded in identifiers — ``adr005_gate`` would become ``adr#_gate`` and
    #: collide with a future ``adr006_gate``, and ``adr005_gate_v2`` would lose
    #: the ``v2`` that distinguishes it. Digits inside a NAME are identity;
    #: digits standing alone are measurement.
    _NUMERIC_RUN = re.compile(r"(?<![A-Za-z0-9_])[+-]?\d+(?:\.\d+)?(?![A-Za-z0-9_])")

    @classmethod
    def _stable_reason(cls, reason: str) -> str:
        """The run-invariant part of a rejection reason, for idempotency keying.

        Matching is SEGMENT-anchored, not a bare ``startswith``: a future reason
        such as ``spec_error_recovered`` or ``adr005_gate_v2`` would otherwise
        silently collapse into an existing family. Every variable reason above is
        colon-delimited, so this is behaviour-preserving today and closes the trap
        for tomorrow.

        Two rules, in order:

        1. **Prefix**, for families whose tail is exception text. Segment-anchored,
           not a bare ``startswith``, so a future ``spec_error_recovered`` cannot
           silently collapse into ``spec_error``.
        2. **Numeric normalisation**, for families that interpolate MEASURED
           VALUES and carry no prefix at all. Collapsing to a placeholder rather
           than deleting keeps the token shape, so ``streak 0 below required 4``
           and ``streak 2 below required 4`` agree while remaining clearly
           distinct from ``DSR # below floor #``.

        The FULL reason is always stored in ``reason_code``; this is only the key
        component. Two runs of the same RULE therefore archive ONE verdict, and
        the exact measurement that round is preserved in the row.
        """
        # #2005: a Reason DECLARES its code at the emission site, so no
        # inference is needed. The string normalisation below is now the LEGACY
        # path -- it serves reasons that predate the enum (rows already in the
        # archive, and any producer not yet converted). It is kept rather than
        # deleted precisely because it must keep resolving those, but nothing
        # new should depend on it: four families escaped it across three
        # review passes.
        code = getattr(reason, "code", None)
        if code is not None:
            # `.value`, never `str(code)`: this IS the archive key, and
            # `str()` on a plain Enum yields "ReasonCode.NO_MEAN_IC". One
            # base-class edit would silently re-key the whole archive with
            # no type error to catch it.
            return str(code.value)
        text = (reason or "").strip() or "unknown"
        for prefix in cls._VARIABLE_REASON_PREFIXES:
            if text == prefix or text.startswith(prefix + ":"):
                return prefix
        return cls._NUMERIC_RUN.sub("#", text)

    def _verdict_bar(self) -> dict[str, Any]:
        """The ``bar`` JSON archived with each verdict.

        Extracted verbatim from ``_record_verdicts`` so a domain with a registered
        bar (:class:`WeatherTournament`) can name its version beside these four
        keys. Every other domain archives exactly this dict; an override may only
        ADD keys, never change these.
        """
        return {
            "dsr_floor": self.AUTO_PROMOTE_DSR_FLOOR,
            "streak_required": self.AUTO_PROMOTE_STREAK_REQUIRED,
            "ic_delta_required": self.AUTO_PROMOTE_IC_DELTA_REQUIRED,
            "baseline_ic": self._baseline_reference_ic(),
        }

    def _verdict_key(
        self, decision: AutoPromoteDecision, entry: Any, spec: dict[str, Any], stage: str
    ) -> str:
        """Idempotency key: stable across a re-run, distinct per real event.

        The discriminator is the challenger's round count when it is on the
        leaderboard — ``is None``, NOT truthiness, because ``n_rounds == 0`` is a
        real round count and 0 is falsy, so an ``or`` chain silently sent every
        zero-round challenger down the fallback.

        Deactivations pass an EMPTY leaderboard and fall back to the challenger's
        ``created_at`` rather than today's date, because a date fallback made a
        deactivation retried the next day look like a second event and made a
        batch straddling UTC midnight self-inconsistent.

        NOTE on the rationale, corrected after checking the code rather than
        assuming: an earlier comment justified ``created_at`` by "a challenger
        pruned, re-registered and pruned again gets a new key". **That scenario
        cannot occur.** ``register_challenger`` RAISES on a duplicate name, so a
        deactivated entry persists and its ``created_at`` never changes. The real
        justification is narrower and still sound: ``created_at`` is invariant for
        a given challenger, so a deactivation is archived exactly once per
        (challenger, reason) no matter how often the prune is retried — which is
        correct, since ``prune_underperformers`` only ever considers ACTIVE
        challengers and cannot re-deactivate one.
        """
        # A bar reference is a STRUCTURAL invariant, not a per-round verdict:
        # "baselines are never candidates" never changes. Keying it on the round
        # count would append an identical row every round forever — the same
        # unbounded noise the phantom IC rejections produced, just honestly
        # labelled. One row per (stage, domain, baseline) is the whole signal.
        if decision.reason == BASELINE_REASON:
            return "|".join([stage, self.domain, decision.challenger_name, BASELINE_REASON])

        n_rounds = getattr(entry, "n_rounds", None)
        if n_rounds is not None:
            discriminator = str(n_rounds)
        else:
            created_at = spec.get("created_at")
            if created_at:
                discriminator = str(created_at)
            else:
                # Degraded: with no round count AND no registration epoch, every
                # verdict for this (challenger, reason) shares one key forever, so
                # only the first is ever recorded. That is the silent-vanishing
                # failure this whole revision exists to prevent, so it is LOUD.
                discriminator = "no-epoch"
                logger.warning(
                    "verdict archive: DEGRADED key for %s/%s (stage=%s) — no n_rounds and no "
                    "created_at, so only the FIRST verdict for this reason will ever persist",
                    self.domain,
                    decision.challenger_name,
                    stage,
                )
        return "|".join(
            [
                stage,
                self.domain,
                decision.challenger_name,
                discriminator,
                self._stable_reason(decision.reason),
            ]
        )

    def _current_regime(self) -> Any:
        """The macro regime as of now, or None if unavailable.

        A None regime is a perfectly valid row — the archive records NULL with a
        reason rather than defaulting to a bucket — so every failure here is
        swallowed rather than propagated.
        """
        try:
            from sibyl.domains.shared.macro_provider import MacroDataProvider
            from sibyl.research.regime_label import compute_macro_v1

            return compute_macro_v1(
                MacroDataProvider().load(),
                decision_date=datetime.now(UTC).date(),
                domain=self.domain,
            )
        except Exception:  # noqa: BLE001
            logger.debug("verdict archive: regime unavailable", exc_info=True)
            return None

    def _candidate_n_active(self, leaderboard: list[LeaderboardEntry]) -> int:
        """The Šidák count ``auto_promote_eligible`` hands the strict gate: the entries
        that could actually be promoted (see ``_promotable_active_count``; the
        leaderboard includes the bar), through ``_effective_n_trials``."""
        n_candidates = sum(
            1
            for e in leaderboard
            if not self._is_baseline(
                e.challenger_name, self.state.challengers.get(e.challenger_name)
            )
        )
        return self._effective_n_trials(max(n_candidates, 1))

    def _verdict_detail(self, decision: AutoPromoteDecision) -> dict[str, Any]:
        """Extra ``reason_detail`` keys for one archived verdict. None here, so every
        domain's archive rows are as before; weather adds its paired-gate snapshot (D6)."""
        return {}

    def auto_promote_eligible(
        self,
        leaderboard: list[LeaderboardEntry],
        registry: Any,
        *,
        dsr_floor: float | None = None,
        streak_required: int | None = None,
        ic_delta_required: float | None = None,
        backtest_gate: bool = False,
        _gate_fn: Any = None,
        _register_fn: Any = None,
        _prereg_db: Any = None,
        # A SEPARATE seam from _prereg_db on purpose. Reusing the
        # pre-registration handle made the verdict archive write into it, which
        # broke tests that legitimately assert "the equities path pre-registers
        # nothing". Two unrelated stores must not share one test double.
        _verdict_db: Any = None,
    ) -> list[AutoPromoteDecision]:
        """Promote each leaderboard entry that meets the strict gates.

        Returns one :class:`AutoPromoteDecision` per inspected entry —
        the caller can filter to ``promoted=True`` to count actions.

        ``registry`` is duck-typed: only needs ``promote(model_id,
        to_status)`` matching :class:`sibyl.models.registry.ModelRegistry`.

        ``backtest_gate`` (opt-in; the autopilot cron sets it) inserts the ADR-021
        two-stage entry gate between the cheap point gate and ``registry.promote``:
        stage 2 confirms the challenger beats the frozen incumbent on
        fold-embargoed Δ-IC, and T3 trains + registers a full-data artifact so a
        genuinely-unregistered winner ships instead of hard-failing. Default OFF ⇒
        every legacy caller keeps today's behaviour exactly. ``_gate_fn`` /
        ``_register_fn`` / ``_prereg_db`` are test seams.
        """
        decisions: list[AutoPromoteDecision] = []
        effective_dsr_floor = dsr_floor if dsr_floor is not None else self.AUTO_PROMOTE_DSR_FLOOR
        effective_streak_required = (
            streak_required if streak_required is not None else self.AUTO_PROMOTE_STREAK_REQUIRED
        )
        effective_ic_delta = (
            ic_delta_required
            if ic_delta_required is not None
            else self.AUTO_PROMOTE_IC_DELTA_REQUIRED
        )
        effective_n_active = self._candidate_n_active(leaderboard)
        for entry in leaderboard:
            # STRUCTURAL refusal, before any arithmetic. The bar is not a
            # candidate for itself, and saying so by ROLE — rather than relying
            # on `mean_ic < baseline + delta` being tautologically true — closes
            # a latent safety bug: with `ic_delta_required <= 0` that comparison
            # stops rejecting, the incumbent guard below cannot match a
            # `<parent>_baseline` name, and production would be shadow-promoted
            # under a second name. A safety property must not rest on the sign
            # of a tunable constant.
            if self._is_baseline(
                entry.challenger_name, self.state.challengers.get(entry.challenger_name)
            ):
                decisions.append(
                    AutoPromoteDecision(
                        challenger_name=entry.challenger_name,
                        model_id=None,
                        promoted=False,
                        reason=BASELINE_REASON,
                    )
                )
                continue
            eligible, reason = self.is_auto_promotable(
                entry,
                dsr_floor=effective_dsr_floor,
                streak_required=effective_streak_required,
                ic_delta_required=effective_ic_delta,
                # Šidák splits over the CONCURRENT comparison set = the board
                # size (capped), the count it actually models — NOT the all-time
                # cumulative_trials ratchet (#35).
                n_active=effective_n_active,
            )
            if not eligible:
                decisions.append(
                    AutoPromoteDecision(
                        challenger_name=entry.challenger_name,
                        model_id=None,
                        promoted=False,
                        reason=reason,
                    )
                )
                continue
            spec = self.state.challengers.get(entry.challenger_name) or {}
            # ADR-021 §0 mis-key fix: the promotion target is the TRAINED
            # CHALLENGER artifact — keyed by the challenger's OWN name (its
            # ``models/<challenger_name>/`` dir + registry id) — NEVER
            # ``spec.parent_model_id`` (the incumbent, e.g. equities_v7).
            # The old ``spec.get("parent_model_id") or entry.challenger_name``
            # promoted the parent: a winning variant re-shadowed the incumbent
            # (and ModelRegistry.promote()'s demote-sweep would deprecate the
            # legitimate shadow), so the variant never shipped. parent_model_id
            # stays on the spec purely as lineage; it must never be a target.
            parent_model_id = spec.get("parent_model_id") or ""
            model_id = self.model_id_for(entry.challenger_name)
            # An entry whose own name IS its parent is the incumbent, not a
            # distinct challenger — promoting it to shadow_production would
            # re-shadow production. Refuse (the exact mis-key symptom).
            if parent_model_id and model_id == parent_model_id:
                decisions.append(
                    AutoPromoteDecision(
                        challenger_name=entry.challenger_name,
                        model_id=model_id,
                        promoted=False,
                        reason=(
                            "incumbent (challenger_name == parent_model_id) — "
                            "refusing self-promotion"
                        ),
                    )
                )
                continue
            # ADR-005 §5 gate (D2) — applies ONLY to DL/NN challengers tagged
            # "dl_expert". Plain LightGBM/XGBoost challengers (empty tags) skip
            # this block. Fail-closed: gate import/eval failure → held.
            if "dl_expert" in (spec.get("tags") or []) and not _tournament_adr005_bypass():
                try:
                    from sibyl.learning.adr005_gate import evaluate_adr005_preconditions

                    pre = evaluate_adr005_preconditions()
                    if not pre.passed:
                        logger.info(
                            "adr005 gate held auto-promote of %s (%s): %s",
                            entry.challenger_name,
                            model_id,
                            pre.reason,
                        )
                        decisions.append(
                            AutoPromoteDecision(
                                challenger_name=entry.challenger_name,
                                model_id=model_id,
                                promoted=False,
                                reason=Reason(ReasonCode.ADR005_HOLD, f"adr005_gate:{pre.reason}"),
                            )
                        )
                        continue
                except Exception as gate_exc:  # noqa: BLE001 — fail-closed
                    logger.warning(
                        "adr005 gate import/eval failed for %s — holding promotion: %s",
                        entry.challenger_name,
                        gate_exc,
                    )
                    decisions.append(
                        AutoPromoteDecision(
                            challenger_name=entry.challenger_name,
                            model_id=model_id,
                            promoted=False,
                            reason=Reason(
                                ReasonCode.ADR005_EVAL_ERROR, f"adr005_gate:eval_error:{gate_exc}"
                            ),
                        )
                    )
                    continue
            # ── ADR-021 two-stage ENTRY gate (opt-in, autopilot-cron only) ──
            # Stage 1 (cheap, above): is_auto_promotable IC/DSR/streak point gate.
            # Stage 2 (expensive, here): fold-embargoed Δ-IC lower bound vs the
            # FROZEN incumbent — confirms the winner GENERALIZES; then T3 trains +
            # registers a full-data artifact so registry.promote() has a target
            # (instead of the legacy no_registered_artifact HARD FAIL). Default OFF
            # ⇒ every legacy caller keeps today's behaviour.
            if backtest_gate:
                try:
                    # entry name is the fallback; a stored spec.name (if present)
                    # overrides it. Guards the empty-spec state/leaderboard mismatch.
                    spec_obj = _challenger_spec_from_dict({"name": entry.challenger_name, **spec})
                except Exception as exc:  # noqa: BLE001 — bad spec ⇒ hold, never promote
                    decisions.append(
                        AutoPromoteDecision(
                            challenger_name=entry.challenger_name,
                            model_id=model_id,
                            promoted=False,
                            reason=Reason(ReasonCode.SPEC_ERROR, f"spec_error:{exc}"),
                        )
                    )
                    continue
                confirmed, gate_reason = self._backtest_gate_confirms(spec_obj, _gate_fn=_gate_fn)
                if not confirmed:
                    decisions.append(
                        AutoPromoteDecision(
                            challenger_name=entry.challenger_name,
                            model_id=model_id,
                            promoted=False,
                            reason=gate_reason,
                        )
                    )
                    continue
                registered_ok, reg_reason = self._ensure_shadow_artifact(
                    spec_obj, model_id, registry, _register_fn=_register_fn
                )
                if not registered_ok:
                    decisions.append(
                        AutoPromoteDecision(
                            challenger_name=entry.challenger_name,
                            model_id=model_id,
                            promoted=False,
                            reason=reg_reason,
                        )
                    )
                    continue
            # Idempotency + artifact-registration guard.
            #
            # Idempotency (audit 2026-06-09 F#31): repeated
            # auto_promote_eligible calls over the same leaderboard
            # re-promoted + re-emitted lessons/chat-actions for models
            # already in shadow_production (the 8-model double burst of
            # 2026-06-04).
            #
            # Artifact registration (ADR-021 §0): now that ``model_id`` is the
            # challenger itself, a *positively* unregistered challenger
            # (``registry.get`` returns None) must HARD FAIL — never fall
            # through to promote the parent. ``registered`` stays True
            # (fail-open) only when the registry can't be queried: a duck-typed
            # promote-only registry, or a get() that raises (infra hiccup must
            # not block) — registry.promote() is then the backstop. NOTE:
            # train_challenger_model() writes ``models/<challenger>/`` to disk
            # but does NOT register a ModelEntry yet, so equities additions /
            # formula challengers hard-fail here today (safe) until that
            # registration is wired — flagged for human.
            registry_has_get = hasattr(registry, "get")
            current = None
            current_status = None
            registered = True
            if registry_has_get:
                try:
                    current = registry.get(model_id)
                    current_status = getattr(current, "status", None)
                    registered = current is not None
                except Exception as exc:  # noqa: BLE001 — guard must never block on infra
                    if not self._STATUS_READ_FAILS_OPEN:
                        logger.warning(
                            "auto-promote: %s's registry status could not be read (%s: %s); "
                            "it is not promoted (the %s status read fails closed)",
                            model_id,
                            type(exc).__name__,
                            exc,
                            self.domain,
                        )
                        decisions.append(
                            AutoPromoteDecision(
                                challenger_name=entry.challenger_name,
                                model_id=model_id,
                                promoted=False,
                                reason=Reason(
                                    ReasonCode.REGISTRY_UNREADABLE,
                                    f"{model_id}'s registry status could not be read "
                                    f"({type(exc).__name__}); no promotion on an unknown",
                                ),
                            )
                        )
                        continue
                    current_status = None
                    registered = True
            if current_status == "shadow_production":
                decisions.append(
                    AutoPromoteDecision(
                        challenger_name=entry.challenger_name,
                        model_id=model_id,
                        promoted=False,
                        reason="already shadow_production (idempotent skip)",
                    )
                )
                continue
            if not registered:
                decisions.append(
                    AutoPromoteDecision(
                        challenger_name=entry.challenger_name,
                        model_id=model_id,
                        promoted=False,
                        reason=(
                            f"no_registered_artifact:{model_id} — refusing to "
                            "promote (parent must never be the target)"
                        ),
                    )
                )
                logger.warning(
                    "auto-promote HARD FAIL: challenger %s has no registered "
                    "artifact (model_id=%s); refusing to promote — never falls "
                    "back to parent %s",
                    entry.challenger_name,
                    model_id,
                    parent_model_id or "<unknown>",
                )
                continue
            try:
                # ADR-021: freeze the live-gate trial (incumbent + metric + thresholds) the
                # moment the challenger earns shadow_production (crypto's and weather's
                # flips happen here, not in the retrain loop). The hook keeps today's
                # fail-soft order for every domain but weather, whose flip is conditional
                # and commits WITH its pre-registration (RSI S3a-1 (b)).
                # The flip fills ``identity`` when it moves the θ: the version it was bound
                # to and the id of the trial ITS pre-registration created (weather's; ADR-026
                # M4 binds the promotion's verdict to exactly that trial).
                identity: dict[str, Any] = {}
                refused = self._flip_to_shadow(
                    model_id, spec, registry, current=current, reason=reason,
                    _prereg_db=_prereg_db, identity=identity,
                )  # fmt: skip
                if refused is not None:
                    decisions.append(
                        AutoPromoteDecision(
                            challenger_name=entry.challenger_name,
                            model_id=model_id,
                            promoted=False,
                            reason=refused,
                        )
                    )
                    continue
                decisions.append(
                    AutoPromoteDecision(
                        challenger_name=entry.challenger_name,
                        model_id=model_id,
                        promoted=True,
                        reason=reason,
                        model_version=identity.get("model_version"),
                        trial_id=identity.get("trial_id"),
                    )
                )
                logger.info(
                    "auto-promoted %s (model_id=%s) to shadow_production: %s",
                    entry.challenger_name,
                    model_id,
                    reason,
                )
                # Best-effort lesson row — Mac sessions can query
                # "auto-promotions this week" via sibyl_lessons(kind=
                # 'auto_promotion'). Never blocks the promotion path.
                # Suppressed under SIBYL_TEST_MODE: unit-test fixtures
                # running this path on a dev box with prod DB env wrote
                # real auto_promotion lessons + PROMOTE chat-actions into
                # prod PG (audit 2026-06-09 F#31 — m_plain/m_loose/
                # v7-orphan pollution). tests/conftest.py sets it to "1".
                if os.environ.get("SIBYL_TEST_MODE") == "1":
                    continue

                # Closes over loop-local names (entry, model_id, parent_model_id,
                # reason, current_status) all bound above, plus the pre-loop
                # effective_* thresholds. SAFE ONLY because it is invoked
                # synchronously in this same iteration (both call sites below) —
                # never stored/deferred, so no late-binding capture. Keep this
                # def AND both call sites inside the loop body.
                def promotion_evidence() -> dict[str, Any]:
                    return {
                        "challenger_name": entry.challenger_name,
                        "model_id": model_id,
                        "parent_model_id": parent_model_id,
                        "mean_ic": entry.mean_ic,
                        "baseline_ic": self._baseline_reference_ic(),
                        "ic_delta_required": effective_ic_delta,
                        "deflated_sharpe": entry.deflated_sharpe,
                        "dsr_floor": effective_dsr_floor,
                        "consecutive_lead_rounds": entry.consecutive_lead_rounds,
                        "streak_required": effective_streak_required,
                        "n_active": effective_n_active,
                        "gate_reason": reason,
                        "source_ticket_id": entry.source_ticket_id,
                        "registry_status_before": current_status,
                        "registry_status_after": "shadow_production",
                    }

                try:
                    from sibyl.learning.lessons import LessonsStore

                    LessonsStore().write(
                        source="auto:tournament",
                        kind="auto_promotion",
                        domain=self.domain,
                        summary=(
                            f"auto-promoted {model_id} to shadow_production "
                            f"(challenger={entry.challenger_name})"
                        ),
                        detail={**promotion_evidence(), "n_rounds": entry.n_rounds},
                        links={"model_id": model_id},
                        confidence=entry.deflated_sharpe,
                        caused_by_ticket_id=entry.source_ticket_id,
                    )
                except Exception:  # noqa: BLE001
                    logger.debug("lesson write failed", exc_info=True)
                # P0-6: emit chat-action so operators see auto-promote
                # in the portal's "Recent" pane + structured audit. Best-
                # effort; chat_actions outage must not block promote.
                try:
                    from sibyl.chat_ops.actions import ChatActions

                    ChatActions().record_auto_executed(
                        kind="PROMOTE",
                        payload={
                            "target_status": "shadow_production",
                            "domain": self.domain,
                            **promotion_evidence(),
                        },
                        actor="auto:tournament",
                        outcome={"promoted_to": "shadow_production"},
                    )
                except Exception:  # noqa: BLE001
                    logger.debug("chat-action emit failed", exc_info=True)
            except Exception as exc:  # noqa: BLE001
                decisions.append(
                    AutoPromoteDecision(
                        challenger_name=entry.challenger_name,
                        model_id=model_id,
                        promoted=False,
                        reason=f"registry.promote failed: {exc}",
                    )
                )
                logger.warning("auto-promote of %s failed: %s", entry.challenger_name, exc)
        # Archive every terminal decision, INCLUDING the rejections this method
        # has always computed and every caller has always discarded. Fail-soft
        # and control-flow-free: it cannot change what was promoted above.
        self._record_verdicts(decisions, leaderboard, _db=_verdict_db, _registry=registry)
        return decisions


# ---------------------------------------------------------------------
# Per-domain subclasses
# ---------------------------------------------------------------------


def _invalid_bar_reason(value: Any) -> str:
    """Why ``value`` is not a usable IC bar, or "" if it is.

    The SAME shape checks `resolve_gate_bar` applies to a resolved bar. They
    existed only there, so the constructor-override path — the one the tests and
    every ad-hoc caller actually use — accepted `True` (a 1.0 bar, since bool is
    an int subclass), NaN (every comparison false, so nothing ever prunes or
    promotes), a negative bar (inverts every `>=`), and 5.63 (prunes the whole
    board). A guard on one branch of two is not a guard.
    """
    if isinstance(value, bool):
        return "a boolean is not a measurement"
    if not isinstance(value, (int, float)):
        return f"not a number ({type(value).__name__})"
    v = float(value)
    if not math.isfinite(v):
        return "not finite"
    if v < 0:
        return "negative — it would invert every comparison that consumes it"
    if v > 1:
        return "greater than 1.0 — not a rank correlation"
    return ""


def _resolve_equity_bar(path: Path | str) -> BarResolution:
    """Load the equities gate bar from model metadata, or a refusal.

    Fail-SOFT on IO (an absent or unreadable metadata file yields an unresolved
    bar, never an exception) but fail-CLOSED on meaning: the returned
    ``BarResolution`` carries no number unless the bar was present, labelled
    with its basis, and on the current basis. Callers must handle the refusal;
    there is deliberately no default to fall back to.

    Deferred import: ``sibyl.autopilot`` and ``sibyl.research`` already import
    each other function-locally to avoid a hard cycle, and this follows that
    established shape rather than adding the first module-level edge.
    """
    from sibyl.autopilot.equities_gate import BarResolution, resolve_gate_bar

    p = Path(path)
    try:
        meta = json.loads(p.read_text())
    except (OSError, ValueError) as exc:
        return BarResolution(None, None, f"could not read {p}: {exc}", str(p))
    if not isinstance(meta, dict):
        return BarResolution(None, None, f"{p} is not a JSON object", str(p))
    return resolve_gate_bar(meta, source=str(p))


class EquityTournament(Tournament):
    """Equity-specific tournament — preserves the legacy public API.

    Backward-compat shim: existing callers (``research_cli.py``,
    ``scripts/tournament_rank.py``, ``scripts/hypothesis_to_tournament.py``)
    instantiate ``EquityTournament()`` with no args; the defaults match
    what they historically got. New code should prefer
    :func:`sibyl.research.tournament_registry.get_tournament("equities")`
    so the registry can substitute a configured instance later.
    """

    #: Where the bar comes from when the caller does not supply one. Read at
    #: construction, never cached across processes — a rebaseline that rewrites
    #: this file must reach the next tournament run without a code change.
    #:
    #: Anchored to the REPO ROOT, not the process CWD. A relative path resolves
    #: against wherever the daemon happens to have been started, so a timer with
    #: a different WorkingDirectory would silently find no metadata, refuse
    #: every bar, and go quiet — fail-closed, but dead on arrival with no signal.
    BAR_METADATA_PATH = Path(__file__).resolve().parents[3] / "models/equities_v7/metadata.json"
    BAR_IS_EXTERNAL = True

    def __init__(
        self,
        *,
        state_path: Path | str | None = None,
        baseline_ic: float | None = None,
        promotion_ic_delta: float = 0.01,
        promotion_streak_required: int = 4,
        max_active: int = MAX_ACTIVE_CHALLENGERS,
        bar_metadata_path: Path | str | None = None,
    ) -> None:
        # THE BAR IS RESOLVED, NOT WRITTEN DOWN. This constructor carried
        # `baseline_ic: float = 0.139` — v7's rank IC as measured before
        # ADR-028 (2026-08-04) found the trainer had sampled dates positionally
        # inside a per-ticker loop, so the "cross-sections" a cross-sectional
        # ranker was scored on held a median ~27 names out of 439. The corrected
        # figures are rank_ic 0.0474 and a gate bar of 0.0563; 0.139 was retired
        # to `invalidated_metrics_pre_2026_08_04` in the same metadata file.
        #
        # The literal did not move, because a literal has nothing to move it.
        # It stayed the auto-prune AND promotion threshold for this domain --
        # STATIC_BASELINE_RELIABLE was hand-set True and vouched for it -- so
        # challengers were measured against a bar ~2.9x the deployed model's
        # corrected performance. On the 2026-09-01 roster, 1 of 173 scored
        # rounds cleared 0.139 while 16 cleared 0.0563, and promotion required
        # 0.149 against a best-ever 0.1437: unreachable by construction. That is
        # the ADR-024/ADR-025 fictional-bar anti-pattern in its FOURTH sighting,
        # and `autopilot/equities_gate.py` -- written to cure the third -- was
        # never wired to this caller.
        # NOTE: `self._bar` must be assigned BEFORE `super().__init__()`, since
        # `STATIC_BASELINE_RELIABLE` reads it. Do not reorder.
        self._bar = _resolve_equity_bar(bar_metadata_path or self.BAR_METADATA_PATH)
        # An explicit bar OVERRIDES resolution, and the override is tracked. A
        # caller-supplied number is not the measured one, so it must not inherit
        # the measured one's provenance: `STATIC_BASELINE_RELIABLE` would keep
        # vouching while `_static_bar_source()` stamped every prune with
        # "metadata.json#gate_bar_rank_ic" for a value metadata never supplied.
        # That is the incident's own shape — a flag still vouching after the
        # number it vouched for was replaced — and it would corrupt the exact
        # query the stamp exists to answer ("which deactivations used the bad
        # bar?"). Tests legitimately pass an explicit bar, so this path is
        # exercised often; it must be honest rather than merely available.
        self._bar_overridden = baseline_ic is not None
        if self._bar_overridden:
            # VALIDATE THE OVERRIDE TOO. The numeric refusals (bool, non-finite,
            # negative, > 1.0) were implemented on the RESOLVED path and left
            # open on the path callers actually use, so `baseline_ic=True`
            # became a 1.0 bar and `float("nan")` made every comparison false.
            # Fail-closed on one branch only is not fail-closed.
            bad = _invalid_bar_reason(baseline_ic)
            if bad:
                raise ValueError(
                    f"baseline_ic={baseline_ic!r} is not a usable bar: {bad}. "
                    "An explicit bar is still a measurement claim and is held to "
                    "the same shape as a resolved one."
                )
            # An explicit argument is a DELIBERATE act at the call site; the
            # incident was an invisible DEFAULT. So an override is honoured for
            # prune and promotion alike — the asymmetry in the previous revision
            # (prune refused it, promotion compared against it) meant the number
            # the code called "never vouched for" was the live promotion bar.
            # What it does NOT inherit is the measured bar's PROVENANCE; see
            # `_static_bar_source`.
            logger.warning(
                "equities bar OVERRIDDEN to %s by the caller — resolved value was "
                "%s (%s). Prune and promotion will both use the override; its "
                "provenance is recorded as unverified.",
                baseline_ic,
                self._bar.bar,
                self._bar.reason or "resolved",
            )
        elif self._bar.resolved:
            baseline_ic = self._bar.bar
        else:
            # Surface the refusal. `_resolve_equity_bar` records WHY it refused
            # and nothing ever read it, so an unresolvable bar was silently
            # dead-on-arrival: prune info-skips, promotion refuses, and the
            # system looks healthy while never doing either.
            logger.error(
                "equities bar unresolved (%s) — auto-prune and promotion are "
                "DISABLED for this domain until the bar's provenance is fixed",
                self._bar.reason or "no reason recorded",
            )
        super().__init__(
            domain="equities",
            state_path=state_path,
            baseline_ic=baseline_ic,
            promotion_ic_delta=promotion_ic_delta,
            promotion_streak_required=promotion_streak_required,
            max_active=max_active,
        )

    @_InstanceOnlyFlag
    def STATIC_BASELINE_RELIABLE(self) -> bool:  # noqa: N802 — overrides a class const
        """DERIVED, never hand-set.

        A bar is a trustworthy prune threshold exactly when the bar IN USE is
        the one that resolved with provenance on the current basis. The previous
        hand-set ``True`` was a standing assertion about a number nobody
        re-checked; it kept vouching for ``0.139`` for four weeks after ADR-028
        retired it. Tying the flag to the resolution makes the assertion
        re-evaluate itself every run.

        A VALIDATED constructor override counts. It is a deliberate act at the
        call site, unlike the invisible default that caused the incident, and it
        is held to the same numeric shape as a resolved bar. Treating it as
        unreliable while `_baseline_reference_ic()` still returned it made prune
        and promotion disagree about the same number — the worse failure.
        Provenance is tracked separately, in `_static_bar_source`.
        """
        return self._bar_overridden or self._bar.resolved

    def _static_bar_source(self) -> str:
        if self._bar_overridden:
            # NEVER attribute an overridden bar to the metadata. The stamp is
            # read to re-adjudicate past prunes after a bar is invalidated; a
            # false provenance corrupts precisely that query.
            return "constructor_override(unverified)"
        return f"{self._bar.source}#metrics.gate_bar_rank_ic[{self._bar.basis}]"


class CryptoTournament(Tournament):
    """Crypto-specific tournament — uses validator-outcome Brier-skill as metric.

    Crypto challengers don't have a clean cross-sectional ranking task
    like equities, so the natural metric is Brier-skill on settled
    contracts. Stored as ``baseline_ic = 1 - brier_score`` (i.e. higher
    is better, matching the rest of the harness's comparison logic).

    The 0.75 constant below is now only a FALLBACK: the gate prefers the
    measured trailing mean IC of the ``crypto_v16b_baseline`` challenger
    (see ``_baseline_reference_ic``). The hardcoded 0.75 (Brier 0.25) was a
    guess at v16b's performance; the live baseline challenger actually scores
    ~0.51 in the same rounds, so the fixed bar was unbeatable and blocked
    every v17 expert from promoting (flywheel audit #5). The dynamic baseline
    makes "beat production" track production's real measured score.

    Promotion deltas are tighter than equities (0.005 vs 0.01) because
    Brier-skill is a more stable estimator than Spearman IC; small
    improvements are real signal rather than noise.
    """

    def __init__(
        self,
        *,
        state_path: Path | str | None = None,
        baseline_ic: float = 0.75,  # 1 - 0.25 brier baseline
        promotion_ic_delta: float = 0.005,
        promotion_streak_required: int = 4,
        max_active: int = MAX_ACTIVE_CHALLENGERS,
    ) -> None:
        super().__init__(
            domain="crypto",
            state_path=state_path,
            baseline_ic=baseline_ic,
            promotion_ic_delta=promotion_ic_delta,
            promotion_streak_required=promotion_streak_required,
            max_active=max_active,
        )


# Stage 3d binary-domain tournaments. All five use the generic
# Brier-skill scorer (score_round_for_binary_challenger with
# domain=...) and inherit the same baseline_ic semantics: higher is
# better, where ic = 1 - brier_score on settled contracts. Per-domain
# baselines are conservative starts — refine after first 4 weekly
# rounds of real data. Promotion deltas mirror crypto's 0.005 because
# Brier-skill is a more stable estimator than Spearman IC.


class NFLTournament(Tournament):
    """NFL-specific tournament — Brier-skill on settled prediction-market contracts.

    Baseline 0.636 = the honest LF-v4 rebaseline bar (nfl_lf4_20260711
    val-2025 accuracy, ADR-024). The previous 0.62 derived from nfl_v3's
    "published 61.8% accuracy" — a number ADR-024 declared INVALID
    (leakage-era: nfl_v3's 418-feature set carried lookahead features), so
    challengers were under-barred by ~1.6 accuracy points vs the real
    incumbent. Rebaseline discipline (ADR-024 §Consequences): when
    production rebaselines, this default MUST move with it — the daily
    tournament run logs a static-bar warning precisely so a stranded bar is
    visible, not silent.
    """

    def __init__(
        self,
        *,
        state_path: Path | str | None = None,
        baseline_ic: float = 0.636,
        promotion_ic_delta: float = 0.005,
        promotion_streak_required: int = 4,
        max_active: int = MAX_ACTIVE_CHALLENGERS,
    ) -> None:
        super().__init__(
            domain="nfl",
            state_path=state_path,
            baseline_ic=baseline_ic,
            promotion_ic_delta=promotion_ic_delta,
            promotion_streak_required=promotion_streak_required,
            max_active=max_active,
        )


class MLBTournament(Tournament):
    """MLB-specific tournament — Brier-skill on settled prediction-market contracts.

    Baseline 0.55 is conservative; mlb_v1 has no published accuracy
    in CLAUDE.md and baseball is closer to a coin flip per game than
    NFL. Refine after first weekly rounds of validator-outcomes data.
    """

    def __init__(
        self,
        *,
        state_path: Path | str | None = None,
        baseline_ic: float = 0.55,
        promotion_ic_delta: float = 0.005,
        promotion_streak_required: int = 4,
        max_active: int = MAX_ACTIVE_CHALLENGERS,
    ) -> None:
        super().__init__(
            domain="mlb",
            state_path=state_path,
            baseline_ic=baseline_ic,
            promotion_ic_delta=promotion_ic_delta,
            promotion_streak_required=promotion_streak_required,
            max_active=max_active,
        )


class NHLTournament(Tournament):
    """NHL-specific tournament — Brier-skill on settled prediction-market contracts.

    Baseline 0.55 mirrors MLB: nhl_v1 has no published accuracy in
    CLAUDE.md, and per-game variance is high. NHL futures are
    handled separately via ``NHLFuturesModel`` (Cup/conference/
    division), not here.
    """

    def __init__(
        self,
        *,
        state_path: Path | str | None = None,
        baseline_ic: float = 0.55,
        promotion_ic_delta: float = 0.005,
        promotion_streak_required: int = 4,
        max_active: int = MAX_ACTIVE_CHALLENGERS,
    ) -> None:
        super().__init__(
            domain="nhl",
            state_path=state_path,
            baseline_ic=baseline_ic,
            promotion_ic_delta=promotion_ic_delta,
            promotion_streak_required=promotion_streak_required,
            max_active=max_active,
        )


#: The class thresholds WeatherTournament derives from its PROMOTION_BAR; a subclass may
#: not set them itself (see ``WeatherTournament.__init_subclass__``).
_BAR_DERIVED_THRESHOLDS = frozenset(
    {
        "AUTO_PROMOTE_IC_DELTA_REQUIRED",
        "AUTO_PROMOTE_STREAK_REQUIRED",
        "AUTO_PROMOTE_DSR_FLOOR",
        "AUTO_PROMOTE_MIN_PRED_STD",
    }
)


def _parse_utc(value: Any) -> datetime | None:
    """An ISO-8601 instant in UTC (naive means UTC), or None if unparseable."""
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt


def _utc_round_at(value: Any) -> str | None:
    """A weather round_at as it is stored and compared: the UTC isoformat of the instant
    (naive means UTC), the same format as ``datetime.now(UTC).isoformat()``, or None if
    unparseable. Round_at strings are ordered and matched as STRINGS (the paired walk's
    sort, family-matrix keys, the base lead streak's grouping), so one instant must have
    one spelling."""
    dt = _parse_utc(value)
    return None if dt is None else dt.astimezone(UTC).isoformat()


def _latch_override_message(name: str) -> str:
    return (
        f"{name} may not override is_auto_promotable: it is the weather paired gate "
        "(RSI PR-3b), and the PAIRED_GATE_ABSENT latch under a bar without one"
    )


#: The weather hooks that ARE the registered bar's guards. A subclass may not resolve any
#: of them to anything but WeatherTournament's own, checked at class creation AND at
#: construction (panel #2331 r5: a mixin could replace `_refuse_off_bar` itself).
#:
#: THREAT MODEL, stated once so the next reviewer can judge the boundary rather than find
#: its next layer: these checks defend against a subclass or mixin that overrides a hook,
#: sets a threshold, or skips the class hook — accidental or not. They do NOT, and cannot
#: in Python, stop a class that deliberately replaces WeatherTournament.__init__ AND skips
#: the class hook, or that replaces the BASE orchestration (auto_promote_eligible,
#: _record_verdicts); nor post-creation reassignment; nor a descriptor or metaclass that
#: shows these checks WeatherTournament's own hook while instances dispatch to another
#: (panel #2331 r6). Those are deliberate tampering; the controls for them are review and
#: the override-inventory test, not this module. The three drift checks call
#: ``WeatherTournament._refuse_off_bar`` non-virtually, so an instance attribute shadowing
#: it does not switch them off; that is hardening beyond the model, pinned by tests.
#:
#: Registering ANOTHER bar is not tampering: it is the forward path (RSI PR-3b registers
#: its own). The class thresholds follow that bar, its digest is archived with every
#: verdict, and the latch (``is_auto_promotable``, first below) holds under any bar.
#:
#: ``prune_underperformers`` is not a bar guard, but it is final for the same reason
#: (DESIGN D7): a subclass that replaced it could prune a family θ, and a pruned θ is
#: retired for good.
_PROTECTED_HOOKS = (
    "is_auto_promotable",
    "_refuse_off_bar",
    "_is_promotion_eligible",
    "_outcome_for",
    "_verdict_bar",
    "_verdict_key",
    "prune_underperformers",
    # RSI S3a-1 (b): an override could flip through `promote` again, sweeping the shadow
    # tier's holder and leaving the θ without its pre-registered trial.
    "_flip_to_shadow",
)


def weather_max_active() -> int:
    """The weather roster's default capacity: the baseline plus the whole challenger
    family, DERIVED from ``weather_predictor.FAMILY_BUDGET`` (RSI PR-5 r1 DOC), so a new
    family budget moves it too. The factory builds ``WeatherTournament()`` with no
    arguments, and the baseline counts as active, so the base default of 10 would hold
    only 9 of the family. Imported lazily: this module is on the trading path
    (``trading/sleeves/scoring.py``), and the family module pulls in the weather
    fitness stack."""
    from sibyl.research.weather_predictor import FAMILY_BUDGET

    return FAMILY_BUDGET + 1


def _refuse_hook_overrides(cls: type) -> None:
    """Raise ``TypeError`` if ``cls`` resolves a protected hook to anything but
    WeatherTournament's own (MRO-resolved, so a mixin ahead of it counts)."""
    for hook in _PROTECTED_HOOKS:
        if getattr(cls, hook) is not getattr(WeatherTournament, hook):
            if hook == "is_auto_promotable":
                raise TypeError(_latch_override_message(cls.__name__))
            if hook == "prune_underperformers":
                raise TypeError(
                    f"{cls.__name__} may not override prune_underperformers: the weather "
                    "challenger family is exempt from auto-prune (DESIGN D7), and a pruned "
                    "θ is retired for good"
                )
            raise TypeError(
                f"{cls.__name__} may not override {hook}: it is one of the weather "
                "promotion bar's guards, and final"
            )


@dataclass
class _GateRun:
    """One ``WeatherTournament.auto_promote_eligible`` run: each candidate's gate
    result, the paired gate's verdicts, and the one selection (D3)."""

    results: dict[str, tuple[bool, str]] = field(default_factory=dict)
    verdicts: dict[str, Any] = field(default_factory=dict)
    selected: str | None = None
    #: Passers this run may not promote to shadow, and why (RSI S3-pre): decided
    #: before the ranking, so a withheld passer is never the selection.
    withheld: dict[str, Any] = field(default_factory=dict)
    #: REGISTRY_WRITE_FAILED's and PREREGISTRATION_FAILED's evidence per model_id (its
    #: ``kind``, the exception's type, SQLSTATE, constraint, errno and message),
    #: archived in the verdict's reason_detail.
    write_failures: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: The Šidák count this run judged with, and the leaderboard it was computed for,
    #: so the base loop reuses it rather than reading the family count a second time.
    n_active: int | None = None
    board_id: int | None = None


#: The two INFRASTRUCTURE failures at the weather flip (RSI S3a-1): archived once per
#: ROUND (a ``|run:<run_as_of>`` key segment), so #2427's watch can count repeats.
_PER_ROUND_CODES = frozenset({ReasonCode.REGISTRY_WRITE_FAILED, ReasonCode.PREREGISTRATION_FAILED})


def _exc_evidence(exc: BaseException) -> dict[str, Any]:
    """What a failed write's exception says: its type, and the database's own code,
    constraint and errno when it carries them."""
    return {
        "exc_type": type(exc).__name__,
        "pgcode": getattr(exc, "pgcode", None),
        "constraint": getattr(getattr(exc, "diag", None), "constraint_name", None),
        "errno": getattr(exc, "errno", None),
        "message": str(exc)[:300],
    }


class WeatherTournament(Tournament):
    """Weather-specific tournament — Brier-skill against the VENUE's verdict.

    Scored by :func:`sibyl.research.weather_fitness.score_round_for_weather_venue`,
    not the jsonl scorer the other binary domains use: the jsonl's weather labels are
    our own settler's, and 797 of 1,752 of them disagree with Kalshi (2026-09-24).

    ONE PRE-REGISTERED BAR (RSI PR-2). Every gate reads :data:`WEATHER_PROMOTION_BAR`
    (``weather-venue-bar-v2`` since RSI PR-3a scored events rather than cells; v1 had
    the same thresholds on the cell-mean rule): the lead streak, the soft human-review
    flag and the strict auto-promotion gate share one ``ic_delta`` (0.02), and the soft
    flag's DSR floor is the strict one (0.6, not the base class's 0.5). The constructor
    takes no thresholds, and a per-call or instance value that differs from the bar is
    refused with ``ValueError``: a different threshold is a new bar version, not an
    argument.

    NO STATIC FALLBACK. The old ``baseline_ic=0.80`` came from the RETIRED label
    regime (the jsonl), not a venue-scored one, and the venue-scored incumbent itself
    measured ``ic`` 0.8027 once unpriced legs are scored as the rest of the ladder
    (Brier 0.1973 on the cell mean; gmk, read-only, 2026-09-24 20:23Z) and 0.7985 on
    the event rule (Brier 0.2015; 2026-09-24 23:15:31Z). Until the baseline challenger
    has scored a round there is no bar, and the decision is ``NO_BASELINE_BAR``.

    THE PAIRED GATE (RSI PR-3b, bar v3). The base strict gates compare an all-time
    mean over unpaired weekly rounds against the baseline's, and on the 1-Brier basis
    their DSR floor passes even the identity θ. So a pass of theirs is only a
    precondition. The decision is :func:`sibyl.research.weather_paired_gate.assess`:
    - per round, the family-corrected lower bound of the paired, per-event gain over
      the incumbent (K from the registry);
    - a streak of three such rounds, spaced, with disjoint events;
    - an evidence floor on target dates, climatology, and the scorecard's R2 PASS.
    It reads the persisted rounds, the family matrix of each round
    (``state.family_matrices``), ``trials_registry`` and ``r2_verdict``, all attached by
    the round script. At most one promotion per run (:meth:`auto_promote_eligible`), and
    shadow only: production stays operator-gated. A bar that names no paired gate (v1,
    v2) keeps the ``PAIRED_GATE_ABSENT`` latch.

    EXECUTABLE CHALLENGERS ONLY (RSI PR-4). :meth:`register_challenger` refuses a
    non-baseline spec without a predictor, and it stamps ``registered_at`` itself. A
    predictor challenger's round counts only if it falls after that registration, and
    a scored one only if it carries the registered θ's digest (:meth:`_round_counts`,
    :meth:`record_round`). Register with
    :func:`sibyl.research.weather_predictor.register_weather_challenger`, which also
    writes the registry row and counts the family's 12-θ budget.

    THE FAMILY IS NEVER AUTO-PRUNED (operator decision 2026-09-25, RSI PR-3b design
    D7). :meth:`prune_underperformers` exempts every θ the family trial count counts,
    and still prunes any other entry that meets the base criteria. A family θ is
    retired only by a direct call to :meth:`deactivate_challenger`.

    ``NO_MEAN_IC``, ``NO_BASELINE_BAR``, ``PAIRED_GATE_ABSENT`` and the paired gate's
    no-judgement codes are archived INSUFFICIENT, never FAIL: no judgement was rendered,
    and the archive's reader serves FAIL rows to the synthesizer as "already tried and
    failed". Every verdict's ``bar`` names the bar version and digest beside the
    thresholds in force, every idempotency key carries the digest, and an unscored
    challenger writes ONE ``no_mean_ic`` row per bar version rather than one per round.

    The old claim that weather_v2 "calibrates well" did not survive measurement: on
    the pre-#2289 record-only cohort it scored Brier 0.2549 against 0.1162 for the
    market's own quote (2026-09-24). Beating this incumbent is therefore NOT evidence
    of edge over the venue (the bar's ``edge_claim``); round notes carry the market's
    Brier beside the model's for exactly that reason.
    """

    PROMOTION_BAR: PromotionBar = WEATHER_PROMOTION_BAR
    REQUIRES_ACTIVE_BASELINE = True
    # Taken FROM the bar, not inherited: a later edit to the base class's
    # constants must not move a registered weather threshold.
    AUTO_PROMOTE_IC_DELTA_REQUIRED = WEATHER_PROMOTION_BAR.ic_delta
    AUTO_PROMOTE_STREAK_REQUIRED = WEATHER_PROMOTION_BAR.streak_required
    AUTO_PROMOTE_DSR_FLOOR = WEATHER_PROMOTION_BAR.dsr_floor
    AUTO_PROMOTE_MIN_PRED_STD = WEATHER_PROMOTION_BAR.min_pred_std
    # RSI S3-pre round 2: the base loop's own status read (after the withholding below)
    # fails CLOSED for weather too.
    _STATUS_READ_FAILS_OPEN = False

    #: Decisions that render no judgement on the challenger: never scored, no bar to
    #: compare against, every gate passed without the one that makes a pass meaningful,
    #: evidence the paired gate could not judge, or a passer another passer outranked
    #: (D4). INSUFFICIENT, never FAIL. A real loss (``MEAN_IC_BELOW_BAR``, a short
    #: streak, a low DSR, ``PAIRED_LB_BELOW_DELTA``, ``CLIMATOLOGY_FLOOR``) is NOT here
    #: and stays FAIL. ``PAIRED_GATE_ABSENT`` stays for verdicts archived under v1 and v2.
    _INSUFFICIENT_CODES = frozenset(
        {
            ReasonCode.NO_MEAN_IC,
            ReasonCode.NO_BASELINE_BAR,
            ReasonCode.PAIRED_GATE_ABSENT,
            ReasonCode.PAIRED_MISSING,
            ReasonCode.PAIRED_STREAK_INCOMPLETE,
            ReasonCode.ROUND_TOO_SMALL,
            ReasonCode.FAMILY_COUNT_UNREADABLE,
            ReasonCode.EVIDENCE_FLOOR_UNMET,
            ReasonCode.EVENT_RECORDS_DISAGREE,
            ReasonCode.R2_NOT_PASS,
            ReasonCode.R2_UNMEASURED,
            ReasonCode.NOT_SELECTED,
            ReasonCode.DSR_UNCOMPUTABLE,
            ReasonCode.SHADOW_OCCUPIED,
            ReasonCode.REGISTRY_UNREADABLE,
            ReasonCode.NOT_EXPERIMENTAL,
            ReasonCode.TRANSITION_REFUSED,
            ReasonCode.PREREGISTRATION_FAILED,
            ReasonCode.REGISTRY_WRITE_FAILED,
        }
    )

    def __init_subclass__(cls, **kwargs: Any) -> None:
        # The latch lives in `is_auto_promotable`; a subclass that resolves it to
        # anything else could return the base verdict and promote on the unpaired
        # gate. The override inventory test only sees subclasses its imports load, so
        # this refuses one wherever it is defined — until RSI PR-3b's paired gate
        # replaces the latch. Checked on the RESOLVED method, so a mixin ahead of
        # WeatherTournament in the MRO is refused too (panel #2331 r2). A subclass may
        # not define __init_subclass__ at all — even a cooperative one — since one that
        # skips super() switches this hook off for its descendants. A MIXIN ahead of us
        # with such a hook stops this hook from running at all; `__init__` repeats the
        # latch check at construction, which no class-creation path can skip. NOT
        # covered, and not claimed: reassigning the method on a class after instances
        # exist — deliberate monkeypatching.
        _refuse_hook_overrides(cls)  # every guard, not only the latch (see _PROTECTED_HOOKS)
        if "__init_subclass__" in cls.__dict__:
            raise TypeError(
                f"{cls.__name__} may not define __init_subclass__: it could switch off the "
                "weather latch guard for its own subclasses"
            )
        # The class thresholds FOLLOW the class's registered bar. They were bound once,
        # to the module bar, when WeatherTournament was defined — so a class registering
        # a bar with other thresholds (RSI PR-3b's streak 3, for one) was refused as
        # "drifted" against itself, and its weekly round would raise. They are DERIVED,
        # so a subclass setting one itself is refused rather than silently overwritten
        # (panel #2331 r3): a different threshold is a different registered bar.
        own = sorted(name for name in _BAR_DERIVED_THRESHOLDS if name in cls.__dict__)
        if own:
            raise TypeError(
                f"{cls.__name__} may not set {', '.join(own)}: the thresholds are derived "
                "from PROMOTION_BAR — register a bar instead"
            )
        bar = cls.PROMOTION_BAR
        cls.AUTO_PROMOTE_IC_DELTA_REQUIRED = bar.ic_delta
        cls.AUTO_PROMOTE_STREAK_REQUIRED = bar.streak_required
        cls.AUTO_PROMOTE_DSR_FLOOR = bar.dsr_floor
        cls.AUTO_PROMOTE_MIN_PRED_STD = bar.min_pred_std
        super().__init_subclass__(**kwargs)

    def __init__(
        self,
        *,
        state_path: Path | str | None = None,
        max_active: int | None = None,
    ) -> None:
        # No threshold kwargs: a caller that could pass one could run weather on an
        # unregistered bar. Both constructions in the tree when this landed
        # (`WeatherTournament()` and the registry factory) passed none. max_active is
        # not a threshold: the default holds the baseline plus the whole family
        # (RSI PR-5), and after PR-5 the weather deflation reads the family count, not
        # the roster size.
        # Every guard again, at construction: a mixin whose own __init_subclass__ skips
        # super() can keep the class-creation check from running (panel #2331 r3, r5).
        _refuse_hook_overrides(type(self))
        bar = self.PROMOTION_BAR
        super().__init__(
            domain="weather",
            state_path=state_path,
            baseline_ic=bar.fallback_baseline_ic,
            promotion_ic_delta=bar.ic_delta,
            promotion_streak_required=bar.streak_required,
            max_active=weather_max_active() if max_active is None else max_active,
        )
        # And every threshold in force, at construction: a class whose thresholds did
        # not come from its bar — a hook-skipping mixin that also sets AUTO_PROMOTE_*,
        # say (panel #2331 r4) — is refused here, not first at the gate.
        WeatherTournament._refuse_off_bar(self)
        #: The registry the weather deflation reads the family's DURABLE trial count
        #: from (RSI PR-5). The round script attaches it; None means "unread".
        self.trials_registry: Any = None
        #: The scorecard's ``R2/weather`` status for this run (RSI PR-3b, G6), measured
        #: and attached by the round script. None means not measured: no promotion.
        self.r2_verdict: str | None = None
        #: That measurement's provenance for the archived verdict (D6): the SQL blob,
        #: the look time and the classifier version (``weather_r2.R2Measurement.meta``).
        self.r2_meta: dict[str, Any] | None = None
        #: One :meth:`auto_promote_eligible` run's gate results and selection (D3).
        self._gate_run: _GateRun | None = None
        #: The weekly run's ``as_of``, attached by the round script (as
        #: ``trials_registry`` and ``r2_verdict`` are). Without it no family-run record
        #: is written: only the weekly run has a run identity to record.
        self.run_as_of: str | None = None

    # ---- RSI PR-5: the deflation counts every θ the family ever tried ---

    def _effective_n_trials(self, concurrent: int) -> int:
        """The base count, raised to the number of θ the weather family has EVER
        registered (weather only).

        Both deflation sites read this: the DSR in ``compute_leaderboard`` and the
        posterior Šidák in ``auto_promote_eligible``. The family count comes from the
        REGISTRY (``weather_predictor.family_trial_count``), not from a state file:
        a state epoch resets its roster, and ``state.cumulative_trials`` counts the
        baseline and was 0 in gmk's live weather state (2026-09-25 15:43Z). Through the
        one door the count is at most the family budget (12). It is deliberately
        uncapped (a row written around the door still counts), and ``DSR_TRIALS_CAP``
        bounds what reaches the deflation, so #58's unbounded ratchet cannot recur.

        A roster with no predictor challenger keeps the base count exactly. That
        covers every legacy weather state and every roster before RSI PR-5. With one
        on the roster but no readable count, this returns ``DSR_TRIALS_CAP``: maximal
        deflation, displayable, never promotable.
        """
        base = super()._effective_n_trials(concurrent)
        if not any(spec.get("predictor") is not None for spec in self.state.challengers.values()):
            return base
        family = None
        if self.trials_registry is not None:
            from sibyl.research import weather_predictor as wp

            try:
                family = wp.family_trial_count(self.trials_registry)
            except Exception:  # noqa: BLE001 — an unreadable count fails CLOSED below
                logger.exception("tournament[weather]: the family trial count is unreadable")
        if family is None:
            logger.error(
                "tournament[weather]: predictor challengers on the roster and no family "
                "trial count; deflating as for %d trials (never promotable)",
                DSR_TRIALS_CAP,
            )
            return DSR_TRIALS_CAP
        # A READABLE K of 0 with a predictor on the roster is unreachable: the door
        # admits a predictor only with its family row, and the scorer refuses one
        # without it (RSI PR-4 r2/r3). If it happened, max() keeps the base count.
        return max(base, min(family, DSR_TRIALS_CAP))

    def deactivate_challenger(
        self,
        name: str,
        *,
        reason: str = "pruned",
        registry: Any = None,
        _db: Any = None,
    ) -> None:
        """RETIRE a predictor challenger's registry row (``deprecated``, never deleted)
        FIRST, then deactivate as the base does.

        The row stays tagged, so the family count keeps counting it: stopping a
        hypothesis early cannot inflate the false-positive rate. A retired θ never
        re-enters any state epoch (``weather_predictor.RetiredTheta``). Since DESIGN D7
        the prune never reaches a family θ (:meth:`prune_underperformers`), so this
        retires one only when it is called directly.

        Retire, THEN deactivate (RSI PR-5 r1). If the row cannot be retired (no
        registry, or ``deprecate`` raises), nothing changes: the entry stays active,
        the error propagates, and a later call retries. Deactivating first made the
        error one-shot, because the prune then skipped the already-inactive entry, its
        row was never retired, and a fresh epoch re-admitted the loser.
        """
        if (self.state.challengers.get(name) or {}).get("predictor") is not None:
            reg = registry if registry is not None else self.trials_registry
            if reg is None:
                raise RuntimeError(
                    f"{name} cannot be retired: no registry to deprecate its row in. "
                    "Nothing changed; it stays active."
                )
            reg.deprecate(name)
            # ADR-026 M1 (tau, 2026-09-27): a θ's eligible-run clock stops at its
            # retirement, so the family-run record needs WHEN. The base flips `active`
            # and records no time.
            from sibyl.research import weather_predictor as wp

            self.state.challengers[name]["deactivated_at"] = wp._utcnow().isoformat()
        super().deactivate_challenger(name, reason=reason, registry=registry, _db=_db)

    # ---- DESIGN D7: the challenger family is never auto-pruned ----------

    def prune_underperformers(
        self,
        *,
        min_rounds: int | None = None,
        protect_names: Iterable[str] = (),
        registry: Any = None,
    ) -> list[str]:
        """The base prune, with every θ of the challenger family EXEMPT (operator
        decision 2026-09-25, RSI PR-3b design D7).

        A θ is in the family exactly when ``weather_predictor.family_trial_count`` counts
        it: its weather registry row is tagged ``FAMILY_TAG``. So the exempt θ are the
        ones the multiple-testing count holds. The name does not decide it, since any
        entry can take a family θ's name. Nor does the state's ``predictor`` field, since
        a state epoch is not the family's record. The family is read from ``registry``,
        else ``trials_registry``, the resolution :meth:`deactivate_challenger` uses.

        Why exempt. The base rule's two tests are the ones the paired gate rules out for
        promotion:

        - its lead streak is the lead over EVERY challenger, which at most one of twelve
          correlated θ holds in a round;
        - its mean is compared unpaired with the baseline's mean over all its rounds, so
          a θ that beat the incumbent on the events it was scored on can fall below it.

        Pruning a θ RETIRES it for good, and it frees nothing: :func:`weather_max_active`
        holds the baseline and the whole family.

        Everything else is the base rule, unchanged: the bar, the leaderboard-#1
        protection, ``protect_names`` and ``min_rounds``. An entry outside the family that
        meets every criterion is still pruned, and its deactivation archive receives the
        registry the family was read from (``registry``, else ``trials_registry``), so the
        verdict reaches a database even when the round passes none (round 1, Kimi). With no
        registry, or one that cannot be read, NOTHING is pruned: which entries are exempt is
        then unknown, and a missed prune costs nothing here while a wrong one is permanent.
        """
        reg = registry if registry is not None else self.trials_registry
        if reg is None:
            logger.error(
                "prune REFUSED for weather: no registry to read the challenger family "
                "from, so which entries are exempt is unknown. Nothing was deactivated."
            )
            return []
        from sibyl.research import weather_predictor as wp

        try:
            family = wp._family_rows(reg)
        except Exception:  # noqa: BLE001 — an unreadable family fails CLOSED: prune nothing
            logger.exception(
                "prune REFUSED for weather: the challenger family is unreadable. Nothing "
                "was deactivated."
            )
            return []
        exempt = sorted(name for name in self.state.challengers if name in family)
        if exempt:
            logger.info("prune: %d challenger-family θ exempt (D7): %s", len(exempt), exempt)
        return super().prune_underperformers(
            min_rounds=min_rounds,
            protect_names={*protect_names, *exempt},
            registry=reg,
        )

    # ---- RSI PR-4: executable, forward-only challengers ---------------

    def register_challenger(
        self, spec: ChallengerSpec, *, registry: ModelRegistry | None = None
    ) -> None:
        """Register the baseline as given, and any other entry only if it can run and
        is counted.

        A non-baseline spec needs a valid predictor whose digest and derived name it
        carries, and ``registry`` must hold its family's row for that digest (RSI PR-4
        r1). Without the row, a θ would sit on the roster outside the 12-θ budget and
        the trial count. :func:`sibyl.research.weather_predictor.
        register_weather_challenger` writes the row first and is the one caller. The
        tournament stamps ``registered_at``, and a spec that arrives with one is
        refused: a caller that could choose the time could backdate θ over events it
        has already seen. See :func:`sibyl.research.weather_predictor.check_registrable`.
        """
        if self._is_baseline(spec.name, asdict(spec)):
            if (spec.predictor, spec.predictor_digest, spec.registered_at) != (None, None, None):
                raise ValueError(
                    f"{spec.name!r} is the baseline, the incumbent itself: it takes no predictor"
                )
            super().register_challenger(spec)
            return
        from sibyl.research import weather_predictor as wp

        predictor, digest = wp.check_registrable(spec)
        wp.require_family_row(registry, spec.name, digest)
        super().register_challenger(
            replace(
                spec,
                predictor=predictor,
                predictor_digest=digest,
                registered_at=wp._utcnow().isoformat(),
            )
        )

    def record_round(self, result: RoundResult) -> None:
        """Store round_at as UTC (:func:`_utc_round_at`), refusing a stamp that does not
        parse. Then refuse a predictor challenger's round that would not count (see
        :meth:`_round_counts`), rather than store evidence the gates must then ignore."""
        at = _utc_round_at(result.round_at)
        if at is None:
            raise ValueError(
                f"round_at {result.round_at!r} is not an ISO-8601 timestamp: weather stores "
                "round_at as UTC, and an unparsed stamp would sort and match as a string"
            )
        result = replace(result, round_at=at)
        why = self._not_evidence(result)
        if why is not None:
            raise ValueError(why)
        super().record_round(result)

    def rounds_for(self, challenger_name: str) -> list[RoundResult]:
        """ONE record per round: the LAST-recorded of each round_at, keyed on the UTC
        instant, with round_at handed out as UTC. The tournament's weather consumers read
        here: the leaderboard (mean_ic, std_ic, ic_ir, n_rounds, the DSR's n), the baseline
        bar (_measured_baseline_ic), the posterior floor, and the paired walk. One reader
        outside the class does not: ``scripts/cross_domain_tournament_digest.py`` reads the
        state file's ``rounds`` raw, into an LLM prompt only (no gate or verdict).

        A re-run of one --as-of (late settlements, a correction) APPENDS a second record
        at the same round_at. Without this, a round counted twice, and the paired walk
        met the stale twin first, so a correction that failed climatology was skipped as
        "not spaced" and the stale streak promoted.

        The lead streak reads the same records through :meth:`_lead_cohorts`, so legacy
        storage under mixed offsets groups by instant there too.

        ORDER: this does not sort. A surviving record keeps the position of the FIRST
        record at its instant (recorded order). The paired walk and the lead streak sort
        by round_at themselves.
        """
        return [r for r in self._latest_records(challenger_name) if self._round_counts(r)]

    def _latest_records(self, challenger_name: str) -> list[RoundResult]:
        """The last-recorded record of each UTC instant, round_at handed out as UTC,
        BEFORE the evidence filter. Warns once per (challenger, round_at) re-run."""
        latest: dict[str, RoundResult] = {}
        dupes: set[str] = set()
        for r in self._recorded_rounds(challenger_name):
            at = _utc_round_at(r.round_at) or r.round_at  # a legacy unparsed stamp keys on itself
            if at in latest:
                dupes.add(at)
            latest[at] = replace(r, round_at=at)
        # Every consumer calls this, so warn ONCE per (challenger, round_at) per instance,
        # not once per call.
        warned: set[tuple[str, str]] = self.__dict__.setdefault("_rerun_warned", set())
        fresh = sorted(at for at in dupes if (challenger_name, at) not in warned)
        if fresh:
            warned.update((challenger_name, at) for at in fresh)
            logger.warning(
                "tournament[weather]: %s has more than one record at round_at %s (a re-run); "
                "every consumer reads the LAST-recorded record of each",
                challenger_name,
                ", ".join(fresh),
            )
        return list(latest.values())

    def _lead_cohorts(self) -> dict[str, dict[str, RoundResult]]:
        """The base grouping, on each challenger's deduped records: keyed on the UTC
        instant, last-recorded wins, unfiltered as the base is. The base groups the RAW
        round_at string, so a round stored under two offsets split into two cohorts
        (round 3 [CODE] 2)."""
        cohorts: dict[str, dict[str, RoundResult]] = {}
        for name in dict.fromkeys(raw["challenger_name"] for raw in self.state.rounds):
            for r in self._latest_records(name):
                cohorts.setdefault(r.round_at, {})[name] = r
        return cohorts

    def _round_counts(self, result: RoundResult) -> bool:
        return self._not_evidence(result) is None

    def _not_evidence(self, result: RoundResult) -> str | None:
        """Why a predictor challenger's round is not evidence about its θ, or None.

        FORWARD ONLY: the round must fall strictly after the registration. The scorer
        also drops events predicted before it, which a window reaching back past the
        registration would otherwise contain. ONE θ PER NAME: a scored round must
        carry the registered digest. An unscored round (``ic is None``, e.g. a
        FAIL-CLOSED one) has no digest to carry. It counts as a round, so it still
        ENDS a lead streak: a failed week is never skipped over.
        """
        spec = self.state.challengers.get(result.challenger_name)
        if spec is None or spec.get("predictor") is None:
            return None
        registered = _parse_utc(spec.get("registered_at"))
        at = _parse_utc(result.round_at)
        if registered is None or at is None or at <= registered:
            return (
                f"forward-only: {result.challenger_name}'s round at {result.round_at!r} is not "
                f"after its registration at {spec.get('registered_at')!r}"
            )
        if result.ic is not None and result.predictor_digest != spec.get("predictor_digest"):
            return (
                f"a scored round of {result.challenger_name} carries predictor digest "
                f"{result.predictor_digest!r}, not the registered {spec.get('predictor_digest')!r}"
            )
        return None

    def _refuse_off_bar(self, **passed: float | int | None) -> None:
        """Raise ``ValueError`` if any threshold in force differs from the bar.

        Checks the per-call overrides (``None`` means "the default", which IS the
        bar) and the instance's own values, because the base gates read
        ``self.promotion_ic_delta`` and ``self.AUTO_PROMOTE_*`` and an instance
        assignment would otherwise move a registered threshold silently.
        """
        bar = self.PROMOTION_BAR
        registered: dict[str, float | int | None] = {
            "dsr_floor": bar.dsr_floor,
            "streak_required": bar.streak_required,
            "ic_delta_required": bar.ic_delta,
            "min_pred_std": bar.min_pred_std,
        }
        drift: dict[str, Any] = {
            k: v for k, v in passed.items() if v is not None and v != registered[k]
        }
        for attr, want in (
            ("promotion_ic_delta", bar.ic_delta),
            ("promotion_streak_required", bar.streak_required),
            ("baseline_ic", bar.fallback_baseline_ic),
            ("AUTO_PROMOTE_IC_DELTA_REQUIRED", bar.ic_delta),
            ("AUTO_PROMOTE_STREAK_REQUIRED", bar.streak_required),
            ("AUTO_PROMOTE_DSR_FLOOR", bar.dsr_floor),
            ("AUTO_PROMOTE_MIN_PRED_STD", bar.min_pred_std),
        ):
            if getattr(self, attr) != want:
                drift[attr] = getattr(self, attr)
        if drift:
            raise ValueError(
                f"weather promotion bar {bar.version} is pre-registered; refusing "
                f"off-bar thresholds {drift}. Amend the bar (a new version), not the call."
            )

    def is_auto_promotable(
        self,
        entry: LeaderboardEntry,
        *,
        dsr_floor: float | None = None,
        streak_required: int | None = None,
        ic_delta_required: float | None = None,
        min_pred_std: float | None = None,
        n_active: int | None = None,
    ) -> tuple[bool, str]:
        """The base strict gates on the registered bar, then the PAIRED GATE (RSI PR-3b).

        - The base gates stay, conjunctive: they can only tighten. They are NOT the
          guards (FOLD 10). Their LEAD streak is not asked (D2): the streak is the
          paired gate's own, G3.
        - A degenerate round set (no ``ic_ir``: every round's ic equal) is
          ``DSR_UNCOMPUTABLE``, INSUFFICIENT, where the base serves a FAIL (D1).
        - Then :func:`~sibyl.research.weather_paired_gate.assess`, G1-G6.
        - Under a bar that names no paired gate (v1, v2), a pass is refused
          ``PAIRED_GATE_ABSENT``: the latch, keyed on the pass itself.
        - Inside :meth:`auto_promote_eligible`, a passer other than the run's one
          selection is ``NOT_SELECTED`` (D3).
        """
        WeatherTournament._refuse_off_bar(
            self,
            dsr_floor=dsr_floor,
            streak_required=streak_required,
            ic_delta_required=ic_delta_required,
            min_pred_std=min_pred_std,
        )
        run = self._gate_run
        if run is not None and entry.challenger_name in run.results:
            ok, reason = run.results[entry.challenger_name]
        else:
            ok, reason, _ = self._gate_result(entry, n_active=n_active)
        if ok and run is not None and entry.challenger_name in run.withheld:
            return False, run.withheld[entry.challenger_name]
        if ok and run is not None and run.selected != entry.challenger_name:
            return False, Reason(
                ReasonCode.NOT_SELECTED,
                f"every gate passed; this run promotes {run.selected!r}, the passer with "
                "the highest corrected lower bound in its latest round (one per run)",
            )
        return ok, reason

    def _gate_result(
        self, entry: LeaderboardEntry, *, n_active: int | None
    ) -> tuple[bool, str, Any]:
        """``(ok, reason, verdict)`` for one entry: the base gates without their lead
        streak, D1, then the paired gate. ``verdict`` is the paired gate's, or None when
        it was not reached.

        Every PR-3b behaviour is keyed on the bar naming a paired gate. Under a bar that
        names none (v1, v2) the decision is exactly what it was before PR-3b: the base
        gates with their lead streak, and the latch on any pass."""
        spec = paired_gate_spec(self.PROMOTION_BAR)
        ok, reason = super().is_auto_promotable(
            entry, streak_required=None if spec is None else 0, n_active=n_active
        )
        if not ok:
            if (
                spec is not None
                and getattr(reason, "code", None) == ReasonCode.DSR_BELOW_FLOOR
                and entry.ic_ir is None
            ):
                return (
                    False,
                    Reason(
                        ReasonCode.DSR_UNCOMPUTABLE,
                        "no ic_ir (every round's ic is equal), so the DSR was computed from a "
                        "substituted 0.0: uncomputable, not low",
                    ),
                    None,
                )
            return ok, reason, None
        if spec is None:
            return (
                False,
                Reason(
                    ReasonCode.PAIRED_GATE_ABSENT,
                    "strict gates pass; weather shadow promotion requires the paired gate "
                    "(RSI PR-3b)",
                ),
                None,
            )
        verdict = self._paired_verdict(entry.challenger_name, spec)
        return verdict.passed, Reason(ReasonCode(verdict.code), verdict.detail), verdict

    def _paired_verdict(self, name: str, spec: PairedGateSpec) -> Any:
        """G1-G6 for one challenger on what the tournament persisted (the pure module
        does no I/O; the registry is read here, once)."""
        from sibyl.research import weather_paired_gate as pg
        from sibyl.research import weather_predictor as wp

        digest = (self.state.challengers.get(name) or {}).get("predictor_digest")
        if not digest:
            return pg.GateVerdict(
                False,
                pg.PAIRED_MISSING,
                f"{name!r} has no registered predictor: no paired evidence",
            )
        k, family_digests = self._family_evidence()
        # rounds_for hands out ONE record per round, round_at as UTC: the matrices are
        # matched on the same UTC key.
        matrices = {(_utc_round_at(at) or at): m for at, m in self.state.family_matrices.items()}
        rounds = [
            pg.RoundInput(r.round_at, r.ic, r.paired, matrices.get(r.round_at))
            for r in self.rounds_for(name)
        ]
        return pg.assess(
            rounds,
            digest=digest,
            k=k,
            r2_verdict=self.r2_verdict,
            spec=spec,
            family_tag=wp.FAMILY_TAG,
            streak_required=self.PROMOTION_BAR.streak_required,
            spaced=self._rounds_are_spaced,
            family_digests=family_digests,
        )

    def _family_evidence(self) -> tuple[int | None, frozenset[str] | None]:
        """K and the family's digests, from ONE read of ``trials_registry``. ``(None,
        None)`` when there is no registry or it cannot be read: G2 then refuses,
        ``FAMILY_COUNT_UNREADABLE``."""
        from sibyl.research import weather_predictor as wp

        if self.trials_registry is None:
            return None, None
        try:
            rows = wp._family_rows(self.trials_registry)
        except Exception:  # noqa: BLE001 — an unreadable family fails CLOSED in G2
            logger.exception("tournament[weather]: the family is unreadable for the paired gate")
            return None, None
        digests = frozenset(
            h for h in ((e.metrics or {}).get("config_hash") for e in rows.values()) if h
        )
        return wp._trials(rows.values()), digests

    def auto_promote_eligible(
        self, leaderboard: list[LeaderboardEntry], registry: Any, **kwargs: Any
    ) -> list[AutoPromoteDecision]:
        """At most ONE weather promotion per run (D3), then the base loop.

        Every candidate is judged first, once. Of the passers, the one with the highest
        corrected lower bound in its latest streak round is the run's selection, ties
        broken by the lower predictor digest, so the choice is deterministic. The base
        loop then promotes it, and :meth:`is_auto_promotable` answers every other passer
        ``NOT_SELECTED``. Twelve correlated θ can clear the gate together; promoting all
        of them would be one finding shipped twelve times.

        Before the ranking, :meth:`_withheld_from_shadow` withholds every passer this run
        may not promote (RSI S3-pre): all of them while the shadow tier holds a θ (the
        freeze), any whose registry read fails (fail-closed), and any not
        ``experimental``. The ranking sees only what is left.
        """
        n_active = self._candidate_n_active(leaderboard)
        run = _GateRun(n_active=n_active, board_id=id(leaderboard))
        for e in leaderboard:
            if self._is_baseline(e.challenger_name, self.state.challengers.get(e.challenger_name)):
                continue
            ok, reason, verdict = self._gate_result(e, n_active=n_active)
            run.results[e.challenger_name] = (ok, reason)
            if verdict is not None:
                run.verdicts[e.challenger_name] = verdict

        def rank(name: str) -> tuple[float, str]:
            streak = run.verdicts[name].streak
            lb = streak[0].bound.lb if streak and streak[0].bound.lb is not None else -math.inf
            digest = (self.state.challengers.get(name) or {}).get("predictor_digest") or name
            return (-lb, digest)

        passers = [name for name, (ok, _) in run.results.items() if ok]
        run.withheld = self._withheld_from_shadow(passers, registry)
        eligible = [name for name in passers if name not in run.withheld]
        run.selected = min(eligible, key=rank) if eligible else None
        self._gate_run = run
        try:
            decisions = super().auto_promote_eligible(leaderboard, registry, **kwargs)
        finally:
            self._gate_run = None
        # Every decision and promotion of the run is final here. The record is written
        # after them and is fail-soft, so it can change neither.
        self._record_family_run(
            run, leaderboard, decisions, registry, _db=kwargs.get("_verdict_db")
        )
        return decisions

    def _weekly_run_key(self, as_of: str) -> str:
        """A weekly run record's idempotency key. It carries the wall clock, so a re-run
        APPENDS and a reader takes the newest."""
        return (
            f"weekly_run:{self.domain}:{self.PROMOTION_BAR.digest()[:16]}:{as_of}:"
            f"{datetime.now(UTC).isoformat()}"
        )

    def _write_refused_run(
        self, db: Any, *, as_of: str, refused: str, detail: str, **extra: Any
    ) -> bool:
        """ONE refusal tombstone for the run at ``as_of``, in the ``family_run`` record's
        own shape. ``reason_detail.refused`` is what the v1.1.1 probe
        (``scripts/check_v111_weather.py``) FAILs M1-M3 on, whatever the reason. True
        when the archive returned a row."""
        from sibyl.research import weather_predictor as wp
        from sibyl.research.verdicts import record_verdict

        row_id = record_verdict(
            db,
            subject_kind="family_run",
            subject_id=wp.FAMILY_TAG,
            domain=self.domain,
            definition={"family_tag": wp.FAMILY_TAG, "family_version": wp.FAMILY_VERSION},
            outcome="INSUFFICIENT",
            stage="weekly_run",
            reason_code=f"refused:{refused}",
            reason_detail={"as_of": as_of, "refused": refused, "detail": detail, **extra},
            bar=self._verdict_bar(),
            n_observations=0,
            idempotency_key=self._weekly_run_key(as_of),
            source="tournament",
            written_by="auto:tournament",
            write_trigger="tournament.py:weekly_run",
        )
        return row_id is not None

    def record_refused_run(
        self,
        *,
        as_of: str,
        refused: str,
        detail: str,
        registry: Any,
        _db: Any = None,
        **extra: Any,
    ) -> bool:
        """Record a weekly run the round script REFUSED before the tournament ran (no
        active baseline challenger), through the same writer as the ``family_run``
        record. Without it, the newest record would be the previous week's, still inside
        the probe's age limit, and M1 could PASS on it (tau, 2026-09-29).

        Never raises: the refusal must not depend on this write. A fault, a bar with no
        paired gate, or no archive DB is logged at ERROR and returns False.
        """
        try:
            if paired_gate_spec(self.PROMOTION_BAR) is None:
                logger.error(
                    "tournament[%s]: refused run %s NOT recorded: bar %s keeps no family_run "
                    "record",
                    self.domain,
                    as_of,
                    self.PROMOTION_BAR.version,
                )
                return False
            db = self._archive_db(_db, registry, 1, "family_run refusal")
            if db is None:
                logger.error(
                    "tournament[%s]: refused run %s NOT recorded: no archive DB",
                    self.domain,
                    as_of,
                )
                return False
            if self._write_refused_run(db, as_of=as_of, refused=refused, detail=detail, **extra):
                return True
            logger.error(
                "tournament[%s]: refused run %s NOT recorded (record_verdict returned "
                "nothing; its own log says why)",
                self.domain,
                as_of,
            )
            return False
        except Exception:  # noqa: BLE001 — the refusal stands without its record
            logger.error(
                "tournament[%s]: refused run %s NOT recorded: the write failed",
                self.domain,
                as_of,
                exc_info=True,
            )
            return False

    def _record_family_run(
        self,
        run: _GateRun,
        leaderboard: list[LeaderboardEntry],
        decisions: list[AutoPromoteDecision],
        registry: Any,
        *,
        _db: Any = None,
    ) -> None:
        """Archive ONE ``family_run`` row for this weekly bar-v3 run (ADR-026 M1).

        ``research_verdicts`` rows carry no run identity (``no_mean_ic`` rows are keyed
        once per bar version, ``judged.round_at`` is a θ's newest RECORDED round), and a
        family θ that is not on the leaderboard gets no decision row at all. So this row
        enumerates the REGISTRY's family, each member with its decision, its judged
        record and its scored-round count, under the run's own ``as_of``.

        The outcome is PASS when the run promoted a θ and INSUFFICIENT otherwise, NEVER
        FAIL: ``recent_failures`` reads FAIL/ABANDONED rows as ideas already tried and
        failed. The key carries the wall clock, so a re-run APPENDS and a reader takes
        the newest. Fail-soft: every fault is logged at ERROR and returns.
        """
        try:
            from sibyl.research import weather_predictor as wp
            from sibyl.research.verdicts import record_verdict

            bar = self.PROMOTION_BAR
            if paired_gate_spec(bar) is None or not self.run_as_of:
                return
            db = self._archive_db(_db, registry, 1, "family_run")
            if db is None:
                return
            family_registry = self.trials_registry if self.trials_registry is not None else registry
            rows = wp._family_rows(family_registry)
            by_digest = {
                (spec or {}).get("predictor_digest"): name
                for name, spec in self.state.challengers.items()
            }
            on_board = {e.challenger_name for e in leaderboard}
            decided = {d.challenger_name: d for d in decisions}
            as_of = _parse_utc(self.run_as_of)
            # The runs that fell after a θ's registration: the baseline is scored every
            # run, so its round instants ARE the runs. A set of aware datetimes dedupes by
            # instant, whatever offset a stamp was written in.
            baseline_runs = {
                ts
                for name, spec in self.state.challengers.items()
                if self._is_baseline(name, spec)
                for r in self.rounds_for(name)
                if (ts := _parse_utc(r.round_at)) is not None
            }
            key = self._weekly_run_key(self.run_as_of)
            if as_of is None or as_of not in baseline_runs:
                # The eligible-run clock is the baseline's round instants; a run with no
                # baseline round would be uncounted, so its family record is refused. The
                # REFUSAL is recorded as a tombstone under this run's as_of (tau, round 3).
                # When the tombstone write succeeds, the probe reads the refusal and FAILs,
                # never the previous run's record as current. If the write itself fails
                # (record_verdict is best-effort and logs its ERROR), the previous record
                # stays readable until the probe's absolute age limit (8 days after its
                # as_of, so about a day after this run) FAILs it: an accepted residual
                # (tau, round 4).
                logger.error(
                    "tournament[%s]: family_run for run %s REFUSED: the run has no baseline "
                    "round in the state, so its eligible runs cannot be counted",
                    self.domain,
                    self.run_as_of,
                )
                self._write_refused_run(
                    db,
                    as_of=self.run_as_of,
                    refused="no_baseline_round",
                    detail="the run has no baseline round in the tournament state",
                )
                return

            def scored(name: str) -> int:
                # A round with no ic (FAIL-CLOSED, UNREGISTERED, insufficient) is recorded
                # but not scored (tau's F1), and a round after this run is not this run's.
                return sum(
                    1
                    for r in self.rounds_for(name)
                    if r.ic is not None
                    and (ts := _parse_utc(r.round_at)) is not None
                    and ts <= as_of
                )

            members = []
            for model_id, entry in sorted(rows.items()):
                digest = (entry.metrics or {}).get("config_hash")
                name = by_digest.get(digest, model_id)
                spec = self.state.challengers.get(name) or {}
                # A row with no tournament entry (its registration failed after the row
                # was written) can never score; its clock runs from the ROW's time, so
                # M1 names it instead of reading "not yet judged" forever.
                registered_at = spec.get("registered_at") or entry.registered_at or None
                registered = _parse_utc(registered_at)
                # The clock counts runs while the θ is ACTIVE: it stops at retirement.
                retired = _parse_utc(spec.get("deactivated_at"))
                until = as_of if retired is None or as_of is None else min(as_of, retired)
                d = decided.get(name)
                verdict = run.verdicts.get(name)
                members.append(
                    {
                        "name": model_id,
                        "challenger": name if name in self.state.challengers else None,
                        "digest": digest,
                        "status": entry.status,
                        "on_leaderboard": name in on_board,
                        "decision": None
                        if d is None
                        else getattr(getattr(d.reason, "code", None), "value", None)
                        or str(d.reason),
                        "judged": None if verdict is None else verdict.snapshot.get("judged"),
                        "n_scored_rounds": scored(name) if name in self.state.challengers else 0,
                        "registered_at": registered_at,
                        "deactivated_at": spec.get("deactivated_at"),
                        "eligible_runs": sum(
                            1
                            for ts in baseline_runs
                            if registered is not None
                            and until is not None
                            and registered < ts <= until
                        ),
                    }
                )
            promoted = [d.challenger_name for d in decisions if d.promoted]
            row_id = record_verdict(
                db,
                subject_kind="family_run",
                subject_id=wp.FAMILY_TAG,
                domain=self.domain,
                definition={"family_tag": wp.FAMILY_TAG, "family_version": wp.FAMILY_VERSION},
                outcome="PASS" if promoted else "INSUFFICIENT",
                stage="weekly_run",
                reason_code=f"promoted:{promoted[0]}" if promoted else "no_promotion",
                reason_detail={
                    "as_of": self.run_as_of,
                    "k": wp.family_trial_count(family_registry),
                    "selected": run.selected,
                    "family": members,
                },
                bar=self._verdict_bar(),
                n_observations=len(members),
                idempotency_key=key,
                source="tournament",
                written_by="auto:tournament",
                write_trigger="tournament.py:weekly_run",
            )
            if row_id is None:
                logger.error(
                    "verdict archive: the family_run record for %s at %s was NOT recorded "
                    "(record_verdict returned nothing; its own log says why)",
                    self.domain,
                    self.run_as_of,
                )
        except Exception:  # noqa: BLE001 — a lost run record never touches a decision
            logger.error(
                "verdict archive: the family_run record for %s at %s failed; it was NOT recorded",
                self.domain,
                self.run_as_of,
                exc_info=True,
            )

    def _withheld_from_shadow(self, passers: list[str], registry: Any) -> dict[str, Reason]:
        """Which passers this run may NOT promote to shadow_production, and why. RSI S3-pre
        (tau's rulings on the S3 design, v3.1 F1-F3), weather only; the base loop, which
        every other domain runs, is unchanged. Decided BEFORE the ranking (F2), so a
        withheld passer is never the run's one selection.

        - THE FREEZE (F1). While the weather shadow tier holds a θ, its single
          pre-registered look-1 is in flight. ``promote`` deprecates the tier's holder, so
          promoting another θ would sweep it and abandon the trial with no recorded
          decision: optional stopping at the family level. Every OTHER passer is withheld
          (``SHADOW_OCCUPIED``) until the canary empties the tier (a look-1 decision, or
          ``LOOK1_MAX_WAIT`` in RSI S3a). The holder itself passes through, to the base
          loop's idempotent skip.
        - FAIL-CLOSED (F3). A tier or a passer's status that cannot be read withholds
          (``REGISTRY_UNREADABLE``, a WARNING) and never promotes. The base loop's own read
          fails open, by design, for every other domain.
        - Only an ``experimental`` passer moves (N1, F16): never one already in
          paper_active or production, and never a deprecated one (``NOT_EXPERIMENTAL``).
          An unregistered passer (no row) is left to the base loop, which hard-fails it.
        """
        if not passers:
            return {}
        try:
            holder = registry.get_shadow_production("weather")
        except Exception as exc:  # noqa: BLE001 — an unknown tier never promotes
            logger.warning(
                "weather auto-promote: the shadow tier could not be read (%s: %s); "
                "no θ is promoted this run",
                type(exc).__name__,
                exc,
            )
            unreadable = Reason(
                ReasonCode.REGISTRY_UNREADABLE,
                f"the weather shadow tier could not be read ({type(exc).__name__}); "
                "no promotion on an unknown",
            )
            return dict.fromkeys(passers, unreadable)
        if holder is not None:
            occupied = Reason(
                ReasonCode.SHADOW_OCCUPIED,
                f"the weather shadow tier holds {holder.model_id} v{holder.version}, a "
                "look-1 trial in flight; no θ enters shadow until the canary empties it",
            )
            # tau's ruling: promote into shadow only when the tier is EMPTY or already
            # holds the selected θ. The holder itself passes through, and the base loop
            # answers it "already shadow_production (idempotent skip)", as for every
            # domain; every other passer is withheld.
            return {
                name: occupied for name in passers if self.model_id_for(name) != holder.model_id
            }
        withheld: dict[str, Reason] = {}
        for name in passers:
            model_id = self.model_id_for(name)
            try:
                row = registry.get(model_id)
            except Exception as exc:  # noqa: BLE001 — an unknown status never promotes
                logger.warning(
                    "weather auto-promote: %s's registry status could not be read "
                    "(%s: %s); it is not promoted this run",
                    model_id,
                    type(exc).__name__,
                    exc,
                )
                withheld[name] = Reason(
                    ReasonCode.REGISTRY_UNREADABLE,
                    f"{model_id}'s registry status could not be read "
                    f"({type(exc).__name__}); no promotion on an unknown",
                )
                continue
            status = getattr(row, "status", None) if row is not None else None
            if row is not None and status != "experimental":
                withheld[name] = Reason(
                    ReasonCode.NOT_EXPERIMENTAL,
                    f"{model_id} is {status}; an auto-promote to shadow_production moves "
                    "only an experimental θ",
                )
        return withheld

    def _flip_to_shadow(
        self,
        model_id: str,
        spec: dict[str, Any],
        registry: Any,
        *,
        current: Any,
        reason: str,
        _prereg_db: Any = None,
        identity: dict[str, Any] | None = None,
    ) -> Reason | None:
        """RSI S3a-1 (b): the weather flip is CONDITIONAL, and commits WITH its
        pre-registration or not at all (S3 design v3.2.1 §7).

        The hook and the loop READ the tier and the θ's status; the flip WRITES later. A
        status change or a concurrent writer in between (the residual recorded in #2410's
        verdict) must not move the θ, and ``promote`` would, sweeping the tier's holder
        besides. So the flip is ``transition(expected="experimental", version=<the version
        the loop read>, require_tier_empty=True)``, which re-checks all of it inside its
        own transaction and returns False (``TRANSITION_REFUSED``) instead.

        The pre-registration is the INSERT of the trial the θ's single look-1 is judged
        against. Every other domain writes it after the flip, fail-soft. For weather it
        runs inside the flip's transaction (``then``): if it fails, nothing moves
        (``PREREGISTRATION_FAILED``, a WARNING) and the θ, still experimental, is retried
        next round. A shadow θ without its trial would wait out ``LOOK1_MAX_WAIT`` for
        nothing. On the PG registry it lands in the registry's own database; an injected
        ``_prereg_db`` is not used on this path. Any other write error (an outage, a lost
        connection, 072 not yet applied) is ``REGISTRY_WRITE_FAILED``: nothing moved, an
        ERROR, INSUFFICIENT. The base loop's ``registry.promote failed`` would have
        archived FAIL, a judgement on a θ that passed the gate.

        A registry with no transaction (the JSON backend) gets the conditional flip, then
        the fail-soft pre-registration, and a WARNING naming the backend: best effort,
        never presented as atomic. A registry with no ``transition`` at all is refused.

        When the θ moved, ``identity`` receives the version the flip was bound to and the
        id of the trial ITS pre-registration created (the INSERT's own ``RETURNING``, read
        inside the flip's transaction on PG), or None for the id on a conflict or a
        best-effort failure: the promotion's verdict carries both, and ADR-026 M4 binds to
        exactly that trial (PR-B round 5).
        """
        version = getattr(current, "version", None)
        if current is None or version is None or not hasattr(registry, "transition"):
            return Reason(
                ReasonCode.TRANSITION_REFUSED,
                f"{model_id}: no version was read or the registry has no conditional "
                "transition; a weather θ enters shadow only through one",
            )
        if isinstance(version, bool) or not isinstance(version, int) or version < 0:
            return Reason(
                ReasonCode.TRANSITION_REFUSED,
                f"{model_id}: version {version!r} is not an integer >= 0; nothing moved",
            )
        backend = getattr(registry, "_backend", None)
        flip: dict[str, Any] = {
            "version": version,
            "expected": "experimental",
            "to": "shadow_production",
            "require_tier_empty": True,
            "by": "auto:tournament",
            "reason": str(reason),
        }
        trial_id: int | None = None
        if backend == "pg":
            from sibyl.autopilot.live_confirmation import pre_register_trial_id_on
            from sibyl.models.registry import TransitionSideEffectFailed

            try:
                trial = self._live_trial_params(
                    model_id, spec, registry, challenger_version=version
                )
            except Exception as exc:  # noqa: BLE001 — no trial, no flip
                return self._preregistration_failed(model_id, version, exc)
            created: list[int] = []

            def pre_register(cur: Any) -> None:
                # The id THIS flip's INSERT returned, or none on a conflict (an earlier
                # flip froze this (model, version); its trial is never this promotion's).
                # Overwritten, never appended: if transition() ever re-ran then= (a retried
                # transaction), the LAST invocation is the one that committed.
                new_id = pre_register_trial_id_on(cur, **trial)
                created[:] = [new_id] if new_id is not None else []

            try:
                flipped = registry.transition(model_id, **flip, then=pre_register)
            except TransitionSideEffectFailed as exc:
                return self._preregistration_failed(model_id, version, exc)
            except Exception as exc:  # noqa: BLE001 — infrastructure, never a judgement
                return self._write_failed(model_id, version, exc)
            trial_id = created[-1] if created else None
        else:
            logger.warning(
                "weather auto-promote: the %s registry backend has no transaction, so %s's "
                "flip and its pre-registration are NOT atomic (best effort)",
                backend or type(registry).__name__,
                model_id,
            )
            try:
                flipped = registry.transition(model_id, **flip)
            except Exception as exc:  # noqa: BLE001 — infrastructure, never a judgement
                return self._write_failed(model_id, version, exc)
            if flipped:
                trial_id = self._pre_register_live_trial(
                    model_id, spec, registry, _db=_prereg_db, challenger_version=version
                )
        if not flipped:
            return Reason(
                ReasonCode.TRANSITION_REFUSED,
                f"{model_id} v{version}: the conditional flip experimental -> "
                "shadow_production was refused (no longer experimental at that version, "
                "or the weather shadow tier is held); nothing moved",
            )
        if identity is not None:
            identity.update(model_version=version, trial_id=trial_id)
        return None

    def _failure_evidence(self, model_id: str, kind: ReasonCode, exc: Exception) -> dict[str, Any]:
        """The evidence of an infrastructure failure at the flip, recorded for this run's
        archive (``reason_detail.write_failure``). ``kind`` names the code: the
        ``reason_code`` column holds the reason's TEXT, so #2427's watch selects on it."""
        evidence: dict[str, Any] = {
            "kind": kind.value,
            **_exc_evidence(exc),
        }
        # A wrapper (TransitionSideEffectFailed around the pre-registration INSERT's
        # error) carries no pgcode of its own: the database's answer is its __cause__.
        cause = exc.__cause__
        if cause is not None:
            evidence["cause"] = _exc_evidence(cause)
        if self._gate_run is not None:
            self._gate_run.write_failures[model_id] = evidence
        return evidence

    def _write_failed(self, model_id: str, version: int, exc: Exception) -> Reason:
        """REGISTRY_WRITE_FAILED, with the evidence that tells a deploy-order 42P01 (it
        heals itself) from a 23514 or a bug (it does not): archived in reason_detail."""
        evidence = self._failure_evidence(model_id, ReasonCode.REGISTRY_WRITE_FAILED, exc)
        logger.error(
            "weather auto-promote: the flip of %s v%s could not be written (%s, pgcode=%s, "
            "constraint=%s, errno=%s: %s); nothing moved, and it is recorded INSUFFICIENT "
            "(infrastructure, not a judgement)",
            model_id,
            version,
            evidence["exc_type"],
            evidence["pgcode"],
            evidence["constraint"],
            evidence["errno"],
            evidence["message"],
        )
        return Reason(
            ReasonCode.REGISTRY_WRITE_FAILED,
            f"{model_id} v{version}: the flip could not be written ({evidence['exc_type']}, "
            f"pgcode={evidence['pgcode']}); nothing moved",
        )

    def _preregistration_failed(self, model_id: str, version: int, exc: Exception) -> Reason:
        self._failure_evidence(model_id, ReasonCode.PREREGISTRATION_FAILED, exc)
        logger.error(
            "weather auto-promote: %s v%s's pre-registration could not be written (%s: %s); "
            "nothing moved and the θ stays experimental (retried next round)",
            model_id,
            version,
            type(exc).__name__,
            exc,
        )
        return Reason(
            ReasonCode.PREREGISTRATION_FAILED,
            f"{model_id} v{version}: its pre-registration could not be written "
            f"({type(exc).__name__}); nothing moved",
        )

    def _candidate_n_active(self, leaderboard: list[LeaderboardEntry]) -> int:
        """The base count, computed ONCE per :meth:`auto_promote_eligible` run: the base
        loop reuses the run's, for the same leaderboard."""
        run = self._gate_run
        if run is not None and run.n_active is not None and run.board_id == id(leaderboard):
            return run.n_active
        return super()._candidate_n_active(leaderboard)

    def _verdict_detail(self, decision: AutoPromoteDecision) -> dict[str, Any]:
        """The paired gate's snapshot on every weather verdict that reached it (D6): K,
        each streak round's event-set hash, method and bound, and the R2 verdict. A
        promotion also records the registry version its flip read and, when the flip froze
        one, the live trial's id: the identity the scorecard's M4 binds to (PR-B rounds 2
        and 3)."""
        detail: dict[str, Any] = {}
        if decision.model_version is not None:
            detail["model_version"] = decision.model_version
        if decision.trial_id is not None:
            detail["trial_id"] = decision.trial_id
        run = self._gate_run
        if run is None:
            return detail
        failure = run.write_failures.get(decision.model_id) if decision.model_id else None
        extra = {"write_failure": failure} if failure is not None else {}
        verdict = run.verdicts.get(decision.challenger_name)
        if verdict is None:
            return detail | extra
        return detail | {
            "paired_gate": {
                **verdict.snapshot,
                "code": verdict.code,
                "selected": run.selected,
                "r2": self.r2_meta,
            },
            **extra,
        }

    def _is_promotion_eligible(
        self,
        *,
        mean_ic: float | None,
        consecutive: int,
        deflated_sharpe: float,
    ) -> bool:
        # The soft flag keeps its "consider for human review" meaning; it is only
        # displayed. What changes is that it can no longer disagree with the strict
        # gate about the DSR floor (the base soft flag reads 0.5) — and that a
        # drifted instance is refused here too, not only at the strict gate: the
        # leaderboard reads the same thresholds.
        WeatherTournament._refuse_off_bar(self)
        return (
            super()._is_promotion_eligible(
                mean_ic=mean_ic, consecutive=consecutive, deflated_sharpe=deflated_sharpe
            )
            and deflated_sharpe >= self.PROMOTION_BAR.dsr_floor
        )

    @staticmethod
    def _outcome_for(decision: AutoPromoteDecision) -> str:
        if getattr(decision.reason, "code", None) in WeatherTournament._INSUFFICIENT_CODES:
            return "INSUFFICIENT"
        return Tournament._outcome_for(decision)

    def _verdict_bar(self) -> dict[str, Any]:
        """The base four keys plus the bar's identity and the thresholds IN FORCE.

        ``streak_ic_delta`` / ``min_pred_std`` / ``fallback_baseline_ic`` read the
        instance, not the bar, so the row records what was actually applied; the
        gate refuses a mismatch, and the digest says which registration it was.
        """
        bar = self.PROMOTION_BAR
        return super()._verdict_bar() | {
            "bar_version": bar.version,
            "bar_digest": bar.digest(),
            "streak_ic_delta": self.promotion_ic_delta,
            "min_pred_std": self.AUTO_PROMOTE_MIN_PRED_STD,
            "fallback_baseline_ic": self.baseline_ic,
            "edge_claim": bar.edge_claim,
            "anchor": bar.anchor,
            "paired_gate": bar.paired_gate,
        }

    def _verdict_key(
        self, decision: AutoPromoteDecision, entry: Any, spec: dict[str, Any], stage: str
    ) -> str:
        """The base key, bound to the bar version.

        ``no_mean_ic`` is keyed ONCE per (stage, domain, challenger, bar version),
        not per round count: an unscored challenger otherwise appends an identical
        row every week. That is safe because the condition is monotone — rounds are
        append-only and ``aggregate_rounds`` needs two scored rounds, so once a
        challenger has a mean it keeps one: ``no_mean_ic`` can only precede its first
        mean, never follow it. Every other key gets a
        ``|bar:<digest>`` suffix so a later version's verdict is never swallowed by
        ``ON CONFLICT (idempotency_key) DO NOTHING``.
        """
        digest = self.PROMOTION_BAR.digest()
        code = getattr(decision.reason, "code", None)
        if code == ReasonCode.NO_MEAN_IC:
            return "|".join(
                [stage, self.domain, decision.challenger_name, ReasonCode.NO_MEAN_IC.value, digest]
            )
        key = super()._verdict_key(decision, entry, spec, stage) + "|bar:" + digest
        if code in _PER_ROUND_CODES:
            # An infrastructure failure is an EVENT of this round, not a verdict on the
            # evidence: keyed on the round-count alone, a second round's identical
            # failure with no new scored round shared the first's key and vanished (ON
            # CONFLICT DO NOTHING), so a permanent failure could never repeat in the
            # archive (#2427). The run marker goes LAST: no reader parses these keys,
            # and none could have a field shifted by it.
            # No production path reaches the fallback (the weather flip runs only in the
            # --all-active weekly run, which sets run_as_of; #2427 r2 verify). A manual
            # promote without it is keyed on the UTC DATE, so a same-day re-run or restart
            # collapses into one attempt, and a run on another day is a new one.
            run = self.run_as_of
            if not run:
                from sibyl.civil import Basis, civil_day

                # The round's day, on a declared basis: the UTC day of the call.
                run = civil_day(datetime.now(UTC), Basis.INTERNAL_UTC).isoformat()
                logger.warning(
                    "verdict archive: no run_as_of for %s's %s; keyed on the wall-clock date "
                    "(%s) so the attempt is never swallowed",
                    decision.challenger_name,
                    code.value,
                    run,
                )
            key += f"|run:{run}"
        return key


class EconomicsTournament(Tournament):
    """Economics-specific tournament — Brier-skill on FOMC/CPI/etc. contracts.

    Baseline 0.65 is conservative. Economics contracts are a mix of
    distributional (CDF-bracket pricing) and event-binary (FOMC
    decision); when reduced to YES/NO via ``actual_outcome_yes``, the
    economics_v3 Bayesian model is more accurate than NFL/MLB but
    less than weather. Refine after FOMC/CPI cycles run through.
    """

    def __init__(
        self,
        *,
        state_path: Path | str | None = None,
        baseline_ic: float = 0.65,
        promotion_ic_delta: float = 0.005,
        promotion_streak_required: int = 4,
        max_active: int = MAX_ACTIVE_CHALLENGERS,
    ) -> None:
        super().__init__(
            domain="economics",
            state_path=state_path,
            baseline_ic=baseline_ic,
            promotion_ic_delta=promotion_ic_delta,
            promotion_streak_required=promotion_streak_required,
            max_active=max_active,
        )


# ---------------------------------------------------------------------
# Walk-forward IC scorer (real backtest integration)
# ---------------------------------------------------------------------


def score_round_for_challenger(
    *,
    challenger_name: str,
    model_dir: str,
    as_of: str,
    horizon_days: int = 252,
    data_dir: str = "data/equities",
    cohort_label: str = "",
    target_metric: str = "adjusted",
    feature_subset: list[str] | None = None,
    formula_features: list[dict[str, str]] | None = None,
) -> RoundResult:
    """Compute one walk-forward round IC for a challenger.

    Methodology:
      1. ``ValueScorer`` scores every ticker in the equity universe at
         the as_of date using its trained model.
      2. Load realized return = (price[as_of + horizon_days] / price[as_of]) - 1
         per ticker.
      3. Spearman rank correlation of scores vs the realized target = round IC.

    ``target_metric`` controls what the scores are correlated against (E1-OP-5b):

      * ``"adjusted"`` (default) — correlate vs the **same** cross-sectional
        target the model was trained on: sector-median-neutralized,
        trailing-vol-adjusted, per-date percentile-rank (via
        :func:`build_regression_target`). This makes the round IC directly
        comparable to the trained ``rank_ic`` (e.g. v7's 0.139). Without it,
        the round reports a raw-return Spearman (~0.02 for v7) that looks
        alarmingly low only because it is a different, unadjusted metric.
      * ``"raw"`` — legacy behaviour: correlate vs the raw forward return.

    Returns a populated :class:`RoundResult`. ``ic`` is None if fewer
    than 2 tickers had both a valid score and a horizon-end price.

    All tickers without sufficient point-in-time data are silently
    skipped — this matches Sibyl's existing PIT discipline (see
    DataAccessor) and keeps the IC honest.
    """
    import pandas as pd

    from sibyl.domains.equities.backtest import ValueScorer
    from sibyl.domains.equities.cross_sectional import build_regression_target
    from sibyl.domains.equities.data.store import EquityDataStore
    from sibyl.domains.equities.data.universe import EquityUniverse

    as_of_ts = pd.Timestamp(as_of, tz="UTC")
    horizon_ts = as_of_ts + pd.Timedelta(days=horizon_days)
    _derived = (
        [
            (str(f["name"]), str(f["formula"]))
            for f in formula_features
            if f.get("name") and f.get("formula")
        ]
        or None
        if formula_features
        else None
    )
    scorer = ValueScorer(model_dir, data_dir=data_dir, derived_formulas=_derived)

    # Score-time feature ablation (flywheel audit #3 — the keystone). A
    # challenger that proposes a feature_subset scores its OWN restricted view
    # of the model (non-subset features fed as NaN), so subset-bearing
    # challengers get DIFFERENT IC instead of the byte-identical IC every
    # challenger got when the spec's feature delta was ignored. Only features
    # the model actually knows can be ablated; if the subset doesn't overlap
    # the model's feature set at all, fall back to the full-feature baseline and
    # say so in the notes rather than NaN-ing everything into a degenerate
    # constant prediction. (A pure feature_additions hypothesis is handled
    # upstream by train-on-demand in tournament_registry._equities_scorer, which
    # trains a variant carrying the additions and passes ITS model_dir here with
    # feature_subset=None — slice 2/3. So this ablation path is feature_subset-only.)
    allowed_features: list[str] | None = None
    ablation_note = ""
    if feature_subset:
        model_features = set(scorer.feature_names)
        overlap = [f for f in feature_subset if f in model_features]
        if overlap:
            allowed_features = overlap
            ablation_note = (
                f"ablation: {len(overlap)}/{len(feature_subset)} subset features in model"
            )
        else:
            ablation_note = (
                "feature_subset has no overlap with model features "
                "(needs a trained variant) — scored as baseline"
            )

    store = EquityDataStore(data_dir)
    universe = EquityUniverse()
    tickers = universe.get_tickers()

    # Two-pass cohort scoring (E1-OP-6). Pass 1 assembles the base PIT feature row
    # for every ticker; we then compute the cohort's per-sector medians and inject
    # the cross-sectional sr_* (sector-relative) features before predicting. Scoring
    # ticker-by-ticker (scorer.score) leaves sr_* NaN — one ticker has no cohort to
    # form a sector median — which left them 100% NaN at replay and collapsed the
    # model's ranking, dropping the round IC toward ~0 (the v7 trained rank_ic is
    # 0.139). compute_sector_medians/apply_sector_relative reproduce the trainer's
    # single-date sr_* recipe over the scored cohort.
    from sibyl.domains.equities.firm_characteristics import (
        apply_sector_relative,
        compute_sector_medians,
    )

    staged: list[dict[str, Any]] = []  # {ticker, features, fwd_return, vol}
    n_skipped = 0

    for ticker in tickers:
        # Lookback widened 400->550d (E1-OP-5 sweep: 550d marginally best, but the
        # choice is IC-neutral — the win is the target metric below, not history).
        prices = store.load_prices(ticker, as_of_ts - pd.Timedelta(days=550), horizon_ts)
        if prices.empty:
            n_skipped += 1
            continue
        prices = prices.sort_values("date")
        prices_pit = prices[prices["date"] <= as_of_ts]
        if prices_pit.empty:
            n_skipped += 1
            continue

        # As-of price for the realized-return denominator
        as_of_price = float(prices_pit.iloc[-1]["close"])
        # Forward price: last close at-or-before horizon_ts
        prices_fwd = prices[(prices["date"] > as_of_ts) & (prices["date"] <= horizon_ts)]
        if prices_fwd.empty:
            n_skipped += 1
            continue
        fwd_price = float(prices_fwd.iloc[-1]["close"])
        if as_of_price <= 0:
            n_skipped += 1
            continue
        return_pct = (fwd_price / as_of_price) - 1.0

        features = scorer.build_features(ticker, as_of_ts, prices_pit)
        if features is None:
            n_skipped += 1
            continue

        # Trailing 60d realized vol for vol-adjustment (matches the trainer's
        # ticker_daily_vol; NaN -> 1.0 floor inside build_regression_target).
        trailing_vol = float("nan")
        closes = prices_pit["close"]
        if len(closes) >= 11:
            daily_ret = closes.pct_change().dropna()
            if len(daily_ret) >= 10:
                trailing_vol = float(daily_ret.tail(60).std())

        staged.append(
            {
                "ticker": ticker,
                "features": features,
                "fwd_return": return_pct,
                "vol": trailing_vol,
            }
        )

    # Cohort per-sector medians, then inject sr_* and predict (pass 2).
    base_rows = {str(s["ticker"]): s["features"] for s in staged}
    sector_medians = compute_sector_medians(base_rows, universe.sector_map)

    rows: list[dict[str, float | str]] = []  # one per scored ticker
    for s in staged:
        feats = s["features"]
        feats.update(
            apply_sector_relative(feats, str(s["ticker"]), universe.sector_map, sector_medians)
        )
        score = scorer.predict_features(feats, allowed_features=allowed_features)
        if score is None:
            n_skipped += 1
            continue
        rows.append(
            {
                "ticker": s["ticker"],
                "score": score,
                "fwd_return": s["fwd_return"],
                "vol": s["vol"],
            }
        )

    n = len(rows)
    # Hash the cohort that ACTUALLY entered the IC (not the input universe): the
    # live-confirmation gate pairs a challenger and the incumbent only when their
    # universe_hash is equal, so this must reflect the materialized name set. Two
    # models scored at the same rebalance match iff they scored the identical cohort.
    scored_universe_hash = (
        hashlib.sha256(",".join(sorted(str(r["ticker"]) for r in rows)).encode()).hexdigest()[:32]
        if rows
        else None
    )
    ic_raw: float | None = None
    if n < 2:
        ic = None
    elif target_metric == "raw":
        ic = rank_correlation(
            [float(r["score"]) for r in rows], [float(r["fwd_return"]) for r in rows]
        )
        ic_raw = ic
    else:
        # E1-OP-5b: build the model's training target cross-section for THIS
        # date (single-date cross-section), then correlate scores vs it. Spearman
        # is rank-invariant, so the [0,1] percentile-rank vs the adjusted return
        # give the same IC — we use the adjusted return directly via the builder.
        rdf = pd.DataFrame(rows)
        rdf["date"] = as_of  # single cross-section
        vol_series = rdf["vol"]
        vol_series.index = rdf.index
        target = build_regression_target(
            rdf[["date", "ticker", "fwd_return"]].copy(),
            sector_map=universe.sector_map,
            vol_series=vol_series if vol_series.notna().any() else None,
        )
        ic = rank_correlation(list(rdf["score"]), [float(v) for v in target.to_numpy()])
        # Continuity: also report the legacy raw-return Spearman so operators
        # can compare against pre-2026-06 soak/round history without unit
        # confusion (E1-OP-5b residual).
        ic_raw = rank_correlation(
            [float(r["score"]) for r in rows], [float(r["fwd_return"]) for r in rows]
        )

    logger.info(
        "tournament round: challenger=%s as_of=%s horizon=%d n_obs=%d skipped=%d metric=%s ic=%s",
        challenger_name,
        as_of,
        horizon_days,
        n,
        n_skipped,
        target_metric,
        f"{ic:.4f}" if ic is not None else "None",
    )
    notes = f"horizon={horizon_days}d skipped={n_skipped} metric={target_metric}"
    if ic_raw is not None:
        notes += f" ic_raw={ic_raw:.4f}"
    if ablation_note:
        notes = f"{notes}; {ablation_note}"
    return RoundResult(
        challenger_name=challenger_name,
        round_at=as_of,
        ic=ic,
        n_observations=n,
        n_tickers=len(tickers),
        cohort_label=cohort_label,
        notes=notes,
        label_horizon_days=horizon_days,
        universe_hash=scored_universe_hash,
    )


# ---------------------------------------------------------------------
# Cohort prediction-decorrelation (ADR-005 §5 diversity, v1.2)
# ---------------------------------------------------------------------


def _pairwise_prediction_corr(
    outcomes: list[dict[str, Any]], model_ids: list[str], *, min_overlap: int = 30
) -> dict[str, Any]:
    """Mean/max pairwise Spearman of the experts' predicted probabilities.

    Aligns each ``model_id``'s ``signal_predicted_prob`` on ``contract_id`` and
    correlates every expert pair with >= ``min_overlap`` common contracts via the
    shared tie-robust :func:`~sibyl.trading.festina._stats.rank_correlation`
    (predicted-prob vectors are tie-heavy — many contracts share a calibrated
    probability — so ordinal ranks would bias the metric away from true Spearman).
    ``mean_pairwise`` is ``None`` when no pair clears ``min_overlap`` (insufficient
    data → the §5 gate treats it as NOT diverse, fail-closed). ``n_experts_in_pairs``
    is the count of experts that contributed at least one valid pairwise correlation
    — the honest "serving cohort size" the §5 gate compares against its minimum, so a
    decorrelated 2-of-5 serving sub-cohort can't masquerade as the full cohort. This
    is the cross-expert analog of the D2 intra-expert degeneracy guard.

    Duplicate ``(model_id, contract_id)`` rows collapse last-write-wins; callers pass
    chronologically-appended rows (optionally already ``window_days``-filtered), so the
    retained value is the most recent prediction in scope.
    """
    from itertools import combinations

    wanted = set(model_ids)
    by_model: dict[str, dict[str, float]] = {}
    for row in outcomes:
        m = row.get("model_id")
        if m not in wanted:
            continue
        c = row.get("contract_id")
        p = row.get("signal_predicted_prob")
        # bool is an int subclass — exclude it so a stray True/False can't coerce to 1.0/0.0.
        if c is None or isinstance(p, bool) or not isinstance(p, int | float):
            continue
        by_model.setdefault(str(m), {})[str(c)] = float(p)
    corrs: list[float] = []
    experts_in_pairs: set[str] = set()
    for a, b in combinations(sorted(by_model), 2):
        common = set(by_model[a]) & set(by_model[b])
        if len(common) < min_overlap:
            continue
        ordered = sorted(common)
        s = rank_correlation([by_model[a][c] for c in ordered], [by_model[b][c] for c in ordered])
        if s is not None:
            corrs.append(s)
            experts_in_pairs.update((a, b))
    return {
        "mean_pairwise": (sum(corrs) / len(corrs)) if corrs else None,
        "max_pairwise": max(corrs) if corrs else None,
        "n_pairs": len(corrs),
        "n_experts_with_data": len(by_model),
        "n_experts_in_pairs": len(experts_in_pairs),
        "min_overlap": min_overlap,
    }


def cohort_prediction_correlation(
    model_ids: list[str],
    *,
    outcomes_path: str = "data/validator_outcomes.jsonl",
    window_days: int | None = None,
    min_overlap: int = 30,
) -> dict[str, Any]:
    """Read ``validator_outcomes.jsonl`` → :func:`_pairwise_prediction_corr`.

    Fail-soft: a missing/unreadable file → ``mean_pairwise=None`` so the §5 gate
    holds (promote is the dangerous direction).

    Reads through the ARCHIVE-AWARE :func:`~sibyl.trading.
    validator_outcome_ledger.load_outcomes` (jsonl-rotation): the ADR-005 §5
    diversity gate calls this with ``window_days=None`` — a full-history read —
    and rotation must not silently shrink a gate's window to the live tail.
    """
    from datetime import timedelta

    from sibyl.trading.validator_outcome_ledger import load_outcomes

    cutoff = (datetime.now(UTC) - timedelta(days=window_days)) if window_days is not None else None
    try:
        rows: list[dict[str, Any]] = load_outcomes(outcomes_path, settled_since=cutoff)
    except OSError:
        return {
            "mean_pairwise": None,
            "max_pairwise": None,
            "n_pairs": 0,
            "n_experts_with_data": 0,
            "min_overlap": min_overlap,
        }
    return _pairwise_prediction_corr(rows, model_ids, min_overlap=min_overlap)


# ---------------------------------------------------------------------
# Crypto Brier-skill scorer (validator-outcomes-based)
# ---------------------------------------------------------------------


def score_round_for_binary_challenger(
    *,
    challenger_name: str,
    as_of: str,
    domain: str = "crypto",
    window_days: int = 30,
    outcomes_path: str = "data/validator_outcomes.jsonl",
    cohort_label: str = "",
    model_id_filter: str | None = None,
) -> RoundResult:
    """Compute one tournament round for a binary-outcome challenger.

    When ``model_id_filter`` is set, only validator-outcome rows whose
    ``model_id`` matches the filter contribute to the Brier score —
    each challenger scores its own predictions, not the union of every
    model that produced a signal in the domain. Leaving the filter None
    preserves the legacy "all-outcomes" behavior used by baseline specs
    (``seed_tournament_challengers.py``); per-challenger inference
    seeds (``seed_crypto_v17_cohort.py``) pass the filter through.

    Methodology:
      1. Read ``validator_outcomes.jsonl`` (populated by
         :class:`ValidatorOutcomeRecorder` on every settled contract).
      2. Filter to ``domain == "crypto"`` rows whose ``settled_at``
         falls in the ``[as_of - window_days, as_of]`` window.
      3. Compute Brier score = mean((yes_prob - outcome)\u00b2).
      4. Return ``ic = 1 - brier`` so higher-is-better matches the rest
         of the harness\u0027s comparison logic. Empty windows or
         degenerate inputs return ``ic = None``.

    YES-prob coherence (ADR-021 #24, forward-only): the score reads the
    row's ``yes_prob`` (the calibrated P(YES)), NEVER the legacy
    ``signal_predicted_prob`` \u2014 that field is SIDE-RELATIVE (P of the
    bet side after the NO-side flip), and scoring it against
    ``actual_outcome_yes`` corrupted crypto Brier on every side='no' row
    (live evidence: Brier(p)=0.73-0.83 vs Brier(1-p)=0.15-0.19). Rows
    WITHOUT a numeric ``yes_prob`` are EXCLUDED from scoring and counted
    in the result notes (``legacy_rows_excluded=N``) \u2014 historical rows
    are unreliable and must never be guessed at, so this scorer is
    forward-only from the producers' yes_prob deploy.

    This is a *production-model* scorer — every challenger registered in
    :class:`CryptoTournament` produces the same metric until a
    challenger-specific inference path lands in stage 3c. That keeps the
    tournament harness end-to-end testable today; per-challenger
    inference is the next horizon of work.
    """
    from datetime import UTC, datetime, timedelta
    from pathlib import Path as _Path

    from sibyl.monitoring.jsonl_rotation import archive_segments
    from sibyl.trading.validator_outcome_ledger import load_outcomes

    p = _Path(outcomes_path)
    if not p.is_file() and not archive_segments(p):
        return RoundResult(
            challenger_name=challenger_name,
            round_at=as_of,
            ic=None,
            n_observations=0,
            n_tickers=0,
            cohort_label=cohort_label,
            notes="outcomes file missing",
        )

    try:
        as_of_ts = datetime.fromisoformat(as_of)
        if as_of_ts.tzinfo is None:
            as_of_ts = as_of_ts.replace(tzinfo=UTC)
    except ValueError:
        return RoundResult(
            challenger_name=challenger_name,
            round_at=as_of,
            ic=None,
            n_observations=0,
            n_tickers=0,
            cohort_label=cohort_label,
            notes=f"invalid as_of: {as_of}",
        )

    cutoff = as_of_ts - timedelta(days=window_days)
    sse = 0.0  # sum of squared errors
    n = 0
    legacy_rows_excluded = 0  # in-window rows lacking a numeric yes_prob (never guessed)
    contract_ids: set[str] = set()
    probs: list[float] = []  # D2-guard: retain preds to measure spread
    # Archive-aware windowed read (jsonl-rotation): the domain + settled-at
    # window filters are load_outcomes' own (identical fail-closed semantics —
    # unparseable settled_at is excluded), and spanning the gzip archive
    # segments means a scoring window wider than the live tail never shrinks.
    for row in load_outcomes(
        outcomes_path,
        domain=domain,
        settled_since=cutoff,
        settled_until=as_of_ts,
    ):
        if model_id_filter is not None and row.get("model_id") != model_id_filter:
            continue
        outcome = row.get("actual_outcome_yes")
        if outcome is None:
            continue
        # ADR-021 #24 fail-closed read: score the calibrated P(YES), never
        # the side-relative signal_predicted_prob. Legacy rows without a
        # numeric yes_prob are EXCLUDED + counted — their probability
        # convention cannot be proven, so guessing would fabricate skill.
        prob = row.get("yes_prob")
        if isinstance(prob, bool) or not isinstance(prob, int | float):
            legacy_rows_excluded += 1
            continue
        err = float(prob) - (1.0 if bool(outcome) else 0.0)
        sse += err * err
        n += 1
        probs.append(float(prob))
        cid = row.get("contract_id") or ""
        if cid:
            contract_ids.add(cid)

    # D2-guard: a hollow/saturated expert pins its predictions near a
    # constant, which Brier IC *rewards* (~0.75 at p=0.5). Measure the
    # spread so ``is_auto_promotable`` can reject a degenerate leader that
    # the IC gate would otherwise wave through. Population std (not sample)
    # so a single repeated value yields exactly 0.0, not a divide-by-(n-1).
    pred_std: float | None = None
    pred_distinct_frac: float | None = None
    if n >= 2:
        mean_p = sum(probs) / n
        pred_std = math.sqrt(sum((q - mean_p) ** 2 for q in probs) / n)
        # Round to 1e-3 before counting distinct so float noise on truly
        # constant predictions doesn't inflate the distinct fraction.
        pred_distinct_frac = len({round(q, 3) for q in probs}) / n

    # Counted note (never silent): rows excluded because they predate the
    # yes_prob producers. Appended to BOTH branches so a fully-legacy window
    # reads "n=0 (insufficient) legacy_rows_excluded=N", not a bare n=0.
    legacy_note = f" legacy_rows_excluded={legacy_rows_excluded}" if legacy_rows_excluded else ""
    if n < 2:
        ic: float | None = None
        notes = (
            f"window=[{cutoff.isoformat()},{as_of_ts.isoformat()}] n={n} "
            f"(insufficient){legacy_note}"
        )
    else:
        brier = sse / n
        ic = 1.0 - brier
        filter_note = f" model_id={model_id_filter}" if model_id_filter else ""
        notes = (
            f"domain={domain} window={window_days}d brier={brier:.4f}"
            f" pred_std={pred_std:.4f}{filter_note}{legacy_note}"
        )
    logger.info(
        "%s tournament round: challenger=%s as_of=%s n_obs=%d ic=%s legacy_excluded=%d",
        domain,
        challenger_name,
        as_of,
        n,
        f"{ic:.4f}" if ic is not None else "None",
        legacy_rows_excluded,
    )
    return RoundResult(
        challenger_name=challenger_name,
        round_at=as_of,
        ic=ic,
        n_observations=n,
        n_tickers=len(contract_ids),
        cohort_label=cohort_label,
        notes=notes,
        pred_std=pred_std,
        pred_distinct_frac=pred_distinct_frac,
    )


def score_round_for_crypto_challenger(
    *,
    challenger_name: str,
    as_of: str,
    window_days: int = 30,
    outcomes_path: str = "data/validator_outcomes.jsonl",
    cohort_label: str = "",
    model_id_filter: str | None = None,
) -> RoundResult:
    """Backward-compat alias for :func:`score_round_for_binary_challenger`.

    Stage 3b shipped this name; Stage 3d generalized the body. Existing
    tests + the registry's crypto scorer-adapter still reference the
    old name, so this thin wrapper preserves both call sites without
    requiring a rename across the codebase. The ``model_id_filter``
    passthrough was added with plan item #2 so the v17 cohort can
    seed challengers via either entry point.
    """
    return score_round_for_binary_challenger(
        challenger_name=challenger_name,
        as_of=as_of,
        domain="crypto",
        window_days=window_days,
        model_id_filter=model_id_filter,
        outcomes_path=outcomes_path,
        cohort_label=cohort_label,
    )
