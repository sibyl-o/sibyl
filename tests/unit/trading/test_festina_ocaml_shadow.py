"""Unit tests for Festina OCaml weight-soak helpers (O1).

Covers ``sibyl.trading.festina.ocaml_shadow``:

* ``shadow_weights_from`` — total stays at 1.0; override sources land at
  the override value; survivors scale proportionally; invalid inputs
  fail loudly.
* ``compute_verdict_deltas`` — runs the composite twice; correctly emits
  deltas (changed + unchanged); handles ticker-asymmetric coverage; the
  ``ocaml_raw_magnitudes`` payload reflects what each composite consumed.
* ``append_deltas_jsonl`` — atomic append, parent dir auto-created,
  re-runs produce valid jsonl.
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sibyl.trading.festina import (
    DEFAULT_WEIGHTS,
    FestinaConfig,
    SignalValue,
)
from sibyl.trading.festina.ocaml_shadow import (
    DEFAULT_SHADOW_OVERRIDES,
    VerdictDelta,
    append_deltas_jsonl,
    compute_verdict_deltas,
    shadow_weights_from,
)

NOW = datetime(2026, 5, 23, 12, 0, 0, tzinfo=UTC)

# Pre-promotion weight table (OCaml sources at 0.0). After the 2026-05-28
# promotion, the live DEFAULT_WEIGHTS carries OCaml at 0.05/0.05/0.10, so a
# prod-vs-shadow soak comparison against live defaults is degenerate
# (prod == shadow). These soak-MACHINERY tests pin compute_verdict_deltas's
# ability to surface a delta given a base + overrides — so they pass an
# explicit pre-promotion base_config rather than depending on live defaults.
_PRE_PROMOTION_WEIGHTS: dict[str, float] = {
    "equities_v7": 0.20,
    "accumulation": 0.20,
    "dark_pool": 0.15,
    "analyst": 0.13,
    "options_flow": 0.11,
    "fundamentals": 0.11,
    "insider": 0.10,
    "vol_term": 0.0,
    "vrp": 0.0,
    "stress_headroom": 0.0,
}


def _pre_promotion_config() -> FestinaConfig:
    return FestinaConfig(weights=dict(_PRE_PROMOTION_WEIGHTS), min_sources=1)


# ────────────────────────────────────────────────────────────── shadow_weights_from


class TestShadowWeightsFrom:
    def test_total_stays_at_one(self):
        out = shadow_weights_from(DEFAULT_WEIGHTS, DEFAULT_SHADOW_OVERRIDES)
        assert math.isclose(sum(out.values()), 1.0, abs_tol=1e-9)

    def test_override_values_land_exactly(self):
        out = shadow_weights_from(DEFAULT_WEIGHTS, DEFAULT_SHADOW_OVERRIDES)
        assert out["vol_term"] == pytest.approx(0.05)
        assert out["vrp"] == pytest.approx(0.05)
        assert out["stress_headroom"] == pytest.approx(0.10)

    def test_survivors_keep_relative_proportions(self):
        # equities_v7 and accumulation are both 0.20 in the canonical
        # table; after override they should remain equal-weight to each
        # other (rescale preserves ratios).
        out = shadow_weights_from(DEFAULT_WEIGHTS, DEFAULT_SHADOW_OVERRIDES)
        assert out["equities_v7"] == pytest.approx(out["accumulation"])

    def test_no_override_returns_copy(self):
        out = shadow_weights_from(DEFAULT_WEIGHTS, {})
        assert out == dict(DEFAULT_WEIGHTS)
        # Must be a copy — caller should never accidentally mutate
        # the canonical table by writing to the return value.
        out["equities_v7"] = 999.0
        assert DEFAULT_WEIGHTS["equities_v7"] != 999.0

    def test_unknown_override_source_raises(self):
        with pytest.raises(ValueError, match="not in base_weights"):
            shadow_weights_from(DEFAULT_WEIGHTS, {"made_up_source": 0.1})

    def test_negative_override_raises(self):
        with pytest.raises(ValueError, match="negative"):
            shadow_weights_from(DEFAULT_WEIGHTS, {"vol_term": -0.05})

    def test_overrides_summing_above_one_raises(self):
        with pytest.raises(ValueError, match="exceeds 1.0"):
            shadow_weights_from(DEFAULT_WEIGHTS, {"vol_term": 0.6, "vrp": 0.6})

    def test_base_weights_not_summing_to_one_raises(self):
        bad = {"a": 0.5, "b": 0.3}  # sums to 0.8
        with pytest.raises(ValueError, match="must sum to 1.0"):
            shadow_weights_from(bad, {"a": 0.1})

    def test_empty_base_raises(self):
        with pytest.raises(ValueError, match="must not be empty"):
            shadow_weights_from({}, {})


# ────────────────────────────────────────────────── compute_verdict_deltas


def _strong_signal(source: str, mag: float, accel: float = 0.0) -> SignalValue:
    return SignalValue(
        magnitude=mag,
        decay=1.0,
        acceleration=accel,
        source=source,
        observed_at=NOW,
    )


def _signals_for_ticker(
    ticker: str, sources: list[str], magnitude: float
) -> dict[str, dict[str, SignalValue]]:
    """All ``sources`` produce the same magnitude for ``ticker``.

    Useful for constructing inputs where the composite reduces to a
    weighted average over the same value — that lets us reason about
    expected composites analytically.
    """
    return {source: {ticker: _strong_signal(source, magnitude)} for source in sources}


class TestComputeVerdictDeltas:
    def test_zero_overrides_yields_zero_deltas(self):
        # When the shadow weights equal the production weights, every
        # delta should be 0 and no verdict should change.
        seven_sources = [
            "equities_v7",
            "accumulation",
            "dark_pool",
            "analyst",
            "options_flow",
            "fundamentals",
            "insider",
        ]
        signals = _signals_for_ticker("AAPL", seven_sources, magnitude=0.5)
        deltas = compute_verdict_deltas(signals, overrides={}, now=NOW)
        assert len(deltas) == 1
        d = deltas[0]
        assert d.composite_delta == pytest.approx(0.0)
        assert d.verdict_prod == d.verdict_shadow
        assert d.verdict_changed is False

    def test_changing_weights_changes_composite(self):
        # Pre-promotion baseline has vol_term at 0.0, so a strong
        # vol_term signal alone (with the canonical 7 sources at
        # magnitude=0) drives a non-zero shadow composite while
        # production stays flat. (Post-2026-05-28 the live defaults carry
        # OCaml weight, so we pin the pre-promotion base explicitly.)
        seven_sources = [
            "equities_v7",
            "accumulation",
            "dark_pool",
            "analyst",
            "options_flow",
            "fundamentals",
            "insider",
        ]
        signals: dict[str, dict[str, SignalValue]] = _signals_for_ticker(
            "AAPL", seven_sources, magnitude=0.0
        )
        # OCaml sources push strongly bullish.
        signals["vol_term"] = {"AAPL": _strong_signal("vol_term", +0.9)}
        signals["vrp"] = {"AAPL": _strong_signal("vrp", +0.9)}
        signals["stress_headroom"] = {"AAPL": _strong_signal("stress_headroom", +0.9)}

        deltas = compute_verdict_deltas(
            signals,
            base_config=_pre_promotion_config(),
            overrides=DEFAULT_SHADOW_OVERRIDES,
            now=NOW,
        )
        assert len(deltas) == 1
        d = deltas[0]
        # Production composite ≈ 0 (only zero-magnitude sources contribute).
        assert abs(d.composite_prod) < 1e-9
        # Shadow weights total 0.20 for OCaml sources × 0.9 magnitude ≈ 0.18.
        assert d.composite_shadow == pytest.approx(0.18, abs=1e-9)
        assert d.composite_delta == pytest.approx(0.18, abs=1e-9)

    def test_records_ocaml_raw_magnitudes(self):
        seven_sources = [
            "equities_v7",
            "accumulation",
            "dark_pool",
            "analyst",
            "options_flow",
            "fundamentals",
            "insider",
        ]
        signals = _signals_for_ticker("MSFT", seven_sources, magnitude=0.1)
        signals["vol_term"] = {"MSFT": _strong_signal("vol_term", +0.33)}
        signals["vrp"] = {"MSFT": _strong_signal("vrp", -0.22)}
        signals["stress_headroom"] = {"MSFT": _strong_signal("stress_headroom", +0.11)}

        deltas = compute_verdict_deltas(signals, overrides=DEFAULT_SHADOW_OVERRIDES, now=NOW)
        d = deltas[0]
        assert d.ocaml_raw_magnitudes == pytest.approx(
            {"vol_term": 0.33, "vrp": -0.22, "stress_headroom": 0.11}
        )

    def test_verdict_change_flag_set(self):
        # Construct an input where production scores just above the WATCH
        # threshold but the OCaml sources push enough to land HOLD.
        sources = [
            "equities_v7",
            "accumulation",
            "dark_pool",
            "analyst",
            "options_flow",
            "fundamentals",
            "insider",
        ]
        # Production magnitude ≈ -0.04 → WATCH band (between watch and hold).
        signals = _signals_for_ticker("NVDA", sources, magnitude=-0.04)
        # OCaml sources push strongly bullish to cross HOLD.
        signals["vol_term"] = {"NVDA": _strong_signal("vol_term", +1.0)}
        signals["vrp"] = {"NVDA": _strong_signal("vrp", +1.0)}
        signals["stress_headroom"] = {"NVDA": _strong_signal("stress_headroom", +1.0)}

        deltas = compute_verdict_deltas(
            signals,
            base_config=_pre_promotion_config(),
            overrides=DEFAULT_SHADOW_OVERRIDES,
            now=NOW,
        )
        d = deltas[0]
        assert d.verdict_prod == "WATCH"
        assert d.verdict_shadow == "HOLD"
        assert d.verdict_changed is True

    def test_explicit_shadow_config_wins_over_overrides(self):
        # Caller can pass a pre-built FestinaConfig; overrides should
        # then be derived for the row payload, not used to rebuild
        # the config.
        sources = ["equities_v7", "accumulation", "dark_pool"]
        signals = _signals_for_ticker("AAPL", sources, magnitude=0.5)
        base_cfg = FestinaConfig(
            weights={"equities_v7": 0.4, "accumulation": 0.4, "dark_pool": 0.2},
            min_sources=1,
        )
        shadow_cfg = FestinaConfig(
            weights={"equities_v7": 0.7, "accumulation": 0.2, "dark_pool": 0.1},
            min_sources=1,
        )
        deltas = compute_verdict_deltas(
            signals, base_config=base_cfg, shadow_config=shadow_cfg, now=NOW
        )
        d = deltas[0]
        # Composite under both configs is 0.5 × (sum of weights = 1.0) = 0.5.
        # (Same magnitude across all sources collapses any weighting to magnitude.)
        assert d.composite_prod == pytest.approx(0.5)
        assert d.composite_shadow == pytest.approx(0.5)
        # The shadow_overrides payload should reflect only the cells
        # that actually moved between base and shadow.
        assert set(d.shadow_overrides) == {"equities_v7", "accumulation", "dark_pool"}


# ────────────────────────────────────────────────────────────── append_deltas_jsonl


class TestAppendDeltasJsonl:
    def test_creates_parent_dir(self, tmp_path: Path):
        out = tmp_path / "nested" / "subdir" / "deltas.jsonl"
        delta = VerdictDelta(
            ticker="AAPL",
            as_of=NOW.isoformat(),
            composite_prod=0.1,
            composite_shadow=0.2,
            composite_delta=0.1,
            verdict_prod="WATCH",
            verdict_shadow="HOLD",
            verdict_changed=True,
            acceleration_prod=0.0,
            acceleration_shadow=0.0,
            ocaml_raw_magnitudes={"vol_term": 0.3},
            shadow_overrides={"vol_term": 0.05},
        )
        n = append_deltas_jsonl(out, [delta])
        assert n == 1
        assert out.exists()
        rows = [json.loads(line) for line in out.read_text().splitlines()]
        assert len(rows) == 1
        assert rows[0]["ticker"] == "AAPL"
        assert rows[0]["verdict_changed"] is True

    def test_empty_list_is_noop(self, tmp_path: Path):
        out = tmp_path / "deltas.jsonl"
        n = append_deltas_jsonl(out, [])
        assert n == 0
        assert not out.exists()

    def test_append_concatenates(self, tmp_path: Path):
        out = tmp_path / "deltas.jsonl"
        d = VerdictDelta(
            ticker="A",
            as_of=NOW.isoformat(),
            composite_prod=0.0,
            composite_shadow=0.0,
            composite_delta=0.0,
            verdict_prod="HOLD",
            verdict_shadow="HOLD",
            verdict_changed=False,
            acceleration_prod=0.0,
            acceleration_shadow=0.0,
        )
        append_deltas_jsonl(out, [d])
        append_deltas_jsonl(out, [d, d])
        rows = out.read_text().splitlines()
        assert len(rows) == 3
        # Every line is valid JSON.
        for row in rows:
            assert json.loads(row)["ticker"] == "A"
