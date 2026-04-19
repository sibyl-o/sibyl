"""Tests for NHL playoff Monte Carlo futures model."""

from __future__ import annotations

import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.nhl.futures import (
    NHLFuturesModel,
    PlayoffBracket,
    PlayoffSimulator,
)
from sibyl.domains.nhl.futures.simulator import _bo7_win_prob, _series_win_probability
from sibyl.domains.nhl.ratings import NHLEloRatings


@pytest.fixture
def ratings():
    r = NHLEloRatings()
    # 4 strong teams (1700), 4 mid (1500), 8 weak (1300)
    for t in ("TB", "CAR", "COL", "EDM"):
        r.set_rating(t, 1700.0)
    for t in ("BUF", "WSH", "MIN", "VGK"):
        r.set_rating(t, 1500.0)
    for t in ("BOS", "NYR", "DAL", "LA", "OTT", "PHI", "WPG", "CGY"):
        r.set_rating(t, 1300.0)
    return r


@pytest.fixture
def sim(ratings):
    return PlayoffSimulator.from_team_seeds(
        ratings,
        atlantic=("TB", "BUF", "OTT", "BOS"),
        metropolitan=("CAR", "WSH", "NYR", "PHI"),
        central=("COL", "MIN", "DAL", "WPG"),
        pacific=("EDM", "VGK", "LA", "CGY"),
        n_sims=2000,
        seed=7,
    )


class TestBracket:
    def test_all_teams_returns_16(self):
        b = PlayoffBracket(
            ("A", "B", "C", "D"), ("E", "F", "G", "H"),
            ("I", "J", "K", "L"), ("M", "N", "O", "P"),
        )
        assert len(b.all_teams()) == 16

    def test_conference_lookup(self):
        b = PlayoffBracket(
            ("A", "B", "C", "D"), ("E", "F", "G", "H"),
            ("I", "J", "K", "L"), ("M", "N", "O", "P"),
        )
        assert b.conference("A") == "E"
        assert b.conference("F") == "E"
        assert b.conference("I") == "W"
        assert b.conference("P") == "W"
        with pytest.raises(ValueError):
            b.conference("ZZZ")

    def test_division_lookup(self):
        b = PlayoffBracket(
            ("A", "B", "C", "D"), ("E", "F", "G", "H"),
            ("I", "J", "K", "L"), ("M", "N", "O", "P"),
        )
        assert b.division("A") == "ATL"
        assert b.division("E") == "MET"
        assert b.division("I") == "CEN"
        assert b.division("M") == "PAC"


class TestBo7WinProb:
    def test_50_50_per_game(self):
        # P(win series | p=0.5) should be 0.5 by symmetry
        assert abs(_bo7_win_prob(0.5) - 0.5) < 1e-9

    def test_strong_favorite(self):
        # P(win series | p=0.7) should be substantially higher than 0.7
        # (best-of-7 amplifies edge)
        assert _bo7_win_prob(0.7) > 0.8

    def test_weak_underdog(self):
        # Symmetry: P(win | p) + P(win | 1-p) = 1
        for p in (0.3, 0.4, 0.55, 0.65):
            assert abs(_bo7_win_prob(p) + _bo7_win_prob(1 - p) - 1.0) < 1e-9

    def test_certain_outcomes(self):
        assert _bo7_win_prob(1.0) == 1.0
        assert _bo7_win_prob(0.0) == 0.0


class TestSimulator:
    def test_simulate_returns_results(self, sim):
        r = sim.simulate()
        assert r.n_sims == 2000
        # All 16 teams should have a cup-champion entry (even if 0)
        assert sum(r.cup_champion.values()) == pytest.approx(1.0, abs=0.001)
        # Two conference winners summed = 2.0 (one per simulation per conf, two confs)
        assert sum(r.conference_winner.values()) == pytest.approx(2.0, abs=0.001)
        # Four division winners summed = 4.0
        assert sum(r.division_winner.values()) == pytest.approx(4.0, abs=0.001)

    def test_strong_teams_dominate(self, sim):
        r = sim.simulate()
        # The 4 strong teams (TB, CAR, COL, EDM) should account for the
        # vast majority of cup wins.
        strong_share = sum(
            r.cup_champion.get(t, 0) for t in ("TB", "CAR", "COL", "EDM")
        )
        assert strong_share > 0.85

    def test_seed_reproducibility(self, ratings):
        sim1 = PlayoffSimulator.from_team_seeds(
            ratings, ("A", "B", "C", "D"), ("E", "F", "G", "H"),
            ("I", "J", "K", "L"), ("M", "N", "O", "P"),
            n_sims=500, seed=1,
        )
        # Use real teams to avoid unknown-rating defaults dominating
        sim_a = PlayoffSimulator.from_team_seeds(
            ratings, ("TB", "BUF", "OTT", "BOS"), ("CAR", "WSH", "NYR", "PHI"),
            ("COL", "MIN", "DAL", "WPG"), ("EDM", "VGK", "LA", "CGY"),
            n_sims=500, seed=99,
        )
        sim_b = PlayoffSimulator.from_team_seeds(
            ratings, ("TB", "BUF", "OTT", "BOS"), ("CAR", "WSH", "NYR", "PHI"),
            ("COL", "MIN", "DAL", "WPG"), ("EDM", "VGK", "LA", "CGY"),
            n_sims=500, seed=99,
        )
        assert sim_a.simulate().cup_champion == sim_b.simulate().cup_champion


class TestSeriesWinProbability:
    def test_higher_seed_advantage(self, ratings):
        # COL (1700) vs WPG (1300) — COL should win series ~95%+
        p = _series_win_probability(ratings, "COL", "WPG")
        assert p > 0.9

    def test_close_matchup(self, ratings):
        # TB (1700) vs CAR (1700) — both strong, p should be ~50-55%
        # (slight edge to higher seed via SERIES_HFA bias)
        p = _series_win_probability(ratings, "TB", "CAR")
        assert 0.5 <= p <= 0.6


class TestNHLFuturesModel:
    @pytest.fixture
    def model(self, sim):
        m = NHLFuturesModel(simulator=sim)
        m.load()
        return m

    def test_load_runs_simulation(self, sim):
        m = NHLFuturesModel(simulator=sim)
        assert not m.is_loaded
        m.load()
        assert m.is_loaded

    def test_unload_clears(self, model):
        model.unload()
        assert not model.is_loaded

    def test_predict_cup_known_team(self, model):
        meta = ContractMetadata(domain="nhl", contract_type="futures", raw_id="test")
        p = model.predict("KXNHL-26-COL", meta)
        # COL is a strong team (rating 1700) in the strong division —
        # should win Cup with non-trivial probability.
        assert 0.05 < p < 0.5

    def test_predict_cup_unknown_team_returns_zero(self, model):
        meta = ContractMetadata(domain="nhl", contract_type="futures", raw_id="test")
        # A team not in the bracket should get 0 probability (didn't reach playoffs)
        p = model.predict("KXNHL-26-XYZ", meta)
        assert p == 0.0

    def test_predict_division(self, model):
        meta = ContractMetadata(domain="nhl", contract_type="futures", raw_id="test")
        # COL is in CEN division — should have high P(div winner)
        p = model.predict("KXNHL-26-DIV-CEN-COL", meta)
        assert p > 0.4

    def test_predict_conference(self, model):
        meta = ContractMetadata(domain="nhl", contract_type="futures", raw_id="test")
        # COL is W conference — should have high P(west winner)
        p = model.predict("KXNHL-26-CONF-W-COL", meta)
        assert p > 0.3

    def test_predict_full_returns_diagnostics(self, model):
        meta = ContractMetadata(domain="nhl", contract_type="futures", raw_id="test")
        out = model.predict_full("KXNHL-26-COL", meta)
        assert out["model_type"] == "futures_cup"
        assert out["team"] == "COL"
        assert out["n_sims"] == 2000
        assert 0 <= out["confidence"] <= 1.0

    def test_predict_unknown_pattern_neutral(self, model):
        meta = ContractMetadata(domain="nhl", contract_type="futures", raw_id="test")
        out = model.predict_full("RANDOM-CONTRACT-ID", meta)
        assert out["probability"] == 0.5
        assert out["confidence"] == 0.0
        assert out["model_type"] == "futures_unknown"
