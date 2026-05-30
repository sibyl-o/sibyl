"""Contract test for the explain/synthesizer root-cause PROMPT_TEMPLATE.

Guards the optimizable template's invariants so the prompt optimizer's
run_tests_gate fails any mutation that breaks the .format contract or drops the
required output schema. Analogous to test_analysis_prompts.py for the analyst.
"""

from __future__ import annotations

from sibyl.research.explain_consumer import PROMPT_TEMPLATE


def test_template_has_runtime_placeholders():
    for token in ("{ticket_id}", "{payload}", "{prior}"):
        assert token in PROMPT_TEMPLATE, f"missing placeholder {token}"


def test_template_formats_without_error():
    # The escaped JSON braces must survive .format (no stray single braces).
    out = PROMPT_TEMPLATE.format(ticket_id=7, payload='{"loss": 12}', prior="(none)")
    assert "7" in out
    assert '{"loss": 12}' in out


def test_template_requests_required_schema():
    lowered = PROMPT_TEMPLATE.lower()
    for field in ("root_cause", "confidence", "contributing_factors"):
        assert field in lowered, f"template no longer requests {field}"


def test_template_braces_balanced_after_format():
    # Catches broken {{ }} escaping: after .format collapses the doubled braces,
    # the embedded JSON skeleton must still have balanced braces.
    out = PROMPT_TEMPLATE.format(ticket_id=1, payload="neutral", prior="x")
    assert out.count("{") == out.count("}")


def test_template_requests_dsl_formula_features():
    # proposed_features should request a validatable DSL formula (so the downstream
    # tournament check can score them), not just prose. Pins the 2026-05 change.
    lowered = PROMPT_TEMPLATE.lower()
    assert "formula" in lowered
    # At least one real DSL function from the autopilot formula grammar.
    assert any(fn in lowered for fn in ("z_score(", "ratio(", "rolling_mean(", "pct_change("))
