"""WS-FLY FLY-4: N-book PortfolioOrchestrator per-sleeve risk budgets.

The book split was already N-tuple-capable (``book_domains`` +
``book_default_weights`` generalize); FLY-4 adds per-sleeve vol targets +
floor/ceil weight bounds. These tests pin (a) the new N-sleeve behavior and
(b) that an empty ``sleeve_configs`` is byte-identical to the pre-FLY-4 live
2-book path.
"""

from __future__ import annotations

import pytest

from sibyl.trading.portfolio_orchestrator import (
    OrchestratorConfig,
    PortfolioOrchestrator,
    SleeveConfig,
    default_sleeve_configs,
)


def _orch(**kw) -> PortfolioOrchestrator:
    return PortfolioOrchestrator(OrchestratorConfig(**kw))


@pytest.fixture(autouse=True)
def _disable_futures_efficacy_gate(monkeypatch):
    """These tests pin the sleeve split / floor-ceil waterfill math, which is
    orthogonal to the (default-on) futures efficacy gate. Disable the gate so the
    waterfill assertions aren't perturbed by the futures→floor clamp; the gate has
    its own coverage in test_portfolio_orchestrator.py::TestFuturesEfficacyGate.
    """
    monkeypatch.setattr(
        PortfolioOrchestrator, "_apply_futures_efficacy_gate", lambda self, weights: None
    )


class TestBackCompat:
    def test_empty_sleeve_configs_matches_default_two_book_split(self) -> None:
        # No sleeve_configs → the live equities/futures 0.70/0.30 path, untouched.
        res = _orch(apply_book_bias=False, total_bankroll_cents=1_000_000).allocate_book_split()
        assert res.weights == {"equities": 0.70, "futures": 0.30}
        assert res.bankroll_cents == {"equities": 700_000, "futures": 300_000}
        assert res.sleeve_vol_targets == {}  # nothing surfaced without configs

    def test_bankroll_sums_to_total_exactly(self) -> None:
        res = _orch(apply_book_bias=False, total_bankroll_cents=1_000_001).allocate_book_split()
        assert sum(res.bankroll_cents.values()) == 1_000_001  # remainder absorbed


class TestNSleeveSplit:
    def test_four_sleeve_split_normalizes_and_sums(self) -> None:
        res = _orch(
            apply_book_bias=False,
            total_bankroll_cents=1_000_000,
            book_domains=["equities", "futures", "commodity", "fx"],
            book_default_weights={
                "equities": 0.50,
                "futures": 0.20,
                "commodity": 0.20,
                "fx": 0.10,
            },
        ).allocate_book_split()
        assert set(res.weights) == {"equities", "futures", "commodity", "fx"}
        assert sum(res.weights.values()) == pytest.approx(1.0)
        assert sum(res.bankroll_cents.values()) == 1_000_000

    def test_vol_targets_surfaced_per_sleeve(self) -> None:
        res = _orch(
            apply_book_bias=False,
            book_domains=["equities", "futures", "commodity", "fx"],
            book_default_weights={
                "equities": 0.50,
                "futures": 0.20,
                "commodity": 0.20,
                "fx": 0.10,
            },
            sleeve_configs=default_sleeve_configs(),
        ).allocate_book_split()
        assert res.sleeve_vol_targets == {
            "equities": 0.10,
            "futures": 0.07,
            "commodity": 0.12,
            "fx": 0.08,
        }


class TestFloorCeilWaterfill:
    def test_ceil_caps_a_dominant_sleeve(self) -> None:
        # equities would take 0.80 of the book; cap it at 0.60 → the freed
        # 0.20 redistributes proportionally to the other sleeves.
        res = _orch(
            apply_book_bias=False,
            book_domains=["equities", "futures", "commodity"],
            book_default_weights={"equities": 0.80, "futures": 0.10, "commodity": 0.10},
            sleeve_configs={"equities": SleeveConfig(ceil=0.60)},
        ).allocate_book_split()
        assert res.weights["equities"] == pytest.approx(0.60)
        assert sum(res.weights.values()) == pytest.approx(1.0)
        # futures/commodity were equal pre-clamp → still equal after.
        assert res.weights["futures"] == pytest.approx(res.weights["commodity"])
        assert res.weights["futures"] == pytest.approx(0.20)

    def test_floor_guarantees_a_minimum_share(self) -> None:
        res = _orch(
            apply_book_bias=False,
            book_domains=["equities", "futures", "fx"],
            book_default_weights={"equities": 0.90, "futures": 0.08, "fx": 0.02},
            sleeve_configs={"fx": SleeveConfig(floor=0.10)},
        ).allocate_book_split()
        assert res.weights["fx"] == pytest.approx(0.10)
        assert sum(res.weights.values()) == pytest.approx(1.0)

    def test_infeasible_box_raises(self) -> None:
        # Σceil < 1 → cannot reach a normalized split → operator misconfig.
        orch = _orch(
            apply_book_bias=False,
            book_domains=["equities", "futures"],
            book_default_weights={"equities": 0.50, "futures": 0.50},
            sleeve_configs={
                "equities": SleeveConfig(ceil=0.30),
                "futures": SleeveConfig(ceil=0.30),
            },
        )
        with pytest.raises(ValueError, match="infeasible sleeve bounds"):
            orch.allocate_book_split()

    def test_floor_above_ceil_raises(self) -> None:
        orch = _orch(
            apply_book_bias=False,
            sleeve_configs={"equities": SleeveConfig(floor=0.80, ceil=0.20)},
        )
        with pytest.raises(ValueError, match="floor exceeds ceil"):
            orch.allocate_book_split()
