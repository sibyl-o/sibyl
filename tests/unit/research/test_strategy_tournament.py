"""WS-FLY FLY-1: continuous-PnL StrategyTournament + PSR scorer + registry."""

from __future__ import annotations

import math

import pytest

from sibyl.research import tournament_registry as reg
from sibyl.research.strategy_tournament import (
    CommodityTournament,
    FuturesTournament,
    StrategyTournament,
    per_period_sharpe,
    probabilistic_sharpe_ratio,
    score_round_for_hedger,
    score_round_for_strategy_pnl,
)


def _edge_series(mean: float, std: float, n: int = 60) -> list[float]:
    """Deterministic daily returns with ~given mean/std (sinusoid dither)."""
    return [mean + std * math.sin(i * 1.3) for i in range(n)]


class TestPSR:
    def test_strong_positive_edge_scores_high(self) -> None:
        psr = probabilistic_sharpe_ratio(_edge_series(0.004, 0.004), n_trials=1)
        assert psr > 0.9

    def test_zero_edge_scores_near_neutral(self) -> None:
        psr = probabilistic_sharpe_ratio(_edge_series(0.0, 0.01), n_trials=1)
        assert psr < 0.6

    def test_more_trials_lowers_psr(self) -> None:
        s = _edge_series(0.003, 0.005)
        assert probabilistic_sharpe_ratio(s, n_trials=1) > probabilistic_sharpe_ratio(
            s, n_trials=25
        )

    def test_constant_series_is_zero(self) -> None:
        assert probabilistic_sharpe_ratio([0.01] * 30, n_trials=1) == 0.0
        assert per_period_sharpe([0.01] * 30) == 0.0

    def test_too_few_observations_is_zero(self) -> None:
        assert probabilistic_sharpe_ratio([0.01], n_trials=1) == 0.0


class TestStrategyScorer:
    def test_returns_round_with_psr_in_ic(self) -> None:
        r = score_round_for_strategy_pnl(
            challenger_name="tsmom_v2",
            as_of="2026-06-05",
            domain="futures",
            returns=_edge_series(0.004, 0.004),
            n_trials=1,
        )
        assert r.challenger_name == "tsmom_v2"
        assert r.ic is not None and r.ic > 0.9
        assert r.n_observations == 60
        assert r.pred_std is not None and r.pred_std > 0

    def test_empty_returns_yields_none_ic(self) -> None:
        r = score_round_for_strategy_pnl(challenger_name="x", as_of="2026-06-05", returns=[])
        assert r.ic is None and r.n_observations == 0

    def test_returns_path_jsonl(self, tmp_path) -> None:
        p = tmp_path / "rets.jsonl"
        p.write_text("\n".join(f'{{"return": {v}}}' for v in _edge_series(0.004, 0.004)))
        r = score_round_for_strategy_pnl(
            challenger_name="x", as_of="2026-06-05", returns_path=str(p), n_trials=1
        )
        assert r.ic is not None and r.ic > 0.9

    def test_missing_path_is_no_signal_not_crash(self) -> None:
        r = score_round_for_strategy_pnl(
            challenger_name="x", as_of="2026-06-05", returns_path="/nonexistent/x.json"
        )
        assert r.ic is None


class TestHedgerScorer:
    def test_cvar_reduction_is_positive(self) -> None:
        r = score_round_for_hedger(
            challenger_name="beta_hedge",
            as_of="2026-06-05",
            baseline_cvar_cents=100_000,
            hedged_cvar_cents=70_000,
        )
        assert r.ic == pytest.approx(0.30)

    def test_cvar_increase_is_negative(self) -> None:
        r = score_round_for_hedger(
            challenger_name="bad_hedge",
            as_of="2026-06-05",
            baseline_cvar_cents=100_000,
            hedged_cvar_cents=130_000,
        )
        assert r.ic is not None and r.ic < 0

    def test_zero_baseline_is_none(self) -> None:
        r = score_round_for_hedger(
            challenger_name="h", as_of="2026-06-05", baseline_cvar_cents=0, hedged_cvar_cents=0
        )
        assert r.ic is None


class TestRegistry:
    def teardown_method(self) -> None:
        reg.reset_registry()

    @pytest.mark.parametrize("domain", ["futures", "commodity"])
    def test_get_tournament_no_longer_raises(self, domain: str) -> None:
        t = reg.get_tournament(domain)
        assert isinstance(t, StrategyTournament)
        assert t.domain == domain

    def test_factories_are_distinct_subclasses(self) -> None:
        assert isinstance(reg.get_tournament("futures"), FuturesTournament)
        assert isinstance(reg.get_tournament("commodity"), CommodityTournament)

    def test_supported_domains_includes_continuous(self) -> None:
        assert {"futures", "commodity"} <= reg.SUPPORTED_DOMAINS

    def test_scorer_adapter_scores_pnl_payload(self) -> None:
        scorer = reg.get_scorer("futures")
        round_result = scorer(
            {"challenger_name": "tsmom_v2", "returns": _edge_series(0.004, 0.004), "n_trials": 1},
            "2026-06-05",
        )
        assert round_result.ic is not None and round_result.ic > 0.9

    def test_psr_baseline_is_neutral_half(self) -> None:
        # A challenger must beat 0.5 + delta — i.e. demonstrate a real edge.
        t = reg.get_tournament("futures")
        assert t.baseline_ic == 0.5
