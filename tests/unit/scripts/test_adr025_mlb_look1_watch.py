"""Unit tests for scripts/adr025_mlb_look1_watch.py — the summarize() mapping
from the check's JSON artifact to (journal line, exit code).

Contract (service unit + runbook §1): exit 0 while ACCUMULATING and on PASS;
exit 2 on FAIL (unit red = operator executes the pre-declared revoke); exit 1
on a malformed/missing artifact.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "adr025_mlb_look1_watch.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("adr025_mlb_look1_watch", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _payload(verdict, n_used=4, delta=0.1598):
    return {
        "verdict": verdict,
        "n_used": n_used,
        "n_target": 100,
        "delta": delta,
        "brier_model": 0.347,
        "brier_market": 0.187,
    }


class TestSummarize:
    def test_insufficient_n_is_accumulating_exit_zero(self):
        mod = _load_module()
        line, rc = mod.summarize(_payload("INSUFFICIENT_N"), child_rc=0)
        assert rc == 0
        assert "status=ACCUMULATING" in line and "verdict=INSUFFICIENT_N" in line
        assert "n=4/100" in line and "delta=+0.1598" in line

    def test_pass_is_verdict_exit_zero_with_note(self):
        mod = _load_module()
        line, rc = mod.summarize(_payload("PASS", n_used=100, delta=-0.002), child_rc=0)
        assert rc == 0
        assert "status=VERDICT" in line and "verdict=PASS" in line
        assert "gate satisfied" in line

    def test_fail_is_verdict_exit_two_with_action(self):
        mod = _load_module()
        line, rc = mod.summarize(_payload("FAIL", n_used=100, delta=0.05), child_rc=2)
        assert rc == 2
        assert "status=VERDICT" in line and "verdict=FAIL" in line
        assert "ACTION REQUIRED" in line and "revoke mlb_20260712" in line

    def test_none_delta_renders_na(self):
        mod = _load_module()
        line, rc = mod.summarize(_payload("INSUFFICIENT_N", n_used=0, delta=None), child_rc=0)
        assert rc == 0 and "delta=n/a" in line

    def test_malformed_artifact_is_error_exit_one(self):
        mod = _load_module()
        line, rc = mod.summarize({}, child_rc=1)
        assert rc == 1 and "status=ERROR" in line

    def test_child_fail_rc_survives_corrupt_artifact(self):
        # a rendered FAIL (child exit 2) must page even if the artifact is
        # missing/corrupt — the exit-2 contract outranks the parse failure
        mod = _load_module()
        line, rc = mod.summarize({}, child_rc=2)
        assert rc == 2 and "status=ERROR" in line and "run by hand" in line


class TestMainStaleArtifact:
    def test_stale_artifact_is_unlinked_when_child_writes_nothing(self, tmp_path, monkeypatch):
        # yesterday's PASS must never be re-reported by a run whose child died
        # before writing — main() unlinks the artifact pre-run, so a dead child
        # yields status=ERROR exit 1, not a stale verdict
        import json
        import sys

        mod = _load_module()
        out = tmp_path / "look1.json"
        out.write_text(json.dumps({"verdict": "PASS", "n_used": 100, "n_target": 100}))

        def _dead_child(cmd, cwd=None, check=False):
            class R:
                returncode = 1

            return R()

        monkeypatch.setattr(mod.subprocess, "run", _dead_child)
        monkeypatch.setattr(sys, "argv", ["adr025_mlb_look1_watch.py", "--out", str(out)])
        rc = mod.main()
        assert rc == 1
        assert not out.exists()
