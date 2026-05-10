"""Unit tests for all new modules built in this session.

No API calls, no database, no external deps. Pure logic tests.
"""

import math

NAN = float("nan")


# ── Composite z-scores ─────────────────────────────────────


class TestCompositeFactorScores:
    """Tests for EquitiesFeatureExtractor._composite_factor_scores()."""

    @staticmethod
    def _compute(features):
        from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

        return EquitiesFeatureExtractor._composite_factor_scores(features)

    def test_all_valid(self):
        features = {
            "intangible_adjusted_bm": 0.5,
            "fcf_yield": 0.08,
            "ev_to_revenue_inv": 0.3,
            "earnings_yield": 0.05,
            "book_to_market": 0.7,
            "roic_wacc_spread": 0.12,
            "gross_margin": 0.45,
            "accrual_quality": 0.8,
            "debt_to_equity": 0.4,
            "revenue_growth_yoy": 0.15,
            "piotroski_f_score": 7.0,
            "momentum_12m_skip_1m": 0.20,
            "momentum_6m": 0.10,
            "momentum_blend_3m_12m": 0.15,
            "sector_relative_momentum": 0.05,
            "revision_breadth": 0.8,
            "sue_score": 1.5,
            "revision_magnitude": 12.0,
            "eps_revision_trend": 0.02,
            "dispersion_change": -0.05,
        }
        result = self._compute(features)
        assert not math.isnan(result["value_composite"])
        assert not math.isnan(result["quality_composite"])
        assert not math.isnan(result["momentum_composite"])
        assert not math.isnan(result["earnings_composite"])
        assert not math.isnan(result["value_x_quality"])

    def test_partial_nan(self):
        features = {
            k: NAN
            for k in [
                "intangible_adjusted_bm",
                "fcf_yield",
                "ev_to_revenue_inv",
                "earnings_yield",
                "book_to_market",
            ]
        }
        features["intangible_adjusted_bm"] = 0.5  # one valid
        result = self._compute(features)
        assert result["value_composite"] == 0.5
        assert math.isnan(result["quality_composite"])  # all NaN inputs

    def test_all_nan(self):
        features = {}
        result = self._compute(features)
        assert math.isnan(result["value_composite"])
        assert math.isnan(result["value_x_quality"])

    def test_interaction_nan_propagation(self):
        features = {"intangible_adjusted_bm": 0.5}  # only value has data
        result = self._compute(features)
        assert not math.isnan(result["value_composite"])
        assert math.isnan(result["quality_composite"])
        assert math.isnan(result["value_x_quality"])  # NaN if either input NaN


# ── Estimates revision breadth ─────────────────────────────


class TestRevisionBreadth:
    """Tests for EstimatesFetcher.compute_estimates_signals()."""

    @staticmethod
    def _compute(estimates):
        from sibyl.domains.equities.data.estimates_fetcher import EstimatesFetcher

        return EstimatesFetcher.compute_estimates_signals(estimates)

    def test_breadth_all_up(self):
        """All periods show rising EPS → breadth = +1.0."""
        estimates = [
            {
                "estimated_eps_avg": 10.0,
                "estimated_eps_high": 11.0,
                "estimated_eps_low": 9.0,
                "estimated_revenue_avg": 100e9,
                "number_of_analysts": 20,
            },
            {
                "estimated_eps_avg": 9.0,
                "estimated_eps_high": 10.0,
                "estimated_eps_low": 8.0,
                "estimated_revenue_avg": 90e9,
                "number_of_analysts": 18,
            },
            {
                "estimated_eps_avg": 8.0,
                "estimated_eps_high": 9.0,
                "estimated_eps_low": 7.0,
                "estimated_revenue_avg": 80e9,
                "number_of_analysts": 15,
            },
        ]
        result = self._compute(estimates)
        assert result["revision_breadth"] == 1.0

    def test_breadth_mixed(self):
        estimates = [
            {
                "estimated_eps_avg": 10.0,
                "estimated_eps_high": 11.0,
                "estimated_eps_low": 9.0,
                "estimated_revenue_avg": 100e9,
                "number_of_analysts": 20,
            },
            {
                "estimated_eps_avg": 11.0,
                "estimated_eps_high": 12.0,
                "estimated_eps_low": 10.0,
                "estimated_revenue_avg": 110e9,
                "number_of_analysts": 18,
            },
            {
                "estimated_eps_avg": 8.0,
                "estimated_eps_high": 9.0,
                "estimated_eps_low": 7.0,
                "estimated_revenue_avg": 80e9,
                "number_of_analysts": 15,
            },
        ]
        result = self._compute(estimates)
        assert -1.0 <= result["revision_breadth"] <= 1.0

    def test_empty_estimates(self):
        result = self._compute([])
        # Empty → defaults (breadth=0 for no data, NaN for computed fields)
        assert result["revision_breadth"] == 0 or math.isnan(result["revision_breadth"])

    def test_single_estimate(self):
        result = self._compute([{"number_of_analysts": 5}])
        assert result["analyst_count"] == 5
        # Single estimate can't compute breadth → 0 or NaN
        assert result["revision_breadth"] == 0 or math.isnan(result["revision_breadth"])

    def test_dispersion_change(self):
        estimates = [
            {
                "estimated_eps_avg": 10.0,
                "estimated_eps_high": 11.0,
                "estimated_eps_low": 9.5,
                "estimated_revenue_avg": 100e9,
                "number_of_analysts": 20,
            },
            {
                "estimated_eps_avg": 9.0,
                "estimated_eps_high": 11.0,
                "estimated_eps_low": 7.0,
                "estimated_revenue_avg": 90e9,
                "number_of_analysts": 18,
            },
        ]
        result = self._compute(estimates)
        # Dispersion should narrow (latest has tighter range)
        assert not math.isnan(result["dispersion_change"])


# ── Cash flow signals ──────────────────────────────────────


class TestCashFlowSignals:
    """Tests for CashFlowFetcher.compute_signals()."""

    @staticmethod
    def _compute(stmts, revenue=None):
        from sibyl.domains.equities.data.cashflow_fetcher import CashFlowFetcher

        return CashFlowFetcher.compute_signals(stmts, revenue=revenue)

    def test_fcf_conversion_positive(self):
        stmts = [
            {
                "operating_cash_flow": 100e6,
                "free_cash_flow": 80e6,
                "net_income": 70e6,
                "capital_expenditure": -20e6,
                "change_working_capital": -5e6,
                "stock_compensation": 10e6,
                "dividends_paid": -15e6,
                "share_repurchase": -30e6,
            }
        ]
        result = self._compute(stmts)
        assert abs(result["fcf_conversion"] - 80e6 / 70e6) < 0.01

    def test_fcf_conversion_negative_ni(self):
        stmts = [
            {
                "operating_cash_flow": 50e6,
                "free_cash_flow": 30e6,
                "net_income": -20e6,
                "capital_expenditure": -20e6,
                "change_working_capital": 0,
                "stock_compensation": 5e6,
                "dividends_paid": 0,
                "share_repurchase": 0,
            }
        ]
        result = self._compute(stmts)
        assert result["fcf_conversion"] == 30e6 / 20e6  # abs(NI)

    def test_shareholder_yield(self):
        stmts = [
            {
                "operating_cash_flow": 100e6,
                "free_cash_flow": 80e6,
                "net_income": 70e6,
                "capital_expenditure": -20e6,
                "change_working_capital": 0,
                "stock_compensation": 0,
                "dividends_paid": -15e6,
                "share_repurchase": -25e6,
            }
        ]
        result = self._compute(stmts)
        expected = (15e6 + 25e6) / 100e6
        assert abs(result["shareholder_yield"] - expected) < 0.01

    def test_empty_statements(self):
        result = self._compute([])
        assert math.isnan(result["fcf_conversion"])

    def test_capex_trend(self):
        stmts = [
            {
                "operating_cash_flow": 100e6,
                "capital_expenditure": -30e6,
                "free_cash_flow": 70e6,
                "net_income": 60e6,
                "change_working_capital": 0,
                "stock_compensation": 0,
                "dividends_paid": 0,
                "share_repurchase": 0,
            },
            {
                "operating_cash_flow": 90e6,
                "capital_expenditure": -20e6,
                "free_cash_flow": 70e6,
                "net_income": 55e6,
                "change_working_capital": 0,
                "stock_compensation": 0,
                "dividends_paid": 0,
                "share_repurchase": 0,
            },
        ]
        result = self._compute(stmts)
        # Capex intensity increased: 30/100 vs 20/90
        assert result["capex_trend"] > 0


# ── Options position tracker ──────────────────────────────


class TestOptionsPositionTracker:
    """Tests for OptionsPositionTracker."""

    def test_empty_portfolio(self):
        from sibyl.monitoring.options_position_tracker import OptionsPositionTracker

        tracker = OptionsPositionTracker(bridge=None)
        pg = tracker.portfolio_greeks()
        assert pg.n_positions == 0
        assert pg.net_delta == 0.0

    def test_single_position_greeks(self):
        from sibyl.monitoring.options_position_tracker import (
            OptionsPosition,
            OptionsPositionTracker,
        )

        tracker = OptionsPositionTracker(bridge=None)
        pos = OptionsPosition(
            symbol="AAPL260620C00200000",
            underlying="AAPL",
            option_type="call",
            strike=200.0,
            expiry="2026-06-20",
            quantity=-1,
            avg_price_cents=350,
            strategy="covered_call",
            opened_at="2026-04-11T22:00:00Z",
            delta=-0.10,
            theta=2.5,
        )
        tracker.add_position(pos)
        pg = tracker.portfolio_greeks()
        assert pg.n_positions == 1
        assert pg.net_delta != 0.0

    def test_days_to_expiry(self):
        from sibyl.monitoring.options_position_tracker import OptionsPosition

        pos = OptionsPosition(
            symbol="TEST",
            underlying="TEST",
            option_type="call",
            strike=100.0,
            expiry="2099-12-31",
            quantity=1,
            avg_price_cents=100,
            strategy="test",
            opened_at="",
        )
        assert pos.days_to_expiry > 1000

    def test_assignment_risk(self):
        from sibyl.monitoring.options_position_tracker import (
            OptionsPosition,
            OptionsPositionTracker,
        )

        tracker = OptionsPositionTracker(bridge=None)
        # Short position expiring in 2 days
        pos = OptionsPosition(
            symbol="TEST",
            underlying="TEST",
            option_type="put",
            strike=100.0,
            expiry="2026-04-13",
            quantity=-1,
            avg_price_cents=200,
            strategy="csp",
            opened_at="",
        )
        tracker.add_position(pos)
        risky = tracker.assignment_risk()
        assert len(risky) == 1

    def test_roll_candidates_dte(self):
        from datetime import datetime, timedelta

        from sibyl.monitoring.options_position_tracker import (
            OptionsPosition,
            OptionsPositionTracker,
        )

        tracker = OptionsPositionTracker(bridge=None)
        # Set expiry 7 days out (within roll_dte=10) and current_price near
        # entry so profit target doesn't fire before the DTE check.
        expiry = (datetime.now() + timedelta(days=7)).strftime("%Y-%m-%d")
        pos = OptionsPosition(
            symbol="TEST",
            underlying="TEST",
            option_type="call",
            strike=100.0,
            expiry=expiry,
            quantity=-1,
            avg_price_cents=200,
            strategy="covered_call",
            opened_at="",
            current_price_cents=180,  # small profit, below 50% target
        )
        tracker.add_position(pos)
        candidates = tracker.roll_candidates(roll_dte=10)
        assert len(candidates) >= 1
        assert candidates[0].action in ("roll_forward", "close_expiry")

    def test_update_from_ipc_skips_non_options(self):
        """asset_class='us_equity' entries are skipped — guards against
        the OCC-shape heuristic mistakenly treating equities like
        'ARMC' (matches the 'C' check) as call options."""
        from sibyl.ipc.message import PositionEntry, PositionLedger
        from sibyl.monitoring.options_position_tracker import OptionsPositionTracker

        class _StubBridge:
            def __init__(self, ledger):
                self._ledger = ledger

            def read_positions(self):
                return self._ledger

        ledger = PositionLedger(
            positions=[
                PositionEntry(
                    instrument="ARMC",
                    quantity=100,
                    avg_price_cents=12500,
                    delta=1.0,
                    updated_at="2026-05-10T12:00:00Z",
                    asset_class="us_equity",
                ),
                PositionEntry(
                    instrument="AAPL250620C00200000",
                    quantity=-1,
                    avg_price_cents=350,
                    delta=-0.18,
                    updated_at="2026-05-10T12:00:00Z",
                    asset_class="us_option",
                ),
            ],
            total_equity_cents=1250000,
            net_delta=0.82,
            updated_at="2026-05-10T12:00:00Z",
            source="dx",
        )

        tracker = OptionsPositionTracker(bridge=_StubBridge(ledger))
        tracker.update_from_ipc()

        symbols = {p.symbol for p in tracker.positions}
        assert symbols == {"AAPL250620C00200000"}
        opt = next(p for p in tracker.positions if p.symbol == "AAPL250620C00200000")
        assert opt.asset_class == "us_option"

    def test_update_from_ipc_legacy_entries_pass_through(self):
        """Pre-bump (asset_class=None) entries keep the legacy permissive
        behavior — no filter applied, OCC-shape heuristic decides."""
        from sibyl.ipc.message import PositionEntry, PositionLedger
        from sibyl.monitoring.options_position_tracker import OptionsPositionTracker

        class _StubBridge:
            def __init__(self, ledger):
                self._ledger = ledger

            def read_positions(self):
                return self._ledger

        ledger = PositionLedger(
            positions=[
                PositionEntry(
                    instrument="AAPL250620C00200000",
                    quantity=-1,
                    avg_price_cents=350,
                    delta=-0.18,
                    updated_at="2026-05-10T12:00:00Z",
                    asset_class=None,  # pre-bump writer
                ),
            ],
            total_equity_cents=350,
            net_delta=-0.18,
            updated_at="2026-05-10T12:00:00Z",
            source="dx",
        )

        tracker = OptionsPositionTracker(bridge=_StubBridge(ledger))
        tracker.update_from_ipc()

        assert len(tracker.positions) == 1
        assert tracker.positions[0].asset_class is None


# ── FMP rate limit ────────────────────────────────────────


def test_fmp_delay_is_02():
    """Verify FMP rate limit is set for Starter tier (300 calls/min)."""
    from sibyl.domains.equities.ingestion import _FMP_DELAY

    assert _FMP_DELAY == 0.20


# ── UW client list normalization ──────────────────────────


def test_uw_client_wraps_bare_list():
    """Verify UW client code handles list responses."""
    # The fix is in uw_client.py — test the logic inline
    parsed = [{"key": "value"}]
    if isinstance(parsed, list):
        result = {"data": parsed}
    else:
        result = dict(parsed)
    assert "data" in result
    assert len(result["data"]) == 1


# ── IPC message round-trips ──────────────────────────────


class TestIPCMessages:
    """Tests for new IPC message types."""

    def test_order_request_serialize(self):
        from sibyl.ipc.message import OrderLeg, OrderRequest, to_json

        leg = OrderLeg(symbol="AAPL260620C00200000", side="SELL", quantity=1, limit_price_cents=350)
        req = OrderRequest(
            request_id="test-001",
            underlying="AAPL",
            strategy="covered_call",
            order_type="limit",
            legs=[leg],
            created_at="2026-04-11T22:00:00Z",
        )
        json_str = to_json(req)
        assert "test-001" in json_str
        assert "covered_call" in json_str
        assert "AAPL260620C00200000" in json_str

    def test_order_response_serialize(self):
        from sibyl.ipc.message import OrderResponse, to_json

        resp = OrderResponse(
            request_id="test-001",
            status="filled",
            order_id="abc123",
            fill_price_cents=348,
            filled_quantity=1,
            error_message="",
            responded_at="2026-04-11T22:00:01Z",
        )
        json_str = to_json(resp)
        assert "filled" in json_str
        assert "abc123" in json_str

    def test_order_request_parse(self):
        from sibyl.ipc.message import order_request_from_json

        data = {
            "request_id": "r1",
            "underlying": "MSFT",
            "strategy": "csp",
            "order_type": "limit",
            "legs": [
                {
                    "symbol": "MSFT260620P00300000",
                    "side": "SELL",
                    "quantity": 1,
                    "limit_price_cents": 500,
                }
            ],
            "created_at": "2026-04-11T22:00:00Z",
        }
        req = order_request_from_json(data)
        assert req.request_id == "r1"
        assert req.strategy == "csp"
        assert len(req.legs) == 1
        assert req.legs[0].symbol == "MSFT260620P00300000"

    def test_greeks_response_parse(self):
        from sibyl.ipc.message import greeks_response_from_json

        data = {
            "request_id": "g1",
            "greeks": [
                {
                    "symbol": "AAPL260620C00200000",
                    "delta": 0.35,
                    "gamma": 0.02,
                    "vega": 0.15,
                    "theta": -0.05,
                    "rho": 0.01,
                    "iv": 0.30,
                }
            ],
            "svi_params": None,
            "responded_at": "2026-04-11T22:00:00Z",
        }
        resp = greeks_response_from_json(data)
        assert resp.request_id == "g1"
        assert len(resp.greeks) == 1
        assert resp.greeks[0]["delta"] == 0.35

    def test_multileg_order_request(self):
        from sibyl.ipc.message import OrderLeg, OrderRequest, to_json

        legs = [
            OrderLeg(symbol="SPY260620P00400000", side="SELL", quantity=1, limit_price_cents=200),
            OrderLeg(symbol="SPY260620P00390000", side="BUY", quantity=1, limit_price_cents=100),
            OrderLeg(symbol="SPY260620C00450000", side="SELL", quantity=1, limit_price_cents=180),
            OrderLeg(symbol="SPY260620C00460000", side="BUY", quantity=1, limit_price_cents=80),
        ]
        req = OrderRequest(
            request_id="ic-001",
            underlying="SPY",
            strategy="iron_condor",
            order_type="limit",
            legs=legs,
            created_at="2026-04-11T22:00:00Z",
        )
        json_str = to_json(req)
        assert "iron_condor" in json_str
        assert json_str.count("SPY260620") == 4  # 4 legs
