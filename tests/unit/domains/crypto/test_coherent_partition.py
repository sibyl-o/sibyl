"""P1a — event-aware coherent scalar-bracket partition (Option B).

The model's own P(S>b), evaluated at every event boundary and run through
event_ladder.band_probabilities (PAVA isotonic), must telescope to ~1 so the
per-bracket P(YES) form a valid partition the Σp firewall admits — replacing the
incoherent per-contract split (lognormal `between` + discriminative `tail`).
"""

from __future__ import annotations

import math

import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto import bracket_scan
from sibyl.domains.crypto.model import CryptoPredictionModel

_EVENT = "KXBTC-26JUL0323"
_SPOT = 61000.0
# Boundaries: less(<=60000) | 4 between [60000..62000) | greater(>=62000).
_BOUNDS = [60000.0, 60500.0, 61000.0, 61500.0, 62000.0]


def _markets() -> list[dict]:
    m = [
        {
            "ticker": f"{_EVENT}-L",
            "strike_type": "less",
            "cap_strike": _BOUNDS[0],
            "event_ticker": _EVENT,
        },
        {
            "ticker": f"{_EVENT}-G",
            "strike_type": "greater",
            "floor_strike": _BOUNDS[-1],
            "event_ticker": _EVENT,
        },
    ]
    for i in range(len(_BOUNDS) - 1):
        m.append(
            {
                "ticker": f"{_EVENT}-B{int(_BOUNDS[i])}",
                "strike_type": "between",
                "floor_strike": _BOUNDS[i],
                "cap_strike": _BOUNDS[i + 1],
                "event_ticker": _EVENT,
            }
        )
    return m


def _survival(strike: float, *, center: float = _SPOT, scale: float = 400.0) -> float:
    # A monotone-decreasing P(S>strike): ~1 far below spot, ~0 far above.
    return 1.0 / (1.0 + math.exp((strike - center) / scale))


@pytest.fixture
def model() -> CryptoPredictionModel:
    mdl = CryptoPredictionModel()
    mdl._loaded = True
    mdl._spot_prices["BTC"] = _SPOT

    # Stub the discriminative P(S>K) with a monotone survival by the metadata strike.
    def _stub_ml(metadata, **_ctx):
        return {"probability": _survival(float(metadata.extra["strike"]))}

    mdl._predict_ml = _stub_ml  # type: ignore[assignment]
    mdl._time_to_expiry = lambda *_a, **_k: 0.02  # type: ignore[assignment]
    return mdl


def _meta(ticker: str, *, floor=None, cap=None) -> ContractMetadata:
    ct = "price_above"
    if "-B" in ticker:
        ct = "price_between"
    elif ticker.endswith("-L"):
        ct = "price_below"
    extra = {
        "asset": "BTC",
        "strike": cap or floor or _SPOT,
        "expiry_year": 2026,
        "expiry_month": 7,
        "expiry_day": 23,
        "floor": floor,
        "cap": cap,
    }
    return ContractMetadata(domain="crypto", contract_type=ct, raw_id=ticker, extra=extra)


def test_event_partition_telescopes_to_one(model):
    bracket_scan.clear_scanned_markets()
    bracket_scan.register_scanned_markets(_markets())
    probs = {}
    for m in _markets():
        meta = _meta(m["ticker"], floor=m.get("floor_strike"), cap=m.get("cap_strike"))
        res = model.predict_full(m["ticker"], meta)
        assert res["band_prob_method"] == "xgb_pava"  # took the coherent path
        probs[m["ticker"]] = res["probability"]
    # The whole event's recorded ladder telescopes to ~1 (the Σp firewall admits it).
    assert abs(sum(probs.values()) - 1.0) <= 0.01
    assert all(1e-6 <= p <= 1.0 for p in probs.values())
    bracket_scan.clear_scanned_markets()


def test_snapshot_consistency_one_partition_per_event(model):
    # Two legs of one event read the IDENTICAL memoized partition (same spot/vol/tte).
    bracket_scan.clear_scanned_markets()
    bracket_scan.register_scanned_markets(_markets())
    r1 = model.predict_full(f"{_EVENT}-L", _meta(f"{_EVENT}-L", cap=_BOUNDS[0]))
    r2 = model.predict_full(f"{_EVENT}-G", _meta(f"{_EVENT}-G", floor=_BOUNDS[-1]))
    # both scored off the same cached ladder → same prob_sum diagnostic
    assert r1["coherent_prob_sum"] == r2["coherent_prob_sum"]
    bracket_scan.clear_scanned_markets()


def test_unscanned_event_falls_through(model):
    # No scan cache → coherent path is skipped, falls through to the per-contract
    # path (which for price_between is the lognormal band). Never raises; no
    # band_prob_method stamp.
    bracket_scan.clear_scanned_markets()
    res = model.predict_full(
        f"{_EVENT}-B60000", _meta(f"{_EVENT}-B60000", floor=60000.0, cap=60500.0)
    )
    assert res.get("band_prob_method") != "xgb_pava"


def test_p_above_provider_is_monotone_input_ok(model):
    # The provider clips raw P(S>b) into [0,1] and memoizes.
    meta = _meta(f"{_EVENT}-B60000", floor=60000.0, cap=60500.0)
    p_above = model._p_above_provider(base_metadata=meta, context={})
    lo, hi = p_above(59000.0), p_above(63000.0)
    assert 0.0 <= hi <= lo <= 1.0  # survival decreases with strike
