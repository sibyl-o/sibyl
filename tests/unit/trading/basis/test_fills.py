"""tests/unit/trading/basis/test_fills.py — paper fill engine test matrix.

Every integer constant below was hand-derived from the binding fill rules and
cross-checked against the implementation. Scenario constants are anchored to
the MBT spec fixture (contract_size_coin=0.1, fee=100, slip=50, taker=26bps).

Worked OPEN derivation (the MBT reference case)
-----------------------------------------------
Inputs:
  futures_bid=6_290_000, futures_ask=6_292_000
  spot_bid=6_190_000, spot_ask=6_191_000
  contracts=2, contract_size_coin=0.1
  futures_fee_per_side_cents=100, slippage_cents_per_contract=50
  spot_taker_fee_bps=26

Step 1 — futures fill price (OPEN = sell at bid − slip):
  fut_price = 6_290_000 − 50 = 6_289_950

Step 2 — spot slippage (half-spread, min 1¢):
  spread = 6_191_000 − 6_190_000 = 1_000
  spot_slip = max(1, 1_000 // 2) = 500

Step 3 — spot fill price (OPEN = buy at ask + spot_slip):
  spot_price = 6_191_000 + 500 = 6_191_500

Step 4 — spot notional (RHAFZ):
  spot_notional = RHAFZ(6_191_500 × 0.1 × 2) = RHAFZ(1_238_300.0) = 1_238_300

Step 5 — spot_fill amount (BUY = negative):
  spot_fill = −1_238_300

Step 6 — futures_fee (one line, both contracts, one side):
  futures_fee = −(100 × 2) = −200

Step 7 — spot_fee (RHAFZ of notional × bps / 10_000):
  raw = 1_238_300 × 26 / 10_000 = 32_195_800 / 10_000 = 3_219.58
  spot_fee = −RHAFZ(3_219.58) = −3_220

Step 8 — slippage lines (amount_cents=0, detail carries embedded cents):
  slippage_futures embedded = 50 × 2 = 100¢
  slippage_spot embedded = RHAFZ(500 × 0.1 × 2) = RHAFZ(100.0) = 100¢

CLOSE derivation (same params, opposite directions)
---------------------------------------------------
  fut_price = 6_292_000 + 50 = 6_292_050
  spot_price = 6_190_000 − 500 = 6_189_500
  spot_notional = RHAFZ(6_189_500 × 0.1 × 2) = RHAFZ(1_237_900.0) = 1_237_900
  spot_fill = +1_237_900   (SELL = positive)
  futures_fee = −200
  spot_fee = −RHAFZ(1_237_900 × 26 / 10_000)
            = −RHAFZ(32_185_400 / 10_000)
            = −RHAFZ(3_218.54) = −3_219
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from sibyl.trading.basis.config import BasisHarvestConfig, ContractSpec
from sibyl.trading.basis.fills import LedgerLine, PairedFill, fill_pair
from sibyl.trading.basis.planner import BasisAction, BasisOrder, BasisQuote

# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------

# All timestamps share the same wall-clock for determinism.
TS = datetime(2026, 7, 3, 12, 0, tzinfo=UTC)

# Near and far expiries for OPEN/CLOSE/ROLL tests.
NEAR_EXPIRY = date(2026, 9, 19)
FAR_EXPIRY = date(2026, 12, 19)

# MBT reference ContractSpec — pre-registered MBT parameters.
MBT_SPEC = ContractSpec(
    kraken_symbol="XBTUSD",
    contract_size_coin=0.1,
    tick_cents_per_contract=50,
    slippage_cents_per_contract=50,
    futures_fee_per_side_cents=100,
)

# Config with the pre-registered 26bps Kraken taker and MBT contract table.
CONFIG = BasisHarvestConfig(spot_taker_fee_bps=26, contracts={"MBT": MBT_SPEC})


def _quote(
    *,
    root: str = "MBT",
    expiry: date = NEAR_EXPIRY,
    futures_bid: int,
    futures_ask: int,
    spot_bid: int,
    spot_ask: int,
) -> BasisQuote:
    return BasisQuote(
        root=root,
        expiry=expiry,
        futures_bid_cents=futures_bid,
        futures_ask_cents=futures_ask,
        quote_ts=TS,
        spot_bid_cents=spot_bid,
        spot_ask_cents=spot_ask,
        open_interest=None,
        prior_settlement_cents=None,
    )


# The canonical MBT reference quote used in OPEN/CLOSE tests.
REF_QUOTE = _quote(
    futures_bid=6_290_000,
    futures_ask=6_292_000,
    spot_bid=6_190_000,
    spot_ask=6_191_000,
)

# A far-leg quote used in ROLL tests.
FAR_QUOTE = _quote(
    expiry=FAR_EXPIRY,
    futures_bid=6_280_000,
    futures_ask=6_282_000,
    spot_bid=6_190_000,
    spot_ask=6_191_000,
)


def _order(action: BasisAction, contracts: int = 2, *, roll_to: date | None = None) -> BasisOrder:
    return BasisOrder(
        root="MBT",
        expiry=NEAR_EXPIRY,
        action=action,
        contracts=contracts,
        reason="test",
        roll_to_expiry=roll_to,
    )


# ---------------------------------------------------------------------------
# Test 1: OPEN — exact integer expectations (worked derivation in module docstring)
# ---------------------------------------------------------------------------


class TestOpenFill:
    def test_futures_price(self) -> None:
        """OPEN futures fill price = bid − slip = 6_290_000 − 50 = 6_289_950."""
        fill = fill_pair(_order(BasisAction.OPEN), REF_QUOTE, MBT_SPEC, CONFIG)
        assert fill.futures_price_cents == 6_289_950

    def test_spot_price(self) -> None:
        """OPEN spot fill price = ask + spot_slip = 6_191_000 + 500 = 6_191_500."""
        fill = fill_pair(_order(BasisAction.OPEN), REF_QUOTE, MBT_SPEC, CONFIG)
        assert fill.spot_price_cents == 6_191_500

    def test_spot_fill_amount(self) -> None:
        """spot_fill = −RHAFZ(6_191_500 × 0.1 × 2) = −1_238_300."""
        fill = fill_pair(_order(BasisAction.OPEN), REF_QUOTE, MBT_SPEC, CONFIG)
        spot_line = _find_line(fill, "spot_fill")
        assert spot_line.amount_cents == -1_238_300

    def test_futures_fill_amount_zero(self) -> None:
        """futures_fill is MARKED not paid → amount_cents=0 always."""
        fill = fill_pair(_order(BasisAction.OPEN), REF_QUOTE, MBT_SPEC, CONFIG)
        fut_line = _find_line(fill, "futures_fill")
        assert fut_line.amount_cents == 0

    def test_futures_fee(self) -> None:
        """futures_fee = −(100 × 2) = −200."""
        fill = fill_pair(_order(BasisAction.OPEN), REF_QUOTE, MBT_SPEC, CONFIG)
        fee_line = _find_line(fill, "futures_fee")
        assert fee_line.amount_cents == -200

    def test_spot_fee(self) -> None:
        """spot_fee = −RHAFZ(1_238_300 × 26 / 10_000) = −3_220."""
        fill = fill_pair(_order(BasisAction.OPEN), REF_QUOTE, MBT_SPEC, CONFIG)
        fee_line = _find_line(fill, "spot_fee")
        assert fee_line.amount_cents == -3_220

    def test_slippage_futures_amount_zero(self) -> None:
        """slippage_futures amount=0 (embedded in fill price, no double-count)."""
        fill = fill_pair(_order(BasisAction.OPEN), REF_QUOTE, MBT_SPEC, CONFIG)
        line = _find_line(fill, "slippage_futures")
        assert line.amount_cents == 0

    def test_slippage_spot_amount_zero(self) -> None:
        """slippage_spot amount=0 (embedded in fill price, no double-count)."""
        fill = fill_pair(_order(BasisAction.OPEN), REF_QUOTE, MBT_SPEC, CONFIG)
        line = _find_line(fill, "slippage_spot")
        assert line.amount_cents == 0

    def test_slippage_futures_detail_records_embedded_cents(self) -> None:
        """slippage_futures detail carries 50¢/ct × 2 = 100¢ embedded."""
        fill = fill_pair(_order(BasisAction.OPEN), REF_QUOTE, MBT_SPEC, CONFIG)
        line = _find_line(fill, "slippage_futures")
        assert "100" in line.detail

    def test_slippage_spot_detail_records_embedded_cents(self) -> None:
        """slippage_spot detail carries spot_slip=500 × 0.1 × 2 = 100¢ embedded."""
        fill = fill_pair(_order(BasisAction.OPEN), REF_QUOTE, MBT_SPEC, CONFIG)
        line = _find_line(fill, "slippage_spot")
        assert "100" in line.detail

    def test_order_preserved(self) -> None:
        """PairedFill carries the original order unchanged."""
        order = _order(BasisAction.OPEN)
        fill = fill_pair(order, REF_QUOTE, MBT_SPEC, CONFIG)
        assert fill.order is order

    def test_no_shadow_by_default(self) -> None:
        """leg_risk_shadow_cents is 0 when no shadow price supplied."""
        fill = fill_pair(_order(BasisAction.OPEN), REF_QUOTE, MBT_SPEC, CONFIG)
        assert fill.leg_risk_shadow_cents == 0

    def test_line_count(self) -> None:
        """OPEN produces exactly 6 lines: fill + spot_fill + fee + spot_fee + 2 slippage."""
        fill = fill_pair(_order(BasisAction.OPEN), REF_QUOTE, MBT_SPEC, CONFIG)
        assert len(fill.lines) == 6

    def test_line_kinds(self) -> None:
        """All six line kinds are present for OPEN."""
        fill = fill_pair(_order(BasisAction.OPEN), REF_QUOTE, MBT_SPEC, CONFIG)
        kinds = {line.kind for line in fill.lines}
        assert kinds == {
            "futures_fill",
            "spot_fill",
            "futures_fee",
            "spot_fee",
            "slippage_futures",
            "slippage_spot",
        }


# ---------------------------------------------------------------------------
# Test 2: CLOSE — mirror of OPEN (exact integer expectations)
# ---------------------------------------------------------------------------


class TestCloseFill:
    def test_futures_price(self) -> None:
        """CLOSE futures fill price = ask + slip = 6_292_000 + 50 = 6_292_050."""
        fill = fill_pair(_order(BasisAction.CLOSE), REF_QUOTE, MBT_SPEC, CONFIG)
        assert fill.futures_price_cents == 6_292_050

    def test_spot_price(self) -> None:
        """CLOSE spot fill price = bid − spot_slip = 6_190_000 − 500 = 6_189_500."""
        fill = fill_pair(_order(BasisAction.CLOSE), REF_QUOTE, MBT_SPEC, CONFIG)
        assert fill.spot_price_cents == 6_189_500

    def test_spot_fill_positive(self) -> None:
        """CLOSE spot_fill = +RHAFZ(6_189_500 × 0.1 × 2) = +1_237_900 (cash in)."""
        fill = fill_pair(_order(BasisAction.CLOSE), REF_QUOTE, MBT_SPEC, CONFIG)
        spot_line = _find_line(fill, "spot_fill")
        assert spot_line.amount_cents == 1_237_900

    def test_futures_fill_amount_zero(self) -> None:
        fill = fill_pair(_order(BasisAction.CLOSE), REF_QUOTE, MBT_SPEC, CONFIG)
        assert _find_line(fill, "futures_fill").amount_cents == 0

    def test_futures_fee(self) -> None:
        """futures_fee same magnitude as OPEN: −200."""
        fill = fill_pair(_order(BasisAction.CLOSE), REF_QUOTE, MBT_SPEC, CONFIG)
        assert _find_line(fill, "futures_fee").amount_cents == -200

    def test_spot_fee(self) -> None:
        """spot_fee = −RHAFZ(1_237_900 × 26 / 10_000) = −RHAFZ(3_218.54) = −3_219."""
        fill = fill_pair(_order(BasisAction.CLOSE), REF_QUOTE, MBT_SPEC, CONFIG)
        assert _find_line(fill, "spot_fee").amount_cents == -3_219

    def test_line_count(self) -> None:
        fill = fill_pair(_order(BasisAction.CLOSE), REF_QUOTE, MBT_SPEC, CONFIG)
        assert len(fill.lines) == 6


# ---------------------------------------------------------------------------
# Test 3: ROLL — exact line-set, shared pair_id, no spot lines
# ---------------------------------------------------------------------------


class TestRollFill:
    def _make_roll_order(self) -> BasisOrder:
        return _order(BasisAction.ROLL, roll_to=FAR_EXPIRY)

    def test_near_futures_price(self) -> None:
        """ROLL near close = ask + slip from `quote` = 6_292_000 + 50 = 6_292_050."""
        fill = fill_pair(self._make_roll_order(), REF_QUOTE, MBT_SPEC, CONFIG, far_quote=FAR_QUOTE)
        assert fill.futures_price_cents == 6_292_050

    def test_spot_price_zero(self) -> None:
        """ROLL does not touch spot — spot_price_cents == 0."""
        fill = fill_pair(self._make_roll_order(), REF_QUOTE, MBT_SPEC, CONFIG, far_quote=FAR_QUOTE)
        assert fill.spot_price_cents == 0

    def test_shadow_risk_zero(self) -> None:
        """ROLL has no spot leg — leg_risk_shadow_cents == 0 always."""
        fill = fill_pair(
            self._make_roll_order(),
            REF_QUOTE,
            MBT_SPEC,
            CONFIG,
            far_quote=FAR_QUOTE,
            shadow_spot_next_cents=6_999_999,
        )
        assert fill.leg_risk_shadow_cents == 0

    def test_line_count(self) -> None:
        """ROLL: 2 futures_fill + 2 futures_fee + 2 slippage_futures = 6 lines, no spot."""
        fill = fill_pair(self._make_roll_order(), REF_QUOTE, MBT_SPEC, CONFIG, far_quote=FAR_QUOTE)
        assert len(fill.lines) == 6

    def test_no_spot_lines(self) -> None:
        """ROLL must not emit spot_fill or spot_fee lines."""
        fill = fill_pair(self._make_roll_order(), REF_QUOTE, MBT_SPEC, CONFIG, far_quote=FAR_QUOTE)
        kinds = {line.kind for line in fill.lines}
        assert "spot_fill" not in kinds
        assert "spot_fee" not in kinds
        assert "slippage_spot" not in kinds

    def test_two_futures_fill_lines(self) -> None:
        """ROLL emits exactly 2 futures_fill lines (near close + far open)."""
        fill = fill_pair(self._make_roll_order(), REF_QUOTE, MBT_SPEC, CONFIG, far_quote=FAR_QUOTE)
        fills = [line for line in fill.lines if line.kind == "futures_fill"]
        assert len(fills) == 2

    def test_two_futures_fee_lines(self) -> None:
        fill = fill_pair(self._make_roll_order(), REF_QUOTE, MBT_SPEC, CONFIG, far_quote=FAR_QUOTE)
        fees = [line for line in fill.lines if line.kind == "futures_fee"]
        assert len(fees) == 2

    def test_two_slippage_futures_lines(self) -> None:
        fill = fill_pair(self._make_roll_order(), REF_QUOTE, MBT_SPEC, CONFIG, far_quote=FAR_QUOTE)
        slips = [line for line in fill.lines if line.kind == "slippage_futures"]
        assert len(slips) == 2

    def test_shared_pair_id_in_all_details(self) -> None:
        """Every line detail must contain the roll pair_id."""
        fill = fill_pair(self._make_roll_order(), REF_QUOTE, MBT_SPEC, CONFIG, far_quote=FAR_QUOTE)
        pair_id = f"roll:MBT:{NEAR_EXPIRY.isoformat()}->{FAR_EXPIRY.isoformat()}"
        for line in fill.lines:
            assert pair_id in line.detail, (
                f"pair_id not found in line {line.kind!r}: {line.detail!r}"
            )

    def test_near_fee_nonzero(self) -> None:
        """Fee lines are never zero for executing legs (near)."""
        fill = fill_pair(self._make_roll_order(), REF_QUOTE, MBT_SPEC, CONFIG, far_quote=FAR_QUOTE)
        fees = [line for line in fill.lines if line.kind == "futures_fee"]
        assert all(fee.amount_cents != 0 for fee in fees)

    def test_far_quote_expiry_mismatch_raises(self) -> None:
        """far_quote.expiry != order.roll_to_expiry must raise ValueError."""
        wrong_expiry_quote = _quote(
            expiry=date(2027, 3, 19),
            futures_bid=6_275_000,
            futures_ask=6_277_000,
            spot_bid=6_190_000,
            spot_ask=6_191_000,
        )
        with pytest.raises(ValueError, match="far_quote"):
            fill_pair(
                self._make_roll_order(),
                REF_QUOTE,
                MBT_SPEC,
                CONFIG,
                far_quote=wrong_expiry_quote,
            )

    def test_far_quote_none_raises(self) -> None:
        """ROLL without far_quote must raise ValueError."""
        with pytest.raises(ValueError, match="far_quote"):
            fill_pair(self._make_roll_order(), REF_QUOTE, MBT_SPEC, CONFIG)

    def test_far_futures_price(self) -> None:
        """ROLL far open = far_quote bid − slip = 6_280_000 − 50 = 6_279_950."""
        fill = fill_pair(self._make_roll_order(), REF_QUOTE, MBT_SPEC, CONFIG, far_quote=FAR_QUOTE)
        # The far futures fill line detail must contain the far price.
        far_fills = [line for line in fill.lines if line.kind == "futures_fill"]
        far_prices = {6_292_050, 6_279_950}
        detail_prices = {int(line.detail.split("@")[1].split("¢")[0]) for line in far_fills}
        assert detail_prices == far_prices

    def test_far_futures_price_cents_populated_for_roll(self) -> None:
        """ROLL: far_futures_price_cents == far_quote.bid − slip = 6_280_000 − 50."""
        fill = fill_pair(self._make_roll_order(), REF_QUOTE, MBT_SPEC, CONFIG, far_quote=FAR_QUOTE)
        assert fill.far_futures_price_cents == 6_279_950

    def test_far_futures_price_cents_zero_for_open(self) -> None:
        """OPEN: far_futures_price_cents == 0 (no far leg)."""
        fill = fill_pair(_order(BasisAction.OPEN), REF_QUOTE, MBT_SPEC, CONFIG)
        assert fill.far_futures_price_cents == 0

    def test_far_futures_price_cents_zero_for_close(self) -> None:
        """CLOSE: far_futures_price_cents == 0 (no far leg)."""
        fill = fill_pair(_order(BasisAction.CLOSE), REF_QUOTE, MBT_SPEC, CONFIG)
        assert fill.far_futures_price_cents == 0


# ---------------------------------------------------------------------------
# Test 4: Fee lines are nonzero for executing legs
# ---------------------------------------------------------------------------


class TestFeeNonZero:
    def test_open_futures_fee_nonzero(self) -> None:
        fill = fill_pair(_order(BasisAction.OPEN), REF_QUOTE, MBT_SPEC, CONFIG)
        assert _find_line(fill, "futures_fee").amount_cents < 0

    def test_open_spot_fee_nonzero(self) -> None:
        fill = fill_pair(_order(BasisAction.OPEN), REF_QUOTE, MBT_SPEC, CONFIG)
        assert _find_line(fill, "spot_fee").amount_cents < 0

    def test_close_futures_fee_nonzero(self) -> None:
        fill = fill_pair(_order(BasisAction.CLOSE), REF_QUOTE, MBT_SPEC, CONFIG)
        assert _find_line(fill, "futures_fee").amount_cents < 0

    def test_close_spot_fee_nonzero(self) -> None:
        fill = fill_pair(_order(BasisAction.CLOSE), REF_QUOTE, MBT_SPEC, CONFIG)
        assert _find_line(fill, "spot_fee").amount_cents < 0


# ---------------------------------------------------------------------------
# Test 5: Shadow leg-risk sign tests
# ---------------------------------------------------------------------------


class TestShadowLegRisk:
    def test_open_shadow_above_fill_positive(self) -> None:
        """OPEN BUY: shadow > spot_fill → positive (would cost more next poll)."""
        # spot_fill_price = 6_191_500
        # shadow = 6_195_000 → delta = 3_500 → risk = RHAFZ(3_500 × 0.1 × 2) = 700
        fill = fill_pair(
            _order(BasisAction.OPEN),
            REF_QUOTE,
            MBT_SPEC,
            CONFIG,
            shadow_spot_next_cents=6_195_000,
        )
        assert fill.leg_risk_shadow_cents == 700

    def test_open_shadow_below_fill_negative(self) -> None:
        """OPEN BUY: shadow < spot_fill → negative (would cost less next poll)."""
        # spot_fill_price = 6_191_500
        # shadow = 6_188_000 → delta = −3_500 → risk = RHAFZ(−3_500 × 0.1 × 2) = −700
        fill = fill_pair(
            _order(BasisAction.OPEN),
            REF_QUOTE,
            MBT_SPEC,
            CONFIG,
            shadow_spot_next_cents=6_188_000,
        )
        assert fill.leg_risk_shadow_cents == -700

    def test_close_shadow_below_fill_positive(self) -> None:
        """CLOSE SELL: shadow < spot_fill → positive (would receive less next poll)."""
        # spot_fill_price = 6_189_500
        # shadow = 6_185_000 → delta = 6_189_500 − 6_185_000 = 4_500
        # risk = RHAFZ(4_500 × 0.1 × 2) = 900
        fill = fill_pair(
            _order(BasisAction.CLOSE),
            REF_QUOTE,
            MBT_SPEC,
            CONFIG,
            shadow_spot_next_cents=6_185_000,
        )
        assert fill.leg_risk_shadow_cents == 900

    def test_close_shadow_above_fill_negative(self) -> None:
        """CLOSE SELL: shadow > spot_fill → negative (would receive more next poll)."""
        # spot_fill_price = 6_189_500
        # shadow = 6_195_000 → delta = 6_189_500 − 6_195_000 = −5_500
        # risk = RHAFZ(−5_500 × 0.1 × 2) = −1_100
        fill = fill_pair(
            _order(BasisAction.CLOSE),
            REF_QUOTE,
            MBT_SPEC,
            CONFIG,
            shadow_spot_next_cents=6_195_000,
        )
        assert fill.leg_risk_shadow_cents == -1_100

    def test_open_shadow_exact_fill_zero(self) -> None:
        """Shadow == atomic fill price → leg_risk_shadow_cents == 0."""
        fill = fill_pair(
            _order(BasisAction.OPEN),
            REF_QUOTE,
            MBT_SPEC,
            CONFIG,
            shadow_spot_next_cents=6_191_500,
        )
        assert fill.leg_risk_shadow_cents == 0

    def test_roll_shadow_ignored(self) -> None:
        """ROLL has no spot leg; shadow price is ignored (always 0)."""
        fill = fill_pair(
            _order(BasisAction.ROLL, roll_to=FAR_EXPIRY),
            REF_QUOTE,
            MBT_SPEC,
            CONFIG,
            far_quote=FAR_QUOTE,
            shadow_spot_next_cents=9_999_999,
        )
        assert fill.leg_risk_shadow_cents == 0


# ---------------------------------------------------------------------------
# Test 6: HOLD and SKIP raise ValueError
# ---------------------------------------------------------------------------


class TestNonExecutingActionsRaise:
    def test_hold_raises(self) -> None:
        with pytest.raises(ValueError, match="hold"):
            fill_pair(_order(BasisAction.HOLD), REF_QUOTE, MBT_SPEC, CONFIG)

    def test_skip_raises(self) -> None:
        with pytest.raises(ValueError, match="skip"):
            fill_pair(_order(BasisAction.SKIP), REF_QUOTE, MBT_SPEC, CONFIG)


# ---------------------------------------------------------------------------
# Test 7: Determinism + pure function (same inputs → same outputs)
# ---------------------------------------------------------------------------


class TestDeterminism:
    def test_open_deterministic(self) -> None:
        order = _order(BasisAction.OPEN)
        fill1 = fill_pair(order, REF_QUOTE, MBT_SPEC, CONFIG)
        fill2 = fill_pair(order, REF_QUOTE, MBT_SPEC, CONFIG)
        assert fill1 == fill2

    def test_close_deterministic(self) -> None:
        order = _order(BasisAction.CLOSE)
        fill1 = fill_pair(order, REF_QUOTE, MBT_SPEC, CONFIG)
        fill2 = fill_pair(order, REF_QUOTE, MBT_SPEC, CONFIG)
        assert fill1 == fill2


# ---------------------------------------------------------------------------
# Test 8: Minimum spot spread (1¢ floor on spot_slip)
# ---------------------------------------------------------------------------


class TestMinSpread:
    def test_zero_spread_uses_one_cent_slip(self) -> None:
        """When bid==ask (zero spread), spot_slip floors to 1¢."""
        zero_spread_quote = _quote(
            futures_bid=6_290_000,
            futures_ask=6_292_000,
            spot_bid=6_200_000,
            spot_ask=6_200_000,
        )
        fill = fill_pair(_order(BasisAction.OPEN), zero_spread_quote, MBT_SPEC, CONFIG)
        # spot_fill_price = 6_200_000 + 1 = 6_200_001
        assert fill.spot_price_cents == 6_200_001

    def test_one_cent_spread_uses_zero_half_rounds_to_zero_then_floor(self) -> None:
        """Spread=1 → 1 // 2 = 0 → floor to 1¢."""
        one_cent_spread = _quote(
            futures_bid=6_290_000,
            futures_ask=6_292_000,
            spot_bid=6_200_000,
            spot_ask=6_200_001,
        )
        fill = fill_pair(_order(BasisAction.OPEN), one_cent_spread, MBT_SPEC, CONFIG)
        # spot_slip = max(1, 1 // 2) = max(1, 0) = 1
        # spot_fill_price = 6_200_001 + 1 = 6_200_002
        assert fill.spot_price_cents == 6_200_002


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _find_line(fill: PairedFill, kind: str) -> LedgerLine:
    """Return the first LedgerLine with ``kind``, raise if not found."""
    for line in fill.lines:
        if line.kind == kind:
            return line
    raise KeyError(f"No LedgerLine with kind={kind!r} in {fill.lines!r}")
