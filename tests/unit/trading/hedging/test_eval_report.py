"""Deep-hedger eval-report integrity helpers (the §5 gate's trust artifact)."""

from __future__ import annotations

import json

from sibyl.trading.hedging.eval_report import (
    atomic_write_json,
    is_finite_number,
    safe_improvement_pct,
    validate_eval_report,
)

_BASE = {
    "nn_cvar_95": 1.0,
    "analytical_cvar_95": 2.0,
    "improvement_pct": 50.0,
    "n_paths": 10,
    "n_steps": 5,
}


def test_safe_improvement_normal() -> None:
    assert safe_improvement_pct(800.0, 1000.0) == 20.0  # NN cut tail risk 20%


def test_safe_improvement_degenerate_returns_none() -> None:
    assert safe_improvement_pct(1.0, 0.0) is None  # zero baseline
    assert safe_improvement_pct(1.0, -5.0) is None  # non-positive baseline
    assert safe_improvement_pct(float("nan"), 2.0) is None  # nan nn
    assert safe_improvement_pct(1.0, float("nan")) is None  # nan baseline
    assert safe_improvement_pct(float("inf"), 2.0) is None  # inf nn


def test_validate_ok() -> None:
    assert validate_eval_report(_BASE) == (True, "")


def test_validate_allows_none_improvement() -> None:
    # A deliberately-degenerate comparison (safe_improvement_pct → None) is valid;
    # the gate holds on it. NaN/Inf improvement is NOT valid.
    assert validate_eval_report({**_BASE, "improvement_pct": None})[0] is True


def test_validate_rejects_missing_keys() -> None:
    ok, reason = validate_eval_report({"nn_cvar_95": 1.0})
    assert ok is False
    assert "missing_keys" in reason


def test_validate_rejects_nonfinite() -> None:
    assert validate_eval_report({**_BASE, "improvement_pct": float("nan")})[0] is False
    assert validate_eval_report({**_BASE, "nn_cvar_95": float("inf")})[0] is False
    assert validate_eval_report({**_BASE, "analytical_cvar_95": "2.0"})[0] is False


def test_validate_allows_negative_cvar() -> None:
    # _cvar95 = -mean(worst 5%); a profitable tail legitimately yields a NEGATIVE
    # CVaR. That's valid data, not corruption — only non-finite is corrupt. (The
    # ratio is still degenerate for a <=0 baseline → improvement is None, gate holds.)
    rep = {**_BASE, "analytical_cvar_95": -1.0, "nn_cvar_95": -2.0, "improvement_pct": None}
    assert validate_eval_report(rep)[0] is True
    assert safe_improvement_pct(-2.0, -1.0) is None  # <=0 baseline → undefined ratio


def test_validate_rejects_degenerate_path_counts() -> None:
    assert validate_eval_report({**_BASE, "n_paths": 0})[0] is False
    assert validate_eval_report({**_BASE, "n_steps": -1})[0] is False
    assert validate_eval_report({**_BASE, "n_paths": 1.5})[0] is False  # not an int
    assert validate_eval_report({**_BASE, "n_steps": True})[0] is False  # bool, not int


def test_is_finite_number() -> None:
    assert is_finite_number(1.0) is True
    assert is_finite_number(3) is True
    assert is_finite_number(float("nan")) is False
    assert is_finite_number(float("inf")) is False
    assert is_finite_number(True) is False  # bool excluded
    assert is_finite_number(None) is False
    assert is_finite_number("1.0") is False


def test_atomic_write_json_roundtrip_no_temp_leak(tmp_path) -> None:
    p = tmp_path / "sub" / "eval.json"
    atomic_write_json(p, {"a": 1, "improvement_pct": None})
    assert json.loads(p.read_text()) == {"a": 1, "improvement_pct": None}
    assert list(p.parent.glob("*.tmp")) == []  # temp promoted, none left behind
