"""P1a — event-aware coherent scalar-bracket partition.

2026-07-14 provider revision: the partition's p_above is now LOGNORMAL
(event_ladder.lognormal_p_above — monotone + strike-sensitive by construction),
not the XGB boundary sweep: live rows proved the sweep flat in the boundary
(~0.18 across a 46%-of-spot range), which PAVA telescoped into a coherent-sum
but DEGENERATE partition (0.82 in a 1¢ bottom tail). The XGB sweep
(_raw_p_above/_p_above_provider) is benched, not deleted. Every leg of an event
still reads ONE memoized telescoping partition whose Σp≈1 the firewall admits.
"""

from __future__ import annotations

import math

import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto import bracket_scan
from sibyl.domains.crypto.event_ladder import MASS_TOL as _MASS_TOL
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
    mdl.set_spot_price("BTC", _SPOT)  # public setter: marks LIVE provenance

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
        assert res["band_prob_method"] == "lognormal_ladder"  # took the coherent path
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
    assert res.get("band_prob_method") != "lognormal_ladder"


def test_p_above_provider_is_monotone_input_ok(model):
    # The BENCHED XGB provider (kept for a future strike-sensitive retrain) still
    # clips raw P(S>b) into [0,1] and memoizes.
    meta = _meta(f"{_EVENT}-B60000", floor=60000.0, cap=60500.0)
    p_above = model._p_above_provider(base_metadata=meta, context={})
    lo, hi = p_above(59000.0), p_above(63000.0)
    assert 0.0 <= hi <= lo <= 1.0  # survival decreases with strike


def test_far_tail_is_earned_model_output_not_a_clamp(model):
    # The tails must be EARNED from the lognormal survival (telescoped), NOT a
    # numeric floor: less = 1 - N(d2 @ 60000), greater = N(d2 @ 62000) for the
    # same (spot, vol, tte) snapshot the branch uses.
    from sibyl.domains.crypto.event_ladder import lognormal_p_above
    from sibyl.domains.crypto.model import DEFAULT_BTC_VOL

    bracket_scan.clear_scanned_markets()
    bracket_scan.register_scanned_markets(_markets())
    res_less = model.predict_full(f"{_EVENT}-L", _meta(f"{_EVENT}-L", cap=_BOUNDS[0]))
    res_greater = model.predict_full(f"{_EVENT}-G", _meta(f"{_EVENT}-G", floor=_BOUNDS[-1]))
    pa = lognormal_p_above(_SPOT, model._vols.get("BTC", DEFAULT_BTC_VOL), 0.02)
    assert res_less["probability"] == pytest.approx(1.0 - pa(_BOUNDS[0]), abs=1e-6)
    assert res_greater["probability"] == pytest.approx(pa(_BOUNDS[-1]), abs=1e-6)
    assert res_greater["probability"] > 1e-6  # earned, not floored
    bracket_scan.clear_scanned_markets()


def test_single_boundary_event_does_not_raise(model):
    # A degenerate 2-market event (one less + one greater at the same boundary):
    # band_probabilities must return a valid partition or the path fails soft.
    bracket_scan.clear_scanned_markets()
    bracket_scan.register_scanned_markets(
        [
            {
                "ticker": f"{_EVENT}-L",
                "strike_type": "less",
                "cap_strike": 61000.0,
                "event_ticker": _EVENT,
            },
            {
                "ticker": f"{_EVENT}-G",
                "strike_type": "greater",
                "floor_strike": 61000.0,
                "event_ticker": _EVENT,
            },
        ]
    )
    res = model.predict_full(f"{_EVENT}-L", _meta(f"{_EVENT}-L", cap=61000.0))
    assert 1e-6 <= res["probability"] <= 1.0  # valid, never raises
    bracket_scan.clear_scanned_markets()


def test_ml_failure_does_not_drop_partition(model):
    # Provider revision consequence: the partition is lognormal, so an ML failure
    # (previously fatal to the whole event under the XGB sweep) must NOT drop the
    # coherent path — measurement no longer depends on the classifier.
    bracket_scan.clear_scanned_markets()
    bracket_scan.register_scanned_markets(_markets())
    model._predict_ml = lambda *a, **k: None  # type: ignore[assignment]
    res = model.predict_full(
        f"{_EVENT}-B60000", _meta(f"{_EVENT}-B60000", floor=60000.0, cap=60500.0)
    )
    assert res["band_prob_method"] == "lognormal_ladder"  # coherent path held
    bracket_scan.clear_scanned_markets()


def test_coherent_branch_never_raises_out_of_predict_full(model):
    # Ship-blocker fix: the coherent branch runs code (scalar_bracket_event_id,
    # the partition build) in predict_full's frame — an exception there must NOT
    # escape (it's on the paper trade path). Break something ONLY the coherent
    # branch uses (the partition builder) so the exception can only come from that
    # branch, and assert predict_full falls soft to the per-contract path.
    bracket_scan.clear_scanned_markets()
    bracket_scan.register_scanned_markets(_markets())

    def _boom(*_a, **_k):
        raise RuntimeError("boom")

    model._coherent_partition_for_event = _boom  # type: ignore[assignment]
    # Must NOT raise; falls soft to the per-contract (lognormal) path.
    res = model.predict_full(
        f"{_EVENT}-B60000", _meta(f"{_EVENT}-B60000", floor=60000.0, cap=60500.0)
    )
    assert res.get("band_prob_method") != "lognormal_ladder"
    assert "probability" in res
    bracket_scan.clear_scanned_markets()


def test_failed_partition_is_not_cached_so_it_retries(model, monkeypatch):
    # A transient failure must NOT freeze the event on the fallback: None results
    # are never cached, so a later cycle retries. Failure now comes from the
    # ladder machinery itself (the partition no longer touches _predict_ml).
    bracket_scan.clear_scanned_markets()
    bracket_scan.register_scanned_markets(_markets())

    def _boom(*_a, **_k):
        raise RuntimeError("transient scan failure")

    monkeypatch.setattr(bracket_scan, "scanned_event_ladder", _boom)
    model.predict_full(f"{_EVENT}-B60000", _meta(f"{_EVENT}-B60000", floor=60000.0, cap=60500.0))
    assert len(model._ladder_cache) == 0  # nothing cached on failure
    monkeypatch.undo()  # scan recovers → the SAME event scores coherently (retry works)
    res = model.predict_full(
        f"{_EVENT}-B60000", _meta(f"{_EVENT}-B60000", floor=60000.0, cap=60500.0)
    )
    assert res["band_prob_method"] == "lognormal_ladder"
    assert len(model._ladder_cache) == 1  # success now cached
    bracket_scan.clear_scanned_markets()


def test_nan_context_vol_never_poisons_partition(model):
    # A NaN implied_vol in context must fall to the asset default (NaN > 0 is
    # False), never producing a NaN probability from the lognormal ladder.
    bracket_scan.clear_scanned_markets()
    bracket_scan.register_scanned_markets(_markets())
    res = model.predict_full(
        f"{_EVENT}-B60000",
        _meta(f"{_EVENT}-B60000", floor=60000.0, cap=60500.0),
        implied_vol=float("nan"),
    )
    assert res["band_prob_method"] == "lognormal_ladder"
    import math as _m

    assert not _m.isnan(res["probability"])
    bracket_scan.clear_scanned_markets()


def test_far_below_tail_is_near_zero_not_degenerate(model):
    # THE live-bug regression (event KXETH-26JUL1418): a bottom tail ~45% below
    # spot was recorded at 0.822 under the flat XGB sweep. Under the lognormal
    # ladder it must be ~0 — the partition may never dump its mass into a
    # far-OTM tail the market prices at 1¢.
    far_event = "KXBTC-26JUL0399"
    markets = [
        {
            "ticker": f"{far_event}-L",
            "strike_type": "less",
            "cap_strike": 30000.0,  # ~50% below spot
            "event_ticker": far_event,
        },
        {
            "ticker": f"{far_event}-B",
            "strike_type": "between",
            "floor_strike": 30000.0,
            "cap_strike": 61000.0,
            "event_ticker": far_event,
        },
        {
            "ticker": f"{far_event}-G",
            "strike_type": "greater",
            "floor_strike": 61000.0,
            "event_ticker": far_event,
        },
    ]
    bracket_scan.clear_scanned_markets()
    bracket_scan.register_scanned_markets(markets)
    res = model.predict_full(f"{far_event}-L", _meta(f"{far_event}-L", cap=30000.0))
    assert res["band_prob_method"] == "lognormal_ladder"
    assert res["probability"] < 0.01  # ≈0, NOT 0.82
    bracket_scan.clear_scanned_markets()


def test_stale_default_spot_skips_partition(model):
    # Spot-freshness guard (provenance-based): an asset that has never received a
    # LIVE spot must not get a coherent ladder centred on the ctor default — the
    # branch falls through to the per-contract path (whose rows the Σp firewall
    # honestly drops). A live update via context restores the coherent path.
    bracket_scan.clear_scanned_markets()
    bracket_scan.register_scanned_markets(_markets())
    model._spot_live_assets.clear()  # simulate: never received a live spot
    res = model.predict_full(
        f"{_EVENT}-B60000", _meta(f"{_EVENT}-B60000", floor=60000.0, cap=60500.0)
    )
    assert res.get("band_prob_method") != "lognormal_ladder"
    # a live spot arriving via context re-enables the coherent path
    res2 = model.predict_full(
        f"{_EVENT}-B60000",
        _meta(f"{_EVENT}-B60000", floor=60000.0, cap=60500.0),
        spot_price=_SPOT,
    )
    assert res2["band_prob_method"] == "lognormal_ladder"
    bracket_scan.clear_scanned_markets()


def test_near_money_bracket_gets_substantive_mass(model):
    # The other half of the live bug: near-money brackets were pinned at the 0.01
    # clamp while the market priced them at 70¢. The live events are HOURLY —
    # at a short tte the lognormal ladder must give the bracket at spot real mass.
    model._time_to_expiry = lambda *_a, **_k: 0.001  # type: ignore[assignment]  # ≈9h
    bracket_scan.clear_scanned_markets()
    bracket_scan.register_scanned_markets(_markets())
    res = model.predict_full(
        f"{_EVENT}-B61000", _meta(f"{_EVENT}-B61000", floor=61000.0, cap=61500.0)
    )
    assert res["band_prob_method"] == "lognormal_ladder"
    assert res["probability"] > 0.1  # substantive, not clamp-floored (was 0.01 live)
    bracket_scan.clear_scanned_markets()


def test_latest_partition_returns_full_ladder_after_warm(model):
    bracket_scan.clear_scanned_markets()
    bracket_scan.register_scanned_markets(_markets())  # the full ladder
    # warm the memo by scoring ONE leg
    model.predict_full(f"{_EVENT}-B60000", _meta(f"{_EVENT}-B60000", floor=60000.0, cap=60500.0))
    probs = model.latest_partition(_EVENT)
    assert probs is not None
    assert set(probs) == {m["ticker"] for m in _markets()}  # ALL brackets, not just the queried one
    assert abs(sum(probs.values()) - 1.0) <= 0.01  # telescopes
    bracket_scan.clear_scanned_markets()


def test_latest_partition_none_when_cold(model):
    assert model.latest_partition("KXBTC-NEVER") is None


# ── #2298: the model surfaces the mass verdict beside the monotonicity count ──


def _five_overlapping_tails(event: str) -> list[dict]:
    """The #2298 input: five tails under ONE event, no betweens, no partition."""
    return [
        {"ticker": f"{event}-T95000", "strike_type": "greater", "floor_strike": 95000.0},
        {"ticker": f"{event}-T80000", "strike_type": "greater", "floor_strike": 80000.0},
        {"ticker": f"{event}-T20000", "strike_type": "greater", "floor_strike": 20000.0},
        {"ticker": f"{event}-T200000", "strike_type": "greater", "floor_strike": 200000.0},
        {"ticker": f"{event}-B50000", "strike_type": "less", "cap_strike": 50000.0},
    ]


def test_the_model_reports_the_2_5_input_as_a_mass_violation(model):
    """The #2298 observation, reproduced through the real coherent branch.

    An EXPIRED event (tte 0) makes the lognormal survival a flat 0.5 at every
    boundary — monotone, so ``coherent_n_violations`` is 0 — and five tails at
    0.5 apiece sum to 2.5. Before the fix that was the whole report; the model
    priced every contract at a flat 0.5 that read like "no opinion" rather than
    "this input was not a probability distribution". The mass verdict is the
    field that now says so.
    """
    model._time_to_expiry = lambda *_a, **_k: 0.0  # type: ignore[assignment]  # expired
    bracket_scan.clear_scanned_markets()
    bracket_scan.register_scanned_markets(_five_overlapping_tails(_EVENT))
    res = model.predict_full(f"{_EVENT}-T95000", _meta(f"{_EVENT}-T95000", floor=95000.0))
    assert res["model_type"] == "crypto_coherent_ladder"
    assert res["coherent_n_violations"] == 0
    # The load-bearing assertion is the VERDICT, not the incident's exact sum.
    # `== 2.5` pinned the accidental output of a SECOND defect: flat 0.5 is not
    # the tte->0 limit of a survival curve (the limit is a step), and #2309 —
    # already filed — will change what an expired event produces. Under a step
    # the same five tails sum to 3.0, the mass check still fires correctly, and
    # a `== 2.5` here would go red on a sibling PR's fix for a reason that has
    # nothing to do with #2298. Two reviewers flagged the coupling.
    assert res["coherent_prob_sum"] > 1.0 + _MASS_TOL
    assert res["coherent_mass_violation"] is True
    # Recorded for the incident, not asserted as the property:
    # at the head that filed #2298 this was exactly 2.5 with probability 0.5.
    bracket_scan.clear_scanned_markets()


def test_the_model_reports_no_mass_violation_for_the_genuine_ladder(model):
    """The control: the complete partition prices coherently and stays quiet."""
    bracket_scan.clear_scanned_markets()
    bracket_scan.register_scanned_markets(_markets())
    res = model.predict_full(
        f"{_EVENT}-B60000", _meta(f"{_EVENT}-B60000", floor=60000.0, cap=60500.0)
    )
    assert res["model_type"] == "crypto_coherent_ladder"
    assert res["coherent_n_violations"] == 0
    assert res["coherent_mass_violation"] is False
    bracket_scan.clear_scanned_markets()


# ── #2301 item 7: a `between` the venue payload left half-bounded ─────────────


@pytest.mark.parametrize(
    ("floor", "cap"),
    [(60000.0, None), (None, 60500.0)],
    ids=["cap-missing", "floor-missing"],
)
def test_a_between_with_a_missing_bound_is_refused_not_priced(model, floor, cap):
    """``register_scanned_markets`` caches any dict with a truthy ``strike_type``,
    so a Kalshi payload carrying ``between`` with a null bound reaches the model
    through the parser. The metadata here comes from the parser itself, not a
    hand-built dict, so the shape is the one production would see.

    Two readings: REFUSE (no probability; ``should_trade`` False, ``model_type``
    ``crypto_band``) versus SUBSTITUTE — price the ticker label ``60250`` as the
    missing bound, or the band as a tail off the bound that exists — which
    returns ``should_trade=True`` and ``model_type="crypto_band_bs"``. The
    mutation that deletes the None-guard raises ``TypeError`` out of
    ``predict_full`` instead. Both ``_btc_between`` helpers always set both
    bounds, so no test had ever built this shape.
    """
    from sibyl.domains.crypto.parser import CryptoContractParser

    ticker = f"{_EVENT}-B60250"
    bracket_scan.clear_scanned_markets()
    bracket_scan.register_scanned_markets(
        [
            {
                "ticker": ticker,
                "strike_type": "between",
                "floor_strike": floor,
                "cap_strike": cap,
                "event_ticker": _EVENT,
            }
        ]
    )
    meta = CryptoContractParser().parse(ticker)
    assert meta is not None and meta.contract_type == "price_between"
    assert (meta.extra["floor"], meta.extra["cap"]) == (floor, cap)  # the half-bound survived
    res = model.predict_full(ticker, meta)
    assert res.get("should_trade") is False
    assert res.get("model_type") == "crypto_band"
    assert "bracket" in str(res.get("error", ""))
    assert res.get("band_prob_method") != "lognormal_ladder"
    bracket_scan.clear_scanned_markets()


def test_latest_partition_returns_most_recent_snapshot(model):
    # End-of-cycle multi-snapshot: the SAME event is scored at two DIFFERENT spots
    # (two distinct _ladder_cache keys). latest_partition must return the probs of
    # the MOST-RECENTLY-scored snapshot — a stale return would silently create a
    # mixed-basis partition (the exact P1b failure this accessor exists to prevent).
    bracket_scan.clear_scanned_markets()
    bracket_scan.register_scanned_markets(_markets())

    # Snapshot 1: spot 61000, survival centered at 61000 (fixture default stub).
    model.predict_full(f"{_EVENT}-B60000", _meta(f"{_EVENT}-B60000", floor=60000.0, cap=60500.0))
    first = dict(model.latest_partition(_EVENT))  # single entry → clean single-match read

    # Snapshot 2: a DIFFERENT spot (→ a second distinct cache key) AND a different
    # survival center (→ different probs), scored LAST so it is the freshest.
    model._spot_prices["BTC"] = 61500.0
    model._predict_ml = lambda metadata, **_ctx: {  # type: ignore[assignment]
        "probability": _survival(float(metadata.extra["strike"]), center=61500.0)
    }
    model.predict_full(f"{_EVENT}-B60000", _meta(f"{_EVENT}-B60000", floor=60000.0, cap=60500.0))

    # TWO distinct cache entries for the event → the "freshest of several" loop
    # branch (overwriting a prior match) is genuinely exercised.
    assert sum(1 for k in model._ladder_cache if k[0] == _EVENT) == 2

    latest = model.latest_partition(_EVENT)
    assert latest is not None
    assert set(latest) == {m["ticker"] for m in _markets()}  # still the full ladder
    assert abs(sum(latest.values()) - 1.0) <= 0.01  # telescopes
    # Freshest, NOT stale: the second snapshot's probs differ from the first, and
    # latest_partition returns the second (last-touched) entry, not the first.
    assert latest != first
    last_key = [k for k in model._ladder_cache if k[0] == _EVENT][-1]
    assert latest == model._ladder_cache[last_key]["probs"]
    bracket_scan.clear_scanned_markets()
