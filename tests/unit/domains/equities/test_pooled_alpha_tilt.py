"""workstream-4: the rank-space sector-pooled alpha tilt in value_portfolio.

The tilt nudges the ranking toward names with a confident pooled-alpha posterior
in RANK space (unit-safe — never adds return-units to model scores), behind the
dark SIBYL_EQUITIES_SECTOR_POOLING flag, and is a no-op without a posterior.
"""

from __future__ import annotations

from sibyl.domains.equities.value_portfolio import (
    ValuePortfolioBuilder,
    ValuePortfolioConfig,
    _apply_pooled_alpha_tilt,
)


class TestTiltFunction:
    RANKED = [("A", 3.0), ("B", 2.0), ("C", 1.0)]

    def test_noop_without_posterior(self):
        assert _apply_pooled_alpha_tilt(self.RANKED, {}, strength=0.5) == self.RANKED
        assert _apply_pooled_alpha_tilt(self.RANKED, None, strength=0.5) == self.RANKED

    def test_noop_on_zero_confidence(self):
        pa = {"A": (0.0, 0.0), "B": (0.5, 0.0), "C": (0.9, 0.0)}
        assert _apply_pooled_alpha_tilt(self.RANKED, pa, strength=1.0) == self.RANKED

    def test_promotes_confident_high_alpha(self):
        # C is last by model score but has the highest, most-confident prior.
        pa = {"A": (0.0, 1.0), "B": (0.0, 1.0), "C": (0.10, 1.0)}
        out = [t for t, _ in _apply_pooled_alpha_tilt(self.RANKED, pa, strength=1.0)]
        assert out[0] == "C"  # full-strength tilt moves C to the top

    def test_preserves_scores(self):
        pa = {"C": (0.10, 1.0)}
        out = dict(_apply_pooled_alpha_tilt(self.RANKED, pa, strength=1.0))
        assert out == {"A": 3.0, "B": 2.0, "C": 1.0}  # scores intact, only order changed


class TestBuildGating:
    SCORES = {"A": 3.0, "B": 2.0, "C": 1.0}
    SECTORS = {"A": "Tech", "B": "Fin", "C": "Health"}
    # C has a confident high pooled alpha; A/B neutral.
    POOLED = {"A": (0.0, 1.0), "B": (0.0, 1.0), "C": (0.20, 1.0)}

    def _cfg(self):
        return ValuePortfolioConfig(n_positions=2, pooling_strength=1.0)

    def test_flag_off_is_byte_identical(self, monkeypatch):
        monkeypatch.delenv("SIBYL_EQUITIES_SECTOR_POOLING", raising=False)
        pf = ValuePortfolioBuilder(self._cfg()).build(
            self.SCORES, sector_map=self.SECTORS, pooled_alpha=self.POOLED
        )
        # Top-2 by model score → A and B; the posterior is ignored when off.
        assert set(pf.holdings) == {"A", "B"}

    def test_flag_on_tilts_selection(self, monkeypatch):
        monkeypatch.setenv("SIBYL_EQUITIES_SECTOR_POOLING", "1")
        pf = ValuePortfolioBuilder(self._cfg()).build(
            self.SCORES, sector_map=self.SECTORS, pooled_alpha=self.POOLED
        )
        # C's confident alpha promotes it into the top-2, displacing B.
        assert "C" in pf.holdings
        assert set(pf.holdings) == {"C", "A"}

    def test_flag_on_without_posterior_is_noop(self, monkeypatch):
        monkeypatch.setenv("SIBYL_EQUITIES_SECTOR_POOLING", "1")
        pf = ValuePortfolioBuilder(self._cfg()).build(self.SCORES, sector_map=self.SECTORS)
        assert set(pf.holdings) == {"A", "B"}  # no posterior → unchanged
