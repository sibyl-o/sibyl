"""tests/unit/scripts/test_weekly_synthesis_failed_gather.py — Phase 3 wiring.

The gatherer must be as fail-soft as the anti-list gatherer it mirrors: the
weekly synthesis has run without failure evidence since it existed, so an
unreachable archive must leave it working exactly as before.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "weekly_lessons_synthesis.py"


def _load_module():
    """Load the script by path — `scripts/` is not an importable package."""
    spec = importlib.util.spec_from_file_location("weekly_lessons_synthesis", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["weekly_lessons_synthesis"] = mod
    spec.loader.exec_module(mod)
    return mod


w = _load_module()


def test_gather_is_fail_soft_when_the_db_raises(monkeypatch):
    def boom():
        raise RuntimeError("no db")

    monkeypatch.setattr(w, "_verdict_db", boom)
    out, stats = w._gather_failed_verdicts()
    assert out == []
    assert stats["rows"] == 0


def test_gather_is_fail_soft_when_there_is_no_db(monkeypatch):
    monkeypatch.setattr(w, "_verdict_db", lambda: None)
    out, stats = w._gather_failed_verdicts()
    assert out == []
    assert stats == {"rows": 0, "no_regime": 0, "distinct_subjects": 0}


def test_gather_returns_what_the_reader_found(monkeypatch):
    class _Db:
        def fetch_all_dicts(self, query, params=None):
            return [
                {
                    "subject_fingerprint": "f" * 64,
                    "subject_id": "cand_a",
                    "domain": "equities",
                    "outcome": "FAIL",
                    "reason_code": "dsr_below_floor",
                    "stage": "auto_promote",
                    "regime_label": None,
                    "n_seen": 1,
                    "last_decided_at": "2026-08-01",
                }
            ]

    monkeypatch.setattr(w, "_verdict_db", lambda: _Db())
    out, stats = w._gather_failed_verdicts()
    assert len(out) == 1
    assert out[0].subject_id == "cand_a"
    assert stats["no_regime"] == 1


def test_provenance_records_what_was_shown_without_over_claiming():
    """PANEL-FOUND: the old field name and origin claim were both false.

    The values are subject fingerprints, not verdict row ids, and they are what
    was PUT IN FRONT of the panel — not what demonstrably influenced a proposal.
    """
    detail = w._provenance({"hypotheses": []}, ["abc", "def"])
    assert detail["context_subject_fingerprints"] == ["abc", "def"]
    assert "proposal_origin" not in detail, "origin was never measured"
    assert "source_verdict_ids" not in detail, "these are fingerprints, not ids"


def test_provenance_is_absent_when_the_archive_contributed_nothing():
    """The stamp must always mean something, so it is not applied vacuously."""
    detail = w._provenance({"hypotheses": []}, [])
    assert "context_subject_fingerprints" not in detail


def test_provenance_does_not_mutate_its_input():
    original = {"hypotheses": []}
    w._provenance(original, ["abc"])
    assert "proposal_origin" not in original


def test_provenance_is_actually_called_by_the_lesson_writer():
    """PANEL-FOUND: a provenance helper with no call site is decorative.

    `_provenance` shipped defined-but-unwired — the §6.1.1 mitigation would have
    been documentation rather than behaviour.
    """
    import inspect

    src = inspect.getsource(w._write_synthesis_lesson)
    assert "_provenance(" in src, "_write_synthesis_lesson does not call _provenance"


def test_the_lesson_writer_accepts_source_verdict_ids():
    import inspect

    sig = inspect.signature(w._write_synthesis_lesson)
    assert "context_fingerprints" in sig.parameters
    assert sig.parameters["context_fingerprints"].default is None


def test_provenance_is_sliced_to_what_the_block_actually_renders():
    """The reader fetches up to 40; the block renders 25. Recording the full
    fetch would claim as context rows the panel never saw."""
    import inspect

    src = inspect.getsource(w.main)
    assert "[:MAX_FAILED_BLOCK_ROWS]" in src


def test_failed_is_bound_on_every_path():
    """The legacy --panel 0 path never gathers failures but still writes a lesson."""
    import inspect

    src = inspect.getsource(w.main)
    branch = src.index("if args.inject_synthesis_json")
    assert "failed: list[Any] = []" in src[:branch], "`failed` is not bound before the branch"


@pytest.mark.parametrize("param", ["failed", "failed_stats"])
def test_run_panel_accepts_the_new_params_with_defaults(param):
    """Defaulted, so every existing caller and test is unchanged."""
    import inspect

    sig = inspect.signature(w._run_panel)
    assert param in sig.parameters
    assert sig.parameters[param].default is None
