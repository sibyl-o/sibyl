"""Stage 3d: per-domain Tournament subclass smoke tests.

For each new Tournament subclass, verify:
1. Default constructor produces the expected ``domain`` field.
2. Default ``baseline_ic`` matches the documented value.
3. State path defaults to ``data/research/tournament_state_{domain}.json``.
4. Subclass IS a ``Tournament`` (so the registry can hold it as type[Tournament]).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from sibyl.research.tournament import (
    CryptoTournament,
    EconomicsTournament,
    EquityTournament,
    MLBTournament,
    NFLTournament,
    NHLTournament,
    Tournament,
    WeatherTournament,
)

# (subclass, expected_domain, expected_baseline_ic, expected_state_path_suffix)
#
# `expected_baseline_ic` is None where the bar is RESOLVED rather than declared.
# Equities read 0.139 here for four weeks after ADR-028 retired that measurement,
# and this table is why it could not have been noticed: the test pinned the
# literal, so the fossil was not merely un-checked, it was HELD IN PLACE by a
# passing assertion. Provenance is asserted in
# tests/unit/research/test_tournament_bar_provenance.py instead.
#
# NO_FALLBACK marks a domain with no static bar at all: weather-venue-bar-v1 dropped
# weather's 0.80, which came from the retired jsonl label regime.
NO_FALLBACK = object()
DOMAIN_CASES = [
    (EquityTournament, "equities", None, "tournament_state.json"),
    (CryptoTournament, "crypto", 0.75, "tournament_state_crypto.json"),
    (NFLTournament, "nfl", 0.636, "tournament_state_nfl.json"),  # ADR-024 honest LF-v4 bar
    (MLBTournament, "mlb", 0.55, "tournament_state_mlb.json"),
    (NHLTournament, "nhl", 0.55, "tournament_state_nhl.json"),
    # The paired-gate epoch file since RSI PR-3b; the legacy tournament_state_weather.json
    # was scored on our own settler's labels, ..._venue_v1.json on the cell-mean rule, and
    # ..._venue_v2.json judged under v2 (see tournament.WEATHER_VENUE_STATE_PATH).
    (WeatherTournament, "weather", NO_FALLBACK, "tournament_state_weather_venue_v3.json"),
    (EconomicsTournament, "economics", 0.65, "tournament_state_economics.json"),
]


@pytest.mark.parametrize("cls,domain,baseline,suffix", DOMAIN_CASES)
class TestSubclassDefaults:
    def test_default_domain(self, cls, domain, baseline, suffix):
        t = cls()
        assert t.domain == domain

    def test_default_baseline_ic(self, cls, domain, baseline, suffix):
        t = cls()
        if baseline is NO_FALLBACK:
            assert t.baseline_ic is None
            assert t.STATIC_BASELINE_RELIABLE is False
            return
        if baseline is None:
            # Resolved from model metadata, not declared here. Pinning a number
            # for this domain is what made the retired bar invisible; assert the
            # PROPERTY (a bar with provenance) and leave the value to the
            # provenance suite, which checks it against metadata.json.
            assert t.baseline_ic is not None
            assert t.STATIC_BASELINE_RELIABLE is True
            return
        assert t.baseline_ic == pytest.approx(baseline)

    def test_default_state_path(self, cls, domain, baseline, suffix):
        t = cls()
        assert str(t.state_path).endswith(suffix)

    def test_inherits_from_tournament_base(self, cls, domain, baseline, suffix):
        t = cls()
        assert isinstance(t, Tournament)


class TestPromotionDeltas:
    """Spot-check the promotion deltas — Brier domains should mostly use
    0.005 (tighter than equities' 0.01 because Brier is more stable)."""

    def test_equities_uses_wider_delta(self):
        assert EquityTournament().promotion_ic_delta == pytest.approx(0.01)

    def test_brier_domains_tighter_than_equities(self):
        for cls in (
            CryptoTournament,
            NFLTournament,
            MLBTournament,
            NHLTournament,
            EconomicsTournament,
        ):
            t = cls()
            assert t.promotion_ic_delta < 0.01, f"{cls.__name__} delta too wide"

    def test_weather_delta_is_the_preregistered_bar(self):
        # weather-venue-bar-v1: ONE delta for the streak, the soft flag and the strict
        # gate. The old 0.003 fed only the first two, so they could disagree with the
        # strict gate's 0.02 about the same challenger.
        t = WeatherTournament()
        assert t.promotion_ic_delta == WeatherTournament.AUTO_PROMOTE_IC_DELTA_REQUIRED == 0.02


class TestStatePathOverride:
    """Constructor still honors explicit state_path — needed for tests
    that sandbox per-test JSON state files."""

    @pytest.mark.parametrize("cls", [c for c, _, _, _ in DOMAIN_CASES])
    def test_explicit_state_path_overrides_default(self, cls, tmp_path: Path):
        custom = tmp_path / "custom.json"
        t = cls(state_path=str(custom))
        assert str(t.state_path) == str(custom)
