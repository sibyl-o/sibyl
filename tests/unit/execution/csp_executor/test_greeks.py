"""Tests for signed short-put greeks — pins the sign convention the OCaml
engine got wrong (delta=-0.25*n inverted, gamma=vega=0)."""

from __future__ import annotations

from sibyl.execution.csp_executor.greeks import (
    PositionGreeks,
    aggregate_book_greeks,
    short_put_greeks,
)


def _otm_put() -> PositionGreeks:
    # ~25-delta OTM put, ~35 DTE, 30% IV
    return short_put_greeks(spot=100.0, strike=92.0, tte_years=35 / 365.25, iv=0.30, contracts=1)


def test_short_put_signs():
    """A sold put is long delta, short gamma, short vega, long theta."""
    g = _otm_put()
    assert g.delta > 0, "short put must be LONG delta (the OCaml -0.25*n was inverted)"
    assert g.gamma < 0, "short put is short gamma"
    assert g.vega < 0, "short put is short vega (IV spike hurts)"
    assert g.theta > 0, "short put collects theta"


def test_short_put_delta_magnitude_reasonable():
    """A ~25-delta put, multiplied by 100 shares, is roughly +15..+35 delta."""
    g = _otm_put()
    assert 5.0 < g.delta < 45.0


def test_more_contracts_scale_linearly():
    one = short_put_greeks(spot=100.0, strike=92.0, tte_years=0.1, iv=0.3, contracts=1)
    three = short_put_greeks(spot=100.0, strike=92.0, tte_years=0.1, iv=0.3, contracts=3)
    assert abs(three.delta - 3 * one.delta) < 1e-9
    assert abs(three.vega - 3 * one.vega) < 1e-9


def test_aggregate_sums_signed_greeks():
    a = short_put_greeks(spot=100.0, strike=92.0, tte_years=0.1, iv=0.3, contracts=1)
    b = short_put_greeks(spot=200.0, strike=185.0, tte_years=0.1, iv=0.4, contracts=2)
    book = aggregate_book_greeks([a, b])
    assert abs(book.delta - (a.delta + b.delta)) < 1e-9
    assert abs(book.vega - (a.vega + b.vega)) < 1e-9
    # Book of short puts: net long delta, net short vega
    assert book.delta > 0
    assert book.vega < 0


def test_empty_book_is_zero():
    book = aggregate_book_greeks([])
    assert book == PositionGreeks(0.0, 0.0, 0.0, 0.0)
