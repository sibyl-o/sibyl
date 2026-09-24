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


_ALL_DOMAINS = ["equities", "crypto", "nfl", "mlb", "nhl", "weather", "economics"]


class TestSupported:
    @pytest.mark.parametrize("domain", _ALL_DOMAINS)
    def test_all_domains_supported(self, domain):
        assert is_supported(domain) is True

    def test_unknown_domain_not_supported(self):
        assert is_supported("politics") is False
        assert is_supported("") is False

    def test_supported_domains_returns_frozenset(self):
        s = supported_domains()
        assert isinstance(s, frozenset)
        assert set(_ALL_DOMAINS) <= s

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

    @pytest.mark.parametrize(
        "domain,expected_cls_name",
        [
            ("nfl", "NFLTournament"),
            ("mlb", "MLBTournament"),
            ("nhl", "NHLTournament"),
            ("weather", "WeatherTournament"),
            ("economics", "EconomicsTournament"),
        ],
    )
    def test_stage_3d_domain_returns_correct_subclass(self, domain, expected_cls_name):
        t = get_tournament(domain)
        assert type(t).__name__ == expected_cls_name
        assert t.domain == domain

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
            get_tournament("politics")


class TestGetTournamentOrNone:
    @pytest.mark.parametrize("domain", _ALL_DOMAINS)
    def test_supported_domain_returns_instance(self, domain):
        assert get_tournament_or_none(domain) is not None

    def test_unknown_domain_returns_none(self):
        assert get_tournament_or_none("politics") is None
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
    @pytest.mark.parametrize("domain", _ALL_DOMAINS)
    def test_returns_callable_for_each_supported_domain(self, domain):
        from sibyl.research.tournament_registry import get_scorer

        scorer = get_scorer(domain)
        assert callable(scorer)

    def test_unknown_domain_raises(self):
        from sibyl.research.tournament_registry import get_scorer

        with pytest.raises(KeyError):
            get_scorer("politics")

    @pytest.mark.parametrize("domain", _ALL_DOMAINS)
    def test_get_scorer_or_none_soft_supported(self, domain):
        from sibyl.research.tournament_registry import get_scorer_or_none

        assert get_scorer_or_none(domain) is not None

    def test_get_scorer_or_none_unknown(self):
        from sibyl.research.tournament_registry import get_scorer_or_none

        assert get_scorer_or_none("politics") is None

    @pytest.mark.parametrize(
        "domain",
        # Not weather: since 2026-09-24 it scores against the venue's verdict and never
        # reads validator_outcomes.jsonl (tests/unit/research/test_weather_venue_fitness.py
        # ::test_the_registry_scores_weather_on_the_venue_not_the_jsonl pins that).
        ["crypto", "nfl", "mlb", "nhl", "economics"],
    )
    def test_binary_scorer_filters_by_domain(self, domain, tmp_path):
        """Each binary-domain scorer adapter must filter
        validator_outcomes.jsonl by the right ``domain`` string. Verify by
        feeding mixed-domain rows and checking only the target domain
        contributes to n_observations."""
        import json
        from datetime import UTC, datetime, timedelta

        from sibyl.research.tournament_registry import get_scorer

        now = datetime(2026, 4, 30, tzinfo=UTC)
        outcomes_path = tmp_path / "validator_outcomes.jsonl"
        # 10 rows in target domain, 20 in other domains
        rows = []
        other_domains = [d for d in _ALL_DOMAINS if d != domain and d != "equities"]
        for i in range(10):
            rows.append(
                {
                    "settled_at": (now - timedelta(days=i)).isoformat(),
                    "contract_id": f"target-{i}",
                    "domain": domain,
                    "side": "yes",
                    "signal_predicted_prob": 0.6,
                    # ADR-021 #24: the scorer reads yes_prob fail-closed.
                    "yes_prob": 0.6,
                    "actual_outcome_yes": True,
                }
            )
        for od in other_domains[:2]:
            for i in range(10):
                rows.append(
                    {
                        "settled_at": (now - timedelta(days=i)).isoformat(),
                        "contract_id": f"{od}-{i}",
                        "domain": od,
                        "side": "yes",
                        "signal_predicted_prob": 0.6,
                        "yes_prob": 0.6,
                        "actual_outcome_yes": True,
                    }
                )
        with outcomes_path.open("w") as fh:
            for r in rows:
                fh.write(json.dumps(r, default=str) + "\n")

        scorer = get_scorer(domain)
        result = scorer(
            {
                "challenger_name": "test",
                "outcomes_path": str(outcomes_path),
                "window_days": 30,
            },
            now.isoformat(),
        )
        assert result.n_observations == 10  # only target domain rows count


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


class TestEquitiesScorerBackdate:
    """The equities walk-forward IC needs a FULLY-REALIZED horizon: scoring at
    as_of=now leaves every ticker without a forward price (n_obs=0, ic=None).
    The adapter must anchor the scoring date horizon_days back."""

    def _capture(self, monkeypatch):
        import sibyl.research.tournament_registry as reg

        captured: dict = {}

        def _fake_score(
            *,
            challenger_name,
            model_dir,
            as_of,
            horizon_days,
            cohort_label="",
            feature_subset=None,
            formula_features=None,
        ):
            captured["as_of"] = as_of
            captured["horizon_days"] = horizon_days
            captured["model_dir"] = model_dir
            captured["feature_subset"] = feature_subset
            return "ROUND_RESULT"

        monkeypatch.setattr(reg, "score_round_for_challenger", _fake_score)
        return reg, captured

    def test_backdates_as_of_by_horizon_plus_buffer(self, monkeypatch):
        reg, captured = self._capture(monkeypatch)
        out = reg._equities_scorer(
            {"challenger_name": "hyp-1-x", "parent_model_id": "equities_v7"},
            "2026-06-03",
        )
        assert out == "ROUND_RESULT"
        # 2026-06-03 minus (252 + 7) days = 2025-09-17 (NOT the raw as_of)
        assert captured["as_of"] == "2025-09-17"
        assert captured["horizon_days"] == 252
        assert captured["model_dir"] == "models/equities_v7"

    def test_custom_horizon_backdates_accordingly(self, monkeypatch):
        reg, captured = self._capture(monkeypatch)
        reg._equities_scorer(
            {"challenger_name": "x", "horizon_days": 120},
            "2026-06-03",
        )
        # 2026-06-03 minus (120 + 7) days = 2026-01-27
        assert captured["as_of"] == "2026-01-27"
        assert captured["horizon_days"] == 120

    def test_pinned_score_as_of_overrides_backdating(self, monkeypatch):
        reg, captured = self._capture(monkeypatch)
        reg._equities_scorer(
            {"challenger_name": "x", "score_as_of": "2024-01-15"},
            "2026-06-03",
        )
        assert captured["as_of"] == "2024-01-15"  # explicit fold replay wins
