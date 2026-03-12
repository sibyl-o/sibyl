"""Tests for adverse-selection-aware market making.

Covers:
- AdverseSelectionAnalyzer: per-fill adverse selection computation, summary stats
- MarketMaker: adverse selection spread widening, PIN pause, backward compatibility
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from sibyl.markets.base import MarketData, Side
from sibyl.monitoring.adverse_selection import (
    AdverseSelectionAnalyzer,
    AdverseSelectionResult,
)
from sibyl.trading.market_maker import MarketMaker, MarketMakerConfig

pytestmark = pytest.mark.anyio


# ============================================================
# Helpers
# ============================================================


def _market_data(
    contract_id: str = "TEST-01",
    last: int = 55,
    bid: int = 54,
    ask: int = 56,
) -> MarketData:
    return MarketData(
        contract_id=contract_id,
        last_price_cents=last,
        yes_bid_cents=bid,
        yes_ask_cents=ask,
        volume_24h=1000,
        open_interest=500,
    )


def _mm(
    base_spread: int = 2,
    cooldown: int = 0,
    max_inventory: int = 100,
    **kwargs,
) -> MarketMaker:
    """Create a MarketMaker with test-friendly defaults."""
    config = MarketMakerConfig(
        base_spread_cents=base_spread,
        cooldown_seconds=cooldown,
        max_inventory=max_inventory,
        **kwargs,
    )
    return MarketMaker(config)


def _mm_with_as(
    pin_model=None,
    spread_decomp=None,
    adverse_selection_threshold: float = 0.30,
    adverse_spread_multiplier: float = 1.5,
    pin_pause_threshold: float = 0.30,
    **kwargs,
) -> MarketMaker:
    """Create a MarketMaker with adverse selection enabled."""
    config = MarketMakerConfig(
        base_spread_cents=kwargs.pop("base_spread", 2),
        cooldown_seconds=kwargs.pop("cooldown", 0),
        max_inventory=kwargs.pop("max_inventory", 100),
        use_adverse_selection=True,
        adverse_selection_threshold=adverse_selection_threshold,
        adverse_spread_multiplier=adverse_spread_multiplier,
        pin_pause_threshold=pin_pause_threshold,
        **kwargs,
    )
    return MarketMaker(config, pin_model=pin_model, spread_decomp=spread_decomp)


def _fills_df(fills: list[dict]) -> pd.DataFrame:
    """Build a fills DataFrame from dicts."""
    return pd.DataFrame(fills)


def _snapshots_df(snaps: list[dict]) -> pd.DataFrame:
    """Build a snapshots DataFrame from dicts."""
    return pd.DataFrame(snaps)


# Stub PINModel that returns a configurable PIN value
@dataclass
class StubPINResult:
    pin: float


class StubPINModel:
    """Fake PINModel for testing."""

    def __init__(self, pin: float = 0.10):
        self._pin = pin
        self._result = StubPINResult(pin=pin)

    def estimate(self):
        return self._result

    def set_pin(self, pin: float):
        self._pin = pin
        self._result = StubPINResult(pin=pin)


class StubPINModelNoData:
    """PINModel that returns None (insufficient data)."""

    def estimate(self):
        return None


class StubPINModelError:
    """PINModel that raises on estimate()."""

    def estimate(self):
        raise RuntimeError("PIN failed")


# Stub SpreadDecomposition that returns a configurable adverse_selection
@dataclass
class StubDecompResult:
    adverse_selection: float
    inventory: float = 0.2
    order_processing: float = 0.5
    mean_spread: float = 4.0
    n_observations: int = 100


class StubSpreadDecomp:
    """Fake SpreadDecomposition for testing."""

    def __init__(self, adverse_selection: float = 0.10):
        self._as = adverse_selection

    def decompose(self):
        return StubDecompResult(adverse_selection=self._as)

    def set_adverse_selection(self, val: float):
        self._as = val


class StubSpreadDecompNoData:
    """SpreadDecomposition that returns None."""

    def decompose(self):
        return None


class StubSpreadDecompError:
    """SpreadDecomposition that raises on decompose()."""

    def decompose(self):
        raise RuntimeError("decompose failed")


# ============================================================
# Part A: AdverseSelectionAnalyzer
# ============================================================


class TestAdverseSelectionAnalyzerBasic:
    """Basic adverse selection computation."""

    def test_empty_fills(self):
        """Empty fills -> empty DataFrame."""
        analyzer = AdverseSelectionAnalyzer.from_dataframes(
            pd.DataFrame(),
            pd.DataFrame(),
        )
        result = analyzer.analyze()
        assert result.empty

    def test_empty_fills_summary(self):
        """Empty fills -> summary with n_fills=0."""
        analyzer = AdverseSelectionAnalyzer.from_dataframes(
            pd.DataFrame(),
            pd.DataFrame(),
        )
        summary = analyzer.summary()
        assert summary["n_fills"] == 0
        assert summary["mean_adverse_5m"] == 0.0
        assert summary["worst_horizon"] == "5m"
        assert summary["is_severe"] is False

    def test_yes_buy_adverse(self):
        """YES buy: mid drops -> positive adverse selection."""
        base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        fills = _fills_df(
            [
                {
                    "timestamp": base,
                    "contract_id": "C-1",
                    "side": "yes",
                    "price_cents": 60,
                    "quantity": 10,
                }
            ]
        )
        snaps = _snapshots_df(
            [
                # 5 min: mid dropped to 55 -> adverse = 60 - 55 = 5
                {"timestamp": base + timedelta(minutes=5), "contract_id": "C-1", "mid_cents": 55},
                # 15 min: mid dropped to 52 -> adverse = 60 - 52 = 8
                {"timestamp": base + timedelta(minutes=15), "contract_id": "C-1", "mid_cents": 52},
                # 60 min: mid recovered to 58 -> adverse = 60 - 58 = 2
                {"timestamp": base + timedelta(minutes=60), "contract_id": "C-1", "mid_cents": 58},
            ]
        )
        analyzer = AdverseSelectionAnalyzer.from_dataframes(fills, snaps)
        df = analyzer.analyze()

        assert len(df) == 1
        assert df.iloc[0]["adverse_5m"] == pytest.approx(5.0)
        assert df.iloc[0]["adverse_15m"] == pytest.approx(8.0)
        assert df.iloc[0]["adverse_60m"] == pytest.approx(2.0)

    def test_yes_buy_favorable(self):
        """YES buy: mid rises -> negative adverse selection (favorable)."""
        base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        fills = _fills_df(
            [
                {
                    "timestamp": base,
                    "contract_id": "C-1",
                    "side": "yes",
                    "price_cents": 50,
                    "quantity": 5,
                }
            ]
        )
        snaps = _snapshots_df(
            [
                # mid rose to 55 -> adverse = 50 - 55 = -5 (favorable!)
                {"timestamp": base + timedelta(minutes=5), "contract_id": "C-1", "mid_cents": 55},
                {"timestamp": base + timedelta(minutes=15), "contract_id": "C-1", "mid_cents": 55},
                {"timestamp": base + timedelta(minutes=60), "contract_id": "C-1", "mid_cents": 55},
            ]
        )
        analyzer = AdverseSelectionAnalyzer.from_dataframes(fills, snaps)
        df = analyzer.analyze()

        assert df.iloc[0]["adverse_5m"] == pytest.approx(-5.0)

    def test_no_buy_adverse(self):
        """NO buy (sell YES): mid rises -> positive adverse selection."""
        base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        fills = _fills_df(
            [
                {
                    "timestamp": base,
                    "contract_id": "C-1",
                    "side": "no",
                    "price_cents": 40,  # sold YES at 60 (100-40=60)
                    "quantity": 10,
                }
            ]
        )
        snaps = _snapshots_df(
            [
                # mid rose to 65 -> adverse = 65 - 40 = 25
                {"timestamp": base + timedelta(minutes=5), "contract_id": "C-1", "mid_cents": 65},
                {"timestamp": base + timedelta(minutes=15), "contract_id": "C-1", "mid_cents": 65},
                {"timestamp": base + timedelta(minutes=60), "contract_id": "C-1", "mid_cents": 65},
            ]
        )
        analyzer = AdverseSelectionAnalyzer.from_dataframes(fills, snaps)
        df = analyzer.analyze()

        assert df.iloc[0]["adverse_5m"] == pytest.approx(25.0)

    def test_no_buy_favorable(self):
        """NO buy: mid drops -> negative adverse selection (favorable)."""
        base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        fills = _fills_df(
            [
                {
                    "timestamp": base,
                    "contract_id": "C-1",
                    "side": "no",
                    "price_cents": 40,
                    "quantity": 10,
                }
            ]
        )
        snaps = _snapshots_df(
            [
                # mid dropped to 35 -> adverse = 35 - 40 = -5 (favorable!)
                {"timestamp": base + timedelta(minutes=5), "contract_id": "C-1", "mid_cents": 35},
                {"timestamp": base + timedelta(minutes=15), "contract_id": "C-1", "mid_cents": 35},
                {"timestamp": base + timedelta(minutes=60), "contract_id": "C-1", "mid_cents": 35},
            ]
        )
        analyzer = AdverseSelectionAnalyzer.from_dataframes(fills, snaps)
        df = analyzer.analyze()

        assert df.iloc[0]["adverse_5m"] == pytest.approx(-5.0)


class TestAdverseSelectionMultipleFills:
    """Analyzer with multiple fills."""

    def test_multiple_fills_averaged(self):
        """Summary averages across fills."""
        base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        fills = _fills_df(
            [
                {
                    "timestamp": base,
                    "contract_id": "C-1",
                    "side": "yes",
                    "price_cents": 60,
                    "quantity": 10,
                },
                {
                    "timestamp": base + timedelta(hours=1),
                    "contract_id": "C-1",
                    "side": "yes",
                    "price_cents": 55,
                    "quantity": 5,
                },
            ]
        )
        snaps = _snapshots_df(
            [
                # Fill 1 5m: adverse = 60 - 58 = 2
                {"timestamp": base + timedelta(minutes=5), "contract_id": "C-1", "mid_cents": 58},
                {"timestamp": base + timedelta(minutes=15), "contract_id": "C-1", "mid_cents": 58},
                {"timestamp": base + timedelta(minutes=60), "contract_id": "C-1", "mid_cents": 58},
                # Fill 2 5m: adverse = 55 - 51 = 4
                {
                    "timestamp": base + timedelta(hours=1, minutes=5),
                    "contract_id": "C-1",
                    "mid_cents": 51,
                },
                {
                    "timestamp": base + timedelta(hours=1, minutes=15),
                    "contract_id": "C-1",
                    "mid_cents": 51,
                },
                {
                    "timestamp": base + timedelta(hours=1, minutes=60),
                    "contract_id": "C-1",
                    "mid_cents": 51,
                },
            ]
        )
        analyzer = AdverseSelectionAnalyzer.from_dataframes(fills, snaps)
        df = analyzer.analyze()

        assert len(df) == 2
        summary = analyzer.summary()
        assert summary["n_fills"] == 2
        # Mean adverse at 5m: (2 + 4) / 2 = 3.0
        assert summary["mean_adverse_5m"] == pytest.approx(3.0)

    def test_mixed_sides(self):
        """Fills on different sides computed correctly."""
        base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        fills = _fills_df(
            [
                {
                    "timestamp": base,
                    "contract_id": "C-1",
                    "side": "yes",
                    "price_cents": 60,
                    "quantity": 10,
                },
                {
                    "timestamp": base + timedelta(hours=1),
                    "contract_id": "C-1",
                    "side": "no",
                    "price_cents": 40,
                    "quantity": 10,
                },
            ]
        )
        snaps = _snapshots_df(
            [
                # Fill 1 (YES): mid at 58 -> adverse = 60-58 = 2
                {"timestamp": base + timedelta(minutes=5), "contract_id": "C-1", "mid_cents": 58},
                {"timestamp": base + timedelta(minutes=15), "contract_id": "C-1", "mid_cents": 58},
                {"timestamp": base + timedelta(minutes=60), "contract_id": "C-1", "mid_cents": 58},
                # Fill 2 (NO): mid at 42 -> adverse = 42-40 = 2
                {
                    "timestamp": base + timedelta(hours=1, minutes=5),
                    "contract_id": "C-1",
                    "mid_cents": 42,
                },
                {
                    "timestamp": base + timedelta(hours=1, minutes=15),
                    "contract_id": "C-1",
                    "mid_cents": 42,
                },
                {
                    "timestamp": base + timedelta(hours=1, minutes=60),
                    "contract_id": "C-1",
                    "mid_cents": 42,
                },
            ]
        )
        analyzer = AdverseSelectionAnalyzer.from_dataframes(fills, snaps)
        df = analyzer.analyze()

        # YES: adverse=2, NO: adverse=2
        assert df.iloc[0]["adverse_5m"] == pytest.approx(2.0)
        assert df.iloc[1]["adverse_5m"] == pytest.approx(2.0)


class TestAdverseSelectionCustomHorizons:
    """Custom lookback horizons."""

    def test_single_horizon(self):
        """Single custom horizon produces one column."""
        base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        fills = _fills_df(
            [
                {
                    "timestamp": base,
                    "contract_id": "C-1",
                    "side": "yes",
                    "price_cents": 50,
                    "quantity": 10,
                }
            ]
        )
        snaps = _snapshots_df(
            [
                {"timestamp": base + timedelta(minutes=30), "contract_id": "C-1", "mid_cents": 48},
            ]
        )
        analyzer = AdverseSelectionAnalyzer.from_dataframes(fills, snaps)
        df = analyzer.analyze(lookback_minutes=[30])

        assert "adverse_30m" in df.columns
        assert "adverse_5m" not in df.columns
        assert df.iloc[0]["adverse_30m"] == pytest.approx(2.0)  # 50 - 48

    def test_multiple_custom_horizons(self):
        """Multiple custom horizons all produce columns."""
        base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        fills = _fills_df(
            [
                {
                    "timestamp": base,
                    "contract_id": "C-1",
                    "side": "yes",
                    "price_cents": 50,
                    "quantity": 10,
                }
            ]
        )
        snaps = _snapshots_df(
            [
                {"timestamp": base + timedelta(minutes=1), "contract_id": "C-1", "mid_cents": 49},
                {"timestamp": base + timedelta(minutes=10), "contract_id": "C-1", "mid_cents": 47},
                {"timestamp": base + timedelta(minutes=30), "contract_id": "C-1", "mid_cents": 45},
            ]
        )
        analyzer = AdverseSelectionAnalyzer.from_dataframes(fills, snaps)
        df = analyzer.analyze(lookback_minutes=[1, 10, 30])

        assert "adverse_1m" in df.columns
        assert "adverse_10m" in df.columns
        assert "adverse_30m" in df.columns


class TestAdverseSelectionMissingData:
    """Edge cases: missing snapshots, contract filtering."""

    def test_no_snapshots_returns_nan(self):
        """No snapshots -> all adverse columns are NaN."""
        base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        fills = _fills_df(
            [
                {
                    "timestamp": base,
                    "contract_id": "C-1",
                    "side": "yes",
                    "price_cents": 50,
                    "quantity": 10,
                }
            ]
        )
        analyzer = AdverseSelectionAnalyzer.from_dataframes(fills, pd.DataFrame())
        df = analyzer.analyze()

        assert len(df) == 1
        assert pd.isna(df.iloc[0]["adverse_5m"])
        assert pd.isna(df.iloc[0]["adverse_15m"])
        assert pd.isna(df.iloc[0]["adverse_60m"])

    def test_no_snapshots_summary(self):
        """No snapshots -> summary means are 0 (NaN dropped)."""
        base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        fills = _fills_df(
            [
                {
                    "timestamp": base,
                    "contract_id": "C-1",
                    "side": "yes",
                    "price_cents": 50,
                    "quantity": 10,
                }
            ]
        )
        analyzer = AdverseSelectionAnalyzer.from_dataframes(fills, pd.DataFrame())
        summary = analyzer.summary()
        assert summary["n_fills"] == 1
        assert summary["mean_adverse_5m"] == 0.0


class TestAdverseSelectionResult:
    """AdverseSelectionResult frozen dataclass."""

    def test_result_frozen(self):
        """AdverseSelectionResult is immutable."""
        result = AdverseSelectionResult(
            n_fills=10,
            mean_adverse_5m=2.0,
            mean_adverse_15m=3.0,
            mean_adverse_60m=1.0,
            worst_horizon="15m",
            is_severe=True,
        )
        with pytest.raises(AttributeError):
            result.n_fills = 20  # type: ignore[misc]

    def test_get_result(self):
        """get_result() returns a frozen AdverseSelectionResult."""
        base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        fills = _fills_df(
            [
                {
                    "timestamp": base,
                    "contract_id": "C-1",
                    "side": "yes",
                    "price_cents": 60,
                    "quantity": 10,
                }
            ]
        )
        snaps = _snapshots_df(
            [
                {"timestamp": base + timedelta(minutes=5), "contract_id": "C-1", "mid_cents": 55},
                {"timestamp": base + timedelta(minutes=15), "contract_id": "C-1", "mid_cents": 52},
                {"timestamp": base + timedelta(minutes=60), "contract_id": "C-1", "mid_cents": 58},
            ]
        )
        analyzer = AdverseSelectionAnalyzer.from_dataframes(
            fills,
            snaps,
            severity_threshold=3.0,
        )
        result = analyzer.get_result()

        assert isinstance(result, AdverseSelectionResult)
        assert result.n_fills == 1
        assert result.mean_adverse_5m == pytest.approx(5.0)
        assert result.mean_adverse_15m == pytest.approx(8.0)
        assert result.mean_adverse_60m == pytest.approx(2.0)
        assert result.worst_horizon == "15m"
        assert result.is_severe is True  # 8 > threshold 3


class TestAdverseSelectionSeverity:
    """Severity threshold detection."""

    def test_severe_when_above_threshold(self):
        """is_severe=True when worst horizon mean > threshold."""
        base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        fills = _fills_df(
            [
                {
                    "timestamp": base,
                    "contract_id": "C-1",
                    "side": "yes",
                    "price_cents": 60,
                    "quantity": 10,
                }
            ]
        )
        snaps = _snapshots_df(
            [
                {"timestamp": base + timedelta(minutes=5), "contract_id": "C-1", "mid_cents": 55},
                {"timestamp": base + timedelta(minutes=15), "contract_id": "C-1", "mid_cents": 55},
                {"timestamp": base + timedelta(minutes=60), "contract_id": "C-1", "mid_cents": 55},
            ]
        )
        # Mean adverse = 5 at all horizons, threshold = 4 -> severe
        analyzer = AdverseSelectionAnalyzer.from_dataframes(
            fills,
            snaps,
            severity_threshold=4.0,
        )
        summary = analyzer.summary()
        assert summary["is_severe"] is True

    def test_not_severe_when_below_threshold(self):
        """is_severe=False when all horizons below threshold."""
        base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        fills = _fills_df(
            [
                {
                    "timestamp": base,
                    "contract_id": "C-1",
                    "side": "yes",
                    "price_cents": 50,
                    "quantity": 10,
                }
            ]
        )
        snaps = _snapshots_df(
            [
                {"timestamp": base + timedelta(minutes=5), "contract_id": "C-1", "mid_cents": 49},
                {"timestamp": base + timedelta(minutes=15), "contract_id": "C-1", "mid_cents": 49},
                {"timestamp": base + timedelta(minutes=60), "contract_id": "C-1", "mid_cents": 49},
            ]
        )
        # Mean adverse = 1 at all horizons, threshold = 3 -> not severe
        analyzer = AdverseSelectionAnalyzer.from_dataframes(
            fills,
            snaps,
            severity_threshold=3.0,
        )
        summary = analyzer.summary()
        assert summary["is_severe"] is False


class TestAdverseSelectionWorstHorizon:
    """Worst horizon detection."""

    def test_worst_horizon_15m(self):
        """Worst horizon is 15m when that has highest adverse."""
        base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        fills = _fills_df(
            [
                {
                    "timestamp": base,
                    "contract_id": "C-1",
                    "side": "yes",
                    "price_cents": 60,
                    "quantity": 10,
                }
            ]
        )
        snaps = _snapshots_df(
            [
                {
                    "timestamp": base + timedelta(minutes=5),
                    "contract_id": "C-1",
                    "mid_cents": 58,
                },  # adverse=2
                {
                    "timestamp": base + timedelta(minutes=15),
                    "contract_id": "C-1",
                    "mid_cents": 50,
                },  # adverse=10
                {
                    "timestamp": base + timedelta(minutes=60),
                    "contract_id": "C-1",
                    "mid_cents": 57,
                },  # adverse=3
            ]
        )
        analyzer = AdverseSelectionAnalyzer.from_dataframes(fills, snaps)
        summary = analyzer.summary()
        assert summary["worst_horizon"] == "15m"

    def test_worst_horizon_60m(self):
        """Worst horizon is 60m when that has highest adverse."""
        base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        fills = _fills_df(
            [
                {
                    "timestamp": base,
                    "contract_id": "C-1",
                    "side": "yes",
                    "price_cents": 60,
                    "quantity": 10,
                }
            ]
        )
        snaps = _snapshots_df(
            [
                {
                    "timestamp": base + timedelta(minutes=5),
                    "contract_id": "C-1",
                    "mid_cents": 59,
                },  # adverse=1
                {
                    "timestamp": base + timedelta(minutes=15),
                    "contract_id": "C-1",
                    "mid_cents": 58,
                },  # adverse=2
                {
                    "timestamp": base + timedelta(minutes=60),
                    "contract_id": "C-1",
                    "mid_cents": 45,
                },  # adverse=15
            ]
        )
        analyzer = AdverseSelectionAnalyzer.from_dataframes(fills, snaps)
        summary = analyzer.summary()
        assert summary["worst_horizon"] == "60m"


class TestAdverseSelectionReset:
    """Cache reset."""

    def test_reset_clears_cache(self):
        """reset() clears last analysis."""
        base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        fills = _fills_df(
            [
                {
                    "timestamp": base,
                    "contract_id": "C-1",
                    "side": "yes",
                    "price_cents": 50,
                    "quantity": 10,
                }
            ]
        )
        snaps = _snapshots_df(
            [
                {"timestamp": base + timedelta(minutes=5), "contract_id": "C-1", "mid_cents": 48},
                {"timestamp": base + timedelta(minutes=15), "contract_id": "C-1", "mid_cents": 48},
                {"timestamp": base + timedelta(minutes=60), "contract_id": "C-1", "mid_cents": 48},
            ]
        )
        analyzer = AdverseSelectionAnalyzer.from_dataframes(fills, snaps)
        analyzer.analyze()
        assert analyzer._last_detail_df is not None

        analyzer.reset()
        assert analyzer._last_detail_df is None


class TestAdverseSelectionContractFiltering:
    """Snapshots filtered by contract_id."""

    def test_multi_contract(self):
        """Each fill matches snapshots for its own contract."""
        base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
        fills = _fills_df(
            [
                {
                    "timestamp": base,
                    "contract_id": "C-1",
                    "side": "yes",
                    "price_cents": 60,
                    "quantity": 10,
                },
                {
                    "timestamp": base,
                    "contract_id": "C-2",
                    "side": "yes",
                    "price_cents": 40,
                    "quantity": 10,
                },
            ]
        )
        snaps = _snapshots_df(
            [
                # C-1 mid drops to 55 -> adverse = 5
                {"timestamp": base + timedelta(minutes=5), "contract_id": "C-1", "mid_cents": 55},
                {"timestamp": base + timedelta(minutes=15), "contract_id": "C-1", "mid_cents": 55},
                {"timestamp": base + timedelta(minutes=60), "contract_id": "C-1", "mid_cents": 55},
                # C-2 mid drops to 38 -> adverse = 2
                {"timestamp": base + timedelta(minutes=5), "contract_id": "C-2", "mid_cents": 38},
                {"timestamp": base + timedelta(minutes=15), "contract_id": "C-2", "mid_cents": 38},
                {"timestamp": base + timedelta(minutes=60), "contract_id": "C-2", "mid_cents": 38},
            ]
        )
        analyzer = AdverseSelectionAnalyzer.from_dataframes(fills, snaps)
        df = analyzer.analyze()

        c1 = df[df["contract_id"] == "C-1"].iloc[0]
        c2 = df[df["contract_id"] == "C-2"].iloc[0]
        assert c1["adverse_5m"] == pytest.approx(5.0)
        assert c2["adverse_5m"] == pytest.approx(2.0)


# ============================================================
# Part B: MarketMaker adverse selection integration
# ============================================================


class TestMMConfigDefaults:
    """MarketMakerConfig adverse selection defaults."""

    def test_use_adverse_selection_default_false(self):
        """use_adverse_selection defaults to False."""
        config = MarketMakerConfig()
        assert config.use_adverse_selection is False

    def test_adverse_selection_threshold_default(self):
        config = MarketMakerConfig()
        assert config.adverse_selection_threshold == 0.30

    def test_adverse_spread_multiplier_default(self):
        config = MarketMakerConfig()
        assert config.adverse_spread_multiplier == 1.5

    def test_pin_pause_threshold_default(self):
        config = MarketMakerConfig()
        assert config.pin_pause_threshold == 0.30


class TestMMBackwardCompat:
    """Existing MM behavior unchanged when adverse selection disabled."""

    async def test_no_models_two_quotes(self):
        """MM without adverse selection still produces two-sided quotes."""
        mm = _mm()
        mm.set_fair_value("TEST-01", 60.0, confidence=0.8)
        signals = await mm.on_market_data("TEST-01", _market_data())
        assert len(signals) == 2

    async def test_no_models_no_pin_pauses(self):
        """Without adverse selection, pin_pauses stays at 0."""
        mm = _mm()
        mm.set_fair_value("TEST-01", 60.0, confidence=0.8)
        await mm.on_market_data("TEST-01", _market_data())
        assert mm.stats["pin_pauses"] == 0

    async def test_no_models_no_adverse_widens(self):
        """Without adverse selection, adverse_widens stays at 0."""
        mm = _mm()
        mm.set_fair_value("TEST-01", 60.0, confidence=0.8)
        await mm.on_market_data("TEST-01", _market_data())
        assert mm.stats["adverse_widens"] == 0


class TestMMPINPause:
    """PIN-based quoting pause."""

    async def test_high_pin_pauses_quoting(self):
        """PIN above threshold -> no signals (quoting paused)."""
        pin = StubPINModel(pin=0.50)  # 50% > 30% threshold
        mm = _mm_with_as(pin_model=pin)
        mm.set_fair_value("TEST-01", 60.0, confidence=0.8)

        signals = await mm.on_market_data("TEST-01", _market_data())
        assert signals == []
        assert mm.stats["pin_pauses"] == 1

    async def test_low_pin_continues_quoting(self):
        """PIN below threshold -> normal quoting."""
        pin = StubPINModel(pin=0.10)  # 10% < 30% threshold
        mm = _mm_with_as(pin_model=pin)
        mm.set_fair_value("TEST-01", 60.0, confidence=0.8)

        signals = await mm.on_market_data("TEST-01", _market_data())
        assert len(signals) == 2
        assert mm.stats["pin_pauses"] == 0

    async def test_pin_exactly_at_threshold_no_pause(self):
        """PIN exactly at threshold -> no pause (strictly greater)."""
        pin = StubPINModel(pin=0.30)  # == threshold, not >
        mm = _mm_with_as(pin_model=pin, pin_pause_threshold=0.30)
        mm.set_fair_value("TEST-01", 60.0, confidence=0.8)

        signals = await mm.on_market_data("TEST-01", _market_data())
        assert len(signals) == 2

    async def test_pin_model_no_data(self):
        """PIN model returns None -> default PIN=0.0, no pause."""
        pin = StubPINModelNoData()
        mm = _mm_with_as(pin_model=pin)
        mm.set_fair_value("TEST-01", 60.0, confidence=0.8)

        signals = await mm.on_market_data("TEST-01", _market_data())
        assert len(signals) == 2

    async def test_pin_model_error(self):
        """PIN model raises -> default PIN=0.0, no pause."""
        pin = StubPINModelError()
        mm = _mm_with_as(pin_model=pin)
        mm.set_fair_value("TEST-01", 60.0, confidence=0.8)

        signals = await mm.on_market_data("TEST-01", _market_data())
        assert len(signals) == 2

    async def test_pin_pause_counter_increments(self):
        """Multiple pauses increment the counter."""
        pin = StubPINModel(pin=0.50)
        mm = _mm_with_as(pin_model=pin)
        mm.set_fair_value("TEST-01", 60.0, confidence=0.8)

        # First call: paused, but requote is triggered only once for first call.
        # Need to force requote on second call (change FV or wait cooldown)
        await mm.on_market_data("TEST-01", _market_data())
        # Since no signals were generated, last_fair_value is not set.
        # So second call will still trigger requote.
        await mm.on_market_data("TEST-01", _market_data())
        assert mm.stats["pin_pauses"] == 2


class TestMMAdverseSpreadWidening:
    """Adverse selection spread widening."""

    async def test_high_as_widens_spread(self):
        """Adverse selection above threshold widens spread."""
        decomp = StubSpreadDecomp(adverse_selection=0.50)  # 50% > 30%
        pin = StubPINModel(pin=0.10)  # Low PIN so we don't pause
        mm = _mm_with_as(
            pin_model=pin,
            spread_decomp=decomp,
            base_spread=4,
            max_spread_cents=20,
        )
        mm.set_fair_value("TEST-01", 50.0, confidence=0.8)

        signals = await mm.on_market_data("TEST-01", _market_data(last=50))
        bid = next(s for s in signals if s.side == Side.YES).price_cents
        ask = 100 - next(s for s in signals if s.side == Side.NO).price_cents
        wide_spread = ask - bid

        # Compare with normal spread (no AS)
        mm_normal = _mm(base_spread=4, max_spread_cents=20)
        mm_normal.set_fair_value("TEST-01", 50.0, confidence=0.8)
        signals_normal = await mm_normal.on_market_data("TEST-01", _market_data(last=50))
        bid_n = next(s for s in signals_normal if s.side == Side.YES).price_cents
        ask_n = 100 - next(s for s in signals_normal if s.side == Side.NO).price_cents
        normal_spread = ask_n - bid_n

        assert wide_spread > normal_spread
        assert mm.stats["adverse_widens"] == 1

    async def test_low_as_normal_spread(self):
        """Adverse selection below threshold -> normal spread."""
        decomp = StubSpreadDecomp(adverse_selection=0.10)  # 10% < 30%
        pin = StubPINModel(pin=0.05)
        mm = _mm_with_as(pin_model=pin, spread_decomp=decomp, base_spread=4)
        mm.set_fair_value("TEST-01", 50.0, confidence=0.8)

        signals = await mm.on_market_data("TEST-01", _market_data(last=50))
        bid = next(s for s in signals if s.side == Side.YES).price_cents
        ask = 100 - next(s for s in signals if s.side == Side.NO).price_cents
        spread = ask - bid

        # Same as without AS
        mm_normal = _mm(base_spread=4)
        mm_normal.set_fair_value("TEST-01", 50.0, confidence=0.8)
        sn = await mm_normal.on_market_data("TEST-01", _market_data(last=50))
        bid_n = next(s for s in sn if s.side == Side.YES).price_cents
        ask_n = 100 - next(s for s in sn if s.side == Side.NO).price_cents
        normal_spread = ask_n - bid_n

        assert spread == normal_spread
        assert mm.stats["adverse_widens"] == 0

    async def test_as_exactly_at_threshold_no_widen(self):
        """AS at threshold -> no widening (strictly greater)."""
        decomp = StubSpreadDecomp(adverse_selection=0.30)  # == threshold
        pin = StubPINModel(pin=0.05)
        mm = _mm_with_as(
            pin_model=pin,
            spread_decomp=decomp,
            adverse_selection_threshold=0.30,
        )
        mm.set_fair_value("TEST-01", 50.0, confidence=0.8)
        await mm.on_market_data("TEST-01", _market_data(last=50))
        assert mm.stats["adverse_widens"] == 0

    async def test_spread_decomp_no_data(self):
        """SpreadDecomp returns None -> default AS=0.0, normal spread."""
        decomp = StubSpreadDecompNoData()
        pin = StubPINModel(pin=0.05)
        mm = _mm_with_as(pin_model=pin, spread_decomp=decomp)
        mm.set_fair_value("TEST-01", 50.0, confidence=0.8)

        signals = await mm.on_market_data("TEST-01", _market_data(last=50))
        assert len(signals) == 2
        assert mm.stats["adverse_widens"] == 0

    async def test_spread_decomp_error(self):
        """SpreadDecomp raises -> default AS=0.0, normal spread."""
        decomp = StubSpreadDecompError()
        pin = StubPINModel(pin=0.05)
        mm = _mm_with_as(pin_model=pin, spread_decomp=decomp)
        mm.set_fair_value("TEST-01", 50.0, confidence=0.8)

        signals = await mm.on_market_data("TEST-01", _market_data(last=50))
        assert len(signals) == 2


class TestMMNoModelsInjected:
    """Adverse selection enabled but no models injected."""

    async def test_no_pin_model_no_pause(self):
        """No pin_model -> PIN=0.0, no pause."""
        mm = _mm_with_as(pin_model=None, spread_decomp=None)
        mm.set_fair_value("TEST-01", 50.0, confidence=0.8)

        signals = await mm.on_market_data("TEST-01", _market_data())
        assert len(signals) == 2

    async def test_no_spread_decomp_no_widen(self):
        """No spread_decomp -> AS=0.0, no widening."""
        mm = _mm_with_as(pin_model=None, spread_decomp=None)
        mm.set_fair_value("TEST-01", 50.0, confidence=0.8)

        await mm.on_market_data("TEST-01", _market_data())
        assert mm.stats["adverse_widens"] == 0


class TestMMPINAndASCombined:
    """PIN pause takes precedence over spread widening."""

    async def test_pin_overrides_as_widening(self):
        """High PIN pauses quoting even if AS would widen."""
        pin = StubPINModel(pin=0.50)
        decomp = StubSpreadDecomp(adverse_selection=0.80)
        mm = _mm_with_as(pin_model=pin, spread_decomp=decomp)
        mm.set_fair_value("TEST-01", 50.0, confidence=0.8)

        signals = await mm.on_market_data("TEST-01", _market_data())
        assert signals == []
        assert mm.stats["pin_pauses"] == 1
        # Spread widening counter not incremented because PIN paused first
        assert mm.stats["adverse_widens"] == 0

    async def test_both_active_below_pin(self):
        """PIN below threshold, AS above threshold -> spread widens."""
        pin = StubPINModel(pin=0.15)
        decomp = StubSpreadDecomp(adverse_selection=0.50)
        mm = _mm_with_as(
            pin_model=pin,
            spread_decomp=decomp,
            base_spread=4,
            max_spread_cents=20,
        )
        mm.set_fair_value("TEST-01", 50.0, confidence=0.8)

        signals = await mm.on_market_data("TEST-01", _market_data(last=50))
        assert len(signals) == 2
        assert mm.stats["adverse_widens"] == 1
        assert mm.stats["pin_pauses"] == 0


class TestMMSpreadClampAfterWidening:
    """Spread still clamped to max after adverse selection widening."""

    async def test_widened_spread_capped(self):
        """Widened spread can't exceed max_spread_cents."""
        decomp = StubSpreadDecomp(adverse_selection=0.90)
        pin = StubPINModel(pin=0.05)
        mm = _mm_with_as(
            pin_model=pin,
            spread_decomp=decomp,
            base_spread=8,
            max_spread_cents=10,
            adverse_spread_multiplier=2.0,
        )
        mm.set_fair_value("TEST-01", 50.0, confidence=0.8)

        signals = await mm.on_market_data("TEST-01", _market_data(last=50))
        bid = next(s for s in signals if s.side == Side.YES).price_cents
        ask = 100 - next(s for s in signals if s.side == Side.NO).price_cents
        spread = ask - bid
        assert spread <= 10  # max_spread_cents


class TestMMInventoryWithAS:
    """Adverse selection doesn't break inventory management."""

    async def test_max_inventory_still_one_sided_with_as(self):
        """At max inventory, still one-sided even with AS enabled."""
        pin = StubPINModel(pin=0.10)
        decomp = StubSpreadDecomp(adverse_selection=0.10)
        mm = _mm_with_as(
            pin_model=pin,
            spread_decomp=decomp,
            max_inventory=50,
        )
        mm.set_fair_value("TEST-01", 50.0, confidence=0.8)
        mm._inventory["TEST-01"] = 50  # At max

        signals = await mm.on_market_data("TEST-01", _market_data(last=50))
        assert len(signals) == 1
        assert signals[0].side == Side.NO  # Selling YES to reduce


class TestMMCustomThresholds:
    """Custom adverse selection thresholds."""

    async def test_custom_pin_threshold(self):
        """Custom pin_pause_threshold is respected."""
        pin = StubPINModel(pin=0.20)
        mm = _mm_with_as(pin_model=pin, pin_pause_threshold=0.15)
        mm.set_fair_value("TEST-01", 50.0, confidence=0.8)

        signals = await mm.on_market_data("TEST-01", _market_data())
        assert signals == []  # 0.20 > 0.15

    async def test_custom_as_threshold(self):
        """Custom adverse_selection_threshold is respected."""
        decomp = StubSpreadDecomp(adverse_selection=0.25)
        pin = StubPINModel(pin=0.05)
        mm = _mm_with_as(
            pin_model=pin,
            spread_decomp=decomp,
            adverse_selection_threshold=0.20,  # Lower threshold
            base_spread=4,
            max_spread_cents=20,
        )
        mm.set_fair_value("TEST-01", 50.0, confidence=0.8)
        await mm.on_market_data("TEST-01", _market_data(last=50))
        assert mm.stats["adverse_widens"] == 1  # 0.25 > 0.20

    async def test_custom_spread_multiplier(self):
        """Custom adverse_spread_multiplier is used."""
        decomp = StubSpreadDecomp(adverse_selection=0.50)
        pin = StubPINModel(pin=0.05)
        mm = _mm_with_as(
            pin_model=pin,
            spread_decomp=decomp,
            adverse_spread_multiplier=3.0,  # Aggressive widening
            base_spread=4,
            max_spread_cents=30,
        )
        mm.set_fair_value("TEST-01", 50.0, confidence=0.8)
        signals = await mm.on_market_data("TEST-01", _market_data(last=50))

        bid = next(s for s in signals if s.side == Side.YES).price_cents
        ask = 100 - next(s for s in signals if s.side == Side.NO).price_cents
        spread = ask - bid

        # Base spread ~4.8 (base=4 + uncertainty=0.8), multiplied by 3 = ~14.4
        assert spread > 10


class TestMMStatsTracking:
    """New stats counters work correctly."""

    async def test_pin_pause_stat(self):
        """pin_pauses stat increments on pause."""
        pin = StubPINModel(pin=0.50)
        mm = _mm_with_as(pin_model=pin)
        mm.set_fair_value("TEST-01", 50.0, confidence=0.8)

        await mm.on_market_data("TEST-01", _market_data())
        assert mm.stats["pin_pauses"] == 1

    async def test_adverse_widen_stat(self):
        """adverse_widens stat increments on spread widening."""
        decomp = StubSpreadDecomp(adverse_selection=0.50)
        pin = StubPINModel(pin=0.05)
        mm = _mm_with_as(pin_model=pin, spread_decomp=decomp, base_spread=4, max_spread_cents=20)
        mm.set_fair_value("TEST-01", 50.0, confidence=0.8)

        await mm.on_market_data("TEST-01", _market_data(last=50))
        assert mm.stats["adverse_widens"] == 1

    async def test_stats_include_new_counters(self):
        """Stats dict includes pin_pauses and adverse_widens."""
        mm = _mm()
        assert "pin_pauses" in mm.stats
        assert "adverse_widens" in mm.stats
