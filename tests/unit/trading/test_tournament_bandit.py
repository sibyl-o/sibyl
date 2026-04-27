"""Tests for SSL #3 — Thompson-weighted tournament lot allocation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.trading.tournament_bandit import (
    DEFAULT_CEIL_MULT,
    DEFAULT_FLOOR_MULT,
    DEFAULT_MIN_WEIGHT,
    compute_thompson_weights,
    load_allocation_weights,
    lot_multiplier_for,
    update_allocation_weights,
    write_allocation_weights,
)


class TestComputeThompsonWeights:
    def test_empty_returns_empty(self) -> None:
        assert compute_thompson_weights([]) == {}

    def test_single_variant_gets_full_weight(self) -> None:
        w = compute_thompson_weights([{"name": "solo", "sharpe_30d": 0.5, "n_filled": 100}])
        assert w == {"solo": 1.0}

    def test_winner_outweighs_loser(self) -> None:
        ranking = [
            {"name": "winner", "sharpe_30d": 2.0, "n_filled": 200},
            {"name": "loser", "sharpe_30d": -0.5, "n_filled": 200},
        ]
        w = compute_thompson_weights(ranking, samples=4096, seed=1234)
        assert w["winner"] > w["loser"]
        # Winner should get most of the post-floor mass.
        assert w["winner"] > 0.7
        # Both still meet the 5% floor.
        assert w["loser"] >= DEFAULT_MIN_WEIGHT - 1e-9

    def test_weights_sum_to_one(self) -> None:
        ranking = [
            {"name": f"v{i}", "sharpe_30d": 0.1 * i, "n_filled": 50 + 10 * i} for i in range(5)
        ]
        w = compute_thompson_weights(ranking, samples=4096, seed=42)
        assert sum(w.values()) == pytest.approx(1.0, abs=1e-9)
        assert len(w) == 5

    def test_floor_applies_to_dead_variant(self) -> None:
        ranking = [
            {"name": "alive", "sharpe_30d": 3.0, "n_filled": 500},
            {"name": "dead", "sharpe_30d": -3.0, "n_filled": 500},
        ]
        w = compute_thompson_weights(ranking, samples=8192, seed=7, min_weight=0.10)
        # Even with overwhelming evidence, the dead variant must get
        # at least the floor — that's the whole point of Thompson w/ a floor.
        assert w["dead"] >= 0.10 - 1e-6

    def test_zero_floor_is_pure_thompson(self) -> None:
        ranking = [
            {"name": "winner", "sharpe_30d": 2.0, "n_filled": 500},
            {"name": "dead", "sharpe_30d": -2.0, "n_filled": 500},
        ]
        w = compute_thompson_weights(ranking, samples=8192, seed=7, min_weight=0.0)
        # With zero floor + huge Sharpe gap, winner should get nearly all mass.
        assert w["winner"] > 0.95

    def test_high_n_filled_is_more_confident(self) -> None:
        # Two variants with the same observed Sharpe but very different
        # n_filled — the high-n one should be sampled with tighter posterior.
        # We can verify this by setting both Sharpes equal and checking
        # the weights are still ~uniform (no row gets unfair advantage
        # from variance alone). This guards against a sign error in the
        # std formula.
        ranking = [
            {"name": "experienced", "sharpe_30d": 0.5, "n_filled": 10000},
            {"name": "newbie", "sharpe_30d": 0.5, "n_filled": 1},
        ]
        w = compute_thompson_weights(ranking, samples=8192, seed=99)
        # With identical means, weights should be roughly equal even
        # though stds differ (each is best ~50% of the time).
        assert abs(w["experienced"] - w["newbie"]) < 0.10

    def test_seed_makes_output_deterministic(self) -> None:
        ranking = [
            {"name": "a", "sharpe_30d": 0.3, "n_filled": 100},
            {"name": "b", "sharpe_30d": 0.4, "n_filled": 100},
        ]
        w1 = compute_thompson_weights(ranking, samples=2048, seed=5)
        w2 = compute_thompson_weights(ranking, samples=2048, seed=5)
        assert w1 == w2

    def test_skips_unnamed_rows(self) -> None:
        ranking = [
            {"name": "real", "sharpe_30d": 0.5, "n_filled": 50},
            {"name": "", "sharpe_30d": 1.0, "n_filled": 50},
            {"sharpe_30d": 1.0, "n_filled": 50},  # missing name
        ]
        w = compute_thompson_weights(ranking, samples=512, seed=1)
        assert list(w.keys()) == ["real"]

    def test_handles_missing_fields(self) -> None:
        # Rows missing sharpe / n_filled should default to 0 / 0 and
        # not crash.
        w = compute_thompson_weights(
            [{"name": "a"}, {"name": "b", "sharpe_30d": 0.1}],
            samples=512,
            seed=1,
        )
        assert set(w.keys()) == {"a", "b"}
        assert sum(w.values()) == pytest.approx(1.0, abs=1e-6)


class TestPersistence:
    def test_round_trip(self, tmp_path: Path) -> None:
        path = tmp_path / "alloc.json"
        write_allocation_weights({"a": 0.6, "b": 0.4}, path=path)
        loaded = load_allocation_weights(path)
        assert loaded == {"a": 0.6, "b": 0.4}

    def test_load_missing_returns_empty(self, tmp_path: Path) -> None:
        assert load_allocation_weights(tmp_path / "missing.json") == {}

    def test_load_corrupt_returns_empty(self, tmp_path: Path) -> None:
        path = tmp_path / "alloc.json"
        path.write_text("{not json")
        assert load_allocation_weights(path) == {}

    def test_load_wrong_shape_returns_empty(self, tmp_path: Path) -> None:
        path = tmp_path / "alloc.json"
        path.write_text(json.dumps({"weights": "not a dict"}))
        assert load_allocation_weights(path) == {}

    def test_atomic_write_no_temp_left(self, tmp_path: Path) -> None:
        path = tmp_path / "alloc.json"
        write_allocation_weights({"a": 1.0}, path=path)
        leftovers = list(path.parent.glob("*.tmp"))
        assert leftovers == []

    def test_payload_includes_metadata(self, tmp_path: Path) -> None:
        path = tmp_path / "alloc.json"
        write_allocation_weights(
            {"a": 0.5, "b": 0.5},
            path=path,
            samples=2048,
            min_weight=0.1,
            ts="2026-04-26T22:00:00Z",
        )
        data = json.loads(path.read_text())
        assert data["ts"] == "2026-04-26T22:00:00Z"
        assert data["n_variants"] == 2
        assert data["samples"] == 2048
        assert data["min_weight"] == 0.1
        assert data["weights"] == {"a": 0.5, "b": 0.5}


class TestUpdateAllocationWeights:
    def test_writes_full_payload(self, tmp_path: Path) -> None:
        path = tmp_path / "alloc.json"
        ranking = [
            {"name": "a", "sharpe_30d": 0.5, "n_filled": 100},
            {"name": "b", "sharpe_30d": 0.2, "n_filled": 100},
        ]
        result = update_allocation_weights(
            ranking, path=path, samples=1024, seed=1, ts="2026-04-26T22:00:00Z"
        )
        assert result["n_variants"] == 2
        assert path.is_file()
        data = json.loads(path.read_text())
        assert data["weights"] == result["weights"]

    def test_empty_ranking_skips_write(self, tmp_path: Path) -> None:
        path = tmp_path / "alloc.json"
        result = update_allocation_weights([], path=path)
        assert result["weights"] == {}
        assert not path.exists()

    def test_write_failure_does_not_raise(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _boom(*_a: object, **_kw: object) -> None:
            raise OSError("disk full")

        monkeypatch.setattr("sibyl.trading.tournament_bandit.write_allocation_weights", _boom)
        # Must not raise; just log.
        result = update_allocation_weights(
            [{"name": "a", "sharpe_30d": 0.0, "n_filled": 1}],
            path=tmp_path / "x.json",
        )
        assert "weights" in result


class TestLotMultiplier:
    def test_uniform_allocation_gives_one(self, tmp_path: Path) -> None:
        path = tmp_path / "alloc.json"
        write_allocation_weights({"a": 0.5, "b": 0.5}, path=path)
        # 0.5 * 2 = 1.0 — uniform.
        assert lot_multiplier_for("a", path=path) == pytest.approx(1.0)
        assert lot_multiplier_for("b", path=path) == pytest.approx(1.0)

    def test_winner_gets_more_lots(self, tmp_path: Path) -> None:
        path = tmp_path / "alloc.json"
        write_allocation_weights({"hot": 0.6, "cold": 0.4}, path=path)
        assert lot_multiplier_for("hot", path=path) == pytest.approx(1.2)
        assert lot_multiplier_for("cold", path=path) == pytest.approx(0.8)

    def test_caps_to_ceil(self, tmp_path: Path) -> None:
        path = tmp_path / "alloc.json"
        # 0.95 × 2 = 1.9 — under ceil. Try with extreme weights.
        write_allocation_weights({"hot": 0.99, "dead": 0.01}, path=path)
        # 0.99 × 2 = 1.98 → under DEFAULT_CEIL_MULT=2.5, no cap hit.
        # Test with larger n.
        weights = {f"v{i}": 0.01 for i in range(9)}
        weights["star"] = 1.0 - sum(weights.values())
        write_allocation_weights(weights, path=path)
        # star × 10 = ~9.1 — should clamp to ceil.
        assert lot_multiplier_for("star", path=path) == DEFAULT_CEIL_MULT

    def test_floor_clamps_dead_variant(self, tmp_path: Path) -> None:
        path = tmp_path / "alloc.json"
        weights = {f"v{i}": 0.01 for i in range(9)}
        weights["star"] = 1.0 - sum(weights.values())
        write_allocation_weights(weights, path=path)
        # 0.01 × 10 = 0.1, under DEFAULT_FLOOR_MULT=0.25 → clamped.
        assert lot_multiplier_for("v0", path=path) == DEFAULT_FLOOR_MULT

    def test_unknown_variant_falls_back_to_one(self, tmp_path: Path) -> None:
        path = tmp_path / "alloc.json"
        write_allocation_weights({"a": 1.0}, path=path)
        assert lot_multiplier_for("not-a-variant", path=path) == 1.0

    def test_missing_file_falls_back_to_one(self, tmp_path: Path) -> None:
        # Critical safety: an absent allocation file MUST NOT zero out
        # a trader. This is the degraded-mode contract.
        assert lot_multiplier_for("anything", path=tmp_path / "nope.json") == 1.0
