"""Unit tests for the MLB opportunity scanner's scoring path.

Focus: the ``uniform_prior`` suppression fix (dashboard audit 2026-06-09,
findings #6/#8). MLB futures (world_series / pennant / division) have no trained
model, so ``_score_one`` emits a uniform 0.5 placeholder. That 0.5 must NOT flow
into the edge/EV math — a 1-2¢ ask vs a 50% "model" otherwise renders
+2400-4900% EV and a fake +48¢ K↔M edge on the Sports page. The row is still
emitted (so the contract stays visible) but with ``model_prob=None`` and the
placeholder note, so the dashboard renders Mdl / edges / EV as em-dash.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from sibyl.monitoring.opportunities.mlb import MLBOpportunityScanner


def _market(ticker: str, *, yes_ask: int = 2) -> dict:
    # The venue's shape: prices only as *_dollars, counts only as *_fp (#2473).
    return {
        "ticker": ticker,
        "yes_ask_dollars": f"{yes_ask / 100:.4f}",
        "yes_bid_dollars": f"{max(0, yes_ask - 1) / 100:.4f}",
        "last_price_dollars": f"{yes_ask / 100:.4f}",
        "volume_fp": "5.00",
        "open_interest_fp": "50.00",
    }


class TestUniformPriorSuppression:
    @pytest.mark.parametrize(
        "ticker",
        [
            "KXMLB-26-TEX",  # world_series (Kalshi short form)
            "KXMLB-26-WS-TOR",  # world_series (legacy)
            "KXMLB-26-PENNANT-AL-NYY",  # pennant
            "KXMLB-26-DIV-ALE-BAL",  # division
        ],
    )
    def test_futures_emit_row_but_suppress_derived_metrics(self, ticker: str) -> None:
        scanner = MLBOpportunityScanner()
        op = scanner._score_one(_market(ticker, yes_ask=2), {}, {})
        assert op is not None, "futures row must still be emitted for visibility"
        assert op.model_notes == "uniform_prior"
        # The 0.5 placeholder is dropped → no fake model prob, edges, or EV.
        assert op.model_prob is None
        assert op.edge_vs_market_cents is None
        assert op.edge_vs_reference_cents is None
        assert op.ev_per_dollar is None
        # Pricing/identity still present.
        assert op.yes_ask_cents == 2
        assert op.contract_id == ticker

    def test_low_ask_does_not_manufacture_absurd_ev(self) -> None:
        # The bug: ask=1¢ vs the 50% placeholder → ev_per_dollar=49.0 (+4900%).
        scanner = MLBOpportunityScanner()
        op = scanner._score_one(_market("KXMLB-26-TEX", yes_ask=1), {}, {})
        assert op is not None
        assert op.ev_per_dollar is None
        assert op.edge_vs_market_cents is None


class TestRealModelPathUnaffected:
    def test_win_contract_keeps_real_probability_and_edges(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A trained "win" prediction must still produce edges/EV — the validity
        # gate is only relaxed for the uniform_prior placeholder, not for real
        # model output.
        scanner = MLBOpportunityScanner()
        scanner._model = object()  # non-None so the "win" path is taken
        monkeypatch.setattr(
            scanner,
            "_predict_game",
            lambda meta, supporting: {
                "probability": 0.62,
                "confidence": 0.8,
                "model_type": "mlb_v3",
            },
        )
        # Legacy KXMLB win form has no home/away, so no sportsbook reference is
        # attached — the model-vs-market edge is exercised in isolation.
        op = scanner._score_one(_market("KXMLB-26-WIN-NYY", yes_ask=45), {}, {})
        assert op is not None
        assert op.model_prob == pytest.approx(0.62)
        assert op.model_notes == "mlb_v3"
        # edge_vs_market_cents = 100 * 0.62 - 45 = 17.0
        assert op.edge_vs_market_cents == pytest.approx(17.0)
        assert op.ev_per_dollar is not None

    def test_invalid_real_probability_still_dropped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # A non-placeholder prob outside (0, 1) is still rejected (returns None).
        scanner = MLBOpportunityScanner()
        scanner._model = object()
        monkeypatch.setattr(
            scanner,
            "_predict_game",
            lambda meta, supporting: {
                "probability": 1.0,  # degenerate — must be dropped
                "confidence": 0.5,
                "model_type": "mlb_v3",
            },
        )
        op = scanner._score_one(_market("KXMLB-26-WIN-NYY", yes_ask=45), {}, {})
        assert op is None


class TestParseStartsAt:
    """_parse_starts_at consumes the parser's full-UTC game_start_utc (post ET-fix):
    a late game's start lands on the correct (possibly next) UTC day, not a raw ET
    time-of-day stamped on game_date."""

    def test_uses_full_utc_start(self) -> None:
        dt = MLBOpportunityScanner._parse_starts_at("2026-05-11", "2026-05-12T02:10:00+00:00")
        assert dt == datetime(2026, 5, 12, 2, 10, tzinfo=UTC)

    def test_falls_back_to_game_date_midnight_when_no_start(self) -> None:
        # MLB tickers with no time (futures/spread/total) → midnight UTC on the date.
        dt = MLBOpportunityScanner._parse_starts_at("2026-05-11", None)
        assert dt == datetime(2026, 5, 11, 0, 0, tzinfo=UTC)

    def test_none_inputs_yield_none(self) -> None:
        assert MLBOpportunityScanner._parse_starts_at(None, None) is None
