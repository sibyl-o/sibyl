"""Tests for Kalshi-to-sector-ETF rotation signal generator."""

from __future__ import annotations

import math

import pytest

from sibyl.domains.economics.data.fedwatch_fetcher import (
    FedWatchData,
    MeetingProbabilities,
)
from sibyl.domains.equities.sector_rotation import (
    KalshiSectorSignalGenerator,
    SectorRotationConfig,
)


# ------------------------------------------------------------------ #
#  Fixtures / helpers                                                 #
# ------------------------------------------------------------------ #


def _make_meeting(any_cut_prob: float) -> MeetingProbabilities:
    """Construct a MeetingProbabilities with a single any_cut_prob value."""
    hold = 1.0 - any_cut_prob
    return MeetingProbabilities(
        meeting_date="2026-03-19",
        hold_prob=hold,
        cut_25_prob=any_cut_prob * 0.7,
        cut_50_prob=any_cut_prob * 0.3,
        hike_25_prob=0.0,
        any_cut_prob=any_cut_prob,
        current_rate=5.25,
    )


def _make_fedwatch(any_cut_prob: float) -> FedWatchData:
    """Construct a FedWatchData with a single upcoming meeting."""
    return FedWatchData(meetings=[_make_meeting(any_cut_prob)])


@pytest.fixture()
def gen() -> KalshiSectorSignalGenerator:
    return KalshiSectorSignalGenerator()


@pytest.fixture()
def default_config() -> SectorRotationConfig:
    return SectorRotationConfig()


@pytest.fixture()
def high_cut_fedwatch() -> FedWatchData:
    """80% probability of a rate cut — clearly dovish."""
    return _make_fedwatch(0.80)


@pytest.fixture()
def high_hike_fedwatch() -> FedWatchData:
    """10% probability of a cut → effectively hawkish (hold/hike dominant)."""
    return _make_fedwatch(0.10)


@pytest.fixture()
def neutral_fedwatch() -> FedWatchData:
    """50% cut probability — no monetary policy signal."""
    return _make_fedwatch(0.50)


@pytest.fixture()
def empty_fedwatch() -> FedWatchData:
    """FedWatchData with no meetings."""
    return FedWatchData(meetings=[])


# ------------------------------------------------------------------ #
#  SectorRotationConfig                                               #
# ------------------------------------------------------------------ #


class TestSectorRotationConfig:
    def test_defaults(self) -> None:
        cfg = SectorRotationConfig()
        assert cfg.total_allocation == 15_000.0
        assert cfg.max_single_sector_pct == 0.30
        assert cfg.min_position == 1_000.0
        assert cfg.rebalance_day == "friday"
        assert cfg.crisis_regime_flat is True

    def test_custom_values(self) -> None:
        cfg = SectorRotationConfig(
            total_allocation=50_000.0,
            max_single_sector_pct=0.20,
            min_position=2_000.0,
            rebalance_day="monday",
            crisis_regime_flat=False,
        )
        assert cfg.total_allocation == 50_000.0
        assert cfg.max_single_sector_pct == 0.20
        assert cfg.min_position == 2_000.0
        assert cfg.rebalance_day == "monday"
        assert cfg.crisis_regime_flat is False


# ------------------------------------------------------------------ #
#  KalshiSectorSignalGenerator.generate_signals                      #
# ------------------------------------------------------------------ #


class TestGenerateSignals:
    def test_high_cut_prob_xlre_xlu_positive(
        self,
        gen: KalshiSectorSignalGenerator,
        high_cut_fedwatch: FedWatchData,
    ) -> None:
        """High cut probability → XLRE and XLU should have positive signals."""
        signals = gen.generate_signals(high_cut_fedwatch)
        assert signals["XLRE"] > 0.0
        assert signals["XLU"] > 0.0

    def test_high_cut_prob_xlf_negative(
        self,
        gen: KalshiSectorSignalGenerator,
        high_cut_fedwatch: FedWatchData,
    ) -> None:
        """High cut probability → XLF (hike beneficiary) should be negative."""
        signals = gen.generate_signals(high_cut_fedwatch)
        assert signals["XLF"] < 0.0

    def test_high_hike_prob_xlre_xlu_negative(
        self,
        gen: KalshiSectorSignalGenerator,
        high_hike_fedwatch: FedWatchData,
    ) -> None:
        """Hawkish environment (low cut prob) → XLRE/XLU penalised."""
        signals = gen.generate_signals(high_hike_fedwatch)
        assert signals["XLRE"] < 0.0
        assert signals["XLU"] < 0.0

    def test_high_hike_prob_xlf_positive(
        self,
        gen: KalshiSectorSignalGenerator,
        high_hike_fedwatch: FedWatchData,
    ) -> None:
        """Hawkish environment → XLF benefits."""
        signals = gen.generate_signals(high_hike_fedwatch)
        assert signals["XLF"] > 0.0

    def test_neutral_probability_all_near_zero(
        self,
        gen: KalshiSectorSignalGenerator,
        neutral_fedwatch: FedWatchData,
    ) -> None:
        """50/50 cut probability with neutral CPI/GDP → signals near zero."""
        # At exactly 0.5 cut prob, rate_signal = 0; CPI = GDP = 0.5 (default)
        signals = gen.generate_signals(neutral_fedwatch)
        for etf, delta in signals.items():
            assert abs(delta) < 1e-9, f"{etf} expected ~0 but got {delta}"

    def test_missing_fedwatch_data_returns_zero_signals(
        self,
        gen: KalshiSectorSignalGenerator,
        empty_fedwatch: FedWatchData,
    ) -> None:
        """No meeting data → zero signal for all tickers."""
        signals = gen.generate_signals(empty_fedwatch)
        assert all(v == 0.0 for v in signals.values())
        # Must cover all expected ETFs
        assert "XLRE" in signals
        assert "XLF" in signals
        assert "XLK" in signals

    def test_signals_keys_are_all_etfs(
        self,
        gen: KalshiSectorSignalGenerator,
        high_cut_fedwatch: FedWatchData,
    ) -> None:
        """Output contains all 11 sector ETFs."""
        signals = gen.generate_signals(high_cut_fedwatch)
        expected_etfs = {
            "XLK",
            "XLF",
            "XLV",
            "XLY",
            "XLP",
            "XLE",
            "XLI",
            "XLB",
            "XLRE",
            "XLU",
            "XLC",
        }
        assert expected_etfs == set(signals.keys())

    def test_signals_normalized_to_minus_1_plus_1(
        self,
        gen: KalshiSectorSignalGenerator,
        high_cut_fedwatch: FedWatchData,
    ) -> None:
        """After normalisation max(|delta|) == 1.0."""
        signals = gen.generate_signals(high_cut_fedwatch)
        max_abs = max(abs(v) for v in signals.values())
        assert abs(max_abs - 1.0) < 1e-9


# ------------------------------------------------------------------ #
#  compute_probability_momentum                                       #
# ------------------------------------------------------------------ #


class TestComputeProbabilityMomentum:
    def test_positive_change(self, gen: KalshiSectorSignalGenerator) -> None:
        """Increasing cut probability → positive momentum."""
        prev = _make_fedwatch(0.40)
        curr = _make_fedwatch(0.70)
        mom = gen.compute_probability_momentum(curr, prev)
        assert abs(mom - 0.30) < 1e-9

    def test_zero_change(self, gen: KalshiSectorSignalGenerator) -> None:
        """Same probability → zero momentum."""
        fw = _make_fedwatch(0.55)
        mom = gen.compute_probability_momentum(fw, fw)
        assert mom == pytest.approx(0.0)

    def test_missing_current_meeting(
        self, gen: KalshiSectorSignalGenerator, empty_fedwatch: FedWatchData
    ) -> None:
        """Missing current meeting data → NAN."""
        prev = _make_fedwatch(0.50)
        mom = gen.compute_probability_momentum(empty_fedwatch, prev)
        assert math.isnan(mom)

    def test_missing_previous_meeting(
        self, gen: KalshiSectorSignalGenerator, empty_fedwatch: FedWatchData
    ) -> None:
        """Missing previous meeting data → NAN."""
        curr = _make_fedwatch(0.50)
        mom = gen.compute_probability_momentum(curr, empty_fedwatch)
        assert math.isnan(mom)

    def test_both_missing_meetings(
        self,
        gen: KalshiSectorSignalGenerator,
        empty_fedwatch: FedWatchData,
    ) -> None:
        """Both snapshots missing meetings → NAN."""
        mom = gen.compute_probability_momentum(empty_fedwatch, empty_fedwatch)
        assert math.isnan(mom)


# ------------------------------------------------------------------ #
#  KalshiSectorSignalGenerator.allocate                              #
# ------------------------------------------------------------------ #


class TestAllocate:
    def test_normal_allocation_returns_positive_dollar_amounts(
        self,
        gen: KalshiSectorSignalGenerator,
        high_cut_fedwatch: FedWatchData,
        default_config: SectorRotationConfig,
    ) -> None:
        """Positive-signal sectors receive positive dollar allocations."""
        signals = gen.generate_signals(high_cut_fedwatch)
        alloc = gen.allocate(signals, default_config)
        assert len(alloc) > 0
        assert all(v > 0 for v in alloc.values())

    def test_crisis_regime_returns_empty(
        self,
        gen: KalshiSectorSignalGenerator,
        high_cut_fedwatch: FedWatchData,
        default_config: SectorRotationConfig,
    ) -> None:
        """Crisis regime with crisis_regime_flat=True → empty allocation."""
        signals = gen.generate_signals(high_cut_fedwatch)
        alloc = gen.allocate(signals, default_config, crisis_regime=True)
        assert alloc == {}

    def test_crisis_regime_flat_false_still_allocates(
        self,
        gen: KalshiSectorSignalGenerator,
        high_cut_fedwatch: FedWatchData,
    ) -> None:
        """crisis_regime=True but crisis_regime_flat=False → still allocates."""
        cfg = SectorRotationConfig(crisis_regime_flat=False)
        signals = gen.generate_signals(high_cut_fedwatch)
        alloc = gen.allocate(signals, cfg, crisis_regime=True)
        assert len(alloc) > 0

    def test_all_negative_signals_returns_empty(
        self,
        gen: KalshiSectorSignalGenerator,
        default_config: SectorRotationConfig,
    ) -> None:
        """When all signals are negative → no allocation."""
        all_negative = {etf: -0.5 for etf in gen._TICKERS}
        alloc = gen.allocate(all_negative, default_config)
        assert alloc == {}

    def test_cap_enforcement_no_sector_exceeds_30pct(
        self,
        gen: KalshiSectorSignalGenerator,
        high_cut_fedwatch: FedWatchData,
        default_config: SectorRotationConfig,
    ) -> None:
        """No single sector allocation exceeds max_single_sector_pct × total."""
        signals = gen.generate_signals(high_cut_fedwatch)
        alloc = gen.allocate(signals, default_config)
        max_allowed = default_config.total_allocation * default_config.max_single_sector_pct
        for ticker, amount in alloc.items():
            assert amount <= max_allowed + 1e-6, (
                f"{ticker}: ${amount:.2f} exceeds cap of ${max_allowed:.2f}"
            )

    def test_min_position_enforcement(
        self,
        gen: KalshiSectorSignalGenerator,
        high_cut_fedwatch: FedWatchData,
    ) -> None:
        """All returned positions are at or above min_position."""
        cfg = SectorRotationConfig(min_position=2_000.0)
        signals = gen.generate_signals(high_cut_fedwatch)
        alloc = gen.allocate(signals, cfg)
        for ticker, amount in alloc.items():
            assert amount >= cfg.min_position, (
                f"{ticker}: ${amount:.2f} < min_position ${cfg.min_position:.2f}"
            )

    def test_min_position_too_high_returns_empty(
        self,
        gen: KalshiSectorSignalGenerator,
        high_cut_fedwatch: FedWatchData,
    ) -> None:
        """If min_position exceeds all proportional allocations → empty."""
        cfg = SectorRotationConfig(
            total_allocation=100.0,
            min_position=10_000.0,  # impossible to meet
        )
        signals = gen.generate_signals(high_cut_fedwatch)
        alloc = gen.allocate(signals, cfg)
        assert alloc == {}
