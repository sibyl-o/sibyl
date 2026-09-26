"""Property-based tests using Hypothesis for core mathematical invariants.

Tests cover:
1. Contract parsers — fuzz contract IDs, never crash, no cross-domain collisions
2. Kelly fraction — bounded, monotonic, shrinkage behavior
3. Risk gates — KillSwitch always blocks when tripped, PositionLimits blocks at max
4. Price/probability invariants — cents in [1,99], YES+NO=100
5. PnL tracker — round-trip realized PnL, total=realized+unrealized
"""

from __future__ import annotations

import math

from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto.parser import CryptoContractParser
from sibyl.domains.economics.parser import EconomicsContractParser
from sibyl.domains.equities.parser import EquitiesContractParser
from sibyl.domains.mlb.parser import MLBContractParser
from sibyl.domains.nfl.parser import NFLContractParser
from sibyl.domains.nhl.parser import NHLContractParser
from sibyl.domains.weather.parser import WeatherContractParser
from sibyl.markets.base import Position, Side
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.risk.kill_switch import KillSwitch, KillSwitchConfig
from sibyl.risk.position_limits import LimitConfig, PositionLimitChecker
from sibyl.trading.directional import DirectionalStrategy
from sibyl.trading.signal import Signal

# ---------------------------------------------------------------------------
# Strategy: contract-ID-like strings
# ---------------------------------------------------------------------------
# Alphabet that includes chars common in Kalshi contract IDs
_CONTRACT_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._"
contract_ids = st.text(alphabet=_CONTRACT_ALPHABET, min_size=0, max_size=60)

# All 7 domain parsers
ALL_PARSERS = [
    NFLContractParser(),
    CryptoContractParser(),
    EconomicsContractParser(),
    MLBContractParser(),
    NHLContractParser(),
    WeatherContractParser(),
    EquitiesContractParser(),
]

# Parsers that use domain-specific prefixes (excluding equities which matches bare tickers)
PREFIX_PARSERS = ALL_PARSERS[:-1]  # All except equities


# ===================================================================
# 1. Contract Parser Fuzzing
# ===================================================================


class TestContractParserFuzzing:
    """Fuzz all 7 domain contract parsers with random strings."""

    @settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
    @given(cid=contract_ids)
    def test_can_handle_never_crashes(self, cid: str) -> None:
        """can_handle() must always return a bool and never raise."""
        for parser in ALL_PARSERS:
            result = parser.can_handle(cid)
            assert isinstance(result, bool), (
                f"{parser.__class__.__name__}.can_handle({cid!r}) returned {type(result)}"
            )

    @settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
    @given(cid=contract_ids)
    def test_parse_never_crashes(self, cid: str) -> None:
        """parse() must return ContractMetadata | None and never raise."""
        for parser in ALL_PARSERS:
            result = parser.parse(cid)
            assert result is None or isinstance(result, ContractMetadata), (
                f"{parser.__class__.__name__}.parse({cid!r}) returned {type(result)}"
            )

    @settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
    @given(cid=contract_ids)
    def test_parse_returns_none_when_not_handled(self, cid: str) -> None:
        """If can_handle() is False, parse() should return None (defensive)."""
        for parser in ALL_PARSERS:
            if not parser.can_handle(cid):
                result = parser.parse(cid)
                assert result is None, (
                    f"{parser.__class__.__name__}: can_handle=False but parse returned {result}"
                )

    @settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
    @given(cid=contract_ids)
    def test_no_two_prefix_parsers_claim_same_id(self, cid: str) -> None:
        """At most one prefix-based parser should claim a given contract ID.

        Equities is excluded because its simple ticker regex can overlap with
        short strings that happen to look like tickers. Among the 6 prefix-based
        parsers (NFL, Crypto, Economics, MLB, NHL, Weather), at most one should
        return True from can_handle() for any given string.
        """
        claimants = [
            parser.__class__.__name__ for parser in PREFIX_PARSERS if parser.can_handle(cid)
        ]
        assert len(claimants) <= 1, f"Multiple prefix parsers claimed {cid!r}: {claimants}"

    @settings(max_examples=200, suppress_health_check=[HealthCheck.too_slow])
    @given(cid=st.text(min_size=0, max_size=30))
    def test_can_handle_with_arbitrary_unicode(self, cid: str) -> None:
        """can_handle() must not crash on arbitrary unicode strings."""
        for parser in ALL_PARSERS:
            result = parser.can_handle(cid)
            assert isinstance(result, bool)


class TestContractParserValidPatterns:
    """Test parse() on structurally valid contract IDs."""

    @settings(max_examples=200)
    @given(
        yy=st.integers(min_value=20, max_value=35),
        team=st.sampled_from(["KC", "BUF", "SF", "DAL", "PHI", "DET", "BAL", "GB"]),
    )
    def test_nfl_win_contracts(self, yy: int, team: str) -> None:
        """Valid NFL win contracts always parse with correct domain."""
        cid = f"KXNFL-{yy:02d}-WIN-{team}"
        parser = NFLContractParser()
        assert parser.can_handle(cid)
        meta = parser.parse(cid)
        assert meta is not None
        assert meta.domain == "nfl"
        assert meta.contract_type == "win"
        assert meta.extra["team"] == team
        assert meta.extra["season"] == 2000 + yy

    @settings(max_examples=200)
    @given(
        yy=st.integers(min_value=20, max_value=35),
        dd=st.integers(min_value=1, max_value=28),
        month=st.sampled_from(
            ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
        ),
        direction=st.sampled_from(["T", "B"]),
        strike=st.integers(min_value=1000, max_value=200000),
    )
    def test_crypto_numeric_contracts(
        self, yy: int, dd: int, month: str, direction: str, strike: int
    ) -> None:
        """A crypto ticker yields its labels, and a direction only from the venue.

        #2283: the ``T``/``B`` letter names the rung, not the side that settles
        YES, so ``parse`` on the string alone refuses. The direction comes from
        the market object's ``strike_type`` — and the SAME ticker gets opposite
        directions from opposite ``strike_type`` values, which is the property
        a letter-derived direction cannot have.
        """
        # Alpha format: KXBTC-26FEB2017-B69000 (YY MON DD HH)
        cid = f"KXBTC-{yy:02d}{month}{dd:02d}17-{direction}{strike}"
        parser = CryptoContractParser()
        assert parser.can_handle(cid)
        assert parser.parse(cid) is None

        fields = parser.parse_expiry_fields(cid)
        assert fields is not None
        assert fields["asset"] == "BTC"
        assert fields["strike"] == strike
        assert "direction" not in fields

        above = parser.parse_from_market(
            {"ticker": cid, "strike_type": "greater", "floor_strike": strike}
        )
        below = parser.parse_from_market(
            {"ticker": cid, "strike_type": "less", "cap_strike": strike}
        )
        assert above is not None and below is not None
        assert above.domain == below.domain == "crypto"
        assert above.contract_type == "price_above"
        assert below.contract_type == "price_below"

    @settings(max_examples=200)
    @given(
        yy=st.integers(min_value=20, max_value=35),
        month=st.sampled_from(
            ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
        ),
    )
    def test_economics_cpi_contracts(self, yy: int, month: str) -> None:
        """Valid economics CPI contracts always parse correctly."""
        cid = f"KXCPI-{yy:02d}{month}"
        parser = EconomicsContractParser()
        assert parser.can_handle(cid)
        meta = parser.parse(cid)
        assert meta is not None
        assert meta.domain == "economics"
        assert meta.contract_type == "cpi"

    @settings(max_examples=200)
    @given(
        yy=st.integers(min_value=20, max_value=35),
        team=st.sampled_from(["NYY", "LAD", "BOS", "HOU", "ATL", "SD", "CHC"]),
    )
    def test_mlb_win_contracts(self, yy: int, team: str) -> None:
        """Valid MLB win contracts always parse correctly."""
        cid = f"KXMLB-{yy:02d}-WIN-{team}"
        parser = MLBContractParser()
        assert parser.can_handle(cid)
        meta = parser.parse(cid)
        assert meta is not None
        assert meta.domain == "mlb"
        assert meta.contract_type == "win"

    @settings(max_examples=200)
    @given(
        yy=st.integers(min_value=20, max_value=35),
        team=st.sampled_from(["BOS", "TOR", "EDM", "COL", "NYR", "TB", "VGK"]),
    )
    def test_nhl_cup_contracts(self, yy: int, team: str) -> None:
        """Valid NHL Stanley Cup contracts always parse correctly."""
        cid = f"KXNHL-{yy:02d}-{team}"
        parser = NHLContractParser()
        assert parser.can_handle(cid)
        meta = parser.parse(cid)
        assert meta is not None
        assert meta.domain == "nhl"
        assert meta.contract_type == "stanley_cup"

    @settings(max_examples=200)
    @given(
        yy=st.integers(min_value=24, max_value=30),
        month=st.sampled_from(
            ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
        ),
        dd=st.integers(min_value=1, max_value=28),
        city=st.sampled_from(["CHI", "NYC", "LA", "MIA", "DEN", "ATL"]),
        temp=st.integers(min_value=-20, max_value=120),
    )
    def test_weather_high_contracts(
        self, yy: int, month: str, dd: int, city: str, temp: int
    ) -> None:
        """Valid weather high-temp contracts always parse correctly."""
        cid = f"KXHIGH-{yy:02d}{month}{dd:02d}-{city}-T{temp}"
        parser = WeatherContractParser()
        assert parser.can_handle(cid)
        meta = parser.parse(cid)
        assert meta is not None
        assert meta.domain == "weather"
        assert meta.contract_type == "daily_high"
        assert meta.extra["city"] == city
        assert meta.extra["threshold"] == temp


# ===================================================================
# 2. Kelly Fraction Calculations
# ===================================================================


class TestKellyFraction:
    """Property tests for the bounded Kelly criterion and Baker-McHale shrinkage."""

    @settings(max_examples=200)
    @given(
        p=st.floats(min_value=0.01, max_value=0.99),
        c=st.floats(min_value=0.01, max_value=0.99),
    )
    def test_bounded_kelly_in_valid_range(self, p: float, c: float) -> None:
        """Kelly fraction is always in [0, 1] before capping."""
        frac = DirectionalStrategy._bounded_kelly(p, c)
        assert 0.0 <= frac <= 1.0, f"Kelly frac {frac} out of [0,1] for p={p}, c={c}"

    @settings(max_examples=200)
    @given(
        p=st.floats(min_value=0.01, max_value=0.99),
        c=st.floats(min_value=0.01, max_value=0.99),
    )
    def test_bounded_kelly_zero_when_no_edge(self, p: float, c: float) -> None:
        """Kelly fraction is 0 when model probability <= market price."""
        assume(p <= c)
        frac = DirectionalStrategy._bounded_kelly(p, c)
        assert frac == 0.0, f"Expected 0 when p={p} <= c={c}, got {frac}"

    @settings(max_examples=200)
    @given(
        c=st.floats(min_value=0.05, max_value=0.90),
        edge1=st.floats(min_value=0.01, max_value=0.30),
        edge2=st.floats(min_value=0.01, max_value=0.30),
    )
    def test_bounded_kelly_monotonic_with_edge(self, c: float, edge1: float, edge2: float) -> None:
        """Kelly fraction increases (or stays same) as edge increases, for fixed c."""
        p1 = min(c + edge1, 0.99)
        p2 = min(c + edge2, 0.99)
        assume(p1 > c and p2 > c)
        f1 = DirectionalStrategy._bounded_kelly(p1, c)
        f2 = DirectionalStrategy._bounded_kelly(p2, c)
        if edge2 > edge1:
            assert f2 >= f1 - 1e-9, f"Kelly not monotonic: edge {edge1}->{edge2}, frac {f1}->{f2}"
        elif edge1 > edge2:
            assert f1 >= f2 - 1e-9, f"Kelly not monotonic: edge {edge2}->{edge1}, frac {f2}->{f1}"

    @settings(max_examples=200)
    @given(
        p=st.floats(min_value=0.01, max_value=0.99),
        c=st.floats(min_value=0.01, max_value=0.99),
    )
    def test_bounded_kelly_symmetry_at_equality(self, p: float, c: float) -> None:
        """Kelly fraction is exactly 0 at the boundary p == c."""
        frac = DirectionalStrategy._bounded_kelly(c, c)
        assert frac == 0.0, f"Kelly frac should be 0 when p==c, got {frac}"

    @settings(max_examples=200)
    @given(
        kelly_frac=st.floats(min_value=0.0, max_value=1.0),
        edge=st.floats(min_value=0.0, max_value=0.5),
        n_effective=st.floats(min_value=0.0, max_value=10000.0),
    )
    def test_shrinkage_bounded(self, kelly_frac: float, edge: float, n_effective: float) -> None:
        """Baker-McHale shrinkage result is always in [0, kelly_frac]."""
        result = DirectionalStrategy._apply_shrinkage(kelly_frac, edge, n_effective)
        assert 0.0 <= result <= kelly_frac + 1e-12, (
            f"Shrinkage out of bounds: {result} not in [0, {kelly_frac}]"
        )

    @settings(max_examples=200)
    @given(
        kelly_frac=st.floats(min_value=0.01, max_value=0.5),
        n_effective=st.floats(min_value=1.0, max_value=10000.0),
    )
    def test_shrinkage_zero_edge_returns_zero(self, kelly_frac: float, n_effective: float) -> None:
        """When edge is 0 or negative, shrinkage returns 0."""
        assert DirectionalStrategy._apply_shrinkage(kelly_frac, 0.0, n_effective) == 0.0
        assert DirectionalStrategy._apply_shrinkage(kelly_frac, -0.05, n_effective) == 0.0

    @settings(max_examples=200)
    @given(
        kelly_frac=st.floats(min_value=0.01, max_value=0.5),
        edge=st.floats(min_value=0.01, max_value=0.3),
        n1=st.floats(min_value=10.0, max_value=5000.0),
        n2=st.floats(min_value=10.0, max_value=5000.0),
    )
    def test_shrinkage_increases_with_n_effective(
        self, kelly_frac: float, edge: float, n1: float, n2: float
    ) -> None:
        """Larger n_effective means less shrinkage (closer to original kelly_frac)."""
        s1 = DirectionalStrategy._apply_shrinkage(kelly_frac, edge, n1)
        s2 = DirectionalStrategy._apply_shrinkage(kelly_frac, edge, n2)
        if n2 > n1:
            assert s2 >= s1 - 1e-12, (
                f"Higher n_effective should mean less shrinkage: n={n1}->{n2}, shrunk={s1}->{s2}"
            )

    @settings(max_examples=200)
    @given(
        kelly_frac=st.floats(min_value=0.01, max_value=0.5),
        n_effective=st.floats(min_value=100.0, max_value=5000.0),
        edge1=st.floats(min_value=0.01, max_value=0.3),
        edge2=st.floats(min_value=0.01, max_value=0.3),
    )
    def test_shrinkage_increases_with_edge(
        self, kelly_frac: float, n_effective: float, edge1: float, edge2: float
    ) -> None:
        """Larger edge means less shrinkage (more confidence in the signal)."""
        s1 = DirectionalStrategy._apply_shrinkage(kelly_frac, edge1, n_effective)
        s2 = DirectionalStrategy._apply_shrinkage(kelly_frac, edge2, n_effective)
        if edge2 > edge1:
            assert s2 >= s1 - 1e-12, (
                f"Higher edge should mean less shrinkage: edge={edge1}->{edge2}, shrunk={s1}->{s2}"
            )


# ===================================================================
# 3. Risk Gate Properties
# ===================================================================


def _make_signal(
    contract_id: str = "TEST-001",
    price_cents: int = 50,
    quantity: int = 10,
    edge_cents: int = 5,
) -> Signal:
    """Helper to build a valid Signal for risk gate tests."""
    return Signal(
        contract_id=contract_id,
        side=Side.YES,
        quantity=quantity,
        price_cents=price_cents,
        edge_cents=edge_cents,
        model_prob=0.55,
        confidence=0.7,
        strategy="test",
    )


class TestKillSwitchProperties:
    """Property tests for the KillSwitch risk gate.

    No hypothesis deadline (#2370): these properties are arithmetic, not timing. The
    first example of each test pays one-time setup, which under a loaded CPU ran
    253-698 ms against the default 200 ms deadline and failed as FlakyFailure
    ("falsified on the first call but not on a subsequent one"), on trees that did not
    touch the kill switch.
    """

    @settings(max_examples=200, deadline=None)
    @given(initial_equity=st.integers(min_value=1000, max_value=10_000_000))
    def test_always_blocks_when_tripped(self, initial_equity: int) -> None:
        """Once triggered, KillSwitch.is_triggered is always True until reset."""
        ks = KillSwitch(initial_equity_cents=initial_equity)
        ks.manual_trigger(reason="test")
        assert ks.is_triggered is True

    @settings(max_examples=200, deadline=None)
    @given(
        initial_equity=st.integers(min_value=10000, max_value=10_000_000),
        loss_pct=st.floats(min_value=0.0, max_value=0.99),
    )
    def test_triggers_at_daily_loss_threshold(self, initial_equity: int, loss_pct: float) -> None:
        """KillSwitch triggers when daily loss exceeds max_daily_loss_pct."""
        config = KillSwitchConfig(max_daily_loss_pct=0.10, max_drawdown_pct=1.0)
        ks = KillSwitch(initial_equity_cents=initial_equity, config=config)

        new_equity = int(initial_equity * (1.0 - loss_pct))
        new_equity = max(0, new_equity)
        ks.update_equity(new_equity)

        if loss_pct >= 0.10:
            assert ks.is_triggered, f"Expected trigger at {loss_pct:.1%} loss (threshold 10%)"
        else:
            assert not ks.is_triggered, f"Should not trigger at {loss_pct:.1%} loss (threshold 10%)"

    @settings(max_examples=200, deadline=None)
    @given(initial_equity=st.integers(min_value=10000, max_value=10_000_000))
    def test_reset_clears_triggered(self, initial_equity: int) -> None:
        """After reset(), is_triggered is False."""
        ks = KillSwitch(initial_equity_cents=initial_equity)
        ks.manual_trigger(reason="test")
        assert ks.is_triggered
        ks.reset()
        assert not ks.is_triggered

    @settings(max_examples=200, deadline=None)
    @given(
        initial=st.integers(min_value=10000, max_value=10_000_000),
        current=st.integers(min_value=0, max_value=10_000_000),
    )
    def test_drawdown_pct_non_negative(self, initial: int, current: int) -> None:
        """Drawdown percentage should always be >= 0."""
        ks = KillSwitch(initial_equity_cents=initial)
        ks.update_equity(current)
        assert ks.drawdown_pct >= 0.0


class TestPositionLimitsProperties:
    """Property tests for the PositionLimitChecker."""

    @settings(max_examples=200)
    @given(
        bankroll=st.integers(min_value=10000, max_value=10_000_000),
        price=st.integers(min_value=1, max_value=99),
        qty=st.integers(min_value=1, max_value=10000),
    )
    def test_blocks_when_position_exceeds_max(self, bankroll: int, price: int, qty: int) -> None:
        """Signals that exceed max_position_pct are blocked or reduced."""
        config = LimitConfig(
            max_position_pct=0.05,
            max_exposure_pct=1.0,
            max_correlation_pct=1.0,
            min_bankroll_reserve_pct=0.0,
        )
        checker = PositionLimitChecker(bankroll_cents=bankroll, config=config)
        signal = _make_signal(price_cents=price, quantity=qty)

        max_cost = int(bankroll * 0.05)
        signal_cost = price * qty

        result = checker.check(signal, positions=[])

        if signal_cost <= max_cost:
            # Should be approved (no existing positions)
            assert result.approved, f"Should approve: cost {signal_cost} <= max {max_cost}"
        else:
            # Should be blocked or reduced
            if result.approved:
                # Was reduced — new cost must be within limit
                new_cost = result.signal.price_cents * result.signal.quantity
                assert new_cost <= max_cost, (
                    f"Reduced signal cost {new_cost} still exceeds max {max_cost}"
                )
            # If not approved, that's correct — blocked

    @settings(max_examples=200)
    @given(
        bankroll=st.integers(min_value=10000, max_value=10_000_000),
        price=st.integers(min_value=1, max_value=99),
    )
    def test_zero_quantity_signals_always_pass(self, bankroll: int, price: int) -> None:
        """A signal with quantity 0 has zero cost and should always pass."""
        config = LimitConfig(min_bankroll_reserve_pct=0.0)
        checker = PositionLimitChecker(bankroll_cents=bankroll, config=config)
        signal = _make_signal(price_cents=price, quantity=0)
        result = checker.check(signal, positions=[])
        assert result.approved

    @settings(max_examples=200)
    @given(
        bankroll=st.integers(min_value=100000, max_value=10_000_000),
        price=st.integers(min_value=1, max_value=99),
        qty=st.integers(min_value=1, max_value=100),
    )
    def test_exit_signals_bypass_limits(self, bankroll: int, price: int, qty: int) -> None:
        """Signals marked as exits always bypass position limit checks."""
        config = LimitConfig(
            max_position_pct=0.001,  # Very restrictive
            max_exposure_pct=0.001,
            min_bankroll_reserve_pct=0.99,
        )
        checker = PositionLimitChecker(bankroll_cents=bankroll, config=config)
        signal = _make_signal(price_cents=price, quantity=qty)
        signal.metadata = {"exit": True}
        result = checker.check(signal, positions=[])
        assert result.approved, "Exit signals should always be approved"


# ===================================================================
# 4. Price / Probability Invariants
# ===================================================================


class TestPriceProbabilityInvariants:
    """Property tests for prediction market price/probability relationships."""

    @settings(max_examples=200)
    @given(price_cents=st.integers(min_value=1, max_value=99))
    def test_yes_no_sum_to_100(self, price_cents: int) -> None:
        """YES price + NO price = 100 cents for any binary contract."""
        no_price = 100 - price_cents
        assert price_cents + no_price == 100

    @settings(max_examples=200)
    @given(price_cents=st.integers(min_value=1, max_value=99))
    def test_implied_probability_in_0_1(self, price_cents: int) -> None:
        """Implied probability = price / 100 is always in (0, 1)."""
        implied_prob = price_cents / 100.0
        assert 0.0 < implied_prob < 1.0

    @settings(max_examples=200)
    @given(
        prob=st.floats(min_value=0.01, max_value=0.99),
    )
    def test_prob_to_cents_round_trip(self, prob: float) -> None:
        """Converting probability to cents and back preserves value within rounding."""
        cents = round(prob * 100)
        cents = max(1, min(99, cents))
        recovered = cents / 100.0
        assert abs(recovered - prob) <= 0.005 + 1e-9, (
            f"Round-trip error: {prob} -> {cents} -> {recovered}"
        )

    @settings(max_examples=200)
    @given(
        yes_price=st.integers(min_value=1, max_value=99),
        qty=st.integers(min_value=1, max_value=1000),
    )
    def test_position_pnl_symmetry(self, yes_price: int, qty: int) -> None:
        """YES position PnL + NO position PnL = 0 for same entry and market price.

        If you buy YES@P and someone else buys NO@(100-P), their combined
        payout is 100*qty, which equals their combined cost: P*qty + (100-P)*qty.
        """
        no_price = 100 - yes_price
        pos_yes = Position(
            contract_id="TEST",
            side=Side.YES,
            quantity=qty,
            avg_entry_cents=yes_price,
        )
        pos_no = Position(
            contract_id="TEST",
            side=Side.NO,
            quantity=qty,
            avg_entry_cents=no_price,
        )
        # At any market YES price, the combined unrealized PnL is 0
        # because YES gain = NO loss and vice versa.
        for market_yes in range(1, 100):
            pnl_yes = pos_yes.unrealized_pnl_cents(market_yes)
            pnl_no = pos_no.unrealized_pnl_cents(market_yes)
            assert pnl_yes + pnl_no == 0, (
                f"YES PnL ({pnl_yes}) + NO PnL ({pnl_no}) != 0 at market={market_yes}"
            )


# ===================================================================
# 5. PnL Tracker Invariants
# ===================================================================


class TestPnLTrackerInvariants:
    """Property tests for PnL tracker accounting invariants."""

    @settings(max_examples=200)
    @given(
        initial_equity=st.integers(min_value=10000, max_value=10_000_000),
        buy_price=st.integers(min_value=1, max_value=99),
        sell_price=st.integers(min_value=1, max_value=99),
        qty=st.integers(min_value=1, max_value=100),
    )
    def test_round_trip_realized_pnl(
        self, initial_equity: int, buy_price: int, sell_price: int, qty: int
    ) -> None:
        """Round-trip (buy YES + sell YES) realized PnL = (sell_price - buy_price) * qty.

        In binary markets, selling YES at sell_price means buying NO at (100 - sell_price).
        The PnL tracker computes:
        exit_price = 100 - no_price = 100 - (100 - sell_price) = sell_price.
        So realized PnL = (sell_price - buy_price) * qty.
        """
        tracker = PnLTracker(initial_equity_cents=initial_equity)

        # Open: buy YES at buy_price
        tracker.record_fill("TEST-001", Side.YES, buy_price, qty)

        # Close: sell by buying NO at (100 - sell_price)
        no_close_price = 100 - sell_price
        tracker.record_fill("TEST-001", Side.NO, no_close_price, qty)

        expected_pnl = (sell_price - buy_price) * qty
        assert tracker.realized_pnl_cents == expected_pnl, (
            f"Expected realized PnL {expected_pnl}, got {tracker.realized_pnl_cents}. "
            f"buy@{buy_price}, sell@{sell_price} (NO@{no_close_price}), qty={qty}"
        )

    @settings(max_examples=200)
    @given(
        initial_equity=st.integers(min_value=10000, max_value=10_000_000),
        buy_price=st.integers(min_value=1, max_value=99),
        sell_price=st.integers(min_value=1, max_value=99),
        qty=st.integers(min_value=1, max_value=100),
    )
    def test_total_equity_after_round_trip(
        self, initial_equity: int, buy_price: int, sell_price: int, qty: int
    ) -> None:
        """After a complete round-trip, total equity = initial + realized PnL."""
        tracker = PnLTracker(initial_equity_cents=initial_equity)

        tracker.record_fill("TEST-001", Side.YES, buy_price, qty)
        no_close_price = 100 - sell_price
        tracker.record_fill("TEST-001", Side.NO, no_close_price, qty)

        expected_pnl = (sell_price - buy_price) * qty
        # After round-trip, unrealized = 0, so equity = initial + realized
        assert tracker.total_equity_cents == initial_equity + expected_pnl

    @settings(max_examples=200)
    @given(
        initial_equity=st.integers(min_value=10000, max_value=10_000_000),
        price=st.integers(min_value=1, max_value=99),
        qty=st.integers(min_value=1, max_value=100),
    )
    def test_total_pnl_decomposition(self, initial_equity: int, price: int, qty: int) -> None:
        """total_equity = initial + realized + unrealized always."""
        tracker = PnLTracker(initial_equity_cents=initial_equity)

        # Open a position
        tracker.record_fill("TEST-001", Side.YES, price, qty)

        # total_equity should be initial + realized(0) + unrealized(0, not refreshed)
        expected = initial_equity + tracker.realized_pnl_cents + tracker.unrealized_pnl_cents
        assert tracker.total_equity_cents == expected

    @settings(max_examples=200)
    @given(
        initial_equity=st.integers(min_value=10000, max_value=10_000_000),
        price=st.integers(min_value=1, max_value=99),
        qty=st.integers(min_value=1, max_value=100),
    )
    def test_settlement_yes_win_pnl(self, initial_equity: int, price: int, qty: int) -> None:
        """YES settlement on YES position: PnL = (100 - entry) * qty."""
        tracker = PnLTracker(initial_equity_cents=initial_equity)

        tracker.record_settlement(
            contract_id="TEST-001",
            outcome_yes=True,
            quantity=qty,
            avg_entry_cents=price,
        )

        expected_pnl = (100 - price) * qty
        assert tracker.realized_pnl_cents == expected_pnl

    @settings(max_examples=200)
    @given(
        initial_equity=st.integers(min_value=10000, max_value=10_000_000),
        price=st.integers(min_value=1, max_value=99),
        qty=st.integers(min_value=1, max_value=100),
    )
    def test_settlement_no_win_pnl(self, initial_equity: int, price: int, qty: int) -> None:
        """NO outcome on YES position: PnL = -entry * qty (total loss)."""
        tracker = PnLTracker(initial_equity_cents=initial_equity)

        tracker.record_settlement(
            contract_id="TEST-001",
            outcome_yes=False,
            quantity=qty,
            avg_entry_cents=price,
        )

        expected_pnl = -price * qty
        assert tracker.realized_pnl_cents == expected_pnl

    @settings(max_examples=200)
    @given(initial_equity=st.integers(min_value=10000, max_value=10_000_000))
    def test_win_rate_bounds(self, initial_equity: int) -> None:
        """Win rate is always in [0, 1]."""
        tracker = PnLTracker(initial_equity_cents=initial_equity)
        assert 0.0 <= tracker.win_rate <= 1.0

        # After some settlements
        tracker.record_settlement("A", True, 1, 50)  # Win
        assert 0.0 <= tracker.win_rate <= 1.0

        tracker.record_settlement("B", False, 1, 50)  # Loss
        assert 0.0 <= tracker.win_rate <= 1.0

    @settings(max_examples=200)
    @given(
        initial_equity=st.integers(min_value=10000, max_value=10_000_000),
        prices=st.lists(
            st.integers(min_value=1, max_value=99),
            min_size=1,
            max_size=5,
        ),
        qtys=st.lists(
            st.integers(min_value=1, max_value=20),
            min_size=1,
            max_size=5,
        ),
    )
    def test_multiple_round_trips_accumulate(
        self, initial_equity: int, prices: list[int], qtys: list[int]
    ) -> None:
        """Multiple round-trips: realized PnL is the sum of individual round-trip PnLs."""
        tracker = PnLTracker(initial_equity_cents=initial_equity)
        n = min(len(prices), len(qtys))
        total_expected_pnl = 0

        for i in range(n):
            buy_price = prices[i]
            qty = qtys[i]
            cid = f"ROUND-{i}"

            # Open
            tracker.record_fill(cid, Side.YES, buy_price, qty)
            # Close at fixed exit price of 60 via NO
            sell_price = 60
            no_price = 100 - sell_price  # = 40
            tracker.record_fill(cid, Side.NO, no_price, qty)

            total_expected_pnl += (sell_price - buy_price) * qty

        assert tracker.realized_pnl_cents == total_expected_pnl


# ===================================================================
# Bonus: KL-Divergence Kelly mathematical properties
# ===================================================================


class TestKLKellyMathProperties:
    """Deep mathematical properties of the KL-divergence Kelly formula."""

    @settings(max_examples=200)
    @given(c=st.floats(min_value=0.05, max_value=0.95))
    def test_kelly_at_certainty_is_bounded(self, c: float) -> None:
        """Even at p=0.99, Kelly fraction stays below 1."""
        frac = DirectionalStrategy._bounded_kelly(0.99, c)
        assert frac <= 1.0

    @settings(max_examples=200)
    @given(
        p=st.floats(min_value=0.02, max_value=0.98),
        c=st.floats(min_value=0.02, max_value=0.98),
    )
    def test_kl_divergence_non_negative(self, p: float, c: float) -> None:
        """KL divergence D_KL(p||c) >= 0 always (Gibbs' inequality)."""
        # Clamp to avoid log(0)
        p_safe = max(1e-6, min(1 - 1e-6, p))
        c_safe = max(1e-6, min(1 - 1e-6, c))
        kl = p_safe * math.log(p_safe / c_safe) + (1 - p_safe) * math.log(
            (1 - p_safe) / (1 - c_safe)
        )
        assert kl >= -1e-10, f"KL divergence is negative: {kl} for p={p}, c={c}"

    @settings(max_examples=200)
    @given(c=st.floats(min_value=0.05, max_value=0.95))
    def test_kelly_increases_as_p_moves_away_from_c(self, c: float) -> None:
        """Kelly should be strictly increasing as p increases above c."""
        # Pick 3 increasing p values above c
        p_vals = [c + 0.01, c + 0.05, c + 0.10]
        p_vals = [min(0.99, p) for p in p_vals]
        fracs = [DirectionalStrategy._bounded_kelly(p, c) for p in p_vals]

        for i in range(len(fracs) - 1):
            if p_vals[i + 1] > p_vals[i]:
                assert fracs[i + 1] >= fracs[i] - 1e-10, (
                    f"Kelly not increasing: p={p_vals[i]}->p={p_vals[i + 1]}, "
                    f"frac={fracs[i]}->{fracs[i + 1]}"
                )
