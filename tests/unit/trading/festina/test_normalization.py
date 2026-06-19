"""Festina source normalization — percentile-rank default + min-max retained.

The percentile-rank default (2026-06-19) fixed the dormant-book regression: a single
options-flow outlier ~900× the universe median collapsed min-max toward the median,
deflating the composite below the conviction gate. These tests pin the outlier-immunity
and the rank semantics so that regression can't silently return.
"""

from __future__ import annotations

import math

from sibyl.trading.festina.sources._file_backed import (
    FileBackedSource,
    _min_max_to_signed,
    _percentile_rank_to_signed,
)

# ── _percentile_rank_to_signed ───────────────────────────────────────


def test_endpoints_and_median():
    out = _percentile_rank_to_signed({"lo": -5.0, "mid": 0.0, "hi": 7.0})
    assert out["lo"] == -1.0  # min → -1
    assert out["hi"] == 1.0  # max → +1
    assert out["mid"] == 0.0  # median of 3 → 0


def test_monotonic_in_raw_value():
    raw = {f"t{i}": float(i) for i in range(11)}
    out = _percentile_rank_to_signed(raw)
    vals = [out[f"t{i}"] for i in range(11)]
    assert vals == sorted(vals)  # rank order preserved
    assert vals[0] == -1.0 and vals[-1] == 1.0
    assert vals[5] == 0.0  # exact middle of 11 → 0


def test_outlier_immunity_is_the_whole_point():
    # One 1000x outlier. Under MIN-MAX it pins itself at +1 and crushes the
    # other 9 names toward -1 (the dormant-book bug). Under PERCENTILE-RANK
    # the outlier is just the top rank and the rest still spread uniformly.
    raw = {f"t{i}": float(i) for i in range(9)}
    raw["outlier"] = 1000.0
    mm = _min_max_to_signed(raw)
    pr = _percentile_rank_to_signed(raw)

    # min-max: every non-outlier name is crushed into the bottom sliver.
    assert all(mm[f"t{i}"] < -0.97 for i in range(9))
    # percentile-rank: the non-outlier names still occupy the full lower-to-mid
    # range — t0 at -1, the median name near 0 — not all crushed negative.
    assert pr["t0"] == -1.0
    assert pr["outlier"] == 1.0
    assert max(pr[f"t{i}"] for i in range(9)) > 0.5  # top non-outlier is still strongly positive


def test_ties_share_average_rank():
    out = _percentile_rank_to_signed({"a": 1.0, "b": 1.0, "c": 1.0, "d": 5.0})
    # a,b,c tie at the bottom 3 positions (0,1,2) → avg pos 1.0 → 2*(1/3)-1
    assert out["a"] == out["b"] == out["c"]
    expected = 2.0 * (1.0 / 3.0) - 1.0
    assert abs(out["a"] - expected) < 1e-12
    assert out["d"] == 1.0  # the lone top value


def test_constant_universe_all_zeros():
    # A dead source (every ticker identical — e.g. the broken insider artifact)
    # maps to all-zeros under BOTH normalizers, so percentile-rank does NOT
    # revive a constant source. (Documents that insider is a separate bug.)
    assert _percentile_rank_to_signed({"a": 3.0, "b": 3.0, "c": 3.0}) == {
        "a": 0.0,
        "b": 0.0,
        "c": 0.0,
    }
    assert _min_max_to_signed({"a": 3.0, "b": 3.0, "c": 3.0}) == {"a": 0.0, "b": 0.0, "c": 0.0}


def test_single_and_empty():
    assert _percentile_rank_to_signed({"only": 4.0}) == {"only": 0.0}
    assert _percentile_rank_to_signed({}) == {}


def test_nonfinite_scores_are_dropped_not_misranked():
    # A NaN sorts unpredictably (all NaN comparisons are False) and would corrupt
    # every other ticker's rank in a key-order-dependent way; an inf is a producer
    # bug. Both are DROPPED (the ticker gets no reading → treated as missing), the
    # finite names rank cleanly, and nothing non-finite reaches the composite —
    # unlike min-max, which would propagate NaN to a NaN magnitude.
    raw = {"a": 1.0, "b": 2.0, "bad_nan": float("nan"), "c": 3.0, "bad_inf": float("inf")}
    out = _percentile_rank_to_signed(raw)
    assert set(out) == {"a", "b", "c"}  # the two non-finite tickers are gone
    assert out["a"] == -1.0 and out["c"] == 1.0 and out["b"] == 0.0
    assert all(math.isfinite(v) for v in out.values())


def test_all_nonfinite_returns_empty():
    assert _percentile_rank_to_signed({"x": float("nan"), "y": float("-inf")}) == {}


# ── FileBackedSource default wiring ──────────────────────────────────


class _Probe(FileBackedSource):
    name = "probe"
    halflife_days = 7.0


def test_default_normalize_is_percentile_rank():
    raw = {f"t{i}": float(i) for i in range(9)}
    raw["outlier"] = 1000.0
    probe = _Probe("/nonexistent.json")  # path unused — we call _normalize directly
    assert probe._normalize(raw) == _percentile_rank_to_signed(raw)
    # and it is NOT the (outlier-fragile) min-max result
    assert probe._normalize(raw) != _min_max_to_signed(raw)
