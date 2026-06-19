"""Tests for the Festina content-degeneracy guard (the insider dead-constant class)."""

from __future__ import annotations

import json
import logging

from sibyl.trading.festina.source_health import score_degeneracy


class TestScoreDegeneracy:
    def test_large_universe_one_value_is_degenerate(self):
        # The insider regression: every ticker scored the same constant.
        scores = {f"T{i}": -51232920.0857 for i in range(304)}
        r = score_degeneracy(scores)
        assert r.degenerate is True
        assert r.n == 304
        assert r.n_unique == 1

    def test_large_varied_universe_is_healthy(self):
        scores = {f"T{i}": float(i) for i in range(304)}
        r = score_degeneracy(scores)
        assert r.degenerate is False
        assert r.n_unique == 304

    def test_small_universe_one_value_is_not_flagged(self):
        # A genuinely tiny universe can legitimately share a value — don't false-alarm.
        scores = {f"T{i}": 1.0 for i in range(5)}
        r = score_degeneracy(scores)
        assert r.degenerate is False

    def test_all_nan_large_universe_is_degenerate(self):
        scores = {f"T{i}": float("nan") for i in range(60)}
        r = score_degeneracy(scores)
        assert r.degenerate is True
        assert r.n_finite == 0
        assert r.n_unique == 0

    def test_mixed_finite_and_nonfinite_counts_only_finite_uniques(self):
        scores: dict[str, float] = {f"N{i}": float("nan") for i in range(40)}
        scores.update({f"V{i}": float(i) for i in range(60)})  # 60 distinct finite
        r = score_degeneracy(scores)
        assert r.degenerate is False
        assert r.n == 100
        assert r.n_finite == 60
        assert r.n_unique == 60

    def test_min_universe_boundary(self):
        # 49 identical → below default min_universe (50) → not flagged; 50 → flagged.
        assert score_degeneracy({f"T{i}": 1.0 for i in range(49)}).degenerate is False
        assert score_degeneracy({f"T{i}": 1.0 for i in range(50)}).degenerate is True

    def test_near_constant_within_rounding_is_degenerate(self):
        # Values that collapse to one value at the rounding precision.
        scores = {f"T{i}": 1.0 + i * 1e-12 for i in range(60)}
        r = score_degeneracy(scores, round_ndigits=9)
        assert r.degenerate is True


class TestWriteArtifactGuard:
    def test_degenerate_artifact_is_tagged_and_warns(self, tmp_path, caplog):
        from sibyl.cli.score_uw_cli import _write_artifact

        out = tmp_path / "insider.json"
        scores = {f"T{i}": -51232920.0857 for i in range(304)}
        with caplog.at_level(logging.WARNING, logger="sibyl.cli.score_uw_cli"):
            _write_artifact(out, "insider", scores)

        payload = json.loads(out.read_text())
        assert payload["degenerate"] is True
        assert payload["n_unique"] == 1
        assert payload["scores"] == scores  # still written (freshness preserved)
        assert any("DEGENERATE" in rec.message for rec in caplog.records)

    def test_healthy_artifact_not_flagged(self, tmp_path):
        from sibyl.cli.score_uw_cli import _write_artifact

        out = tmp_path / "options_flow.json"
        scores = {f"T{i}": float(i) for i in range(304)}
        _write_artifact(out, "options_flow", scores)

        payload = json.loads(out.read_text())
        assert payload["degenerate"] is False
        assert payload["n_unique"] == 304
