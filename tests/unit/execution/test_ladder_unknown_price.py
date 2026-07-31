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
