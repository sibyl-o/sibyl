"""Unit tests for the carry-forward NIG tournament posterior core (ADR-016).

These cover the PURE statistical core — transforms, the conjugate
decay-then-update, round weighting, and the one-sample tail probability used by
the conjunctive auto-promote gate. No DB / PosteriorStore here (that is a thin
fail-soft layer tested separately).
"""

from __future__ import annotations

import math

import pytest

from sibyl.research.tournament_posteriors import (
    ALPHA0,
    KAPPA_CAP,
    LAMBDA_DECAY,
    W_MIN,
    W_REF,
    bar_to_score,
    is_binary_domain,
    make_prior,
    nig_decay_update,
    nig_tail_prob,
    nig_var_mu,
    posterior_confidence,
    posterior_from_prior,
    reconstruct,
    round_weight,
    to_score,
)


class TestTransform:
    def test_equities_is_identity(self):
        assert to_score("equities", 0.15) == pytest.approx(0.15)
        assert bar_to_score("equities", 0.159) == pytest.approx(0.159)
        assert not is_binary_domain("equities")

    def test_binary_is_logit(self):
        # logit(0.75) = ln(0.75/0.25) = ln(3)
        assert to_score("crypto", 0.75) == pytest.approx(math.log(3.0))
        assert to_score("nfl", 0.5) == pytest.approx(0.0)
        assert is_binary_domain("crypto")

    def test_binary_clamps_extremes_finite(self):
        # ic at the boundary must not blow up to +/-inf
        assert math.isfinite(to_score("mlb", 1.0))
        assert math.isfinite(to_score("mlb", 0.0))

    def test_transform_monotonic_so_gate_is_valid(self):
        # The gate relies on P(IC>bar) == P(score>bar_score) — needs monotone.
        assert to_score("crypto", 0.8) > to_score("crypto", 0.7)
        assert bar_to_score("crypto", 0.8) > bar_to_score("crypto", 0.7)
        assert to_score("equities", 0.2) > to_score("equities", 0.1)


class TestPriorAndUpdate:
    def test_cold_start_mu_is_baseline(self):
        post = posterior_from_prior(make_prior("equities", 0.139))
        assert post.mu == pytest.approx(0.139)
        assert post.alpha == pytest.approx(ALPHA0)

    def test_single_update_moves_mu_partway_toward_obs(self):
        prior = make_prior("equities", 0.139)
        post = nig_decay_update(
            posterior_from_prior(prior), 0.30, weight=1.0, prior=prior, lam=LAMBDA_DECAY
        )
        # Shrinks toward the obs but not all the way (prior pull).
        assert 0.139 < post.mu < 0.30

    def test_repeated_constant_obs_converges(self):
        prior = make_prior("equities", 0.139)
        post = posterior_from_prior(prior)
        for _ in range(60):
            post = nig_decay_update(post, 0.25, weight=1.0, prior=prior, lam=LAMBDA_DECAY)
        assert post.mu == pytest.approx(0.25, abs=0.01)

    def test_decay_lets_mu_adapt_to_regime_shift(self):
        # Establish a high-IC plateau, then the regime flips low — decay must
        # let the posterior follow instead of locking onto the stale plateau.
        prior = make_prior("equities", 0.10)
        post = posterior_from_prior(prior)
        for _ in range(30):
            post = nig_decay_update(post, 0.30, weight=1.0, prior=prior, lam=LAMBDA_DECAY)
        assert post.mu == pytest.approx(0.30, abs=0.02)
        for _ in range(20):
            post = nig_decay_update(post, 0.05, weight=1.0, prior=prior, lam=LAMBDA_DECAY)
        assert post.mu < 0.15  # adapted down, not stuck at 0.30

    def test_kappa_stays_bounded_by_decay(self):
        # Unlike model_tracker's unbounded Beta, decay caps effective sample
        # size so the posterior never becomes infinitely confident.
        prior = make_prior("equities", 0.139)
        post = posterior_from_prior(prior)
        for _ in range(5000):
            post = nig_decay_update(post, 0.25, weight=1.0, prior=prior, lam=LAMBDA_DECAY)
        assert post.kappa < 20.0  # steady state ~13.5, far below
        assert post.kappa <= KAPPA_CAP


class TestRoundWeight:
    def test_fat_round_full_weight(self):
        assert round_weight(int(W_REF)) == pytest.approx(1.0)
        assert round_weight(int(10 * W_REF)) == pytest.approx(1.0)

    def test_thin_round_floored_not_zero(self):
        # A thin round shrinks LESS, but the floor keeps sparse domains warming.
        assert round_weight(1) == pytest.approx(W_MIN)
        assert round_weight(None) == pytest.approx(W_MIN)
        assert round_weight(0) == pytest.approx(W_MIN)

    def test_weight_in_range(self):
        for n in [0, 1, 50, 200, 1000]:
            assert W_MIN <= round_weight(n) <= 1.0


class TestTailProb:
    def _warm(self, mu: float, domain: str = "equities"):
        prior = make_prior(domain, 0.10)
        post = posterior_from_prior(prior)
        x = to_score(domain, mu)
        for _ in range(30):
            post = nig_decay_update(post, x, weight=1.0, prior=prior, lam=LAMBDA_DECAY)
        return post

    def test_half_mass_at_posterior_mean(self):
        post = self._warm(0.20)
        assert nig_tail_prob(post, post.mu) == pytest.approx(0.5, abs=1e-9)

    def test_monotonic_decreasing_in_bar(self):
        post = self._warm(0.20)
        assert nig_tail_prob(post, 0.10) > nig_tail_prob(post, 0.30)

    def test_high_confidence_when_well_above_bar(self):
        post = self._warm(0.30)  # bar 0.15 far below
        assert nig_tail_prob(post, 0.15) > 0.9

    def test_low_confidence_when_below_bar(self):
        post = self._warm(0.10)  # bar 0.15 above
        assert nig_tail_prob(post, 0.15) < 0.5

    def test_var_positive_when_warm(self):
        post = self._warm(0.20)
        assert nig_var_mu(post) > 0


class TestReconstruct:
    """The posterior is a PURE FOLD over the rounds SoT — no persisted state,
    so it self-heals and never drifts. rounds = (round_at, ic, n_observations)."""

    def test_empty_is_cold(self):
        res = reconstruct("equities", 0.139, [])
        assert res.rounds_seen == 0
        assert res.warm is False
        assert res.posterior.mu == pytest.approx(0.139)  # == prior

    def test_dedup_by_round_at(self):
        # tournament_round.py reruns can re-drive the same round_at; fold once.
        rounds = [("2026-05-01", 0.25, 100), ("2026-05-01", 0.25, 100)]
        deduped = reconstruct("equities", 0.10, rounds)
        once = reconstruct("equities", 0.10, [("2026-05-01", 0.25, 100)])
        assert deduped.rounds_seen == 1
        assert deduped.posterior.mu == pytest.approx(once.posterior.mu)

    def test_skips_none_ic(self):
        rounds = [("2026-05-01", None, 100), ("2026-05-08", 0.25, 100)]
        res = reconstruct("equities", 0.10, rounds)
        assert res.rounds_seen == 1  # the None round folded nothing

    def test_warm_after_min_rounds(self):
        rounds = [(f"2026-05-{d:02d}", 0.25, 100) for d in range(1, 5)]
        res = reconstruct("equities", 0.10, rounds)
        assert res.rounds_seen == 4
        assert res.warm is True

    def test_order_independent(self):
        rounds = [("2026-05-01", 0.20, 100), ("2026-05-08", 0.30, 100), ("2026-05-15", 0.10, 100)]
        a = reconstruct("equities", 0.10, rounds)
        b = reconstruct("equities", 0.10, list(reversed(rounds)))
        assert a.posterior.mu == pytest.approx(b.posterior.mu)

    def test_none_round_at_does_not_crash(self):
        # The pure core must not raise on a None/mixed round_at (the gate caller
        # is fail-soft, but defensive sort keeps the core total).
        rounds = [(None, 0.20, 100), ("2026-05-08", 0.30, 100)]
        res = reconstruct("equities", 0.10, rounds)
        assert res.rounds_seen == 2


class TestPosteriorConfidence:
    """The conjunctive gate's posterior floor: P(IC > bar) >= Šidák(p_family,
    n_active) when warm; defer (pass) when cold so the point check stands alone."""

    def _rounds(self, ic, k=8):
        return [(f"2026-{m:02d}-01", ic, 200) for m in range(1, k + 1)]

    def test_cold_defers_to_point_check(self):
        passes, p, reason = posterior_confidence("equities", 0.10, [], bar=0.16, n_active=1)
        assert passes is True
        assert math.isnan(p)
        assert "cold" in reason

    def test_warm_high_ic_passes(self):
        passes, p, _ = posterior_confidence(
            "equities", 0.10, self._rounds(0.30), bar=0.16, n_active=1
        )
        assert passes is True
        assert p > 0.9

    def test_warm_low_ic_rejected(self):
        passes, p, _ = posterior_confidence(
            "equities", 0.10, self._rounds(0.12), bar=0.16, n_active=1
        )
        assert passes is False
        assert p < 0.9

    def test_sidak_tightens_with_roster_size(self):
        # A challenger with high-but-not-certain confidence passes solo but
        # fails in a big roster (family-wise correction), mirroring DSR's
        # best-of-N penalty. Same posterior → same raw p; only the bar moves.
        rounds = self._rounds(0.20, k=30)  # comfortably above bar 0.16
        solo, p_solo, _ = posterior_confidence("equities", 0.10, rounds, bar=0.16, n_active=1)
        crowd, p_crowd, _ = posterior_confidence(
            "equities", 0.10, rounds, bar=0.16, n_active=10_000
        )
        assert p_solo == pytest.approx(p_crowd)  # same posterior, same raw p
        assert 0.90 <= p_solo < 0.99999  # in the band where Šidák bites
        assert solo is True  # clears the solo 0.90 bar
        assert crowd is False  # fails 1 - 0.1/10000 ≈ 0.99999
