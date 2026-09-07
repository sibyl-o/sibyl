"""Tests for scripts/sync_stats.py — the CLAUDE.md + README.md stat sync/gate.

The load-bearing test is ``test_rules_match_live_docs``: it asserts every
stat-rule still matches the REAL docs. The prior version of this script went
silently dormant for weeks because its regexes targeted an old CLAUDE.md
format that no longer existed — ``--check`` then found "no drift" against a
doc it could no longer parse. This test turns that exact failure (a doc
reformat that orphans a rule) into a red unit test, not a silent no-op.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "sync_stats.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("sync_stats", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sync_stats = _load_module()


# Deterministic stats for rewrite assertions (distinct, non-overlapping values).
_FAKE_STATS = {
    "python_src_files": 999,
    "src_loc": 111_000,
    "src_loc_k": 111,
    "ocaml_lib": 1,
    "ocaml_test": 2,
    "ocaml_files": 3,
    "systemd_system_units": 10,
    "systemd_user_units": 20,
    "systemd_total": 30,
    "alembic_migrations": 7,
    "r_files": 44,
}


# ── compute_stats ───────────────────────────────────────────────────


def test_compute_stats_invariants():
    s = sync_stats.compute_stats()
    assert all(isinstance(v, int) for v in s.values())
    assert s["ocaml_files"] == s["ocaml_lib"] + s["ocaml_test"]
    assert s["systemd_total"] == s["systemd_system_units"] + s["systemd_user_units"]
    # The repo is non-trivial — guard against a silently-broken counter.
    assert s["python_src_files"] > 500
    assert s["systemd_total"] > 100
    assert s["alembic_migrations"] > 0
    assert s["src_loc_k"] == round(s["src_loc"] / 1000)
    # r_strategies/ alone (26 strategies + _common.R) plus domain bayesian/
    # ingestion R scripts — regression guard for the "computed, not
    # pass-through" fix (2026-07-22): a stale hardcoded/dormant counter
    # would silently read 0 or freeze at a stale value.
    assert s["r_files"] > 40


# ── rewrite_doc string surgery ──────────────────────────────────────


def test_rewrite_claude_md_corrects_numbers():
    doc = (
        "| `deploy/` | 423 systemd units (228 system + 195 user), post-receive hook. |\n"
        "- ~1123 Python src + 43 R + 7 SQL + 6 Stan + 235 OCaml + 423 deploy units, "
        "~374K LOC src, 46 alembic migrations (incl. 039 foo)\n"
    )
    updated, missing = sync_stats.rewrite_doc("CLAUDE.md", doc, _FAKE_STATS)
    assert missing == []
    assert "30 systemd units (10 system + 20 user)" in updated
    assert (
        "~999 Python src + 44 R + 7 SQL + 6 Stan + 3 OCaml + 30 deploy units, "
        "~111K LOC src, 7 alembic migrations" in updated
    )
    # R is COMPUTED (r_files); SQL/Stan are preserved verbatim (not tracked).
    assert "44 R + 7 SQL + 6 Stan" in updated


def test_rewrite_readme_corrects_numbers():
    doc = (
        "423 systemd units (228 system-scope + 195 user-scope) manage ingestion.\n"
        "| Python source | ~1123 files, ~374K LOC |\n"
        "| R scripts | 50 files |\n"
        "| OCaml source | 235 files (124 lib + 111 test, ~24K + ~25K LOC) |\n"
        "| Alembic migrations | 46 |\n"
        "| Systemd units | 423 (228 system-scope + 195 user-scope after GA) |\n"
    )
    updated, missing = sync_stats.rewrite_doc("README.md", doc, _FAKE_STATS)
    assert missing == []
    assert "30 systemd units (10 system-scope + 20 user-scope) manage" in updated
    assert "| Python source | ~999 files, ~111K LOC |" in updated
    assert "| R scripts | 44 files |" in updated
    assert "| OCaml source | 3 files (1 lib + 2 test, ~24K + ~25K LOC) |" in updated
    assert "| Alembic migrations | 7 |" in updated
    assert "| Systemd units | 30 (10 system-scope + 20 user-scope after GA) |" in updated


def test_rewrite_is_idempotent():
    doc = (
        "| `deploy/` | 1 systemd units (1 system + 0 user), x. |\n"
        "- ~1 Python src + 43 R + 7 SQL + 6 Stan + 1 OCaml + 1 deploy units, "
        "~1K LOC src, 1 alembic migrations (incl. 039 foo)\n"
    )
    once, _ = sync_stats.rewrite_doc("CLAUDE.md", doc, _FAKE_STATS)
    twice, _ = sync_stats.rewrite_doc("CLAUDE.md", once, _FAKE_STATS)
    assert once == twice


def test_rewrite_claude_md_preserves_r_count_parenthetical():
    # A doc reformat can add a descriptive parenthetical after the R count
    # (e.g. "84 R (r_strategies/, 37 discoverable + ...)"). The rule must still
    # match AND must not silently drop that detail on rewrite.
    doc = (
        "| `deploy/` | 423 systemd units (228 system + 195 user), post-receive hook. |\n"
        "- ~1123 Python src + 43 R (r_strategies/, 40 discoverable + 3 retired) "
        "+ 7 SQL + 6 Stan + 235 OCaml + 423 deploy units, "
        "~374K LOC src, 46 alembic migrations (incl. 039 foo)\n"
    )
    updated, missing = sync_stats.rewrite_doc("CLAUDE.md", doc, _FAKE_STATS)
    assert missing == []
    assert "44 R (r_strategies/, 40 discoverable + 3 retired)" in updated
    assert "~999 Python src" in updated and "7 SQL + 6 Stan + 3 OCaml" in updated


def test_rewrite_readme_preserves_r_count_parenthetical():
    doc = "| R scripts | 50 files (47 discoverable + 3 retired) |\n"
    updated, missing = sync_stats.rewrite_doc("README.md", doc, _FAKE_STATS)
    assert r"\| R scripts \| \d+ files( \([^)]*\))? \|" not in missing
    assert "| R scripts | 44 files (47 discoverable + 3 retired) |" in updated


def test_rewrite_leaves_unrelated_text_alone():
    doc = "Some paragraph mentioning 999 things and 42 other stuff.\n"
    updated, missing = sync_stats.rewrite_doc("CLAUDE.md", doc, _FAKE_STATS)
    assert updated == doc  # no rule matched → no change
    assert len(missing) == len(sync_stats._rules_for("CLAUDE.md"))


def test_missing_anchor_is_reported():
    updated, missing = sync_stats.rewrite_doc("CLAUDE.md", "no stats here\n", _FAKE_STATS)
    assert updated == "no stats here\n"
    assert len(missing) == len(sync_stats._rules_for("CLAUDE.md"))


# ── the live-doc regression guard ───────────────────────────────────


@pytest.mark.parametrize("rel", sync_stats.TARGETS)
def test_rules_match_live_docs(rel):
    """Every stat rule must still match the live doc (catches format drift)."""
    text = (sync_stats.REPO_ROOT / rel).read_text()
    _updated, missing = sync_stats.rewrite_doc(rel, text, sync_stats.compute_stats())
    assert missing == [], (
        f"{rel}: {len(missing)} stat anchor(s) no longer match the doc format. "
        f"A reformat orphaned a rule in scripts/sync_stats.py — update the regex(es):\n"
        + "\n".join(missing)
    )


# ── CLI ─────────────────────────────────────────────────────────────


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(_SCRIPT), *args],
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_json_mode_emits_parseable_dict():
    proc = _run("--json")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["python_src_files"] > 500
    assert payload["systemd_total"] == (
        payload["systemd_system_units"] + payload["systemd_user_units"]
    )


def test_help_works():
    proc = _run("--help")
    assert proc.returncode == 0
    assert "Stats" in proc.stdout


def test_mutually_exclusive_modes():
    proc = _run("--check", "--apply")
    assert proc.returncode == 2  # argparse usage error
    assert "not allowed" in proc.stderr or "mutually exclusive" in proc.stderr


class TestVendoredAndScratchTreesAreNotCounted:
    """A stat generator must count the REPO, not copies of it living inside it.

    Measured 2026-09-07: `just stats` proposed rewriting the R count from 85 to
    **1360** across CLAUDE.md and README.md. The extra ~1,275 files were
    `.claude/worktrees/wf_*/r_strategies/` — leftover workflow worktrees, each a
    full checkout, 9.7 GB in total. `count_r_files` skipped `.venv/renv/.git`
    but not `.claude`, so the generator walked straight into them.

    That is worse than a wrong number in a report: `/sync` instructs the
    operator to run `stats-fix`, so the drift check would have WRITTEN 1360 into
    both documents as though it were measured truth. A generated line is trusted
    precisely because nobody re-derives it by hand.

    The guard is a directory-name skip rather than a path pattern because the
    same class of tree appears under several names (`.claude/worktrees`,
    `.git/worktrees`) and a nested checkout is always a copy, never source.
    """

    def _make(self, root, rel: str, n: int) -> None:
        d = root / rel
        d.mkdir(parents=True, exist_ok=True)
        for i in range(n):
            (d / f"s{i}.R").write_text("1\n")

    def test_a_worktree_copy_under_dot_claude_is_not_counted(self, tmp_path, monkeypatch):
        self._make(tmp_path, "r_strategies", 3)
        self._make(tmp_path, ".claude/worktrees/wf_abc/r_strategies", 38)
        monkeypatch.setattr(sync_stats, "REPO_ROOT", tmp_path)
        assert sync_stats.count_r_files() == 3, (
            "a nested checkout inside .claude is a COPY of the repo, not more repo"
        )

    def test_the_real_tree_is_still_counted(self, tmp_path, monkeypatch):
        """The other direction — a skip that swallowed everything would pass
        the test above while reporting zero."""
        self._make(tmp_path, "r_strategies", 3)
        self._make(tmp_path, "src/sibyl/domains/nfl/ingestion", 2)
        monkeypatch.setattr(sync_stats, "REPO_ROOT", tmp_path)
        assert sync_stats.count_r_files() == 5

    def test_vendored_r_libraries_stay_excluded(self, tmp_path, monkeypatch):
        self._make(tmp_path, "r_strategies", 3)
        self._make(tmp_path, "renv/library/R-4.4/x86_64/pkg", 40)
        monkeypatch.setattr(sync_stats, "REPO_ROOT", tmp_path)
        assert sync_stats.count_r_files() == 3
