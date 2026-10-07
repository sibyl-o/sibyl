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
#: Every merge must pin the head it was reviewed against (R2).
PIN = f"--match-head-commit {HEAD}"
#: The one login `SIBYL_PANEL_AUTHORS` allows in these tests (R1).
PANEL_AUTHOR = "panelbot"


@pytest.fixture
def fake_gh(tmp_path: Path):
    """Returns a function `set_response(json_obj | None, exit_code, number=None)`; installs
    `gh` on PATH. A response set with ``number`` answers only ``gh pr view <number>``;
    one set without answers every other call. The fake records every argv it sees in
    ``<tmp>/gh_calls.log`` (one JSON list per line)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    resp_dir = tmp_path / "gh_responses"
    resp_dir.mkdir()
    resp = resp_dir / "default.json"
    gh = bin_dir / "gh"
    gh.write_text(
        "#!/usr/bin/env bash\n"
        f'printf \'%s\\n\' "$*" >> "{tmp_path / "gh_calls.log"}"\n'
        f'if [ -n "${{FAKE_GH_EXIT:-}}" ] && [ "$FAKE_GH_EXIT" != 0 ]; then echo "fake gh failure" >&2; exit "$FAKE_GH_EXIT"; fi\n'
        f'if [ -f "{resp_dir}/${{3:-none}}.json" ]; then cat "{resp_dir}/$3.json"; else cat "{resp}"; fi\n'
    )
    gh.chmod(0o755)

    def _set(obj, exit_code: int = 0, number: int | None = None):
        target = resp if number is None else resp_dir / f"{number}.json"
        target.write_text(json.dumps(obj) if obj is not None else "")
        os.environ["FAKE_GH_EXIT"] = str(exit_code)

    yield bin_dir, _set
    os.environ.pop("FAKE_GH_EXIT", None)


def _transcript(tmp_path: Path, commands: list, name: str = "transcript.jsonl") -> Path:
    """A transcript whose tool calls are exactly `commands` (oldest first). A str item is
    a Bash command; a ``(tool_name, input_dict)`` tuple is any other tool call."""
    p = tmp_path / name
    lines = []
    for i, item in enumerate(commands):
        tool, tool_input = ("Bash", {"command": item}) if isinstance(item, str) else item
        lines.append(
            {
                "type": "assistant",
                "timestamp": f"2026-09-09T00:{i // 60:02d}:{i % 60:02d}Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": f"t{i}",
                            "name": tool,
                            "input": tool_input,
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
    env = {
        **os.environ,
        "SIBYL_HOOK_BLOCKS_LOG": str(tmp_path / "hook_blocks.log"),
        "SIBYL_PANEL_AUTHORS": PANEL_AUTHOR,
    }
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


OLD_HEAD = "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"


def _pr(
    comments: list[tuple[str, str]],
    head: str = HEAD,
    reviews: list[tuple[str, str]] | None = None,
    number: int = 2112,
    author: str = PANEL_AUTHOR,
) -> dict:
    """``gh pr view --json headRefOid,number,comments,reviews`` as gh shapes it —
    every record carries ``author.login``, which the allowlist is checked against."""
    who = {"login": author}
    return {
        "number": number,
        "headRefOid": head,
        "comments": [{"createdAt": ts, "body": body, "author": who} for ts, body in comments],
        "reviews": [
            {"submittedAt": ts, "body": body, "author": who} for ts, body in (reviews or [])
        ],
    }


def _verdict(verdict: str, sha: str) -> str:
    return f"PANEL-VERDICT: {verdict} head={sha}"


def _assert_merge_block(res: subprocess.CompletedProcess, tmp_path: Path, predicate: str) -> dict:
    assert res.returncode == 2, res.stderr
    assert "merge predicate failed" in res.stderr
    rec = _blocks(tmp_path)[-1]
    assert rec["hook"] == "action_predicates" and rec["predicate"] == predicate
    assert rec["outcome"] == "blocked"  # R20: the enum #2170's fold allowlists
    return rec


# A1 — the record contract


def test_merge_allowed_on_mergeable_verdict_naming_the_current_head(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    body = f"Panel round 2: 7/7 approve.\n\n{_verdict('MERGEABLE', HEAD)}\n"
    set_resp(_pr([("2026-09-09T10:00:00Z", body)]))
    res = _run(f"gh pr merge 2112 --squash {PIN}", tmp_path, bin_dir=bin_dir)
    assert res.returncode == 0, res.stderr
    assert _blocks(tmp_path) == []
    assert _run(f"just safe-merge 2112 -- {PIN}", tmp_path, bin_dir=bin_dir).returncode == 0
    assert _run(f"./scripts/safe-merge.sh 2112 -- {PIN}", tmp_path, bin_dir=bin_dir).returncode == 0


def test_merge_verdict_in_a_review_body_counts(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    set_resp(_pr([], reviews=[("2026-09-09T10:00:00Z", _verdict("MERGEABLE", HEAD))]))
    assert _run(f"gh pr merge 2112 {PIN}", tmp_path, bin_dir=bin_dir).returncode == 0


# R1 — a record counts only when its AUTHOR is in SIBYL_PANEL_AUTHORS


def test_merge_blocked_when_the_record_author_is_not_allowlisted(fake_gh, tmp_path):
    """Grok's two-line exploit: post the line yourself, then merge. Syntax is not identity."""
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", _verdict("MERGEABLE", HEAD))], author="outsider"))
    res = _run(f"gh pr merge 2112 {PIN}", tmp_path, bin_dir=bin_dir)
    _assert_merge_block(res, tmp_path, "merge:panel_verdict_for_head")
    assert "1 from an author outside SIBYL_PANEL_AUTHORS" in res.stderr
    # The SAME record from the allowlisted author passes.
    set_resp(_pr([("2026-09-09T10:00:00Z", _verdict("MERGEABLE", HEAD))]))
    assert _run(f"gh pr merge 2112 {PIN}", tmp_path, bin_dir=bin_dir).returncode == 0


def test_merge_fails_closed_when_the_author_allowlist_is_unset(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", _verdict("MERGEABLE", HEAD))]))
    for value in ("", "   ", ",,"):
        res = _run(
            f"gh pr merge 2112 {PIN}",
            tmp_path,
            bin_dir=bin_dir,
            extra_env={"SIBYL_PANEL_AUTHORS": value},
        )
        _assert_merge_block(res, tmp_path, "merge:panel_verdict_for_head")
        assert "SIBYL_PANEL_AUTHORS is unset" in res.stderr


def test_merge_records_are_ordered_by_created_at(fake_gh, tmp_path):
    """A later HOLD retracts an earlier MERGEABLE — the safe direction.

    ROUND 3, T10: this test used to assert ordering on ``max(createdAt, updatedAt)``
    and it PASSED, because the fixture invented an ``updatedAt`` the oracle never
    returns (``gh pr view <N> --json comments --jq '.comments[0]|keys'`` has no
    such key; ``--json lastEditedAt`` is an "Unknown JSON field"). A fake that does
    not model the API cannot catch a contract the API cannot honour, so the
    guarantee shipped in the docs and in the docstring while the code ordered on
    ``createdAt`` all along. The edit case is now
    ``test_t10_an_edited_record_is_skipped_not_counted``, keyed on the boolean gh
    ACTUALLY returns.
    """
    bin_dir, set_resp = fake_gh
    set_resp(
        _pr(
            [
                ("2026-09-09T10:00:00Z", _verdict("MERGEABLE", HEAD)),
                ("2026-09-09T11:00:00Z", _verdict("HOLD", HEAD)),
            ]
        )
    )
    res = _run(f"gh pr merge 2112 {PIN}", tmp_path, bin_dir=bin_dir)
    _assert_merge_block(res, tmp_path, "merge:panel_verdict_for_head")
    assert f"the latest PANEL-VERDICT for head {HEAD[:7]} is HOLD" in res.stderr


# R19 — exactly one marker, outside every fence, as the record's final non-blank line


def test_merge_marker_inside_a_fenced_example_does_not_count(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    body = f"The contract is:\n\n```\n{_verdict('MERGEABLE', HEAD)}\n```\n\nStill reviewing."
    set_resp(_pr([("2026-09-09T10:00:00Z", body)]))
    res = _run(f"gh pr merge 2112 {PIN}", tmp_path, bin_dir=bin_dir)
    _assert_merge_block(res, tmp_path, "merge:panel_verdict_for_head")
    assert "0 marker(s)" in res.stderr


def test_merge_two_markers_in_one_record_void_that_record(fake_gh, tmp_path):
    """'last wins' let a forger append a MERGEABLE under a HOLD."""
    bin_dir, set_resp = fake_gh
    body = f"{_verdict('HOLD', HEAD)}\n\nOn reflection:\n\n{_verdict('MERGEABLE', HEAD)}\n"
    set_resp(_pr([("2026-09-09T10:00:00Z", body)]))
    res = _run(f"gh pr merge 2112 {PIN}", tmp_path, bin_dir=bin_dir)
    _assert_merge_block(res, tmp_path, "merge:panel_verdict_for_head")
    assert "0 marker(s)" in res.stderr


def test_merge_marker_must_be_the_records_final_non_blank_line(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    set_resp(
        _pr([("2026-09-09T10:00:00Z", f"{_verdict('MERGEABLE', HEAD)}\n\nPS: one more thing.")])
    )
    _assert_merge_block(
        _run(f"gh pr merge 2112 {PIN}", tmp_path, bin_dir=bin_dir),
        tmp_path,
        "merge:panel_verdict_for_head",
    )
    # Trailing blank lines after the marker are fine — it is still the last non-blank line.
    set_resp(_pr([("2026-09-09T10:00:00Z", f"ok\n\n{_verdict('MERGEABLE', HEAD)}\n\n\n")]))
    assert _run(f"gh pr merge 2112 {PIN}", tmp_path, bin_dir=bin_dir).returncode == 0


# R2 — the merge must pin the head that was reviewed


def test_merge_blocked_without_match_head_commit(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", _verdict("MERGEABLE", HEAD))]))
    res = _run("gh pr merge 2112 --squash", tmp_path, bin_dir=bin_dir)
    _assert_merge_block(res, tmp_path, "merge:missing_match_head")
    assert "carries no --match-head-commit" in res.stderr
    assert f"gh pr merge 2112 --match-head-commit {HEAD}" in res.stderr


def test_merge_blocked_when_the_pin_names_another_sha(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", _verdict("MERGEABLE", HEAD))]))
    res = _run(f"gh pr merge 2112 --match-head-commit {OLD_HEAD}", tmp_path, bin_dir=bin_dir)
    _assert_merge_block(res, tmp_path, "merge:missing_match_head")
    assert "is not the current head" in res.stderr
    # A short sha is not a pin either.
    res = _run(f"gh pr merge 2112 --match-head-commit {HEAD[:7]}", tmp_path, bin_dir=bin_dir)
    _assert_merge_block(res, tmp_path, "merge:missing_match_head")
    assert "not a bare 40-hex sha" in res.stderr


def test_merge_blocked_on_two_match_head_commit_flags(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", _verdict("MERGEABLE", HEAD))]))
    res = _run(f"gh pr merge 2112 {PIN} --match-head-commit {OLD_HEAD}", tmp_path, bin_dir=bin_dir)
    _assert_merge_block(res, tmp_path, "merge:missing_match_head")
    assert "carries 2 --match-head-commit flags" in res.stderr


def test_pin_accepts_the_equals_form(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", _verdict("MERGEABLE", HEAD))]))
    assert (
        _run(f"gh pr merge 2112 --match-head-commit={HEAD}", tmp_path, bin_dir=bin_dir).returncode
        == 0
    )


# R18 — the banner must not hand the blocked agent a postable record


def test_block_banner_never_prints_a_postable_record_line(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", "still reviewing")]))
    res = _run(f"gh pr merge 2112 {PIN}", tmp_path, bin_dir=bin_dir)
    assert res.returncode == 2
    assert f"PANEL-VERDICT: MERGEABLE head={HEAD}" not in res.stderr
    assert "PANEL-VERDICT: MERGEABLE head=" not in res.stderr
    assert "docs/CI_GATES.md" in res.stderr
    # The same is true when the oracle itself is unavailable.
    set_resp(None, exit_code=1)
    res = _run(f"gh pr merge 2112 {PIN}", tmp_path, bin_dir=bin_dir)
    assert "PANEL-VERDICT: MERGEABLE head=" not in res.stderr
    assert "docs/CI_GATES.md" in res.stderr


def test_merge_blocked_on_this_sessions_own_fold_comment(fake_gh, tmp_path):
    """The comment this very workflow posts ('panel' + a 7-char sha) is NOT a verdict."""
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", f"Panel round 1 folded — measured on `{HEAD[:7]}`")]))
    res = _run(f"gh pr merge 2112 {PIN}", tmp_path, bin_dir=bin_dir)
    rec = _assert_merge_block(res, tmp_path, "merge:panel_verdict_for_head")
    assert (
        f"merge predicate failed: no MERGEABLE panel verdict on PR #2112 for head {HEAD[:7]}"
        in res.stderr
    )
    assert "no allowlisted PANEL-VERDICT record names head" in res.stderr
    assert f"--match-head-commit {HEAD}" in res.stderr
    assert rec["command"] == f"gh pr merge 2112 {PIN}"


def test_merge_blocked_on_do_not_merge_prose_quoting_the_full_sha(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", f"panel: do not merge {HEAD} — 2 open CRITICALs")]))
    _assert_merge_block(
        _run(f"gh pr merge 2112 {PIN}", tmp_path, bin_dir=bin_dir),
        tmp_path,
        "merge:panel_verdict_for_head",
    )


def test_merge_blocked_when_verdict_is_hold_or_block(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    for verdict in ("HOLD", "BLOCK"):
        set_resp(_pr([("2026-09-09T10:00:00Z", _verdict(verdict, HEAD))]))
        res = _run(f"gh pr merge 2112 {PIN}", tmp_path, bin_dir=bin_dir)
        _assert_merge_block(res, tmp_path, "merge:panel_verdict_for_head")
        assert f"the latest PANEL-VERDICT for head {HEAD[:7]} is {verdict}" in res.stderr


def test_merge_blocked_when_mergeable_names_an_older_head(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", _verdict("MERGEABLE", OLD_HEAD))]))
    _assert_merge_block(
        _run(f"gh pr merge 2112 {PIN}", tmp_path, bin_dir=bin_dir),
        tmp_path,
        "merge:panel_verdict_for_head",
    )


def test_merge_short_sha_in_verdict_line_never_passes(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", _verdict("MERGEABLE", HEAD[:7]))]))
    _assert_merge_block(
        _run(f"gh pr merge 2112 {PIN}", tmp_path, bin_dir=bin_dir),
        tmp_path,
        "merge:panel_verdict_for_head",
    )


def test_merge_verdict_and_sha_must_be_in_the_same_record(fake_gh, tmp_path):
    """'MERGEABLE' in one record and the head sha in a later one is not a verdict."""
    bin_dir, set_resp = fake_gh
    set_resp(
        _pr(
            [
                ("2026-09-09T10:00:00Z", "PANEL-VERDICT: MERGEABLE (see below)"),
                ("2026-09-09T11:00:00Z", f"head={HEAD}"),
            ]
        )
    )
    _assert_merge_block(
        _run(f"gh pr merge 2112 {PIN}", tmp_path, bin_dir=bin_dir),
        tmp_path,
        "merge:panel_verdict_for_head",
    )


def test_merge_earlier_mergeable_survives_a_later_hold_for_ANOTHER_head(fake_gh, tmp_path):
    """Ordering is irrelevant; only 'names the CURRENT head' is. Same records, two heads."""
    bin_dir, set_resp = fake_gh
    records = [
        ("2026-09-09T10:00:00Z", _verdict("MERGEABLE", HEAD)),
        ("2026-09-09T11:00:00Z", _verdict("HOLD", OLD_HEAD)),
    ]
    set_resp(_pr(records, head=HEAD))
    assert _run(f"gh pr merge 2112 {PIN}", tmp_path, bin_dir=bin_dir).returncode == 0
    set_resp(_pr(records, head=OLD_HEAD))  # current head is the one on HOLD
    _assert_merge_block(
        _run(f"gh pr merge 2112 --match-head-commit {OLD_HEAD}", tmp_path, bin_dir=bin_dir),
        tmp_path,
        "merge:panel_verdict_for_head",
    )


def test_merge_later_hold_for_the_SAME_head_retracts_an_earlier_mergeable(fake_gh, tmp_path):
    """A retraction is honoured: the latest verdict naming the current head decides."""
    bin_dir, set_resp = fake_gh
    set_resp(
        _pr(
            [
                ("2026-09-09T10:00:00Z", _verdict("MERGEABLE", HEAD)),
                ("2026-09-09T11:00:00Z", _verdict("HOLD", HEAD)),
            ]
        )
    )
    res = _run(f"gh pr merge 2112 {PIN}", tmp_path, bin_dir=bin_dir)
    _assert_merge_block(res, tmp_path, "merge:panel_verdict_for_head")
    # And the reverse order (HOLD then MERGEABLE, the normal round-2 flow) passes.
    set_resp(
        _pr(
            [
                ("2026-09-09T10:00:00Z", _verdict("HOLD", HEAD)),
                ("2026-09-09T11:00:00Z", _verdict("MERGEABLE", HEAD)),
            ]
        )
    )
    assert _run(f"gh pr merge 2112 {PIN}", tmp_path, bin_dir=bin_dir).returncode == 0


def test_merge_null_timestamps_do_not_crash_the_sort(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    set_resp(
        {
            "number": 2112,
            "headRefOid": HEAD,
            "comments": [
                {
                    "createdAt": None,
                    "body": _verdict("MERGEABLE", HEAD),
                    "author": {"login": PANEL_AUTHOR},
                }
            ],
            "reviews": [{"submittedAt": None, "body": "lgtm", "author": {"login": PANEL_AUTHOR}}],
        }
    )
    res = _run(f"gh pr merge 2112 {PIN}", tmp_path, bin_dir=bin_dir)
    assert res.returncode == 0 and "hook error" not in res.stderr


# A2 — the oracle being unavailable is a BLOCK for the merge predicate


def test_merge_blocked_when_gh_errors(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    set_resp(None, exit_code=1)
    res = _run("gh pr merge 2112", tmp_path, bin_dir=bin_dir)
    rec = _assert_merge_block(res, tmp_path, "merge:gh_unavailable")
    assert "cannot verify PR #2112" in res.stderr and "gh pr view exited 1" in res.stderr
    assert "failing OPEN" not in res.stderr
    assert rec["command"] == "gh pr merge 2112"


def test_merge_blocked_when_gh_returns_non_json(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    (tmp_path / "gh_responses" / "default.json").write_text("not json at all")
    os.environ["FAKE_GH_EXIT"] = "0"
    res = _run("gh pr merge 2112", tmp_path, bin_dir=bin_dir)
    _assert_merge_block(res, tmp_path, "merge:gh_unavailable")
    assert "non-JSON" in res.stderr


def test_merge_blocked_when_gh_is_not_on_path(tmp_path):
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    res = _run("gh pr merge 2112", tmp_path, extra_env={"PATH": str(empty_bin)})
    _assert_merge_block(res, tmp_path, "merge:gh_unavailable")
    assert "gh not on PATH" in res.stderr


def test_merge_blocked_when_head_is_missing_from_gh_output(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    set_resp({"number": 2112, "comments": [], "reviews": []})
    res = _run("gh pr merge 2112", tmp_path, bin_dir=bin_dir)
    _assert_merge_block(res, tmp_path, "merge:panel_verdict_for_head")
    assert "headRefOid missing" in res.stderr


# A3 — an explicit PR number is required


def test_merge_by_branch_name_or_bare_is_blocked_without_calling_gh(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", _verdict("MERGEABLE", HEAD))]))
    for cmd in ("gh pr merge feature-branch", "gh pr merge", "gh pr merge --squash"):
        res = _run(cmd, tmp_path, bin_dir=bin_dir)
        _assert_merge_block(res, tmp_path, "merge:explicit_target")
        assert "name the PR number" in res.stderr
    assert not (tmp_path / "gh_calls.log").exists()


def test_merge_flag_value_is_not_a_pr_number(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", _verdict("MERGEABLE", HEAD))]))
    res = _run("gh pr merge --match-head-commit 1234567", tmp_path, bin_dir=bin_dir)
    _assert_merge_block(res, tmp_path, "merge:explicit_target")
    assert not (tmp_path / "gh_calls.log").exists()
    # The same flag with the number present resolves the NUMBER, not the sha value.
    res = _run(f"gh pr merge 2112 --match-head-commit {HEAD} --squash", tmp_path, bin_dir=bin_dir)
    assert res.returncode == 0, res.stderr
    assert (tmp_path / "gh_calls.log").read_text().splitlines()[-1].startswith("pr view 2112 ")


def test_merge_pull_url_target_is_accepted(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", _verdict("MERGEABLE", HEAD))]))
    cmd = f"gh pr merge https://github.com/sibyl-o/sibyl/pull/2112 --squash {PIN}"
    assert _run(cmd, tmp_path, bin_dir=bin_dir).returncode == 0


# A4 — every merge in a chain; no push-then-merge; no --auto


def test_merge_blocked_when_git_push_precedes_it_in_the_same_command(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", _verdict("MERGEABLE", HEAD))]))
    res = _run("git push origin HEAD && gh pr merge 2112 --squash", tmp_path, bin_dir=bin_dir)
    _assert_merge_block(res, tmp_path, "merge:push_then_merge")
    assert not (tmp_path / "gh_calls.log").exists()
    # A merge BEFORE a push in the same string is checked normally (the push is after).
    res = _run(
        f"gh pr merge 2112 --squash {PIN} && git push origin tag v1", tmp_path, bin_dir=bin_dir
    )
    assert res.returncode == 0, res.stderr


def test_merge_auto_flag_is_blocked(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", _verdict("MERGEABLE", HEAD))]))
    res = _run("gh pr merge 2112 --auto --squash", tmp_path, bin_dir=bin_dir)
    _assert_merge_block(res, tmp_path, "merge:auto_flag")
    assert "--match-head-commit" in res.stderr


def test_second_merge_in_a_chain_is_checked_too(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", _verdict("MERGEABLE", HEAD))]), number=2112)
    set_resp(_pr([("2026-09-09T10:00:00Z", "panel: pending")], number=2113), number=2113)
    res = _run(
        f"gh pr merge 2112 --squash {PIN} && gh pr merge 2113 --squash {PIN}",
        tmp_path,
        bin_dir=bin_dir,
    )
    _assert_merge_block(res, tmp_path, "merge:panel_verdict_for_head")
    assert "PR #2113" in res.stderr
    calls = (tmp_path / "gh_calls.log").read_text().splitlines()
    assert [c.split()[2] for c in calls] == ["2112", "2113"]


def test_non_merge_gh_commands_are_untouched(fake_gh, tmp_path):
    bin_dir, _ = fake_gh
    assert _run("gh pr view 2112 --json state", tmp_path, bin_dir=bin_dir).returncode == 0
    assert not (tmp_path / "gh_calls.log").exists()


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


def test_issue_search_in_the_SAME_command_does_not_count(tmp_path):
    """A11: when the hook fires the search in this string has not run yet."""
    t = _transcript(tmp_path, ["git status"])
    for cmd in (
        'gh issue list -S "dead producer" && gh issue create --title "x"',
        'gh issue list --search "dead producer"; gh issue create --title "x"',
    ):
        res = _run(cmd, tmp_path, transcript=t)
        assert res.returncode == 2, res.stderr
        assert "has not run yet" in res.stderr
    assert _blocks(tmp_path)[-1]["predicate"] == "issue:duplicate_search"


def test_issue_create_inside_a_quoted_string_is_not_gated(tmp_path):
    t = _transcript(tmp_path, ["git status"])
    assert _run('echo "gh issue create"', tmp_path, transcript=t).returncode == 0
    assert _run("grep -rn 'gh issue create' scripts/", tmp_path, transcript=t).returncode == 0
    assert _blocks(tmp_path) == []


def test_issue_lookback_counts_bash_calls_not_all_tool_calls(tmp_path):
    """A22: 45 Read calls after the search must not push it out of a 40-BASH-call window."""
    reads = [("Read", {"file_path": f"/x/{i}.py"}) for i in range(45)]
    t = _transcript(tmp_path, ['gh issue list --search "old"', *reads, "git status"])
    assert _run("gh issue create --title x", tmp_path, transcript=t).returncode == 0


def test_issue_search_older_than_lookback_does_not_count(tmp_path):
    cmds = ['gh issue list --search "old"'] + [f"echo {i}" for i in range(45)]
    t = _transcript(tmp_path, cmds)
    assert _run("gh issue create --title x", tmp_path, transcript=t).returncode == 2


def test_issue_create_fails_open_without_a_transcript_and_logs_the_instrument_failure(
    tmp_path, monkeypatch
):
    """A7: no transcript_path and no session_id ⇒ fail OPEN + a `no_transcript` row."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "empty-config"))
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
    res = _run("gh issue create --title x", tmp_path)
    assert res.returncode == 0
    assert "failing OPEN" in res.stderr and "no_transcript" in res.stderr
    rec = _blocks(tmp_path)[-1]
    assert rec["predicate"] == "issue:no_transcript" and rec["outcome"] == "fail_open"
    res = _run("ssh gmk 'systemctl stop x'", tmp_path)
    assert res.returncode == 0
    assert _blocks(tmp_path)[-1]["predicate"] == "systemctl:no_transcript"


# A7 — the transcript is THIS session's (by session_id), never the newest by mtime


def _state_dir_for(config: Path, project: Path) -> Path:
    import re

    return config / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(project))


def test_transcript_is_resolved_by_session_id_not_mtime(tmp_path):
    config = tmp_path / "cfg"
    project = tmp_path / "proj"  # not a git repo: one slug only
    project.mkdir()
    state = _state_dir_for(config, project)
    state.mkdir(parents=True)
    # Session A searched; session B did not. B's transcript is the NEWER file.
    a = _transcript(state, ['gh issue list --search "dup"', "git status"], name="sess-a.jsonl")
    b = _transcript(state, ["git status"], name="sess-b.jsonl")
    os.utime(a, (1_700_000_000, 1_700_000_000))
    os.utime(b, (1_800_000_000, 1_800_000_000))
    env = {"CLAUDE_CONFIG_DIR": str(config)}
    payload_a = {"tool_name": "Bash", "tool_input": {"command": "gh issue create -t x"}}
    payload_a.update({"session_id": "sess-a", "cwd": str(project)})
    payload_b = {**payload_a, "session_id": "sess-b"}
    res_a = _run("", tmp_path, extra_env=env, raw=json.dumps(payload_a))
    assert res_a.returncode == 0, res_a.stderr
    res_b = _run("", tmp_path, extra_env=env, raw=json.dumps(payload_b))
    assert res_b.returncode == 2, res_b.stderr
    # The NEWEST file is A's-neighbour B; with no ids at all it must not be picked either.
    payload_none = {k: v for k, v in payload_a.items() if k != "session_id"}
    res_none = _run("", tmp_path, extra_env=env, raw=json.dumps(payload_none))
    assert res_none.returncode == 0 and "no_transcript" in res_none.stderr
    assert _blocks(tmp_path)[-1]["predicate"] == "issue:no_transcript"


def test_session_id_transcript_is_found_under_the_main_checkouts_slug_too(tmp_path):
    """Launched in a worktree, the transcript may sit under either slug; both are tried."""
    config = tmp_path / "cfg"
    main = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(main)], check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "commit.gpgsign=false",
            "-C",
            str(main),
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "init",
        ],
        check=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
        },
    )
    wt = tmp_path / "wt"
    subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", str(wt)], check=True)
    main_state = _state_dir_for(config, main.resolve())
    main_state.mkdir(parents=True)
    _transcript(main_state, ['gh issue list -S "dup"'], name="sess-x.jsonl")
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": "gh issue create -t x"},
        "session_id": "sess-x",
        "cwd": str(wt),
    }
    res = _run("", tmp_path, extra_env={"CLAUDE_CONFIG_DIR": str(config)}, raw=json.dumps(payload))
    assert res.returncode == 0, res.stderr


# A19 — payload cwd wins; state files always land under the MAIN checkout's slug


def test_state_files_land_in_the_main_checkouts_slug_from_a_worktree(tmp_path):
    config = tmp_path / "cfg"
    main = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(main)], check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "commit.gpgsign=false",
            "-C",
            str(main),
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "init",
        ],
        check=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
        },
    )
    wt = tmp_path / "wt"
    subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", str(wt)], check=True)
    t = _transcript(tmp_path, ["git status"])
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": "gh issue create -t x"},
        "transcript_path": str(t),
        "cwd": str(wt),
    }
    env = {
        **os.environ,
        "CLAUDE_CONFIG_DIR": str(config),
        "CLAUDE_PROJECT_DIR": str(tmp_path / "elsewhere"),
    }
    env.pop("SIBYL_HOOK_BLOCKS_LOG", None)
    env.pop("SIBYL_ACTION_PREDICATES_DISABLE", None)
    res = subprocess.run(
        [sys.executable, str(_HOOK)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
    )
    assert res.returncode == 2, res.stderr
    main_log = _state_dir_for(config, main.resolve()) / "hook_blocks.log"
    assert main_log.is_file(), sorted(p.name for p in (config / "projects").iterdir())
    assert not (_state_dir_for(config, wt) / "hook_blocks.log").exists()
    assert not (_state_dir_for(config, tmp_path / "elsewhere") / "hook_blocks.log").exists()


# A18 — the shell pre-filter registered in settings.json


_PREFILTER = _SCRIPTS / "_claude_action_predicates.sh"


def _run_prefilter(payload: dict | None, env: dict, raw: str = "") -> subprocess.CompletedProcess:
    return subprocess.run(
        ["/bin/bash", str(_PREFILTER)],
        input=json.dumps(payload) if payload is not None else raw,
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )


def _fake_python3(tmp_path: Path, body: str) -> tuple[Path, Path]:
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    marker = tmp_path / "python_ran"
    fake = bin_dir / "python3"
    fake.write_text(f"#!/bin/bash\ntouch '{marker}'\n{body}\n")
    fake.chmod(0o755)
    return bin_dir, marker


def test_prefilter_does_not_start_python_for_unrelated_commands(tmp_path):
    bin_dir, marker = _fake_python3(tmp_path, "exit 0")
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
    for cmd in ("git status", "ls -la", "uv run pytest tests/ -q", "echo systemd"):
        res = _run_prefilter({"tool_name": "Bash", "tool_input": {"command": cmd}}, env)
        assert res.returncode == 0 and res.stderr == "", (cmd, res.stderr)
        assert not marker.exists(), cmd
    assert _run_prefilter(None, env, raw="").returncode == 0 and not marker.exists()
    assert _run_prefilter(None, env, raw="{}").returncode == 0 and not marker.exists()


@pytest.mark.parametrize(
    "cmd",
    [
        "gh pr merge 5",
        "gh  pr   merge 5",
        "gh pr \\\nmerge 5",  # R4: the continuation is \\ + \n in the JSON payload
        "gh pr merge$(echo 5)",
        "env X=1 gh pr merge 5",
        "just safe-merge 5",
        "gh issue create -t x",
        "gh\nissue\ncreate -t x",
        "ssh gmk systemctl stop x",
    ],
    ids=lambda c: c.replace("\n", "<LF>"),
)
def test_prefilter_starts_python_when_a_predicate_token_is_present(tmp_path, cmd):
    bin_dir, marker = _fake_python3(tmp_path, "cat >/dev/null; exit 0")
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
    res = _run_prefilter({"tool_name": "Bash", "tool_input": {"command": cmd}}, env)
    assert res.returncode == 0, res.stderr
    assert marker.exists(), cmd


def test_prefilter_execs_the_predicate_with_the_payload_on_stdin(tmp_path):
    t = _transcript(tmp_path, ["git status"])
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": "ssh gmk 'systemctl stop sibyl-dashboard'"},
        "transcript_path": str(t),
    }
    env = {**os.environ, "SIBYL_HOOK_BLOCKS_LOG": str(tmp_path / "hook_blocks.log")}
    env.pop("SIBYL_ACTION_PREDICATES_DISABLE", None)
    res = _run_prefilter(payload, env)
    assert res.returncode == 2, res.stderr
    assert "systemctl predicate failed: unit state not read before mutation" in res.stderr
    assert _blocks(tmp_path)[-1]["predicate"] == "systemctl:stop:sibyl-dashboard"
    # The $CLAUDE_TOOL_INPUT fallback when stdin carries nothing.
    res = _run_prefilter(None, {**env, "CLAUDE_TOOL_INPUT": json.dumps(payload)}, raw="")
    assert res.returncode == 2, res.stderr
    # And a passing payload through the same path is exit 0.
    t2 = _transcript(tmp_path, ["ssh gmk systemctl status sibyl-dashboard"], name="t2.jsonl")
    payload["transcript_path"] = str(t2)
    assert _run_prefilter(payload, env).returncode == 0


def test_prefilter_passes_through_a_broken_interpreters_exit_and_stderr(tmp_path):
    """exec, not a wrapper: a hook that cannot start exits non-2 with its error VISIBLE
    (Claude Code shows a non-blocking error) rather than a silent 0."""
    bin_dir, marker = _fake_python3(tmp_path, "echo boom >&2; exit 1")
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
    res = _run_prefilter({"tool_name": "Bash", "tool_input": {"command": "gh pr merge 5"}}, env)
    assert res.returncode == 1 and "boom" in res.stderr and marker.exists()


# R3 — the WRAPPER is the registered hook, so ITS give-up paths are the boundary


def _bin_without_python3(tmp_path: Path) -> Path:
    """A PATH dir carrying every tool the wrapper needs — except python3."""
    import shutil

    d = tmp_path / "nopy"
    d.mkdir()
    for tool in ("grep", "sed", "tr", "date", "dirname", "mkdir", "cat", "git"):
        src = shutil.which(tool)
        if src:
            (d / tool).symlink_to(src)
    return d


def test_prefilter_blocks_a_merge_when_python3_is_missing(tmp_path):
    """'Cannot verify' is a BLOCK for a merge (round-1 A2). The wrapper exited 0 here,
    so the ONE fail-closed predicate had a fail-OPEN path at the system boundary."""
    env = {
        **os.environ,
        "PATH": str(_bin_without_python3(tmp_path)),
        "SIBYL_HOOK_BLOCKS_LOG": str(tmp_path / "hook_blocks.log"),
    }
    env.pop("SIBYL_ACTION_PREDICATES_DISABLE", None)
    res = _run_prefilter({"tool_name": "Bash", "tool_input": {"command": "gh pr merge 2112"}}, env)
    assert res.returncode == 2, res.stderr
    assert "python3 is not on PATH" in res.stderr
    rec = _blocks(tmp_path)[-1]
    assert rec["predicate"] == "merge:prefilter_no_python3" and rec["outcome"] == "blocked"
    # safe-merge is the same action under another name.
    res = _run_prefilter(
        {"tool_name": "Bash", "tool_input": {"command": "just safe-merge 2112"}}, env
    )
    assert res.returncode == 2, res.stderr
    # The deliberate bypass still works without an interpreter.
    res = _run_prefilter(
        {"tool_name": "Bash", "tool_input": {"command": "gh pr merge 2112"}},
        {**env, "SIBYL_ACTION_PREDICATES_DISABLE": "1"},
    )
    assert res.returncode == 0, res.stderr


def test_prefilter_logs_its_own_fail_open_when_python3_is_missing(tmp_path):
    """A non-merge token with no interpreter still fails OPEN — but no longer
    SILENTLY: the row comes from the bash-only appender."""
    env = {
        **os.environ,
        "PATH": str(_bin_without_python3(tmp_path)),
        "SIBYL_HOOK_BLOCKS_LOG": str(tmp_path / "hook_blocks.log"),
    }
    env.pop("SIBYL_ACTION_PREDICATES_DISABLE", None)
    res = _run_prefilter(
        {"tool_name": "Bash", "tool_input": {"command": "ssh gmk systemctl stop x"}}, env
    )
    assert res.returncode == 0, res.stderr
    rec = _blocks(tmp_path)[-1]
    assert rec["hook"] == "action_predicates"
    assert rec["predicate"] == "hook_error" and rec["outcome"] == "fail_open"
    assert "python3 not on PATH" in rec["command"]


# R17 — a SUBAGENT resolves its OWN transcript, so absence there is not evidence


_FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _subagent_payload(command: str, transcript: Path) -> dict:
    payload = json.loads((_FIXTURES / "hook_payload_subagent_pretooluse.json").read_text())
    payload["tool_input"] = {"command": command}
    payload["transcript_path"] = str(transcript)
    return payload


@pytest.mark.parametrize(
    "command,predicate",
    [
        ("gh issue create --title x", "issue:subagent_context"),
        ("ssh gmk 'systemctl stop sibyl-dashboard'", "systemctl:subagent_context"),
    ],
)
def test_subagent_context_fails_open_with_a_row(tmp_path, command, predicate):
    """The coordinator's duplicate search / gmk read lives in the PARENT's transcript.
    A subagent that resolves its own history sees none of it, and a hard block on a
    delegation this repo uses is a false BLOCK — the noisy direction."""
    payload = _subagent_payload(command, _FIXTURES / "subagent_transcript.jsonl")
    res = _run("", tmp_path, raw=json.dumps(payload))
    assert res.returncode == 0, res.stderr
    assert "subagent_context" in res.stderr and "failing OPEN" in res.stderr
    rec = _blocks(tmp_path)[-1]
    assert rec["predicate"] == predicate and rec["outcome"] == "fail_open"


def test_a_main_loop_transcript_with_the_same_content_still_blocks(tmp_path):
    """The contrast that makes the previous test mean something: identical history,
    isSidechain absent ⇒ a normal session ⇒ the predicate applies."""
    t = _transcript(tmp_path, ["git status --short"])
    payload = _subagent_payload("gh issue create --title x", t)
    assert _run("", tmp_path, raw=json.dumps(payload)).returncode == 2


def test_the_current_tool_use_id_cannot_satisfy_its_own_predicate(tmp_path):
    """`recent_tool_uses` dropped the id, so a transcript that already carries the
    call being gated let that call count as its own prior search (R17)."""
    t = _transcript(tmp_path, ['gh issue list --search "dup" && gh issue create --title x'])
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "gh issue create --title x"},
        "transcript_path": str(t),
        "tool_use_id": "t0",  # the id _transcript gave that very call
    }
    assert _run("", tmp_path, raw=json.dumps(payload)).returncode == 2
    # The same transcript WITHOUT claiming that call as the current one licenses it.
    del payload["tool_use_id"]
    assert _run("", tmp_path, raw=json.dumps(payload)).returncode == 0


def test_settings_registers_the_prefilter_not_the_python_hook():
    settings = json.loads((_SCRIPTS.parent / ".claude" / "settings.json").read_text())
    bash_cmds = [
        h["command"]
        for grp in settings["hooks"]["PreToolUse"]
        if grp.get("matcher") == "Bash"
        for h in grp["hooks"]
    ]
    assert any(c.endswith("/scripts/_claude_action_predicates.sh") for c in bash_cmds)
    assert not any(c.endswith("_claude_action_predicates.py") for c in bash_cmds)
    assert os.access(_PREFILTER, os.X_OK)


def test_unparseable_payload_is_logged_as_an_instrument_failure(tmp_path):
    """A malformed payload is ABSENT, not fatal — a row, and no traceback.

    It used to raise out of ``read_payload`` into ``run_fail_open``, which
    recorded the exception's message and DISCARDED the input; the row now names
    the channel and carries an excerpt, so the sender can be identified.
    """
    res = _run("", tmp_path, raw="{not json")
    assert res.returncode == 0
    assert "Traceback" not in res.stderr
    rec = _blocks(tmp_path)[-1]
    assert rec["predicate"] == "hook_error" and rec["outcome"] == "fail_open"
    assert rec["hook"] == "action_predicates"
    assert "unparseable payload on stdin" in rec["command"]
    assert "{not json" in rec["command"]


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
        ["ssh gmk systemctl status sibyl-dashboard.timer"] + [f"echo {i}" for i in range(8)],
    )
    assert (
        _run(
            "ssh gmk 'sudo systemctl disable --now sibyl-dashboard.timer'", tmp_path, transcript=t
        ).returncode
        == 0
    )


# R9 — the unit TYPE is part of the identity


def test_reading_a_service_does_not_license_mutating_the_timer(tmp_path):
    """`_unit_stem` stripped every type suffix, so `status foo.service` licensed
    `stop foo.timer` — two different units."""
    t = _transcript(tmp_path, ["ssh gmk systemctl status sibyl-dashboard.service"])
    res = _run("ssh gmk 'systemctl stop sibyl-dashboard.timer'", tmp_path, transcript=t)
    assert res.returncode == 2, res.stderr
    assert _blocks(tmp_path)[-1]["predicate"] == "systemctl:stop:sibyl-dashboard.timer"
    # The same TYPE is licensed, and a bare name is systemd's own `.service`.
    assert (
        _run("ssh gmk 'systemctl stop sibyl-dashboard.service'", tmp_path, transcript=t).returncode
        == 0
    )
    assert _run("ssh gmk 'systemctl stop sibyl-dashboard'", tmp_path, transcript=t).returncode == 0


def test_quoted_unit_after_dash_H_gmk_is_read_from_the_unmasked_command(tmp_path):
    """`_systemctl_calls` ran on MASKED text, so a quoted unit was blanked away."""
    t = _transcript(tmp_path, ["git status"])
    res = _run("systemctl -H gmk stop 'sibyl-dashboard.service'", tmp_path, transcript=t)
    assert res.returncode == 2, res.stderr
    assert _blocks(tmp_path)[-1]["predicate"] == "systemctl:stop:sibyl-dashboard.service"


def test_attached_dash_H_host_form_is_gated(tmp_path):
    t = _transcript(tmp_path, ["git status"])
    assert _run("systemctl -Hgmk stop sibyl-dashboard", tmp_path, transcript=t).returncode == 2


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
    assert _run("ssh otherhost 'systemctl stop x'", tmp_path, transcript=t).returncode == 0
    assert _run("systemctl -H otherhost stop x", tmp_path, transcript=t).returncode == 0


# A9 — verbs, ssh forms, -H gmk, quoted units, host-bound evidence, templated instances


@pytest.mark.parametrize(
    "verb",
    [
        "restart",
        "reload",
        "try-restart",
        "reload-or-restart",
        "mask",
        "unmask",
        "kill",
        "stop",
        "start",
        "enable",
        "disable",
    ],
)
def test_every_mutating_verb_is_gated_over_ssh_gmk(tmp_path, verb):
    t = _transcript(tmp_path, ["git status"])
    res = _run(f"ssh gmk 'systemctl --user {verb} sibyl-dashboard'", tmp_path, transcript=t)
    assert res.returncode == 2, (verb, res.stderr)
    assert _blocks(tmp_path)[-1]["predicate"] == f"systemctl:{verb}:sibyl-dashboard"


@pytest.mark.parametrize(
    "cmd",
    [
        "ssh -i ~/.ssh/k gmk 'systemctl restart x'",
        "ssh -p 2222 gmk 'systemctl stop x'",
        "ssh -o StrictHostKeyChecking=no dro@gmk-ts 'sudo systemctl mask x'",
        "ssh -i ~/.ssh/gmk_key -t gmk sudo systemctl stop x",
        "ssh gmk-ts systemctl stop x",
        "ssh gmk -- systemctl stop x",
        "systemctl -H gmk stop x",
        "systemctl --host=gmk reload x",
        "systemctl --host gmk-ts --user stop x",
        "sudo systemctl -H dro@gmk stop x",
        "true && ssh gmk systemctl stop x",
        "echo pre; ssh gmk 'systemctl stop x'",
    ],
)
def test_ssh_option_forms_and_dash_H_gmk_are_gated(tmp_path, cmd):
    t = _transcript(tmp_path, ["git status"])
    res = _run(cmd, tmp_path, transcript=t)
    assert res.returncode == 2, (cmd, res.stderr)
    assert "systemctl predicate failed" in res.stderr


def test_quoted_unit_inside_the_remote_command_is_parsed(tmp_path):
    t = _transcript(tmp_path, ["git status"])
    cmd = "ssh gmk \"systemctl --user stop 'sibyl-dashboard.service'\""
    res = _run(cmd, tmp_path, transcript=t)
    assert res.returncode == 2, res.stderr
    assert _blocks(tmp_path)[-1]["predicate"] == "systemctl:stop:sibyl-dashboard.service"
    # And the quoted unit is matched by a prior read of the same unit.
    t2 = _transcript(tmp_path, ["ssh gmk systemctl status sibyl-dashboard"], name="t2.jsonl")
    assert _run(cmd, tmp_path, transcript=t2).returncode == 0


def test_laptop_read_does_not_license_a_gmk_mutation(tmp_path):
    t = _transcript(tmp_path, ["systemctl status sibyl-dashboard", "systemctl is-active x"])
    res = _run("ssh gmk systemctl stop sibyl-dashboard", tmp_path, transcript=t)
    assert res.returncode == 2, res.stderr
    assert "laptop" in res.stderr
    res = _run("systemctl -H gmk stop x", tmp_path, transcript=t)
    assert res.returncode == 2, res.stderr
    # The same reads ON gmk do license it — in either gmk form.
    t2 = _transcript(
        tmp_path,
        ["systemctl -H gmk status sibyl-dashboard", "ssh gmk 'systemctl is-active x'"],
        name="t2.jsonl",
    )
    assert _run("ssh gmk systemctl stop sibyl-dashboard", tmp_path, transcript=t2).returncode == 0
    assert _run("systemctl -H gmk stop x", tmp_path, transcript=t2).returncode == 0


def test_same_command_read_must_be_on_gmk_too(tmp_path):
    t = _transcript(tmp_path, ["git status"])
    # A laptop read joined by && to a gmk mutation is not evidence.
    res = _run("systemctl status x && ssh gmk systemctl stop x", tmp_path, transcript=t)
    assert res.returncode == 2, res.stderr
    res = _run("systemctl status x && systemctl -H gmk stop x", tmp_path, transcript=t)
    assert res.returncode == 2, res.stderr
    assert (
        _run(
            "systemctl -H gmk is-active x && systemctl -H gmk stop x", tmp_path, transcript=t
        ).returncode
        == 0
    )


def test_templated_unit_read_is_instance_specific(tmp_path):
    t = _transcript(tmp_path, ["ssh gmk systemctl status sibyl-strat@foo.service"])
    assert _run("ssh gmk 'systemctl stop sibyl-strat@foo'", tmp_path, transcript=t).returncode == 0
    res = _run("ssh gmk 'systemctl stop sibyl-strat@bar'", tmp_path, transcript=t)
    assert res.returncode == 2, res.stderr
    t2 = _transcript(tmp_path, ["ssh gmk systemctl status sibyl-strat@"], name="t2.jsonl")
    assert _run("ssh gmk 'systemctl stop sibyl-strat@foo'", tmp_path, transcript=t2).returncode == 2


def test_unit_prefix_read_does_not_license_a_longer_unit_name(tmp_path):
    t = _transcript(tmp_path, ["ssh gmk systemctl status sibyl-dashboard"])
    res = _run("ssh gmk 'systemctl stop sibyl-dashboard-extra'", tmp_path, transcript=t)
    assert res.returncode == 2, res.stderr
    assert _run("ssh gmk 'systemctl stop sibyl-dashboard'", tmp_path, transcript=t).returncode == 0


# A11 — same-string read counts only when joined by &&


def test_same_command_read_joined_by_anything_but_and_and_does_not_count(tmp_path):
    """R10 reverses round 1's 'a single | is allowed': the read must be a full simple
    command joined DIRECTLY by &&. A `|` makes the exit status the pipeline's last
    command, and a single `&` backgrounds the read — neither is 'I looked at it'."""
    t = _transcript(tmp_path, ["git status"])
    for cmd in (
        "ssh gmk 'systemctl is-active x; systemctl stop x'",
        "ssh gmk 'systemctl is-active x || systemctl stop x'",
        "ssh gmk 'systemctl is-active x && echo ok; systemctl stop x'",
        "ssh gmk 'systemctl is-active x | grep -q active && systemctl stop x'",
        "ssh gmk 'systemctl is-active x | tee /tmp/log && systemctl stop x'",
        "ssh gmk 'systemctl is-active x & systemctl stop x'",
    ):
        res = _run(cmd, tmp_path, transcript=t)
        assert res.returncode == 2, (cmd, res.stderr)
    # && directly, and && through a transparent wrapper, both count.
    for cmd in (
        "ssh gmk 'systemctl is-active x && systemctl stop x'",
        "ssh gmk 'systemctl is-active x && sudo systemctl stop x'",
    ):
        assert _run(cmd, tmp_path, transcript=t).returncode == 0, cmd


def test_systemctl_lookback_counts_bash_calls_only(tmp_path):
    reads = [("Read", {"file_path": f"/x/{i}.py"}) for i in range(30)]
    t = _transcript(
        tmp_path,
        ["ssh gmk systemctl status sibyl-dashboard", *reads, *[f"echo {i}" for i in range(8)]],
    )
    assert _run("ssh gmk 'systemctl stop sibyl-dashboard'", tmp_path, transcript=t).returncode == 0


# A10 — command-position anchoring; quoted strings never match


def test_matchers_ignore_quoted_strings(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", _verdict("HOLD", HEAD))]))
    t = _transcript(tmp_path, ["git status"])
    for cmd in (
        'grep -rn "gh pr merge" scripts/',
        "printf '%s\\n' 'ssh gmk systemctl stop sibyl-dashboard'",
        'echo "just safe-merge 2112"',
        "git commit -m 'gh pr merge 2112 --auto'",
    ):
        res = _run(cmd, tmp_path, transcript=t, bin_dir=bin_dir)
        assert res.returncode == 0, (cmd, res.stderr)
    assert _blocks(tmp_path) == []
    assert not (tmp_path / "gh_calls.log").exists()


@pytest.mark.parametrize(
    "cmd",
    [
        "echo x; gh pr merge 2112",
        "true && gh pr merge 2112 --squash",
        "echo $(gh pr merge 2112)",
        "GH_TOKEN=x gh pr merge 2112",
        "sudo -u dro gh pr merge 2112",
        "if true; then gh pr merge 2112; fi",
        "cd /tmp\ngh pr merge 2112",
    ],
)
def test_merge_at_command_position_is_matched(fake_gh, tmp_path, cmd):
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", _verdict("HOLD", HEAD))]))
    res = _run(cmd, tmp_path, bin_dir=bin_dir)
    assert res.returncode == 2, (cmd, res.stderr)


# R4/R5/R6/R21 — normalisation, transparent wrappers, unmasked inner text


@pytest.mark.parametrize(
    "cmd",
    [
        "gh pr \\\nmerge 2112",  # line continuation between the words
        "gh pr merge$(echo 2112)",  # glued substitution — no space before the target
        "env X=1 gh pr merge 2112",
        "env -i PATH=/bin gh pr merge 2112",
        "command -- gh pr merge 2112",
        "xargs gh pr merge 2112",
        "nohup gh pr merge 2112",
        "time gh pr merge 2112",
        "timeout 30 gh pr merge 2112",
        "/usr/bin/gh pr merge 2112",
        "./bin/gh pr merge 2112",
        'bash -c "$(gh pr merge 2112)"',
        "bash -c 'gh pr merge 2112'",
        "eval 'gh pr merge 2112'",
        "sh -lc 'gh pr merge 2112'",
        "echo x && `gh pr merge 2112`",
    ],
    ids=lambda c: c.replace("\n", "<LF>"),
)
def test_merge_evasions_are_all_gated(fake_gh, tmp_path, cmd):
    """Each of these reached `gh pr merge` while defeating one or both layers."""
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", _verdict("HOLD", HEAD))]))
    res = _run(cmd, tmp_path, bin_dir=bin_dir)
    assert res.returncode == 2, (cmd, res.stdout, res.stderr)
    assert "merge predicate failed" in res.stderr


def test_a_quoted_pr_target_resolves_instead_of_being_rejected(fake_gh, tmp_path):
    """R21: the target was masked to blanks and then read as 'no explicit target'."""
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", _verdict("MERGEABLE", HEAD))]))
    res = _run(f'gh pr merge "2112" {PIN}', tmp_path, bin_dir=bin_dir)
    assert res.returncode == 0, res.stderr
    assert (tmp_path / "gh_calls.log").read_text().splitlines()[-1].startswith("pr view 2112 ")


def test_one_merge_seen_in_two_regions_calls_the_oracle_once(fake_gh, tmp_path):
    """`$(gh pr merge 5)` is both the top level and the substitution's inside."""
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", _verdict("MERGEABLE", HEAD))]))
    res = _run(f"$(gh pr merge 2112 {PIN})", tmp_path, bin_dir=bin_dir)
    assert res.returncode == 0, res.stderr
    assert len((tmp_path / "gh_calls.log").read_text().splitlines()) == 1


# R7 — a heredoc body is DATA


def test_heredoc_body_is_not_a_command(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", _verdict("HOLD", HEAD))]))
    t = _transcript(tmp_path, ["git status"])
    for cmd in (
        "cat > /tmp/notes.md <<'EOF'\nRun gh pr merge 2112 when the panel returns.\nEOF",
        "cat <<EOF\ngh issue create --title x\nssh gmk systemctl stop sibyl-dashboard\nEOF",
        "cat <<-EOF\n\tgh pr merge 2112\n\tEOF",
    ):
        res = _run(cmd, tmp_path, transcript=t, bin_dir=bin_dir)
        assert res.returncode == 0, (cmd, res.stderr)
    assert _blocks(tmp_path) == []
    assert not (tmp_path / "gh_calls.log").exists()
    # A real command BEFORE the heredoc is still gated.
    res = _run("gh pr merge 2112 && cat <<'EOF'\ngh pr merge 9999\nEOF", tmp_path, bin_dir=bin_dir)
    assert res.returncode == 2, res.stderr


# R8 — ssh option values that are QUOTED


@pytest.mark.parametrize(
    "cmd",
    [
        "ssh -o \"BatchMode=yes\" gmk 'systemctl stop sibyl-dashboard'",
        "ssh -o 'StrictHostKeyChecking=no' gmk 'systemctl stop sibyl-dashboard'",
        "ssh -i \"/path with space/key\" gmk 'systemctl stop sibyl-dashboard'",
        'ssh -p "2222" -o "BatchMode=yes" gmk "systemctl stop sibyl-dashboard"',
    ],
)
def test_quoted_ssh_option_values_do_not_drop_the_remote_region(tmp_path, cmd):
    """The `\\S+` split saw a masked quoted value as three tokens, so the `i += 2`
    option skip landed on the closing quote and the whole region was dropped."""
    t = _transcript(tmp_path, ["git status"])
    res = _run(cmd, tmp_path, transcript=t)
    assert res.returncode == 2, (cmd, res.stderr)
    assert _blocks(tmp_path)[-1]["predicate"] == "systemctl:stop:sibyl-dashboard"


def test_wrapped_and_nested_gmk_mutations_are_gated(tmp_path):
    t = _transcript(tmp_path, ["git status"])
    for cmd in (
        "bash -c 'ssh gmk systemctl stop sibyl-dashboard'",
        "timeout 60 ssh gmk 'systemctl stop sibyl-dashboard'",
        "nohup ssh gmk systemctl stop sibyl-dashboard",
    ):
        res = _run(cmd, tmp_path, transcript=t)
        assert res.returncode == 2, (cmd, res.stderr)


def test_mask_quoted_and_ssh_regions_helpers():
    sys.path.insert(0, str(_SCRIPTS))
    import _claude_action_predicates as ap

    assert ap.mask_quoted('a \'b c\' "d\\"e" f') == "a '   ' \"    \" f"
    assert ap.mask_quoted("x 'unbalanced") == "x '          "
    regions = ap.ssh_remote_regions("ssh -i ~/.ssh/gmk_key gmk 'systemctl stop x' && echo 'done'")
    assert regions == [(27, "systemctl stop x")]
    assert (
        ap.ssh_remote_regions("ssh gmk systemctl stop x && echo done")[0][1] == "systemctl stop x "
    )
    assert ap.ssh_remote_regions("ssh other 'systemctl stop x'") == []
    calls = ap.gmk_systemctl_calls(
        "ssh gmk 'systemctl is-active a && sudo systemctl stop a.service'"
    )
    assert [(c.verb, c.unit_id, c.mutating) for c in calls] == [
        ("is-active", "a.service", False),
        ("stop", "a.service", True),
    ]
    assert ap.canonical_unit("sibyl-strat@foo") == "sibyl-strat@foo.service"
    assert ap.canonical_unit("'sibyl-dashboard.timer'") == "sibyl-dashboard.timer"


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
    assert res.returncode == 0
    assert "Traceback" not in res.stderr


def test_other_tools_ignored(tmp_path):
    payload = {"tool_name": "Write", "tool_input": {"command": "gh issue create"}}
    res = subprocess.run(
        [sys.executable, str(_HOOK)], input=json.dumps(payload), capture_output=True, text=True
    )
    assert res.returncode == 0


# ── panel round 3 ───────────────────────────────────────────────────
#
# One case per finding the adjudicator verified BY RUNNING the shipped module
# (`scratchpad/repro.py`). Each was a real hole or a real false block on
# af4bcc096; the case is written so it fails on that revision and passes here.


def _ap():
    sys.path.insert(0, str(_SCRIPTS))
    import _claude_action_predicates as ap

    return ap


# T1 — the `&&` join check read the RAW command while the offsets came from the
# NORMALISED one, so the hook false-blocked the remedy its own banner prints.


def test_t1_the_and_join_survives_a_line_continuation(tmp_path):
    """`ssh gmk 'systemctl is-active X && \\<LF> systemctl stop X'` — the multi-line
    form of the exact command `check_systemctl`'s banner tells the agent to run."""
    ap = _ap()
    cmd = "ssh gmk 'systemctl is-active foo.service && \\\n systemctl stop foo.service'"
    calls = ap.gmk_systemctl_calls(cmd)
    mut = next(c for c in calls if c.mutating)
    assert ap._read_before_in_same_command(cmd, calls, mut) is True
    # End to end. The transcript holds one UNRELATED call — enough that the T14
    # `empty_transcript` fail-open cannot fire, so ONLY the same-command read can
    # license this mutation.
    t = _transcript(tmp_path, ["git status --short"])
    assert _run(cmd, tmp_path, transcript=t).returncode == 0
    # and the guard still holds — a `;` join is not a read-then-mutate
    semi = "ssh gmk 'systemctl is-active foo.service ; \\\n systemctl stop foo.service'"
    assert _run(semi, tmp_path, transcript=t).returncode == 2


# T2 — a JSON-escaped TAB is a word separator under bash's default IFS, and the
# shell pre-filter's class did not admit it: no grep hit, exit 0, no Python, no row.


@pytest.mark.parametrize(
    "cmd",
    ["gh\tpr\tmerge 5", "gh\tissue\tcreate -t x", "gh\rpr\rmerge 5"],
    ids=["tab-merge", "tab-issue", "cr-merge"],
)
def test_t2_prefilter_matches_a_tab_separated_command(tmp_path, cmd):
    bin_dir, marker = _fake_python3(tmp_path, "cat >/dev/null; exit 0")
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
    payload = {"tool_name": "Bash", "tool_input": {"command": cmd}}
    assert "\\t" in json.dumps(payload) or "\\r" in json.dumps(payload)
    res = _run_prefilter(payload, env)
    assert res.returncode == 0, res.stderr
    assert marker.exists(), cmd


def test_t2_a_tab_separated_merge_is_gated_end_to_end(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", _verdict("HOLD", HEAD))]))
    res = _run("gh\tpr\tmerge 2112", tmp_path, bin_dir=bin_dir)
    assert res.returncode == 2, res.stderr


# T3 — `<<<` is a HERESTRING, not a heredoc. `_HEREDOC` matched at its second `<`
# and blanked everything after it, so every predicate went blind for the rest of
# the command.


def test_t3_a_herestring_does_not_blank_the_rest_of_the_command(fake_gh, tmp_path):
    ap = _ap()
    cmd = f": <<<Z\ngh pr merge 2112 {PIN}"
    assert "gh pr merge" in ap.strip_heredocs(cmd)
    assert ap._merge_matches(ap.scan_regions(cmd))
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", _verdict("HOLD", HEAD))]))
    assert _run(cmd, tmp_path, bin_dir=bin_dir).returncode == 2


# T4 — a QUOTED value in a wrapper or a `VAR=` prefix aborted `_CMD_POS` on the
# masked text, so the whole anchor failed and the merge was ungated.


@pytest.mark.parametrize(
    "cmd",
    [
        'env FOO="a b" gh pr merge 2112',
        "FOO='a b' gh pr merge 2112",
        'timeout "30" gh pr merge 2112',
        'env A="x y" B="z w" gh pr merge 2112',
    ],
)
def test_t4_a_quoted_wrapper_value_does_not_ungate_the_merge(fake_gh, tmp_path, cmd):
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", _verdict("HOLD", HEAD))]))
    res = _run(cmd, tmp_path, bin_dir=bin_dir)
    assert res.returncode == 2, (cmd, res.stderr)
    assert "merge predicate failed" in res.stderr


# T5 — `opts` was read from the MASKED text, so a quoted `-H "gmk"` host was blank
# and the call was not recognised as running on gmk at all.


@pytest.mark.parametrize(
    "cmd",
    [
        'systemctl -H "gmk" stop sibyl-dashboard.service',
        "systemctl -H 'gmk-ts' stop sibyl-dashboard.service",
        'systemctl --host="gmk" stop sibyl-dashboard.service',
    ],
)
def test_t5_a_quoted_gmk_host_is_still_gated(tmp_path, cmd):
    t = _transcript(tmp_path, ["git status"])
    res = _run(cmd, tmp_path, transcript=t)
    assert res.returncode == 2, (cmd, res.stderr)
    assert _blocks(tmp_path)[-1]["predicate"] == "systemctl:stop:sibyl-dashboard.service"


# T6 — `--match-head-commit` was COUNTED on the raw arguments, so a mention inside
# a quoted `-b` body counted as a second flag and a correctly-pinned merge blocked.


def test_t6_the_flag_is_counted_on_the_masked_arguments(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", _verdict("MERGEABLE", HEAD))]))
    cmd = f'gh pr merge 2112 -b "explains --match-head-commit here" {PIN}'
    res = _run(cmd, tmp_path, bin_dir=bin_dir)
    assert res.returncode == 0, res.stderr
    # A REAL second flag still blocks — the count did not simply get looser.
    res = _run(f"gh pr merge 2112 {PIN} {PIN}", tmp_path, bin_dir=bin_dir)
    _assert_merge_block(res, tmp_path, "merge:missing_match_head")
    assert "carries 2 --match-head-commit flags" in res.stderr


# T7 — `_CMD_POS` had no `else` and no `{` anchor.


@pytest.mark.parametrize(
    "cmd",
    [
        "if false; then echo 1; else ssh gmk systemctl stop sibyl-dashboard; fi",
        "{ ssh gmk systemctl stop sibyl-dashboard; }",
    ],
)
def test_t7_else_and_brace_are_command_positions(tmp_path, cmd):
    t = _transcript(tmp_path, ["git status"])
    assert _run(cmd, tmp_path, transcript=t).returncode == 2, cmd


def test_t7_a_merge_after_else_is_gated(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", _verdict("HOLD", HEAD))]))
    cmd = "if false; then echo 1; else gh pr merge 2112; fi"
    assert _run(cmd, tmp_path, bin_dir=bin_dir).returncode == 2


# T8 — `<<\EOF` was not a heredoc at all (false block), and `line.strip()` accepted
# an INDENTED terminator bash would not, ending the blanking early (false block).


@pytest.mark.parametrize(
    "cmd",
    [
        "cat >> f <<\\EOF\ngh pr merge 2112\nEOF\n",
        "cat >> f <<EOF\n  EOF\ngh pr merge 2112\nEOF\n",
        "cat >> f <<\\EOF\nssh gmk systemctl stop sibyl-dashboard\nEOF\n",
    ],
)
def test_t8_backslash_tag_and_indented_terminators_are_heredoc_bodies(tmp_path, cmd):
    t = _transcript(tmp_path, ["git status"])
    res = _run(cmd, tmp_path, transcript=t)
    assert res.returncode == 0, (cmd, res.stderr)
    assert _blocks(tmp_path) == []


def test_t8_a_tab_indented_terminator_still_ends_a_dash_heredoc(fake_gh, tmp_path):
    """`<<-` is the ONE form where bash strips leading whitespace, and TABS only —
    so a command after a tab-indented terminator is live again."""
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", _verdict("HOLD", HEAD))]))
    cmd = "cat <<-EOF\n\tdata\n\tEOF\ngh pr merge 2112"
    assert _run(cmd, tmp_path, bin_dir=bin_dir).returncode == 2


# T9 — an UNMATCHED opening fence left the text after it countable, contra
# "OUTSIDE every fence".


def test_t9_a_marker_after_an_unterminated_fence_does_not_count():
    ap = _ap()
    body = "text\n```\nnot closed\n\n" + _verdict("MERGEABLE", HEAD)
    assert ap.record_verdict(body) is None
    # a properly CLOSED fence before the marker is still fine
    ok = "text\n```\nfenced\n```\n\n" + _verdict("MERGEABLE", HEAD)
    assert ap.record_verdict(ok) == ("MERGEABLE", HEAD)


def test_t9_an_unterminated_fence_blocks_the_merge_end_to_end(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    body = "review\n```\nexample\n\n" + _verdict("MERGEABLE", HEAD)
    set_resp(_pr([("2026-09-09T10:00:00Z", body)]))
    res = _run(f"gh pr merge 2112 {PIN}", tmp_path, bin_dir=bin_dir)
    _assert_merge_block(res, tmp_path, "merge:panel_verdict_for_head")


# T10 — the record-ordering contract named keys the oracle never returns. It now
# orders on `createdAt` and DISTRUSTS a record gh flags as edited.


def test_t10_record_order_keys_are_only_what_gh_returns():
    ap = _ap()
    assert ap._RECORD_TS_KEYS == ("createdAt",)
    assert ap._record_ts({"createdAt": "2026-09-09T10:00:00Z"}) == "2026-09-09T10:00:00Z"
    # a dead key contributes nothing — it is not silently re-admitted
    assert ap._record_ts({"updatedAt": "2030-01-01T00:00:00Z"}) == ""


def test_t10_an_edited_record_is_skipped_not_counted(fake_gh, tmp_path):
    """gh reports THAT a comment was edited (`includesCreatedEdit`) and never WHEN,
    so an edited record cannot be ordered against a later one — it is distrusted."""
    bin_dir, set_resp = fake_gh
    data = _pr([("2026-09-09T10:00:00Z", _verdict("MERGEABLE", HEAD))])
    data["comments"][0]["includesCreatedEdit"] = True
    set_resp(data)
    res = _run(f"gh pr merge 2112 {PIN}", tmp_path, bin_dir=bin_dir)
    _assert_merge_block(res, tmp_path, "merge:panel_verdict_for_head")
    assert "1 skipped as edited" in res.stderr
    # the same record, unedited, passes
    data["comments"][0]["includesCreatedEdit"] = False
    set_resp(data)
    assert _run(f"gh pr merge 2112 {PIN}", tmp_path, bin_dir=bin_dir).returncode == 0


# T12/O3 — the REST surface of the same action. The banner no longer claims the
# merge action is impossible, only that the CLI path is blocked.


@pytest.mark.parametrize(
    "cmd",
    [
        "gh api -X PUT repos/sibyl-o/sibyl/pulls/2112/merge",
        "gh api --method PUT repos/sibyl-o/sibyl/pulls/2112/merge -f merge_method=squash",
        "gh api -XPUT repos/sibyl-o/sibyl/pulls/2112/merge",
    ],
)
def test_t12_a_gh_api_merge_write_is_blocked(tmp_path, cmd):
    res = _run(cmd, tmp_path)
    assert res.returncode == 2, (cmd, res.stderr)
    assert _blocks(tmp_path)[-1]["predicate"] == "merge:rest_api"


def test_t12_a_gh_api_merge_read_is_not_blocked(tmp_path):
    """A bare GET on the same path only ASKS whether a PR is merged."""
    res = _run("gh api repos/sibyl-o/sibyl/pulls/2112/merge", tmp_path)
    assert res.returncode == 0, res.stderr
    assert _blocks(tmp_path) == []


def test_t12_the_prefilter_routes_a_rest_merge_to_python(tmp_path):
    bin_dir, marker = _fake_python3(tmp_path, "cat >/dev/null; exit 0")
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
    cmd = "gh api -X PUT repos/sibyl-o/sibyl/pulls/2112/merge"
    assert (
        _run_prefilter({"tool_name": "Bash", "tool_input": {"command": cmd}}, env).returncode == 0
    )
    assert marker.exists()


def test_t12_the_block_banner_scopes_its_claim_to_the_cli_path(fake_gh, tmp_path):
    """The banner is printed to the agent at the exact moment it is motivated to
    find another route; "makes that impossible" was false and an invitation."""
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", _verdict("HOLD", HEAD))]))
    err = _run(f"gh pr merge 2112 {PIN}", tmp_path, bin_dir=bin_dir).stderr
    assert "makes that impossible" not in err
    assert "blocks the CLI path" in err
    assert "MCP server or the GitHub web UI" in err


# T11 — the allowlist ships UNSET and the banner now says where to set it.


def test_t11_the_banner_names_the_variable_and_where_to_set_it(fake_gh, tmp_path):
    bin_dir, set_resp = fake_gh
    set_resp(_pr([("2026-09-09T10:00:00Z", _verdict("HOLD", HEAD))]))
    err = _run(f"gh pr merge 2112 {PIN}", tmp_path, bin_dir=bin_dir).stderr
    assert "SIBYL_PANEL_AUTHORS is read from THIS hook's environment" in err
    assert '.claude/settings.local.json under the top-level "env"' in err
    assert "docs/CI_GATES.md" in err
    # The banner and docs/CI_GATES.md must name the SAME primary location: the
    # banner is all a blocked agent sees. When the doc said settings.local.json
    # and the banner still said settings.json, following the banner did the one
    # thing the doc calls wrong -- and the suite stayed green either way (#2175).
    assert "value to the tracked .claude/settings.json" in err


def test_t11_the_repo_ships_the_allowlist_unset():
    """A value committed here would vouch for whoever it named on every machine."""
    settings = json.loads((_SCRIPTS.parent / ".claude" / "settings.json").read_text())
    assert "SIBYL_PANEL_AUTHORS" not in json.dumps(settings.get("env") or {})


# #2492 — a payload larger than the pipe buffer, with the token EARLY. `printf | grep -q`
# under pipefail: grep exits at the match, printf takes SIGPIPE, the pipeline reads FALSE.

_BIG = "x" * 200_000  # well over a 64 KiB pipe buffer


def _big_command(head: str) -> dict:
    return {
        "tool_name": "Bash",
        "tool_input": {"command": f"{head} && cat <<'EOF'\n{_BIG}\nEOF"},
    }


def test_prefilter_a_large_payload_with_an_early_token_starts_python_cleanly(tmp_path):
    """The prefilter's own grep: a SIGPIPE read as "grep failed (rc=141)", logged a false
    hook_error row, then fell through to Python. Python must start, with no such row."""
    bin_dir, marker = _fake_python3(tmp_path, "cat >/dev/null; exit 0")
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "SIBYL_HOOK_BLOCKS_LOG": str(tmp_path / "hook_blocks.log"),
    }
    res = _run_prefilter(_big_command("gh pr merge 5"), env)
    assert res.returncode == 0, res.stderr
    assert marker.exists()
    assert not [r for r in _blocks(tmp_path) if r.get("predicate") == "hook_error"], _blocks(
        tmp_path
    )


def test_prefilter_blocks_a_merge_in_a_large_payload_when_python3_is_missing(tmp_path):
    """The no-python3 merge check failed OPEN on a large payload: the merge read as absent,
    and the wrapper exited 0. 'Cannot verify' is a BLOCK for a merge."""
    env = {
        **os.environ,
        "PATH": str(_bin_without_python3(tmp_path)),
        "SIBYL_HOOK_BLOCKS_LOG": str(tmp_path / "hook_blocks.log"),
    }
    env.pop("SIBYL_ACTION_PREDICATES_DISABLE", None)
    res = _run_prefilter(_big_command("gh pr merge 2112"), env)
    assert res.returncode == 2, res.stderr
    assert "python3 is not on PATH" in res.stderr
