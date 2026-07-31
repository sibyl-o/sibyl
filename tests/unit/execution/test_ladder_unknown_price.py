"""A synthesized ladder bracket has no market quote; the ledger must say so.

ADR-023 P1b's end-of-cycle pass mints a Signal for every bracket of a crypto
scalar partition so the partition is complete and therefore scoreable. Those
brackets were never evaluated against a quote, but `Signal.price_cents` is a
non-optional int, so the synthesizer writes `_CRYPTO_LADDER_UNKNOWN_PRICE_CENTS`
(50) to mean "unknown".

That 50 used to flow straight into `alpha_event_ledger.market_price_cents`, where
`_market_rps_for_event` treats exactly-50 as the paper placeholder and
disqualifies the ENTIRE event from market-relative scoring. So the feature that
completes the ladder so a partition CAN be scored was the feature that
disqualified it — and, worse, a bracket the market genuinely quotes at 50c hit
the same path, a false positive whose only symptom is silence.
"""

from __future__ import annotations

from sibyl.execution.live_trader import (
    _CRYPTO_FULL_LADDER_STRATEGY,
    _CRYPTO_LADDER_UNKNOWN_PRICE_CENTS,
    LiveTrader,
)


class _Sig:
    def __init__(self, strategy: str, price_cents: int) -> None:
        self.strategy = strategy
        self.price_cents = price_cents


def test_synthesized_ladder_row_records_no_market_price():
    """The sentinel must not be written as if it were a quote."""
    sig = _Sig(_CRYPTO_FULL_LADDER_STRATEGY, _CRYPTO_LADDER_UNKNOWN_PRICE_CENTS)
    assert LiveTrader._ledger_market_price_cents(sig) is None


def test_a_real_signal_priced_at_50_keeps_its_price():
    """THE false positive. 50c is a legitimate market price.

    Before this fix a genuinely-50c bracket was indistinguishable from 'no quote'
    and silently disqualified its own event from market scoring, forever.
    """
    sig = _Sig("crypto_directional", 50)
    assert LiveTrader._ledger_market_price_cents(sig) == 50


def test_ordinary_signals_are_unchanged():
    for strategy in ("crypto_directional", "hybrid", "weather_ladder", ""):
        for price in (1, 27, 50, 73, 99):
            sig = _Sig(strategy, price)
            assert LiveTrader._ledger_market_price_cents(sig) == price


def test_the_sentinel_and_the_marker_stay_wired_together():
    """If the synthesizer's strategy string is renamed without updating the
    helper, every synthesized row silently starts writing 50 again — and the
    only symptom would be the scoreboard quietly going market-ineligible."""
    import inspect

    src = inspect.getsource(LiveTrader._record_crypto_full_ladders)
    assert _CRYPTO_FULL_LADDER_STRATEGY in src, (
        "the synthesizer no longer tags its rows with the strategy string the "
        "ledger helper keys on — every synthesized row would silently write 50 "
        "again, and the only symptom would be the scoreboard going quietly "
        "market-ineligible"
    )
