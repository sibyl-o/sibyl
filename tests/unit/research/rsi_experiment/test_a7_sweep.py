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
            "witness_min_worlds": 1,  # 4 toy worlds < the production floor of 8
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
        assert a1.n_secant_pairs > 0
        assert a1.s_upper_bound == a2.s_upper_bound
        assert a1.s_max_observed == a2.s_max_observed
        assert a1.verdict == a2.verdict

    def test_upper_bound_is_max_plus_per_axis_slack(self):
        a = self._run()
        assert a.s_upper_bound == pytest.approx(a.s_max_observed + a.slack_bits)
        assert a.slack_bits > 0
        assert a.lipschitz_observed == pytest.approx(max(a.lipschitz_axis_observed))
        assert a.cell_radius > 0

    def test_eleven_leg_stats_with_projection_legs(self):
        a = self._run()
        assert len(a.leg_stats) == 11
        assert "tau*" in a.leg_stats and "tau*_day" in a.leg_stats
        for stats in a.leg_stats.values():
            assert 0.0 <= stats["binding_share"] <= 1.0
            assert stats["variance"] >= 0.0
            assert len(stats["deciles"]) == 11
        # eval-grain: something binds at every eligible evaluation
        assert sum(s["binding_share_evals"] for s in a.leg_stats.values()) >= 1.0 - 1e-9

    def test_non_powerable_when_no_anchor_clears_the_bound(self):
        # anchors far above any achievable S; bucket edges shifted with them
        # so the span validation is satisfied while both anchors clear no UB
        from sibyl.research.rsi_experiment.a7_constants import A7_CONSTANTS

        a7c = dict(A7_CONSTANTS)
        a7c["bucket_edge_m3_bits"] = 100.0
        a7c["bucket_edge_m2_bits"] = 99.5
        from sibyl.research.rsi_experiment.a7_sweep import run_certified_sweep

        geom = _geom()
        a = run_certified_sweep(
            geom,
            _batch_from_geom(geom),
            base_seed=17,
            constants=_tiny_constants(plausible_bar_anchors=(99.0, 101.0)),
            a7_constants=a7c,
        )
        assert a.verdict == "non_powerable"
        assert all(not v["ub_clears"] for v in a.satisfiability.values())

    def test_witness_is_robust_share_not_lucky_max(self):
        a = self._run(plausible_bar_anchors=(-100.0, 0.0))
        # every eligible eval beats -100 → robust witness there
        assert a.satisfiability["abs_-100.00"]["witness_exists"] is True
        # the raw existential is published separately from the robust rule
        assert "lucky_max_exceeds" in a.satisfiability["abs_+0.00"]
        assert a.witness_stats["n_eligible_worlds"] >= 1

    def test_witness_min_worlds_blocks_thin_evidence(self):
        # production floor above the toy world count → NO robust witness
        # anywhere, even at a bar every evaluation clears (mutation pin on
        # the min-worlds conjunct)
        a = self._run(plausible_bar_anchors=(-100.0, 0.0), witness_min_worlds=50)
        assert all(not v["witness_exists"] for v in a.satisfiability.values())
        assert a.verdict != "satisfiable"

    def test_quantiles_are_diagnostics_never_bars(self):
        a = self._run()
        # re-adjudication №1: the decision family is the bucket edges only —
        # 0.0 is unreachable robustly under gate-null worlds and remains a
        # published diagnostic (witness_stats share_above), never a bar
        assert set(a.plausible_bars) == {"abs_-0.10", "abs_-0.01"}
        assert all(k.startswith("q") for k in a.sweep_s_quantiles)
        assert not any(k.startswith("q") for k in a.satisfiability)

    def test_anchor_family_validation_refuses_vacuous_configs(self):
        with pytest.raises(ValueError, match="empty"):
            self._run(plausible_bar_anchors=())
        # the floor is the m3 bucket edge (-0.01), not 0.0
        with pytest.raises(ValueError, match="span"):
            self._run(plausible_bar_anchors=(-0.5, -0.1))

    def test_zero_stays_a_published_diagnostic_never_a_bar(self):
        # round 26 (OpenAI/Kimi): ruling 2 removed 0.0 from the decision
        # family but it must remain in the witness diagnostics
        a = self._run()
        assert "abs_+0.00" not in a.satisfiability
        assert "abs_+0.00" in a.witness_stats["share_above_anchor"]

    def test_family_must_span_the_buckets(self):
        # a one-sided family (all anchors above the m2 edge) refuses
        with pytest.raises(ValueError, match="span"):
            self._run(plausible_bar_anchors=(-0.01,))

    def test_exempt_legs_must_belong_to_the_frozen_grid(self):
        with pytest.raises(ValueError, match="frozen"):
            self._run(overbinding_exempt_legs=("nonexistent",))

    def test_overbinding_exempts_the_raw_incumbent_leg(self):
        # re-adjudication №1 pin: with the cap forced to 0, every leg with
        # ANY point-grain binding is flagged EXCEPT the exempt τ=1.0 leg —
        # proving the scope reads the exemption, not a constant
        a = self._run(binding_share_cap=0.0)
        assert "1.0" not in a.over_binding_legs
        assert len(a.over_binding_legs) > 0  # other legs do get flagged
        # the exempt leg's share is still PUBLISHED
        assert "binding_share" in a.leg_stats["1.0"]

    def test_parallel_artifact_is_identical_to_serial(self):
        from sibyl.research.rsi_experiment.a7_sweep import run_certified_sweep

        geom = _geom()
        batch = _batch_from_geom(geom)
        kw = {"base_seed": 17, "constants": _tiny_constants()}
        a1 = run_certified_sweep(geom, batch, n_workers=1, **kw)
        a2 = run_certified_sweep(geom, batch, n_workers=2, **kw)
        assert a1 == a2  # frozen dataclass equality — the whole artifact

    def test_degeneracy_rule_fires_and_blocks_the_launch_verdict(self):
        # mutation-style: an absurd variance floor must flag every leg —
        # proving the rule reads the measured variances — AND the finding
        # must enter launch_blocked_by (round 21: published-but-ignored
        # degeneracy was the H1 class)
        a = self._run(degenerate_var_floor=1e9)
        assert set(a.degenerate_legs) == set(a.leg_stats.keys())
        assert "degenerate_legs" in a.launch_blocked_by
        assert a.verdict != "satisfiable"

    def test_method_names_the_freeze_constants(self):
        a = self._run()
        for key in (
            "lipschitz_safety_mult",
            "binding_share_cap",
            "degenerate_var_floor",
            "witness_world_share",
            "witness_min_worlds",
            "param_metric",
            "verdict_rule",
            "lipschitz_method",
            "gate_config_hash",
            "projection_cap_rule",
            "quantile_caveat",
        ):
            assert key in a.method


class TestVerdictRule:
    def _sat(self, witness, ub):
        return {"bar": 0.0, "witness_exists": witness, "ub_clears": ub}

    def test_satisfiable_requires_every_anchor(self):
        from sibyl.research.rsi_experiment.a7_sweep import _verdict

        assert _verdict({"a": self._sat(True, True), "b": self._sat(True, True)}, []) == (
            "satisfiable"
        )
        assert _verdict({"a": self._sat(True, True), "b": self._sat(False, True)}, []) == (
            "ridge_regime"
        )

    def test_non_powerable_requires_no_ub_clearance(self):
        from sibyl.research.rsi_experiment.a7_sweep import _verdict

        assert _verdict({"a": self._sat(False, False), "b": self._sat(False, False)}, []) == (
            "non_powerable"
        )
        assert _verdict({"a": self._sat(False, True), "b": self._sat(False, False)}, []) == (
            "ridge_regime"
        )

    def test_blocking_findings_downgrade_satisfiable(self):
        from sibyl.research.rsi_experiment.a7_sweep import _verdict

        table = {"a": self._sat(True, True)}
        assert _verdict(table, ["degenerate_legs"]) == "ridge_regime"
        assert _verdict(table, []) == "satisfiable"

    def test_empty_family_refuses(self):
        from sibyl.research.rsi_experiment.a7_sweep import _verdict

        with pytest.raises(ValueError, match="empty"):
            _verdict({}, [])
