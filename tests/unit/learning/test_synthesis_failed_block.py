"""tests/unit/learning/test_synthesis_failed_block.py — advisory failure evidence.

The synthesizer has never seen a negative result. It dedupes only against past
PROPOSALS, via a soft title-only 28-day prompt string, and pruned losers are
structurally invisible because `write_leaderboard` iterates `active_only=True`.
This block is the entire flywheel gain of Phase 3.
"""

from __future__ import annotations

from sibyl.learning.synthesis_panel import build_failed_block, build_lens_prompt
from sibyl.research.verdicts import FailureSummary


def _f(**over) -> FailureSummary:
    kw = {
        "subject_fingerprint": "f" * 64,
        "subject_id": "cand_a",
        "domain": "equities",
        "outcome": "FAIL",
        "reason_code": "dsr_below_floor",
        "stage": "auto_promote",
        "regime_label": "risk_off",
        "n_seen": 3,
        "last_decided_at": "2026-08-01",
    }
    kw.update(over)
    return FailureSummary(**kw)


def test_empty_input_yields_empty_block():
    """No archive, no block — the prompt is byte-identical to today's."""
    assert build_failed_block([]) == ""


def test_block_names_the_idea_and_why_it_failed():
    block = build_failed_block([_f()])
    assert "cand_a" in block
    assert "dsr_below_floor" in block


def test_regime_is_shown_when_known():
    assert "risk_off" in build_failed_block([_f()])


def test_absent_regime_is_stated_not_omitted():
    """'failed, regime unknown' must not read as 'failed everywhere'."""
    block = build_failed_block([_f(regime_label=None)])
    assert "unknown" in block.lower()


def test_block_is_advisory_not_prohibitive():
    """A regime-conditional failure discourages; it must not forbid.

    The sibling anti-list says "do not re-propose", which is right for something
    proposed last week. This block must NOT, or one conditional failure would
    permanently retire an idea that fails only in one regime — the exact error
    the regime key exists to prevent.
    """
    block = build_failed_block([_f()]).lower()
    assert "do not" not in block
    assert "must not" not in block
    assert "never" not in block


def test_stats_gap_is_surfaced():
    block = build_failed_block([_f()], {"rows": 5, "no_regime": 4, "distinct_subjects": 5})
    assert "4" in block


def test_repeat_count_is_shown_when_greater_than_one():
    assert "x3" in build_failed_block([_f(n_seen=3)])


def test_single_occurrence_shows_no_count():
    assert "x1" not in build_failed_block([_f(n_seen=1)])


def test_lens_prompt_is_unchanged_when_no_failures():
    """The defaulted parameter must leave every existing caller byte-identical."""
    a = build_lens_prompt("regime", "BASE", [], [])
    b = build_lens_prompt("regime", "BASE", [], [], failed=[])
    assert a == b


def test_lens_prompt_includes_the_block_when_failures_exist():
    out = build_lens_prompt("regime", "BASE", [], [], failed=[_f()])
    assert "dsr_below_floor" in out


def test_base_prompt_still_goes_last():
    """The legacy body stays at the end — panel additions are prepended."""
    out = build_lens_prompt("regime", "SENTINEL_BASE", [], [], failed=[_f()])
    assert out.rstrip().endswith("SENTINEL_BASE")
