"""Tests for ``scripts/context_telemetry.py`` — the Step-5 weekly harvester.

Every case drives ``main()`` through fixture files (a consumer never driven is
never tested); the fixtures are constructed, redacted excerpts shaped like the
real Claude Code JSONL (record ``type``, ``message.role``, ``tool_use`` blocks
with ``name``/``input``, ``timestamp``, ``system``/``compact_boundary``) and
the PR #2169 hook logs (``{ts, n_flagged, samples}`` and ``{ts, hook,
predicate, command}``).
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "context_telemetry.py"
SESSION = "11111111-2222-4333-8444-555555555555"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("context_telemetry", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclasses resolve string annotations via sys.modules
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def ct() -> ModuleType:
    return _load()


# ── fixture builders (shapes observed in a real transcript, content redacted) ──


def _user(ts: str, text: str, **extra: Any) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "parentUuid": "p",
        "isSidechain": False,
        "type": "user",
        "message": {"role": "user", "content": text},
        "timestamp": ts,
        "sessionId": SESSION,
        "origin": "user",
        "promptSource": "cli",
    }
    rec.update(extra)
    return rec


def _tool_result(ts: str, tid: str = "toolu_x", content: Any = "ok") -> dict[str, Any]:
    return {
        "parentUuid": "p",
        "isSidechain": False,
        "type": "user",
        "message": {
            "role": "user",
            "content": [{"tool_use_id": tid, "type": "tool_result", "content": content}],
        },
        "timestamp": ts,
        "sessionId": SESSION,
        "toolUseResult": content,
    }


def _bg_stub(tool: str, task: str) -> list[dict[str, Any]]:
    """The live 336-byte tool_result of a panel call that outlived 120 s."""
    return [
        {
            "type": "text",
            "text": f'MCP tool "expert-panel/{tool}" is still running after 120s. It was moved to '
            f"the background as task {task} and keeps running; you'll receive a notification "
            f'with the result when it completes. To stop it, use TaskStop with task_id "{task}".',
        }
    ]


def _notification(task: str, tool: str, result: str) -> str:
    return (
        f"<task-notification>\n<task-id>{task}</task-id>\n<status>completed</status>\n"
        f"<summary>MCP task {task[:-1]} (expert-panel/{tool}) completed.</summary>\n"
        f"<result>\n{result}\n</result>\n</task-notification>"
    )


def _notification_user(ts: str, task: str, tool: str, result: str) -> dict[str, Any]:
    return _user(ts, _notification(task, tool, result))


def _notification_attachment(ts: str, task: str, tool: str, result: str) -> dict[str, Any]:
    """The other live delivery: queued while the model was mid-turn."""
    return {
        "parentUuid": "p",
        "isSidechain": False,
        "attachment": {
            "type": "queued_command",
            "prompt": _notification(task, tool, result),
            "commandMode": "prompt",
            "timestamp": 1789000000000,
        },
        "type": "attachment",
        "uuid": f"att-{task}",
        "timestamp": ts,
        "sessionId": SESSION,
    }


def _assistant(ts: str, blocks: list[dict[str, Any]], sidechain: bool = False) -> dict[str, Any]:
    return {
        "parentUuid": "p",
        "isSidechain": sidechain,
        "type": "assistant",
        "message": {"role": "assistant", "content": blocks},
        "timestamp": ts,
        "sessionId": SESSION,
    }


def _tool_use(name: str, inp: dict[str, Any], tid: str = "toolu_x") -> dict[str, Any]:
    return {"type": "tool_use", "id": tid, "name": name, "input": inp}


def _compact(ts: str) -> dict[str, Any]:
    return {
        "parentUuid": None,
        "isSidechain": False,
        "type": "system",
        "subtype": "compact_boundary",
        "content": "Conversation compacted",
        "level": "info",
        "compactMetadata": {"trigger": "auto", "preTokens": 1000000, "postTokens": 30000},
        "timestamp": ts,
        "sessionId": SESSION,
    }


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


PANEL_INPUT = {"pr_number": 1, "diff": "x" * 3000, "question": "review this"}  # ~3 KB
PANEL_RESULT = "## External Code Reviews\n" + "r" * 2000  # the parent call's result body
SUB_PANEL_INPUT = {"question": "q"}
SUB_PANEL_RESULT = "## External Consultation\n" + "s" * 1000
GMK_PROBE = "ssh gmk 'systemctl is-active sibyl-dashboard.service'"


def _fixture_transcript() -> list[dict[str, Any]]:
    """Operator at 14:00, a typed slash command at 14:10 (counts), operator at
    14:50; 1 compaction, 1 gmk probe, 1 panel call (~3 KB), 1 Agent call, one
    [UNVERIFIED] — plus the records that must NOT count: a tool_result, isMeta
    turns, a compact summary, a slash-command echo, a task notification, an
    interrupt, empty content, and a Bash call that is ssh-gmk but not a probe.

    op_min = 40 is the only value consistent with all three rules at once:
    engaged gaps 10 + min(40, 30) = 40; a plain span would read 50; dropping the
    slash command would read 30; counting any harness turn would exceed 40.
    """
    return [
        _user("2026-09-08T14:00:00.000Z", "Build the harvester."),
        _user(
            "2026-09-08T14:10:00.000Z",
            "<command-name>/compact</command-name>\n<command-message>compact</command-message>",
        ),
        _assistant("2026-09-08T14:01:00.000Z", [_tool_use("Bash", {"command": GMK_PROBE})]),
        _tool_result("2026-09-08T14:01:05.000Z"),
        _assistant(
            "2026-09-08T14:02:00.000Z",
            [_tool_use("Bash", {"command": "ssh gmk 'ls /home/dro/rice/sibyl'"})],
        ),
        _tool_result("2026-09-08T14:02:05.000Z"),
        _assistant(
            "2026-09-08T14:05:00.000Z",
            [_tool_use("mcp__expert-panel__panel_review", PANEL_INPUT, tid="toolu_panel")],
        ),
        _tool_result(
            "2026-09-08T14:06:00.000Z", "toolu_panel", [{"type": "text", "text": PANEL_RESULT}]
        ),
        _assistant(
            "2026-09-08T14:07:00.000Z",
            [_tool_use("mcp__expert-panel__panel_status", {}, tid="toolu_status")],
        ),
        _tool_result("2026-09-08T14:07:05.000Z", "toolu_status", "providers: 7 configured"),
        _assistant(
            "2026-09-08T14:10:00.000Z",
            [_tool_use("Agent", {"description": "explore", "prompt": "look around"})],
        ),
        _compact("2026-09-08T14:20:00.000Z"),
        _user(
            "2026-09-08T14:20:01.000Z",
            "This session is being continued from a previous conversation…",
            isCompactSummary=True,
        ),
        _user("2026-09-08T14:20:02.000Z", "<system-reminder>meta</system-reminder>", isMeta=True),
        _assistant(
            "2026-09-08T14:30:00.000Z",
            [
                {
                    "type": "text",
                    "text": "The unit is active [UNVERIFIED] — I did not run systemctl.",
                }
            ],
        ),
        _user("2026-09-08T14:50:00.000Z", "Thanks, continue."),
        _assistant(
            "2026-09-08T14:51:00.000Z",
            [_tool_use("Bash", {"command": "SIBYL_ACTION_PREDICATES_DISABLE=1 gh pr merge 1"})],
        ),
        # Harness turns AFTER the last operator message — real shapes from the
        # live transcripts (M1). If any counted, operator_minutes would exceed 40.
        _user("2026-09-08T14:55:00.000Z", "<local-command-stdout>Compacted</local-command-stdout>"),
        _user(
            "2026-09-08T14:58:00.000Z", "<system-reminder>late meta</system-reminder>", isMeta=True
        ),
        _user(
            "2026-09-08T15:00:00.000Z",
            [{"type": "text", "text": "[Request interrupted by user for tool use]"}],
        ),
        _user(
            "2026-09-08T15:30:00.000Z",
            "<task-notification>\n<task-id>k6k02myd2</task-id>\n<status>completed</status>\n"
            "<summary>MCP task k6k02myd (expert-panel/panel_consult) completed.</summary>\n"
            "<result>\nnot the operator\n</result>\n</task-notification>",
        ),
        _user("2026-09-08T15:40:00.000Z", ""),
        _user("2026-09-08T15:41:00.000Z", []),
        _user(
            "2026-09-08T15:42:00.000Z",
            "<local-command-caveat>Caveat: The messages below were generated by the user while "
            "running local commands.</local-command-caveat>",
            isMeta=True,
        ),
    ]


def _fixture_subagent() -> list[dict[str, Any]]:
    """A subagent transcript: its 'user' turn is the parent's prompt (never the
    operator), its panel call IS real spend."""
    return [
        {
            "parentUuid": None,
            "isSidechain": True,
            "agentId": "a0b00f05072488b4d",
            "type": "user",
            "message": {"role": "user", "content": "Read-only reconnaissance…"},
            "timestamp": "2026-09-08T14:12:00.000Z",
        },
        _assistant(
            "2026-09-08T14:13:00.000Z",
            [_tool_use("mcp__expert-panel__panel_consult", SUB_PANEL_INPUT, tid="toolu_sub")],
            sidechain=True,
        ),
        {
            **_tool_result(
                "2026-09-08T14:15:00.000Z",
                "toolu_sub",
                [{"type": "text", "text": SUB_PANEL_RESULT}],
            ),
            "isSidechain": True,
        },
    ]


def _fixture_lint_log() -> list[dict[str, Any]]:
    return [
        {"ts": "2026-09-08T15:00:00Z", "n_flagged": 2, "n_assertions": 4, "samples": ["a", "b"]},
        {"ts": "2026-09-09T15:00:00Z", "n_flagged": 3, "n_assertions": 3, "samples": ["c"]},
    ]


def _fixture_hook_log() -> list[dict[str, Any]]:
    return [
        {
            "ts": "2026-09-08T16:00:00Z",
            "hook": "action_predicates",
            "predicate": "merge:panel_record_for_head",
            "command": "gh pr merge 1",
        },
        {
            "ts": "2026-09-09T16:00:00Z",
            "hook": "action_predicates",
            "predicate": "systemctl:stop:sibyl-x.service",
            "command": "ssh gmk systemctl stop sibyl-x.service",
        },
    ]


def _set_times(path: Path, iso: str) -> None:
    t = datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    os.utime(path, (t, t))


def _full_state_dir(tmp_path: Path) -> Path:
    state = tmp_path / "state"
    _write_jsonl(state / f"{SESSION}.jsonl", _fixture_transcript())
    _write_jsonl(
        state / SESSION / "subagents" / "agent-a0b00f05072488b4d.jsonl", _fixture_subagent()
    )
    _write_jsonl(state / "citation_lint.log", _fixture_lint_log())
    _write_jsonl(state / "hook_blocks.log", _fixture_hook_log())
    mem = state / "memory"
    mem.mkdir()
    for name, when in (
        ("MEMORY.md", "2026-08-01T12:00:00Z"),
        ("feedback_old.md", "2026-08-01T12:00:00Z"),
        ("feedback_new.md", "2026-09-08T12:00:00Z"),
        ("project_x.md", "2026-08-15T12:00:00Z"),
    ):
        (mem / name).write_text("- lesson\n")
        _set_times(mem / name, when)
    return state


def _gh_cache(path: Path, merged: list[str], since: str = "2026-09-07") -> Path:
    path.write_text(
        json.dumps(
            {
                "repo": "sibyl-o/sibyl",
                "since": since,
                "fetched_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                "prs": [{"number": i, "mergedAt": m} for i, m in enumerate(merged, 1)],
            }
        )
    )
    return path


def _run_json(ct: ModuleType, capsys: pytest.CaptureFixture[str], argv: list[str]) -> list[dict]:
    rc = ct.main([*argv, "--json"])
    assert rc == 0
    out = capsys.readouterr().out
    return json.loads(out)


#: birthtime cannot be set after the fact (os.utime moves mtime only), so the
#: fixtures pin the mtime basis; ``test_memory_time_basis_default`` covers auto.
COMMON = [
    "--tz",
    "UTC",
    "--since",
    "2026-09-07",
    "--through",
    "2026-09-10",
    "--memory-time",
    "mtime",
]


# ── the fixture week, end to end ────────────────────────────────────


def test_fixture_week_counts(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = _full_state_dir(tmp_path)
    cache = _gh_cache(tmp_path / "gh.json", ["2026-09-08T10:00:00Z", "2026-09-09T10:00:00Z"])
    rows = _run_json(ct, capsys, ["--state-dir", str(state), "--gh-cache", str(cache), *COMMON])
    assert [r["week"] for r in rows] == ["2026-09-07"]
    row = rows[0]

    assert row["active_transcripts"] == 1
    assert row["session_starts"] == 1, "its first operator message is in this week"
    assert row["operator_minutes"] == 40, "engaged 10 + min(40, 30); slash command counts"
    assert row["operator_minutes_by_day"] == {"2026-09-08": 40}
    assert row["op_min_basis"] == "engaged-30"
    assert row["compactions"] == 1
    assert row["unverified_tags"] == 1
    assert row["gmk_fact_probes"] == 1, "the bare `ssh gmk ls` is not a fact probe"
    assert row["agents_spawned"] == 1
    assert row["overrides"] == 1

    assert row["panel_calls"] == 2, "parent panel_review + subagent panel_consult; not panel_status"
    expected_kb = len(json.dumps(PANEL_INPUT)) / 1024 + len(json.dumps(SUB_PANEL_INPUT)) / 1024
    assert row["panel_input_kb"] == pytest.approx(expected_kb, abs=0.01)
    assert 2.9 < row["panel_input_kb"] < 3.2
    expected_out_kb = (len(PANEL_RESULT) + len(SUB_PANEL_RESULT)) / 1024
    assert row["panel_out_kb"] == pytest.approx(expected_out_kb, abs=0.01)
    assert row["panel_out_unresolved"] == 0

    assert row["lint_fires"] == 2
    assert row["lint_flagged"] == 5
    assert row["hook_blocks"] == 2
    assert row["hook_blocks_by_predicate"] == {"merge": 1, "systemctl": 1}

    assert row["merged_prs"] == 2
    assert row["panel_kb_per_merged_pr"] == pytest.approx(
        (expected_kb + expected_out_kb) / 2, abs=0.01
    )
    assert row["sources"]["gh"]["mode"] == "cache", "a fresh cache means gh is never called"

    assert row["memory_files"] == 4
    assert row["memory_feedback"] == 2
    assert row["memory_new"] == 1
    assert row["sources"]["memory_time_basis"] == "mtime"
    assert row["sources"]["memory_seen"]["seeded_this_run"] is True
    assert (state / "context_telemetry_seen.json").is_file(), "the first-seen sidecar was seeded"
    assert row["computed_through"] == "2026-09-10"
    assert row["sources"]["subagent_transcripts"] == 1


def test_memory_time_basis_default_is_recorded(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``auto`` picks birthtime where the platform has it and SAYS which it used;
    the fixture files were all created just now, so on either basis they are
    'new' in a week containing today."""
    state = _full_state_dir(tmp_path)
    today = datetime.now(UTC).date()
    rows = _run_json(
        ct,
        capsys,
        ["--state-dir", str(state), "--no-gh", "--tz", "UTC",
         "--since", today.isoformat(), "--through", today.isoformat()],
    )  # fmt: skip
    row = rows[0]
    assert row["sources"]["memory_time_basis"] in {"birthtime", "mtime"}
    # feedback_new.md is new this week on EITHER basis. The other three were
    # utime'd back to August: on Linux their birthtime stays "now" (4 new); on
    # macOS/APFS the kernel pulls birthtime back to the earlier mtime (1 new).
    assert row["memory_new"] in (1, 4), row["memory_new"]
    assert row["memory_files"] == 4


def test_no_subagents_is_the_spec_literal_count(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = _full_state_dir(tmp_path)
    rows = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", "--no-subagents", *COMMON])
    assert rows[0]["panel_calls"] == 1
    assert rows[0]["active_transcripts"] == 1
    assert rows[0]["sources"]["subagent_transcripts"] is None


def test_markdown_table_renders_every_column(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = _full_state_dir(tmp_path)
    assert ct.main(["--state-dir", str(state), "--no-gh", *COMMON]) == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    header, sep, data = lines[0], lines[1], lines[2]
    assert header.startswith("| week |") and header.count("|") == len(ct.COLUMNS) + 2
    assert set(sep.replace("|", "")) == {"-"}
    cells = [c.strip() for c in data.strip("|").split("|")]
    assert cells[0] == "2026-09-07"
    by_header = dict(zip([h.strip() for h in header.strip("|").split("|")], cells, strict=True))
    assert by_header["active"] == "1" and by_header["starts"] == "1"
    assert by_header["op_min"] == "40"
    assert by_header["by_pred"] == "merge=1 systemctl=1"
    assert by_header["merged"] == "n/a" and by_header["kb/pr"] == "n/a", "--no-gh renders n/a"
    assert "absent inputs: gh (off)" in out


# ── absence is n/a, never 0 ─────────────────────────────────────────


def test_empty_inputs_render_na_not_zero(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "empty"
    state.mkdir()
    assert ct.main(["--state-dir", str(state), "--no-gh", *COMMON]) == 0
    out = capsys.readouterr().out
    data = out.splitlines()[2]
    cells = [c.strip() for c in data.strip("|").split("|")][1:]
    assert cells and all(c == "n/a" for c in cells), cells
    assert "0" not in " ".join(cells)

    rows = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])
    assert all(rows[0][k] is None for k in ct.METRIC_KEYS), {
        k: rows[0][k] for k in ct.METRIC_KEYS if rows[0][k] is not None
    }


def test_missing_state_dir_is_na_and_exit_0(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = ct.main(["--state-dir", str(tmp_path / "nope"), "--no-gh", "--json", *COMMON])
    assert rc == 0
    captured = capsys.readouterr()
    rows = json.loads(captured.out)
    assert all(rows[0][k] is None for k in ct.METRIC_KEYS)
    assert "does not exist" in captured.err


def test_transcripts_present_but_logs_absent(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The live state on 2026-09-10: transcripts exist, the H3/H4 logs do not."""
    state = tmp_path / "state"
    _write_jsonl(state / f"{SESSION}.jsonl", _fixture_transcript())
    rows = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])
    row = rows[0]
    assert row["active_transcripts"] == 1 and row["compactions"] == 1
    for k in ("lint_fires", "lint_flagged", "hook_blocks", "hook_blocks_by_predicate"):
        assert row[k] is None, k
    for k in ("memory_files", "memory_feedback", "memory_new", "merged_prs"):
        assert row[k] is None, k


def test_week_before_a_fires_only_log_is_na(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A log that records fires only cannot distinguish 'installed, quiet' from
    'not installed' before its first row — so that week is n/a, the week of the
    first row counts, and a LATER quiet week is a measured 0."""
    state = tmp_path / "state"
    state.mkdir()
    _write_jsonl(state / "citation_lint.log", [{"ts": "2026-09-08T15:00:00Z", "n_flagged": 1}])
    rows = _run_json(
        ct,
        capsys,
        ["--state-dir", str(state), "--no-gh", "--tz", "UTC",
         "--since", "2026-08-31", "--through", "2026-09-20"],
    )  # fmt: skip
    by_week = {r["week"]: r for r in rows}
    assert by_week["2026-08-31"]["lint_fires"] is None
    assert by_week["2026-09-07"]["lint_fires"] == 1
    assert by_week["2026-09-14"]["lint_fires"] == 0


def test_own_output_is_not_read_as_a_transcript(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    (state / "context_telemetry.jsonl").write_text(json.dumps({"type": "user"}) + "\n")
    rows = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])
    assert rows[0]["active_transcripts"] is None, "a non-UUID .jsonl is not a transcript"


# ── --append idempotency ────────────────────────────────────────────


def test_append_is_idempotent_per_week_and_computed_through(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = _full_state_dir(tmp_path)
    out = tmp_path / "telemetry.jsonl"
    argv = ["--state-dir", str(state), "--no-gh", "--append", "--out", str(out), *COMMON]

    assert ct.main(argv) == 0
    assert ct.main(argv) == 0
    lines = [json.loads(line) for line in out.read_text().splitlines() if line.strip()]
    assert len(lines) == 1, "same (week, computed_through) twice → replaced, not duplicated"
    assert (lines[0]["week"], lines[0]["computed_through"]) == ("2026-09-07", "2026-09-10")

    later = [a if a != "2026-09-10" else "2026-09-11" for a in argv]  # later computed_through
    assert ct.main(later) == 0
    lines = [json.loads(line) for line in out.read_text().splitlines() if line.strip()]
    assert [(r["week"], r["computed_through"]) for r in lines] == [
        ("2026-09-07", "2026-09-10"),
        ("2026-09-07", "2026-09-11"),
    ]


def test_append_default_target_lives_in_state_dir(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = _full_state_dir(tmp_path)
    assert ct.main(["--state-dir", str(state), "--no-gh", "--append", *COMMON]) == 0
    capsys.readouterr()  # drop the table this run printed
    assert (state / "context_telemetry.jsonl").is_file()
    # and a second run still finds exactly one transcript session (the output is not an input)
    rows = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])
    assert rows[0]["active_transcripts"] == 1


# ── ISO week boundary ───────────────────────────────────────────────


def test_iso_week_boundary_sunday_2359_vs_monday_0001(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "state"
    _write_jsonl(
        state / f"{SESSION}.jsonl",
        [
            _user("2026-09-13T23:59:00.000Z", "sunday night"),
            _user("2026-09-14T00:01:00.000Z", "monday morning"),
        ],
    )
    rows = _run_json(
        ct,
        capsys,
        ["--state-dir", str(state), "--no-gh", "--tz", "UTC",
         "--since", "2026-09-07", "--through", "2026-09-20"],
    )  # fmt: skip
    by_week = {r["week"]: r for r in rows}
    assert set(by_week) == {"2026-09-07", "2026-09-14"}
    assert by_week["2026-09-07"]["active_transcripts"] == 1
    assert by_week["2026-09-14"]["active_transcripts"] == 1
    assert by_week["2026-09-07"]["session_starts"] == 1, "the file's FIRST message is Sunday"
    assert by_week["2026-09-14"]["session_starts"] == 0, "active in week 2, but not started there"
    assert by_week["2026-09-07"]["operator_minutes"] == 0
    assert by_week["2026-09-14"]["operator_minutes"] == 0


def test_week_bucketing_follows_tz(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """00:01Z Monday is 20:01 ET Sunday — in America/New_York both messages
    land in the earlier week, and the day proxy spans them (2 minutes)."""
    state = tmp_path / "state"
    _write_jsonl(
        state / f"{SESSION}.jsonl",
        [
            _user("2026-09-13T23:59:00.000Z", "sunday night"),
            _user("2026-09-14T00:01:00.000Z", "still sunday in ET"),
        ],
    )
    rows = _run_json(
        ct,
        capsys,
        ["--state-dir", str(state), "--no-gh", "--tz", "America/New_York",
         "--since", "2026-09-07", "--through", "2026-09-20"],
    )  # fmt: skip
    by_week = {r["week"]: r for r in rows}
    assert by_week["2026-09-07"]["active_transcripts"] == 1
    assert by_week["2026-09-07"]["session_starts"] == 1
    assert by_week["2026-09-07"]["operator_minutes"] == 2
    assert by_week["2026-09-14"]["active_transcripts"] == 0
    assert by_week["2026-09-14"]["session_starts"] == 0


def test_events_after_computed_through_are_excluded(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "state"
    _write_jsonl(
        state / f"{SESSION}.jsonl",
        [_user("2026-09-08T14:00:00.000Z", "in"), _compact("2026-09-12T14:00:00.000Z")],
    )
    rows = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])
    assert rows[0]["active_transcripts"] == 1
    assert rows[0]["compactions"] == 0, "a compaction after --through is not in this observation"


# ── argument handling + the script as a process ─────────────────────


def test_bad_tz_and_inverted_range_exit_2(ct: ModuleType, tmp_path: Path) -> None:
    assert ct.main(["--state-dir", str(tmp_path), "--no-gh", "--tz", "Mars/Olympus"]) == 2
    assert (
        ct.main(
            [
                "--state-dir",
                str(tmp_path),
                "--no-gh",
                "--since",
                "2026-09-20",
                "--through",
                "2026-09-10",
            ],
        )  # fmt: skip
        == 2
    )


def test_default_range_is_four_weeks(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = _run_json(
        ct,
        capsys,
        ["--state-dir", str(tmp_path), "--no-gh", "--tz", "UTC", "--through", "2026-09-10"],
    )
    assert [r["week"] for r in rows] == ["2026-08-17", "2026-08-24", "2026-08-31", "2026-09-07"]


def test_runs_as_a_subprocess(tmp_path: Path) -> None:
    state = _full_state_dir(tmp_path)
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--state-dir", str(state), "--no-gh", *COMMON],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.startswith("| week |")
    assert "| 2026-09-07 | 1 | 1 | 40 | 1 | 1 |" in proc.stdout, "active, starts, op_min, …"


# ── operator vs harness turns (A2) and engaged minutes (A1) ──────────

#: (label, record) — each shape copied from a REAL live record (M1, 2026-09-10),
#: content redacted to its first line. None of these is the operator typing.
HARNESS_TURNS: list[tuple[str, dict[str, Any]]] = [
    (
        "task-notification (no flag)",
        _user("2026-09-08T14:01:00.000Z", "<task-notification>\n<task-id>k6k02myd2</task-id>"),
    ),
    (
        "local-command-stdout (no flag)",
        _user("2026-09-08T14:02:00.000Z", "<local-command-stdout>Set model to X</local-command-stdout>"),
    ),
    (
        "request-interrupted (list text, no flag)",
        _user("2026-09-08T14:03:00.000Z", [{"type": "text", "text": "[Request interrupted by user]"}]),
    ),
    (
        "local-command-caveat (isMeta)",
        _user("2026-09-08T14:04:00.000Z", "<local-command-caveat>Caveat: …</local-command-caveat>", isMeta=True),
    ),
    (
        "system-reminder (isMeta)",
        _user("2026-09-08T14:05:00.000Z", "<system-reminder>\nThe user named this session", isMeta=True),
    ),
    (
        "skill load (isMeta, list text)",
        _user("2026-09-08T14:06:00.000Z", [{"type": "text", "text": "Base directory for this skill: /x"}], isMeta=True),
    ),
    (
        "cross-session message (isMeta)",
        _user("2026-09-08T14:07:00.000Z", "Another Claude session sent a message:\n<cross-session-message", isMeta=True),
    ),
    (
        "compact summary",
        _user("2026-09-08T14:08:00.000Z", "This session is being continued from a previous conversation", isCompactSummary=True, isVisibleInTranscriptOnly=True),
    ),
    ("empty string", _user("2026-09-08T14:09:00.000Z", "")),
    ("whitespace only", _user("2026-09-08T14:10:00.000Z", "  \n")),
    ("empty list", _user("2026-09-08T14:11:00.000Z", [])),
    ("tool_result", _tool_result("2026-09-08T14:12:00.000Z")),
    ("sidechain prompt", _user("2026-09-08T14:13:00.000Z", "Read-only reconnaissance…", isSidechain=True)),
    ("no message body", {"type": "user", "timestamp": "2026-09-08T14:14:00.000Z", "isSidechain": False}),
]  # fmt: skip

OPERATOR_TURNS: list[tuple[str, dict[str, Any]]] = [
    ("plain prompt", _user("2026-09-08T14:00:00.000Z", "proceed with CI")),
    (
        "slash command (command-name first)",
        _user("2026-09-08T14:00:00.000Z", "<command-name>/model</command-name>\n<command-message>model</command-message>"),
    ),
    (
        "slash command (command-message first)",
        _user("2026-09-08T14:00:00.000Z", "<command-message>sync</command-message>\n<command-name>/sync</command-name>"),
    ),
    (
        "typed prose containing tool_result (OpenAI's case)",
        _user("2026-09-08T14:00:00.000Z", "fix the tool_result parser, it drops compact_boundary rows"),
    ),
    ("list-of-text prompt", _user("2026-09-08T14:00:00.000Z", [{"type": "text", "text": "go b7 next"}])),
    ("checklist paste", _user("2026-09-08T14:00:00.000Z", "◻ Panel-review the rewritten spec on PR #1970")),
]  # fmt: skip


@pytest.mark.parametrize(("label", "rec"), HARNESS_TURNS, ids=[lbl for lbl, _ in HARNESS_TURNS])
def test_harness_turn_is_not_an_operator_message(ct: ModuleType, label: str, rec: dict) -> None:
    assert ct._is_operator_message(rec) is False, label


@pytest.mark.parametrize(("label", "rec"), OPERATOR_TURNS, ids=[lbl for lbl, _ in OPERATOR_TURNS])
def test_operator_turn_counts(ct: ModuleType, label: str, rec: dict) -> None:
    assert ct._is_operator_message(rec) is True, label


def test_harness_turns_do_not_move_operator_minutes(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Driven through main(): one operator message at 14:00 followed by every
    harness shape → the day has ONE operator message, so 0 engaged minutes; if
    any shape counted, the gap to it would show."""
    state = tmp_path / "state"
    _write_jsonl(
        state / f"{SESSION}.jsonl",
        [_user("2026-09-08T14:00:00.000Z", "only real message"), *[r for _, r in HARNESS_TURNS]],
    )
    rows = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])
    assert rows[0]["operator_minutes"] == 0
    assert rows[0]["operator_minutes_by_day"] == {"2026-09-08": 0}


def test_typed_prose_containing_tool_result_counts(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The deleted `_want` pre-filter dropped any LINE containing the substring
    `tool_result` — a typed prompt about the tool_result parser vanished. Now
    two such prompts 20 min apart are 20 engaged minutes."""
    state = tmp_path / "state"
    _write_jsonl(
        state / f"{SESSION}.jsonl",
        [
            _user("2026-09-08T14:00:00.000Z", "fix the tool_result parser"),
            _user(
                "2026-09-08T14:20:00.000Z", "and the compact_boundary tool_use case [UNVERIFIED]"
            ),
        ],
    )
    rows = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])
    assert rows[0]["operator_minutes"] == 20
    assert rows[0]["unverified_tags"] == 0, "UNVERIFIED is counted in ASSISTANT text only"


def test_engaged_minutes_idle_cap(ct: ModuleType) -> None:
    from datetime import UTC as _utc

    def at(h: int, m: int) -> datetime:
        return datetime(2026, 9, 8, h, m, tzinfo=_utc)

    assert ct.engaged_minutes([]) == 0
    assert ct.engaged_minutes([at(9, 0)]) == 0, "a single message counts 0"
    assert ct.engaged_minutes([at(9, 40), at(9, 0)]) == 30, "40-min pair → 30 (and order-free)"
    assert ct.engaged_minutes([at(9, 0), at(9, 10), at(23, 0)]) == 40, "10 + min(830, 30)"
    assert ct.engaged_minutes([at(9, 0), at(9, 10), at(9, 20)]) == 20


def test_operator_minutes_by_day_is_engaged_sorted_and_stamped(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Records written OUT of chronological order (a fork, a resumed session);
    by_day is sorted by date and each day is the engaged sum."""
    state = tmp_path / "state"
    _write_jsonl(
        state / f"{SESSION}.jsonl",
        [
            _user("2026-09-09T23:00:00.000Z", "late"),  # day 2, third message
            _user("2026-09-09T09:10:00.000Z", "second"),  # day 2
            _user("2026-09-08T14:40:00.000Z", "pair b"),  # day 1
            _user("2026-09-09T09:00:00.000Z", "first"),  # day 2
            _user("2026-09-08T14:00:00.000Z", "pair a"),  # day 1
            _user("2026-09-10T08:00:00.000Z", "alone"),  # day 3
        ],
    )
    rows = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])
    row = rows[0]
    assert list(row["operator_minutes_by_day"]) == ["2026-09-08", "2026-09-09", "2026-09-10"]
    assert row["operator_minutes_by_day"] == {"2026-09-08": 30, "2026-09-09": 40, "2026-09-10": 0}
    assert row["operator_minutes"] == 70
    assert row["op_min_basis"] == ct.OP_MIN_BASIS == "engaged-30"


def test_want_prefilter_is_gone(ct: ModuleType) -> None:
    assert not hasattr(ct, "_want"), "structure decides, never a substring (A4)"


# ── panel result bytes: the tool_use → tool_result join (A3) ─────────


def _persisted_stub(path: Path, size_kb: float) -> str:
    return (
        f"<persisted-output>\nOutput too large ({size_kb:.1f}KB). Full output saved to: {path}\n\n"
        'Preview (first 2KB):\n{"result":"## External Code Reviews …'
    )


def test_panel_out_bytes_every_live_delivery_path(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Six panel tool_use blocks, one per shape read from the live transcripts:
    inline; <persisted-output> spilled to tool-results/<toolu>.txt; backgrounded
    → user <task-notification>; backgrounded → attachment/queued_command whose
    notification is itself spilled; backgrounded with NO notification (stays
    unresolved, never 0); and panel_status, which is not a round."""
    state = tmp_path / "state"
    results_dir = state / SESSION / "tool-results"
    results_dir.mkdir(parents=True)
    (results_dir / "toolu_spill.txt").write_bytes(b"x" * 5000)
    (results_dir / "mcp-expert-panel-panel_consult-1787520209459.txt").write_bytes(b"y" * 7000)
    review = "mcp__expert-panel__panel_review"
    consult = "mcp__expert-panel__panel_consult"
    inputs = {k: {"q": k} for k in ("inline", "spill", "bg_user", "bg_att", "bg_lost")}
    recs = [
        _user("2026-09-08T14:00:00.000Z", "review it"),
        _assistant("2026-09-08T14:01:00.000Z", [_tool_use(review, inputs["inline"], "toolu_inline")]),
        _tool_result("2026-09-08T14:02:00.000Z", "toolu_inline", [{"type": "text", "text": "a" * 2000}]),
        _assistant("2026-09-08T14:03:00.000Z", [_tool_use(review, inputs["spill"], "toolu_spill")]),
        _tool_result(
            "2026-09-08T14:04:00.000Z", "toolu_spill", _persisted_stub(results_dir / "toolu_spill.txt", 4.9)
        ),
        _assistant("2026-09-08T14:05:00.000Z", [_tool_use(consult, inputs["bg_user"], "toolu_bg1")]),
        _tool_result("2026-09-08T14:07:00.000Z", "toolu_bg1", _bg_stub("panel_consult", "kaaaaaaa1")),
        _assistant("2026-09-08T14:08:00.000Z", [_tool_use(consult, inputs["bg_att"], "toolu_bg2")]),
        _tool_result("2026-09-08T14:10:00.000Z", "toolu_bg2", _bg_stub("panel_consult", "kbbbbbbb2")),
        _assistant("2026-09-08T14:11:00.000Z", [_tool_use(consult, inputs["bg_lost"], "toolu_bg3")]),
        _tool_result("2026-09-08T14:13:00.000Z", "toolu_bg3", _bg_stub("panel_consult", "kccccccc3")),
        _assistant("2026-09-08T14:14:00.000Z", [_tool_use("mcp__expert-panel__panel_status", {}, "toolu_st")]),
        _tool_result("2026-09-08T14:14:05.000Z", "toolu_st", "z" * 1500),
        # the two notifications arrive later, out of order, by both live routes
        _notification_attachment(
            "2026-09-08T14:20:00.000Z", "kbbbbbbb2", "panel_consult",
            "Error: result (65,722 characters) exceeds maximum allowed tokens. Output has been saved to "
            f"{results_dir / 'mcp-expert-panel-panel_consult-1787520209459.txt'}.\nFormat: JSON",
        ),
        _notification_user("2026-09-08T14:21:00.000Z", "kaaaaaaa1", "panel_consult", "b" * 3000),
    ]  # fmt: skip
    _write_jsonl(state / f"{SESSION}.jsonl", recs)
    rows = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])
    row = rows[0]
    assert row["panel_calls"] == 5, "panel_status is not a round"
    in_bytes = sum(len(json.dumps(v)) for v in inputs.values())
    assert row["panel_input_kb"] == pytest.approx(in_bytes / 1024, abs=0.01)
    assert row["panel_out_kb"] == pytest.approx((2000 + 5000 + 3000 + 7000) / 1024, abs=0.01)
    assert row["panel_out_unresolved"] == 1
    assert row["operator_minutes"] == 0, "notifications are not the operator"

    assert ct.main(["--state-dir", str(state), "--no-gh", *COMMON]) == 0
    out = capsys.readouterr().out
    assert "panel calls whose result bytes could not be found: 1" in out


def test_spilled_result_resolves_by_basename_when_the_state_dir_moved(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "state"
    results_dir = state / SESSION / "tool-results"
    results_dir.mkdir(parents=True)
    (results_dir / "toolu_moved.txt").write_bytes(b"m" * 4096)
    stale_path = (
        Path("/Users/someone-else/.claude/projects/-x/")
        / SESSION
        / "tool-results"
        / "toolu_moved.txt"
    )
    recs = [
        _assistant("2026-09-08T14:01:00.000Z", [_tool_use("mcp__expert-panel__panel_review", {"q": 1}, "toolu_moved")]),
        _tool_result("2026-09-08T14:02:00.000Z", "toolu_moved", _persisted_stub(stale_path, 4.0)),
        _assistant("2026-09-08T14:03:00.000Z", [_tool_use("mcp__expert-panel__panel_review", {"q": 2}, "toolu_gone")]),
        _tool_result("2026-09-08T14:04:00.000Z", "toolu_gone", _persisted_stub(stale_path.with_name("toolu_gone.txt"), 9.0)),
    ]  # fmt: skip
    _write_jsonl(state / f"{SESSION}.jsonl", recs)
    rows = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])
    stub_bytes = len(_persisted_stub(stale_path.with_name("toolu_gone.txt"), 9.0).encode())
    assert rows[0]["panel_out_kb"] == pytest.approx((4096 + stub_bytes) / 1024, abs=0.01), (
        "relocated spill found by basename; a vanished spill falls back to the stub's own bytes"
    )
    assert rows[0]["panel_out_unresolved"] == 0


def test_panel_kb_per_pr_is_in_plus_out(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "state"
    _write_jsonl(
        state / f"{SESSION}.jsonl",
        [
            _assistant("2026-09-08T14:01:00.000Z", [_tool_use("mcp__expert-panel__panel_review", {"d": "i" * 1015}, "t1")]),
            _tool_result("2026-09-08T14:02:00.000Z", "t1", "o" * 3072),
        ],
    )  # fmt: skip
    cache = _gh_cache(tmp_path / "gh.json", ["2026-09-08T10:00:00Z", "2026-09-09T10:00:00Z"])
    rows = _run_json(ct, capsys, ["--state-dir", str(state), "--gh-cache", str(cache), *COMMON])
    assert len(json.dumps({"d": "i" * 1015})) == 1024
    assert rows[0]["panel_input_kb"] == pytest.approx(1.0, abs=0.001)
    assert rows[0]["panel_out_kb"] == pytest.approx(3.0, abs=0.01)
    assert rows[0]["panel_kb_per_merged_pr"] == pytest.approx(2.0, abs=0.01), "(1 + 3) / 2 merged"


# ── session starts vs active transcripts (A7) ────────────────────────


def test_session_starts_vs_active_transcripts(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """One 40-60 MB multi-day file is ACTIVE in every week it spans but STARTS
    once; four such files made `sessions` read ≤ 4 forever."""
    state = tmp_path / "state"
    long_lived = "11111111-2222-4333-8444-555555555555"
    fresh = "22222222-2222-4333-8444-555555555555"
    _write_jsonl(
        state / f"{long_lived}.jsonl",
        [
            _user("2026-09-01T14:00:00.000Z", "week 1"),
            _user("2026-09-09T14:00:00.000Z", "week 2"),
            _user("2026-09-16T14:00:00.000Z", "week 3"),
        ],
    )
    _write_jsonl(state / f"{fresh}.jsonl", [_user("2026-09-10T09:00:00.000Z", "new session")])
    rows = _run_json(
        ct,
        capsys,
        ["--state-dir", str(state), "--no-gh", "--tz", "UTC",
         "--since", "2026-08-31", "--through", "2026-09-20"],
    )  # fmt: skip
    got = {r["week"]: (r["active_transcripts"], r["session_starts"]) for r in rows}
    assert got == {"2026-08-31": (1, 1), "2026-09-07": (2, 1), "2026-09-14": (1, 0)}


# ── memory: first-seen sidecar (A5) and counts-now on the current week (A6) ──


def test_memory_new_is_first_seen_not_a_filesystem_stamp(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Run 1 seeds the sidecar from the creation stamp. Between runs: one file
    is EDITED (mtime moves — and on this Mac an Edit mints a new inode with a
    new birthtime, M2), one is DELETED, one is NEW. Run 2 counts exactly the
    new name; the edit is not a creation; the deleted name stays tracked."""
    state = _full_state_dir(tmp_path)
    today = datetime.now(UTC).date()
    week_argv = ["--state-dir", str(state), "--no-gh", "--tz", "UTC",
                 "--since", today.isoformat(), "--through", today.isoformat()]  # fmt: skip
    first = _run_json(ct, capsys, [*week_argv, "--memory-time", "mtime"])[0]
    assert first["sources"]["memory_seen"]["seeded_this_run"] is True
    # The seed reads each file's mtime (Aug/Sep fixtures) — whether the 09-08
    # file falls in "this week" depends on the calendar, so the invariant
    # pinned below is the DELTA between runs, not the seed-run level.
    base = first["memory_new"]
    sidecar = state / "context_telemetry_seen.json"
    seeded = json.loads(sidecar.read_text())
    assert seeded["seed_basis"] == "mtime" and set(seeded["files"]) == {
        "MEMORY.md", "feedback_old.md", "feedback_new.md", "project_x.md"
    }  # fmt: skip

    mem = state / "memory"
    (mem / "feedback_old.md").write_text("- lesson, edited\n")  # an Edit: new inode + mtime now
    (mem / "project_x.md").unlink()
    (mem / "feedback_brand_new.md").write_text("- a new lesson\n")
    second = _run_json(ct, capsys, week_argv)[0]
    assert second["memory_new"] == base + 1, "only the never-seen name is new; the edit is not"
    assert second["memory_files"] == 4 and second["memory_feedback"] == 3, "4 − 1 deleted + 1 new"
    seen = second["sources"]["memory_seen"]
    assert seen["seeded_this_run"] is False
    assert seen["first_seen_this_run"] == ["feedback_brand_new.md"]
    assert seen["names_tracked"] == 5, "the deleted name stays in the map"
    stored = json.loads(sidecar.read_text())["files"]
    assert "project_x.md" in stored and stored["feedback_brand_new.md"].endswith("Z")

    third = _run_json(ct, capsys, week_argv)[0]
    assert third["memory_new"] == base + 1, "a third run does not re-mint: first-seen is stable"
    assert third["sources"]["memory_seen"]["first_seen_this_run"] == []


def test_memory_counts_now_only_on_the_current_week(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = _full_state_dir(tmp_path)
    rows = _run_json(
        ct,
        capsys,
        ["--state-dir", str(state), "--no-gh", "--tz", "UTC", "--memory-time", "mtime",
         "--since", "2026-08-24", "--through", "2026-09-10"],
    )  # fmt: skip
    by_week = {r["week"]: r for r in rows}
    assert by_week["2026-09-07"]["memory_files"] == 4
    assert by_week["2026-09-07"]["memory_feedback"] == 2
    for wk in ("2026-08-24", "2026-08-31"):
        assert by_week[wk]["memory_files"] is None and by_week[wk]["memory_feedback"] is None, wk
    assert by_week["2026-09-07"]["memory_new"] == 1, "feedback_new.md, seeded from its mtime"
    assert by_week["2026-08-24"]["memory_new"] == 0, "per-week history is still emitted"


def test_corrupt_sidecar_reseeds_and_says_so(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = _full_state_dir(tmp_path)
    (state / "context_telemetry_seen.json").write_text("{not json")
    rows = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])
    assert rows[0]["sources"]["memory_seen"]["seeded_this_run"] is True
    assert json.loads((state / "context_telemetry_seen.json").read_text())["version"] == 1
    assert ct.main(["--state-dir", str(state), "--no-gh", *COMMON]) == 0
    capsys.readouterr()
    assert ct.main(["--state-dir", str(state), "--no-gh", *COMMON]) == 0
    out = capsys.readouterr().out
    assert "SEEDED this run" not in out, "the second run reads the sidecar it just wrote"


# ── helpers with load-bearing edge cases ────────────────────────────


def test_gmk_fact_probe_regex(ct: ModuleType) -> None:
    hit = ["ssh gmk systemctl status x", "ssh -A gmk-ts 'sudo cat /etc/sibyl/env'",
           "ssh dro@gmk 'psql -c \"select count(*) from alpha_event_ledger\"'",
           "ssh gmk 'uv run python scripts/count_dl_experts.py'"]  # fmt: skip
    miss = ["ssh gmk 'ls'", "systemctl status x", "rg alpha_event_ledger src/"]
    for cmd in hit:
        assert ct._SSH_GMK.search(cmd) and ct._GMK_FACT.search(cmd), cmd
    for cmd in miss:
        assert not (ct._SSH_GMK.search(cmd) and ct._GMK_FACT.search(cmd)), cmd


def test_stale_gh_cache_is_not_reused(ct: ModuleType, tmp_path: Path) -> None:
    cache = tmp_path / "gh.json"
    cache.write_text(
        json.dumps(
            {"repo": "sibyl-o/sibyl", "since": "2026-09-07",
             "fetched_at": "2026-01-01T00:00:00Z", "prs": []}
        )
    )  # fmt: skip
    from datetime import date

    assert ct._load_gh_cache(cache, "sibyl-o/sibyl", date(2026, 9, 7), 24.0) is None
    fresh = _gh_cache(cache, ["2026-09-08T10:00:00Z"])
    got = ct._load_gh_cache(fresh, "sibyl-o/sibyl", date(2026, 9, 7), 24.0)
    assert got is not None and len(got.merged_at) == 1
    assert ct._load_gh_cache(fresh, "sibyl-o/sibyl", date(2026, 9, 1), 24.0) is None, (
        "a cache fetched for a LATER since cannot answer an earlier one"
    )
