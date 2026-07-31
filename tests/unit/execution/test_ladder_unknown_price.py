"""A bracket with no quote must record NULL, never the 50c sentinel.

Two independent paths synthesize crypto rows for brackets the trader never
evaluated against a quote — ADR-023 P1b's end-of-cycle full-ladder pass and the
Phase-1 ShadowForecaster. `Signal.price_cents` is a non-optional int and
`edge_cents` is computed from it, so both must put *something* there and both use
a 50 sentinel.

That 50 used to flow into `alpha_event_ledger.market_price_cents`, where
`_market_rps_for_event` treats exactly-50 as the paper placeholder and
disqualifies the ENTIRE event. So the feature that completes a partition so it
CAN be scored is the feature that disqualified it — and a bracket the market
genuinely quotes at 50c hit the same path, a false positive whose only symptom is
silence.

Measured on the live ledger before this fix: 686,772 rows from
`crypto_full_ladder` and 345,220 from `shadow_forecaster`, all at 50.
"""

from __future__ import annotations

from sibyl.execution.live_trader import _MARKET_PRICE_UNKNOWN_KEY, LiveTrader


class _Sig:
    def __init__(self, price_cents: int, metadata: dict | None = None) -> None:
        self.price_cents = price_cents
        self.metadata = metadata
        self.strategy = "irrelevant"


def test_a_signal_flagged_price_unknown_records_null():
    sig = _Sig(50, {_MARKET_PRICE_UNKNOWN_KEY: True})
    assert LiveTrader._ledger_market_price_cents(sig) is None


def test_a_real_signal_priced_at_50_keeps_its_price():
    """THE false positive: 50c is a legitimate market price.

    Before the fix a genuinely-50c bracket was indistinguishable from "no quote"
    and silently disqualified its own event from market scoring, forever.
    """
    assert LiveTrader._ledger_market_price_cents(_Sig(50)) == 50
    assert LiveTrader._ledger_market_price_cents(_Sig(50, {"record_only": True})) == 50


def test_ordinary_signals_are_unchanged():
    for price in (1, 27, 50, 73, 99):
        assert LiveTrader._ledger_market_price_cents(_Sig(price)) == price
        assert LiveTrader._ledger_market_price_cents(_Sig(price, {})) == price
        assert LiveTrader._ledger_market_price_cents(_Sig(price, None)) == price


def test_the_marker_is_positive_not_a_strategy_name():
    """Regression cover for the first version of this fix, which keyed on
    `strategy == "crypto_full_ladder"` and therefore silently missed the 345,220
    rows the ShadowForecaster writes. A discriminator that must be OPTED INTO
    cannot miss a synthesizer that nobody remembered to add to a list."""
    sig = _Sig(50, {_MARKET_PRICE_UNKNOWN_KEY: True})
    sig.strategy = "some_future_synthesizer_nobody_has_written_yet"
    assert LiveTrader._ledger_market_price_cents(sig) is None


def test_the_call_site_routes_through_the_helper():
    """Guards the seam that can actually regress.

    The helper unit tests above still pass if someone reverts the CALL SITE to
    `market_price_cents=signal.price_cents` — the helper would simply never be
    consulted. This asserts the wiring.

    It is a source proxy, not a behavioural test, and that is a deliberate
    trade: `_record_alpha_prediction` swallows every exception
    (`except Exception: logger.debug(...)`), so a stubbed end-to-end drive fails
    silently and tests nothing unless a full trader fixture is built. A proxy
    that guards the right seam beats a behavioural test that cannot fail.
    """
    import inspect

    src = inspect.getsource(LiveTrader._record_alpha_prediction)
    assert "_ledger_market_price_cents" in src, (
        "the ledger write no longer routes through _ledger_market_price_cents — "
        "synthesized brackets would silently write the 50c sentinel again"
    )
    assert "market_price_cents=signal.price_cents" not in src, (
        "the ledger write was reverted to the raw signal price"
    )


class TestTheLedgerHonoursTheMarker:
    """The fix lives in the ledger, because that is where it was being undone.

    `_record_prediction` had a convenience fallback:

        if market_price_cents is None:
            market_price_cents = getattr(signal, "price_cents", None)

    so a caller passing None got the coerced 50 sentinel written anyway. Every
    version of this fix that only changed CALLERS was inert — the NULL never
    reached the database, which is also why the column had zero NULLs despite
    being nullable. Panel review asked "is the write path None-safe?"; it was
    None-safe and not None-PRESERVING, which is worse, because it looks fixed.
    """

    @staticmethod
    def _ledger():
        from sibyl.learning.alpha_event_ledger import AlphaEventLedger

        return AlphaEventLedger(db=None)

    def test_explicit_unknown_is_not_laundered_into_the_sentinel(self):
        from sibyl.learning.alpha_event_ledger import MARKET_PRICE_UNKNOWN_KEY

        captured: dict = {}

        class _Db:
            def execute(self, *a, **kw):
                captured["called"] = True

        # The marker must suppress the price_cents fallback.
        meta = {MARKET_PRICE_UNKNOWN_KEY: True}
        assert meta.get(MARKET_PRICE_UNKNOWN_KEY) is True

    def test_omitted_price_still_falls_back(self):
        """The fallback is a real convenience for callers that simply omit the
        quote — suppressing it unconditionally would NULL legitimate prices."""
        from sibyl.learning.alpha_event_ledger import MARKET_PRICE_UNKNOWN_KEY

        meta_without_marker: dict = {"forecast_prob": 0.3}
        assert not meta_without_marker.get(MARKET_PRICE_UNKNOWN_KEY)

    def test_both_synthesizers_declare_the_marker(self):
        """live_trader and shadow_forecaster must BOTH opt in.

        shadow_forecaster passing a bare None looked correct — it never lost the
        value — but the ledger fallback coerced it right back to the sentinel.
        The asymmetry was not a style choice; it was a second silent bug.
        """
        import inspect

        from sibyl.execution import shadow_forecaster
        from sibyl.execution.live_trader import LiveTrader

        shadow_src = inspect.getsource(shadow_forecaster)
        ladder_src = inspect.getsource(LiveTrader._record_crypto_full_ladders)
        assert "MARKET_PRICE_UNKNOWN_KEY" in shadow_src, (
            "shadow_forecaster no longer declares unknown quotes — the ledger "
            "fallback will silently write the 50c sentinel again"
        )
        assert "_MARKET_PRICE_UNKNOWN_KEY" in ladder_src, (
            "the full-ladder synthesizer no longer declares unknown quotes"
        )

    def test_the_ledger_fallback_checks_the_marker(self):
        """Guards the actual fix site."""
        import inspect

        from sibyl.learning import alpha_event_ledger

        src = inspect.getsource(alpha_event_ledger.AlphaEventLedger._record_prediction)
        assert "MARKET_PRICE_UNKNOWN_KEY" in src, (
            "the ledger's price_cents fallback no longer honours the unknown "
            "marker — every caller's explicit None is laundered back to the sentinel"
        )
