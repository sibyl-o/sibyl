"""Tests for sibyl.research.tournament_registry."""

from __future__ import annotations

import pytest

from sibyl.research.tournament import CryptoTournament, EquityTournament, Tournament
from sibyl.research.tournament_registry import (
    SUPPORTED_DOMAINS,
    get_tournament,
    get_tournament_or_none,
    is_supported,
    reset_registry,
    set_tournament,
    supported_domains,
)


@pytest.fixture(autouse=True)
def _clear_registry():
    """Reset the singleton cache between tests so per-test state_path
    overrides don't leak."""
    reset_registry()
    yield
    reset_registry()


class TestSupported:
    def test_equities_and_crypto_supported(self):
        assert is_supported("equities") is True
        assert is_supported("crypto") is True

    def test_unknown_domain_not_supported(self):
        assert is_supported("nfl") is False
        assert is_supported("") is False

    def test_supported_domains_returns_frozenset(self):
        s = supported_domains()
        assert isinstance(s, frozenset)
        assert {"equities", "crypto"} <= s

    def test_module_level_constant_matches_function(self):
        assert SUPPORTED_DOMAINS == supported_domains()


class TestGetTournament:
    def test_returns_equity_tournament_for_equities(self, tmp_path):
        t = get_tournament("equities")
        assert isinstance(t, EquityTournament)
        assert isinstance(t, Tournament)
        assert t.domain == "equities"

    def test_returns_crypto_tournament_for_crypto(self):
        t = get_tournament("crypto")
        assert isinstance(t, CryptoTournament)
        assert t.domain == "crypto"

    def test_caches_singleton_per_domain(self):
        a = get_tournament("equities")
        b = get_tournament("equities")
        assert a is b

    def test_separate_instances_per_domain(self):
        eq = get_tournament("equities")
        cr = get_tournament("crypto")
        assert eq is not cr

    def test_unknown_domain_raises(self):
        with pytest.raises(KeyError):
            get_tournament("nfl")


class TestGetTournamentOrNone:
    def test_known_domain_returns_instance(self):
        assert get_tournament_or_none("equities") is not None

    def test_unknown_domain_returns_none(self):
        assert get_tournament_or_none("nfl") is None
        assert get_tournament_or_none("") is None


class TestSetTournament:
    def test_overrides_cached_instance(self, tmp_path):
        # Inject a tournament with a temp state path so tests don't
        # touch the real data/research/ files.
        custom = EquityTournament(state_path=str(tmp_path / "custom_eq.json"))
        set_tournament("equities", custom)
        assert get_tournament("equities") is custom

    def test_reset_clears_overrides(self, tmp_path):
        custom = EquityTournament(state_path=str(tmp_path / "custom_eq.json"))
        set_tournament("equities", custom)
        reset_registry()
        # New default-constructed instance after reset
        fresh = get_tournament("equities")
        assert fresh is not custom


class TestGetScorer:
    def test_returns_callable_for_equities(self):
        from sibyl.research.tournament_registry import get_scorer

        scorer = get_scorer("equities")
        assert callable(scorer)

    def test_returns_callable_for_crypto(self):
        from sibyl.research.tournament_registry import get_scorer

        scorer = get_scorer("crypto")
        assert callable(scorer)

    def test_unknown_domain_raises(self):
        from sibyl.research.tournament_registry import get_scorer

        with pytest.raises(KeyError):
            get_scorer("nfl")

    def test_get_scorer_or_none_soft(self):
        from sibyl.research.tournament_registry import get_scorer_or_none

        assert get_scorer_or_none("crypto") is not None
        assert get_scorer_or_none("nfl") is None


class TestSetScorer:
    def test_inject_fake_scorer(self):
        from sibyl.research.tournament_registry import (
            get_scorer,
            set_scorer,
        )

        called: list = []

        def fake(payload, as_of):
            called.append((payload, as_of))
            return None

        set_scorer("crypto", fake)  # type: ignore[arg-type]
        scorer = get_scorer("crypto")
        scorer({"x": 1}, "2026-04-30T00:00:00+00:00")
        assert called == [({"x": 1}, "2026-04-30T00:00:00+00:00")]

    def test_reset_restores_default_scorer(self):
        from sibyl.research.tournament_registry import (
            get_scorer,
            set_scorer,
        )

        original = get_scorer("crypto")

        def fake(payload, as_of):
            return None

        set_scorer("crypto", fake)  # type: ignore[arg-type]
        assert get_scorer("crypto") is fake
        reset_registry()
        # After reset, the default scorer is restored
        restored = get_scorer("crypto")
        assert restored is not fake
        assert restored is original
