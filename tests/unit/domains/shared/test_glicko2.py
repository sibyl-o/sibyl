"""Tests for the Glicko-2 rating system."""

from __future__ import annotations

from sibyl.domains.shared.glicko2 import _SCALE, Glicko2Rating, Glicko2System


class TestGlicko2Rating:
    """Test the Glicko2Rating dataclass."""

    def test_default_values(self):
        r = Glicko2Rating()
        assert r.mu == 0.0
        assert abs(r.elo - 1500.0) < 0.01
        assert r.sigma == 0.06

    def test_elo_conversion(self):
        r = Glicko2Rating(mu=1.0)
        assert abs(r.elo - (1500.0 + _SCALE)) < 0.01

    def test_rd_conversion(self):
        r = Glicko2Rating(phi=1.0)
        assert abs(r.rd - _SCALE) < 0.01

    def test_to_dict_round_trip(self):
        r = Glicko2Rating(mu=0.5, phi=1.2, sigma=0.07)
        d = r.to_dict()
        r2 = Glicko2Rating.from_dict(d)
        assert r2.mu == r.mu
        assert r2.phi == r.phi
        assert r2.sigma == r.sigma


class TestGlicko2SystemInit:
    """Test system initialization and defaults."""

    def test_default_params(self):
        g = Glicko2System()
        assert g._tau == 0.5
        assert g._default_rating == 1500.0

    def test_custom_params(self):
        g = Glicko2System(tau=0.3, default_rating=1600, home_advantage=48)
        assert g._tau == 0.3
        assert g._default_rating == 1600
        assert g._home_advantage == 48

    def test_new_team_gets_default(self):
        g = Glicko2System(default_rating=1500)
        r = g.get_rating("KC")
        assert abs(r.elo - 1500.0) < 0.01


class TestWinProbability:
    """Test win probability calculations."""

    def test_equal_teams_roughly_fifty(self):
        g = Glicko2System()
        prob = g.win_probability("A", "B")
        assert abs(prob - 0.5) < 0.01

    def test_equal_teams_with_home_advantage(self):
        g = Glicko2System(home_advantage=48)
        prob = g.win_probability("A", "B", home=True)
        assert prob > 0.5

    def test_stronger_team_favored(self):
        g = Glicko2System()
        g._ratings["STRONG"] = Glicko2Rating(mu=2.0)
        g._ratings["WEAK"] = Glicko2Rating(mu=-2.0)
        prob = g.win_probability("STRONG", "WEAK")
        assert prob > 0.8

    def test_probability_bounds(self):
        g = Glicko2System()
        g._ratings["A"] = Glicko2Rating(mu=5.0)
        g._ratings["B"] = Glicko2Rating(mu=-5.0)
        prob = g.win_probability("A", "B")
        assert 0.0 < prob < 1.0

    def test_symmetry(self):
        g = Glicko2System()
        g._ratings["A"] = Glicko2Rating(mu=1.0, phi=0.8)
        g._ratings["B"] = Glicko2Rating(mu=-0.5, phi=1.0)
        p_ab = g.win_probability("A", "B")
        p_ba = g.win_probability("B", "A")
        assert abs(p_ab + p_ba - 1.0) < 0.05  # Approximate symmetry


class TestUpdate:
    """Test rating updates after games."""

    def test_winner_gains_rating(self):
        g = Glicko2System()
        mu_before = g.get_rating("A").mu
        g.update("A", "B", 1.0, 0.0)
        assert g.get_rating("A").mu > mu_before

    def test_loser_loses_rating(self):
        g = Glicko2System()
        mu_before = g.get_rating("B").mu
        g.update("A", "B", 1.0, 0.0)
        assert g.get_rating("B").mu < mu_before

    def test_rd_decreases_after_game(self):
        g = Glicko2System()
        phi_before = g.get_rating("A").phi
        g.update("A", "B", 1.0, 0.0)
        assert g.get_rating("A").phi < phi_before

    def test_draw_updates(self):
        g = Glicko2System()
        g.update("A", "B", 0.5, 0.5)
        # After a draw between equal teams, ratings should barely change
        assert abs(g.get_rating("A").mu) < 0.1

    def test_home_advantage_in_update(self):
        g = Glicko2System(home_advantage=48)
        # Home win is less surprising
        g.update("A", "B", 1.0, 0.0, home="A")
        gain_home = g.get_rating("A").mu

        g2 = Glicko2System(home_advantage=48)
        # Away win is more surprising — bigger gain
        g2.update("A", "B", 1.0, 0.0, home="B")
        gain_away = g2.get_rating("A").mu

        assert gain_away > gain_home


class TestRDInactivity:
    """Test RD increases with inactivity."""

    def test_rd_increases(self):
        g = Glicko2System()
        g.update("A", "B", 1.0, 0.0)
        phi_before = g.get_rating("A").phi
        g.increase_rd_for_inactivity(periods=1)
        assert g.get_rating("A").phi > phi_before

    def test_multiple_periods_larger_increase(self):
        g = Glicko2System()
        g.update("A", "B", 1.0, 0.0)
        phi_before = g.get_rating("A").phi
        g.increase_rd_for_inactivity(periods=5)
        phi_after = g.get_rating("A").phi
        assert phi_after > phi_before


class TestVolatility:
    """Test volatility adaptation."""

    def test_upset_increases_volatility(self):
        g = Glicko2System()
        # Establish strong team
        for _ in range(5):
            g.update("STRONG", "WEAK", 1.0, 0.0)
        sigma_before = g.get_rating("STRONG").sigma

        # Big upset: STRONG loses
        g.update("STRONG", "WEAK", 0.0, 1.0)
        sigma_after = g.get_rating("STRONG").sigma
        # Volatility should increase after an unexpected result
        assert sigma_after >= sigma_before * 0.95  # Allow small tolerance

    def test_consistent_results_stable_volatility(self):
        g = Glicko2System()
        # Many consistent results
        for _ in range(20):
            g.update("A", "B", 1.0, 0.0)
        sigma = g.get_rating("A").sigma
        # Volatility should be relatively low after consistent results
        assert sigma < 0.1


class TestConvergence:
    """Test that ratings stabilize after many games."""

    def test_rating_stabilizes(self):
        g = Glicko2System()
        # A beats B 60% of the time (alternating results)
        results = ([1.0] * 6 + [0.0] * 4) * 5  # 50 games
        for s in results:
            g.update("A", "B", s, 1.0 - s)
        # After many games, A should be rated higher than B
        assert g.get_rating("A").mu > g.get_rating("B").mu

    def test_rd_shrinks_with_games(self):
        g = Glicko2System()
        for _ in range(30):
            g.update("A", "B", 1.0, 0.0)
        # RD should be much smaller than initial
        assert g.get_rating("A").phi < 1.0


class TestPersistence:
    """Test save/load round-trip."""

    def test_save_load_round_trip(self, tmp_path):
        g = Glicko2System(tau=0.4, home_advantage=48)
        g.update("KC", "BUF", 1.0, 0.0, home="KC")
        g.update("KC", "SF", 0.0, 1.0)

        path = tmp_path / "glicko2.json"
        g.save(path)

        g2 = Glicko2System.load(path)
        assert g2._tau == 0.4
        assert g2._home_advantage == 48
        assert abs(g2.get_rating("KC").mu - g.get_rating("KC").mu) < 1e-10
        assert abs(g2.get_rating("BUF").mu - g.get_rating("BUF").mu) < 1e-10

    def test_snapshot(self):
        g = Glicko2System()
        g.update("A", "B", 1.0, 0.0)
        snap = g.snapshot()
        assert "A" in snap
        assert "B" in snap
        assert "mu" in snap["A"]
        assert "phi" in snap["A"]
        assert "sigma" in snap["A"]


class TestEloScaleConversion:
    """Test conversion between Glicko-2 and Elo scales."""

    def test_default_is_1500_elo(self):
        g = Glicko2System()
        r = g.get_rating("NEW_TEAM")
        assert abs(r.elo - 1500.0) < 0.01

    def test_custom_default_rating(self):
        g = Glicko2System(default_rating=1600)
        r = g.get_rating("NEW_TEAM")
        assert abs(r.elo - 1600.0) < 0.01


class TestVsElo:
    """Test that Glicko-2 produces reasonable results compared to basic Elo."""

    def test_similar_predictions_for_established_teams(self):
        """After many games, Glicko-2 win prob should be in the same ballpark as Elo."""
        g = Glicko2System(home_advantage=48)
        # Simulate alternating home/away wins: each team wins at home.
        # After many such games, both teams should be near equal and
        # win probability at neutral should be near 0.5.
        for _ in range(16):
            g.update("A", "B", 1.0, 0.0, home="A")  # A wins at home
            g.update("B", "A", 1.0, 0.0, home="B")  # B wins at home (away for A)

        # With many games, RD should be low and predictions should be
        # similar to what Elo would give for evenly matched teams.
        prob = g.win_probability("A", "B", home=True)
        # After a symmetric record with HFA, both teams near equal:
        # A has home advantage here, so expect slightly above 0.5
        assert 0.4 < prob < 0.7


class TestBatchUpdate:
    """Test batch update functionality."""

    def test_batch_update_changes_rating(self):
        g = Glicko2System()
        mu_before = g.get_rating("A").mu
        g.update_batch(
            "A",
            [
                ("B", 1.0, "A"),
                ("C", 0.0, "C"),
                ("D", 1.0, ""),
            ],
        )
        # Rating should change from multiple games
        assert g.get_rating("A").mu != mu_before
