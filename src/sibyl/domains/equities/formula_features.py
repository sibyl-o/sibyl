"""Pointwise formula-feature validation for equity tournament challengers (approach C-A).

A `{name, formula}` proposal becomes a real trained+scored column only if it is
**pointwise** — evaluable identically on a single-ticker score row and a cross-row
train matrix. Temporal/windowed functions (rolling_mean/rolling_std/pct_change/
z_score) collapse on the 1-row score frame and silently diverge from the trainer's
matrix (the present-at-train/NaN-at-serve skew the gkx-block fixed), so they are
rejected here and deferred to Phase B (the matrix-level path). The actual
evaluation reuses ``sibyl.autopilot.formula_parser.parse_and_evaluate`` (AST walk,
no eval); this module only *gates* which formulas are admitted.
"""

from __future__ import annotations

import ast
import os

# Functions safe for the shared-builder (single-row) path: each is a pointwise
# transform of its arguments — no window, no cross-row dependency. The temporal
# functions in formula_parser (rolling_mean/rolling_std/pct_change/z_score) are
# deliberately EXCLUDED.
POINTWISE_FUNCTIONS: frozenset[str] = frozenset({"ratio", "sign", "log", "abs", "clip"})


def derived_formulas_enabled() -> bool:
    """Whether formula-feature challengers are enabled (off by default).

    Mirrors the overlays-off discipline: a single env flag, killable without a
    deploy. When off, formula additions are dropped at emission and nothing in the
    train/score path computes a derived formula.
    """
    return os.getenv("SIBYL_EQUITIES_FORMULA_CHALLENGERS", "").strip().lower() in ("1", "true")


def validate_pointwise_formula(formula: str, *, vocabulary: set[str]) -> tuple[bool, str]:
    """Return ``(ok, reason)``. Accept iff the formula is parseable, uses only
    POINTWISE_FUNCTIONS, and every identifier is a function name or ∈ ``vocabulary``.

    Rejects (reason given): unparseable input; any temporal/unknown function; any
    column identifier outside the vocabulary; any node type beyond the pointwise
    grammar (attribute/subscript/lambda/comprehension/etc.) — the same closed
    grammar the parser enforces, checked here *before* a ChallengerSpec is built.
    """
    try:
        tree = ast.parse(formula, mode="eval")
    except SyntaxError as exc:
        return False, f"unparseable: {exc}"

    allowed_nodes = (
        ast.Expression,
        ast.BinOp,
        ast.UnaryOp,
        ast.BoolOp,
        ast.Compare,
        ast.Call,
        ast.Name,
        ast.Load,
        ast.Constant,
        # operators / comparisons / bool ops
        ast.Add,
        ast.Sub,
        ast.Mult,
        ast.Div,
        ast.USub,
        ast.UAdd,
        ast.Not,
        ast.And,
        ast.Or,
        ast.Lt,
        ast.LtE,
        ast.Gt,
        ast.GtE,
        ast.Eq,
        ast.NotEq,
    )
    for node in ast.walk(tree):
        if not isinstance(node, allowed_nodes):
            return False, f"disallowed expression node: {type(node).__name__}"
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name):
                return False, "only direct function calls allowed"
            if node.func.id not in POINTWISE_FUNCTIONS:
                return False, f"non-pointwise/unknown function: {node.func.id}"
        if isinstance(node, ast.Name):
            # A Name is either a function head (validated above) or a column.
            if node.id in POINTWISE_FUNCTIONS:
                continue
            if node.id not in vocabulary:
                return False, f"identifier not in vocabulary: {node.id}"
    return True, ""
