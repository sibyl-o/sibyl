"""Tests for the OCaml Festina scoring CLI's live-artifact visibility hardening.

Locks the Item-5 behaviour: a missing live artifact returns empty (the impl then
exits non-zero so the systemd unit fails visibly), and a present-but-stale
artifact emits a loud warning while still returning its (downstream-decayed)
scores.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from sibyl.cli.score_ocaml_festina_cli import _live_scores


def _write(tmp, source: str, as_of: datetime, scores: dict) -> None:
    (tmp / f"{source}.json").write_text(
        json.dumps({"as_of": as_of.isoformat(), "source": source, "scores": scores})
    )


def test_live_reads_fresh_artifact(tmp_path, monkeypatch):
    monkeypatch.setenv("IPC_BASE_DIR", str(tmp_path))
    _write(
        tmp_path,
        "vol_term",
        datetime.now(UTC),
        {"AAPL": {"front_minus_back_iv": 0.02}, "MSFT": {"front_minus_back_iv": -0.01}},
    )
    scores, missing = _live_scores("vol_term", ["AAPL", "MSFT", "XOM"])
    assert "AAPL" in scores and "MSFT" in scores
    assert missing == ["XOM"]


def test_live_missing_artifact_returns_empty(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("IPC_BASE_DIR", str(tmp_path))
    with caplog.at_level("WARNING"):
        scores, missing = _live_scores("vrp", ["AAPL"])
    assert scores == {}
    assert missing == ["AAPL"]
    assert any("missing" in r.message.lower() for r in caplog.records)


def test_live_stale_artifact_warns_but_returns(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("IPC_BASE_DIR", str(tmp_path))
    old = datetime.now(UTC) - timedelta(hours=48)
    _write(tmp_path, "vol_term", old, {"AAPL": {"front_minus_back_iv": 0.02}})
    with caplog.at_level("WARNING"):
        scores, _ = _live_scores("vol_term", ["AAPL"])
    assert "AAPL" in scores  # decay handles staleness downstream; still returned
    assert any("stale" in r.message.lower() for r in caplog.records)


def test_live_fresh_artifact_does_not_warn_stale(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("IPC_BASE_DIR", str(tmp_path))
    _write(tmp_path, "vol_term", datetime.now(UTC), {"AAPL": {"front_minus_back_iv": 0.02}})
    with caplog.at_level("WARNING"):
        _live_scores("vol_term", ["AAPL"])
    assert not any("stale" in r.message.lower() for r in caplog.records)
