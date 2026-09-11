"""Real-payload smoke for the five Claude Code hook entry points.

``fixtures/hook_payload_write.json`` and ``fixtures/hook_payload_stop.json`` are
VERBATIM captures of what the Claude Code harness writes to a hook's stdin —
taken 2026-09-10 by registering a temporary capture hook on the ``Write``
matcher and on ``Stop`` and driving a real session — with absolute paths under
the home directory rewritten to ``~`` and nothing else edited. A fixture that
does not model its source cannot catch a source bug, so the shape (``cwd``,
``transcript_path``, ``hook_event_name``, ``tool_input``, ``effort``,
``prompt_id``, ``background_tasks`` …) is the harness's own, not a hand-written
guess. Two facts the capture settled and these tests now pin:

* the harness sets ``CLAUDE_TOOL_INPUT`` **not at all** — stdin is the only
  channel, so it must be parsed first and the env var is a fallback;
* the payload is a single line of well-formed JSON, so a ``JSONDecodeError``
  from a hook is evidence about the *sender*, never a reason to crash.

The regression: ``read_payload`` called ``json.loads`` bare, so anything that
was not JSON raised out of it into ``run_fail_open``, which logged the
exception message and discarded the input. A malformed payload was therefore
indistinguishable from a hook that had crashed on its own logic. It is now
treated as ABSENT — ``{}`` plus ONE ``hook_error`` row carrying an excerpt.

Every entry point is driven as a subprocess exactly as ``.claude/settings.json``
invokes it, with every state path redirected into ``tmp_path`` so a test can
never touch the operator's real logs or auto-memory.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_SCRIPTS = _REPO / "scripts"
_FIXTURES = Path(__file__).resolve().parent / "fixtures"

# The five commands .claude/settings.json registers.
ENTRY_POINTS = [
    "_claude_memory_write_gate.py",
    "citation_lint.py",
    "_claude_action_predicates.py",
    "_claude_action_predicates.sh",
    "_claude_compact_reinject.sh",
]

FIXTURES = [
    "hook_payload_write.json",
    "hook_payload_stop.json",
    "hook_payload_subagent_pretooluse.json",
]

#: NOT a capture. Zero sidechain transcripts exist on this machine to sample — all
#: 20 files under ``~/.claude/projects/`` carry ``isSidechain: false`` — so this
#: payload and ``subagent_transcript.jsonl`` are a RECONSTRUCTION built from the
#: captured PreToolUse shape plus the marker. A real capture during a Task run is
#: still owed (round 3, T14/O2); until then the detector it pins is unverified,
#: and the fail-open it guards is backstopped by ``empty_transcript``.
RECONSTRUCTED_FIXTURES = ["hook_payload_subagent_pretooluse.json", "subagent_transcript.jsonl"]


def _payload(name: str) -> str:
    return (_FIXTURES / name).read_text(encoding="utf-8")


def _isolated_env(tmp_path: Path) -> dict[str, str]:
    """Every hook-owned state path pointed into ``tmp_path``.

    ``CLAUDE_CONFIG_DIR`` covers the derived ``<config>/projects/<slug>/`` paths;
    the explicit log vars cover the two files that take an env override.
    """
    env = dict(os.environ)
    env.pop("CLAUDE_TOOL_INPUT", None)
    env.update(
        CLAUDE_CONFIG_DIR=str(tmp_path / "config"),
        SIBYL_HOOK_BLOCKS_LOG=str(tmp_path / "hook_blocks.log"),
        SIBYL_CITATION_LINT_LOG=str(tmp_path / "citation_lint.log"),
        SIBYL_MEMORY_DIR=str(tmp_path / "memory"),
        SIBYL_HANDOFF_ROOT=str(tmp_path / "handoff"),
    )
    return env


def _run(entry: str, payload: str, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(_SCRIPTS / entry)],
        input=payload,
        capture_output=True,
        text=True,
        timeout=60,
        cwd=str(_REPO),
        env=_isolated_env(tmp_path),
        check=False,
    )


def _rows(tmp_path: Path) -> list[dict[str, object]]:
    log = tmp_path / "hook_blocks.log"
    if not log.exists():
        return []
    return [
        json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def _hook_errors(tmp_path: Path) -> list[dict[str, object]]:
    return [r for r in _rows(tmp_path) if r.get("predicate") == "hook_error"]


# ── the captured payloads are what we think they are ────────────────


@pytest.mark.parametrize("fixture", FIXTURES)
def test_fixture_is_a_single_line_json_object(fixture: str) -> None:
    """Guards the fixture itself: a reformatted capture is no longer the capture."""
    raw = _payload(fixture)
    assert raw.count("\n") == 1, "capture must stay one line, as the harness sends it"
    data = json.loads(raw)
    assert isinstance(data, dict)
    assert data["hook_event_name"] in {"PreToolUse", "Stop"}
    if fixture in RECONSTRUCTED_FIXTURES:
        # A reconstruction buys no fidelity from redaction, and `~` cost it real
        # coverage: `Path('~/…').is_file()` is always False, so the primary
        # `transcript_path` branch every consumer takes first was never exercised
        # from this fixture (round 3, T14). Its paths are absolute and usable; the
        # sibling `subagent_transcript.jsonl` already spells them out in full.
        assert Path(data["cwd"]).is_absolute(), "a reconstruction must be usable as written"
    else:
        assert data["cwd"].startswith("~"), "home paths must stay redacted in a CAPTURE"


# ── every entry point survives a real payload ───────────────────────


@pytest.mark.parametrize("fixture", FIXTURES)
@pytest.mark.parametrize("entry", ENTRY_POINTS)
def test_entry_point_accepts_real_payload(entry: str, fixture: str, tmp_path: Path) -> None:
    proc = _run(entry, _payload(fixture), tmp_path)
    assert proc.returncode == 0, (
        f"{entry} on {fixture} exited {proc.returncode}: {proc.stderr[-800:]}"
    )
    assert not _hook_errors(tmp_path), (
        f"{entry} recorded a hook_error on a REAL payload: {_hook_errors(tmp_path)}"
    )
    assert "Traceback" not in proc.stderr, f"{entry} printed a traceback: {proc.stderr[-800:]}"


# ── malformed input is ABSENT, not fatal ────────────────────────────


@pytest.mark.parametrize(
    "raw",
    [
        "{",  # the exact shape logged 12× on 2026-09-10: '{' then EOF
        "{'session_id': 'x'}",  # a Python repr, not JSON
        "{{}}",
        "not json at all",
        "[1, 2, 3]",  # valid JSON, but not an object
        "\x00\x01binary",
    ],
    ids=["bare-brace", "python-repr", "double-brace", "prose", "json-array", "binary"],
)
@pytest.mark.parametrize("entry", ENTRY_POINTS)
def test_entry_point_fails_open_on_malformed_payload(entry: str, raw: str, tmp_path: Path) -> None:
    """A hook handed junk allows the action; it never wedges the session."""
    proc = _run(entry, raw, tmp_path)
    assert proc.returncode == 0, (
        f"{entry} exited {proc.returncode} on {raw!r}: {proc.stderr[-800:]}"
    )
    assert "Traceback" not in proc.stderr, f"{entry} crashed on {raw!r}: {proc.stderr[-800:]}"


def test_malformed_payload_is_recorded_once_with_an_excerpt(tmp_path: Path) -> None:
    """The row must name the HOOK and carry the input — the old one had neither."""
    proc = _run("_claude_memory_write_gate.py", "{", tmp_path)
    assert proc.returncode == 0
    errors = _hook_errors(tmp_path)
    assert len(errors) == 1, f"expected exactly one hook_error row, got {errors}"
    row = errors[0]
    assert row["hook"] == "memory_write_gate"
    assert row["outcome"] == "fail_open"
    assert "unparseable payload on stdin" in str(row["command"])
    assert "'{'" in str(row["command"]), "the offending input must be in the row"


def test_excerpt_is_truncated(tmp_path: Path) -> None:
    """A payload can carry a whole file's ``content``; the log must not."""
    secret_tail = "TAIL_THAT_MUST_NOT_BE_LOGGED"
    _run("_claude_memory_write_gate.py", "{" + ("x" * 500) + secret_tail, tmp_path)
    command = str(_hook_errors(tmp_path)[0]["command"])
    assert secret_tail not in command
    assert len(command) < 200


# ── read_payload's own contract ─────────────────────────────────────


def _read_payload_via(stdin: str, tmp_path: Path, env_input: str | None = None) -> str:
    """Run ``read_payload`` in a child and return its JSON result."""
    env = _isolated_env(tmp_path)
    if env_input is not None:
        env["CLAUDE_TOOL_INPUT"] = env_input
    code = (
        "import json,sys;"
        f"sys.path.insert(0, {str(_SCRIPTS)!r});"
        "import _claude_hook_common as c;"
        "print(json.dumps(c.read_payload('probe')))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        input=stdin,
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
        check=True,
    )
    return proc.stdout.strip()


def test_stdin_is_parsed_before_the_env_fallback(tmp_path: Path) -> None:
    """stdin is authoritative — a stale CLAUDE_TOOL_INPUT must not win."""
    out = json.loads(
        _read_payload_via(_payload("hook_payload_write.json"), tmp_path, env_input="{")
    )
    assert out["tool_name"] == "Write"
    assert not _hook_errors(tmp_path)


def test_env_fallback_used_only_when_stdin_is_empty(tmp_path: Path) -> None:
    out = json.loads(_read_payload_via("", tmp_path, env_input='{"tool_name":"FromEnv"}'))
    assert out["tool_name"] == "FromEnv"


def test_non_json_env_fallback_is_absent_not_fatal(tmp_path: Path) -> None:
    assert json.loads(_read_payload_via("", tmp_path, env_input="/not/json/at/all")) == {}
    errors = _hook_errors(tmp_path)
    assert len(errors) == 1
    assert "CLAUDE_TOOL_INPUT" in str(errors[0]["command"])


def test_absent_payload_is_silent(tmp_path: Path) -> None:
    """No input at all is normal, not an error — it must not log."""
    assert json.loads(_read_payload_via("", tmp_path)) == {}
    assert not _rows(tmp_path)


# ── R15: a payload that is not the shape we expect is REPORTED ──────


def test_non_object_json_is_a_recorded_schema_error(tmp_path: Path) -> None:
    """`[1, 2]` decodes cleanly and is not a payload. It used to come back as {} —
    indistinguishable from 'absent' — so a harness that changed the top-level shape
    would no-op every predicate with zero telemetry."""
    assert json.loads(_read_payload_via("[1, 2]", tmp_path)) == {}
    errors = _hook_errors(tmp_path)
    assert len(errors) == 1, errors
    assert "non-object payload (list)" in str(errors[0]["command"])
    assert errors[0]["outcome"] == "fail_open"


@pytest.mark.parametrize(
    "entry,tool",
    [("_claude_action_predicates.py", "Bash"), ("_claude_memory_write_gate.py", "Write")],
)
def test_missing_tool_name_is_a_schema_mismatch_row(entry: str, tool: str, tmp_path: Path) -> None:
    """No default. `payload.get("tool_name", "Bash")` meant a renamed field left the
    predicate reading a value the payload never carried, silently."""
    payload = json.loads(_payload("hook_payload_write.json"))
    payload.pop("tool_name")
    payload["tool_input"] = {"command": "gh pr merge 2112", "file_path": "/x/y.md", "content": "z"}
    proc = _run(entry, json.dumps(payload), tmp_path)
    assert proc.returncode == 0, proc.stderr[-500:]
    errors = _hook_errors(tmp_path)
    assert len(errors) == 1, errors
    assert "schema mismatch: no tool_name" in str(errors[0]["command"])
    assert "hook_event_name" in str(errors[0]["command"])  # the keys it DID carry


def test_a_stop_payload_has_no_tool_name_and_that_is_not_an_error(tmp_path: Path) -> None:
    """The captured Stop payload legitimately carries no tool_name; a PreToolUse hook
    handed one is OUT OF SCOPE, not broken."""
    proc = _run("_claude_action_predicates.py", _payload("hook_payload_stop.json"), tmp_path)
    assert proc.returncode == 0
    assert not _hook_errors(tmp_path)


# ── R20: the outcome enum is one constant, shared by both languages ──


def test_outcome_enum_is_pinned_and_shared_with_the_shell_appender() -> None:
    """#2170's telemetry fold allowlists `outcome == "blocked"`. This head emitted
    `"block"`, and no test on either side could see the divergence because each read
    only its own spelling."""
    sys.path.insert(0, str(_SCRIPTS))
    import _claude_hook_common as common

    assert common.OUTCOME_BLOCKED == "blocked"
    assert common.OUTCOMES == {"blocked", "fail_open", "ok"}
    shell = (_SCRIPTS / "_claude_hook_log.sh").read_text(encoding="utf-8")
    assert f'HOOK_OUTCOME_BLOCKED="{common.OUTCOME_BLOCKED}"' in shell
    assert f'HOOK_OUTCOME_FAIL_OPEN="{common.OUTCOME_FAIL_OPEN}"' in shell
    assert f'HOOK_OUTCOME_OK="{common.OUTCOME_OK}"' in shell
    # No hook may spell it any other way.
    for name in ("_claude_action_predicates.py", "_claude_memory_write_gate.py"):
        src = (_SCRIPTS / name).read_text(encoding="utf-8")
        assert '"outcome": "block"' not in src
        assert '"outcome": "blocked"' not in src, f"{name} should use the shared constant"


# ── R20: the SessionStart heartbeat ─────────────────────────────────


@pytest.mark.parametrize("source", ["startup", "resume", "compact"])
def test_session_start_writes_a_loaded_heartbeat_row(source: str, tmp_path: Path) -> None:
    """Every other row is a failure, so silence could mean 'nothing tripped' OR 'the
    hooks were never installed'. The heartbeat separates them.

    ROUND 3 (T15/O1) pinned the SHAPE and the CADENCE. The row carries the same
    five keys every enforcement row carries — it used to emit an ``event`` key and
    NO ``predicate``, a second schema in one log file that any reader requiring
    ``predicate`` would have choked on. And it fires on startup|resume only: a
    compaction is not a new session, and the re-injection is its own evidence.
    """
    payload = json.dumps({"hook_event_name": "SessionStart", "source": source})
    proc = _run("_claude_compact_reinject.sh", payload, tmp_path)
    assert proc.returncode == 0, proc.stderr[-500:]
    beats = [r for r in _rows(tmp_path) if r.get("predicate") == "session:loaded"]
    assert len(beats) == (0 if source == "compact" else 1), _rows(tmp_path)
    if beats:
        # the enforcement-row schema, key for key, plus `source`
        assert set(beats[0]) == {"ts", "hook", "predicate", "command", "outcome", "source"}
        assert beats[0]["hook"] == "session_guards"
        assert beats[0]["command"] == ""
        assert beats[0]["outcome"] == "ok"  # #2170 allowlists "blocked": not-a-block
        assert beats[0]["source"] == source
    assert not [r for r in _rows(tmp_path) if "event" in r], "the second schema is retired"
    assert not _hook_errors(tmp_path)
    # Only a compaction re-injects.
    assert ("RE-INJECTED" in proc.stdout) == (source == "compact")


def test_settings_registers_the_reinject_hook_for_all_three_sources() -> None:
    settings = json.loads((_SCRIPTS.parent / ".claude" / "settings.json").read_text())
    matchers = [
        grp.get("matcher")
        for grp in settings["hooks"]["SessionStart"]
        if any(h["command"].endswith("_claude_compact_reinject.sh") for h in grp["hooks"])
    ]
    assert matchers == ["startup|resume|compact"]


# ── PR #2175: the live-state entry is a CONTRACT, not a preference ──
#
# The panel's answer to "name a mutation that survives": flip the new entry's
# matcher from "startup|compact" to "startup". The JSON stays valid, every other
# test stays green, `just pre-push` stays green -- and compact-time live-state
# injection silently disappears, which is the case the hook exists for (a
# compaction is exactly when the session has lost its state). Nothing read the
# settings file for this entry, so nothing could notice.


def _live_state_group() -> dict:
    settings = json.loads((_SCRIPTS.parent / ".claude" / "settings.json").read_text())
    groups = [
        grp
        for grp in settings["hooks"]["SessionStart"]
        if any("session_start_state.sh" in h["command"] for h in grp["hooks"])
    ]
    assert len(groups) == 1, f"expected exactly one live-state group, got {len(groups)}"
    return groups[0]


def test_settings_pins_the_live_state_hook_contract() -> None:
    """Matcher, command and timeout are the wiring PR #2171's body specified."""
    grp = _live_state_group()
    assert grp.get("matcher") == "startup|compact"
    (hook,) = grp["hooks"]
    assert hook["type"] == "command"
    assert hook["command"] == (
        "SIBYL_STATE_HOST=gmk $CLAUDE_PROJECT_DIR/scripts/session_start_state.sh"
    )
    # 25 > the script's own 20 s watchdog, so the script's one-line fallback
    # wins over the harness cutting it off mid-write.
    assert hook["timeout"] == 25


def test_the_live_state_hook_did_not_displace_the_existing_entries() -> None:
    """Hook arrays are additive. A third element must not cost us the first two."""
    settings = json.loads((_SCRIPTS.parent / ".claude" / "settings.json").read_text())
    commands = [h["command"] for grp in settings["hooks"]["SessionStart"] for h in grp["hooks"]]
    assert any(c.endswith("session_start_assert.sh") for c in commands)
    assert any("show_recent_plans.sh" in c for c in commands)
    assert any(c.endswith("_claude_compact_reinject.sh") for c in commands)
    assert any("session_start_state.sh" in c for c in commands)


def test_the_live_state_script_is_executable() -> None:
    """The hook runs the script by PATH, not `bash <script>`, so the mode is load-bearing.

    The local verification run used `bash scripts/session_start_state.sh`, which
    bypasses the exec bit entirely -- so the run that "proved" the hook works
    could not have caught a 126.
    """
    assert os.access(_SCRIPTS / "session_start_state.sh", os.X_OK)


def test_the_local_settings_file_stays_gitignored() -> None:
    """docs/CI_GATES.md sends the operator's SIBYL_PANEL_AUTHORS value here.

    The whole reason that is safe is that the file never enters the repo; if it
    stopped being ignored, the next `git add -A` would commit an allowlist that
    vouches for one login on every machine that checks the repo out.
    """
    proc = subprocess.run(
        ["git", "check-ignore", "-q", ".claude/settings.local.json"],
        cwd=_SCRIPTS.parent,
        capture_output=True,
    )
    assert proc.returncode == 0, ".claude/settings.local.json is no longer gitignored"


# ── round 3, T14/O2: the reconstruction, and the fail-open behind it ─


def test_the_reconstructed_subagent_payload_carries_usable_absolute_paths() -> None:
    """``Path('~/…').is_file()`` is ALWAYS False — pathlib does not expand ``~``.

    The two REAL captures have their home paths rewritten to ``~`` deliberately
    (see the module docstring); this fixture is a reconstruction, so a ``~`` in it
    bought no fidelity and silently skipped the primary ``transcript_path`` branch
    every consumer takes first.
    """
    payload = json.loads(_payload("hook_payload_subagent_pretooluse.json"))
    for key in ("transcript_path", "cwd"):
        assert Path(payload[key]).is_absolute(), key
        assert not payload[key].startswith("~"), key


def test_an_empty_transcript_fails_open_rather_than_hard_blocking(tmp_path: Path) -> None:
    """A transcript that records NOTHING cannot testify either way (T14).

    ``subagent_context`` is keyed on ``isSidechain``, which has never been observed
    true on this machine — so if a real subagent ever resolves a transcript without
    the marker, the traced path was a hard BLOCK on a delegation this repo uses.
    An empty transcript is now an instrument failure like the other two.
    """
    empty = tmp_path / "empty.jsonl"
    empty.write_text("", encoding="utf-8")
    payload = json.dumps(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "gh issue create --title x"},
            "transcript_path": str(empty),
        }
    )
    proc = _run("_claude_action_predicates.py", payload, tmp_path)
    assert proc.returncode == 0, proc.stderr[-500:]
    assert "empty_transcript" in proc.stderr and "failing OPEN" in proc.stderr
    rows = [r for r in _rows(tmp_path) if r.get("predicate") == "issue:empty_transcript"]
    assert len(rows) == 1 and rows[0]["outcome"] == "fail_open", _rows(tmp_path)


def test_a_transcript_with_history_but_no_search_still_blocks(tmp_path: Path) -> None:
    """The contrast that keeps the fail-open honest: ONE tool call in the history
    and ``empty_transcript`` cannot fire, so the predicate applies as before."""
    t = tmp_path / "has_history.jsonl"
    t.write_text(
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-09-10T00:00:00Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "t0",
                            "name": "Read",
                            "input": {"file_path": "x"},
                        }
                    ],
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    payload = json.dumps(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "gh issue create --title x"},
            "transcript_path": str(t),
        }
    )
    assert _run("_claude_action_predicates.py", payload, tmp_path).returncode == 2
