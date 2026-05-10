"""Tests for OCaml-DX-derived Festina scoring CLIs.

Three commands (vol_term/vrp/stress_headroom). Coverage focuses on:
  * stub determinism + per-source scale ranges
  * artifact shape matches FileBackedSource contract
  * --live mode returns empty when OCaml IPC files are absent
  * empty-universe and missing-universe-file error paths
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from sibyl.cli import app as root_app
from sibyl.cli.score_ocaml_festina_cli import (
    _SOURCES,
    _STUB_SCALES,
    _stub_scores,
)


def _universe(tmp_path: Path, tickers: list[str]) -> Path:
    path = tmp_path / "universe.txt"
    path.write_text("\n".join(tickers))
    return path


class TestStubScores:
    @pytest.mark.parametrize("source", _SOURCES)
    def test_stub_deterministic(self, source):
        a = _stub_scores(source, ["AAPL", "MSFT", "XOM"])
        b = _stub_scores(source, ["AAPL", "MSFT", "XOM"])
        assert a == b

    @pytest.mark.parametrize("source", ["vol_term", "vrp"])
    def test_signed_scales_centered_around_zero(self, source):
        scores = _stub_scores(source, [f"T{i:03d}" for i in range(200)])
        scale = _STUB_SCALES[source]
        # All values within bounds [-scale, +scale].
        for s in scores.values():
            assert -scale <= s <= scale

    def test_stress_headroom_bounded_zero_one(self):
        scores = _stub_scores("stress_headroom", [f"T{i:03d}" for i in range(200)])
        for s in scores.values():
            assert 0.0 <= s <= 1.0

    def test_stub_distinct_across_sources(self):
        # Highly unlikely to collide for the same ticker across sources.
        a = _stub_scores("vol_term", ["AAPL"])["AAPL"]
        b = _stub_scores("vrp", ["AAPL"])["AAPL"]
        c = _stub_scores("stress_headroom", ["AAPL"])["AAPL"]
        assert len({a, b, c}) >= 2  # at least two of three differ


class TestArtifactShape:
    @pytest.mark.parametrize(
        "cmd_name, source",
        [
            ("score-ocaml-vol-term", "vol_term"),
            ("score-ocaml-vrp", "vrp"),
            ("score-ocaml-stress-headroom", "stress_headroom"),
        ],
    )
    def test_stub_artifact_shape(self, tmp_path, cmd_name, source):
        runner = CliRunner()
        universe = _universe(tmp_path, ["AAPL", "MSFT", "XOM"])
        out = tmp_path / f"{source}.json"

        result = runner.invoke(
            root_app, [cmd_name, "--universe", str(universe), "--out", str(out), "--stub"]
        )
        assert result.exit_code == 0, result.output

        payload = json.loads(out.read_text())
        assert set(payload) == {"as_of", "source", "scores"}
        assert payload["source"] == source
        assert payload["as_of"].endswith("+00:00") or "Z" in payload["as_of"]
        assert set(payload["scores"]) == {"AAPL", "MSFT", "XOM"}


class TestLiveModeMissingIPC:
    """When OCaml IPC files don't exist, --live emits empty artifact."""

    def test_live_with_missing_ipc_writes_empty(self, tmp_path):
        runner = CliRunner()
        universe = _universe(tmp_path, ["AAPL"])
        out = tmp_path / "vol_term.json"
        # No /tmp/sibyl-dx files set up — _live_scores returns {}.

        result = runner.invoke(
            root_app,
            ["score-ocaml-vol-term", "--universe", str(universe), "--out", str(out), "--live"],
        )
        assert result.exit_code == 0
        payload = json.loads(out.read_text())
        assert payload["source"] == "vol_term"
        assert payload["scores"] == {}


class TestErrorPaths:
    def test_missing_universe_file_exits_2(self, tmp_path):
        runner = CliRunner()
        result = runner.invoke(
            root_app,
            [
                "score-ocaml-vol-term",
                "--universe",
                str(tmp_path / "missing.txt"),
                "--out",
                str(tmp_path / "out.json"),
                "--stub",
            ],
        )
        assert result.exit_code == 2

    def test_empty_universe_file_exits_2(self, tmp_path):
        runner = CliRunner()
        universe = tmp_path / "empty.txt"
        universe.write_text("# only comments\n\n")
        result = runner.invoke(
            root_app,
            [
                "score-ocaml-vrp",
                "--universe",
                str(universe),
                "--out",
                str(tmp_path / "out.json"),
                "--stub",
            ],
        )
        assert result.exit_code == 2
