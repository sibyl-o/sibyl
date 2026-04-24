"""Safe formula DSL for LLM-proposed candidate features.

The LLM emits formulas like::

    ratio(volume_30d, volume_90d) * sign(close_return_5d)

We need to evaluate these against a pandas DataFrame *without* using
``eval()`` — the input is untrusted and a naive ``eval`` is a remote
code execution vector. Instead we parse the formula via ``ast`` in
``mode='eval'`` and walk the AST with a strict whitelist:

- Allowed operators: ``+ - * / < <= > >= == and or not`` and unary ``-``.
- Allowed functions (registered in :data:`_FUNCTIONS`):
  ``ratio, sign, log, abs, clip, rolling_mean, rolling_std, pct_change, z_score``.
- Identifiers resolve to columns of the supplied DataFrame.
- Numeric literals are supported.

Anything else — attribute access, subscript, comprehensions, arbitrary
function calls, lambdas, name dunders — raises ``FormulaError``. That's
the entire point: if the LLM proposes ``__import__('os').system('rm
-rf /')`` we reject it at parse time.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Callable
from typing import Any

import numpy as np
import pandas as pd

# Identifier shape used for both column lookups and feature names. We
# also enforce this from the autopilot's side when registering features.
_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")


class FormulaError(ValueError):
    """Raised when a formula is malformed or uses disallowed constructs."""


# ---------------------------------------------------------------------------
# Whitelisted function implementations
# ---------------------------------------------------------------------------


def _to_series(value: Any, index: pd.Index | None = None) -> pd.Series:
    """Coerce a function argument into a pandas Series."""
    if isinstance(value, pd.Series):
        return value
    if isinstance(value, (int, float, np.integer, np.floating)):
        if index is None:
            # Scalar with no length context — wrap as length-1.
            return pd.Series([float(value)])
        return pd.Series([float(value)] * len(index), index=index)
    if isinstance(value, np.ndarray):
        return pd.Series(value)
    msg = f"Cannot convert {type(value).__name__} to Series"
    raise FormulaError(msg)


def _f_ratio(a: Any, b: Any) -> pd.Series:
    a_s = _to_series(a)
    b_s = _to_series(b, index=a_s.index if isinstance(a, pd.Series) else None)
    # Suppress divide-by-zero / 0/0 warnings; we want NaN/inf, not noise.
    with np.errstate(divide="ignore", invalid="ignore"):
        result = a_s.astype(float) / b_s.astype(float)
    return result.replace([np.inf, -np.inf], np.nan)


def _f_sign(a: Any) -> pd.Series:
    s = _to_series(a)
    return pd.Series(np.sign(s.astype(float).to_numpy()), index=s.index)


def _f_log(a: Any) -> pd.Series:
    s = _to_series(a).astype(float)
    arr = s.to_numpy()
    out = np.full_like(arr, np.nan, dtype=float)
    mask = arr > 0
    out[mask] = np.log(arr[mask])
    return pd.Series(out, index=s.index)


def _f_abs(a: Any) -> pd.Series:
    s = _to_series(a).astype(float)
    return s.abs()


def _f_clip(a: Any, lo: Any, hi: Any) -> pd.Series:
    s = _to_series(a).astype(float)
    lo_v = float(_scalar(lo))
    hi_v = float(_scalar(hi))
    return s.clip(lower=lo_v, upper=hi_v)


def _f_rolling_mean(col: Any, window: Any) -> pd.Series:
    s = _to_series(col).astype(float)
    w = int(_scalar(window))
    if w < 1:
        raise FormulaError("rolling_mean window must be >= 1")
    return s.rolling(window=w, min_periods=1).mean()


def _f_rolling_std(col: Any, window: Any) -> pd.Series:
    s = _to_series(col).astype(float)
    w = int(_scalar(window))
    if w < 1:
        raise FormulaError("rolling_std window must be >= 1")
    return s.rolling(window=w, min_periods=1).std(ddof=0)


def _f_pct_change(col: Any, n: Any) -> pd.Series:
    s = _to_series(col).astype(float)
    periods = int(_scalar(n))
    if periods < 1:
        raise FormulaError("pct_change n must be >= 1")
    return s.pct_change(periods=periods).replace([np.inf, -np.inf], np.nan)


def _f_z_score(col: Any, window: Any) -> pd.Series:
    s = _to_series(col).astype(float)
    w = int(_scalar(window))
    if w < 2:
        raise FormulaError("z_score window must be >= 2")
    rolling = s.rolling(window=w, min_periods=2)
    mean = rolling.mean()
    std = rolling.std(ddof=0)
    with np.errstate(divide="ignore", invalid="ignore"):
        z = (s - mean) / std
    return z.replace([np.inf, -np.inf], np.nan)


def _scalar(value: Any) -> float:
    """Coerce a numeric literal-or-Series-with-one-unique-value to a float."""
    if isinstance(value, (int, float, np.integer, np.floating)):
        return float(value)
    if isinstance(value, pd.Series):
        unique = value.dropna().unique()
        if len(unique) == 1:
            return float(unique[0])
    msg = f"Expected scalar, got {type(value).__name__}"
    raise FormulaError(msg)


_FUNCTIONS: dict[str, Callable[..., pd.Series]] = {
    "ratio": _f_ratio,
    "sign": _f_sign,
    "log": _f_log,
    "abs": _f_abs,
    "clip": _f_clip,
    "rolling_mean": _f_rolling_mean,
    "rolling_std": _f_rolling_std,
    "pct_change": _f_pct_change,
    "z_score": _f_z_score,
}


# ---------------------------------------------------------------------------
# AST evaluator
# ---------------------------------------------------------------------------


class _Evaluator(ast.NodeVisitor):
    """Walk the parsed AST against a strict whitelist."""

    def __init__(self, df: pd.DataFrame) -> None:
        self._df = df

    # -- entry point --------------------------------------------------------

    def evaluate(self, node: ast.AST) -> Any:
        if isinstance(node, ast.Expression):
            return self.evaluate(node.body)
        method = getattr(self, f"_visit_{type(node).__name__}", None)
        if method is None:
            raise FormulaError(f"Disallowed AST node: {type(node).__name__}")
        return method(node)

    # -- literals & identifiers --------------------------------------------

    def _visit_Constant(self, node: ast.Constant) -> Any:
        if isinstance(node.value, (int, float)):
            return float(node.value)
        if isinstance(node.value, bool):
            return bool(node.value)
        raise FormulaError(f"Disallowed literal type: {type(node.value).__name__}")

    def _visit_Name(self, node: ast.Name) -> pd.Series:
        col = node.id
        if not _IDENT_RE.match(col):
            raise FormulaError(f"Invalid identifier: {col!r}")
        if col in self._df.columns:
            return self._df[col]
        raise FormulaError(f"Unknown column: {col!r}")

    # -- operators ----------------------------------------------------------

    def _visit_BinOp(self, node: ast.BinOp) -> Any:
        left = self.evaluate(node.left)
        right = self.evaluate(node.right)
        op = node.op
        with np.errstate(divide="ignore", invalid="ignore"):
            if isinstance(op, ast.Add):
                result = left + right
            elif isinstance(op, ast.Sub):
                result = left - right
            elif isinstance(op, ast.Mult):
                result = left * right
            elif isinstance(op, ast.Div):
                result = left / right
            else:
                raise FormulaError(f"Disallowed binary operator: {type(op).__name__}")
        if isinstance(result, pd.Series):
            return result.replace([np.inf, -np.inf], np.nan)
        return result

    def _visit_UnaryOp(self, node: ast.UnaryOp) -> Any:
        operand = self.evaluate(node.operand)
        op = node.op
        if isinstance(op, ast.USub):
            return -operand
        if isinstance(op, ast.UAdd):
            return +operand
        if isinstance(op, ast.Not):
            return ~operand if isinstance(operand, pd.Series) else not operand
        raise FormulaError(f"Disallowed unary operator: {type(op).__name__}")

    def _visit_BoolOp(self, node: ast.BoolOp) -> Any:
        values = [self.evaluate(v) for v in node.values]
        op = node.op
        if isinstance(op, ast.And):
            result = values[0]
            for v in values[1:]:
                result = result & v if isinstance(result, pd.Series) else (result and v)
            return result
        if isinstance(op, ast.Or):
            result = values[0]
            for v in values[1:]:
                result = result | v if isinstance(result, pd.Series) else (result or v)
            return result
        raise FormulaError(f"Disallowed bool operator: {type(op).__name__}")

    def _visit_Compare(self, node: ast.Compare) -> Any:
        if len(node.ops) != 1 or len(node.comparators) != 1:
            raise FormulaError("Chained comparisons are not supported")
        left = self.evaluate(node.left)
        right = self.evaluate(node.comparators[0])
        op = node.ops[0]
        if isinstance(op, ast.Lt):
            return left < right
        if isinstance(op, ast.LtE):
            return left <= right
        if isinstance(op, ast.Gt):
            return left > right
        if isinstance(op, ast.GtE):
            return left >= right
        if isinstance(op, ast.Eq):
            return left == right
        raise FormulaError(f"Disallowed comparison operator: {type(op).__name__}")

    # -- function calls -----------------------------------------------------

    def _visit_Call(self, node: ast.Call) -> Any:
        if not isinstance(node.func, ast.Name):
            raise FormulaError("Only direct function calls are allowed (no attribute/subscript)")
        fname = node.func.id
        fn = _FUNCTIONS.get(fname)
        if fn is None:
            raise FormulaError(f"Unknown function: {fname!r}")
        if node.keywords:
            raise FormulaError(f"Keyword arguments are not supported (in {fname})")
        args = [self.evaluate(a) for a in node.args]
        try:
            return fn(*args)
        except TypeError as exc:
            raise FormulaError(f"Bad arguments to {fname}: {exc}") from exc


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def parse_and_evaluate(formula: str, df: pd.DataFrame) -> pd.Series:
    """Parse and evaluate a whitelisted formula against a DataFrame.

    Raises
    ------
    FormulaError
        If the formula is malformed, references unknown columns, calls
        a non-whitelisted function, or contains any AST node outside
        the allowed grammar.
    """
    if not isinstance(formula, str):
        raise FormulaError("formula must be a string")
    if not formula.strip():
        raise FormulaError("formula is empty")

    try:
        tree = ast.parse(formula, mode="eval")
    except SyntaxError as exc:
        raise FormulaError(f"Syntax error in formula: {exc}") from exc

    evaluator = _Evaluator(df)
    result = evaluator.evaluate(tree)

    if isinstance(result, pd.Series):
        return result
    # Scalar result — broadcast to the DataFrame index so downstream
    # callers can treat the output uniformly.
    return pd.Series([result] * len(df), index=df.index, dtype=float)
