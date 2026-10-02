"""The falsifier's two members, exactly as FALSIFIER_PREREG rev 3 §3 registers them.

M1, floor-only (0 parameters): a cell is DEAD iff the floor ≥ its upper edge + m, with m = 1.0°F
when the running-max reading has a T-group and 2.0°F when it has whole °C only. The
greater-than tail is never dead. Dead mass goes to 0, then the rest renormalises.

M2, residual shift (2 parameters): the de-vigged masses define a piecewise-linear CDF through
(e₁−3, 0), (e₁, q₁), (e₂, q₁+q₂), …, (e₅, 1−q₆), (e₅+3, 1), flat at 0 and 1 outside; it is
shifted, F_s(x) = F(x − s), read back into the six cells (mass shifted past the support lands
in the tail cells), and then truncated as M1. At s = 0, M2 is M1.

The prereg's toy ladder is this module's first unit test.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

MARGIN_TENTHS_F = 1.0
MARGIN_WHOLE_C_F = 2.0
SUPPORT_PAD_F = 3.0


def cdf_knots(q: Sequence[float], edges: Sequence[float]) -> tuple[list[float], list[float]]:
    if len(q) != 6 or len(edges) != 5:
        raise ValueError("six cells over five edges")
    xs = [edges[0] - SUPPORT_PAD_F, *edges, edges[-1] + SUPPORT_PAD_F]
    cum, fs = 0.0, [0.0]
    for qi in q[:5]:
        cum += qi
        fs.append(cum)
    fs.append(1.0)
    return xs, fs


def _cdf(x: float, xs: list[float], fs: list[float]) -> float:
    if x <= xs[0]:
        return 0.0
    if x >= xs[-1]:
        return 1.0
    for k in range(len(xs) - 1):
        if xs[k] <= x <= xs[k + 1]:
            span = xs[k + 1] - xs[k]
            return fs[k] + (fs[k + 1] - fs[k]) * ((x - xs[k]) / span if span else 0.0)
    raise AssertionError("unreachable")


def median(q: Sequence[float], edges: Sequence[float]) -> float:
    """F⁻¹(0.5) of the pre-shift CDF (§2 feature N's market-implied median)."""
    xs, fs = cdf_knots(q, edges)
    for k in range(len(xs) - 1):
        if fs[k] <= 0.5 <= fs[k + 1] and fs[k + 1] > fs[k]:
            return xs[k] + (xs[k + 1] - xs[k]) * (0.5 - fs[k]) / (fs[k + 1] - fs[k])
    raise ValueError("the CDF never crosses 0.5")


def shifted_cells(q: Sequence[float], edges: Sequence[float], s: float) -> list[float]:
    """The six cell probabilities of F_s(x) = F(x − s), before any truncation."""
    xs, fs = cdf_knots(q, edges)
    at = [_cdf(e - s, xs, fs) for e in edges]
    return [at[0], *(at[i] - at[i - 1] for i in range(1, 5)), 1.0 - at[4]]


def dead_cells(edges: Sequence[float], floor_f: float | None, tenths: bool) -> list[bool]:
    if floor_f is None:
        return [False] * 6
    m = MARGIN_TENTHS_F if tenths else MARGIN_WHOLE_C_F
    return [floor_f >= upper + m for upper in edges] + [False]


def _truncate(p: Sequence[float], dead: Sequence[bool]) -> list[float] | None:
    kept = [0.0 if d else pi for pi, d in zip(p, dead, strict=True)]
    total = math.fsum(kept)
    if total <= 0:
        return None  # §3: nothing survives -> the event is excluded and counted
    return [k / total for k in kept]


def m1_probs(
    q: Sequence[float], edges: Sequence[float], floor_f: float | None, tenths: bool
) -> list[float] | None:
    return _truncate(q, dead_cells(edges, floor_f, tenths))


def m2_probs(
    q: Sequence[float], edges: Sequence[float], s: float, floor_f: float | None, tenths: bool
) -> list[float] | None:
    return _truncate(shifted_cells(q, edges, s), dead_cells(edges, floor_f, tenths))


def brier(p: Sequence[float], winner: int) -> float:
    """The event Brier: the mean over the 6 cells of (p − y)²."""
    return math.fsum((pi - (1.0 if i == winner else 0.0)) ** 2 for i, pi in enumerate(p)) / len(p)
