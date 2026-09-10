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

FIXTURES = ["hook_payload_write.json", "hook_payload_stop.json"]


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
    assert data["cwd"].startswith("~"), "home paths must stay redacted"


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
