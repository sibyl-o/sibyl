"""Tests for Hawkes point process team ranking model."""

from __future__ import annotations

import math

import numpy as np
import pytest

from sibyl.domains.shared.point_process_ranking import (
    PointProcessConfig,
    PointProcessRankingModel,
)

# ── Config tests ──────────────────────────────────────────────────────


class TestPointProcessConfig:
    def test_defaults(self):
        cfg = PointProcessConfig()
        assert cfg.decay_rate == 0.05
        assert cfg.baseline_intensity == 0.5
        assert cfg.excitation_strength == 0.03
        assert cfg.max_history == 100
        assert cfg.branching_ratio_cap == 0.9

    def test_custom_values(self):
        cfg = PointProcessConfig(
            decay_rate=0.1,
            baseline_intensity=1.0,
            excitation_strength=0.05,
            max_history=50,
            branching_ratio_cap=0.8,
        )
        assert cfg.decay_rate == 0.1
        assert cfg.baseline_intensity == 1.0
        assert cfg.excitation_strength == 0.05
        assert cfg.max_history == 50
        assert cfg.branching_ratio_cap == 0.8

    def test_frozen_dataclass(self):
        cfg = PointProcessConfig()
        with pytest.raises(AttributeError):
            cfg.decay_rate = 0.1  # type: ignore[misc]

    def test_invalid_decay_rate(self):
        with pytest.raises(ValueError, match="decay_rate must be positive"):
            PointProcessConfig(decay_rate=0.0)
        with pytest.raises(ValueError, match="decay_rate must be positive"):
            PointProcessConfig(decay_rate=-1.0)

    def test_invalid_baseline_intensity(self):
        with pytest.raises(
            ValueError, match="baseline_intensity must be non-negative"
        ):
            PointProcessConfig(baseline_intensity=-0.1)

    def test_invalid_excitation_strength(self):
        with pytest.raises(
            ValueError, match="excitation_strength must be non-negative"
        ):
            PointProcessConfig(excitation_strength=-0.01)

    def test_invalid_max_history(self):
        with pytest.raises(ValueError, match="max_history must be >= 1"):
            PointProcessConfig(max_history=0)

    def test_invalid_branching_ratio_cap(self):
        with pytest.raises(
            ValueError, match="branching_ratio_cap must be in"
        ):
            PointProcessConfig(branching_ratio_cap=0.0)
        with pytest.raises(
            ValueError, match="branching_ratio_cap must be in"
        ):
            PointProcessConfig(branching_ratio_cap=1.5)


# ── Model tests ───────────────────────────────────────────────────────


class TestPointProcessRankingModel:
    def test_init_default_config(self):
        model = PointProcessRankingModel()
        assert model.config == PointProcessConfig()
        assert model.teams == []

    def test_init_custom_config(self):
        cfg = PointProcessConfig(decay_rate=0.1)
        model = PointProcessRankingModel(config=cfg)
        assert model.config.decay_rate == 0.1

    def test_fit_empty_events(self):
        model = PointProcessRankingModel()
        model.fit([])
        assert model.teams == []

    def test_fit_stores_teams(self):
        model = PointProcessRankingModel()
        events = [
            {"team": "A", "timestamp": 1.0, "outcome": 1},
            {"team": "B", "timestamp": 2.0, "outcome": 0},
        ]
        model.fit(events)
        assert sorted(model.teams) == ["A", "B"]

    def test_fit_overwrites_previous(self):
        model = PointProcessRankingModel()
        model.fit([{"team": "A", "timestamp": 1.0, "outcome": 1}])
        assert model.teams == ["A"]
        model.fit([{"team": "B", "timestamp": 1.0, "outcome": 1}])
        assert model.teams == ["B"]


# ── Intensity tests ───────────────────────────────────────────────────


class TestIntensity:
    def test_no_events_returns_baseline(self):
        cfg = PointProcessConfig(baseline_intensity=0.5)
        model = PointProcessRankingModel(config=cfg)
        model.fit([])
        assert model.intensity("UNKNOWN", 10.0) == 0.5

    def test_unknown_team_returns_baseline(self):
        model = PointProcessRankingModel()
        model.fit([{"team": "A", "timestamp": 1.0, "outcome": 1}])
        assert model.intensity("B", 5.0) == model.config.baseline_intensity

    def test_recent_wins_increase_intensity(self):
        cfg = PointProcessConfig(
            decay_rate=0.05,
            baseline_intensity=0.5,
            excitation_strength=0.03,
        )
        model = PointProcessRankingModel(config=cfg)
        events = [
            {"team": "KC", "timestamp": 1.0, "outcome": 1},
            {"team": "KC", "timestamp": 2.0, "outcome": 1},
            {"team": "KC", "timestamp": 3.0, "outcome": 1},
        ]
        model.fit(events)
        intensity = model.intensity("KC", 3.5)
        assert intensity > cfg.baseline_intensity

    def test_losses_do_not_increase_intensity(self):
        cfg = PointProcessConfig(baseline_intensity=0.5)
        model = PointProcessRankingModel(config=cfg)
        events = [
            {"team": "A", "timestamp": 1.0, "outcome": 0},
            {"team": "A", "timestamp": 2.0, "outcome": 0},
            {"team": "A", "timestamp": 3.0, "outcome": 0},
        ]
        model.fit(events)
        assert model.intensity("A", 4.0) == cfg.baseline_intensity

    def test_intensity_at_time_before_events(self):
        """Intensity before any event should be baseline."""
        model = PointProcessRankingModel()
        model.fit([{"team": "A", "timestamp": 10.0, "outcome": 1}])
        assert model.intensity("A", 5.0) == model.config.baseline_intensity

    def test_single_win_intensity(self):
        """One win should add exactly alpha * exp(-beta * dt) excitation."""
        cfg = PointProcessConfig(
            decay_rate=0.1,
            baseline_intensity=1.0,
            excitation_strength=0.05,
        )
        model = PointProcessRankingModel(config=cfg)
        model.fit([{"team": "A", "timestamp": 0.0, "outcome": 1}])

        t = 5.0
        expected = 1.0 + 0.05 * math.exp(-0.1 * 5.0)
        actual = model.intensity("A", t)
        assert abs(actual - expected) < 1e-10


# ── Excitation decay tests ────────────────────────────────────────────


class TestExcitationDecay:
    def test_excitation_decays_over_time(self):
        cfg = PointProcessConfig(
            decay_rate=0.1, baseline_intensity=0.5, excitation_strength=0.05
        )
        model = PointProcessRankingModel(config=cfg)
        model.fit([{"team": "A", "timestamp": 0.0, "outcome": 1}])

        exc_near = model.excitation("A", 1.0)
        exc_mid = model.excitation("A", 10.0)
        exc_far = model.excitation("A", 100.0)

        assert exc_near > exc_mid > exc_far > 0

    def test_very_old_wins_negligible_excitation(self):
        cfg = PointProcessConfig(
            decay_rate=0.1, baseline_intensity=0.5, excitation_strength=0.05
        )
        model = PointProcessRankingModel(config=cfg)
        model.fit([{"team": "A", "timestamp": 0.0, "outcome": 1}])

        # At t=1000, exp(-0.1 * 1000) is effectively zero
        exc = model.excitation("A", 1000.0)
        assert exc < 1e-10

    def test_excitation_nonnegative(self):
        model = PointProcessRankingModel()
        model.fit([{"team": "A", "timestamp": 5.0, "outcome": 1}])
        # Before the event
        assert model.excitation("A", 3.0) == 0.0
        # After the event
        assert model.excitation("A", 10.0) >= 0.0


# ── Branching ratio tests ────────────────────────────────────────────


class TestBranchingRatio:
    def test_branching_ratio_below_one(self):
        model = PointProcessRankingModel()
        model.fit([{"team": "A", "timestamp": 1.0, "outcome": 1}])
        assert model.branching_ratio("A") < 1.0

    def test_branching_ratio_capped(self):
        """High alpha should be capped so alpha/beta < cap."""
        cfg = PointProcessConfig(
            decay_rate=0.01,
            excitation_strength=0.5,  # alpha/beta = 50, way over cap
            branching_ratio_cap=0.9,
        )
        model = PointProcessRankingModel(config=cfg)
        model.fit([{"team": "A", "timestamp": 1.0, "outcome": 1}])
        assert model.branching_ratio("A") <= cfg.branching_ratio_cap

    def test_default_branching_ratio(self):
        """With defaults, alpha/beta = 0.03/0.05 = 0.6."""
        model = PointProcessRankingModel()
        expected = 0.03 / 0.05
        assert abs(model.branching_ratio("A") - expected) < 1e-10

    def test_branching_ratio_stability(self):
        """All teams should have branching ratio < 1 for stationarity."""
        model = PointProcessRankingModel()
        events = [
            {"team": t, "timestamp": float(i), "outcome": 1}
            for i, t in enumerate(["A", "B", "C", "D", "E"])
        ]
        model.fit(events)
        for team in ["A", "B", "C", "D", "E"]:
            assert model.branching_ratio(team) < 1.0


# ── Ranking tests ─────────────────────────────────────────────────────


class TestRanking:
    def test_single_team(self):
        model = PointProcessRankingModel()
        model.fit([{"team": "A", "timestamp": 1.0, "outcome": 1}])
        rankings = model.rank(["A"], as_of=2.0)
        assert len(rankings) == 1
        assert rankings[0].team == "A"

    def test_rankings_ordered_by_intensity(self):
        cfg = PointProcessConfig(
            decay_rate=0.05,
            baseline_intensity=0.5,
            excitation_strength=0.03,
        )
        model = PointProcessRankingModel(config=cfg)
        events = [
            # Team A: 3 recent wins
            {"team": "A", "timestamp": 8.0, "outcome": 1},
            {"team": "A", "timestamp": 9.0, "outcome": 1},
            {"team": "A", "timestamp": 10.0, "outcome": 1},
            # Team B: 1 recent win
            {"team": "B", "timestamp": 9.0, "outcome": 1},
            # Team C: no wins
            {"team": "C", "timestamp": 5.0, "outcome": 0},
        ]
        model.fit(events)
        rankings = model.rank(["A", "B", "C"], as_of=11.0)

        assert rankings[0].team == "A"
        assert rankings[1].team == "B"
        assert rankings[2].team == "C"

    def test_winning_team_ranked_higher_than_losing(self):
        model = PointProcessRankingModel()
        events = [
            {"team": "WINNER", "timestamp": 1.0, "outcome": 1},
            {"team": "WINNER", "timestamp": 2.0, "outcome": 1},
            {"team": "LOSER", "timestamp": 1.0, "outcome": 0},
            {"team": "LOSER", "timestamp": 2.0, "outcome": 0},
        ]
        model.fit(events)
        rankings = model.rank(["WINNER", "LOSER"], as_of=3.0)
        assert rankings[0].team == "WINNER"
        assert rankings[0].intensity > rankings[1].intensity

    def test_all_teams_same_history_similar_intensities(self):
        model = PointProcessRankingModel()
        events = [
            {"team": "A", "timestamp": 1.0, "outcome": 1},
            {"team": "B", "timestamp": 1.0, "outcome": 1},
            {"team": "C", "timestamp": 1.0, "outcome": 1},
        ]
        model.fit(events)
        rankings = model.rank(["A", "B", "C"], as_of=5.0)

        intensities = [r.intensity for r in rankings]
        assert all(
            abs(intensities[i] - intensities[0]) < 1e-10
            for i in range(len(intensities))
        )

    def test_ranking_dataclass_fields(self):
        model = PointProcessRankingModel()
        model.fit([{"team": "X", "timestamp": 1.0, "outcome": 1}])
        rankings = model.rank(["X"], as_of=2.0)
        r = rankings[0]

        assert r.team == "X"
        assert r.baseline == model.config.baseline_intensity
        assert r.excitation >= 0
        assert r.intensity == r.baseline + r.excitation
        assert r.rank_score == r.intensity
        assert r.branching_ratio < 1.0

    def test_rank_unknown_teams(self):
        """Unknown teams should get baseline intensity."""
        model = PointProcessRankingModel()
        model.fit([{"team": "A", "timestamp": 1.0, "outcome": 1}])
        rankings = model.rank(["A", "UNKNOWN"], as_of=2.0)
        assert rankings[-1].team == "UNKNOWN"
        assert rankings[-1].intensity == model.config.baseline_intensity

    def test_rank_empty_team_list(self):
        model = PointProcessRankingModel()
        model.fit([{"team": "A", "timestamp": 1.0, "outcome": 1}])
        rankings = model.rank([], as_of=2.0)
        assert rankings == []


# ── Max history tests ─────────────────────────────────────────────────


class TestMaxHistory:
    def test_max_history_truncation(self):
        cfg = PointProcessConfig(max_history=5)
        model = PointProcessRankingModel(config=cfg)
        # 10 wins, but max_history=5 so only last 5 matter
        events = [
            {"team": "A", "timestamp": float(i), "outcome": 1}
            for i in range(10)
        ]
        model.fit(events)
        # Should have exactly 5 win times
        assert len(model._win_times["A"]) == 5
        # Should keep the most recent (timestamps 5-9)
        np.testing.assert_array_equal(
            model._win_times["A"], [5.0, 6.0, 7.0, 8.0, 9.0]
        )


# ── Persistence tests ────────────────────────────────────────────────


class TestPersistence:
    def test_snapshot_roundtrip(self):
        model = PointProcessRankingModel()
        events = [
            {"team": "A", "timestamp": 1.0, "outcome": 1},
            {"team": "A", "timestamp": 2.0, "outcome": 0},
            {"team": "B", "timestamp": 1.5, "outcome": 1},
        ]
        model.fit(events)

        snap = model.snapshot()
        assert "config" in snap
        assert "teams" in snap
        assert snap["teams"]["A"]["n_wins"] == 1
        assert snap["teams"]["B"]["n_wins"] == 1

    def test_save_load_roundtrip(self, tmp_path):
        cfg = PointProcessConfig(
            decay_rate=0.1,
            baseline_intensity=0.8,
            excitation_strength=0.04,
        )
        model = PointProcessRankingModel(config=cfg)
        events = [
            {"team": "KC", "timestamp": 1.0, "outcome": 1},
            {"team": "KC", "timestamp": 3.0, "outcome": 1},
            {"team": "BUF", "timestamp": 2.0, "outcome": 1},
        ]
        model.fit(events)

        path = tmp_path / "rankings.json"
        model.save(path)

        loaded = PointProcessRankingModel.load(path)
        assert loaded.config.decay_rate == cfg.decay_rate
        assert loaded.config.baseline_intensity == cfg.baseline_intensity

        # Intensities should match
        t = 5.0
        assert abs(
            model.intensity("KC", t) - loaded.intensity("KC", t)
        ) < 1e-10
        assert abs(
            model.intensity("BUF", t) - loaded.intensity("BUF", t)
        ) < 1e-10
