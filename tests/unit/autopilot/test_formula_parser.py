"""Tests for the safe formula DSL :mod:`sibyl.autopilot.formula_parser`."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.autopilot.formula_parser import FormulaError, parse_and_evaluate


@pytest.fixture
def df() -> pd.DataFrame:
    # Small synthetic OHLCV-ish frame used by multiple tests.
    return pd.DataFrame(
        {
            "volume_30d": [10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 70.0, 80.0],
            "volume_90d": [100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0],
            "close_return_5d": [-0.02, 0.01, 0.03, -0.01, 0.04, -0.03, 0.02, 0.01],
            "open": [50.0, 52.0, 51.0, 53.0, 54.0, 55.0, 56.0, 57.0],
        },
    )


# ---------------------------------------------------------------------------
# Happy path: each whitelisted function
# ---------------------------------------------------------------------------


def test_ratio_basic(df: pd.DataFrame) -> None:
    out = parse_and_evaluate("ratio(volume_30d, volume_90d)", df)
    np.testing.assert_allclose(out.to_numpy(), df["volume_30d"] / df["volume_90d"])


def test_sign_returns_plus_minus_one(df: pd.DataFrame) -> None:
    out = parse_and_evaluate("sign(close_return_5d)", df)
    expected = np.sign(df["close_return_5d"].to_numpy())
    np.testing.assert_allclose(out.to_numpy(), expected)


def test_log_handles_nonpositive(df: pd.DataFrame) -> None:
    df2 = df.assign(mixed=[1.0, 2.0, -1.0, 0.0, 5.0, 10.0, 20.0, 50.0])
    out = parse_and_evaluate("log(mixed)", df2)
    assert np.isnan(out.iloc[2])  # -1 → NaN
    assert np.isnan(out.iloc[3])  # 0 → NaN
    assert np.isclose(out.iloc[0], np.log(1.0))


def test_abs_clip_compose(df: pd.DataFrame) -> None:
    out = parse_and_evaluate("clip(abs(close_return_5d), 0, 0.02)", df)
    assert (out.to_numpy() <= 0.02 + 1e-12).all()
    assert (out.to_numpy() >= 0).all()


def test_rolling_mean_and_std(df: pd.DataFrame) -> None:
    rm = parse_and_evaluate("rolling_mean(volume_30d, 2)", df)
    rs = parse_and_evaluate("rolling_std(volume_30d, 2)", df)
    # Rolling mean of [10, 20, ...] window=2 should start at 10 then 15, 25, ...
    assert rm.iloc[0] == 10.0
    assert rm.iloc[1] == 15.0
    assert rs.iloc[1] == pytest.approx(5.0)


def test_pct_change_basic(df: pd.DataFrame) -> None:
    out = parse_and_evaluate("pct_change(open, 1)", df)
    # First row → NaN
    assert np.isnan(out.iloc[0])
    assert out.iloc[1] == pytest.approx((52.0 - 50.0) / 50.0)


def test_z_score_is_standardized(df: pd.DataFrame) -> None:
    out = parse_and_evaluate("z_score(volume_30d, 4)", df)
    # Last entry should be a finite z-score.
    assert np.isfinite(out.iloc[-1])


# ---------------------------------------------------------------------------
# Operators & precedence
# ---------------------------------------------------------------------------


def test_mixed_operator_precedence(df: pd.DataFrame) -> None:
    out = parse_and_evaluate("ratio(volume_30d, volume_90d) * sign(close_return_5d)", df)
    expected = (df["volume_30d"] / df["volume_90d"]) * np.sign(df["close_return_5d"])
    np.testing.assert_allclose(out.to_numpy(), expected.to_numpy())


def test_unary_minus(df: pd.DataFrame) -> None:
    out = parse_and_evaluate("-close_return_5d", df)
    np.testing.assert_allclose(out.to_numpy(), -df["close_return_5d"].to_numpy())


def test_division_by_zero_produces_nan() -> None:
    df = pd.DataFrame({"a": [1.0, 2.0, 3.0], "b": [0.0, 2.0, 0.0]})
    out = parse_and_evaluate("ratio(a, b)", df)
    assert np.isnan(out.iloc[0])
    assert out.iloc[1] == pytest.approx(1.0)
    assert np.isnan(out.iloc[2])


# ---------------------------------------------------------------------------
# Rejection paths
# ---------------------------------------------------------------------------


def test_unknown_column_raises(df: pd.DataFrame) -> None:
    with pytest.raises(FormulaError, match="Unknown column"):
        parse_and_evaluate("missing_col * 2", df)


def test_attribute_access_rejected(df: pd.DataFrame) -> None:
    # This formula is a textbook exfiltration attempt.
    with pytest.raises(FormulaError):
        parse_and_evaluate("__import__('os').system('echo pwned')", df)


def test_unknown_function_rejected(df: pd.DataFrame) -> None:
    with pytest.raises(FormulaError, match="Unknown function"):
        parse_and_evaluate("exec_me(volume_30d)", df)


def test_subscript_rejected(df: pd.DataFrame) -> None:
    # Indexing is not in the grammar.
    with pytest.raises(FormulaError):
        parse_and_evaluate("volume_30d[0]", df)


def test_empty_formula_rejected(df: pd.DataFrame) -> None:
    with pytest.raises(FormulaError):
        parse_and_evaluate("", df)


def test_string_literal_rejected(df: pd.DataFrame) -> None:
    with pytest.raises(FormulaError):
        parse_and_evaluate("'foo'", df)


def test_keyword_args_rejected(df: pd.DataFrame) -> None:
    with pytest.raises(FormulaError):
        parse_and_evaluate("rolling_mean(col=volume_30d, window=3)", df)
