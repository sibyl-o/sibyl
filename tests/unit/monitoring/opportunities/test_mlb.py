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

import pytest

from sibyl.monitoring.opportunities.mlb import MLBOpportunityScanner


def _market(ticker: str, *, yes_ask: int = 2) -> dict:
    return {
        "ticker": ticker,
        "yes_ask": yes_ask,
        "yes_bid": max(0, yes_ask - 1),
        "last_price": yes_ask,
        "volume": 5,
        "open_interest": 50,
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
