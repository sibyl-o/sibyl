"""Tests for the RSI kernel's three anti-Goodhart controls.

These functions decide what counts as evidence for the RSI claim, so the
tests target the ways each control could be defeated rather than its happy
path. The shrink-to-market test is the one that matters most: it is the
channel a feedback-driven generator is most likely to find.
"""

from __future__ import annotations

import math
import random

import pytest

from sibyl.research.rsi_controls import (
    GATE_ARM,
    GENERATOR_ARM,
    HOLDOUT_FRACTION,
    efficient_market_probs,
    holdout_arm,
    incremental_information,
    partition_events,
    shuffled_outcomes,
)


class TestAdversarialHoldout:
    def test_assignment_is_stable_across_calls(self) -> None:
        """An event's arm must never change — otherwise a challenger could be
        re-scored into a friendlier partition by re-running."""
        ids = [f"evt-{i}" for i in range(200)]
        first = [holdout_arm(e) for e in ids]
        second = [holdout_arm(e) for e in ids]
        assert first == second

    def test_assignment_is_reproducible_by_a_skeptic(self) -> None:
        """A third party with only the ids can recompute the whole partition,
        which is what makes 'the holdout was not chosen after seeing outcomes'
        checkable rather than merely asserted."""
        ids = [f"evt-{i}" for i in range(50)]
        assert partition_events(ids) == partition_events(ids)

    def test_split_is_near_the_declared_fraction(self) -> None:
        ids = [f"evt-{i}" for i in range(20_000)]
        parts = partition_events(ids)
        frac = len(parts[GATE_ARM]) / len(ids)
        assert abs(frac - HOLDOUT_FRACTION) < 0.02, frac

    def test_both_arms_are_populated(self) -> None:
        parts = partition_events([f"e{i}" for i in range(500)])
        assert parts[GENERATOR_ARM] and parts[GATE_ARM]

    def test_salt_change_repartitions_and_is_therefore_dangerous(self) -> None:
        """Pinning the documented hazard: re-salting silently converts
        held-out evidence into training evidence. It must be a NEW
        pre-registration, never a quiet amendment."""
        ids = [f"evt-{i}" for i in range(400)]
        a = partition_events(ids)
        b = partition_events(ids, salt="different-experiment")
        assert set(a[GATE_ARM]) != set(b[GATE_ARM])


class TestIncrementalInformation:
    """The shrink-to-market channel and its closure."""

    @staticmethod
    def _world(n: int = 600, seed: int = 7) -> tuple[list[float], list[int]]:
        """A market that is informative but imperfect."""
        rng = random.Random(seed)
        market: list[float] = []
        outcomes: list[int] = []
        for _ in range(n):
            true_p = rng.uniform(0.15, 0.85)
            outcomes.append(1 if rng.random() < true_p else 0)
            market.append(min(0.99, max(0.01, true_p + rng.gauss(0, 0.05))))
        return market, outcomes

    def test_pure_imitation_earns_zero(self) -> None:
        """THE test. A challenger that IS the market adds nothing, and the
        metric says so by construction (lambda* = 1), not by a threshold."""
        market, outcomes = self._world()
        info = incremental_information(market, market, outcomes)
        assert info.lambda_star == pytest.approx(1.0)
        assert info.bits_per_event == pytest.approx(0.0, abs=1e-9)
        assert info.adds_information is False

    def test_shrinking_toward_market_still_earns_zero(self) -> None:
        """The degenerate winner under rps_skill: a challenger blended 90%
        toward the market looks 'close to market' but carries no new
        information. Must score ~0 here."""
        market, outcomes = self._world()
        shrunk = [0.9 * m + 0.1 * 0.5 for m in market]
        info = incremental_information(shrunk, market, outcomes)
        assert info.bits_per_event < 0.01

    def test_genuinely_informative_challenger_is_paid(self) -> None:
        """A challenger holding information the market lacks must earn > 0
        and pull lambda* off 1 — otherwise the metric rewards nothing at all
        and the experiment can never succeed."""
        rng = random.Random(11)
        market: list[float] = []
        challenger: list[float] = []
        outcomes: list[int] = []
        for _ in range(800):
            true_p = rng.uniform(0.2, 0.8)
            outcomes.append(1 if rng.random() < true_p else 0)
            market.append(0.5)  # market is uninformative here
            challenger.append(min(0.98, max(0.02, true_p + rng.gauss(0, 0.05))))
        info = incremental_information(challenger, market, outcomes)
        assert info.bits_per_event > 0.05
        assert info.lambda_star < 1.0
        assert info.adds_information is True

    def test_informative_but_miscalibrated_challenger_is_still_credited(self) -> None:
        """WHY THE BLEND EXISTS, and the case that discriminates it.

        Mutation testing caught the two 'earns zero' tests above passing for
        the wrong reason: an imitator scores EQUAL to the market under log
        score and a shrunk forecast scores WORSE, so both land on zero whether
        you use the best blend or a raw challenger-vs-market difference.

        The blend earns its complexity here — a challenger that carries real
        signal but is wildly overconfident has a raw log score WORSE than the
        market, yet blending it with the market beats the market. A raw
        comparison would score that challenger 0 and the generator would never
        be rewarded for finding information it hadn't yet learned to calibrate.
        """
        rng = random.Random(23)
        market: list[float] = []
        challenger: list[float] = []
        outcomes: list[int] = []
        for _ in range(1200):
            true_p = rng.uniform(0.25, 0.75)
            outcomes.append(1 if rng.random() < true_p else 0)
            market.append(0.5)  # uninformative but perfectly safe
            # Real signal, pushed to the extremes — overconfident on purpose.
            challenger.append(0.97 if true_p > 0.5 else 0.03)

        info = incremental_information(challenger, market, outcomes)
        # The challenger alone is WORSE than the market...
        assert info.challenger_log_score < info.market_log_score
        # ...yet it carries information, and the blend must find it.
        assert info.bits_per_event > 0.02
        assert 0.0 < info.lambda_star < 1.0

    def test_eta_shrinkage_decays_both_metrics_together(self) -> None:
        """OpenAI's CRITICAL counterexample from the #1756 panel, pinned.

        The attack on conditional-information metrics::

            Q_eta = sigmoid(logit(M) + eta * (logit(Q) - logit(M)))

        Given M and eta, Q is recoverable — so an estimator that can RESCALE
        (logit-space / likelihood-ratio families) reports undiminished
        information while the served forecast collapses onto the market.

        The convex blend used here cannot rescale: lambda is confined to
        [0,1] in PROBABILITY space. So as eta -> 0 the measured information
        must decay in lockstep with what is actually deployed. If a future
        refactor adopts a rescaling estimator, this test reddens — which is
        the point of pinning it.
        """
        rng = random.Random(5)
        market: list[float] = []
        sharp: list[float] = []
        outcomes: list[int] = []
        for _ in range(2000):
            true_p = rng.uniform(0.2, 0.8)
            outcomes.append(1 if rng.random() < true_p else 0)
            market.append(0.5)
            sharp.append(min(0.97, max(0.03, true_p)))

        def logit(p: float) -> float:
            return math.log(p / (1.0 - p))

        def sigmoid(x: float) -> float:
            return 1.0 / (1.0 + math.exp(-x))

        previous_bits = None
        for eta in (1.0, 0.3, 0.05, 0.01):
            shrunk = [
                sigmoid(logit(m) + eta * (logit(q) - logit(m)))
                for m, q in zip(market, sharp, strict=True)
            ]
            info = incremental_information(shrunk, market, outcomes)
            # The blend is an UPPER BOUND on the deployed gain (it may mix in a
            # little market and do marginally better), but it cannot run away
            # from it — which is exactly the property the eta attack tries to
            # break, and which a rescaling estimator would lose.
            assert info.bits_per_event >= info.deployed_bits_per_event - 1e-12
            assert info.deployed_bits_per_event == pytest.approx(info.bits_per_event, abs=1e-3)
            # ...and both decay monotonically toward zero as eta shrinks.
            if previous_bits is not None:
                assert info.bits_per_event < previous_bits
            previous_bits = info.bits_per_event
        assert previous_bits is not None and previous_bits < 0.01

    def test_delta_min_units_are_not_interchangeable(self) -> None:
        """The defect three panel legs caught independently.

        This module computes BITS (everything divides by ln 2); the
        pre-registration declares delta_min in NATS. Comparing
        ``bits_per_event >= 0.005`` silently runs a bar 31% below the declared
        one. The two constants must therefore differ by exactly ln 2, and the
        bits bar must be the LARGER number.
        """
        from sibyl.research.rsi_controls import DELTA_MIN_BITS, DELTA_MIN_NATS

        assert DELTA_MIN_NATS == 0.005
        assert DELTA_MIN_BITS == pytest.approx(0.0072135, abs=1e-6)
        assert DELTA_MIN_BITS > DELTA_MIN_NATS
        assert DELTA_MIN_BITS * math.log(2.0) == pytest.approx(DELTA_MIN_NATS)

    def test_the_co_primary_conjunction_is_bound_by_deployed_gain(self) -> None:
        """lambda=0 is in the grid, so I >= max(0, D) ALWAYS.

        Consequence: 'I clears the bar AND D clears the bar' is equivalent to
        'D clears the bar'. The pre-registration described these as two
        independent hurdles; they are one. Pinned so nobody re-derives the
        overstatement, and so a future estimator change that breaks the
        inequality is caught here.
        """
        rng = random.Random(31)
        for _ in range(50):
            n = 200
            market, challenger, outcomes = [], [], []
            for _ in range(n):
                true_p = rng.uniform(0.15, 0.85)
                outcomes.append(1 if rng.random() < true_p else 0)
                market.append(min(0.98, max(0.02, true_p + rng.gauss(0, 0.12))))
                challenger.append(min(0.98, max(0.02, true_p + rng.gauss(0, 0.2))))
            info = incremental_information(challenger, market, outcomes)
            assert info.bits_per_event >= max(0.0, info.deployed_bits_per_event) - 1e-12

    def test_an_informative_but_unexpressed_challenger_is_refused_promotion(self) -> None:
        """The state the pair exists to NAME rather than collapse.

        A wildly overconfident challenger carries real information (I is large)
        but serves a forecast worse than the market (D is negative). It must
        fail ``clears_bar`` — the system may not promote information it cannot
        express — while ``adds_information`` still reports that the signal is
        there.
        """
        rng = random.Random(23)
        market, challenger, outcomes = [], [], []
        for _ in range(1200):
            true_p = rng.uniform(0.25, 0.75)
            outcomes.append(1 if rng.random() < true_p else 0)
            market.append(0.5)
            challenger.append(0.97 if true_p > 0.5 else 0.03)

        info = incremental_information(challenger, market, outcomes)
        assert info.adds_information is True
        assert info.deployed_bits_per_event < 0.0
        assert info.clears_bar() is False

    def test_expressed_information_requires_both(self) -> None:
        """Promotion must use expresses_information: information that exists
        but is never served cannot help anyone."""
        market, outcomes = self._world()
        info = incremental_information(market, market, outcomes)
        assert info.expresses_information is False

    def test_a_worse_challenger_never_goes_negative(self) -> None:
        """Measures CONTRIBUTION: the blend can always fall back to the
        market, so a bad challenger contributes nothing rather than owing."""
        market, outcomes = self._world()
        noise = [random.Random(3).random() for _ in outcomes]
        info = incremental_information(noise, market, outcomes)
        assert info.bits_per_event >= 0.0

    def test_degenerate_inputs_do_not_raise(self) -> None:
        assert incremental_information([], [], []).n_events == 0
        assert incremental_information([0.5], [0.5], []).n_events == 0
        # A 0.0/1.0 forecast must not send the score to -inf.
        info = incremental_information([0.0, 1.0], [0.5, 0.5], [1, 0])
        assert math_isfinite(info.bits_per_event)


def math_isfinite(x: float) -> bool:
    import math

    return math.isfinite(x)


class TestNullWorlds:
    def test_shuffling_preserves_base_rate_and_destroys_order(self) -> None:
        outcomes = [1] * 300 + [0] * 700
        shuffled = shuffled_outcomes(outcomes, seed=5)
        assert sum(shuffled) == sum(outcomes)
        assert shuffled != outcomes

    def test_shuffling_is_seed_reproducible(self) -> None:
        outcomes = [1, 0] * 250
        assert shuffled_outcomes(outcomes, seed=42) == shuffled_outcomes(outcomes, seed=42)

    def test_no_challenger_adds_information_in_a_shuffled_world(self) -> None:
        """The gate's floor: against destroyed labels a real challenger's
        contribution must collapse to ~0. If it doesn't, the pipeline finds
        skill in noise and no main result may be reported."""
        rng = random.Random(9)
        outcomes = [1 if rng.random() < 0.5 else 0 for _ in range(1500)]
        challenger = [min(0.95, max(0.05, y * 0.8 + 0.1)) for y in outcomes]  # "perfect"
        market = [0.5] * len(outcomes)
        shuffled = shuffled_outcomes(outcomes, seed=1)
        info = incremental_information(challenger, market, shuffled)
        assert info.bits_per_event < 0.02

    def test_efficient_market_is_effectively_unbeatable(self) -> None:
        """The harder null: against a market that is truth+noise, a challenger
        cannot add information, so the gate must not promote."""
        rng = random.Random(4)
        outcomes = [1 if rng.random() < 0.5 else 0 for _ in range(1200)]
        market = efficient_market_probs(outcomes, seed=2)
        challenger = [0.5] * len(outcomes)
        info = incremental_information(challenger, market, outcomes)
        assert info.bits_per_event < 0.02

    def test_efficient_market_actually_tracks_truth(self) -> None:
        outcomes = [1, 0] * 400
        probs = efficient_market_probs(outcomes, seed=3)
        ones = [p for p, y in zip(probs, outcomes, strict=True) if y]
        zeros = [p for p, y in zip(probs, outcomes, strict=True) if not y]
        assert sum(ones) / len(ones) > sum(zeros) / len(zeros)
