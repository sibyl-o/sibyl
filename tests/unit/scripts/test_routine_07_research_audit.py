"""Contract tests for routine 07 (research-audit) — worktree isolation.

THE BUG this suite guards against
---------------------------------
The routine used to run headless claude edits IN-PLACE in the gmk prod
checkout (/home/sibyl/sibyl): it `git checkout -b research-audit/*`'d the
shared checkout, applied claude's edits there, and then had its commit
blocked by the scripts/_session-guard.sh pre-commit hook ("commit ...
forbidden from the main checkout"). Under `set -e` the blocked commit
killed the script; its EXIT trap (`_restore_main_checkout`) checked main
back out CARRYING the dirty edits — stranding real code changes as
uncommitted drift on the prod checkout — and the still-claimed ticket was
re-claimed nightly (ticket 515 fired three nights running).

BONUS BUG: the header comment claimed the cron line fires "02:00 UTC
(22:00 ET)", but gmk's cron evaluates schedule fields in LOCAL time
(America/New_York), so it actually fires 02:00 ET.

THE FIX (structure asserted here — bash + jq + the PG-backed CLI can't
execute in CI):
  * all claude edit / branch / commit / PR work happens in a THROWAWAY git
    worktree under a non-tmpfs scratch root — never in the main checkout;
  * the worktree is removed on success AND in the EXIT trap on failure
    (guard Rule 0: cd out before removing);
  * a claimed ticket that can't complete is failed-with-retry from the
    EXIT trap instead of being left claimed forever;
  * the schedule comments state LOCAL time honestly; the cron field value
    itself is unchanged (retuning is a separate operator decision).
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
ROUTINES_DIR = REPO_ROOT / "deploy" / "claude-routines"
ROUTINE_07 = ROUTINES_DIR / "07-research-audit.sh"
CRONTAB = ROUTINES_DIR / "crontab.txt"


def _text() -> str:
    return ROUTINE_07.read_text()


# ── Shell-script integrity (parity with the routine-08 suite) ──────────────


def test_script_exists_and_executable() -> None:
    assert ROUTINE_07.exists(), f"missing {ROUTINE_07}"
    assert ROUTINE_07.stat().st_mode & 0o111, f"{ROUTINE_07} must be chmod +x"


def test_script_parses() -> None:
    """`bash -n` must succeed (no syntax errors)."""
    bash = shutil.which("bash")
    assert bash, "bash not on PATH"
    result = subprocess.run(
        [bash, "-n", str(ROUTINE_07)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, (
        f"{ROUTINE_07.name} failed bash -n:\nstdout: {result.stdout}\nstderr: {result.stderr}"
    )


def test_script_uses_pipefail() -> None:
    assert "set -euo pipefail" in _text(), "must `set -euo pipefail`"


def test_script_sources_lib_lessons() -> None:
    assert "_lib_lessons.sh" in _text(), "must source _lib_lessons.sh"


# ── The fix: never mutate the main checkout ────────────────────────────────


def test_no_in_place_branching_of_the_main_checkout() -> None:
    """`git checkout -b` (and `-B`) against the shared checkout was the
    stranding mechanism — all branching must go through `git worktree add`."""
    text = _text()
    assert not re.search(r"git checkout -[bB]\b", text), (
        "routine 07 must not branch the main checkout in place — "
        "use `git worktree add -B <branch> <path> <base>`"
    )
    assert not re.search(r"git (checkout|switch) .*main", text), (
        "routine 07 must never check the main checkout back out — the old "
        "_restore_main_checkout EXIT trap carried stranded claude edits onto main"
    )
    # The old trap may be MENTIONED in comments (history), but must not be
    # defined or wired.
    assert not re.search(r"_restore_main_checkout\(\)", text)
    assert not re.search(r"trap _restore_main_checkout", text)


def test_worktree_add_from_origin_main() -> None:
    text = _text()
    assert re.search(r"git worktree add -B \"\$BRANCH\" \"\$WORKTREE\" \"\$BASE\"", text), (
        "routine 07 must create its throwaway worktree via git worktree add"
    )
    # Base is origin/main with a local-main offline fallback.
    assert "BASE=origin/main" in text
    assert re.search(r"^\s*BASE=main\s*$", text, re.M), (
        "must fall back to local main when the fetch fails"
    )


def test_worktree_root_is_not_tmpfs() -> None:
    """gmk /tmp is tmpfs (wiped on reboot) — worktrees must live on real disk."""
    m = re.search(r'WORKTREE_ROOT="\$\{RESEARCH_AUDIT_WORKTREE_ROOT:-([^}"]+)\}"', _text())
    assert m, "WORKTREE_ROOT must be overridable via RESEARCH_AUDIT_WORKTREE_ROOT with a default"
    default = m.group(1)
    assert not default.startswith("/tmp"), f"worktree root {default!r} must not live on tmpfs /tmp"


def test_claude_invocations_run_inside_the_worktree() -> None:
    """Every claude_invoke call must have cwd = the worktree, so an LLM that
    edits files (or ignores the read-only audit instruction) scribbles on a
    throwaway tree, never the prod checkout."""
    text = _text()
    invoke_lines = [ln for ln in text.splitlines() if '"$PYBIN" scripts/claude_invoke.py' in ln]
    assert len(invoke_lines) >= 2, "expected the audit + fix-apply claude invocations"
    for ln in invoke_lines:
        assert 'cd "$WORKTREE"' in ln, f"claude_invoke must run with cwd=worktree: {ln!r}"
    assert "uv run python scripts/claude_invoke.py" not in text, (
        "the old main-checkout-cwd invocation pattern must be gone"
    )


def test_git_mutations_target_the_worktree() -> None:
    text = _text()
    for verb in ("add", "commit", "push"):
        assert re.search(rf'git -C "\$WORKTREE" {verb}\b', text), (
            f'`git {verb}` must run against the worktree (git -C "$WORKTREE")'
        )
    # `gh pr create` runs FROM the worktree (repo convention).
    assert re.search(r'cd "\$WORKTREE" && gh pr create', text)


def test_worktree_removed_on_success_and_in_exit_trap() -> None:
    text = _text()
    assert "worktree remove --force" in text
    assert re.search(r"^trap _cleanup EXIT$", text, re.M), "EXIT trap must be wired"
    # The trap path removes the worktree; the success path removes it explicitly.
    cleanup_body = re.search(r"_cleanup\(\) \{(.*?)^\}", text, re.S | re.M)
    assert cleanup_body and "_remove_worktree" in cleanup_body.group(1)
    # Rule 0: cd out of the worktree before removing it.
    remove_body = re.search(r"_remove_worktree\(\) \{(.*?)^\}", text, re.S | re.M)
    assert remove_body and re.search(r"cd \"\$MAIN_CHECKOUT\"", remove_body.group(1)), (
        "must cd out of the worktree before `git worktree remove` (guard Rule 0)"
    )
    # Explicit success-path removal before ticket completion.
    assert re.search(r"^_remove_worktree$", text, re.M), (
        "success path must remove the worktree explicitly (trap is the failure backstop)"
    )


# ── The fix: a wedged ticket is failed, not left claimed forever ───────────


def test_exit_trap_fails_unresolved_ticket() -> None:
    text = _text()
    cleanup_body = re.search(r"_cleanup\(\) \{(.*?)^\}", text, re.S | re.M)
    assert cleanup_body, "expected a _cleanup() EXIT trap function"
    body = cleanup_body.group(1)
    assert "research queue fail" in body, (
        "the EXIT trap must fail a claimed-but-unresolved ticket so it can't "
        "sit claimed and retry-loop silently for weeks"
    )
    assert "--retry" in body, "trap failure should use --retry (budget-capped by ResearchQueue)"
    assert "TICKET_RESOLVED" in body, "trap must not double-resolve a completed/failed ticket"


def test_inline_failure_paths_still_fail_the_ticket() -> None:
    """The pre-existing claude-failure branches must keep failing the ticket."""
    text = _text()
    inline_fails = [ln for ln in text.splitlines() if "research queue fail" in ln]
    assert len(inline_fails) >= 3, (
        "expected inline `research queue fail` on claude-invoke failure, "
        "invalid-JSON output, and worktree-add failure (plus the trap backstop)"
    )
    assert "research queue complete" in text, "success path must still complete the ticket"


# ── The bonus bug: honest LOCAL-time schedule comments ─────────────────────


def test_header_states_local_time() -> None:
    header = "\n".join(_text().splitlines()[:30])
    assert "America/New_York" in header, (
        "header must state the cron schedule in LOCAL time (gmk cron is not UTC)"
    )
    assert "LOCAL" in header


def test_crontab_field_unchanged_and_comment_local() -> None:
    text = CRONTAB.read_text()
    m = re.search(r"^(0 2 \* \* 1-5)\s+.*07-research-audit\.sh", text, re.M)
    assert m, "crontab.txt must still schedule 07-research-audit.sh at the unchanged `0 2 * * 1-5`"
    # The comment block above the entry must state local time, not UTC.
    idx = text.index("07-research-audit.sh")
    preceding = text[:idx].splitlines()[-5:]
    assert any("LOCAL" in ln for ln in preceding), (
        "the crontab comment for routine 07 must state the schedule in LOCAL time"
    )
