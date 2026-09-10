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
from datetime import UTC, date, datetime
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
    14:50, Esc at 15:00 (counts, R13); 1 compaction, 1 gmk probe, 1 panel call
    (~3 KB), 1 Agent call, one [UNVERIFIED] — plus the records that must NOT
    count: a tool_result, isMeta turns, a compact summary, a slash-command echo,
    a task notification, empty content, and a Bash call that is ssh-gmk but not
    a probe.

    op_min = 50 is the only value consistent with all four rules at once: gaps
    10 + min(40, 30) + 10 = 50; a plain span would read 100 (14:00 → 15:40);
    dropping the slash command would read 40; dropping the Esc would read 40;
    counting any of the harness turns after it would exceed 50.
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
        # Harness turns AFTER the last operator action — real shapes from the
        # live transcripts (M1). If any counted, op_min would exceed 50.
        _user("2026-09-08T14:55:00.000Z", "<local-command-stdout>Compacted</local-command-stdout>"),
        _user(
            "2026-09-08T14:58:00.000Z", "<system-reminder>late meta</system-reminder>", isMeta=True
        ),
        # the operator pressing Esc IS operator activity (R13) — 15:00, the last
        # thing they did; every record below it is the harness talking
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
    """#2169's ``_log_block`` stamps ``outcome: "blocked"`` on every enforcement
    row; that field is what makes a row a block (R8)."""
    return [
        {
            "ts": "2026-09-08T16:00:00Z",
            "hook": "action_predicates",
            "predicate": "merge:panel_record_for_head",
            "outcome": "blocked",
            "command": "gh pr merge 1",
        },
        {
            "ts": "2026-09-09T16:00:00Z",
            "hook": "action_predicates",
            "predicate": "systemctl:stop:sibyl-x.service",
            "outcome": "blocked",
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


def _gh_cache(path: Path, merged: list[str], since: str = "2026-09-06") -> Path:
    """A cache the harvester will accept for --since 2026-09-07: the query is
    padded one day back (A10), so the cached ``since`` must be ≤ 2026-09-06."""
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
    assert row["operator_prompt_gap_minutes"] == 50, "10 + min(40, 30) + 10 (the Esc at 15:00)"
    assert row["operator_prompt_gap_minutes_by_day"] == {"2026-09-08": 50}
    assert row["op_min_basis"] == "prompt-gap-30", "N1: the basis field says what is measured"
    assert row["compactions"] == 1
    assert row["unverified_tags"] == 1
    assert row["unverified_msgs"] == 1
    assert row["gmk_fact_probes"] == 1, "the bare `ssh gmk ls` is not a fact probe"
    assert row["oracle_calls"] == 0, "measured 0: no `sibyl doctor state` in the fixture"
    assert row["agents_spawned"] == 1
    assert row["overrides"] == 1
    assert "override_rate" not in row, "O2: the two terms have no join key; no rate is published"
    assert row["subagents"] is True and row["tz"] == "UTC"
    assert row["sources"]["duplicate_records"] == 0
    assert row["sources"]["unclassified_transcripts"] == []
    assert len(row["sources"]["caveats"]) == 4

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
    assert row["memory_new"] is None, (
        "O4: the week ends on or before the seed date — the quantity was unobservable, not 0"
    )
    assert row["sources"]["memory_seed_basis"] == "mtime"
    assert row["sources"]["memory_seeded"] == 4
    assert row["sources"]["memory_seen"]["seeded_this_run"] is True
    assert (state / "context_telemetry_seen.json").is_file(), "the first-seen sidecar was seeded"
    assert row["computed_through"] == "2026-09-10"
    assert row["sources"]["subagent_transcripts"] == 1


def test_memory_time_basis_default_is_recorded(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``auto`` picks birthtime where the platform has it and SAYS which it used
    — as provenance for the seed cohort. Whichever it picks, mem_new is n/a on
    the seed run: the basis no longer decides a counted number (that platform
    dependence — 1 on macOS/APFS, 4 on Linux — was the tell)."""
    state = _full_state_dir(tmp_path)
    today = datetime.now(UTC).date()
    rows = _run_json(
        ct,
        capsys,
        ["--state-dir", str(state), "--no-gh", "--tz", "UTC",
         "--since", today.isoformat(), "--through", today.isoformat()],
    )  # fmt: skip
    row = rows[0]
    assert row["sources"]["memory_seed_basis"] in {"birthtime", "mtime"}
    assert row["memory_new"] is None, row["sources"]["memory_seed_basis"]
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
    assert by_header["op_min"] == "50", "the header stays op_min; the JSON key says what it is"
    assert by_header["by_pred"] == "merge=1 systemctl=1"
    assert "ovr_rate" not in by_header, "O2: the column is gone from the table, not just from JSON"
    assert by_header["overrides"] == "1" and by_header["blocks"] == "2", "both counts stand alone"
    assert by_header["unverif_msgs"] == "1" and by_header["oracle"] == "0"
    assert by_header["panel_in_kb"] != "n/a" and by_header["panel_out_kb"] != "n/a"
    assert by_header["merged"] == "n/a" and by_header["kb/pr"] == "n/a", "--no-gh renders n/a"
    assert "absent inputs: gh (off)" in out
    assert "caveats: tool names" in out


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
    assert by_week["2026-09-07"]["operator_prompt_gap_minutes"] == 0
    assert by_week["2026-09-14"]["operator_prompt_gap_minutes"] == 0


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
    assert by_week["2026-09-07"]["operator_prompt_gap_minutes"] == 2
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
    assert "| 2026-09-07 | 1 | 1 | 50 | 1 | 1 |" in proc.stdout, "active, starts, op_min, …"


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
    # the ⏺ family: Claude Code's own notices rendered as a user turn (8 live rows)
    ("agent finished notice", _user("2026-09-08T14:15:00.000Z", '⏺ Agent "Build the enforcement hooks PR" finished · 28m 8s\n\nThe hooks…')),
    ("api error notice", _user("2026-09-08T14:16:00.000Z", "⏺ API Error: Connection lost mid-response. The response above may be incomplete.")),
    ("background command notice", _user("2026-09-08T14:17:00.000Z", '⏺ Background command "Run A9 attempt 5" finished')),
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
    # R13: the harness writes the row, but Esc is a timestamped operator act —
    # often the only evidence of a person at the keyboard during a long tool turn
    (
        "esc / request-interrupted (list text, no flag)",
        _user("2026-09-08T14:00:00.000Z", [{"type": "text", "text": "[Request interrupted by user]"}]),
    ),
    (
        "esc during a tool call",
        _user("2026-09-08T14:00:00.000Z", "[Request interrupted by user for tool use]"),
    ),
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
    assert rows[0]["operator_prompt_gap_minutes"] == 0
    assert rows[0]["operator_prompt_gap_minutes_by_day"] == {"2026-09-08": 0}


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
    assert rows[0]["operator_prompt_gap_minutes"] == 20
    assert rows[0]["unverified_tags"] == 0, "UNVERIFIED is counted in ASSISTANT text only"


def test_gap_minutes_idle_cap(ct: ModuleType) -> None:
    from datetime import UTC as _utc
    from zoneinfo import ZoneInfo

    utc = ZoneInfo("UTC")

    def at(h: int, m: int, day: int = 8) -> datetime:
        return datetime(2026, 9, day, h, m, tzinfo=_utc)

    def total(stamps: list[datetime], tz: Any = utc) -> float:
        return sum(ct.gap_minutes_by_day(stamps, tz).values())

    assert ct.gap_minutes_by_day([], utc) == {}
    assert total([at(9, 0)]) == 0, "a single message counts 0"
    assert total([at(9, 40), at(9, 0)]) == 30, "40-min pair → 30 (and order-free)"
    assert total([at(9, 0), at(9, 10), at(23, 0)]) == 40, "10 + min(830, 30)"
    assert total([at(9, 0), at(9, 10), at(9, 20)]) == 20
    assert list(ct.gap_minutes_by_day([at(9, 0)], utc)) == [date(2026, 9, 8)], (
        "a day with stamps but no outgoing gap is present with 0"
    )


def test_a_gap_across_local_midnight_is_counted_once_on_the_earlier_day(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """R6: bucketing by day BEFORE gapping dropped every gap that crossed local
    midnight — up to 30 min per active midnight, silently, while op_min_basis
    went on claiming the full formula."""
    state = tmp_path / "state"
    _write_jsonl(
        state / f"{SESSION}.jsonl",
        [
            _user("2026-09-08T23:50:00.000Z", "before midnight"),
            _user("2026-09-09T00:05:00.000Z", "after midnight, same sitting"),
            _user("2026-09-09T00:20:00.000Z", "still going"),
        ],
    )
    row = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])[0]
    assert row["operator_prompt_gap_minutes_by_day"] == {"2026-09-08": 15, "2026-09-09": 15}, (
        "the 23:50 → 00:05 gap is attributed to the day of the EARLIER stamp"
    )
    assert row["operator_prompt_gap_minutes"] == 30, "per-day gapping read 15"


def test_operator_minutes_by_day_is_engaged_sorted_and_stamped(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Records written OUT of chronological order (a fork, a resumed session);
    by_day is sorted by date, and each day carries the gaps that START in it —
    including the two that cross midnight (R6)."""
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
    assert list(row["operator_prompt_gap_minutes_by_day"]) == [
        "2026-09-08",
        "2026-09-09",
        "2026-09-10",
    ]
    assert row["operator_prompt_gap_minutes_by_day"] == {
        "2026-09-08": 60,  # 14:00→14:40 (30, capped) + 14:40→next day 09:00 (30, capped)
        "2026-09-09": 70,  # 09:00→09:10 (10) + 09:10→23:00 (30) + 23:00→next day 08:00 (30)
        "2026-09-10": 0,  # a lone stamp has no outgoing gap
    }
    assert row["operator_prompt_gap_minutes"] == 130, "per-day gapping lost 60 across two midnights"
    assert row["op_min_basis"] == ct.OP_MIN_BASIS == "prompt-gap-30"


def test_want_prefilter_is_gone(ct: ModuleType) -> None:
    assert not hasattr(ct, "_want"), "structure decides, never a substring (A4)"


def test_esc_is_operator_activity(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """R13: `[Request interrupted` is the operator pressing Esc. The harness
    writes the row, but the act is theirs and it is timestamped — during a long
    tool turn it is often the ONLY evidence of a person at the keyboard, and
    excluding it made a session where someone sat and interrupted read as idle."""
    state = tmp_path / "state"
    _write_jsonl(
        state / f"{SESSION}.jsonl",
        [
            _user("2026-09-08T14:00:00.000Z", "run the long thing"),
            _user("2026-09-08T14:15:00.000Z", "[Request interrupted by user for tool use]"),
        ],
    )
    row = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])[0]
    assert row["active_transcripts"] == 1
    assert row["operator_prompt_gap_minutes"] == 15, "the prompt → Esc gap is interaction"


def test_a_new_harness_shape_trips_the_wire(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """R4: the prefix list is a DENYLIST read off today's records, so the NEXT
    harness shape counts as the operator silently — which is how the ⏺ family
    got in. A counted turn that opens like markup is reported on stderr; the
    excluded turns are counted in sources so contamination has a denominator."""
    state = tmp_path / "state"
    _write_jsonl(
        state / f"{SESSION}.jsonl",
        [
            _user("2026-09-08T14:00:00.000Z", "a real prompt"),
            _user("2026-09-08T14:05:00.000Z", "<command-name>/sync</command-name>"),
            _user("2026-09-08T14:06:00.000Z", "[Request interrupted by user]"),
            # tomorrow's harness shape: not in _HARNESS_PREFIXES, so it COUNTS
            _user("2026-09-08T14:10:00.000Z", "<turn-summary>the model spent 4m 2s on…"),
            _user("2026-09-08T14:12:00.000Z", "<system-reminder>meta</system-reminder>", isMeta=True),
            _user("2026-09-08T14:13:00.000Z", "<task-notification>\n<task-id>x</task-id>"),
        ],
    )  # fmt: skip
    assert ct.main(["--state-dir", str(state), "--no-gh", "--json", *COMMON]) == 0
    captured = capsys.readouterr()
    row = json.loads(captured.out)[0]
    assert row["sources"]["harness_turns_excluded"] == 2, "the system-reminder and the notification"
    lines = [ln for ln in captured.err.splitlines() if "opens like harness markup" in ln]
    assert len(lines) == 1, captured.err
    assert "<turn-summary>the model spent" in lines[0]
    assert "/sync" not in captured.err and "Request interrupted" not in captured.err, (
        "the two shapes that legitimately open with markup are exempt, not news"
    )


def test_ts_errors_are_counted_not_silent(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """R10: a naive stamp on a COUNTED record was dropped silently. Total
    contamination is caught by A17 (classified == 0 → n/a); partial
    contamination — one record type going naive — just lowers every column."""
    state = tmp_path / "state"
    _write_jsonl(
        state / f"{SESSION}.jsonl",
        [
            _user("2026-09-08T14:00:00.000Z", "counted"),
            _user("2026-09-08T14:20:00", "naive — dropped"),
            _assistant("2026-09-08T14:30:00", [{"type": "text", "text": "[UNVERIFIED] dropped"}]),
        ],
    )
    assert ct.main(["--state-dir", str(state), "--no-gh", "--json", *COMMON]) == 0
    row = json.loads(capsys.readouterr().out)[0]
    assert row["sources"]["transcript_ts_errors"] == 2
    assert row["sources"]["transcript_parse_errors"] == 0, "separate from JSON decode failures"
    assert row["unverified_tags"] == 0 and row["operator_prompt_gap_minutes"] == 0
    assert ct.main(["--state-dir", str(state), "--no-gh", *COMMON]) == 0
    assert "unparseable timestamp: 2" in capsys.readouterr().out


def test_same_uuid_different_payload_is_counted(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """R11: the dedupe keeps whichever record came first, so two records sharing
    a uuid but not a payload were resolved by FILE ORDER with nothing said. The
    digest does not change who wins — it makes the choice countable."""
    state = tmp_path / "state"
    original = _user("2026-09-08T14:00:00.000Z", "one", uuid="u1")
    _write_jsonl(
        state / f"{SESSION}.jsonl",
        [
            original,
            dict(original),  # a verbatim copy — the fork case, no choice to make
            _user("2026-09-08T15:00:00.000Z", "DIFFERENT", uuid="u1"),  # same uuid, other payload
        ],
    )
    row = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])[0]
    assert row["sources"]["duplicate_records"] == 2
    assert row["sources"]["uuid_conflicts"] == 1, "a verbatim copy is not a conflict; this one is"
    assert ct.main(["--state-dir", str(state), "--no-gh", *COMMON]) == 0
    assert "sharing a uuid with a DIFFERENT payload: 1" in capsys.readouterr().out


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
    assert row["panel_out_unresolved"] == 1
    assert row["panel_out_kb"] is None, (
        "R2: one unresolved result makes the sum a lower bound — n/a, not a number"
    )
    assert row["operator_prompt_gap_minutes"] == 0, "notifications are not the operator"

    assert ct.main(["--state-dir", str(state), "--no-gh", *COMMON]) == 0
    out = capsys.readouterr().out
    assert "panel calls whose result bytes could not be found: 1" in out
    assert "panel_out_kb and kb/pr render n/a" in out

    # deliver the missing notification: now every call resolves, so the sum IS
    # published — and it is the sum of the four bodies plus this one.
    recs.append(
        _notification_user("2026-09-08T14:22:00.000Z", "kccccccc3", "panel_consult", "c" * 900)
    )
    _write_jsonl(state / f"{SESSION}.jsonl", recs)  # fmt: skip
    row = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])[0]
    assert row["panel_out_unresolved"] == 0
    assert row["panel_out_kb"] == pytest.approx((2000 + 5000 + 3000 + 7000 + 900) / 1024, abs=0.01)


def test_task_notifications_are_keyed_by_session_and_task_id(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """R9: task ids are short and per-session. Two transcripts each run a panel
    call backgrounded as task ``k6k02myd2``; joining on the task id alone
    attaches whichever notification sorted first to BOTH calls."""
    state = tmp_path / "state"
    other = "33333333-2222-4333-8444-555555555555"
    task = "k6k02myd2"
    consult = "mcp__expert-panel__panel_consult"

    def _session(sid: str, tid: str, body_len: int) -> list[dict[str, Any]]:
        recs = [
            _assistant("2026-09-08T14:00:00.000Z", [_tool_use(consult, {"q": sid}, tid)]),
            _tool_result("2026-09-08T14:02:00.000Z", tid, _bg_stub("panel_consult", task)),
            _notification_user("2026-09-08T14:20:00.000Z", task, "panel_consult", "n" * body_len),
        ]
        return [{**r, "sessionId": sid, "uuid": f"{sid}-{i}"} for i, r in enumerate(recs)]

    _write_jsonl(state / f"{SESSION}.jsonl", _session(SESSION, "toolu_a", 1024))
    _write_jsonl(state / f"{other}.jsonl", _session(other, "toolu_b", 3072))
    row = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])[0]
    assert row["panel_calls"] == 2
    assert row["panel_out_unresolved"] == 0
    assert row["panel_out_kb"] == pytest.approx((1024 + 3072) / 1024, abs=0.01), (
        "each call got ITS OWN session's notification, not the first one keyed on the task id"
    )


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
    moved = [
        _assistant("2026-09-08T14:01:00.000Z", [_tool_use("mcp__expert-panel__panel_review", {"q": 1}, "toolu_moved")]),
        _tool_result("2026-09-08T14:02:00.000Z", "toolu_moved", _persisted_stub(stale_path, 4.0)),
    ]  # fmt: skip
    _write_jsonl(state / f"{SESSION}.jsonl", moved)
    rows = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])
    assert rows[0]["panel_out_kb"] == pytest.approx(4096 / 1024, abs=0.01), (
        "a relocated spill is found by basename under <state>/<session>/tool-results/"
    )
    assert rows[0]["panel_out_unresolved"] == 0


def test_named_but_missing_spill_is_unresolved_not_the_stub(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """R1: the old fallback published the ``<persisted-output>`` stub's own
    ~300 bytes as the panel's output — a false LOW that drifts DOWNWARD as
    ``tool-results/`` ages out, which is the worst direction for a cost metric."""
    state = tmp_path / "state"
    gone = Path("/Users/someone-else/.claude/projects/-x/") / SESSION / "tool-results" / "g.txt"
    _write_jsonl(
        state / f"{SESSION}.jsonl",
        [
            _assistant("2026-09-08T14:01:00.000Z", [_tool_use("mcp__expert-panel__panel_review", {"q": 1}, "toolu_gone")]),
            _tool_result("2026-09-08T14:02:00.000Z", "toolu_gone", _persisted_stub(gone, 900.0)),
        ],
    )  # fmt: skip
    row = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])[0]
    assert row["panel_calls"] == 1
    assert row["panel_out_unresolved"] == 1
    assert row["panel_out_kb"] is None, "n/a, not the stub's own bytes"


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
    _write_jsonl(
        state / f"{fresh}.jsonl",
        [_user("2026-09-10T09:00:00.000Z", "new session", sessionId=fresh)],
    )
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
    """Run 1 seeds. Between runs: one file is EDITED (mtime moves — and on this
    Mac an Edit mints a new inode with a new birthtime, M2), one is DELETED, one
    is NEW. Run 2 counts exactly the new name; the edit is not a creation; the
    deleted name stays tracked; the seed cohort is never new (R3)."""
    state = _full_state_dir(tmp_path)
    today = datetime.now(UTC).date()
    week_argv = ["--state-dir", str(state), "--no-gh", "--tz", "UTC",
                 "--since", today.isoformat(), "--through", today.isoformat()]  # fmt: skip
    first = _run_json(ct, capsys, [*week_argv, "--memory-time", "mtime"])[0]
    assert first["sources"]["memory_seen"]["seeded_this_run"] is True
    assert first["memory_new"] is None, (
        "O4: the seed run measures nothing — it only records the cohort, so n/a, not 0"
    )
    sidecar = state / "context_telemetry_seen.json"
    seeded = json.loads(sidecar.read_text())
    assert seeded["version"] == 2 and seeded["files"] == {}
    assert seeded["seed_basis"] == "mtime" and set(seeded["seed"]) == {
        "MEMORY.md", "feedback_old.md", "feedback_new.md", "project_x.md"
    }  # fmt: skip

    # Back-date the seed so the runs below sit AFTER it — which is what the run
    # after a seed really looks like, and the only state in which mem_new is
    # observable at all (O4). ``seeded_at`` is preserved by later runs (R15).
    seeded["seeded_at"] = "2026-01-01T00:00:00Z"
    sidecar.write_text(json.dumps(seeded), encoding="utf-8")

    mem = state / "memory"
    (mem / "feedback_old.md").write_text("- lesson, edited\n")  # an Edit: new inode + mtime now
    (mem / "project_x.md").unlink()
    (mem / "feedback_brand_new.md").write_text("- a new lesson\n")
    second = _run_json(ct, capsys, week_argv)[0]
    assert second["memory_new"] == 1, "only the never-seen name is new; the edit is not"
    assert second["memory_files"] == 4 and second["memory_feedback"] == 3, "4 − 1 deleted + 1 new"
    seen = second["sources"]["memory_seen"]
    assert seen["seeded_this_run"] is False
    assert seen["first_seen_this_run"] == ["feedback_brand_new.md"]
    assert seen["names_tracked"] == 5, "the deleted name stays in the map"
    stored = json.loads(sidecar.read_text())
    assert "project_x.md" in stored["seed"], "a deleted seed name is still not new later"
    assert stored["files"]["feedback_brand_new.md"].endswith("Z")
    assert second["sources"]["memory_seeded"] == 4, "the cohort does not grow"

    third = _run_json(ct, capsys, week_argv)[0]
    assert third["memory_new"] == 1, "a third run does not re-mint: first-seen is stable"
    assert third["sources"]["memory_seen"]["first_seen_this_run"] == []


def test_seeded_at_is_written_once_and_preserved(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """R15: ``seeded_at`` dates the SEED, so a later run that merely records a
    new name must not restamp it — otherwise the one field that says how old the
    baseline is always reads 'now'."""
    state = _full_state_dir(tmp_path)
    sidecar = state / "context_telemetry_seen.json"
    original = "2026-06-01T09:30:00Z"  # a seed from months ago, not "a second ago"
    sidecar.write_text(
        json.dumps(
            {
                "version": 2,
                "seeded_at": original,
                "seed_basis": "mtime",
                "seed": {"MEMORY.md": "2026-06-01T09:30:00Z"},
                "files": {},
            }
        )
    )
    (state / "memory" / "feedback_later.md").write_text("- later\n")
    row = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])[0]
    assert row["sources"]["memory_seen"]["first_seen_this_run"] == [
        "feedback_later.md", "feedback_new.md", "feedback_old.md", "project_x.md"
    ], "the sidecar is rewritten this run — which is exactly when a restamp would happen"  # fmt: skip
    assert json.loads(sidecar.read_text())["seeded_at"] == original, "rewritten, not restamped"
    assert row["sources"]["memory_seen"]["seeded_at"] == original


def test_legacy_v1_sidecar_becomes_the_seed_cohort(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """R3 migration: a v1 sidecar dated its whole cohort from a filesystem stamp
    and put it in ``files``, so those names would keep re-appearing as mem_new in
    the week of their seed stamp (on a fresh clone, the entire memory dir in one
    week). Read as v1, that map IS the seed cohort."""
    state = _full_state_dir(tmp_path)
    (state / "context_telemetry_seen.json").write_text(
        json.dumps(
            {
                "version": 1,
                "seeded_at": "2026-09-01T00:00:00Z",
                "seed_basis": "mtime",
                "files": {
                    "MEMORY.md": "2026-08-01T12:00:00Z",
                    "feedback_old.md": "2026-08-01T12:00:00Z",
                    "feedback_new.md": "2026-09-08T12:00:00Z",  # inside the reported week
                    "project_x.md": "2026-08-15T12:00:00Z",
                },
            }
        )
    )
    row = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])[0]
    assert row["memory_new"] == 0, "a v1-dated name is a seed, not an observation"
    assert row["sources"]["memory_seeded"] == 4
    assert row["sources"]["memory_seen"]["seeded_this_run"] is False, "not a reseed — a migration"
    assert row["sources"]["memory_seen"]["seeded_at"] == "2026-09-01T00:00:00Z"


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
    for wk in ("2026-08-24", "2026-08-31", "2026-09-07"):
        assert by_week[wk]["memory_new"] is None, (
            f"{wk}: O4 — the sidecar was seeded on this run, so every week here ends at or "
            "before the seed and the quantity was never observable"
        )


def test_corrupt_sidecar_reseeds_and_says_so(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = _full_state_dir(tmp_path)
    (state / "context_telemetry_seen.json").write_text("{not json")
    rows = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])
    assert rows[0]["sources"]["memory_seen"]["seeded_this_run"] is True
    assert json.loads((state / "context_telemetry_seen.json").read_text())["version"] == 2
    assert ct.main(["--state-dir", str(state), "--no-gh", *COMMON]) == 0
    capsys.readouterr()
    assert ct.main(["--state-dir", str(state), "--no-gh", *COMMON]) == 0
    out = capsys.readouterr().out
    assert "SEEDED this run" not in out, "the second run reads the sidecar it just wrote"


# ── helpers with load-bearing edge cases ────────────────────────────


def test_ssh_gmk_at_command_position(ct: ModuleType) -> None:
    """A11: ``ssh … gmk`` must be the command itself — flags, ports, jump hosts
    and users between them are fine; ``ssh gmk`` inside an echo, a grep pattern
    or a commit message is not."""
    ssh = [
        "ssh gmk systemctl status x",
        "ssh -A gmk-ts 'sudo cat /etc/sibyl/env'",
        "ssh dro@gmk 'psql -c \"select count(*) from alpha_event_ledger\"'",
        "ssh -i ~/.ssh/id_gmk gmk systemctl status x",
        "ssh -p 2222 dro@gmk systemctl status x",
        "ssh -o ConnectTimeout=5 -o BatchMode=yes gmk 'systemctl is-active x'",
        "ssh -J bastion gmk systemctl status x",
        "cd /Users/dro/rice/sibyl && ssh gmk 'systemctl status x' | head",
        "x=$(ssh gmk 'cat /etc/sibyl/env')",
        "sudo -u dro ssh gmk systemctl status x",
        "TERM=dumb LANG=C ssh gmk systemctl status x",
        "env FOO=bar ssh gmk systemctl status x",  # R12: an assignment AFTER a wrapper
        "sudo TERM=dumb ssh gmk systemctl status x",
        "timeout 30 ssh gmk 'systemctl status x'",
        "ssh gmk bash <<'EOF'\nsystemctl status x\nEOF",
    ]
    not_ssh = [
        "echo ssh gmk systemctl status x",
        'rg "ssh gmk systemctl" scripts/',
        "# ssh gmk systemctl status x",
        'git commit -m "fix: ssh gmk systemctl probe"',
        "systemctl status x",
        "sshfs gmk:/data /mnt",
        "ssh-keygen -R gmk",
    ]
    for cmd in ssh:
        assert ct.ssh_gmk_command(cmd), cmd
    for cmd in not_ssh:
        assert not ct.ssh_gmk_command(cmd), cmd
    # the probe classification composes ssh-at-command-position with a fact class
    assert ct.ssh_gmk_command("ssh gmk 'ls'") and not ct._GMK_FACT.search("ssh gmk 'ls'")
    assert ct._GMK_FACT.search("rg alpha_event_ledger src/") and not ct.ssh_gmk_command(
        "rg alpha_event_ledger src/"
    )


def test_oracle_calls_are_a_separate_column_from_probes(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A12: the legacy probes' fall to 0 is the migration signal only if the
    oracle's rise is visible beside it.

    R12: the oracle matcher reads the QUOTE-BLANKED command, so a mention inside
    quotes is not a call. The accepted cost of that rule is its mirror image —
    an oracle call written inside a quoted remote command is not counted either
    (an under-count, stated in CAVEATS). ``_GMK_FACT`` is deliberately NOT
    blanked: the fact class IS the payload of ``ssh gmk '…'``.
    """
    state = tmp_path / "state"
    cmds = [
        "ssh gmk systemctl status sibyl-dashboard.service",  # probe
        "ssh gmk 'sudo cat /etc/sibyl/env'",  # probe (fact class inside quotes)
        "uv run sibyl doctor state --json",  # oracle
        "echo 'run sibyl doctor state next time'",  # NOT an oracle: a mention
        'git commit -m "wire sibyl doctor state into the runbook"',  # NOT an oracle
        "ssh gmk 'cd ~/rice/sibyl && uv run sibyl doctor state'",  # NOT counted: quoted (R12)
        "uv run sibyl doctor --help",  # neither
    ]
    _write_jsonl(
        state / f"{SESSION}.jsonl",
        [
            _assistant(f"2026-09-08T14:0{i}:00.000Z", [_tool_use("Bash", {"command": c}, f"t{i}")])
            for i, c in enumerate(cmds)
        ],
    )
    rows = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])
    assert rows[0]["gmk_fact_probes"] == 2
    assert rows[0]["oracle_calls"] == 1, "the two quoted mentions and the quoted call are all out"


def test_unverified_msgs_counts_messages_not_tokens(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "state"
    _write_jsonl(
        state / f"{SESSION}.jsonl",
        [
            _assistant(
                "2026-09-08T14:01:00.000Z",
                [
                    {"type": "text", "text": "[UNVERIFIED] a; and again [UNVERIFIED] b"},
                    {"type": "text", "text": 'the placeholder "UNVERIFIED" quoted from CLAUDE.md'},
                ],
            ),
            _assistant("2026-09-08T14:02:00.000Z", [{"type": "text", "text": "one [UNVERIFIED]"}]),
            _assistant("2026-09-08T14:03:00.000Z", [{"type": "text", "text": "verified, cited"}]),
        ],
    )
    rows = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])
    assert rows[0]["unverified_tags"] == 4
    assert rows[0]["unverified_msgs"] == 2


def test_no_override_rate_is_published(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """O2 (amends A16): the numerator comes from the TRANSCRIPTS and the
    denominator's ``hook_blocks`` from the HOOK LOG — two populations with no
    join key. A16 gave the ratio a guard against 0/0, but no guard makes two
    unjoined populations a rate: ``ovr_rate = 1.00`` with zero blocks was a
    construction artifact, and either term can be rotated away on its own.

    Both counts stay, separately, and the reason they are not a ratio is
    published in CAVEATS rather than left for a reader to re-derive.
    """
    state = tmp_path / "state"
    _write_jsonl(state / f"{SESSION}.jsonl", _fixture_transcript())  # 1 override
    _write_jsonl(state / "hook_blocks.log", _fixture_hook_log())  # 2 blocks
    rows = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])
    row = rows[0]
    assert row["overrides"] == 1 and row["hook_blocks"] == 2, "both counts, on their own bases"
    assert "override_rate" not in row and "override_rate" not in ct.METRIC_KEYS
    assert not any("ovr_rate" == h for _, h in ct.COLUMNS)
    joined = " ".join(row["sources"]["caveats"])
    assert "no join key" in joined, "the reason is disclosed, not left to be re-derived"

    assert ct.main(["--state-dir", str(state), "--no-gh", *COMMON]) == 0
    out = capsys.readouterr().out
    assert "ovr_rate" not in out and "overrides / (blocks" not in out


def test_hook_error_rows_are_not_blocks(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """#2169's run_fail_open writes {predicate: hook_error, outcome: fail_open,
    command: <exception>} into the SAME file as _log_block. Live on 2026-09-10:
    12 such rows and zero blocks read as blocks=12. They are hook_errors."""
    state = tmp_path / "state"
    _write_jsonl(state / f"{SESSION}.jsonl", _fixture_transcript())  # 1 override
    crash = {
        "command": "JSONDecodeError: Expecting property name enclosed in double quotes: line 1",
        "hook": "citation_lint",
        "outcome": "fail_open",
        "predicate": "hook_error",
    }
    _write_jsonl(
        state / "hook_blocks.log",
        [
            *_fixture_hook_log(),
            {"ts": "2026-09-10T09:51:32Z", **crash},
            {"ts": "2026-09-10T09:52:08Z", **crash, "hook": "memory_write_gate"},
        ],
    )
    rows = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])
    row = rows[0]
    assert row["hook_blocks"] == 2 and row["hook_errors"] == 2
    assert row["hook_blocks_by_predicate"] == {"merge": 1, "systemctl": 1}, "no hook_error family"
    assert ct.main(["--state-dir", str(state), "--no-gh", *COMMON]) == 0
    out = capsys.readouterr().out
    assert "hook FAILURES" in out and "excluded from blocks: 2" in out


def test_hook_blocks_is_an_allowlist_on_the_outcome(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """R8: `blocks = everything that is not an error` made every FUTURE row type
    a block — including the `loaded` heartbeat row #2169 was asked for (D6),
    which would have read as enforcement that never happened. A row is a block
    only if it says `outcome: blocked`; anything else unrecognised is counted."""
    state = tmp_path / "state"
    _write_jsonl(state / f"{SESSION}.jsonl", _fixture_transcript())  # 1 override
    _write_jsonl(
        state / "hook_blocks.log",
        [
            *_fixture_hook_log(),  # 2 real blocks
            {"ts": "2026-09-09T08:00:00Z", "hook": "action_predicates", "outcome": "loaded"},
            {"ts": "2026-09-09T08:30:00Z", "hook": "citation_lint", "predicate": "merge:x"},
            {
                "ts": "2026-09-09T09:00:00Z",
                "hook": "citation_lint",
                "predicate": "hook_error",
                "outcome": "fail_open",
            },
        ],
    )
    row = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])[0]
    assert row["hook_blocks"] == 2, "the heartbeat and the outcome-less row are not blocks"
    assert row["hook_errors"] == 1
    assert row["hook_rows_unknown"] == 2, "per-week"
    assert row["sources"]["hook_rows_unknown_all_time"] == 2, "N4: whole-log, and NAMED whole-log"
    assert "hook_rows_unknown" not in row["sources"], "the ambiguous shared name is gone"
    assert row["hook_blocks_by_predicate"] == {"merge": 1, "systemctl": 1}
    assert ct.main(["--state-dir", str(state), "--no-gh", *COMMON]) == 0
    assert "neither `outcome: blocked` nor a hook failure: 2" in capsys.readouterr().out


def test_append_key_includes_tz_and_subagents(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A8: the same week under a different --tz or --no-subagents is a different
    observation and must not overwrite the other."""
    state = _full_state_dir(tmp_path)
    out = tmp_path / "telemetry.jsonl"
    base = ["--state-dir", str(state), "--no-gh", "--append", "--out", str(out),
            "--since", "2026-09-07", "--through", "2026-09-10", "--memory-time", "mtime"]  # fmt: skip
    assert ct.main([*base, "--tz", "UTC"]) == 0
    assert ct.main([*base, "--tz", "America/New_York"]) == 0
    assert ct.main([*base, "--tz", "UTC", "--no-subagents"]) == 0
    assert ct.main([*base, "--tz", "UTC"]) == 0  # same key as the first → replaced
    lines = [json.loads(line) for line in out.read_text().splitlines() if line.strip()]
    keys = [(r["week"], r["tz"], r["subagents"], r["computed_through"]) for r in lines]
    assert keys == [
        ("2026-09-07", "America/New_York", True, "2026-09-10"),
        ("2026-09-07", "UTC", False, "2026-09-10"),
        ("2026-09-07", "UTC", True, "2026-09-10"),
    ], "three distinct observations; the re-run replaced its own row (latest wins)"


def test_gh_at_the_cap_is_na_and_the_query_is_padded(
    ct: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A10: a list that hit --limit is a SHORT count → merged_prs and kb/pr n/a
    (live and from the cache it wrote); the merged:>= qualifier is one day
    before the first Monday."""
    state = _full_state_dir(tmp_path)
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        prs = [{"number": i, "mergedAt": "2026-09-08T10:00:00Z"} for i in range(ct.GH_LIMIT)]
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(prs), stderr="")

    monkeypatch.setattr(ct.subprocess, "run", fake_run)
    cache = tmp_path / "gh.json"
    rows = _run_json(ct, capsys, ["--state-dir", str(state), "--gh-cache", str(cache), *COMMON])
    assert len(calls) == 1 and "merged:>=2026-09-06" in calls[0], calls
    assert rows[0]["merged_prs"] is None and rows[0]["panel_kb_per_merged_pr"] is None
    assert rows[0]["sources"]["gh"] == {"mode": "live", "fetched_at": rows[0]["sources"]["gh"]["fetched_at"], "truncated": True}  # fmt: skip
    assert json.loads(cache.read_text())["truncated"] is True

    rows = _run_json(ct, capsys, ["--state-dir", str(state), "--gh-cache", str(cache), *COMMON])
    assert len(calls) == 1, "served from the cache"
    assert rows[0]["merged_prs"] is None and rows[0]["sources"]["gh"]["mode"] == "cache"
    assert ct.main(["--state-dir", str(state), "--gh-cache", str(cache), *COMMON]) == 0
    assert f"hit --limit {ct.GH_LIMIT}" in capsys.readouterr().out


def test_fork_duplicate_uuids_count_once(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A14: a --fork-session / /branch file repeats the parent's pre-fork
    records with the same uuids; every counted record has one uuid."""
    state = tmp_path / "state"
    parent = "11111111-2222-4333-8444-555555555555"
    fork = "99999999-2222-4333-8444-555555555555"
    shared = [
        _user("2026-09-08T14:00:00.000Z", "start", uuid="u1"),
        _assistant("2026-09-08T14:01:00.000Z", [_tool_use("mcp__expert-panel__panel_review", {"q": 1}, "t1")]) | {"uuid": "u2"},
        _tool_result("2026-09-08T14:02:00.000Z", "t1", "r" * 1024) | {"uuid": "u3"},
        _compact("2026-09-08T14:03:00.000Z") | {"uuid": "u4"},
    ]  # fmt: skip
    _write_jsonl(state / f"{parent}.jsonl", shared)
    _write_jsonl(
        state / f"{fork}.jsonl",
        # the copies keep the parent's sessionId; the post-fork record carries
        # the fork's own, which is what makes it the fork's to count (R7)
        [*shared, _user("2026-09-08T15:00:00.000Z", "post-fork", uuid="u5", sessionId=fork)],
    )
    rows = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])
    row = rows[0]
    assert row["panel_calls"] == 1 and row["compactions"] == 1
    assert row["panel_out_kb"] == pytest.approx(1.0, abs=0.01)
    assert row["operator_prompt_gap_minutes"] == 30, "14:00 and 15:00 once each: min(60, 30)"
    assert row["sources"]["duplicate_records"] == 4
    assert row["active_transcripts"] == 2, "the fork is a transcript of its own"


def test_fork_ownership_follows_session_id_not_file_order(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """R7: a copied record belongs to the transcript its ``sessionId`` names, not
    to whichever file sorted first. Under first-file-wins the SAME tree read
    active/starts = 1 or 2 depending on the fork's random uuid name."""
    parent = "55555555-2222-4333-8444-555555555555"

    def _tree(fork: str) -> dict[str, Any]:
        state = tmp_path / f"state-{fork[:4]}"
        shared = [
            _user("2026-09-08T14:00:00.000Z", "pre-fork", uuid="u1", sessionId=parent),
            _compact("2026-09-08T14:03:00.000Z") | {"uuid": "u2", "sessionId": parent},
        ]
        _write_jsonl(state / f"{parent}.jsonl", shared)
        _write_jsonl(
            state / f"{fork}.jsonl",
            [*shared, _user("2026-09-08T16:00:00.000Z", "post-fork", uuid="u3", sessionId=fork)],
        )
        return _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])[0]

    sorts_first = _tree("00000000-2222-4333-8444-555555555555")
    sorts_last = _tree("99999999-2222-4333-8444-555555555555")
    for label, row in (("fork sorts first", sorts_first), ("fork sorts last", sorts_last)):
        assert row["active_transcripts"] == 2, label
        assert row["session_starts"] == 2, f"{label}: each file's own first message"
        assert row["compactions"] == 1, f"{label}: the copied boundary counts once"
        assert row["sources"]["duplicate_records"] == 2, label
        assert row["sources"]["foreign_session_records"] == 2, f"{label}: visible, not silent"
        assert row["sources"]["unclassified_transcripts"] == [], label
    assert {k: sorts_first[k] for k in ct.METRIC_KEYS} == {
        k: sorts_last[k] for k in ct.METRIC_KEYS
    }, "every metric is independent of which name sorted first"


def test_a_file_of_only_duplicates_is_still_classified(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """R5: ``classified`` counts records this file CARRIED, not records this file
    won the dedupe for. Counting it after the ``duplicates`` ``continue`` left
    whichever file sorted second at ``classified == 0``, and A17 then reported it
    as having no classifiable record — for a full copy of both files, blank."""
    state = tmp_path / "state"
    first = "00000000-2222-4333-8444-555555555555"  # the copy sorts first
    parent = "11111111-2222-4333-8444-555555555555"
    shared = [
        _user("2026-09-08T14:00:00.000Z", "start", uuid="u1"),
        _compact("2026-09-08T14:03:00.000Z") | {"uuid": "u2"},
    ]
    _write_jsonl(state / f"{parent}.jsonl", shared)
    _write_jsonl(state / f"{first}.jsonl", shared)
    row = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])[0]
    assert row["sources"]["unclassified_transcripts"] == [], (
        "a file whose every record was counted elsewhere still classified them"
    )
    assert row["sources"]["duplicate_records"] == 2
    assert row["compactions"] == 1 and row["active_transcripts"] == 1


def test_nested_subagent_transcripts_are_found(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A15: the live tree holds <session>/subagents/workflows/<run>/agent-*.jsonl
    (291 files on 2026-09-10) that a one-level glob never saw."""
    state = tmp_path / "state"
    _write_jsonl(state / f"{SESSION}.jsonl", [_user("2026-09-08T14:00:00.000Z", "go")])
    _write_jsonl(state / SESSION / "subagents" / "agent-a1.jsonl", _fixture_subagent())
    nested = state / SESSION / "subagents" / "workflows" / "wf_a02c67db-b05" / "agent-a2.jsonl"
    _write_jsonl(nested, _fixture_subagent())
    _write_jsonl(
        state / SESSION / "tool-results" / "agent-not-a-transcript.jsonl", []
    )  # no subagents/ part
    rows = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])
    assert rows[0]["sources"]["subagent_transcripts"] == 2
    assert rows[0]["panel_calls"] == 2
    found = ct.find_transcripts(state, include_subagents=True)
    assert [p.name for p, side in found if side] == ["agent-a1.jsonl", "agent-a2.jsonl"]


def test_all_unparsed_transcript_is_na_not_zero(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A17: a uuid-named file whose records ALL fail classification (garbage
    lines, metadata-only records, naive timestamps) must not read as a quiet
    week of zeros."""
    state = tmp_path / "state"
    bad = state / f"{SESSION}.jsonl"
    bad.parent.mkdir()
    bad.write_text(
        "not json\n"
        + json.dumps({"type": "last-prompt", "timestamp": "2026-09-08T14:00:00.000Z"}) + "\n"
        + json.dumps(_user("2026-09-08T14:00:00", "naive stamp")) + "\n",
        encoding="utf-8",
    )  # fmt: skip
    rows = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])
    assert all(rows[0][k] is None for k in ct.METRIC_KEYS), "no classified record → n/a"
    assert rows[0]["sources"]["unclassified_transcripts"] == [str(bad)]
    assert rows[0]["sources"]["transcript_parse_errors"] == 1
    assert ct.main(["--state-dir", str(state), "--no-gh", *COMMON]) == 0
    assert "NO classifiable record" in capsys.readouterr().out

    good = "22222222-2222-4333-8444-555555555555"
    _write_jsonl(
        state / f"{good}.jsonl", [_user("2026-09-08T14:00:00.000Z", "real", sessionId=good)]
    )
    rows = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])
    assert rows[0]["active_transcripts"] == 1 and rows[0]["sources"]["transcripts"] == 1
    assert rows[0]["sources"]["unclassified_transcripts"] == [str(bad)]


def test_naive_timestamp_is_a_parse_error(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A18: a hook-log row without an offset is NOT assumed UTC — it would land
    4-5 h off in ET; the #2169 hooks emit Z by construction."""
    assert ct.parse_ts("2026-09-08T15:00:00") is None
    assert ct.parse_ts("2026-09-08T15:00:00Z") is not None
    assert ct.parse_ts("2026-09-08T11:00:00-04:00") == ct.parse_ts("2026-09-08T15:00:00Z")
    state = tmp_path / "state"
    state.mkdir()
    _write_jsonl(
        state / "citation_lint.log",
        [{"ts": "2026-09-08T15:00:00", "n_flagged": 5}, {"ts": "2026-09-08T16:00:00Z", "n_flagged": 1}],
    )  # fmt: skip
    rows = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])
    assert rows[0]["lint_fires"] == 1 and rows[0]["lint_flagged"] == 1
    assert rows[0]["sources"]["lint_log"]["parse_errors"] == 1

    only_naive = tmp_path / "naive"
    only_naive.mkdir()
    _write_jsonl(
        only_naive / "hook_blocks.log", [{"ts": "2026-09-08T16:00:00", "predicate": "merge:x"}]
    )
    rows = _run_json(ct, capsys, ["--state-dir", str(only_naive), "--no-gh", *COMMON])
    assert rows[0]["hook_blocks"] is None, "present, but no row parsed → n/a"
    assert ct.main(["--state-dir", str(only_naive), "--no-gh", *COMMON]) == 0
    assert "none of its 1 row(s) parsed" in capsys.readouterr().out


def test_memory_time_birthtime_unavailable_exits_2(
    ct: ModuleType,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A19: not a bare OSError traceback — exit 2 with the remedy."""
    state = _full_state_dir(tmp_path)

    def no_birthtime(p: Path, basis: str) -> tuple[datetime, str] | None:
        raise ct.MemoryTimeUnavailable(
            f"{p}: platform has no st_birthtime; use --memory-time auto|mtime"
        )

    monkeypatch.setattr(ct, "_creation_stamp", no_birthtime)
    rc = ct.main(["--state-dir", str(state), "--no-gh", "--memory-time", "birthtime", *COMMON[:6]])
    assert rc == 2
    assert "use --memory-time auto|mtime" in capsys.readouterr().err
    assert not (state / "context_telemetry_seen.json").exists(), "nothing was seeded"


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


# ── panel round 3: the honesty folds ────────────────────────────────


def test_op_min_basis_says_prompt_gap_not_engaged(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """N1: R14 retired the word "engaged" from the column name, the by-day key
    and the prose — and left it in ``op_min_basis``, the one field a machine
    reader parses, and interpolated into the footnote beside the correction.
    The basis string is the claim; it must not outlive the retraction."""
    state = _full_state_dir(tmp_path)
    row = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])[0]
    assert row["op_min_basis"] == f"prompt-gap-{ct.IDLE_CAP_MIN}"
    assert "engaged" not in json.dumps(row), "not in the row, not in its footnotes, not anywhere"

    assert ct.main(["--state-dir", str(state), "--no-gh", *COMMON]) == 0
    assert "engaged" not in capsys.readouterr().out, "the rendered footnote too"


def test_oracle_is_matched_at_command_position(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """N3: quote-blanking alone left a bare ``re.search``, so every UNQUOTED
    MENTION counted — a heredoc body, a ``cat >>`` payload, a PR comment being
    composed. On the live transcripts 2026-09-10 that was 6 of 8 "oracle calls".

    The anchor must not swing the other way: the only two real invocations this
    machine has ever run are path-qualified and behind wrappers
    (``&& time .venv/bin/sibyl doctor state``, ``; do /usr/bin/time -p
    .venv/bin/sibyl doctor state``), so those are the cases that decide the
    wrapper set — an anchor that drops them measures nothing.
    """
    calls = [
        "uv run sibyl doctor state --json",
        "cd /repo && time .venv/bin/sibyl doctor state --brief 2>&1 | tee /tmp/o.txt",
        "for s in flags units; do /usr/bin/time -p .venv/bin/sibyl doctor state --section $s; done",
        "SIBYL_DEBUG=1 sudo -u sibyl timeout 300 sibyl doctor state",
    ]
    mentions = [
        "cat >> notes.md <<'EOF'\nRun sibyl doctor state after the deploy.\nEOF",
        "echo the next step is sibyl doctor state",
        "rg -n sibyl.doctor.state scripts/",
        "git commit -m fixup && echo wire sibyl doctor state into the runbook",
    ]
    for cmd in calls:
        assert ct.oracle_call(cmd), cmd
    for cmd in mentions:
        assert not ct.oracle_call(cmd), cmd

    state = tmp_path / "state"
    _write_jsonl(
        state / f"{SESSION}.jsonl",
        [
            _assistant(f"2026-09-08T14:0{i}:00.000Z", [_tool_use("Bash", {"command": c}, f"t{i}")])
            for i, c in enumerate([*calls, *mentions])
        ],
    )
    row = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])[0]
    assert row["oracle_calls"] == len(calls), "every call, and only the calls"


def test_override_counts_only_a_leading_env_assignment(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """N3: an override disables the hook only as a LEADING env assignment of the
    command it prefixes. ``echo SIBYL_ACTION_PREDICATES_DISABLE=1`` and a grep
    for the name are talk about an override, not one."""
    overrides = [
        "SIBYL_ACTION_PREDICATES_DISABLE=1 gh pr merge 1",
        "cd /repo && SIBYL_ACTION_PREDICATES_DISABLE=1 git commit -m x",
        "env SIBYL_ACTION_PREDICATES_DISABLE=1 sudo systemctl stop sibyl-x.service",
        "TERM=dumb SIBYL_ACTION_PREDICATES_DISABLE=true just deploy",
    ]
    mentions = [
        "echo SIBYL_ACTION_PREDICATES_DISABLE=1",
        "rg -n SIBYL_ACTION_PREDICATES_DISABLE= scripts/",
        "gh pr merge 1 SIBYL_ACTION_PREDICATES_DISABLE=1",
        "git commit -m 'never set SIBYL_ACTION_PREDICATES_DISABLE=1'",
    ]
    for cmd in overrides:
        assert ct.override_command(cmd), cmd
    for cmd in mentions:
        assert not ct.override_command(cmd), cmd

    state = tmp_path / "state"
    _write_jsonl(
        state / f"{SESSION}.jsonl",
        [
            _assistant(f"2026-09-08T14:0{i}:00.000Z", [_tool_use("Bash", {"command": c}, f"t{i}")])
            for i, c in enumerate([*overrides, *mentions])
        ],
    )
    row = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])[0]
    assert row["overrides"] == len(overrides)
    joined = " ".join(row["sources"]["caveats"])
    assert "UNDER-count" in joined and "OVER-count" in joined, (
        "N3: the residual is TWO-SIDED and both directions are disclosed — the anchored "
        "matcher still misses a quoted override and still counts an unquoted heredoc line"
    )
    assert "overrides has the same two-sided residual" in joined, "overrides is named, not just ssh"


def test_unknown_hook_row_footnote_is_week_scoped(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """N4: the per-row ``hook_rows_unknown`` is week-scoped and the ``sources``
    one counts the WHOLE log — and the footnote to a week-scoped table printed
    the whole-log number under the week-scoped name. Both are published now,
    each labelled with its own basis."""
    state = tmp_path / "state"
    _write_jsonl(state / f"{SESSION}.jsonl", _fixture_transcript())
    unknown = {"hook": "action_predicates", "outcome": "loaded"}
    _write_jsonl(
        state / "hook_blocks.log",
        [
            {"ts": "2026-08-20T08:00:00Z", **unknown},  # 3 weeks BEFORE the window
            {"ts": "2026-08-21T08:00:00Z", **unknown},
            {"ts": "2026-08-22T08:00:00Z", **unknown},
            {"ts": "2026-09-08T08:00:00Z", **unknown},  # 1 inside it
        ],
    )
    row = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])[0]
    assert row["hook_rows_unknown"] == 1, "the week"
    assert row["sources"]["hook_rows_unknown_all_time"] == 4, "the whole log"

    assert ct.main(["--state-dir", str(state), "--no-gh", *COMMON]) == 0
    out = capsys.readouterr().out
    assert "in the weeks above that are neither" in out
    assert "hook failure: 1 " in out, "the WEEK's count leads the footnote to a week-scoped table"
    assert "4 in the whole log" in out, "the other basis is still published, and named"


def test_suspect_turn_tripwire_is_deduped_and_capped(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """N5: one stderr line per suspect TURN meant a new harness shape at 500
    rows paged 500 times — the tripwire becoming the noise it exists to prevent.
    One line per distinct prefix, capped, with the counts and the remainder."""
    state = tmp_path / "state"
    records = []
    ts = iter(f"2026-09-08T{h:02d}:{m:02d}:00.000Z" for h in range(8, 20) for m in (0, 20, 40))
    for kind in range(ct.SUSPECT_REPORT_MAX + 3):  # more distinct shapes than the cap
        for _ in range(4):  # each one repeated, so dedupe has something to do
            records.append(_user(next(ts), f"<new-harness-{kind}>a turn the denylist has not seen"))
    _write_jsonl(state / f"{SESSION}.jsonl", records)

    assert ct.main(["--state-dir", str(state), "--no-gh", *COMMON]) == 0
    err = capsys.readouterr().err
    tripwire = [ln for ln in err.splitlines() if "opens like harness markup" in ln]
    assert len(tripwire) == ct.SUSPECT_REPORT_MAX, f"capped, not {len(records)} lines"
    assert all("(×4)" in ln for ln in tripwire), "each line carries how many turns it stands for"
    assert "and 3 more distinct suspect prefix(es) (12 turn(s))" in err, "the remainder is stated"

    row = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])[0]
    assert row["sources"]["suspect_operator_turns"] == len(records)
    assert len(row["sources"]["suspect_operator_prefixes"]) == ct.SUSPECT_REPORT_MAX


def _forked_tree(state: Path, owner: str, other: str, foreign_uuid: str) -> None:
    """``other`` carries a record whose ``sessionId`` names ``owner`` — the R7
    drop. Whether ``owner`` really carries it is the point of the test."""
    _write_jsonl(
        state / f"{owner}.jsonl",
        [
            _user("2026-09-08T14:00:00.000Z", "pre-fork", uuid="u1", sessionId=owner),
            _compact("2026-09-08T14:03:00.000Z") | {"uuid": "u2", "sessionId": owner},
        ],
    )
    _write_jsonl(
        state / f"{other}.jsonl",
        [
            _user("2026-09-08T15:00:00.000Z", "copied", uuid=foreign_uuid, sessionId=owner),
            _user("2026-09-08T16:00:00.000Z", "own", uuid="u3", sessionId=other),
        ],
    )


def test_foreign_session_drop_is_verified_against_the_named_owner(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """N6: R7 skips a record because ANOTHER transcript's sessionId names it, on
    the theory that the named file counts it instead. The footnote asserted that
    theory ("were attributed by sessionId to the transcript that owns them") and
    nothing ever checked it. If it is wrong the record is dropped from every
    column — the silent loss this whole script exists to refuse. It is checked
    now, against the owner's own uuid set, and per-path counts are published."""
    owner = "11111111-2222-4333-8444-555555555555"
    other = "99999999-2222-4333-8444-555555555555"

    good = tmp_path / "verified"
    _forked_tree(good, owner, other, foreign_uuid="u1")  # u1 IS in the owner
    row = _run_json(ct, capsys, ["--state-dir", str(good), "--no-gh", *COMMON])[0]
    src = row["sources"]
    assert src["foreign_session_records"] == 1
    assert src["foreign_session_verified"] == 1 and src["foreign_session_orphans"] == 0
    assert src["foreign_session_by_path"] == {str(good / f"{other}.jsonl"): 1}, "WHERE it fired"
    assert ct.main(["--state-dir", str(good), "--no-gh", *COMMON]) == 0
    assert "1 VERIFIED present in that named owner" in capsys.readouterr().out

    orphaned = tmp_path / "orphan"
    _forked_tree(orphaned, owner, other, foreign_uuid="u404")  # u404 is NOWHERE else
    row = _run_json(ct, capsys, ["--state-dir", str(orphaned), "--no-gh", *COMMON])[0]
    src = row["sources"]
    assert src["foreign_session_verified"] == 0 and src["foreign_session_orphans"] == 1
    assert src["foreign_session_orphan_owners"] == {owner: 1}
    assert ct.main(["--state-dir", str(orphaned), "--no-gh", *COMMON]) == 0
    captured = capsys.readouterr()
    assert "ORPHANED" in captured.out and "dropped from every column above" in captured.out
    assert "SILENT DROPS" in captured.err, "and it says so on stderr, not only in a footnote"


def _cross_session_panel_tree(state: Path, notifier_sessions: list[str]) -> None:
    """A panel call in one session; its ``<task-notification>`` in another (or,
    for the ambiguous case, in two others under the same short task id)."""
    caller = "11111111-2222-4333-8444-555555555555"
    _write_jsonl(
        state / f"{caller}.jsonl",
        [
            _assistant("2026-09-08T14:00:00.000Z", [], sidechain=False)
            | {"sessionId": caller, "uuid": "a0"},
            _assistant(
                "2026-09-08T14:05:00.000Z",
                [_tool_use("mcp__expert-panel__panel_review", {"q": 1}, "toolu_p")],
            )
            | {"sessionId": caller, "uuid": "a1"},
            _tool_result("2026-09-08T14:07:00.000Z", "toolu_p", _bg_stub("panel_review", "k6k0z"))
            | {"sessionId": caller, "uuid": "a2"},
        ],
    )
    for i, sid in enumerate(notifier_sessions):
        _write_jsonl(
            state / f"{sid}.jsonl",
            [
                _user(
                    "2026-09-08T14:30:00.000Z",
                    _notification("k6k0z", "panel_review", "r" * (1024 * (i + 1))),
                    sessionId=sid,
                    uuid=f"n{i}",
                )
            ],
        )


def test_panel_join_falls_back_to_a_task_id_that_is_unique(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """O1: R9's exact ``(session_id, task_id)`` key takes the RECORD's session on
    both sides, so a call recorded in session A whose notification landed in
    session B never joins — and that week's panel_out_kb goes n/a permanently.
    Falling back to the task id alone is safe exactly when it is unique."""
    state = tmp_path / "unique"
    _cross_session_panel_tree(state, ["22222222-2222-4333-8444-555555555555"])
    row = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])[0]
    assert row["panel_calls"] == 1 and row["panel_out_unresolved"] == 0
    assert row["panel_out_kb"] == pytest.approx(1.0, abs=0.01), "the other session's body, joined"
    assert row["sources"]["panel_out_cross_session"] == 1
    assert row["sources"]["panel_out_task_id_ambiguous"] == 0
    assert ct.main(["--state-dir", str(state), "--no-gh", *COMMON]) == 0
    assert "joined on the task id alone: 1" in capsys.readouterr().out


def test_panel_join_refuses_a_task_id_two_sessions_share(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """O1's other half: a task id is short and per-session, so two sessions can
    hold the same one. Attaching one of them at random is worse than n/a."""
    state = tmp_path / "ambiguous"
    _cross_session_panel_tree(
        state,
        ["22222222-2222-4333-8444-555555555555", "33333333-2222-4333-8444-555555555555"],
    )
    row = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])[0]
    assert row["panel_out_unresolved"] == 1 and row["panel_out_kb"] is None
    assert row["sources"]["panel_out_cross_session"] == 0
    assert row["sources"]["panel_out_task_id_ambiguous"] == 1
    assert ct.main(["--state-dir", str(state), "--no-gh", *COMMON]) == 0
    assert "two sessions share a task id: 1" in capsys.readouterr().out


def test_panel_out_kb_resolved_is_json_only(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """O3: R2 blanks ``panel_out_kb`` when any call is unresolved, because a sum
    missing an unknown number of results is a lower bound, not a measurement.
    The partial sum is still worth having — in ``--json``, where a reader is
    reading keys, never in the table, where a number is taken at face value."""
    state = tmp_path / "state"
    caller = SESSION
    _write_jsonl(
        state / f"{caller}.jsonl",
        [
            _assistant(
                "2026-09-08T14:05:00.000Z",
                [_tool_use("mcp__expert-panel__panel_review", {"q": 1}, "toolu_ok")],
            ),
            _tool_result("2026-09-08T14:06:00.000Z", "toolu_ok", "r" * 2048),
            _assistant(
                "2026-09-08T14:08:00.000Z",
                [_tool_use("mcp__expert-panel__panel_consult", {"q": 2}, "toolu_lost")],
            ),
            _tool_result(
                "2026-09-08T14:09:00.000Z", "toolu_lost", _bg_stub("panel_consult", "gone7")
            ),
        ],
    )
    row = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])[0]
    assert row["panel_calls"] == 2 and row["panel_out_unresolved"] == 1
    assert row["panel_out_kb"] is None, "R2 stands: no lower bound published as a number"
    assert row["panel_out_kb_resolved"] == pytest.approx(2.0, abs=0.01), "the partial sum, labelled"
    assert "panel_out_kb_resolved" not in [k for k, _ in ct.COLUMNS]

    assert ct.main(["--state-dir", str(state), "--no-gh", *COMMON]) == 0
    out = capsys.readouterr().out
    table = out.split("\n\n")[0]
    assert "panel_out_kb_resolved" not in table.splitlines()[0], "not a table column"
    assert "panel_out_kb_resolved in --json" in out, "but the footnote says where to find it"


def test_memory_new_is_na_for_weeks_that_ended_before_the_seed(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """O4: before the sidecar existed this script observed nothing, so
    ``memory_new`` for a week that ended at or before the seed date is
    UNOBSERVABLE — exactly what R2 fixed for ``panel_out_kb`` in this same PR,
    and it read 0 (which a reader takes as "no lesson was written")."""
    state = _full_state_dir(tmp_path)
    sidecar = state / "context_telemetry_seen.json"
    sidecar.write_text(
        json.dumps(
            {
                "version": 2,
                "seeded_at": "2026-09-02T12:00:00Z",  # a Wednesday, mid-window
                "seed_basis": "mtime",
                "seed": {
                    "MEMORY.md": "2026-08-01T12:00:00Z",
                    "feedback_old.md": "2026-08-01T12:00:00Z",
                    "project_x.md": "2026-08-15T12:00:00Z",
                },
                "files": {"feedback_new.md": "2026-09-09T12:00:00Z"},
            }
        ),
        encoding="utf-8",
    )
    rows = _run_json(
        ct,
        capsys,
        ["--state-dir", str(state), "--no-gh", "--tz", "UTC", "--memory-time", "mtime",
         "--since", "2026-08-24", "--through", "2026-09-10"],
    )  # fmt: skip
    by_week = {r["week"]: r for r in rows}
    assert by_week["2026-08-24"]["memory_new"] is None, "ended 08-30, before the 09-02 seed"
    assert by_week["2026-08-31"]["memory_new"] == 0, (
        "ends 09-06, after the seed: observable, and a measured 0 — the week the seed "
        "happened is where the metric starts, not where it is blank"
    )
    assert by_week["2026-09-07"]["memory_new"] == 1, "the one first-seen name"

    assert ct.main(
        ["--state-dir", str(state), "--no-gh", "--tz", "UTC", "--memory-time", "mtime",
         "--since", "2026-08-24", "--through", "2026-09-10"]
    ) == 0  # fmt: skip
    assert "a week ENDING on or before that seed date reads n/a" in capsys.readouterr().out
