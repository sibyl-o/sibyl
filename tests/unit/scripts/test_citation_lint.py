"""Tests for the Stop-hook citation linter (H3): ``scripts/citation_lint.py``."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"
_LINT = _SCRIPTS / "citation_lint.py"

sys.path.insert(0, str(_SCRIPTS))
import citation_lint as cl  # noqa: E402

VOCAB = cl.load_vocab()


def _run(payload: dict | str, log: Path) -> subprocess.CompletedProcess:
    env = {**os.environ, "SIBYL_CITATION_LINT_LOG": str(log)}
    env.pop("SIBYL_CITATION_LINT_DISABLE", None)
    return subprocess.run(
        [sys.executable, str(_LINT)],
        input=payload if isinstance(payload, str) else json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


def test_self_test_passes():
    res = subprocess.run(
        [sys.executable, str(_LINT), "--self-test"], capture_output=True, text=True
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "RESULT: all self-test cases pass" in res.stdout


def test_vocab_has_the_starter_set():
    srcs = {p.pattern for p in VOCAB}
    assert "SIBYL_[A-Z0-9_]+=" in srcs
    assert r"\b(merged|closed|reverted)\b" in srcs
    # The PR/issue pattern starts with '#': the loader must NOT read it as a comment.
    assert r"#\d{3,5}\b" in srcs
    assert len(VOCAB) == 8


def test_bare_merged_claim_is_flagged():
    res = cl.lint_message("#2112 just merged, so the survey is stale.", VOCAB)
    assert res.n_flagged == 1
    assert res.flagged[0].startswith("#2112 just merged")


def test_quoted_tool_output_in_fenced_block_cites_the_message():
    msg = '#2112 is merged.\n\n```\n$ gh pr view 2112 --json state\n{"state":"MERGED"}\n```\n'
    assert cl.lint_message(msg, VOCAB).n_flagged == 0


def test_inline_assignment_span_counts_as_a_quote_but_decoration_does_not():
    quoted = "gmk has `SIBYL_CRYPTO_V18_DENSITY=1` in /etc/sibyl/env, so v18 is enabled."
    assert cl.lint_message(quoted, VOCAB).n_flagged == 0
    decorated = "The `scoreboard` says the shadow is enabled."
    assert cl.lint_message(decorated, VOCAB).n_flagged == 1


def test_unverified_tag_within_window_clears_the_match():
    msg = "sibyl-dashboard.service is active on gmk [UNVERIFIED]."
    assert cl.lint_message(msg, VOCAB).n_flagged == 0
    far = "sibyl-dashboard.service is active on gmk. " + ("filler " * 60) + "UNVERIFIED"
    assert cl.lint_message(far, VOCAB).n_flagged == 1


def test_matches_inside_code_are_never_flagged():
    msg = "Run this:\n\n```\nsystemctl status sibyl-dashboard.service\n```\n"
    res = cl.lint_message(msg, VOCAB)
    assert res.n_assertions == 0 and res.n_flagged == 0


def test_hook_emits_summary_and_logs_only_when_flagged(tmp_path: Path):
    log = tmp_path / "citation_lint.log"
    clean = {"hook_event_name": "Stop", "last_assistant_message": "All good, nothing to report."}
    res = _run(clean, log)
    assert res.returncode == 0 and res.stdout == "" and not log.exists()

    dirty = {
        "hook_event_name": "Stop",
        "session_id": "s1",
        "last_assistant_message": "SIBYL_X=1 is set on gmk. The unit sibyl-foo.timer is enabled.",
    }
    res = _run(dirty, log)
    assert res.returncode == 0
    assert res.stdout.startswith("CITATION LINT (warn-only): 2 assertion(s)")
    assert "Quote the source line or tag the claim." in res.stdout
    rec = json.loads(log.read_text().strip().splitlines()[-1])
    assert rec["n_flagged"] == 2 and rec["session_id"] == "s1" and len(rec["samples"]) == 2
    assert "ts" in rec


def test_hook_falls_back_to_transcript_tail(tmp_path: Path):
    transcript = tmp_path / "t.jsonl"
    lines = [
        {"type": "user", "message": {"role": "user", "content": "what happened?"}},
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "PR #2147 was reverted this morning."}],
            },
        },
    ]
    transcript.write_text("\n".join(json.dumps(x) for x in lines) + "\n")
    log = tmp_path / "log"
    res = _run({"hook_event_name": "Stop", "transcript_path": str(transcript)}, log)
    assert res.returncode == 0
    assert "1 assertion(s)" in res.stdout


def test_hook_fails_open_on_garbage(tmp_path: Path):
    res = _run("{not json", tmp_path / "log")
    assert res.returncode == 0
    assert "failing OPEN" in res.stderr
