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


def _tool_result(ts: str) -> dict[str, Any]:
    return {
        "parentUuid": "p",
        "isSidechain": False,
        "type": "user",
        "message": {
            "role": "user",
            "content": [{"tool_use_id": "toolu_x", "type": "tool_result", "content": "ok"}],
        },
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


def _tool_use(name: str, inp: dict[str, Any]) -> dict[str, Any]:
    return {"type": "tool_use", "id": "toolu_x", "name": name, "input": inp}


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
GMK_PROBE = "ssh gmk 'systemctl is-active sibyl-dashboard.service'"


def _fixture_transcript() -> list[dict[str, Any]]:
    """Two operator messages 40 min apart, 1 compaction, 1 gmk probe, 1 panel
    call (~3 KB), 1 Agent call, one [UNVERIFIED] — plus the records that must
    NOT count: a tool_result, an isMeta turn, a compact summary, a slash-command
    echo, and a Bash call that is ssh-gmk but not a fact probe."""
    return [
        _user("2026-09-08T14:00:00.000Z", "Build the harvester."),
        _assistant("2026-09-08T14:01:00.000Z", [_tool_use("Bash", {"command": GMK_PROBE})]),
        _tool_result("2026-09-08T14:01:05.000Z"),
        _assistant(
            "2026-09-08T14:02:00.000Z",
            [_tool_use("Bash", {"command": "ssh gmk 'ls /home/dro/rice/sibyl'"})],
        ),
        _tool_result("2026-09-08T14:02:05.000Z"),
        _assistant(
            "2026-09-08T14:05:00.000Z",
            [_tool_use("mcp__expert-panel__panel_review", PANEL_INPUT)],
        ),
        _tool_result("2026-09-08T14:06:00.000Z"),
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
        _user("2026-09-08T14:21:00.000Z", "<command-name>/compact</command-name>"),
        _assistant(
            "2026-09-08T14:30:00.000Z",
            [
                {
                    "type": "text",
                    "text": "The unit is active [UNVERIFIED] — I did not run systemctl.",
                }
            ],
        ),
        _user("2026-09-08T14:40:00.000Z", "Thanks, continue."),
        _assistant(
            "2026-09-08T14:41:00.000Z",
            [_tool_use("Bash", {"command": "SIBYL_ACTION_PREDICATES_DISABLE=1 gh pr merge 1"})],
        ),
        # Pseudo-turns AFTER the last operator message: if any of these counted,
        # operator_minutes would read 58, not 40.
        _user("2026-09-08T14:55:00.000Z", "<local-command-stdout>Compacted</local-command-stdout>"),
        _user(
            "2026-09-08T14:58:00.000Z", "<system-reminder>late meta</system-reminder>", isMeta=True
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
            [_tool_use("mcp__expert-panel__panel_consult", {"question": "q"})],
            sidechain=True,
        ),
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

    assert row["sessions"] == 1
    assert row["operator_minutes"] == 40, "2 operator messages 40 min apart; pseudo-turns excluded"
    assert row["compactions"] == 1
    assert row["unverified_tags"] == 1
    assert row["gmk_fact_probes"] == 1, "the bare `ssh gmk ls` is not a fact probe"
    assert row["agents_spawned"] == 1
    assert row["overrides"] == 1

    assert row["panel_calls"] == 2, "parent panel_review + subagent panel_consult"
    expected_kb = len(json.dumps(PANEL_INPUT)) / 1024 + len(json.dumps({"question": "q"})) / 1024
    assert row["panel_input_kb"] == pytest.approx(expected_kb, abs=0.01)
    assert 2.9 < row["panel_input_kb"] < 3.2

    assert row["lint_fires"] == 2
    assert row["lint_flagged"] == 5
    assert row["hook_blocks"] == 2
    assert row["hook_blocks_by_predicate"] == {"merge": 1, "systemctl": 1}

    assert row["merged_prs"] == 2
    assert row["panel_kb_per_merged_pr"] == pytest.approx(expected_kb / 2, abs=0.01)
    assert row["sources"]["gh"]["mode"] == "cache", "a fresh cache means gh is never called"

    assert row["memory_files"] == 4
    assert row["memory_feedback"] == 2
    assert row["memory_new"] == 1
    assert row["sources"]["memory_time_basis"] == "mtime"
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
    assert rows[0]["sessions"] == 1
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
    assert row["sessions"] == 1 and row["compactions"] == 1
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
    assert rows[0]["sessions"] is None, "a non-UUID .jsonl is not a transcript"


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
    assert rows[0]["sessions"] == 1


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
    assert by_week["2026-09-07"]["sessions"] == 1
    assert by_week["2026-09-14"]["sessions"] == 1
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
    assert by_week["2026-09-07"]["sessions"] == 1
    assert by_week["2026-09-07"]["operator_minutes"] == 2
    assert by_week["2026-09-14"]["sessions"] == 0


def test_events_after_computed_through_are_excluded(
    ct: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "state"
    _write_jsonl(
        state / f"{SESSION}.jsonl",
        [_user("2026-09-08T14:00:00.000Z", "in"), _compact("2026-09-12T14:00:00.000Z")],
    )
    rows = _run_json(ct, capsys, ["--state-dir", str(state), "--no-gh", *COMMON])
    assert rows[0]["sessions"] == 1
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
    assert "| 2026-09-07 | 1 | 40 | 1 | 1 |" in proc.stdout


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
