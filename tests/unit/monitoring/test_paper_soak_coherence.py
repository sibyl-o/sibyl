"""Soak rendered the same 609 rows as FAIL and green PASS seven lines apart.

Both verdicts are correct at different scopes (per-model stream health vs
per-domain settlement coverage). The page gave neither a scope label, so it
read as a self-contradiction on the one page the front-door FAIL points at
(2026-07-17 review RC-4). Separately, bracket_coherence shipped in the
measurement-health payload on every request and had ZERO renderers repo-wide.
"""

import pathlib


def _html() -> str:
    return pathlib.Path("src/sibyl/monitoring/static/portal/pages/paper-soak.html").read_text()


def test_coverage_and_series_verdicts_are_scope_labelled() -> None:
    html = _html()
    assert "per-model stream" in html
    assert "per-domain settlement" in html


def test_scope_labels_explain_the_non_contradiction() -> None:
    """The labels must say what QUESTION each table answers — a bare scope
    tag doesn't stop weather_v2 FAIL next to weather PASS reading as a bug."""
    html = _html()
    assert "is this model's stream scoreable?" in html
    assert "did the domain settle enough to score?" in html


def test_bracket_coherence_has_a_renderer() -> None:
    """It ships on every request and rendered nowhere (review RC-4)."""
    html = _html()
    assert "bracket_coherence" in html
    assert "worst_sum_p" in html


def test_coherence_warn_is_amber_never_red() -> None:
    """Coherence is observe-only — a warn is not a breach and must never
    borrow the red/bad class reserved for genuine defects."""
    html = _html()
    assert "renderCoherence" in html
    # The renderer picks between exactly two classes: good for pass, warn
    # otherwise — never "bad".
    assert 'r.status === "pass" ? "good" : "warn"' in html
