"""Contract test for the SEC-scout optimizable prompts.

The run_tests_gate target: pins FILING_PROMPT_TEMPLATE's .format placeholders and
the SYSTEM_PROMPT's output schema so the optimizer can't drop them.
"""

from __future__ import annotations

from sibyl.research.sec_scout import (
    FILING_PROMPT_TEMPLATE,
    SYSTEM_PROMPT,
    FilingRef,
    build_prompt,
)


def test_template_has_all_placeholders():
    for token in (
        "{form_type}",
        "{ticker}",
        "{cik}",
        "{accession}",
        "{filing_date}",
        "{parsed}",
        "{body_excerpt}",
    ):
        assert token in FILING_PROMPT_TEMPLATE, f"missing placeholder {token}"


def test_system_prompt_requests_schema():
    lowered = SYSTEM_PROMPT.lower()
    for field in ("suggested_direction", "material", "confidence"):
        assert field in lowered


def test_build_prompt_still_composes():
    fref = FilingRef(
        ticker="ACME",
        cik="123",
        accession="0000-1",
        form_type="8-K",
        filing_date="2025-01-15",
        primary_document="doc.htm",
    )
    out = build_prompt(fref, [], "a short body excerpt")
    assert "ACME" in out
    assert "8-K" in out
    assert "a short body excerpt" in out
    # No stray unbalanced braces left by .format.
    assert out.count("{") == out.count("}")
