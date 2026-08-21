"""P-A7-6a pins: the certified pre-launch sweep (§2.3.4) + leg-degeneracy
artifact (§2.1) — block-world grid evaluation through the REAL frozen
gate, certified upper bound arithmetic, plausible-bar family verdicts,
per-leg D_ℓ statistics with the f-reference degeneracy rules.
"""

from __future__ import annotations

import random

import numpy as np
import pytest


def _geom(n_events=6, k=4, seed=5):
    from sibyl.research.rsi_experiment.generators import FittedGeometry

    rng = random.Random(seed)
    mus, sigmas, lo, hi = [], [], [], []
    for _ in range(n_events):
        mu, s = 11.0 + rng.gauss(0, 0.01), 0.004 + 0.001 * rng.random()
        edges = np.linspace(mu - 2.5 * s, mu + 2.5 * s, k - 1)
        mus.append(mu)
        sigmas.append(s)
        lo.append(np.concatenate([[-np.inf], edges]))
        hi.append(np.concatenate([edges, [np.inf]]))
    return FittedGeometry(mus, sigmas, lo, hi)


def _batch_from_geom(geom):
    from sibyl.research.rsi_experiment.gate import EventBatch
    from sibyl.research.rsi_experiment.generators import _t_family_ladder

    rng = random.Random(7)
    ladders, realized, days = [], [], []
    for i in range(len(geom.mus)):
        lad = _t_family_ladder(geom, i, nu=25.0, scale_mult=1.0 + 0.02 * rng.random(), shift=0.0)
        ladders.append(np.asarray(lad))
        realized.append(rng.randrange(len(lad)))
        days.append(i % 2)
    return EventBatch(ladders, realized, days)


def _tiny_constants(**over):
    from sibyl.research.rsi_experiment.a7_sweep import A7_SWEEP_CONSTANTS

    c = dict(A7_SWEEP_CONSTANTS)
    c.update(
        {
            "grid_points_nu": 3,
            "grid_points_scale": 3,
            "grid_points_shift": 3,
            "n_block_worlds": 4,
        }
    )
    c.update(over)
    return c


class TestCertifiedSweep:
    def _run(self, **over):
        from sibyl.research.rsi_experiment.a7_sweep import run_certified_sweep

        geom = _geom()
        return run_certified_sweep(
            geom, _batch_from_geom(geom), base_seed=17, constants=_tiny_constants(**over)
        )

    def test_artifact_shape_and_determinism(self):
        a1 = self._run()
        a2 = self._run()
        assert a1.grid_shape == (3, 3, 3)
        assert a1.n_worlds == 4
        assert a1.n_eligible > 0
        assert a1.s_upper_bound == a2.s_upper_bound
        assert a1.s_max_observed == a2.s_max_observed
        assert a1.verdict == a2.verdict

    def test_upper_bound_dominates_observed_max(self):
        a = self._run()
        assert a.s_upper_bound > a.s_max_observed
        assert a.lipschitz_certified == pytest.approx(
            a.lipschitz_observed * a.method["lipschitz_safety_mult"]
        )
        assert a.cell_radius > 0

    def test_eleven_leg_stats_with_projection_legs(self):
        a = self._run()
        assert len(a.leg_stats) == 11
        assert "tau*" in a.leg_stats and "tau*_day" in a.leg_stats
        for stats in a.leg_stats.values():
            assert 0.0 <= stats["binding_share"] <= 1.0
            assert stats["variance"] >= 0.0
        # something must bind at every eligible point
        assert sum(s["binding_share"] for s in a.leg_stats.values()) >= 1.0 - 1e-9

    def test_non_powerable_when_every_bar_clears_the_bound(self):
        # anchors far above any achievable S and no quantile bars → the
        # certified bound clears nothing → non-powerable, pre-launch
        a = self._run(plausible_bar_quantiles=(), plausible_bar_anchors=(100.0,))
        assert a.verdict == "non_powerable"
        assert all(not v["ub_clears"] for v in a.satisfiability.values())

    def test_satisfiable_when_witness_exceeds_every_bar(self):
        a = self._run(plausible_bar_quantiles=(), plausible_bar_anchors=(-100.0,))
        assert a.verdict == "satisfiable"
        assert all(v["witness_exists"] for v in a.satisfiability.values())

    def test_degeneracy_rule_fires_on_forced_floor(self):
        # mutation-style: an absurd variance floor must flag every leg —
        # proving the rule reads the measured variances, not a constant
        a = self._run(degenerate_var_floor=1e9)
        assert set(a.degenerate_legs) == set(a.leg_stats.keys())

    def test_method_names_the_freeze_constants(self):
        a = self._run()
        for key in (
            "lipschitz_safety_mult",
            "binding_share_cap",
            "degenerate_var_floor",
            "param_metric",
            "verdict_rule",
            "lipschitz_method",
        ):
            assert key in a.method
