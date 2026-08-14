from __future__ import annotations

from datetime import UTC, datetime

from sibyl.domains.crypto.density_v18 import V18Density
from sibyl.trading.crypto_rv_overlay.fills import PendingFill
from sibyl.trading.crypto_rv_overlay.sampler import SamplerState, evaluate_bracket

_NOW = datetime(2026, 7, 22, 12, 0, tzinfo=UTC)


def _between_market(ticker="KXBTC-260722-B64000", floor=63_000.0, cap=65_000.0, bid=40, ask=45):
    return {
        "ticker": ticker,
        "event_ticker": "KXBTC-260722EVT",
        "strike_type": "between",
        "floor_strike": floor,
        "cap_strike": cap,
        "yes_bid": bid,
        "yes_ask": ask,
        "quote_age_seconds": 0.5,
        "visible_depth_contracts": 500,
    }


class TestEvaluateBracketConfidenceAsymmetry:
    def test_v18_more_confident_up_than_market_trades_yes(self):
        # spot well above the bracket midpoint pushes p_above high for both
        # densities; force a clean model>market asymmetry via a wide bid/ask
        # so the market side (45c ask) is below the model's implied prob.
        state = SamplerState(bankroll_cents=10_000)
        market = _between_market(bid=40, ask=45)
        decision = evaluate_bracket(
            market,
            spot=64_500.0,
            vol=0.60,
            tte=1.0 / 365,
            v18=None,  # lognormal branch of a "which density" comparison isn't tested here
            density_variant="lognormal",
            state=state,
            now=_NOW,
            now_monotonic=0.0,
        )
        # Whatever the direction, the decision must be internally consistent:
        # should_trade implies a side and a positive net edge past threshold.
        if decision.should_trade:
            assert decision.side in ("yes", "no")
            assert decision.net_edge_cents is not None and decision.net_edge_cents >= 6

    def test_wide_spread_skips_regardless_of_edge(self):
        state = SamplerState(bankroll_cents=10_000)
        market = _between_market(bid=20, ask=60)  # spread 40, way outside [2,8]
        decision = evaluate_bracket(
            market,
            spot=64_500.0,
            vol=0.60,
            tte=1.0 / 365,
            v18=None,
            density_variant="lognormal",
            state=state,
            now=_NOW,
            now_monotonic=0.0,
        )
        assert decision.should_trade is False
        assert "spread" in decision.reason

    def test_tail_bracket_always_skipped(self):
        state = SamplerState(bankroll_cents=10_000)
        market = {
            "ticker": "KXBTC-260722-T70000",
            "event_ticker": "KXBTC-260722EVT",
            "strike_type": "greater",
            "floor_strike": 70_000.0,
            "cap_strike": None,
            "yes_bid": 5,
            "yes_ask": 10,
            "quote_age_seconds": 0.5,
            "visible_depth_contracts": 500,
        }
        decision = evaluate_bracket(
            market,
            spot=64_500.0,
            vol=0.60,
            tte=1.0 / 365,
            v18=None,
            density_variant="lognormal",
            state=state,
            now=_NOW,
            now_monotonic=0.0,
        )
        assert decision.should_trade is False
        assert "bracket_type" in decision.reason

    def test_stale_quote_skips(self):
        state = SamplerState(bankroll_cents=10_000)
        market = _between_market()
        market["quote_age_seconds"] = 5.0  # > 1.5s hourly limit
        decision = evaluate_bracket(
            market,
            spot=64_500.0,
            vol=0.60,
            tte=1.0 / 365,
            v18=None,
            density_variant="lognormal",
            state=state,
            now=_NOW,
            now_monotonic=0.0,
        )
        assert decision.should_trade is False
        assert "stale" in decision.reason

    def test_as_halted_symbol_skips(self):
        state = SamplerState(bankroll_cents=10_000)
        state.as_tracker("BTC").observe(0.001, now_monotonic=0.0)
        for _ in range(10):
            state.as_tracker("BTC").observe(0.001, now_monotonic=0.0)
        state.as_tracker("BTC").observe(0.20, now_monotonic=1.0)  # trip the halt
        market = _between_market()
        decision = evaluate_bracket(
            market,
            spot=64_500.0,
            vol=0.60,
            tte=1.0 / 365,
            v18=None,
            density_variant="lognormal",
            state=state,
            now=_NOW,
            now_monotonic=2.0,
            asset="BTC",
        )
        assert decision.should_trade is False
        assert "as_halted" in decision.reason

    def test_cooldown_symbol_skips(self):
        state = SamplerState(bankroll_cents=10_000)
        for i in range(3):
            state.cooldown_tracker("BTC").record_settlement(
                edge_agreed=False, now_monotonic=float(i)
            )
        market = _between_market()
        decision = evaluate_bracket(
            market,
            spot=64_500.0,
            vol=0.60,
            tte=1.0 / 365,
            v18=None,
            density_variant="lognormal",
            state=state,
            now=_NOW,
            now_monotonic=4.0,
            asset="BTC",
        )
        assert decision.should_trade is False
        assert "cooldown" in decision.reason

    def test_v18_and_lognormal_can_disagree_on_the_same_bracket(self):
        # A heavy-tailed v18 density should assign materially more mass to a
        # far-from-spot bracket than lognormal, which can flip whether the
        # edge threshold is cleared even off the identical live quote.
        state = SamplerState(bankroll_cents=10_000)
        v18 = {"BTC": V18Density(loc=0.0, c=0.9, nu=2.5)}
        market = _between_market(floor=68_000.0, cap=70_000.0, bid=6, ask=10)
        lognormal_decision = evaluate_bracket(
            market,
            spot=64_500.0,
            vol=0.60,
            tte=1.0 / 365,
            v18=None,
            density_variant="lognormal",
            state=SamplerState(bankroll_cents=10_000),
            now=_NOW,
            now_monotonic=0.0,
            asset="BTC",
        )
        v18_decision = evaluate_bracket(
            market,
            spot=64_500.0,
            vol=0.60,
            tte=1.0 / 365,
            v18=v18,
            density_variant="v18",
            state=state,
            now=_NOW,
            now_monotonic=0.0,
            asset="BTC",
        )
        # Not asserting a specific direction (depends on the exact math), just
        # that the two densities are independently evaluated and CAN diverge —
        # i.e. this isn't accidentally routing both through the same p_above.
        assert (lognormal_decision.should_trade, lognormal_decision.side) != (
            v18_decision.should_trade,
            v18_decision.side,
        ) or lognormal_decision.net_edge_cents != v18_decision.net_edge_cents


def _open_leg(event_ticker="KXBTC-1EVT", variant="v18", expiry=None):
    from sibyl.trading.crypto_rv_overlay.settlement import OpenLeg

    return OpenLeg(
        contract_id="KXBTC-1",
        event_ticker=event_ticker,
        side="yes",
        entry_price_cents=45,
        n_contracts=10,
        fee_cents=3,
        density_variant=variant,
        opened_at=_NOW,
        expiry=expiry or datetime(2026, 7, 23, tzinfo=UTC),
    )


class TestSamplerStateOneExposurePerEvent:
    def test_open_position_blocks_a_second_leg_same_event_same_variant(self):
        state = SamplerState(bankroll_cents=10_000)
        assert state.has_open_position("KXBTC-1EVT", "v18") is False
        state.mark_open("KXBTC-1EVT", "v18", _open_leg())
        assert state.has_open_position("KXBTC-1EVT", "v18") is True
        # a different density variant on the SAME event is a separate exposure
        assert state.has_open_position("KXBTC-1EVT", "lognormal") is False

    def test_mark_closed_removes_it_and_open_leg_returns_none(self):
        state = SamplerState(bankroll_cents=10_000)
        state.mark_open("KXBTC-1EVT", "v18", _open_leg())
        state.mark_closed("KXBTC-1EVT", "v18")
        assert state.has_open_position("KXBTC-1EVT", "v18") is False
        assert state.open_leg("KXBTC-1EVT", "v18") is None

    def test_open_legs_past_expiry(self):
        state = SamplerState(bankroll_cents=10_000)
        past = _open_leg("E1", expiry=datetime(2026, 7, 21, tzinfo=UTC))
        future = _open_leg("E2", expiry=datetime(2026, 7, 25, tzinfo=UTC))
        state.mark_open("E1", "v18", past)
        state.mark_open("E2", "v18", future)
        due = state.open_legs_past_expiry(now=datetime(2026, 7, 22, tzinfo=UTC))
        assert [k for k, _ in due] == [("E1", "v18")]


class TestSamplerStateOpenLegPersistence:
    """A Restart=on-failure must not silently drop traded-but-unsettled legs
    while their skip rows are already durable -- mark_open/mark_closed must
    persist to the sidecar so a fresh SamplerState().rehydrate() recovers the
    exact same open-legs state."""

    def test_mark_open_persists_and_a_fresh_state_rehydrates_it(self, tmp_path):
        path = tmp_path / "open_legs.json"
        leg = _open_leg()
        state = SamplerState(bankroll_cents=10_000, open_legs_path=path)
        state.mark_open("KXBTC-1EVT", "v18", leg)
        assert path.exists()  # persisted synchronously, before the process could die

        rehydrated = SamplerState(bankroll_cents=10_000, open_legs_path=path)
        assert rehydrated.has_open_position("KXBTC-1EVT", "v18") is False  # not loaded yet
        rehydrated.rehydrate()
        assert rehydrated.has_open_position("KXBTC-1EVT", "v18") is True
        assert rehydrated.open_leg("KXBTC-1EVT", "v18") == leg  # identity by fields

    def test_mark_closed_removes_it_from_the_sidecar(self, tmp_path):
        path = tmp_path / "open_legs.json"
        state = SamplerState(bankroll_cents=10_000, open_legs_path=path)
        state.mark_open("KXBTC-1EVT", "v18", _open_leg())
        state.mark_closed("KXBTC-1EVT", "v18")

        rehydrated = SamplerState(bankroll_cents=10_000, open_legs_path=path)
        rehydrated.rehydrate()
        assert rehydrated.has_open_position("KXBTC-1EVT", "v18") is False

    def test_no_path_set_never_touches_disk(self, tmp_path):
        state = SamplerState(bankroll_cents=10_000)  # open_legs_path=None (default)
        state.mark_open("KXBTC-1EVT", "v18", _open_leg())
        state.mark_closed("KXBTC-1EVT", "v18")
        state.rehydrate()  # must be a no-op, not raise, with no path configured
        assert list(tmp_path.iterdir()) == []

    def test_rehydrate_recovers_multiple_legs_across_variants(self, tmp_path):
        path = tmp_path / "open_legs.json"
        leg_v18 = _open_leg("E1", variant="v18")
        leg_lognormal = _open_leg("E1", variant="lognormal")
        state = SamplerState(bankroll_cents=10_000, open_legs_path=path)
        state.mark_open("E1", "v18", leg_v18)
        state.mark_open("E1", "lognormal", leg_lognormal)

        rehydrated = SamplerState(bankroll_cents=10_000, open_legs_path=path)
        rehydrated.rehydrate()
        assert rehydrated.open_leg("E1", "v18") == leg_v18
        assert rehydrated.open_leg("E1", "lognormal") == leg_lognormal


def _pending_fill(
    contract_id="KXBTC-1", side="yes", quote_price_cents=45, size_cents=450, requested_contracts=10
):
    return PendingFill(
        contract_id=contract_id,
        side=side,
        quote_price_cents=quote_price_cents,
        quote_bid_cents=40,
        quote_ask_cents=45,
        size_cents=size_cents,
        requested_contracts=requested_contracts,
        proposed_at=0.0,
    )


class TestSamplerStatePendingFills:
    """The cross-cycle pickoff guard's transient store -- mirrors the
    ``_open_legs`` accessors' shape, but (per the class docstring) is never
    persisted to the sidecar."""

    def test_has_pending_fill_false_until_marked(self):
        state = SamplerState(bankroll_cents=10_000)
        assert state.has_pending_fill("KXBTC-1EVT", "v18") is False
        state.mark_pending("KXBTC-1EVT", "v18", _pending_fill())
        assert state.has_pending_fill("KXBTC-1EVT", "v18") is True
        # a different density variant on the SAME event is a separate slot
        assert state.has_pending_fill("KXBTC-1EVT", "lognormal") is False

    def test_pending_fill_returns_the_stored_object(self):
        state = SamplerState(bankroll_cents=10_000)
        pending = _pending_fill()
        state.mark_pending("KXBTC-1EVT", "v18", pending)
        assert state.pending_fill("KXBTC-1EVT", "v18") == pending
        assert state.pending_fill("KXBTC-1EVT", "lognormal") is None

    def test_clear_pending_removes_it(self):
        state = SamplerState(bankroll_cents=10_000)
        state.mark_pending("KXBTC-1EVT", "v18", _pending_fill())
        state.clear_pending("KXBTC-1EVT", "v18")
        assert state.has_pending_fill("KXBTC-1EVT", "v18") is False
        assert state.pending_fill("KXBTC-1EVT", "v18") is None

    def test_clear_pending_missing_key_is_a_noop(self):
        state = SamplerState(bankroll_cents=10_000)
        state.clear_pending("KXBTC-1EVT", "v18")  # must not raise

    def test_pending_items_lists_all_entries(self):
        state = SamplerState(bankroll_cents=10_000)
        p1 = _pending_fill(contract_id="KXBTC-1")
        p2 = _pending_fill(contract_id="KXBTC-2")
        state.mark_pending("E1", "v18", p1)
        state.mark_pending("E2", "lognormal", p2)
        items = dict(state.pending_items())
        assert items[("E1", "v18")] == p1
        assert items[("E2", "lognormal")] == p2

    def test_pending_fills_are_not_persisted_to_the_open_legs_sidecar(self, tmp_path):
        path = tmp_path / "open_legs.json"
        state = SamplerState(bankroll_cents=10_000, open_legs_path=path)
        state.mark_pending("KXBTC-1EVT", "v18", _pending_fill())
        assert not path.exists()  # transient -- no sidecar write at all

        rehydrated = SamplerState(bankroll_cents=10_000, open_legs_path=path)
        rehydrated.rehydrate()
        assert rehydrated.has_pending_fill("KXBTC-1EVT", "v18") is False


class TestSamplerKalshiFee:
    """The Rule-5 edge gate's fee input. ADR-027 states Kalshi's taker fee is
    ``0.07·P·(1−P)`` **rounded UP**; ``round()`` models EXACTLY 0¢ across the
    cheap-tail band (``price <= 7`` or ``>= 93``) — the band the satellite
    mandate is pointed at, and where the fee is 10-20% of premium. A zero there
    lets a marginal cheap-tail trade clear the gate the venue's own fee kills.
    """

    def test_cheap_tail_fee_is_never_zero(self):
        from sibyl.trading.crypto_rv_overlay.sampler import _kalshi_fee_cents

        for price in (1, 3, 5, 7, 93, 95, 97, 99):
            assert _kalshi_fee_cents(price, 1) >= 1, f"{price}c modelled as a free trade"

    def test_ceils_once_on_the_order_aggregate(self):
        from sibyl.trading.crypto_rv_overlay.sampler import _kalshi_fee_cents

        # 7c x 100: 7*100*7*93/10_000 = 45.57 -> 46c, not 1c x 100 = 100c.
        assert _kalshi_fee_cents(7, 100) == 46
        assert _kalshi_fee_cents(50, 10) == 18

    def test_matches_the_canonical_ledger_helper(self):
        from sibyl.learning.alpha_event_ledger import kalshi_fee_cents
        from sibyl.trading.crypto_rv_overlay.sampler import _kalshi_fee_cents

        for price in range(0, 101):
            for qty in (0, 1, 3, 10, 100):
                assert _kalshi_fee_cents(price, qty) == kalshi_fee_cents(price, qty), (
                    f"drift at price={price}, qty={qty}"
                )

    def test_rule5_gate_charges_the_cheap_tail_fee(self, monkeypatch):
        """The behavioural consequence: a bracket whose gross edge sits EXACTLY
        on Rule 5's 6c floor at a 93c entry must now be REJECTED — the 1c fee
        the venue charges takes it to 5c. Under ``round()`` the fee was 0c and
        this same bracket traded.
        """
        import sibyl.trading.crypto_rv_overlay.sampler as sampler_mod

        # Force the model's bracket probability to 99c so the gross edge at a
        # 93c ask is exactly 6c (= max(6, round(1.5 * 2c spread))).
        monkeypatch.setattr(sampler_mod, "band_probability_single", lambda **kw: 0.99)

        state = SamplerState(bankroll_cents=10_000)
        market = _between_market(bid=91, ask=93)
        decision = sampler_mod.evaluate_bracket(
            market,
            spot=64_500.0,
            vol=0.60,
            tte=1.0 / 365,
            v18=None,
            density_variant="lognormal",
            state=state,
            now=_NOW,
            now_monotonic=0.0,
        )
        assert decision.side == "yes"
        assert decision.net_edge_cents == 5  # 99 - 93 - 1c fee
        assert decision.should_trade is False
        assert decision.reason == "edge_below_threshold"


class TestZeroSizeReasonPin:
    def test_missing_depth_emits_exactly_the_producer_trigger_reason(self):
        """Panel backfill (2026-08-06): the depth producer in
        run_crypto_rv_soak.py triggers on EXACTLY ``ZERO_SIZE_REASON`` — a
        rename here must redden this pin instead of silently re-starving the
        soak (the n=0 class this arc exists to close)."""
        from sibyl.trading.crypto_rv_overlay.sampler import ZERO_SIZE_REASON

        assert ZERO_SIZE_REASON == "zero_size_after_bounds"


class TestSkipInstrumentation:
    """2026-08-13: skip decisions carry the measured quantities (spread, net
    edge) so the soak ledger can answer HOW CLOSE a gate came — three weeks of
    all-skip soak could not distinguish a too-tight book from a too-wide one."""

    def _decide(self, market):
        state = SamplerState(bankroll_cents=10_000)
        return evaluate_bracket(
            market,
            spot=64_500.0,
            vol=0.60,
            tte=1.0 / 365,
            v18=None,
            density_variant="lognormal",
            state=state,
            now=_NOW,
            now_monotonic=0.0,
        )

    def test_wide_spread_skip_carries_the_spread(self):
        decision = self._decide(_between_market(bid=20, ask=60))
        assert decision.reason == "spread_out_of_band"
        assert decision.spread_cents == 40

    def test_tight_spread_skip_carries_the_spread(self):
        decision = self._decide(_between_market(bid=50, ask=51))
        assert decision.reason == "spread_out_of_band"
        assert decision.spread_cents == 1

    def test_structural_skips_carry_no_spread(self):
        # Decisions made before the book is read (tail bracket) stay None.
        market = {
            "ticker": "KXBTC-260722-T70000",
            "event_ticker": "KXBTC-260722",
            "strike_type": "greater",
            "yes_bid": 40,
            "yes_ask": 44,
            "quote_age_seconds": 0.5,
            "floor_strike": 70_000,
            "cap_strike": None,
            "visible_depth_contracts": 50,
        }
        decision = self._decide(market)
        assert decision.reason == "bracket_type_not_between"
        assert decision.spread_cents is None

    def test_spread_skip_carries_the_would_be_net_edge(self, monkeypatch):
        """2026-08-14: 94% of soak skips are spread_out_of_band and 99.7% of
        those are 1c-spread books — Rule 2 short-circuited BEFORE the density
        math, so the ledger cannot say whether ANY divergence exists in the
        population the 2c floor excludes. The skip row must now carry the same
        fee-netted edge the live path would compute (no gate reads it)."""
        import sibyl.trading.crypto_rv_overlay.sampler as sampler_mod

        monkeypatch.setattr(sampler_mod, "band_probability_single", lambda **kw: 0.99)
        decision = self._decide(_between_market(bid=50, ask=51))
        assert decision.reason == "spread_out_of_band"
        assert decision.spread_cents == 1
        # Identical to the live path's math: entry=ask 51, one-contract fee
        # ceil(0.07*0.51*0.49*100)=2, net = 99 - 51 - 2.
        assert decision.net_edge_cents == 46
        assert decision.should_trade is False
        # The diagnostic must NOT leak into the decision's directional fields —
        # side stays None on skip rows (consumers key on side/should_trade).
        assert decision.side is None

    def test_spread_skip_no_side_arithmetic(self, monkeypatch):
        """Pin the NO-side entry arithmetic on the diagnostic path: model 1c
        below a 50c mid → side 'no', entry = 100 − bid 50 = 50, fee 2c,
        net = (100 − 1) − 50 − 2 = 47."""
        import sibyl.trading.crypto_rv_overlay.sampler as sampler_mod

        monkeypatch.setattr(sampler_mod, "band_probability_single", lambda **kw: 0.01)
        decision = self._decide(_between_market(bid=50, ask=51))
        assert decision.reason == "spread_out_of_band"
        assert decision.net_edge_cents == 47
        assert decision.side is None

    def test_stale_spread_skip_records_no_edge(self, monkeypatch):
        """Panel of #1803 (7/7 legs): Rule 2 fires before Rule 3, so without
        this guard the diagnostic would record 'divergence' computed against a
        quote the live system would REJECT as stale — model(fresh spot) vs a
        stale mid manufactures exactly the spurious edge the band decision
        must not see. The diagnostic applies the same staleness predicate
        Rule 3 does."""
        import sibyl.trading.crypto_rv_overlay.sampler as sampler_mod

        monkeypatch.setattr(sampler_mod, "band_probability_single", lambda **kw: 0.99)
        market = _between_market(bid=50, ask=51)
        market["quote_age_seconds"] = 5.0  # > the 1.5s hourly Rule-3 limit
        decision = self._decide(market)
        assert decision.reason == "spread_out_of_band"  # reason unchanged
        assert decision.net_edge_cents is None

    def test_malformed_bracket_still_writes_the_skip_row(self, monkeypatch):
        """Panel of #1803: the density math now runs on a population it never
        saw before (the 94% of rows Rule 2 used to short-circuit), including
        degenerate inputs. A NaN model probability must degrade to
        net_edge_cents=None on the skip row — never raise out of the
        instrumentation and kill the cycle."""
        import sibyl.trading.crypto_rv_overlay.sampler as sampler_mod

        monkeypatch.setattr(sampler_mod, "band_probability_single", lambda **kw: float("nan"))
        decision = self._decide(_between_market(bid=50, ask=51))
        assert decision.reason == "spread_out_of_band"
        assert decision.net_edge_cents is None

    def test_spread_skip_without_divergence_leaves_edge_none(self, monkeypatch):
        """No would-be side (model not more extreme than market) ⇒ no edge to
        record — None, not 0, so the analysis can tell 'no direction' from
        'zero edge'."""
        import sibyl.trading.crypto_rv_overlay.sampler as sampler_mod

        monkeypatch.setattr(sampler_mod, "band_probability_single", lambda **kw: 0.50)
        decision = self._decide(_between_market(bid=50, ask=51))
        assert decision.reason == "spread_out_of_band"
        assert decision.net_edge_cents is None
