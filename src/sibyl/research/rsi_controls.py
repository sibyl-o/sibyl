"""The three anti-Goodhart controls for the v1.1 RSI kernel.

Pre-registration: ``docs/preregistration/2026-08-07-rsi-kernel-v1.1.md`` §5.

A self-improving loop optimizes whatever it is scored on. These are not
generic hygiene — each closes one specific channel by which a generator that
receives gate feedback can score well while getting no better:

1. :func:`holdout_arm` — an adversarial holdout the generator can never see.
2. :func:`incremental_information` — a metric that pays zero for imitating
   the market, closing the shrink-to-market channel.
3. :func:`shuffled_outcomes` / :func:`efficient_market_probs` — a null world
   where a healthy gate must promote ~nothing.

Everything here is pure: no I/O, no DB, no clock. That is deliberate — these
functions decide what counts as evidence, so they must be reproducible from
their inputs alone and testable without infrastructure.
"""

from __future__ import annotations

import hashlib
import math
import random
from collections.abc import Sequence
from dataclasses import dataclass

__all__ = [
    "GATE_ARM",
    "GENERATOR_ARM",
    "HOLDOUT_FRACTION",
    "IncrementalInfo",
    "efficient_market_probs",
    "holdout_arm",
    "incremental_information",
    "partition_events",
    "shuffled_outcomes",
]

# ── 1. Adversarial holdout ────────────────────────────────────────────

GENERATOR_ARM = "generator"
GATE_ARM = "gate"

#: Fraction of events reserved to the gate, invisible to the generator.
#: Locked by the pre-registration; changing it mid-experiment invalidates
#: every trajectory measured under the old value.
HOLDOUT_FRACTION = 0.30

#: Salt separating this experiment's partition from any other use of the same
#: event ids. A different salt is a DIFFERENT experiment, not a re-roll — see
#: the docstring warning on :func:`holdout_arm`.
_DEFAULT_SALT = "rsi-kernel-v1.1"


def holdout_arm(event_id: str, *, salt: str = _DEFAULT_SALT) -> str:
    """Assign one event to the generator's world or the gate's, forever.

    Deterministic from ``(event_id, salt)`` via BLAKE2b — NOT random. Three
    properties matter, and randomness would break all three:

    * **Stable.** An event's arm never changes, so a challenger cannot be
      re-scored into a friendlier partition by re-running anything.
    * **Reproducible.** A skeptic with the event ids can recompute the entire
      partition and verify the holdout was not chosen after seeing outcomes.
    * **Unpredictable-in-practice.** A cryptographic digest gives no gradient
      to steer proposals toward the visible arm.

    WARNING: the salt is part of the experiment's identity. Re-salting
    re-partitions everything and silently converts held-out evidence into
    training evidence — the exact laundering this control exists to prevent.
    Changing it is a new pre-registration, never an amendment.
    """
    digest = hashlib.blake2b(f"{salt}:{event_id}".encode(), digest_size=8).digest()
    # Map the digest into [0, 1) with full 64-bit resolution.
    frac = int.from_bytes(digest, "big") / float(1 << 64)
    return GATE_ARM if frac < HOLDOUT_FRACTION else GENERATOR_ARM


def partition_events(
    event_ids: Sequence[str], *, salt: str = _DEFAULT_SALT
) -> dict[str, list[str]]:
    """Split ids into ``{generator: [...], gate: [...]}`` for auditing."""
    out: dict[str, list[str]] = {GENERATOR_ARM: [], GATE_ARM: []}
    for eid in event_ids:
        out[holdout_arm(eid, salt=salt)].append(eid)
    return out


# ── 2. Incremental information (closes shrink-to-market) ──────────────

# Probabilities are clipped before any log so a single 0.0 cannot send the
# whole score to -inf. Wide enough not to distort real forecasts.
_EPS = 1e-6

# A blend must beat the pure market by more than accumulated float error to
# count as an improvement. Without this, `challenger == market` yields blends
# differing in the last bits and a naive argmax reports a spurious λ*.
_TIE_TOL = 1e-12


def _clip(p: float) -> float:
    return min(1.0 - _EPS, max(_EPS, p))


def _log_score(probs: Sequence[float], outcomes: Sequence[int]) -> float:
    """Mean log score (higher is better). Bernoulli log-likelihood."""
    if not probs:
        return 0.0
    total = 0.0
    for p, y in zip(probs, outcomes, strict=True):
        q = _clip(float(p))
        total += math.log(q) if y else math.log(1.0 - q)
    return total / len(probs)


#: Promotion threshold, declared in NATS because that is the unit its
#: justification is stated in: a forecaster who knows q = 0.55 against a market
#: at 0.50 earns E[Δ log score] = 0.55·ln(1.1) + 0.45·ln(0.9) ≈ 0.0050 nats. So
#: δ_min *is* "a consistent 5-percentage-point edge at even odds".
DELTA_MIN_NATS = 0.005

#: The SAME bar in the unit this module actually computes. Everything here
#: divides by ln 2, so a comparison of ``bits_per_event >= 0.005`` would be
#: comparing bits against a nats threshold and silently running a bar 31% below
#: the one the document declares (0.005 bits = 0.00347 nats). Three panel legs
#: caught that independently; the constants exist so the two units cannot drift
#: apart again, and ``test_delta_min_units_are_not_interchangeable`` pins it.
DELTA_MIN_BITS = DELTA_MIN_NATS / math.log(2.0)


@dataclass(frozen=True)
class IncrementalInfo:
    """How much the challenger adds ON TOP OF the market, not versus it.

    ``lambda_star`` is the weight the best convex blend puts on the MARKET.
    It is the interpretable output: at 1.0 the challenger contributed nothing
    the market did not already carry, and ``bits_per_event`` is ~0 no matter
    how good the challenger's raw score looked.

    UNITS: every field here is in **bits per event**. The pre-registration
    declares δ_min in **nats**. Compare against :data:`DELTA_MIN_BITS`, never
    against the bare number 0.005.
    """

    bits_per_event: float
    lambda_star: float
    n_events: int
    challenger_log_score: float
    market_log_score: float

    @property
    def deployed_bits_per_event(self) -> float:
        """CO-PRIMARY: bits the DEPLOYED forecast actually gains over market.

        Panel review of PR #1756 (OpenAI, CRITICAL) raised a shrinkage attack
        on conditional-information metrics in general::

            Q_eta = sigmoid(logit(M) + eta * (logit(Q) - logit(M)))

        Given ``M`` and ``eta``, ``Q`` remains recoverable — so a *conditional*
        estimator can report undiminished information while the forecast being
        served collapses onto the market as ``eta -> 0``. The metric would then
        credit information the system never expresses.

        That attack defeats the logit-rescaling / likelihood-ratio family. It
        does NOT defeat the convex blend used here: ``lambda`` is confined to
        ``[0, 1]`` in PROBABILITY space, so it cannot rescale a shrunk forecast
        back out, and ``bits_per_event`` decays with ``eta`` in lockstep with the
        deployed gain (verified empirically; pinned by
        ``test_eta_shrinkage_decays_both_metrics_together``).

        But that immunity is an emergent property of the estimator's SHAPE, not
        a stated guarantee — a later refactor to a rescaling estimator would
        silently reopen it. So the deployed gain is reported alongside as a
        co-primary: it is bounded above by what is actually served and goes to
        zero as the forecast approaches the market, whatever the estimator does.
        """
        return (self.challenger_log_score - self.market_log_score) / math.log(2.0)

    @property
    def adds_information(self) -> bool:
        return self.bits_per_event > 0.0

    @property
    def expresses_information(self) -> bool:
        """Both the information AND its expression clear zero.

        A promotion rule must use THIS, not :attr:`adds_information` alone:
        information that exists but is never served cannot help anyone.
        """
        return self.bits_per_event > 0.0 and self.deployed_bits_per_event > 0.0

    def clears_bar(self, *, bar_bits: float = DELTA_MIN_BITS) -> bool:
        """The promotion predicate — and an honest note about what binds it.

        ``lambda = 0`` is IN the search grid, so the best blend is never worse
        than the challenger alone::

            L(blend*) >= L(Q)  =>  I >= max(0, D)

        Therefore ``I >= bar AND D >= bar`` is *logically equivalent to*
        ``D >= bar``. The conjunction reads like two independent hurdles; it is
        one, and **D is the binding constraint** (verified: 0/400 random worlds
        violate the inequality). The panel was right to flag that the document
        overstated this.

        The pair is still worth carrying, because the GAP between them is
        meaningful: a challenger with real signal but bad calibration has
        ``I >> bar`` while ``D < bar`` (2000/2000 overconfident worlds land
        there). That is a genuine, nameable state — "it found something it has
        not learned to express" — and it is exactly what ``D`` refuses to
        promote and ``I`` refuses to discard.
        """
        return self.deployed_bits_per_event >= bar_bits and self.bits_per_event >= bar_bits


def incremental_information(
    challenger_probs: Sequence[float],
    market_probs: Sequence[float],
    outcomes: Sequence[int],
    *,
    grid: int = 101,
) -> IncrementalInfo:
    """Information the challenger adds beyond the market-implied baseline.

    THE CHANNEL THIS CLOSES. Scoring a challenger by its distance to the
    market (``rps_skill``) admits a degenerate winner: shrink every forecast
    toward the market price and the distance falls while the forecast carries
    no new information. A generator rewarded on gate outcomes WILL find that,
    because it is the cheapest way to move the number.

    So the baseline is not the market — it is the *best possible blend* of the
    market and the challenger:

        p(λ) = λ·market + (1−λ)·challenger,  λ ∈ [0, 1]

    ``λ*`` maximizes the blend's log score. Incremental information is the
    blend's advantage over the pure market, in bits per event:

        I = (logscore(p(λ*)) − logscore(market)) / ln 2

    A challenger that merely imitates the market drives λ* → 1, which makes
    ``p(λ*) ≡ market`` and ``I ≡ 0`` **by construction** — not by a threshold
    someone has to remember to set. A challenger carrying genuinely new
    information pulls λ* off 1 and earns I > 0.

    Note I is never negative: the blend can always fall back to λ=1. That is
    the intended asymmetry — this measures *contribution*, and a bad
    challenger contributes nothing rather than owing something.
    """
    n = len(outcomes)
    if n == 0 or len(challenger_probs) != n or len(market_probs) != n:
        return IncrementalInfo(0.0, 1.0, n, 0.0, 0.0)

    market_ls = _log_score(market_probs, outcomes)
    challenger_ls = _log_score(challenger_probs, outcomes)

    # Search λ from 1 (pure market) DOWNWARD, and require a strict
    # improvement beyond floating-point noise to move off the market. Both
    # details are load-bearing: a challenger identical to the market produces
    # blends that differ from it only in the last bits, and a naive argmax
    # would seize on one of those and report a spuriously small λ* — making a
    # pure imitator look like it contributed. Ties go to the market.
    best_ls, best_lambda = market_ls, 1.0
    for i in range(grid - 1, -1, -1):
        lam = i / (grid - 1)
        blended = [
            lam * float(m) + (1.0 - lam) * float(c)
            for m, c in zip(market_probs, challenger_probs, strict=True)
        ]
        ls = _log_score(blended, outcomes)
        if ls > best_ls + _TIE_TOL:
            best_ls, best_lambda = ls, lam

    return IncrementalInfo(
        bits_per_event=max(0.0, (best_ls - market_ls) / math.log(2.0)),
        lambda_star=best_lambda,
        n_events=n,
        challenger_log_score=challenger_ls,
        market_log_score=market_ls,
    )


# ── 3. Null world ─────────────────────────────────────────────────────


def shuffled_outcomes(outcomes: Sequence[int], *, seed: int) -> list[int]:
    """Outcomes permuted — every real signal destroyed, base rate preserved.

    A gate run against these must promote ~nothing at its advertised
    false-promotion rate. If it promotes here, the gate is broken and NO main
    result may be reported until that is diagnosed: a pipeline that finds
    skill in noise cannot be trusted to have found it in data.
    """
    shuffled = list(outcomes)
    random.Random(seed).shuffle(shuffled)
    return shuffled


def efficient_market_probs(
    outcomes: Sequence[int], *, seed: int, noise: float = 0.15
) -> list[float]:
    """A synthetic market that is truth plus noise — i.e. genuinely unbeatable.

    The second null world, and the more demanding one. Shuffled labels test
    whether the gate finds signal in noise; this tests the opposite failure —
    whether the gate can be talked into promoting a challenger against a
    market that is *already efficient*. Here no challenger can add
    information, so incremental information must be ~0 and promotions ~none.
    """
    rng = random.Random(seed)
    out: list[float] = []
    for y in outcomes:
        base = 0.85 if y else 0.15
        out.append(_clip(base + rng.gauss(0.0, noise)))
    return out
