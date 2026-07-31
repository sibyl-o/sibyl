"""`market_price_cents` is the TRADED-SIDE price, not P(YES).

`directional.py` prices a YES entry at the ask (a P(YES) proxy) but a NO entry at
`100 - bid` — the cost of NO, i.e. a P(NO) proxy. `record_prediction` stores that
side-native value verbatim. Every probability reader therefore has to convert, or
NO-side rows enter inverted.

Measured on live gmk 2026-07-31: 1,046,023 settled crypto rows are NO-side vs
8,072 YES-side, so this is ~99% of the crypto ledger, and recomputing the market
baseline with the conversion moved `rps_skill` from -0.2226 to -0.1772 over 130
events.

The subtle half — and the reason the writer must NOT be "fixed" instead — is that
the SAME column is the fill cost basis in the executed block, where the raw
side-native value is correct: a NO fill really did cost `100 - bid`. So one reader
must convert and another must not, and both directions are tested here.
"""

from __future__ import annotations

import math

import pytest

from sibyl.monitoring.scoreboard import (
    ScoreboardConfig,
    _market_rps_for_event,
    canonical_market_p_yes_cents,
    compute_scoreboard,
)


class TestCanonicalConversion:
    def test_no_side_is_complemented(self):
        assert canonical_market_p_yes_cents({"market_price_cents": 45, "side": "no"}) == 55.0

    def test_yes_side_passes_through(self):
        assert canonical_market_p_yes_cents({"market_price_cents": 45, "side": "yes"}) == 45.0

    @pytest.mark.parametrize("side", ["NO", "No", " no ", "nO"])
    def test_side_match_is_case_and_space_insensitive(self, side: str):
        """`side` arrives from PG as free text; a case mismatch would silently
        skip the flip for real rows rather than failing loudly."""
        assert canonical_market_p_yes_cents({"market_price_cents": 45, "side": side}) == 55.0

    def test_absent_side_is_treated_as_already_canonical(self):
        """Readers that do not select `side` must not be silently inverted."""
        assert canonical_market_p_yes_cents({"market_price_cents": 45}) == 45.0

    def test_placeholder_is_polarity_invariant(self):
        """50 is the paper placeholder; 100 - 50 == 50, so eligibility screening
        gives the same answer before or after conversion."""
        for side in ("yes", "no"):
            assert canonical_market_p_yes_cents({"market_price_cents": 50, "side": side}) == 50.0

    @pytest.mark.parametrize("bad", [None, "abc", float("nan"), float("inf")])
    def test_unusable_values_return_none(self, bad):
        assert canonical_market_p_yes_cents({"market_price_cents": bad, "side": "no"}) is None

    def test_missing_key_returns_none(self):
        assert canonical_market_p_yes_cents({"side": "no"}) is None


class TestMarketRpsUsesCanonicalPrices:
    @staticmethod
    def _ladder(side: str) -> list[dict]:
        # A 3-bracket ladder. As TRADED-SIDE values these are 20/30/60; read as
        # P(YES) they say bracket 2 is likeliest, but a NO row's 20 means the
        # market thinks that bracket is 80% likely.
        return [{"market_price_cents": c, "side": side} for c in (20, 30, 60)]

    def test_no_side_ladder_scores_differently_than_yes_side(self):
        """The whole bug in one assertion: identical stored numbers must NOT
        produce identical market RPS when the recorded side differs."""
        yes_rps = _market_rps_for_event(self._ladder("yes"), 0)
        no_rps = _market_rps_for_event(self._ladder("no"), 0)
        assert yes_rps is not None and no_rps is not None
        assert not math.isclose(yes_rps, no_rps, rel_tol=1e-9), (
            "market RPS ignored `side` — NO-side rows are being read as P(YES), "
            "which is the inversion this conversion exists to undo"
        )

    def test_no_side_ladder_matches_hand_complemented_yes_ladder(self):
        """Independent check: a NO ladder must score exactly like a YES ladder
        built from the hand-complemented numbers."""
        complemented = [{"market_price_cents": 100 - c, "side": "yes"} for c in (20, 30, 60)]
        assert _market_rps_for_event(self._ladder("no"), 1) == pytest.approx(
            _market_rps_for_event(complemented, 1)
        )

    def test_placeholder_still_makes_the_event_ineligible(self):
        rows = [{"market_price_cents": c, "side": "no"} for c in (20, 50, 60)]
        assert _market_rps_for_event(rows, 0) is None


class TestCostBasisIsNotCanonicalized:
    """The guard against over-applying the fix.

    `gross_pnl / entry` uses the same column as the fill cost basis. A NO fill
    genuinely cost `100 - bid`, so canonicalizing there would corrupt every
    NO-side realized return — in the opposite direction, and silently.
    """

    def test_no_side_realized_return_uses_the_raw_entry(self):
        row = {
            "predicted_prob": 0.6,
            "outcome": True,
            "side_known": True,
            "side": "no",
            "market_price_cents": 40,  # paid 40c for NO; canonical P(YES) is 60
            "gross_pnl_cents": 20,
            "cost_cents": 0,
        }
        res = compute_scoreboard(
            [row],
            model_id="m",
            model_version=1,
            domain="crypto",
            config=ScoreboardConfig(),
        )
        # 20/40 = 0.5 on the raw basis; 20/60 = 0.333 if wrongly canonicalized.
        assert res.executed.realized_return_gross == pytest.approx(0.5), (
            "realized return used the canonical P(YES) as its cost basis — the "
            "NO fill's basis is the raw 100 - bid it actually paid"
        )
