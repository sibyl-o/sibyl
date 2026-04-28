"""Tests for the festina-review dispatcher (post-run Claude digest).

Pure logic + dispatch orchestration only. The Claude shell-out and
Telegram fan-out are stubbed via monkeypatch — we verify the manifest
shape, dedup, prompt content, and worker / inline plumbing.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "festina_review_dispatch",
    Path(__file__).resolve().parents[3] / "scripts" / "festina_review_dispatch.py",
)
assert _SPEC is not None and _SPEC.loader is not None
_mod = importlib.util.module_from_spec(_SPEC)
sys.modules["festina_review_dispatch"] = _mod
_SPEC.loader.exec_module(_mod)


# ─── Pure helpers ───────────────────────────────────────────────────────


class TestComputeDiff:
    def test_empty_inputs(self) -> None:
        movers, arrivals, departures = _mod.compute_diff({}, {})
        assert movers == [] and arrivals == [] and departures == []

    def test_movers_sorted_by_abs_delta(self) -> None:
        cur = {
            "AAPL": {"composite": 0.20},
            "MSFT": {"composite": 0.10},
            "TSLA": {"composite": -0.30},
        }
        prev = {
            "AAPL": {"composite": 0.18},  # +0.02
            "MSFT": {"composite": 0.05},  # +0.05
            "TSLA": {"composite": 0.10},  # -0.40
        }
        movers, _, _ = _mod.compute_diff(cur, prev, top_n=3)
        # TSLA had the biggest absolute swing; should be first.
        assert movers[0]["ticker"] == "TSLA"
        assert movers[0]["delta"] == pytest.approx(-0.40)
        # The other two follow in abs(delta) order.
        assert {m["ticker"] for m in movers[1:]} == {"AAPL", "MSFT"}

    def test_top_n_truncates(self) -> None:
        cur = {f"T{i}": {"composite": float(i)} for i in range(20)}
        prev = {f"T{i}": {"composite": 0.0} for i in range(20)}
        movers, _, _ = _mod.compute_diff(cur, prev, top_n=5)
        assert len(movers) == 5

    def test_arrivals_and_departures(self) -> None:
        cur = {"A": {"composite": 1.0}, "B": {"composite": 1.0}}
        prev = {"B": {"composite": 0.5}, "C": {"composite": 0.5}}
        movers, arrivals, departures = _mod.compute_diff(cur, prev)
        # A is new this run; C was in prior but not current.
        assert arrivals == ["A"]
        assert departures == ["C"]
        # B is the only overlap.
        assert {m["ticker"] for m in movers} == {"B"}

    def test_ignores_non_dict_score_rows(self) -> None:
        cur = {"A": {"composite": 1.0}, "B": "garbage"}
        prev = {"A": {"composite": 0.0}, "B": {"composite": 0.5}}
        # _scores_dict drops the "garbage" row.
        movers, arrivals, departures = _mod.compute_diff(
            _mod._scores_dict(cur), _mod._scores_dict(prev)
        )
        assert {m["ticker"] for m in movers} == {"A"}
        # B is missing from current (because non-dict), so it shows as a departure.
        assert departures == ["B"]


class TestScoresDict:
    def test_passthrough_dict(self) -> None:
        assert _mod._scores_dict({"A": {"x": 1}}) == {"A": {"x": 1}}

    def test_json_string(self) -> None:
        s = json.dumps({"A": {"composite": 0.5}})
        assert _mod._scores_dict(s) == {"A": {"composite": 0.5}}

    def test_garbage_returns_empty(self) -> None:
        assert _mod._scores_dict("not json") == {}
        assert _mod._scores_dict(None) == {}
        assert _mod._scores_dict(42) == {}


class TestTruncateLessonsBlock:
    def test_short_passthrough(self) -> None:
        assert _mod.truncate_lessons_block("hello", max_bytes=100) == "hello"

    def test_long_keeps_tail(self) -> None:
        text = "older\n" + ("recent line\n" * 1000)
        out = _mod.truncate_lessons_block(text, max_bytes=200)
        assert "older lessons truncated" in out
        # Tail of recent content survives.
        assert "recent line" in out


class TestBuildPrompt:
    def test_includes_run_metadata(self) -> None:
        p = _mod.build_prompt(
            run_id=42,
            run_at="2026-04-28T13:03:29+00:00",
            prev_run_id=41,
            prev_run_at="2026-04-21T13:03:29+00:00",
            n_tickers=307,
            n_sources=4,
            config_hash="abc",
            top_movers=[{"ticker": "TSLA", "prev": 0.5, "curr": 0.1, "delta": -0.4}],
            new_arrivals=["AAPL"],
            departures=["NFLX"],
            lessons=[
                {
                    "kind": "synthesis",
                    "source": "auto:weekly_synthesizer",
                    "created_at": "2026-04-25T00:00:00+00:00",
                    "summary": "v7 leans long mega-caps after the late-Apr drawdown",
                }
            ],
            review_path_str="data/festina/review_42.md",
        )
        # Header carries the run id + ts.
        assert "run #42" in p
        assert "2026-04-28T13:03:29+00:00" in p
        # Movers + arrivals + departures all rendered.
        assert "TSLA" in p
        assert "AAPL" in p
        assert "NFLX" in p
        # Lesson summary survives the formatter.
        assert "v7 leans long mega-caps" in p
        # Audience / structure constraints present.
        assert "3 paragraphs" in p
        assert "review_42.md" in p

    def test_no_prior_run(self) -> None:
        p = _mod.build_prompt(
            run_id=1,
            run_at="2026-04-28T13:03:29+00:00",
            prev_run_id=None,
            prev_run_at=None,
            n_tickers=10,
            n_sources=2,
            config_hash="abc",
            top_movers=[],
            new_arrivals=[],
            departures=[],
            lessons=[],
            review_path_str="data/festina/review_1.md",
        )
        assert "no prior run on file" in p
        assert "(no overlap" in p
        assert "(no lessons" in p


class TestManifestPersistence:
    def test_round_trip(self, tmp_path: Path) -> None:
        manifest = _mod.build_manifest(
            run_id=99,
            run_at="2026-04-28T13:03:29+00:00",
            config_hash="abc",
            n_tickers=50,
            n_sources=3,
            notes="weekly-systemd",
            prev_run_id=98,
            prev_run_at="2026-04-21T13:03:29+00:00",
            top_movers=[],
            new_arrivals=[],
            departures=[],
            lessons=[],
            review_dir=tmp_path / "festina",
        )
        path = _mod.write_manifest(tmp_path / "dispatch", manifest)
        assert path.is_file()
        loaded = _mod.load_manifest(path)
        assert loaded.run_id == 99
        assert loaded.schema_version == 1
        assert loaded.prompt == manifest.prompt

    def test_dedup_marker(self, tmp_path: Path) -> None:
        assert _mod.already_dispatched(tmp_path, 7) is False
        m = _mod.build_manifest(
            run_id=7,
            run_at="x",
            config_hash="",
            n_tickers=0,
            n_sources=0,
            notes="",
            prev_run_id=None,
            prev_run_at=None,
            top_movers=[],
            new_arrivals=[],
            departures=[],
            lessons=[],
            review_dir=tmp_path,
        )
        _mod.write_manifest(tmp_path, m)
        assert _mod.already_dispatched(tmp_path, 7) is True

    def test_atomic_no_temp_left(self, tmp_path: Path) -> None:
        m = _mod.build_manifest(
            run_id=1,
            run_at="x",
            config_hash="",
            n_tickers=0,
            n_sources=0,
            notes="",
            prev_run_id=None,
            prev_run_at=None,
            top_movers=[],
            new_arrivals=[],
            departures=[],
            lessons=[],
            review_dir=tmp_path,
        )
        _mod.write_manifest(tmp_path, m)
        assert list(tmp_path.glob("*.tmp")) == []


class TestTelegramSummary:
    def test_truncates_long_review(self) -> None:
        m = _mod.build_manifest(
            run_id=1,
            run_at="2026-04-28T13:03:29+00:00",
            config_hash="",
            n_tickers=10,
            n_sources=2,
            notes="",
            prev_run_id=None,
            prev_run_at=None,
            top_movers=[],
            new_arrivals=[],
            departures=[],
            lessons=[],
            review_dir=Path("/tmp"),
        )
        body = "x" * 10_000
        out = _mod.telegram_summary(m, body)
        # Guard against the 4096 hard cap: header + body must fit.
        assert len(out) <= 4096
        assert "truncated" in out
        # Header carries run id.
        assert "run #1" in out


# ─── Dispatch orchestration ─────────────────────────────────────────────


class TestDispatch:
    def test_disabled_env_short_circuits(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SIBYL_FESTINA_REVIEW_DISABLED", "1")
        result = _mod.dispatch(dispatch_dir=tmp_path)
        assert result["dispatched"] is False
        assert result["reason"] == "SIBYL_FESTINA_REVIEW_DISABLED"
        assert list(tmp_path.glob("*.json")) == []

    def test_no_run_found(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("SIBYL_FESTINA_REVIEW_DISABLED", raising=False)
        monkeypatch.setattr(_mod, "fetch_run_pair", lambda *_a, **_kw: (None, None))
        result = _mod.dispatch(dispatch_dir=tmp_path)
        assert result["dispatched"] is False
        assert result["reason"] == "no_run_found"

    def test_dedup_blocks_second_dispatch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("SIBYL_FESTINA_REVIEW_DISABLED", raising=False)
        cur = {
            "run_id": 5,
            "run_at": "2026-04-28T13:03:29+00:00",
            "config_hash": "abc",
            "n_tickers": 50,
            "n_sources": 3,
            "scores": {"AAPL": {"composite": 0.5}},
            "notes": "",
        }
        monkeypatch.setattr(_mod, "fetch_run_pair", lambda *_a, **_kw: (cur, None))
        monkeypatch.setattr(_mod, "fetch_recent_lessons", lambda **_kw: [])
        spawn_calls: list[Path] = []

        def _stub_spawn(*, manifest_file: Path, **_kw: object) -> int:
            spawn_calls.append(manifest_file)
            return 12345

        monkeypatch.setattr(_mod, "spawn_worker_detached", _stub_spawn)

        first = _mod.dispatch(dispatch_dir=tmp_path)
        assert first["dispatched"] is True
        assert first["run_id"] == 5
        assert len(spawn_calls) == 1

        second = _mod.dispatch(dispatch_dir=tmp_path)
        assert second["dispatched"] is False
        assert second["reason"] == "already_dispatched"
        assert len(spawn_calls) == 1, "second call must not spawn the worker again"

    def test_dry_run_does_not_write_manifest(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cur = {
            "run_id": 9,
            "run_at": "x",
            "config_hash": "abc",
            "n_tickers": 1,
            "n_sources": 1,
            "scores": {},
            "notes": "",
        }
        monkeypatch.setattr(_mod, "fetch_run_pair", lambda *_a, **_kw: (cur, None))
        monkeypatch.setattr(_mod, "fetch_recent_lessons", lambda **_kw: [])
        result = _mod.dispatch(dispatch_dir=tmp_path, dry_run=True)
        assert result["dispatched"] is False
        assert result["reason"] == "dry_run"
        assert list(tmp_path.glob("*.json")) == []
        assert "manifest" in result and result["manifest"]["run_id"] == 9


class TestRunWorker:
    def test_writes_review_file_and_calls_telegram(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        review_dir = tmp_path / "festina"
        review_dir.mkdir()
        m = _mod.build_manifest(
            run_id=11,
            run_at="2026-04-28T13:03:29+00:00",
            config_hash="abc",
            n_tickers=50,
            n_sources=3,
            notes="",
            prev_run_id=None,
            prev_run_at=None,
            top_movers=[],
            new_arrivals=[],
            departures=[],
            lessons=[],
            review_dir=review_dir,
        )

        # Stub _have so we don't depend on `claude` being installed.
        monkeypatch.setattr(_mod, "_have", lambda _: True)

        class _FakeProc:
            stdout = "P1: things changed.\nP2: lessons reinforce.\nP3: no override."
            stderr = ""
            returncode = 0

        def _fake_run(*_a: object, **_kw: object) -> _FakeProc:
            return _FakeProc()

        monkeypatch.setattr(_mod.subprocess, "run", _fake_run)

        sent: list[str] = []
        monkeypatch.setattr(
            _mod,
            "post_telegram",
            lambda text, **_kw: (sent.append(text), True)[1],
        )

        result = _mod.run_worker(m, review_dir=review_dir, fixer_cmd="claude")
        assert result["ok"] is True
        assert result["telegram_sent"] is True
        rp = review_dir / "review_11.md"
        assert rp.is_file()
        text = rp.read_text()
        assert "P1: things changed" in text
        # Telegram body carries the run header + first chunk of the review.
        assert sent and "run #11" in sent[0]

    def test_missing_fixer_returns_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        m = _mod.build_manifest(
            run_id=1,
            run_at="x",
            config_hash="",
            n_tickers=0,
            n_sources=0,
            notes="",
            prev_run_id=None,
            prev_run_at=None,
            top_movers=[],
            new_arrivals=[],
            departures=[],
            lessons=[],
            review_dir=tmp_path,
        )
        monkeypatch.setattr(_mod, "_have", lambda _: False)
        result = _mod.run_worker(m, review_dir=tmp_path, fixer_cmd="nonexistent")
        assert result["ok"] is False
        assert result["reason"] == "fixer_unavailable"
