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
#: Long enough to clear the ±800-character evidence window (R13 widened it from 400).
FILLER = "Nothing in this filler names a unit or a flag or a count of anything. " * 16
#: Deliberately INSIDE the widened window.
NEAR_FILLER = "Nothing in this filler names a unit or a flag or a count of anything. " * 6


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
    assert "quote in paragraph 1 does not excuse" in res.stdout
    assert "inline x=1 span does not excuse" in res.stdout


# A6 / A24 — the vocabulary and its loader


def test_vocab_is_the_pruned_starter_set_plus_the_subject_bound_lines():
    srcs = {p.pattern for p in VOCAB}
    assert "SIBYL_[A-Z0-9_]+=" in srcs
    assert r"\b(merged|closed|reverted)\b" in srcs
    assert r"#\d{3,5}\b" not in srcs  # "see #2169" is a reference
    assert not any("scope" in s for s in srcs)  # "out of scope"
    assert r"\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b" in srcs
    # R12: the BARE state words stay out ("dark mode is enabled"); the two
    # SUBJECT-BOUND lines are in.
    assert not any(s.startswith("(enabled|") or s == r"\b(enabled|disabled)\b" for s in srcs)
    assert any(s.startswith(r"\b(service|unit|timer|flag|feature|hook|daemon)") for s in srcs)
    assert r"\bSIBYL_[A-Z0-9_]+\s+is\s+(set|unset)\b" in srcs
    assert len(VOCAB) == 8


def test_subject_bound_state_claims_now_flag():
    """The prune left these silent: they name a unit/flag and assert its live state."""
    for msg in (
        "The sshd service is enabled on gmk.",
        "The timer is active after the deploy.",
        "SIBYL_CRYPTO_V18_DENSITY is set on gmk.",
        "SIBYL_DEEP_HEDGER_BYPASS_GATE is unset.",
        "The dispatch daemon is running again.",
    ):
        assert cl.lint_message(msg, VOCAB).n_flagged == 1, msg


def test_vocab_loader_treats_only_double_hash_as_comment(tmp_path: Path):
    vocab = tmp_path / "v.txt"
    vocab.write_text("## a comment\n#\\d{3,5}\\b\n\n\\bfoo\\b\n")
    pats = [p.pattern for p in cl.load_vocab(vocab)]
    assert pats == [r"#\d{3,5}\b", r"\bfoo\b"]


def test_noise_phrases_no_longer_flag():
    for msg in (
        "See #2169 for the panel adjudication.",
        "Dark mode is enabled in the portal, and the toggle is active.",
        "That is out of scope for this PR.",
        "The header was defaced and the effaced line restored.",
    ):
        res = cl.lint_message(msg, VOCAB)
        assert res.n_assertions == 0, (msg, res.flagged)


def test_forensic_shapes_still_flag():
    assert cl.lint_message("SIBYL_X=1 is set on gmk.", VOCAB).n_flagged == 1
    assert cl.lint_message("Head is 38391c8e2 on the branch.", VOCAB).n_flagged == 1
    assert cl.lint_message("There are 12,400 rows.", VOCAB).n_flagged == 1
    assert cl.lint_message("#2112 was reverted.", VOCAB).n_flagged == 1


def test_bare_merged_claim_is_flagged():
    res = cl.lint_message("#2112 just merged, so the survey is stale.", VOCAB)
    assert res.n_flagged == 1
    assert res.flagged[0].startswith("#2112 just merged")


# A5 — evidence is attached to the claim, not to the message


def test_quoted_tool_output_in_fenced_block_cites_the_adjacent_claim():
    msg = '#2112 is merged.\n\n```\n$ gh pr view 2112 --json state\n{"state":"MERGED"}\n```\n'
    assert cl.lint_message(msg, VOCAB).n_flagged == 0


def test_quote_in_paragraph_one_does_not_excuse_a_claim_in_paragraph_three():
    msg = (
        '#2147 oracle:\n\n```\n$ gh pr view 2147 --json state\n{"state":"MERGED"}\n```\n\n'
        f"{FILLER}\n\nSo #2112 is merged too."
    )
    res = cl.lint_message(msg, VOCAB)
    assert res.n_flagged == 1 and res.flagged[0].startswith("So #2112 is merged")
    # The same claim within 400 chars of the quote IS cited.
    near = "#2147 oracle:\n\n```\n$ gh pr view 2147 --json state\n```\n\nSo #2112 is merged too."
    assert cl.lint_message(near, VOCAB).n_flagged == 0


def test_a_fenced_name_value_alone_is_no_longer_evidence():
    """R13: a fenced `count_dl_experts = 4` both MASKED the claim word out of the
    prose and then counted as the evidence for it."""
    bare = "gmk's env:\n```\nSIBYL_CRYPTO_V18_DENSITY=1\n```\nso SIBYL_CRYPTO_V18_DENSITY=1 is set."
    assert cl.lint_message(bare, VOCAB).n_flagged == 1
    # The same block with the COMMAND that produced it does cite.
    with_cmd = (
        "gmk's env:\n```\n$ ssh gmk env | grep SIBYL_CRYPTO\nSIBYL_CRYPTO_V18_DENSITY=1\n```\n"
        "so SIBYL_CRYPTO_V18_DENSITY=1 is set."
    )
    assert cl.lint_message(with_cmd, VOCAB).n_flagged == 0
    # So does the oracle brief's own shape, which carries no `$` lines at all.
    brief = (
        "The brief:\n```\nLIVE STATE 2026-09-10\nSIBYL_CRYPTO_V18_DENSITY=1\n```\n"
        "so SIBYL_CRYPTO_V18_DENSITY=1 is set."
    )
    assert cl.lint_message(brief, VOCAB).n_flagged == 0


def test_a_dollar_span_must_share_a_token_with_the_claim_it_excuses():
    """R13: `$ echo hello` next to a claim about a unit it never names is a decorative
    command echo, not that claim's oracle."""
    unrelated = "Per `$ git status --short` the tree is clean, so sibyl-foo.timer is active."
    assert cl.lint_message(unrelated, VOCAB).n_flagged == 1
    related = "Per `$ systemctl is-active sibyl-foo.timer` → active, sibyl-foo.timer is active."
    assert cl.lint_message(related, VOCAB).n_flagged == 0


def test_the_evidence_window_is_800_characters():
    """A REAL quote a paragraph away used to be flagged — the false positive R13 was
    raised against — while a quote three paragraphs away must still not excuse."""
    near = (
        '#2147 oracle:\n\n```\n$ gh pr view 2147 --json state\n{"state":"MERGED"}\n```\n\n'
        f"{NEAR_FILLER}\n\nSo #2147 is merged."
    )
    assert 400 < len(NEAR_FILLER) < 800
    assert cl.lint_message(near, VOCAB).n_flagged == 0
    far = (
        '#2147 oracle:\n\n```\n$ gh pr view 2147 --json state\n{"state":"MERGED"}\n```\n\n'
        f"{FILLER}\n\nSo #2147 is merged."
    )
    assert len(FILLER) > 800
    assert cl.lint_message(far, VOCAB).n_flagged == 1


def test_inline_spans_need_a_dollar_prefix_or_file_line():
    decorated = "gmk has `SIBYL_CRYPTO_V18_DENSITY=1` in its env, so sibyl-crypto.service is up."
    assert cl.lint_message(decorated, VOCAB).n_flagged == 1
    assert cl.lint_message("The `scoreboard` says 12,400 rows settled.", VOCAB).n_flagged == 1
    assert cl.lint_message("With `x=1`, sibyl-foo.service is active.", VOCAB).n_flagged == 1
    dollar = "`$ systemctl is-active sibyl-crypto.service` → active, so sibyl-crypto.service is up."
    assert cl.lint_message(dollar, VOCAB).n_flagged == 0
    file_line = "Per `scripts/foo.py:12`, SIBYL_X=1 is the default."
    assert cl.lint_message(file_line, VOCAB).n_flagged == 0


def test_unverified_must_be_in_the_same_sentence_and_word_bounded():
    assert (
        cl.lint_message("sibyl-dashboard.service is active on gmk [UNVERIFIED].", VOCAB).n_flagged
        == 0
    )
    assert (
        cl.lint_message("sibyl-dashboard.service is active on gmk UNVERIFIED.", VOCAB).n_flagged
        == 0
    )
    next_sentence = "sibyl-dashboard.service is active on gmk. [UNVERIFIED] for the rest."
    assert cl.lint_message(next_sentence, VOCAB).n_flagged == 1
    far = "sibyl-dashboard.service is active on gmk. " + ("filler " * 60) + "UNVERIFIED"
    assert cl.lint_message(far, VOCAB).n_flagged == 1
    glued = "sibyl-dashboard.service is active on gmk FOOUNVERIFIEDBAR."  # A23
    assert cl.lint_message(glued, VOCAB).n_flagged == 1


def test_matches_inside_code_are_never_flagged():
    msg = "Run this:\n\n```\nsystemctl status sibyl-dashboard.service\n```\n"
    res = cl.lint_message(msg, VOCAB)
    assert res.n_assertions == 0 and res.n_flagged == 0


# the hook itself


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


def test_hook_accepts_the_camel_case_payload_key(tmp_path: Path):
    res = _run(
        {"hook_event_name": "Stop", "lastAssistantMessage": "SIBYL_X=1 is set."}, tmp_path / "l"
    )
    assert res.returncode == 0 and "1 assertion(s)" in res.stdout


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


def test_hook_notes_when_there_is_no_message_at_all(tmp_path: Path, monkeypatch):
    """A20: an empty message is a skipped lint, said out loud — never a silent vacuous pass."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "empty-config"))
    res = _run({"hook_event_name": "Stop", "cwd": str(tmp_path)}, tmp_path / "log")
    assert res.returncode == 0 and res.stdout == ""
    assert "[citation_lint] no message in payload/transcript — lint skipped" in res.stderr


def test_hook_fails_open_on_garbage(tmp_path: Path):
    """Garbage in ⇒ allow, quietly — and the row lands in tmp, not the live log.

    ``_run`` set only ``SIBYL_CITATION_LINT_LOG``, so before 2026-09-10 the
    ``hook_error`` this provokes was written to the operator's real
    ``hook_blocks.log`` (#2169). ``conftest._isolate_hook_logs`` closes that.
    """
    res = _run("{not json", tmp_path / "log")
    assert res.returncode == 0
    assert "Traceback" not in res.stderr
    blocks = Path(os.environ["SIBYL_HOOK_BLOCKS_LOG"])
    rec = json.loads(blocks.read_text().splitlines()[-1])
    assert rec["hook"] == "citation_lint" and rec["predicate"] == "hook_error"
    assert "unparseable payload on stdin" in rec["command"]
