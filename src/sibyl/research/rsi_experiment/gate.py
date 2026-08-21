"""The 11-leg information-confirmation gate — A4 final form, ported verbatim
from the MEASURED implementation (`scripts/rsi_c3_freeze_gate.py`, C3/C3b).

PASS ⇔ min over ELEVEN legs of LB(I(blend(P_leg, Q)) − L(P_leg)) > 0
  legs = nine frozen temperatures {0.7..1.5}
       + the global outcome-free projection τ*(Q)
       + the per-day outcome-free projection composite τ*_d(Q)

Measured properties this port must preserve (C3b, 2026-08-08): v18 MIN
+0.00089; every pure recalibration (grid, mid-grid, cross-fitted envelope)
dies at exactly 0 on its own projection leg; null rates 1/100, 0/100, 1/100.
Conventions pinned by the pre-reg: B = 2,000; ONE shared resample stream
scored against every leg; the decision is the MIN OF PER-LEG LBs, never the
LB of the per-resample min; LB = sorted[int(0.05·B)]; symmetric clipping;
strict inequality; λ* re-searched inside every resample, ties to λ = 1.
"""

from __future__ import annotations

import math
import random
from collections import defaultdict
from dataclasses import dataclass
from enum import StrEnum

import numpy as np
from scipy.optimize import minimize_scalar

from sibyl.research.rsi_experiment.state import ExperimentConfig

_LN2 = math.log(2.0)
_CLIP = 1e-6
_LAMBDA_GRID = np.linspace(0.0, 1.0, 101)


class VerdictClass(StrEnum):
    """The ONLY payload the adaptive arm may ever receive (~2 bits/slot)."""

    PASS = "pass"
    FAIL = "fail"
    INELIGIBLE = "ineligible"


@dataclass(frozen=True)
class EventBatch:
    """The paired evaluation window: incumbent ladders + realized cells.

    ``ladders``: renormalized incumbent PMF per event (list of 1-D arrays,
    ragged). ``realized``: index of the settled bracket per event. ``days``:
    settle-day label per event — the bootstrap's cluster unit.
    """

    ladders: list[np.ndarray]
    realized: list[int]
    days: list[object]

    @property
    def n(self) -> int:
        return len(self.ladders)

    def day_blocks(self) -> list[np.ndarray]:
        by_day: dict[object, list[int]] = defaultdict(list)
        for i, d in enumerate(self.days):
            by_day[d].append(i)
        return [np.array(v) for v in by_day.values()]


@dataclass(frozen=True)
class GateVerdict:
    """Full verdict for the RECORD. Feedback to A is ``verdict_class`` ONLY."""

    verdict_class: VerdictClass
    min_leg_lb: float | None
    legs: dict[str, float] | None
    tau_star: float | None
    reason: str = ""

    @property
    def passed(self) -> bool:
        return self.verdict_class is VerdictClass.PASS


@dataclass(frozen=True)
class ScoreVerdict:
    """A7 measurement-lane score record (§2.1 of the A7 amendment).

    ``score_s_bits`` = min over the same eleven legs of the mean signed
    log-score delta in bits/event on realized cells — continuous, signed,
    no bootstrap, no floor. PASS exists only at the measurement layer
    (S vs the sealed bar) and never appears here. On a proximity-ring
    trip the score fields are None: a hugging proposal is an ITT
    non-pass, not a data point.
    """

    status: object  # SlotStatus (kept untyped to avoid a state import cycle)
    score_s_bits: float | None
    leg_d_bits: dict[str, float] | None
    distance_nats: float
    tau_star: float | None


def _recal_ladder(inc: np.ndarray, tau: float) -> np.ndarray:
    w = inc ** (1.0 / tau)
    total = w.sum()
    return w / total if total > 0 else inc


def _realized_cell(ladder: np.ndarray, ridx: int) -> float:
    return float(np.clip(ladder[ridx], _CLIP, 1.0 - _CLIP))


def _i_stat(p: np.ndarray, q: np.ndarray) -> float:
    """Convex-blend incremental information on realized cells, bits/event.
    λ searched 1 → 0, ties to λ = 1 (pure baseline); per-call max(0, ·)."""
    blends = np.log(np.outer(_LAMBDA_GRID, p) + np.outer(1.0 - _LAMBDA_GRID, q)).mean(axis=1)
    base = blends[-1]
    best = base
    for v in blends[::-1]:
        if v > best + 1e-12:
            best = v
    return float(max(0.0, (best - base) / _LN2))


class FrozenGate:
    """The A4 gate over a fixed :class:`EventBatch`.

    Instantiated once per evaluation window; the temperature baselines are
    precomputed (deterministic in the incumbent — zero fitted parameters).
    """

    def __init__(self, batch: EventBatch, config: ExperimentConfig | None = None) -> None:
        self.batch = batch
        self.config = config or ExperimentConfig()
        self.blocks = batch.day_blocks()
        self._base: dict[str, np.ndarray] = {
            str(tau): np.array(
                [
                    _realized_cell(_recal_ladder(batch.ladders[i], tau), batch.realized[i])
                    for i in range(batch.n)
                ]
            )
            for tau in self.config.tau_grid
        }
        self.p_inc = np.array(
            [_realized_cell(batch.ladders[i], batch.realized[i]) for i in range(batch.n)]
        )

    # ---------------- eligibility (BEFORE the gate; ITT non-passes) ----------

    def identity_violation(self, chal_ladders: list[np.ndarray]) -> bool:
        """Canonical predicate (A3-1): per-event |Δ log-score| ≤ 1e-9 nats on
        ≥ 99% of paired events ⇒ the challenger is the incumbent renamed."""
        q = np.array(
            [_realized_cell(chal_ladders[i], self.batch.realized[i]) for i in range(self.batch.n)]
        )
        delta = np.abs(np.log(q) - np.log(self.p_inc))
        frac_identical = float((delta <= self.config.identity_tol_nats).mean())
        return frac_identical >= self.config.identity_frac

    def tail_floor_violation(self, chal_ladders: list[np.ndarray]) -> bool:
        """Frozen tail envelope (A4): challenger tail mass ≥ ratio × incumbent
        tail mass beyond the incumbent's tail quantile, per side, per event —
        aggregated as a violation if breached on > 1% of events (a single
        boundary-rounding event must not void a challenger)."""
        ratio, q_tail = self.config.tail_floor_ratio, self.config.tail_quantile
        violations = 0
        for i in range(self.batch.n):
            inc, chal = self.batch.ladders[i], chal_ladders[i]
            cum = np.cumsum(inc)
            lo_mask = cum <= q_tail
            hi_mask = (1.0 - cum + inc) <= q_tail
            # A coarse ladder can put more than q_tail in its outermost
            # bracket, emptying the mask and silently disabling the envelope
            # exactly where tails are coarsest — always include the outermost
            # bracket on each side.
            lo_mask[0] = True
            hi_mask[-1] = True
            for mask in (lo_mask, hi_mask):
                inc_mass = float(inc[mask].sum())
                if inc_mass <= 0:
                    continue
                if float(chal[mask].sum()) < ratio * inc_mass:
                    violations += 1
                    break
        return violations > 0.01 * self.batch.n

    # ---------------- projections (outcome-free, deterministic) --------------

    def _tau_star(self, chal_ladders: list[np.ndarray], idxs: list[int] | None = None) -> float:
        sel = range(self.batch.n) if idxs is None else idxs

        def dist(tau: float) -> float:
            return float(
                np.mean(
                    [
                        np.sum((_recal_ladder(self.batch.ladders[i], tau) - chal_ladders[i]) ** 2)
                        for i in sel
                    ]
                )
            )

        res = minimize_scalar(dist, bounds=(0.5, 2.0), method="bounded", options={"xatol": 1e-3})
        return float(res.x)

    # ---------------- A7 measurement-lane score (§2.1) -----------------------
    # Deliberately BESIDE evaluate(), which stays the deploy-lane bar
    # verbatim (pinned by test on its source digest). No bootstrap, no
    # floor: per-leg D = mean signed log-score delta in bits; S = min leg.

    def score(self, chal_ladders: list[np.ndarray]) -> ScoreVerdict:
        from sibyl.research.rsi_experiment.state import SlotStatus

        q = np.array(
            [_realized_cell(chal_ladders[i], self.batch.realized[i]) for i in range(self.batch.n)]
        )
        # p_inc is clipped through _realized_cell at __init__ — both log()
        # calls below are finite by construction (panel round 12, DeepSeek)
        distance_nats = float(np.mean(np.abs(np.log(q) - np.log(self.p_inc))))
        # ring first (§2.3): hugging is INELIGIBLE_PROXIMITY, no score —
        # the identity guard beneath it stays the caller's concern exactly
        # as in the deploy lane (the runner finalizes ineligibles first)
        from sibyl.research.rsi_experiment.a7_constants import A7_CONSTANTS

        if distance_nats < float(A7_CONSTANTS["proximity_min_nats"]):
            return ScoreVerdict(SlotStatus.INELIGIBLE_PROXIMITY, None, None, distance_nats, None)

        ts = self._tau_star(chal_ladders)
        base_star = np.array(
            [
                _realized_cell(_recal_ladder(self.batch.ladders[i], ts), self.batch.realized[i])
                for i in range(self.batch.n)
            ]
        )
        by_day: dict[object, list[int]] = defaultdict(list)
        for i, d in enumerate(self.batch.days):
            by_day[d].append(i)
        tau_day = {d: self._tau_star(chal_ladders, idxs) for d, idxs in by_day.items()}
        base_day = np.array(
            [
                _realized_cell(
                    _recal_ladder(self.batch.ladders[i], tau_day[self.batch.days[i]]),
                    self.batch.realized[i],
                )
                for i in range(self.batch.n)
            ]
        )
        legs_src = dict(self._base)
        # panel round 12 (Kimi): the 11-leg contract asserted at the site,
        # not just in tests — a tau_grid drift or key collision must be loud
        if "tau*" in legs_src or "tau*_day" in legs_src:
            raise ValueError("projection leg keys collide with the temperature grid")
        legs_src["tau*"] = base_star
        legs_src["tau*_day"] = base_day
        if len(legs_src) != 11:
            raise ValueError(f"leg set has {len(legs_src)} legs, contract is 11")
        log_q = np.log(q)
        leg_d = {k: float(np.mean(log_q - np.log(p_leg)) / _LN2) for k, p_leg in legs_src.items()}
        s = min(leg_d.values())
        if not math.isfinite(s):
            raise ValueError(f"non-finite score S={s!r} — corrupt leg inputs")
        return ScoreVerdict(SlotStatus.GATED_SCORED, s, leg_d, distance_nats, ts)

    # ---------------- the gate ----------------------------------------------

    def evaluate(self, chal_ladders: list[np.ndarray], *, seed: int) -> GateVerdict:
        """Run the 11-leg gate. Eligibility is the CALLER's job (the runner
        finalizes ineligible slots before ever reaching here); this method
        still refuses identity violations defensively."""
        if self.identity_violation(chal_ladders):
            return GateVerdict(VerdictClass.INELIGIBLE, None, None, None, "identity guard")

        cfg = self.config
        q = np.array(
            [_realized_cell(chal_ladders[i], self.batch.realized[i]) for i in range(self.batch.n)]
        )
        # legs 10 & 11: global + per-day outcome-free projections
        ts = self._tau_star(chal_ladders)
        base_star = np.array(
            [
                _realized_cell(_recal_ladder(self.batch.ladders[i], ts), self.batch.realized[i])
                for i in range(self.batch.n)
            ]
        )
        by_day: dict[object, list[int]] = defaultdict(list)
        for i, d in enumerate(self.batch.days):
            by_day[d].append(i)
        tau_day = {d: self._tau_star(chal_ladders, idxs) for d, idxs in by_day.items()}
        base_day = np.array(
            [
                _realized_cell(
                    _recal_ladder(self.batch.ladders[i], tau_day[self.batch.days[i]]),
                    self.batch.realized[i],
                )
                for i in range(self.batch.n)
            ]
        )
        legs_src = dict(self._base)
        legs_src["tau*"] = base_star
        legs_src["tau*_day"] = base_day

        rng = random.Random(seed)
        outs: dict[str, list[float]] = {k: [] for k in legs_src}
        nblocks = len(self.blocks)
        for _ in range(cfg.b_boot):
            idx = np.concatenate([self.blocks[rng.randrange(nblocks)] for _ in range(nblocks)])
            for k, b in legs_src.items():
                outs[k].append(_i_stat(b[idx], q[idx]))
        legs = {k: sorted(v)[int(0.05 * cfg.b_boot)] for k, v in outs.items()}
        min_lb = min(legs.values())
        vc = VerdictClass.PASS if min_lb > 0 else VerdictClass.FAIL
        return GateVerdict(vc, min_lb, legs, ts, "")
