"""Tests for the action-predicate hook (H4): ``scripts/_claude_action_predicates.py``.

A fake ``gh`` on PATH returns canned JSON; a fake transcript JSONL supplies the
session's prior tool calls. Every case asserts exit code + the predicate name
in the reason.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"
_HOOK = _SCRIPTS / "_claude_action_predicates.py"

HEAD = "0123456789abcdef0123456789abcdef01234567"


@pytest.fixture
def fake_gh(tmp_path: Path):
    """Returns a function `set_response(json_obj | None, exit_code)`; installs `gh` on PATH."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    resp = tmp_path / "gh_response.json"
    gh = bin_dir / "gh"
    gh.write_text(
        "#!/usr/bin/env bash\n"
        f'if [ -n "${{FAKE_GH_EXIT:-}}" ] && [ "$FAKE_GH_EXIT" != 0 ]; then echo "fake gh failure" >&2; exit "$FAKE_GH_EXIT"; fi\n'
        f'cat "{resp}"\n'
    )
    gh.chmod(0o755)

    def _set(obj, exit_code: int = 0):
        resp.write_text(json.dumps(obj) if obj is not None else "")
        os.environ["FAKE_GH_EXIT"] = str(exit_code)

    yield bin_dir, _set
    os.environ.pop("FAKE_GH_EXIT", None)


def _transcript(tmp_path: Path, commands: list[str]) -> Path:
    """A transcript whose tool calls are exactly `commands` (oldest first), all Bash."""
    p = tmp_path / "transcript.jsonl"
    lines = []
    for i, cmd in enumerate(commands):
        lines.append(
            {
                "type": "assistant",
                "timestamp": f"2026-09-09T00:00:{i:02d}Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": f"t{i}",
                            "name": "Bash",
                            "input": {"command": cmd},
                        }
                    ],
                },
            }
        )
        lines.append(
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": f"t{i}"}],
                },
            }
        )
    p.write_text("\n".join(json.dumps(x) for x in lines) + "\n")
    return p


def _run(
    command: str,
    tmp_path: Path,
    transcript: Path | None = None,
    bin_dir: Path | None = None,
    extra_env: dict | None = None,
    raw: str | None = None,
) -> subprocess.CompletedProcess:
    env = {**os.environ, "SIBYL_HOOK_BLOCKS_LOG": str(tmp_path / "hook_blocks.log")}
    env.pop("SIBYL_ACTION_PREDICATES_DISABLE", None)
    if bin_dir is not None:
        env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    if extra_env:
        env.update(extra_env)
    payload: dict = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": command},
    }
    if transcript is not None:
        payload["transcript_path"] = str(transcript)
    return subprocess.run(
        [sys.executable, str(_HOOK)],
        input=raw if raw is not None else json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )


def _blocks(tmp_path: Path) -> list[dict]:
    p = tmp_path / "hook_blocks.log"
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]


# ── merge ───────────────────────────────────────────────────────────


def _pr(comments: list[tuple[str, str]], head: str = HEAD, reviews: list | None = None) -> dict:
    return {
        "number": 2112,
        "headRefOid": head,
        "comments": [{"createdAt": ts, "body": body} for ts, body in comments],
        "reviews": reviews or [],
    }


def test_merge_allowed_when_panel_comment_quotes_head(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", f"panel review round 2 — head {HEAD[:7]}: 7/7 merge")]))
    res = _run("gh pr merge 2112 --squash", tmp_path, bin_dir=bin_dir)
    assert res.returncode == 0, res.stderr
    assert _blocks(tmp_path) == []


def test_merge_allowed_when_head_quoted_in_a_LATER_comment(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    set_resp(
        _pr(
            [
                ("2026-09-09T10:00:00Z", "panel: 6/7 with one blocking finding"),
                ("2026-09-09T11:00:00Z", f"re-reviewed at {HEAD}: finding resolved"),
            ]
        )
    )
    assert _run("just safe-merge 2112", tmp_path, bin_dir=bin_dir).returncode == 0


def test_merge_blocked_when_panel_record_is_for_an_older_head(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", "panel review of head deadbee: do not merge")]))
    res = _run("gh pr merge 2112", tmp_path, bin_dir=bin_dir)
    assert res.returncode == 2
    assert f"merge predicate failed: no panel record on PR #2112 for head {HEAD[:7]}" in res.stderr
    rec = _blocks(tmp_path)[-1]
    assert rec["hook"] == "action_predicates" and rec["predicate"].startswith("merge:")
    assert rec["command"] == "gh pr merge 2112"


def test_merge_blocked_when_no_panel_comment_at_all(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", f"CI green at {HEAD[:7]}")]))
    res = _run("./scripts/safe-merge.sh 2112", tmp_path, bin_dir=bin_dir)
    assert res.returncode == 2
    assert (
        "merge predicate failed" in res.stderr
        and "no comment/review mentions 'panel'" in res.stderr
    )


def test_merge_fails_open_when_gh_errors(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    set_resp(None, exit_code=1)
    res = _run("gh pr merge 2112", tmp_path, bin_dir=bin_dir)
    assert res.returncode == 0
    assert "failing OPEN" in res.stderr


def test_non_merge_gh_commands_are_untouched(fake_gh, tmp_path):
    bin_dir, _ = fake_gh
    assert _run("gh pr view 2112 --json state", tmp_path, bin_dir=bin_dir).returncode == 0


# ── issue ───────────────────────────────────────────────────────────


def test_issue_create_blocked_without_search(tmp_path):
    t = _transcript(tmp_path, ["git status", "gh issue list --limit 5"])  # list WITHOUT --search
    res = _run('gh issue create --title "dup" --body x', tmp_path, transcript=t)
    assert res.returncode == 2
    assert "issue predicate failed: no duplicate search in this session" in res.stderr
    assert _blocks(tmp_path)[-1]["predicate"] == "issue:duplicate_search"


def test_issue_create_allowed_after_search_in_transcript(tmp_path):
    t = _transcript(tmp_path, ['gh issue list --state all --search "dead producer"', "git status"])
    assert _run('gh issue create --title "x"', tmp_path, transcript=t).returncode == 0


def test_issue_create_allowed_with_search_in_same_command(tmp_path):
    t = _transcript(tmp_path, ["git status"])
    cmd = 'gh issue list -S "dead producer" && gh issue create --title "x"'
    assert _run(cmd, tmp_path, transcript=t).returncode == 0


def test_issue_search_older_than_lookback_does_not_count(tmp_path):
    cmds = ['gh issue list --search "old"'] + [f"echo {i}" for i in range(45)]
    t = _transcript(tmp_path, cmds)
    assert _run("gh issue create --title x", tmp_path, transcript=t).returncode == 2


def test_issue_create_fails_open_without_a_transcript(tmp_path, monkeypatch):
    # Point project-state discovery at an empty dir so no transcript is found.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "empty-config"))
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
    res = _run("gh issue create --title x", tmp_path)
    assert res.returncode == 0
    assert "failing OPEN" in res.stderr


# ── systemctl over ssh gmk ──────────────────────────────────────────


def test_systemctl_stop_blocked_without_read(tmp_path):
    t = _transcript(tmp_path, ["git status"])
    res = _run("ssh gmk 'sudo systemctl stop sibyl-dashboard.service'", tmp_path, transcript=t)
    assert res.returncode == 2
    assert "systemctl predicate failed: unit state not read before mutation" in res.stderr
    assert "sibyl-dashboard.service" in res.stderr
    assert _blocks(tmp_path)[-1]["predicate"] == "systemctl:stop:sibyl-dashboard.service"


def test_systemctl_allowed_when_read_precedes_in_same_command(tmp_path):
    t = _transcript(tmp_path, ["git status"])
    cmd = "ssh gmk-ts 'systemctl --user is-active sibyl-dashboard && systemctl --user stop sibyl-dashboard'"
    assert _run(cmd, tmp_path, transcript=t).returncode == 0


def test_systemctl_read_AFTER_mutation_in_same_command_does_not_count(tmp_path):
    t = _transcript(tmp_path, ["git status"])
    cmd = "ssh gmk 'systemctl stop sibyl-dashboard; systemctl status sibyl-dashboard'"
    assert _run(cmd, tmp_path, transcript=t).returncode == 2


def test_systemctl_allowed_when_read_in_last_10_calls(tmp_path):
    t = _transcript(
        tmp_path,
        ["ssh gmk systemctl status sibyl-dashboard.service"] + [f"echo {i}" for i in range(8)],
    )
    assert (
        _run(
            "ssh gmk 'sudo systemctl disable --now sibyl-dashboard.timer'", tmp_path, transcript=t
        ).returncode
        == 0
    )


def test_systemctl_read_older_than_10_calls_does_not_count(tmp_path):
    t = _transcript(
        tmp_path, ["ssh gmk systemctl status sibyl-dashboard"] + [f"echo {i}" for i in range(12)]
    )
    assert (
        _run("ssh gmk 'systemctl enable sibyl-dashboard'", tmp_path, transcript=t).returncode == 2
    )


def test_systemctl_without_ssh_gmk_is_out_of_scope(tmp_path):
    t = _transcript(tmp_path, ["git status"])
    assert _run("systemctl --user restart sibyl-dashboard", tmp_path, transcript=t).returncode == 0
    assert _run("systemctl --user stop sibyl-dashboard", tmp_path, transcript=t).returncode == 0


def test_systemctl_restart_is_not_gated(tmp_path):
    t = _transcript(tmp_path, ["git status"])
    assert (
        _run(
            "ssh gmk 'systemctl --user restart sibyl-dashboard'", tmp_path, transcript=t
        ).returncode
        == 0
    )


# ── hook plumbing ───────────────────────────────────────────────────


def test_bypass_env(tmp_path):
    t = _transcript(tmp_path, [])
    res = _run(
        "ssh gmk 'systemctl stop x'",
        tmp_path,
        transcript=t,
        extra_env={"SIBYL_ACTION_PREDICATES_DISABLE": "1"},
    )
    assert res.returncode == 0


def test_garbage_payload_fails_open(tmp_path):
    res = _run("", tmp_path, raw="{not json")
    assert res.returncode == 0 and "failing OPEN" in res.stderr


def test_other_tools_ignored(tmp_path):
    payload = {"tool_name": "Write", "tool_input": {"command": "gh issue create"}}
    res = subprocess.run(
        [sys.executable, str(_HOOK)], input=json.dumps(payload), capture_output=True, text=True
    )
    assert res.returncode == 0
