"""Tests for sibyl.auditing.checks.festina.check_festina_source_weight_ramp (Phase B #8)."""

from __future__ import annotations

from sibyl.auditing.checks.festina import (
    _OCAML_FED_SOURCES,
    check_festina_source_weight_ramp,
)


def test_emits_one_finding_per_source() -> None:
    """Each entry in DEFAULT_WEIGHTS gets one Finding."""
    from sibyl.trading.festina import DEFAULT_WEIGHTS

    findings = check_festina_source_weight_ramp()
    assert len(findings) == len(DEFAULT_WEIGHTS)


def test_active_sources_are_info() -> None:
    """Sources with weight > 0 are INFO."""
    findings = check_festina_source_weight_ramp()
    active = [f for f in findings if f.detail.get("weight", 0) > 0]
    assert all(f.ok is True for f in active)
    assert all("active" in f.summary for f in active)


def test_ocaml_sources_are_active() -> None:
    """vol_term/vrp/stress_headroom now carry weight (0.05/0.05/0.10) and their
    OCaml emitters ship, so they report INFO 'active' — not pending #15."""
    findings = check_festina_source_weight_ramp()
    for src in _OCAML_FED_SOURCES:
        f = next(x for x in findings if x.detail.get("source") == src)
        assert f.ok is True, f"OCaml source {src} should be INFO"
        assert f.detail.get("weight", 0) > 0, f"OCaml source {src} should be active"
        assert "active" in f.summary


def test_unexpected_zero_weight_would_warn(monkeypatch) -> None:
    """If a non-OCaml source got zeroed out, that's a real WARN."""
    fake_weights = {"made_up_source": 0.0}
    monkeypatch.setattr("sibyl.trading.festina.DEFAULT_WEIGHTS", fake_weights)
    findings = check_festina_source_weight_ramp()
    assert len(findings) == 1
    assert findings[0].ok is False
    assert findings[0].severity == "warn"
    assert "no known reason" in findings[0].summary
