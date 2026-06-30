"""TSMOM honors the macro-regime exposure multiplier in sizing (4a)."""

from __future__ import annotations

import pytest

from sibyl.trading.futures.tsmom_strategy import TSMOMStrategy


def _strategy() -> TSMOMStrategy:
    # No vol_tracker → vol-target leverage falls back to 1.0, isolating the overlay.
    return TSMOMStrategy()


def test_multiplier_scales_contract_count():
    s = _strategy()
    root = s._tsmom_config.enabled_roots[0]
    fam = s._registry.family(root)
    price = 500_000
    notional = price * fam.multiplier_cents
    equity = notional * 4  # ~4 contracts at full exposure

    full = s._target_quantity(root, 1, latest_price_cents=price, equity_cents=equity)
    s.set_macro_exposure_multiplier(0.5)
    half = s._target_quantity(root, 1, latest_price_cents=price, equity_cents=equity)

    assert full >= 2
    assert half == full // 2  # exposure halved → integer-halved contracts


def test_set_multiplier_clamps_above_one():
    s = _strategy()
    s.set_macro_exposure_multiplier(1.8)  # macro can only de-risk, never lever up
    assert s._macro_exposure_multiplier == 1.0


def test_refresh_noop_without_provider():
    s = _strategy()
    assert s.refresh_macro_regime() == 1.0


def test_refresh_sets_multiplier_from_provider():
    class _Provider:
        def load(self):
            return {"macro": object()}

        def latest_value(self, macro, series, as_of):
            return {"VIXCLS": 32.0, "DGS10": 4.0, "DGS2": 4.2}.get(series)  # high VIX, inverted

    s = TSMOMStrategy(macro_provider=_Provider())
    m = s.refresh_macro_regime(as_of="2026-06-29")
    # high VIX (0.40) × inverted curve (0.75) = 0.30
    assert m == pytest.approx(0.30)
    assert s._macro_exposure_multiplier == pytest.approx(0.30)
