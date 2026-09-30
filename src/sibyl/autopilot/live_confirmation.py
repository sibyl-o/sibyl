"""Layer-1 live-settled promotion confirmation (ADR-021 Phase-2 PR-C).

THE PAYOFF OF THE MEASUREMENT-FIRST REBUILD
-------------------------------------------
Phase-1 built the scoreboard (``alpha_event_ledger`` + ``model_performance_series``);
PR-A folded equities into it; PR-B built the *paired* challenger-vs-incumbent read
(:mod:`sibyl.monitoring.scoreboard_pairs`). This module is where that measurement
finally **enters the promotion verdict**: a shadow→live recommendation stops being
decided on backtests alone (Layer 0 — :func:`sibyl.autopilot.promotion_gate.decide`)
and starts requiring **live-settled confirmation** (Layer 1, here). The two are an
AND-gate: ``promote = Layer0 ∧ Layer1``.

ADVISORY-FIRST (safety)
-----------------------
Layer 1 ships ``advisory`` by default: it COMPUTES + LOGS + ATTACHES its verdict to
the promotion decision but does NOT change the promote/no-promote outcome. Only when
an operator flips ``live_gate_mode = "mandatory"`` (after calibrating the thresholds
on real shadow data) does Layer 1 become a hard AND that can flip ``promote → False``.
It can never *cause* a promotion — at worst (advisory) it annotates, at best
(mandatory) it blocks one Layer 0 would have allowed. The human ``/promote_from_shadow``
sign-off is unchanged; this gate informs it, never replaces it.

THE GRADUATED DECISION RULE (non-inferiority → superiority)
-----------------------------------------------------------
Reading a :class:`~sibyl.monitoring.scoreboard_pairs.PairedComparison` (sign-normalized
so ``mean_delta > 0`` ⇒ challenger better):

* **INSUFFICIENT** — ``n_matched < min_n`` OR ``low_sample`` OR no pre-registration.
  Never a pass; the gate refuses to act on too-thin live evidence (→ HOLD upstream).
* **FAIL (universe mismatch)** — too many would-be pairs were dropped for
  non-comparable universes (``n_dropped/(n_matched+n_dropped) > max_mismatch_frac``):
  the comparison itself can't be trusted.
* **NON-INFERIORITY** (early, ``min_n <= n < superiority_n``) — pass if the delta CI
  excludes meaningful DEGRADATION (``delta_ci_low > -epsilon_degradation``). "Not
  worse on live data" graduates a fresh shadow.
* **SUPERIORITY** (mature, ``n >= superiority_n``) — pass only if the delta clears the
  incumbent by a margin (``delta_ci_low > +margin``). The bar rises with evidence.

PRE-REGISTRATION (anti hypothesis-shopping)
-------------------------------------------
When a challenger earns the ``shadow_production`` label its trial is PRE-REGISTERED
(:func:`pre_register_trial`): ``(model_id, version, domain, metric_kind, min_n,
superiority_n + the rule thresholds, the FROZEN incumbent model_id+version,
registered_at)``. ``live_confirmation`` reads the pre-registered incumbent + metric +
thresholds — so the comparison window/metric/bar can't be cherry-picked after seeing
data, and the incumbent is FROZEN at registration (not re-resolved to whatever
``get_production`` happens to be later). The natural-key ``ON CONFLICT DO NOTHING``
means the FIRST registration wins: re-running cannot move the goalposts. A challenger
with no pre-registration is INSUFFICIENT (an unregistered trial cannot be confirmed).

ALPHA SPENDING (repeated looks)
-------------------------------
The gate is re-evaluated as live data accumulates — repeated looks at the same
hypothesis inflate false-positives. The simple, documented guard here is the
SUPERIORITY threshold rising with ``n`` (a fixed bar at every look is the gameable
case) plus evaluating only at the domain's settlement EPOCH (the canary cadence),
not continuously. A full O'Brien-Fleming / alpha-spending boundary is a deliberate
follow-up (TODO below) — kept simple + documented here, not over-built.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from sibyl.monitoring.scoreboard_metrics import EQUITIES_COMPOSITE_METRIC_KIND
from sibyl.monitoring.scoreboard_pairs import (
    BINARY_LEDGER_DOMAINS,
    BINARY_LEDGER_METRIC_KIND,
    CRYPTO_LEDGER_METRIC_KIND,
    PairedComparison,
    PairedComparisonConfig,
    binary_paired_comparison_ledger,
    crypto_paired_comparison_ledger,
    paired_comparison,
)
from sibyl.research.weather_live_gate import WEATHER_LIVE_METRIC_KIND
from sibyl.risk.data_quality_halt import HaltHistoryUnreadable, was_halted_during

logger = logging.getLogger(__name__)

# The env the live-settled measurement runs in — the paper shadow soak. The
# data-quality-halt taint check queries halts recorded in THIS env (halts are
# per-(domain, env); ``model_performance_series`` is the paper soak's series).
_LIVE_MEASUREMENT_ENV = "paper"

# ── Verdict vocabulary ──────────────────────────────────────────────────────
# Stable string constants (serialized into the audit trail / portal). ``passed``
# is True only for the two PASS_* verdicts; everything else holds/blocks.
INSUFFICIENT = "insufficient"
NO_PRE_REGISTRATION = "insufficient_no_pre_registration"
DEFERRED_DOMAIN = "insufficient_deferred_domain"
# The live-settled evaluation window overlapped a data-quality halt → the evidence
# is tainted (the model was scored on known-degraded data). Never a pass; treated as
# INSUFFICIENT (defer, don't confirm) rather than a hard FAIL — a halt is not the
# challenger's fault, so the trial waits for a clean window instead of being punished.
INSUFFICIENT_DATA_QUALITY_HALT = "insufficient_data_quality_halt"
FAIL_UNIVERSE_MISMATCH = "fail_universe_mismatch"
PASS_NON_INFERIORITY = "pass_non_inferiority"
FAIL_DEGRADATION = "fail_degradation"
PASS_SUPERIORITY = "pass_superiority"
FAIL_SUPERIORITY = "fail_superiority"

_PASSING_VERDICTS = frozenset({PASS_NON_INFERIORITY, PASS_SUPERIORITY})

# Domains whose paired read-path is implemented: equities (series pairing,
# PR-B), crypto (shadow-forecaster ledger RPS), the binary ledger domains
# (mlb/nfl/nhl/economics — per-contract Brier pairing from alpha_event_ledger,
# WS1 PR-3), and weather (RSI S2': the promoted θ applied to the baseline cohort's
# post-flip cells, paired per event on RSI PR-3b's statistic; research.weather_live_gate).
LIVE_GATE_DOMAINS: frozenset[str] = (
    frozenset({"equities", "crypto", "weather"}) | BINARY_LEDGER_DOMAINS
)

# Live-gated domains whose verdict is decided ONCE, at a pre-registered look-1, and only
# re-reported afterwards (weather: research.weather_live_gate). Their decision is final,
# so the canary acts on it at first sight: a fail_* retires the shadow (the ADR-026
# precedent "a look-1 FAIL revokes"), and the canary archives the look-1 decision.
SINGLE_LOOK_DOMAINS: frozenset[str] = frozenset({"weather"})

# Generous ceiling on the ledger matcher's calendar window (independent of, and
# always looser than, the ``since=registered_at`` OOS bound the trial actually
# enforces) -- big enough that a long-soaking trial is never truncated by this
# constant rather than by real data availability.
_CRYPTO_LEDGER_WINDOW_DAYS = 365

# Binary-domain trial-age ceiling (WS1 PR-3, panel L2): a registration older
# than this is refused (re-register) — no unbounded evidence accrual.
_BINARY_REGISTRATION_MAX_AGE_DAYS = 365

# The metric the paired comparison + pre-registration key on, per domain. Equities
# is the composite rank-IC (EQUITIES_COMPOSITE_METRIC_KIND) — the persist
# (scoreboard.persist_equities_rank_ic_point), the paired read (scoreboard_pairs),
# and this prereg key MUST agree or a challenger/incumbent silently fail to join.
# Crypto's LIVE gate confirms on the shadow-forecaster ledger's event-level RPS
# (CRYPTO_LEDGER_METRIC_KIND) — this is deliberately NOT the stage-1 entry gate's
# per-contract Brier (CRYPTO_METRIC_KIND, scoreboard_pairs.py), which stays
# untouched for validator-outcomes entry scoring. New crypto pre-registrations
# freeze "rps" via this map's default (pre_register_trial); the ledger matcher is
# wired into the live_confirmation routing separately.
_METRIC_KIND: dict[str, str] = {
    "equities": EQUITIES_COMPOSITE_METRIC_KIND,
    "crypto": CRYPTO_LEDGER_METRIC_KIND,
    # Binary ledger domains (WS1 PR-3): per-contract Brier from alpha_event_ledger.
    **{d: BINARY_LEDGER_METRIC_KIND for d in BINARY_LEDGER_DOMAINS},
    # Weather (RSI S2'): the mean per-event Brier gain of the promoted θ.
    "weather": WEATHER_LIVE_METRIC_KIND,
}


def metric_kind_for_domain(domain: str) -> str:
    """The scoreboard metric_kind the live gate compares for ``domain``."""
    return _METRIC_KIND.get((domain or "").lower(), "rank_ic")


@dataclass(frozen=True)
class LiveGateConfig:
    """Named thresholds for the Layer-1 graduated decision rule (documented defaults).

    All knobs are per-domain config (panel order: thresholds are documented, not
    buried). The decision thresholds (``min_n`` … ``max_mismatch_frac``) are FROZEN
    into the pre-registration at shadow-promotion time, so a later config edit can't
    retroactively change a trial's bar; the measurement knobs (``bootstrap_n`` …
    ``max_ci_halfwidth``) drive the delta-CI computation and are read live.

    Defaults (equities, weekly rebalances):

    * ``min_n = 12`` — ~a quarter of weekly rebalances before any live verdict is
      decisive (below it → INSUFFICIENT, never a pass).
    * ``superiority_n = 26`` — ~half a year of rebalances; at/above it the bar rises
      from "not worse" to "beats by a margin".
    * ``epsilon_degradation = 0.01`` — non-inferiority tolerance, in rank-IC units:
      the challenger may not have a delta CI dipping below −0.01 IC.
    * ``margin = 0.005`` — superiority bar, in rank-IC units: the delta CI low must
      clear +0.005 IC to graduate a mature challenger.
    * ``max_mismatch_frac = 0.5`` — if >50% of would-be pairs are dropped for
      universe mismatch the comparison is untrustworthy → FAIL.
    * ``max_ci_halfwidth = None`` — optional delta-CI width ceiling (flags
      ``low_sample`` even above the count floor); ``None`` = count floor only.

    Crypto's unit is a settled CONTRACT (dozens/day, not weekly rebalances) and its
    epsilon/margin are in Brier units — its knobs come from ``configs/autopilot.toml``
    ``[domains.crypto]``, never these equities-calibrated defaults.
    """

    min_n: int = 12
    superiority_n: int = 26
    epsilon_degradation: float = 0.01
    margin: float = 0.005
    max_mismatch_frac: float = 0.5
    # Measurement knobs (the paired-comparison delta-CI bootstrap).
    bootstrap_n: int = PairedComparisonConfig.bootstrap_n
    bootstrap_seed: int = PairedComparisonConfig.bootstrap_seed
    confidence: float = PairedComparisonConfig.confidence
    max_ci_halfwidth: float | None = None

    def paired_config(self) -> PairedComparisonConfig:
        """Build the :class:`PairedComparisonConfig` for the delta-CI bootstrap."""
        return PairedComparisonConfig(
            bootstrap_n=self.bootstrap_n,
            bootstrap_seed=self.bootstrap_seed,
            confidence=self.confidence,
            max_ci_halfwidth=self.max_ci_halfwidth,
        )


@dataclass(frozen=True)
class LiveConfirmation:
    """Layer-1 verdict on one challenger-vs-frozen-incumbent live comparison.

    ``passed`` is True only on a PASS_* verdict; the AND-gate (advisory/mandatory)
    reads it via :func:`live_gate_outcome`. ``pre_registered`` is False when the
    challenger had no pre-registration (→ INSUFFICIENT). All fields serialize into
    the audit trail via :meth:`to_dict`.
    """

    domain: str
    challenger_id: str
    challenger_version: int
    incumbent_id: str | None
    incumbent_version: int | None
    metric_kind: str
    verdict: str
    stage: str  # "non_inferiority" | "superiority" | "insufficient" | "mismatch" | …
    passed: bool
    pre_registered: bool
    n_matched: int
    n_dropped_universe_mismatch: int
    mismatch_frac: float
    mean_delta: float | None
    delta_ci_low: float | None
    delta_ci_high: float | None
    low_sample: bool
    min_n: int
    superiority_n: int
    reason: str
    paired: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain": self.domain,
            "challenger_id": self.challenger_id,
            "challenger_version": self.challenger_version,
            "incumbent_id": self.incumbent_id,
            "incumbent_version": self.incumbent_version,
            "metric_kind": self.metric_kind,
            "verdict": self.verdict,
            "stage": self.stage,
            "passed": self.passed,
            "pre_registered": self.pre_registered,
            "n_matched": self.n_matched,
            "n_dropped_universe_mismatch": self.n_dropped_universe_mismatch,
            "mismatch_frac": self.mismatch_frac,
            "mean_delta": self.mean_delta,
            "delta_ci_low": self.delta_ci_low,
            "delta_ci_high": self.delta_ci_high,
            "low_sample": self.low_sample,
            "min_n": self.min_n,
            "superiority_n": self.superiority_n,
            "reason": self.reason,
            "paired": dict(self.paired),
        }


@dataclass(frozen=True)
class PreRegistration:
    """A pre-registered promotion trial (the anti hypothesis-shopping record).

    Frozen at shadow-promotion time. ``incumbent_id`` / ``incumbent_version`` are the
    FROZEN baseline the live gate must compare against (never a re-resolved current
    production). The rule thresholds are frozen too so the bar can't be edited mid-trial.
    """

    model_id: str
    model_version: int
    domain: str
    metric_kind: str
    min_n: int
    superiority_n: int
    epsilon_degradation: float
    margin: float
    max_mismatch_frac: float
    incumbent_id: str
    incumbent_version: int
    registered_at: str | None = None

    def gate_config(self, base: LiveGateConfig | None = None) -> LiveGateConfig:
        """Build a :class:`LiveGateConfig` from the FROZEN thresholds.

        Decision thresholds come from the (frozen) pre-registration; the measurement
        knobs (bootstrap / CI width) come from ``base`` (current config) because they
        describe how the CI is *computed*, not the trial's bar.
        """
        b = base or LiveGateConfig()
        return LiveGateConfig(
            min_n=self.min_n,
            superiority_n=self.superiority_n,
            epsilon_degradation=self.epsilon_degradation,
            margin=self.margin,
            max_mismatch_frac=self.max_mismatch_frac,
            bootstrap_n=b.bootstrap_n,
            bootstrap_seed=b.bootstrap_seed,
            confidence=b.confidence,
            max_ci_halfwidth=b.max_ci_halfwidth,
        )


class _DbLike(Protocol):
    """The slice of ``SibylDatabase`` the live gate needs (lets tests inject a fake)."""

    def fetch_one_dict(
        self, query: str, params: tuple[Any, ...] | None = ...
    ) -> dict[str, Any] | None: ...

    def fetch_all_dicts(
        self, query: str, params: tuple[Any, ...] | None = ...
    ) -> list[dict[str, Any]]: ...

    def execute_returning(
        self, query: str, params: tuple[Any, ...] | dict[str, Any] | None = ...
    ) -> tuple[Any, ...] | None: ...


# ── Pre-registration store (migration 044: promotion_trial_registry) ────────

_PREREG_INSERT = """
    INSERT INTO promotion_trial_registry (
        model_id, model_version, domain, metric_kind, min_n, superiority_n,
        epsilon_degradation, margin, max_mismatch_frac, incumbent_id, incumbent_version
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (model_id, model_version, domain, metric_kind) DO NOTHING
    RETURNING trial_id
"""

_PREREG_SELECT = """
    SELECT model_id, model_version, domain, metric_kind, min_n, superiority_n,
           epsilon_degradation, margin, max_mismatch_frac, incumbent_id,
           incumbent_version, registered_at
    FROM promotion_trial_registry
    WHERE domain = %s AND model_id = %s AND model_version = %s
    ORDER BY registered_at ASC
    LIMIT 1
"""


def _prereg_params(
    *,
    model_id: str,
    model_version: int,
    domain: str,
    incumbent_id: str,
    incumbent_version: int,
    config: LiveGateConfig,
    metric_kind: str | None = None,
) -> tuple[Any, ...]:
    """The ``_PREREG_INSERT`` parameters: ONE builder for the db-level and cursor-level
    writers, so the two cannot freeze different trials."""
    return (
        model_id,
        int(model_version),
        domain,
        metric_kind or metric_kind_for_domain(domain),
        int(config.min_n),
        int(config.superiority_n),
        float(config.epsilon_degradation),
        float(config.margin),
        float(config.max_mismatch_frac),
        incumbent_id,
        int(incumbent_version),
    )


def _log_prereg(created: bool, params: tuple[Any, ...], config: LiveGateConfig) -> None:
    model_id, model_version, domain, mk = params[:4]
    incumbent_id, incumbent_version = params[9:11]
    logger.info(
        "live-gate pre-registration %s: challenger=%s v%s domain=%s metric=%s "
        "incumbent=%s v%s min_n=%d superiority_n=%d",
        "CREATED" if created else "already exists (frozen trial kept)",
        model_id,
        model_version,
        domain,
        mk,
        incumbent_id,
        incumbent_version,
        config.min_n,
        config.superiority_n,
    )


def pre_register_trial(
    db: _DbLike,
    *,
    model_id: str,
    model_version: int,
    domain: str,
    incumbent_id: str,
    incumbent_version: int,
    config: LiveGateConfig,
    metric_kind: str | None = None,
) -> bool:
    """Pre-register a promotion trial (idempotent; first registration wins).

    Returns True when a NEW pre-registration row was created, False when one already
    existed (``ON CONFLICT DO NOTHING`` — the frozen incumbent/metric/thresholds are
    kept, so re-running the autopilot cannot move the goalposts). The incumbent passed
    here is FROZEN into the record and is what the live gate later compares against.
    """
    return (
        pre_register_trial_id(
            db,
            model_id=model_id,
            model_version=model_version,
            domain=domain,
            incumbent_id=incumbent_id,
            incumbent_version=incumbent_version,
            config=config,
            metric_kind=metric_kind,
        )
        is not None
    )


def pre_register_trial_id(
    db: _DbLike,
    *,
    model_id: str,
    model_version: int,
    domain: str,
    incumbent_id: str,
    incumbent_version: int,
    config: LiveGateConfig,
    metric_kind: str | None = None,
) -> int | None:
    """:func:`pre_register_trial`, returning the id of the trial THIS call created
    (``INSERT … ON CONFLICT DO NOTHING RETURNING trial_id``), or None when the natural key
    already had one. None is never resolved to the existing row: that row was frozen by
    an EARLIER flip, and a promotion stamping it would be credited with that flip's
    look-1 (ADR-026 M4, PR-B round 4)."""
    params = _prereg_params(
        model_id=model_id,
        model_version=model_version,
        domain=domain,
        incumbent_id=incumbent_id,
        incumbent_version=incumbent_version,
        config=config,
        metric_kind=metric_kind,
    )
    row = db.execute_returning(_PREREG_INSERT, params)
    _log_prereg(row is not None, params, config)
    return int(row[0]) if row is not None else None


def pre_register_trial_on(
    cur: Any,
    *,
    model_id: str,
    model_version: int,
    domain: str,
    incumbent_id: str,
    incumbent_version: int,
    config: LiveGateConfig,
    metric_kind: str | None = None,
) -> bool:
    """:func:`pre_register_trial` on the CALLER's cursor, inside the caller's transaction
    (RSI S3a-1 (b): the weather flip and its pre-registration commit together or not at
    all). It RAISES on any error, so the caller's transaction rolls back; the log line is
    written before the caller commits, so "CREATED" means "created if the flip commits"."""
    return (
        pre_register_trial_id_on(
            cur,
            model_id=model_id,
            model_version=model_version,
            domain=domain,
            incumbent_id=incumbent_id,
            incumbent_version=incumbent_version,
            config=config,
            metric_kind=metric_kind,
        )
        is not None
    )


def pre_register_trial_id_on(
    cur: Any,
    *,
    model_id: str,
    model_version: int,
    domain: str,
    incumbent_id: str,
    incumbent_version: int,
    config: LiveGateConfig,
    metric_kind: str | None = None,
) -> int | None:
    """:func:`pre_register_trial_on`, returning the id of the trial THIS call created (the
    INSERT's own ``RETURNING trial_id``), or None on a conflict, exactly as
    :func:`pre_register_trial_id` does: the weather flip stamps that id on its verdict from
    inside its own transaction (ADR-026 M4, PR-B round 5). It RAISES on any error."""
    params = _prereg_params(
        model_id=model_id,
        model_version=model_version,
        domain=domain,
        incumbent_id=incumbent_id,
        incumbent_version=incumbent_version,
        config=config,
        metric_kind=metric_kind,
    )
    cur.execute(_PREREG_INSERT, params)
    row = cur.fetchone()
    _log_prereg(row is not None, params, config)
    return int(row[0]) if row is not None else None


def read_pre_registration(
    db: _DbLike,
    *,
    domain: str,
    model_id: str,
    model_version: int,
) -> PreRegistration | None:
    """Read the (earliest = frozen) pre-registration for a challenger, or None."""
    row = db.fetch_one_dict(_PREREG_SELECT, (domain, model_id, int(model_version)))
    if not row:
        return None
    return PreRegistration(
        model_id=row["model_id"],
        model_version=int(row["model_version"]),
        domain=row["domain"],
        metric_kind=row["metric_kind"],
        min_n=int(row["min_n"]),
        superiority_n=int(row["superiority_n"]),
        epsilon_degradation=float(row["epsilon_degradation"]),
        margin=float(row["margin"]),
        max_mismatch_frac=float(row["max_mismatch_frac"]),
        incumbent_id=row["incumbent_id"],
        incumbent_version=int(row["incumbent_version"]),
        registered_at=str(row["registered_at"]) if row.get("registered_at") else None,
    )


# ── The decision rule (pure: PairedComparison → LiveConfirmation) ───────────


def _insufficient(
    *,
    domain: str,
    challenger_id: str,
    challenger_version: int,
    incumbent_id: str | None,
    incumbent_version: int | None,
    metric_kind: str,
    config: LiveGateConfig,
    verdict: str,
    reason: str,
    pre_registered: bool,
    paired: dict[str, Any] | None = None,
    n_matched: int = 0,
    n_dropped: int = 0,
    mean_delta: float | None = None,
    delta_ci_low: float | None = None,
    delta_ci_high: float | None = None,
    low_sample: bool = True,
) -> LiveConfirmation:
    total = n_matched + n_dropped
    return LiveConfirmation(
        domain=domain,
        challenger_id=challenger_id,
        challenger_version=challenger_version,
        incumbent_id=incumbent_id,
        incumbent_version=incumbent_version,
        metric_kind=metric_kind,
        verdict=verdict,
        stage="insufficient",
        passed=False,
        pre_registered=pre_registered,
        n_matched=n_matched,
        n_dropped_universe_mismatch=n_dropped,
        mismatch_frac=(n_dropped / total) if total > 0 else 0.0,
        mean_delta=mean_delta,
        delta_ci_low=delta_ci_low,
        delta_ci_high=delta_ci_high,
        low_sample=low_sample,
        min_n=config.min_n,
        superiority_n=config.superiority_n,
        reason=reason,
        paired=paired or {},
    )


def _no_live_gate_reason(domain: str) -> str:
    return (
        f"INSUFFICIENT: domain {domain!r} has no live gate — no live-settled paired "
        f"comparison exists to confirm a promotion (live-gated domains: "
        f"{', '.join(sorted(LIVE_GATE_DOMAINS))})"
    )


def deferred_domain_confirmation(
    *,
    domain: str,
    challenger_id: str,
    challenger_version: int,
    config: LiveGateConfig | None = None,
) -> LiveConfirmation:
    """The Layer-1 verdict for a domain outside :data:`LIVE_GATE_DOMAINS`.

    ``DEFERRED_DOMAIN`` — insufficient, never a pass. Built without a database:
    a domain with no live gate has nothing to read, so the verdict cannot fail
    to compute and cannot degrade to ``None``. Callers that previously skipped
    the live gate for such a domain (returning ``None``, which
    :func:`live_gate_outcome` treats as a no-op) use this instead, so that under
    ``mandatory`` the absence of a live gate HOLDS rather than letting the
    canary promote alone (operator decision 2026-09-24, option A).
    """
    d = (domain or "").lower()
    return _insufficient(
        domain=d,
        challenger_id=challenger_id,
        challenger_version=challenger_version,
        incumbent_id=None,
        incumbent_version=None,
        metric_kind=metric_kind_for_domain(d),
        config=config or LiveGateConfig(),
        verdict=DEFERRED_DOMAIN,
        reason=_no_live_gate_reason(d),
        pre_registered=False,
    )


def decide_live_confirmation(
    pc: PairedComparison,
    config: LiveGateConfig,
    *,
    pre_registered: bool = True,
) -> LiveConfirmation:
    """Apply the graduated non-inferiority→superiority rule to a paired comparison.

    Pure (no DB). The single source of truth for the Layer-1 verdict — exercised
    directly by the unit tests and by :func:`live_confirmation` on real reads.
    """
    n = pc.n_matched
    n_dropped = pc.n_dropped_universe_mismatch
    total = n + n_dropped
    mismatch_frac = (n_dropped / total) if total > 0 else 0.0
    common = {
        "domain": pc.domain,
        "challenger_id": pc.challenger_id,
        "challenger_version": pc.challenger_version,
        "incumbent_id": pc.incumbent_id,
        "incumbent_version": pc.incumbent_version,
        "metric_kind": pc.metric_kind,
        "config": config,
    }

    # 1. INSUFFICIENT — too little live evidence (count floor, small-sample flag, or
    #    a degenerate/absent delta CI). Never a pass.
    if not pc.sufficient or pc.low_sample or n < config.min_n:
        return _insufficient(
            **common,  # type: ignore[arg-type]
            verdict=INSUFFICIENT,
            reason=(
                f"INSUFFICIENT live evidence: n_matched={n} (min_n={config.min_n}), "
                f"low_sample={pc.low_sample}, sufficient={pc.sufficient}"
            ),
            pre_registered=pre_registered,
            paired=pc.to_dict(),
            n_matched=n,
            n_dropped=n_dropped,
            mean_delta=pc.mean_delta,
            delta_ci_low=pc.delta_ci_low,
            delta_ci_high=pc.delta_ci_high,
            low_sample=pc.low_sample,
        )

    # 2. FAIL — too many non-comparable rebalances: the comparison can't be trusted.
    if mismatch_frac > config.max_mismatch_frac:
        return LiveConfirmation(
            domain=pc.domain,
            challenger_id=pc.challenger_id,
            challenger_version=pc.challenger_version,
            incumbent_id=pc.incumbent_id,
            incumbent_version=pc.incumbent_version,
            metric_kind=pc.metric_kind,
            verdict=FAIL_UNIVERSE_MISMATCH,
            stage="mismatch",
            passed=False,
            pre_registered=pre_registered,
            n_matched=n,
            n_dropped_universe_mismatch=n_dropped,
            mismatch_frac=mismatch_frac,
            mean_delta=pc.mean_delta,
            delta_ci_low=pc.delta_ci_low,
            delta_ci_high=pc.delta_ci_high,
            low_sample=pc.low_sample,
            min_n=config.min_n,
            superiority_n=config.superiority_n,
            reason=(
                f"FAIL: {n_dropped}/{total} ({mismatch_frac:.0%}) rebalances "
                f"non-comparable (universe mismatch) > max {config.max_mismatch_frac:.0%}"
            ),
            paired=pc.to_dict(),
        )

    ci_low = pc.delta_ci_low
    if ci_low is None or pc.mean_delta is None:
        # Cleared the count floor but the CI is undefined (degenerate resample) —
        # treat as INSUFFICIENT, never a pass.
        return _insufficient(
            **common,  # type: ignore[arg-type]
            verdict=INSUFFICIENT,
            reason=f"INSUFFICIENT: delta CI undefined at n_matched={n}",
            pre_registered=pre_registered,
            paired=pc.to_dict(),
            n_matched=n,
            n_dropped=n_dropped,
            mean_delta=pc.mean_delta,
            delta_ci_low=pc.delta_ci_low,
            delta_ci_high=pc.delta_ci_high,
            low_sample=pc.low_sample,
        )

    # 3. Graduated bar: superiority once mature, non-inferiority while early.
    if n >= config.superiority_n:
        passed = ci_low > config.margin
        verdict = PASS_SUPERIORITY if passed else FAIL_SUPERIORITY
        stage = "superiority"
        if passed:
            reason = (
                f"PASS (superiority): delta_ci_low={ci_low:+.4f} > margin "
                f"{config.margin:+.4f} over n={n} live rebalances"
            )
        else:
            reason = (
                f"FAIL (superiority): delta_ci_low={ci_low:+.4f} <= margin "
                f"{config.margin:+.4f} (n={n} >= superiority_n={config.superiority_n})"
            )
    else:
        passed = ci_low > -config.epsilon_degradation
        verdict = PASS_NON_INFERIORITY if passed else FAIL_DEGRADATION
        stage = "non_inferiority"
        if passed:
            reason = (
                f"PASS (non-inferiority): delta_ci_low={ci_low:+.4f} > "
                f"-epsilon {-config.epsilon_degradation:+.4f} over n={n} live "
                f"rebalances (superiority bar applies at n>={config.superiority_n})"
            )
        else:
            reason = (
                f"FAIL (non-inferiority): delta_ci_low={ci_low:+.4f} <= "
                f"-epsilon {-config.epsilon_degradation:+.4f}; challenger meaningfully degrades"
            )

    return LiveConfirmation(
        domain=pc.domain,
        challenger_id=pc.challenger_id,
        challenger_version=pc.challenger_version,
        incumbent_id=pc.incumbent_id,
        incumbent_version=pc.incumbent_version,
        metric_kind=pc.metric_kind,
        verdict=verdict,
        stage=stage,
        passed=passed,
        pre_registered=pre_registered,
        n_matched=n,
        n_dropped_universe_mismatch=n_dropped,
        mismatch_frac=mismatch_frac,
        mean_delta=pc.mean_delta,
        delta_ci_low=ci_low,
        delta_ci_high=pc.delta_ci_high,
        low_sample=pc.low_sample,
        min_n=config.min_n,
        superiority_n=config.superiority_n,
        reason=reason,
        paired=pc.to_dict(),
    )


# ── The DB entry point: pre-reg → paired_comparison → graduated rule ────────


def _live_settled_window(
    db: _DbLike, *, challenger_id: str, challenger_version: int, metric_kind: str
) -> tuple[datetime, datetime] | None:
    """The ``[earliest, latest]`` window_anchor the challenger was scored on (equities).

    The span of the challenger's ``model_performance_series`` rows — the period the
    live-settled evidence covers, used to check data-quality-halt overlap. Returns
    None when the challenger has no scored windows (nothing to taint). Fail-open
    (None) on any query error. Uses the challenger's full scored span (a superset of
    the matched rebalances) — deliberately conservative for a safety veto.
    """
    try:
        rows = db.fetch_all_dicts(
            "SELECT MIN(window_anchor) AS lo, MAX(window_anchor) AS hi "
            "FROM model_performance_series "
            "WHERE model_id = %s AND model_version = %s AND domain = 'equities' "
            "AND metric_kind = %s AND window_anchor IS NOT NULL",
            (challenger_id, int(challenger_version), metric_kind),
        )
    except Exception:  # noqa: BLE001 — a degraded read must not break the gate
        logger.warning("_live_settled_window: query failed (fail-open)", exc_info=True)
        return None
    if not rows:
        return None
    lo, hi = rows[0].get("lo"), rows[0].get("hi")
    if not isinstance(lo, datetime) or not isinstance(hi, datetime):
        return None
    return lo, hi


def _parse_registered_at(value: str | datetime | None) -> datetime | None:
    """Parse a pre-registration's ``registered_at`` into a UTC-aware datetime.

    Fail-closed: ``None``/unparseable input returns ``None`` so the caller can
    refuse to confirm rather than silently widening (or fabricating) the
    out-of-sample window. Naive values are assumed UTC (matches
    :func:`sibyl.monitoring.scoreboard_pairs._parse_row_ts`'s convention).

    Robust to a ``datetime`` input (returned tz-normalized to UTC) and to a
    trailing ``"Z"`` UTC designator — defense-in-depth: the real read always
    ``str()``s ``registered_at``, so datetime-input can't happen today, but a
    capital gate should not depend on that upstream invariant.
    """
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return ts


def live_confirmation(
    db: _DbLike,
    *,
    domain: str,
    challenger_id: str,
    challenger_version: int,
    config: LiveGateConfig | None = None,
    outcomes_path: str | None = None,
    now: datetime | None = None,
) -> LiveConfirmation:
    """Layer-1 live-settled confirmation for a shadow→live recommendation.

    ``now`` is the evaluation instant for weather (default: the wall clock): the latest
    daily look the gate may take is at or before it, and weather decides at LOOK-1 only
    (:mod:`sibyl.research.weather_live_gate`). Injectable so a test can put the
    evaluation where its evidence is; no other domain reads it.

    Reads the challenger's FROZEN pre-registration (incumbent + metric + thresholds),
    runs the paired challenger-vs-incumbent comparison over identical live-settled
    units, and applies the graduated decision rule. Never resolves the incumbent from
    the current registry — the frozen pre-registered incumbent is the baseline.

    Crypto confirms on the Phase-1 shadow forecaster's ledger
    (:func:`~sibyl.monitoring.scoreboard_pairs.crypto_paired_comparison_ledger`),
    version-keyed and OUT-OF-SAMPLE: the trial's ``registered_at`` (parsed here via
    :func:`_parse_registered_at`) is threaded through as ``since``, so only ledger
    rows forecast AND settled after the frozen registration participate -- this
    stage never re-scores the pre-flip evidence the entry gate already passed.
    Two crypto-only guards run before ``decide_live_confirmation`` ever sees a
    result: a FROZEN-METRIC guard (a pre-registration frozen with the old
    entry-gate Brier metric is permanently unconfirmable via the ledger; never
    re-frozen to match) and a NONE guard (the matcher returns ``None`` on an
    empty window -- a missing comparison, not a fabricated one -- which maps to
    INSUFFICIENT, non-terminal, re-evaluated next sweep). Equities is unaffected:
    it still reads :func:`~sibyl.monitoring.scoreboard_pairs.paired_comparison`.

    ``outcomes_path`` is a vestigial equities-path passthrough (crypto no longer
    reads the validator-outcomes JSONL through this entry point); the equities
    read is DB-only and ignores it too, so in practice this kwarg is currently
    inert and kept only for call-site/test signature compatibility.

    Returns INSUFFICIENT (never a pass) when: there is no pre-registration, the domain's
    paired read is deferred (not in ``LIVE_GATE_DOMAINS``), the crypto pre-registration's
    metric is frozen off the ledger metric, the ledger matcher finds no paired OOS rows,
    or the live sample is too thin.
    """
    base = config or LiveGateConfig()
    d = (domain or "").lower()
    metric_kind = metric_kind_for_domain(d)

    prereg = read_pre_registration(
        db, domain=d, model_id=challenger_id, model_version=challenger_version
    )
    if prereg is None:
        logger.info(
            "live-gate INSUFFICIENT: challenger=%s v%s domain=%s has no pre-registration "
            "(an unregistered trial cannot be confirmed)",
            challenger_id,
            challenger_version,
            d,
        )
        return _insufficient(
            domain=d,
            challenger_id=challenger_id,
            challenger_version=challenger_version,
            incumbent_id=None,
            incumbent_version=None,
            metric_kind=metric_kind,
            config=base,
            verdict=NO_PRE_REGISTRATION,
            reason=(
                f"INSUFFICIENT: no pre-registration for challenger {challenger_id} "
                f"v{challenger_version} ({d}); cannot confirm an unregistered trial"
            ),
            pre_registered=False,
        )

    gate_cfg = prereg.gate_config(base)

    # OOS window (crypto): stage 2 must confirm on evidence that POST-DATES the
    # trial registration — otherwise it just re-scores the same pre-flip rows the
    # stage-1 entry gate already passed (a rubber stamp, not a confirmation). The
    # trial's frozen ``registered_at`` is threaded into the crypto matcher, which
    # requires BOTH decided_at AND settled_at >= registered_at (post-promotion
    # predictions, not just post-promotion settles). ``min_n`` applies to the count
    # AFTER this filter (decide_live_confirmation checks n_matched < min_n).
    # ``registered_at`` is NOT NULL DEFAULT now() in migration 044, so a missing
    # value means a broken read — fail closed rather than confirm in-sample.
    if d == "crypto" and not prereg.registered_at:
        return _insufficient(
            domain=d,
            challenger_id=challenger_id,
            challenger_version=challenger_version,
            incumbent_id=prereg.incumbent_id,
            incumbent_version=prereg.incumbent_version,
            metric_kind=prereg.metric_kind,
            config=gate_cfg,
            verdict=INSUFFICIENT,
            reason=(
                f"INSUFFICIENT: pre-registration for {challenger_id} v{challenger_version} "
                "has no registered_at timestamp; cannot establish the out-of-sample window"
            ),
            pre_registered=True,
        )

    if d not in LIVE_GATE_DOMAINS:
        # Paired read deferred for this domain (per-prediction ledger matcher TODO).
        return _insufficient(
            domain=d,
            challenger_id=challenger_id,
            challenger_version=challenger_version,
            incumbent_id=prereg.incumbent_id,
            incumbent_version=prereg.incumbent_version,
            metric_kind=prereg.metric_kind,
            config=gate_cfg,
            verdict=DEFERRED_DOMAIN,
            reason=_no_live_gate_reason(d),
            pre_registered=True,
        )

    # Weather's scored window is explicit ([registered_at, as_of)); every other domain's
    # comes from its live-settled series below.
    weather_window: tuple[datetime, datetime] | None = None
    if d == "crypto":
        # FROZEN-METRIC GUARD (before calling the matcher): a pre-registration is
        # immutable, so a trial frozen with the entry-gate's Brier metric (pre-Task-2
        # in-flight trials) can never be confirmed via the ledger source, which only
        # speaks event-level RPS. Never re-freeze the trial to match -- the operator
        # re-registers a fresh trial or cancels the stale one.
        if prereg.metric_kind != CRYPTO_LEDGER_METRIC_KIND:
            return _insufficient(
                domain=d,
                challenger_id=challenger_id,
                challenger_version=challenger_version,
                incumbent_id=prereg.incumbent_id,
                incumbent_version=prereg.incumbent_version,
                metric_kind=prereg.metric_kind,
                config=gate_cfg,
                verdict=INSUFFICIENT,
                reason=(
                    "INSUFFICIENT: crypto pre-registration frozen with "
                    f"metric_kind={prereg.metric_kind!r} != {CRYPTO_LEDGER_METRIC_KIND!r} "
                    "-- unconfirmable via the ledger source; re-register or cancel "
                    "this stale trial"
                ),
                pre_registered=True,
            )

        since_dt = _parse_registered_at(prereg.registered_at)
        if since_dt is None:
            return _insufficient(
                domain=d,
                challenger_id=challenger_id,
                challenger_version=challenger_version,
                incumbent_id=prereg.incumbent_id,
                incumbent_version=prereg.incumbent_version,
                metric_kind=prereg.metric_kind,
                config=gate_cfg,
                verdict=INSUFFICIENT,
                reason=(
                    f"INSUFFICIENT: registered_at={prereg.registered_at!r} is "
                    "unparseable; cannot establish the out-of-sample window"
                ),
                pre_registered=True,
            )

        # STALE-REGISTRATION / WINDOW-CEILING GUARD (fail-closed): the matcher's
        # subquery floors on max(cutoff, since) where cutoff = now - window_days.
        # For a trial registered OLDER than that ceiling, cutoff silently tightens
        # PAST `since`, dropping valid post-registration evidence — a confirmation
        # scored on a truncated window. Real trials are recent so this never bites,
        # but make it explicit rather than an implicit, silent narrowing: refuse
        # and ask the operator to re-register.
        if since_dt < datetime.now(UTC) - timedelta(days=_CRYPTO_LEDGER_WINDOW_DAYS):
            return _insufficient(
                domain=d,
                challenger_id=challenger_id,
                challenger_version=challenger_version,
                incumbent_id=prereg.incumbent_id,
                incumbent_version=prereg.incumbent_version,
                metric_kind=prereg.metric_kind,
                config=gate_cfg,
                verdict=INSUFFICIENT,
                reason=(
                    f"INSUFFICIENT: registration ({since_dt}) is older than the "
                    f"{_CRYPTO_LEDGER_WINDOW_DAYS}d ledger window ceiling; re-register"
                ),
                pre_registered=True,
            )

        pc = crypto_paired_comparison_ledger(
            db,
            challenger=(challenger_id, challenger_version),
            incumbent=(prereg.incumbent_id, prereg.incumbent_version),
            window_days=_CRYPTO_LEDGER_WINDOW_DAYS,
            since=since_dt,
            min_n=gate_cfg.min_n,
            config=gate_cfg.paired_config(),
        )
        if pc is None:
            # NONE-GUARD (after the call, before decide): a missing comparison, not
            # a fabricated one -- non-terminal, re-evaluated next sweep as ledger
            # rows accrue. decide_live_confirmation is never touched (stays pure).
            logger.warning(
                "crypto live-gate: ledger matcher returned None -- INSUFFICIENT (no "
                "paired OOS rows). challenger=%s v%s incumbent=%s v%s since=%s "
                "window_days=%d",
                challenger_id,
                challenger_version,
                prereg.incumbent_id,
                prereg.incumbent_version,
                since_dt,
                _CRYPTO_LEDGER_WINDOW_DAYS,
            )
            return _insufficient(
                domain=d,
                challenger_id=challenger_id,
                challenger_version=challenger_version,
                incumbent_id=prereg.incumbent_id,
                incumbent_version=prereg.incumbent_version,
                metric_kind=prereg.metric_kind,
                config=gate_cfg,
                verdict=INSUFFICIENT,
                reason="INSUFFICIENT: no paired ledger rows in the OOS window",
                pre_registered=True,
            )
    elif d in BINARY_LEDGER_DOMAINS:
        # Binary ledger branch (WS1 PR-3) — mirrors the crypto branch's guard
        # ladder: frozen-metric, unparseable-registration, matcher-None, all
        # fail-closed to INSUFFICIENT (non-terminal, re-evaluated next sweep).
        if prereg.metric_kind != BINARY_LEDGER_METRIC_KIND:
            return _insufficient(
                domain=d,
                challenger_id=challenger_id,
                challenger_version=challenger_version,
                incumbent_id=prereg.incumbent_id,
                incumbent_version=prereg.incumbent_version,
                metric_kind=prereg.metric_kind,
                config=gate_cfg,
                verdict=INSUFFICIENT,
                reason=(
                    f"INSUFFICIENT: {d} pre-registration frozen with "
                    f"metric_kind={prereg.metric_kind!r} != {BINARY_LEDGER_METRIC_KIND!r} "
                    "-- unconfirmable via the binary ledger source; re-register or "
                    "cancel this stale trial"
                ),
                pre_registered=True,
            )
        since_dt = _parse_registered_at(prereg.registered_at)
        if since_dt is None:
            return _insufficient(
                domain=d,
                challenger_id=challenger_id,
                challenger_version=challenger_version,
                incumbent_id=prereg.incumbent_id,
                incumbent_version=prereg.incumbent_version,
                metric_kind=prereg.metric_kind,
                config=gate_cfg,
                verdict=INSUFFICIENT,
                reason=(
                    f"INSUFFICIENT: registered_at={prereg.registered_at!r} is "
                    "unparseable; cannot establish the out-of-sample window"
                ),
                pre_registered=True,
            )
        # STALE-REGISTRATION guard (panel: no unbounded evidence windows — a
        # trial accruing indefinitely lets old regime-shifted data carry a
        # marginal challenger over the line). Mirrors the crypto ceiling.
        if since_dt < datetime.now(UTC) - timedelta(days=_BINARY_REGISTRATION_MAX_AGE_DAYS):
            return _insufficient(
                domain=d,
                challenger_id=challenger_id,
                challenger_version=challenger_version,
                incumbent_id=prereg.incumbent_id,
                incumbent_version=prereg.incumbent_version,
                metric_kind=prereg.metric_kind,
                config=gate_cfg,
                verdict=INSUFFICIENT,
                reason=(
                    f"INSUFFICIENT: registration ({since_dt}) is older than the "
                    f"{_BINARY_REGISTRATION_MAX_AGE_DAYS}d ceiling; re-register"
                ),
                pre_registered=True,
            )
        pc = binary_paired_comparison_ledger(
            db,
            domain=d,
            challenger=(challenger_id, challenger_version),
            incumbent=(prereg.incumbent_id, prereg.incumbent_version),
            since=since_dt,
            min_n=gate_cfg.min_n,
            config=gate_cfg.paired_config(),
        )
        if pc is None:
            logger.warning(
                "%s live-gate: binary ledger matcher returned None -- INSUFFICIENT "
                "(no paired OOS rows). challenger=%s v%s incumbent=%s v%s since=%s",
                d,
                challenger_id,
                challenger_version,
                prereg.incumbent_id,
                prereg.incumbent_version,
                since_dt,
            )
            return _insufficient(
                domain=d,
                challenger_id=challenger_id,
                challenger_version=challenger_version,
                incumbent_id=prereg.incumbent_id,
                incumbent_version=prereg.incumbent_version,
                metric_kind=prereg.metric_kind,
                config=gate_cfg,
                verdict=INSUFFICIENT,
                reason="INSUFFICIENT: no paired ledger rows in the OOS window",
                pre_registered=True,
            )
    elif d == "weather":
        # Weather branch (RSI S2'): the same guard ladder as crypto and binary.
        # Frozen metric first: a trial frozen on another quantity is unconfirmable here.
        if prereg.metric_kind != WEATHER_LIVE_METRIC_KIND:
            return _insufficient(
                domain=d,
                challenger_id=challenger_id,
                challenger_version=challenger_version,
                incumbent_id=prereg.incumbent_id,
                incumbent_version=prereg.incumbent_version,
                metric_kind=prereg.metric_kind,
                config=gate_cfg,
                verdict=INSUFFICIENT,
                reason=(
                    "INSUFFICIENT: weather pre-registration frozen with "
                    f"metric_kind={prereg.metric_kind!r} != {WEATHER_LIVE_METRIC_KIND!r} "
                    "-- unconfirmable via the weather live read; re-register or cancel "
                    "this stale trial"
                ),
                pre_registered=True,
            )
        # One look decides, so the frozen bar must ask for superiority AT that look: with
        # min_n < superiority_n, look-1 would be judged on non-inferiority and a tie
        # could be a final PASS. Refused, never decided.
        if gate_cfg.superiority_n != gate_cfg.min_n:
            return _insufficient(
                domain=d,
                challenger_id=challenger_id,
                challenger_version=challenger_version,
                incumbent_id=prereg.incumbent_id,
                incumbent_version=prereg.incumbent_version,
                metric_kind=prereg.metric_kind,
                config=gate_cfg,
                verdict=INSUFFICIENT,
                reason=(
                    "INSUFFICIENT: a single-look weather trial must be frozen with "
                    f"superiority_n == min_n; this one has superiority_n={gate_cfg.superiority_n} "
                    f"and min_n={gate_cfg.min_n}, so look-1 would not ask for superiority; "
                    "re-register or cancel this trial"
                ),
                pre_registered=True,
            )
        since_dt = _parse_registered_at(prereg.registered_at)
        if since_dt is None:
            return _insufficient(
                domain=d,
                challenger_id=challenger_id,
                challenger_version=challenger_version,
                incumbent_id=prereg.incumbent_id,
                incumbent_version=prereg.incumbent_version,
                metric_kind=prereg.metric_kind,
                config=gate_cfg,
                verdict=INSUFFICIENT,
                reason=(
                    f"INSUFFICIENT: registered_at={prereg.registered_at!r} is "
                    "unparseable; cannot establish the post-flip window"
                ),
                pre_registered=True,
            )
        from sibyl.research.weather_live_gate import weather_live_comparison

        weather_as_of = now if now is not None else datetime.now(UTC)
        try:
            measured = weather_live_comparison(
                db,
                challenger_id=challenger_id,
                challenger_version=challenger_version,
                incumbent_id=prereg.incumbent_id,
                incumbent_version=prereg.incumbent_version,
                registered_at=since_dt,
                as_of=weather_as_of,
                min_n=gate_cfg.min_n,
            )
        except Exception as exc:  # noqa: BLE001 — a crashed read is no evidence
            measured = f"FAIL-CLOSED weather live read raised: {type(exc).__name__}: {exc}"
        if isinstance(measured, str):
            logger.warning(
                "weather live-gate: INSUFFICIENT for %s v%s (incumbent %s v%s, since %s): %s",
                challenger_id,
                challenger_version,
                prereg.incumbent_id,
                prereg.incumbent_version,
                since_dt,
                measured,
            )
            return _insufficient(
                domain=d,
                challenger_id=challenger_id,
                challenger_version=challenger_version,
                incumbent_id=prereg.incumbent_id,
                incumbent_version=prereg.incumbent_version,
                metric_kind=prereg.metric_kind,
                config=gate_cfg,
                verdict=INSUFFICIENT,
                reason=f"INSUFFICIENT: {measured}",
                pre_registered=True,
            )
        pc = measured
        # The halt check covers the window the verdict was DECIDED on, as the gate
        # recorded it (look-1's, or the latest daily look before look-1), not
        # [flip, now): a halt after look-1 cannot taint a decision taken before it.
        weather_window = (since_dt, datetime.fromisoformat(pc.verdict_inputs["window"][1]))
    else:
        try:
            pc = paired_comparison(
                db,
                domain=d,
                challenger_id=challenger_id,
                challenger_version=challenger_version,
                incumbent_id=prereg.incumbent_id,
                incumbent_version=prereg.incumbent_version,
                min_n=gate_cfg.min_n,
                config=gate_cfg.paired_config(),
                outcomes_path=outcomes_path,
                since=None,
            )
        except NotImplementedError:
            return _insufficient(
                domain=d,
                challenger_id=challenger_id,
                challenger_version=challenger_version,
                incumbent_id=prereg.incumbent_id,
                incumbent_version=prereg.incumbent_version,
                metric_kind=prereg.metric_kind,
                config=gate_cfg,
                verdict=DEFERRED_DOMAIN,
                reason=f"INSUFFICIENT: paired live comparison for domain {d!r} is deferred",
                pre_registered=True,
            )
        if pc is None:
            # SYMMETRIC None-guard (mirrors the crypto branch): paired_comparison
            # never returns None today, but a capital gate must not rely on an
            # implicit invariant — a None must fail-closed to INSUFFICIENT, never
            # AttributeError inside decide_live_confirmation (which reads
            # pc.n_matched on its first line).
            logger.warning(
                "equities live-gate: paired_comparison returned None -- INSUFFICIENT "
                "(no paired rows). challenger=%s v%s incumbent=%s v%s",
                challenger_id,
                challenger_version,
                prereg.incumbent_id,
                prereg.incumbent_version,
            )
            return _insufficient(
                domain=d,
                challenger_id=challenger_id,
                challenger_version=challenger_version,
                incumbent_id=prereg.incumbent_id,
                incumbent_version=prereg.incumbent_version,
                metric_kind=prereg.metric_kind,
                config=gate_cfg,
                verdict=INSUFFICIENT,
                reason="INSUFFICIENT: no paired rows in the OOS window",
                pre_registered=True,
            )

    # DATA-QUALITY-HALT TAINT: the live-settled leg only means something if the
    # window it scored on was TRUSTWORTHY. If a data-quality halt was active during
    # that window, the model was measured on known-degraded data — a self-consistent
    # backtest can then pass a gate it shouldn't (the poisoning vector the panel
    # flagged). Refuse to confirm on tainted evidence (never a pass), regardless of
    # what the delta says. Forward-only (only halts recorded after this shipped are
    # visible) + fail-open (no halt history ⇒ trust the window).
    # Weather has no live-settled series (its θ is scored on the cohort's cells), so
    # its window is the one it measured; without this the check would silently find
    # no window and skip.
    window = (
        weather_window
        if weather_window is not None
        else _live_settled_window(
            db,
            challenger_id=challenger_id,
            challenger_version=challenger_version,
            metric_kind=metric_kind_for_domain(d),
        )
    )
    halted = False
    if window is not None:
        try:
            halted = was_halted_during(
                db,
                domain=d,
                start=window[0],
                end=window[1],
                env=_LIVE_MEASUREMENT_ENV,
                strict=d in SINGLE_LOOK_DOMAINS,
            )
        except HaltHistoryUnreadable as exc:
            # A single-look decision is FINAL, so "could not read the halt history" must
            # not read as "no halt". INSUFFICIENT with the read fault, and NO comparison
            # attached: the canary sees no look-1 (nothing archived, no action), and the
            # next run reads the history again.
            logger.warning(
                "live-gate INSUFFICIENT (halt history unreadable): challenger=%s v%s "
                "domain=%s window %s..%s: %s",
                challenger_id,
                challenger_version,
                d,
                window[0],
                window[1],
                exc,
            )
            return _insufficient(
                domain=d,
                challenger_id=challenger_id,
                challenger_version=challenger_version,
                incumbent_id=prereg.incumbent_id,
                incumbent_version=prereg.incumbent_version,
                metric_kind=prereg.metric_kind,
                config=gate_cfg,
                verdict=INSUFFICIENT,
                reason=f"INSUFFICIENT: FAIL-CLOSED halt history unreadable: {exc}",
                pre_registered=True,
                n_matched=pc.n_matched,
            )
    if halted and window is not None:  # `halted` implies a window; the check narrows it
        logger.warning(
            "live-gate INSUFFICIENT (data-quality halt): challenger=%s v%s domain=%s "
            "live-settled window %s..%s overlaps a data-quality halt — evidence untrusted",
            challenger_id,
            challenger_version,
            d,
            window[0],
            window[1],
        )
        return _insufficient(
            domain=d,
            challenger_id=challenger_id,
            challenger_version=challenger_version,
            incumbent_id=prereg.incumbent_id,
            incumbent_version=prereg.incumbent_version,
            metric_kind=prereg.metric_kind,
            config=gate_cfg,
            verdict=INSUFFICIENT_DATA_QUALITY_HALT,
            reason=(
                f"INSUFFICIENT: live-settled window {window[0]:%Y-%m-%d}..{window[1]:%Y-%m-%d} "
                f"overlaps a data-quality halt ({d}); live evidence is untrusted"
            ),
            pre_registered=True,
            n_matched=pc.n_matched,
            # The comparison rides along (audit), so a single-look domain's canary can
            # tell a halt inside LOOK-1's window (a final non-decision, archived) from
            # one before look-1 is reached.
            paired=pc.to_dict(),
        )

    lc = decide_live_confirmation(pc, gate_cfg, pre_registered=True)
    logger.info(
        "live-gate verdict: challenger=%s v%s vs frozen incumbent=%s v%s domain=%s "
        "verdict=%s passed=%s n_matched=%d reason=%s",
        challenger_id,
        challenger_version,
        prereg.incumbent_id,
        prereg.incumbent_version,
        d,
        lc.verdict,
        lc.passed,
        lc.n_matched,
        lc.reason,
    )
    return lc


# ── The AND-gate combinator (one source of truth for advisory vs mandatory) ─


def live_gate_outcome(
    base_promote: bool,
    lc: LiveConfirmation | None,
    mode: str,
) -> tuple[bool, str]:
    """Combine a Layer-0 promote decision with the Layer-1 verdict.

    Returns ``(promote, annotation)``:

    * ``advisory`` (default) — NEVER changes ``base_promote``; the annotation records
      the (non-binding) verdict so it can be logged + surfaced while thresholds
      calibrate on real shadow data.
    * ``mandatory`` — a hard AND: a Layer-0 promotion is BLOCKED unless Layer 1 passed.
      It can only ever turn a True into a False (it can never cause a promotion).

    ``lc is None`` leaves ``base_promote`` untouched with no annotation. It means
    the verdict could not be computed (e.g. a JSON registry, a DB error) — a
    domain with NO live gate is not ``None`` but :func:`deferred_domain_confirmation`
    (not passed). A caller running ``mandatory`` must therefore fail closed on
    ``None`` itself (``retrain_loop.canary_check`` does).
    """
    if lc is None:
        return base_promote, ""
    if mode == "mandatory":
        if base_promote and not lc.passed:
            return False, f"LIVE-GATE BLOCK (mandatory): {lc.reason}"
        if base_promote:
            return True, f"live-gate PASS (mandatory): {lc.reason}"
        return base_promote, f"live-gate moot (Layer 0 rejected): {lc.reason}"
    return base_promote, f"live-gate (advisory, non-binding): {lc.reason}"


__all__ = [
    "DEFERRED_DOMAIN",
    "FAIL_DEGRADATION",
    "FAIL_SUPERIORITY",
    "FAIL_UNIVERSE_MISMATCH",
    "INSUFFICIENT",
    "INSUFFICIENT_DATA_QUALITY_HALT",
    "LIVE_GATE_DOMAINS",
    "NO_PRE_REGISTRATION",
    "PASS_NON_INFERIORITY",
    "PASS_SUPERIORITY",
    "LiveConfirmation",
    "LiveGateConfig",
    "PreRegistration",
    "decide_live_confirmation",
    "deferred_domain_confirmation",
    "live_confirmation",
    "live_gate_outcome",
    "metric_kind_for_domain",
    "pre_register_trial",
    "read_pre_registration",
]
