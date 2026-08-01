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

    def test_absent_side_fails_closed(self):
        """A missing `side` means polarity is UNKNOWN, not canonical.

        Treating it as canonical would let a future query that drops `side` from
        its projection silently reinstate the inversion across ~99% of the
        ledger — with every test still green, because tests always pass `side`.
        That is precisely how the original bug survived.
        """
        assert canonical_market_p_yes_cents({"market_price_cents": 45}) is None

    def test_null_side_fails_closed(self):
        assert canonical_market_p_yes_cents({"market_price_cents": 45, "side": None}) is None

    @pytest.mark.parametrize("bad_side", ["none", "buy", "", "b'no'", "NOO"])
    def test_unrecognized_side_fails_closed(self, bad_side: str):
        """An unrecognized token must not fall through to YES-passthrough."""
        assert canonical_market_p_yes_cents({"market_price_cents": 45, "side": bad_side}) is None

    @pytest.mark.parametrize("bad_cents", [-1, 101, 150])
    def test_out_of_range_price_fails_closed(self, bad_cents: int):
        """A price outside [0,100] is corrupt data, not a probability."""
        assert (
            canonical_market_p_yes_cents({"market_price_cents": bad_cents, "side": "yes"}) is None
        )

    def test_placeholder_is_not_screened_by_the_shared_converter(self):
        """50 is a CRYPTO paper-daemon sentinel, and this helper also serves the
        binary domains where 50c is a legitimate market price.

        Screening it here would silently drop real binary quotes out of
        `edge_vs_market`. The crypto caller screens it instead. 100 - 50 == 50,
        so the value is polarity-invariant either way.
        """
        for side in ("yes", "no"):
            assert canonical_market_p_yes_cents({"market_price_cents": 50, "side": side}) == 50.0

    @pytest.mark.parametrize("bad", [None, "abc", float("nan"), float("inf")])
    def test_unusable_values_return_none(self, bad):
        assert canonical_market_p_yes_cents({"market_price_cents": bad, "side": "no"}) is None

    def test_missing_key_returns_none(self):
        assert canonical_market_p_yes_cents({"side": "no"}) is None


class TestProjectionContract:
    """Any SQL that projects `market_price_cents` for a PROBABILITY reader must
    also project `side`.

    Failing closed protects correctness but not visibility: if a future query
    drops `side`, every row becomes ineligible and the market baseline silently
    goes to zero coverage rather than going wrong. This makes the drop a red
    test instead of a quiet metric cliff.

    `scoreboard_pairs` is deliberately NOT covered: it is a model-vs-model
    comparator that scores `predicted_prob` only and never reads
    `market_price_cents` as a probability.
    """

    def test_probability_reader_selects_side_with_market_price(self):
        from sibyl.monitoring import scoreboard as sb

        offenders = []
        for name in dir(sb):
            if not name.isupper() or "SELECT" not in name:
                continue
            sql = getattr(sb, name)
            if not isinstance(sql, str) or "market_price_cents" not in sql:
                continue
            # Count occurrences: a query with outer+inner projections must carry
            # `side` in each, or one half silently loses polarity.
            if sql.count("side,") < sql.count("market_price_cents"):
                offenders.append(name)
        assert not offenders, (
            f"SQL constants project market_price_cents without a matching `side`: "
            f"{offenders}. canonical_market_p_yes_cents fails closed on a missing "
            "`side`, so these rows would silently drop out of the market baseline."
        )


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


class TestPlaceholderScreenIsDomainScoped:
    """The 50c sentinel must be screened for crypto and KEPT for binary.

    This is the tension the shared converter could not resolve: 50c is a
    paper-daemon artifact in crypto and a legitimate quote in the binary
    domains. Screening centrally drops real binary edges; not screening at all
    lets crypto compute edge against a price the daemon invented. So the screen
    is domain-scoped in the caller, and both directions are pinned here.

    Note the crypto half is a NEW screen, not a restored one — main computed the
    edge with no placeholder check at all.
    """

    @staticmethod
    def _row(**over):
        row = {
            "predicted_prob": 0.9,
            "outcome": True,
            "side_known": True,
            "side": "yes",
            "market_price_cents": 50,
        }
        row.update(over)
        return row

    def _edge(self, domain: str, **over):
        res = compute_scoreboard(
            [self._row(**over)],
            model_id="m",
            model_version=1,
            domain=domain,
            config=ScoreboardConfig(),
        )
        return res.signal.edge_vs_market

    def test_crypto_placeholder_is_excluded_from_edge(self):
        assert self._edge("crypto") is None, (
            "a crypto 50c placeholder contributed an edge — that is an edge "
            "measured against a quote the paper daemon invented"
        )

    def test_binary_fifty_cents_is_a_real_quote_and_kept(self):
        # 0.9 * 100 - 50 = 40. Screening this would delete real binary signal.
        assert self._edge("nfl") == pytest.approx(40.0), (
            "a legitimate 50c binary quote was screened out as if it were the "
            "crypto paper-daemon sentinel"
        )

    def test_crypto_non_placeholder_still_contributes(self):
        assert self._edge("crypto", market_price_cents=30) == pytest.approx(60.0)

    def test_crypto_placeholder_on_a_no_row_is_also_excluded(self):
        """100 - 50 == 50, so the sentinel is polarity-invariant."""
        assert self._edge("crypto", side="no") is None
