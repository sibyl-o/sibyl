"""Tests for SettlementRuleEngine — timezone-aware settlement zones and edge boost."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from sibyl.domains.crypto.settlement_rules import (
    SettlementRuleEngine,
    _parse_settlement_time,
)

ET = ZoneInfo("America/New_York")


@pytest.fixture
def engine() -> SettlementRuleEngine:
    """Default engine with 4-hour settlement zone."""
    return SettlementRuleEngine(settlement_zone_hours=4.0)


# -----------------------------------------------------------------------
# TestSettlementWindow (~5 tests)
# -----------------------------------------------------------------------


class TestSettlementWindow:
    """Tests for get_settlement_window() parsing and window construction."""

    def test_numeric_format_btc(self, engine: SettlementRuleEngine) -> None:
        """Numeric format KXBTC-YYMMDD → 5PM ET settlement."""
        window = engine.get_settlement_window("KXBTC-260215-T95000")
        assert window is not None
        assert window.observation_end == datetime(2026, 2, 15, 17, 0, 0, tzinfo=ET)
        assert window.observation_start == datetime(2026, 2, 15, 16, 0, 0, tzinfo=ET)

    def test_alpha_format_with_hour(self, engine: SettlementRuleEngine) -> None:
        """Alpha format KXBTC-26FEB2017 → 5PM ET (hour 17 from contract ID)."""
        window = engine.get_settlement_window("KXBTC-26FEB2017-B69000")
        assert window is not None
        assert window.observation_end == datetime(2026, 2, 20, 17, 0, 0, tzinfo=ET)
        assert window.observation_start == datetime(2026, 2, 20, 16, 0, 0, tzinfo=ET)

    def test_default_oracle_source(self, engine: SettlementRuleEngine) -> None:
        """Oracle source defaults to CoinMarketCap."""
        window = engine.get_settlement_window("KXBTC-260215-T95000")
        assert window is not None
        assert window.oracle_source == "CoinMarketCap"

    def test_default_precision(self, engine: SettlementRuleEngine) -> None:
        """Precision defaults to 100 cents ($1)."""
        window = engine.get_settlement_window("KXBTC-260215-T95000")
        assert window is not None
        assert window.precision_cents == 100

    def test_unparseable_contract_returns_none(self, engine: SettlementRuleEngine) -> None:
        """Non-crypto contract returns None."""
        assert engine.get_settlement_window("RANDOM-GARBAGE") is None

    def test_generic_crypto_returns_none(self, engine: SettlementRuleEngine) -> None:
        """Generic KXBTC format without date/strike returns None."""
        # This matches the generic pattern in parser.py but not our settlement patterns
        assert engine.get_settlement_window("KXBTC-WEEKLY-2026-05") is None

    def test_eth_numeric_format(self, engine: SettlementRuleEngine) -> None:
        """ETH numeric contract parses correctly."""
        window = engine.get_settlement_window("KXETH-260301-T3000")
        assert window is not None
        assert window.observation_end == datetime(2026, 3, 1, 17, 0, 0, tzinfo=ET)


# -----------------------------------------------------------------------
# TestIsInSettlementZone (~6 tests)
# -----------------------------------------------------------------------


class TestIsInSettlementZone:
    """Tests for is_in_settlement_zone() proximity detection."""

    def test_one_hour_before_settlement(self, engine: SettlementRuleEngine) -> None:
        """1 hour before settlement is within 4-hour zone → True."""
        now = datetime(2026, 2, 15, 16, 0, 0, tzinfo=ET)
        assert engine.is_in_settlement_zone("KXBTC-260215-T95000", now=now) is True

    def test_twelve_hours_before_settlement(self, engine: SettlementRuleEngine) -> None:
        """12 hours before settlement is outside 4-hour zone → False."""
        now = datetime(2026, 2, 15, 5, 0, 0, tzinfo=ET)
        assert engine.is_in_settlement_zone("KXBTC-260215-T95000", now=now) is False

    def test_exactly_at_zone_boundary(self, engine: SettlementRuleEngine) -> None:
        """Exactly 4 hours before settlement is at zone boundary → True (inclusive)."""
        now = datetime(2026, 2, 15, 13, 0, 0, tzinfo=ET)
        assert engine.is_in_settlement_zone("KXBTC-260215-T95000", now=now) is True

    def test_after_settlement(self, engine: SettlementRuleEngine) -> None:
        """After settlement time → False."""
        now = datetime(2026, 2, 15, 18, 0, 0, tzinfo=ET)
        assert engine.is_in_settlement_zone("KXBTC-260215-T95000", now=now) is False

    def test_thirty_min_before_settlement(self, engine: SettlementRuleEngine) -> None:
        """30 minutes before settlement is deep in zone → True."""
        now = datetime(2026, 2, 15, 16, 30, 0, tzinfo=ET)
        assert engine.is_in_settlement_zone("KXBTC-260215-T95000", now=now) is True

    def test_custom_zone_hours(self) -> None:
        """Custom 8-hour zone extends detection range."""
        engine = SettlementRuleEngine(settlement_zone_hours=8.0)
        # 6 hours before settlement (within 8h zone but outside default 4h)
        now = datetime(2026, 2, 15, 11, 0, 0, tzinfo=ET)
        assert engine.is_in_settlement_zone("KXBTC-260215-T95000", now=now) is True


# -----------------------------------------------------------------------
# TestHoursToSettlement (~4 tests)
# -----------------------------------------------------------------------


class TestHoursToSettlement:
    """Tests for hours_to_settlement() calculation."""

    def test_three_hours_before(self, engine: SettlementRuleEngine) -> None:
        """3 hours before settlement → approximately 3.0."""
        now = datetime(2026, 2, 15, 14, 0, 0, tzinfo=ET)
        hours = engine.hours_to_settlement("KXBTC-260215-T95000", now=now)
        assert hours is not None
        assert hours == pytest.approx(3.0, abs=0.01)

    def test_at_settlement_time(self, engine: SettlementRuleEngine) -> None:
        """At settlement time → 0.0."""
        now = datetime(2026, 2, 15, 17, 0, 0, tzinfo=ET)
        hours = engine.hours_to_settlement("KXBTC-260215-T95000", now=now)
        assert hours is not None
        assert hours == pytest.approx(0.0, abs=0.01)

    def test_after_settlement(self, engine: SettlementRuleEngine) -> None:
        """2 hours after settlement → -2.0."""
        now = datetime(2026, 2, 15, 19, 0, 0, tzinfo=ET)
        hours = engine.hours_to_settlement("KXBTC-260215-T95000", now=now)
        assert hours is not None
        assert hours == pytest.approx(-2.0, abs=0.01)

    def test_unparseable_returns_none(self, engine: SettlementRuleEngine) -> None:
        """Unparseable contract → None."""
        assert engine.hours_to_settlement("NOT-A-CONTRACT") is None


# -----------------------------------------------------------------------
# TestEdgeBoost (~6 tests)
# -----------------------------------------------------------------------


class TestEdgeBoost:
    """Tests for settlement_edge_boost() multiplier calculation."""

    def test_at_zone_boundary_no_boost(self, engine: SettlementRuleEngine) -> None:
        """At zone boundary (4h remaining): multiplier = 1.0."""
        boost = engine.settlement_edge_boost(
            hours_remaining=4.0,
            base_confidence=0.85,
        )
        assert boost == pytest.approx(1.0)

    def test_at_settlement_max_boost(self, engine: SettlementRuleEngine) -> None:
        """At settlement (0h remaining): multiplier = 1.0 + boost_factor."""
        boost = engine.settlement_edge_boost(
            hours_remaining=0.0,
            base_confidence=0.85,
            boost_factor=0.5,
        )
        assert boost == pytest.approx(1.5)

    def test_mid_zone_interpolation(self, engine: SettlementRuleEngine) -> None:
        """At midpoint (2h remaining in 4h zone): multiplier = 1.25."""
        boost = engine.settlement_edge_boost(
            hours_remaining=2.0,
            base_confidence=0.85,
            boost_factor=0.5,
        )
        assert boost == pytest.approx(1.25)

    def test_low_confidence_no_boost(self, engine: SettlementRuleEngine) -> None:
        """Low confidence (0.5) → 1.0 regardless of proximity."""
        boost = engine.settlement_edge_boost(
            hours_remaining=0.0,
            base_confidence=0.5,
            boost_factor=0.5,
        )
        assert boost == pytest.approx(1.0)

    def test_outside_zone_no_boost(self, engine: SettlementRuleEngine) -> None:
        """Outside zone (8h remaining in 4h zone) → 1.0."""
        boost = engine.settlement_edge_boost(
            hours_remaining=8.0,
            base_confidence=0.85,
            boost_factor=0.5,
        )
        assert boost == pytest.approx(1.0)

    def test_custom_boost_factor(self, engine: SettlementRuleEngine) -> None:
        """Custom boost_factor = 1.0 → max multiplier = 2.0."""
        boost = engine.settlement_edge_boost(
            hours_remaining=0.0,
            base_confidence=0.85,
            boost_factor=1.0,
        )
        assert boost == pytest.approx(2.0)

    def test_exactly_threshold_confidence_no_boost(self, engine: SettlementRuleEngine) -> None:
        """Confidence exactly 0.7 → no boost (must be strictly > 0.7)."""
        boost = engine.settlement_edge_boost(
            hours_remaining=0.0,
            base_confidence=0.7,
            boost_factor=0.5,
        )
        assert boost == pytest.approx(1.0)

    def test_negative_hours_no_boost(self, engine: SettlementRuleEngine) -> None:
        """After settlement (negative hours) → 1.0."""
        boost = engine.settlement_edge_boost(
            hours_remaining=-1.0,
            base_confidence=0.85,
            boost_factor=0.5,
        )
        assert boost == pytest.approx(1.0)


# -----------------------------------------------------------------------
# TestDSTEdgeCases (~5 tests)
# -----------------------------------------------------------------------


class TestDSTEdgeCases:
    """Tests for correct DST handling (EST vs EDT)."""

    def test_est_january_settlement(self, engine: SettlementRuleEngine) -> None:
        """January = EST (UTC-5). 5PM ET = 10PM UTC."""
        window = engine.get_settlement_window("KXBTC-260115-T95000")
        assert window is not None
        settlement_utc = window.observation_end.astimezone(UTC)
        assert settlement_utc.hour == 22  # 17 + 5 = 22 UTC

    def test_edt_july_settlement(self, engine: SettlementRuleEngine) -> None:
        """July = EDT (UTC-4). 5PM ET = 9PM UTC."""
        window = engine.get_settlement_window("KXBTC-260715-T95000")
        assert window is not None
        settlement_utc = window.observation_end.astimezone(UTC)
        assert settlement_utc.hour == 21  # 17 + 4 = 21 UTC

    def test_dst_spring_forward_march(self, engine: SettlementRuleEngine) -> None:
        """March 8 2026 is spring-forward (EST→EDT). Settlement still at 5PM ET."""
        # DST 2026: spring forward March 8
        window = engine.get_settlement_window("KXBTC-260309-T95000")
        assert window is not None
        # Day after spring-forward: EDT (UTC-4)
        settlement_utc = window.observation_end.astimezone(UTC)
        assert settlement_utc.hour == 21  # 17 + 4 = 21 UTC (EDT)

    def test_dst_fall_back_november(self, engine: SettlementRuleEngine) -> None:
        """November 1 2026 is fall-back (EDT→EST). Settlement still at 5PM ET."""
        # DST 2026: fall back November 1
        window = engine.get_settlement_window("KXBTC-261102-T95000")
        assert window is not None
        # Day after fall-back: EST (UTC-5)
        settlement_utc = window.observation_end.astimezone(UTC)
        assert settlement_utc.hour == 22  # 17 + 5 = 22 UTC (EST)

    def test_utc_input_correctly_converted(self, engine: SettlementRuleEngine) -> None:
        """UTC now is correctly compared to ET settlement time."""
        # 5PM ET on Feb 15 in EST = 10PM UTC
        # Pass now as 9PM UTC (1 hour before settlement)
        now_utc = datetime(2026, 2, 15, 21, 0, 0, tzinfo=UTC)
        hours = engine.hours_to_settlement("KXBTC-260215-T95000", now=now_utc)
        assert hours is not None
        assert hours == pytest.approx(1.0, abs=0.01)


# -----------------------------------------------------------------------
# TestUnparseableContracts (~4 tests)
# -----------------------------------------------------------------------


class TestUnparseableContracts:
    """Tests for graceful handling of non-crypto / malformed IDs."""

    def test_non_crypto_prefix(self, engine: SettlementRuleEngine) -> None:
        """NFL-style prefix → None."""
        assert engine.get_settlement_window("KXNFL-26-WIN-KC") is None
        assert engine.is_in_settlement_zone("KXNFL-26-WIN-KC") is False

    def test_empty_string(self, engine: SettlementRuleEngine) -> None:
        """Empty string → None / False."""
        assert engine.get_settlement_window("") is None
        assert engine.is_in_settlement_zone("") is False
        assert engine.hours_to_settlement("") is None

    def test_malformed_crypto_id(self, engine: SettlementRuleEngine) -> None:
        """Malformed KXBTC ID (missing direction/strike) → None."""
        assert engine.get_settlement_window("KXBTC-260215") is None
        assert engine.hours_to_settlement("KXBTC-260215") is None

    def test_nfl_contract_id(self, engine: SettlementRuleEngine) -> None:
        """Completely non-crypto contract → None / False."""
        assert engine.get_settlement_window("NFL-SB-2026-KC-WIN") is None
        assert engine.is_in_settlement_zone("NFL-SB-2026-KC-WIN") is False


# -----------------------------------------------------------------------
# TestConstructor
# -----------------------------------------------------------------------


class TestConstructor:
    """Tests for SettlementRuleEngine constructor validation."""

    def test_default_zone_hours(self) -> None:
        """Default settlement zone is 4 hours."""
        engine = SettlementRuleEngine()
        assert engine.settlement_zone_hours == 4.0

    def test_custom_zone_hours(self) -> None:
        """Custom zone hours are stored."""
        engine = SettlementRuleEngine(settlement_zone_hours=8.0)
        assert engine.settlement_zone_hours == 8.0

    def test_invalid_zone_hours_raises(self) -> None:
        """Non-positive zone hours raise ValueError."""
        with pytest.raises(ValueError, match="positive"):
            SettlementRuleEngine(settlement_zone_hours=0.0)
        with pytest.raises(ValueError, match="positive"):
            SettlementRuleEngine(settlement_zone_hours=-1.0)


# -----------------------------------------------------------------------
# TestParseSettlementTime (internal helper, direct tests)
# -----------------------------------------------------------------------


class TestParseSettlementTime:
    """Tests for the internal _parse_settlement_time helper."""

    def test_numeric_defaults_to_5pm(self) -> None:
        """Numeric format always uses 17:00 ET."""
        st = _parse_settlement_time("KXBTC-260215-T95000")
        assert st is not None
        assert st.hour == 17
        assert st.tzinfo == ET

    def test_alpha_extracts_hour(self) -> None:
        """Alpha format extracts hour from contract ID."""
        st = _parse_settlement_time("KXBTC-26FEB2017-B69000")
        assert st is not None
        assert st.hour == 17
        assert st.day == 20
        assert st.month == 2

    def test_alpha_different_hour(self) -> None:
        """Alpha format with different hour (e.g., 12 = noon)."""
        st = _parse_settlement_time("KXBTC-26FEB2012-B69000")
        assert st is not None
        assert st.hour == 12

    def test_case_insensitive(self) -> None:
        """Contract IDs are case-insensitive."""
        st = _parse_settlement_time("kxbtc-260215-t95000")
        assert st is not None
        assert st.hour == 17
