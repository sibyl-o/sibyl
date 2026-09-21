"""Table-driven geometry for `cell_cut_points` — the branch a mutation walked through.

An external reviewer reversed the single-tail orientation:

    lo_tail, hi_tail = (None, tails[0]) if tails[0] < cells[0] else (tails[0], None)

and ALL 98 relevant tests still passed. 139 of 360 real events carry a single T leg, so
that branch decides the geometry of over a third of the book, and nothing drove it: every
fixture in the suite used the complete two-tail ladder.

This file is the table those fixtures were missing, plus the shapes the docstring claimed
to reject and did not: a `.25` strike silently floored into an interval, and a tail
separated from its adjacent cell by a hole. Both telescope internally while describing a
non-exhaustive event.
"""

from __future__ import annotations

import pytest

from sibyl.domains.weather.parser import cell_cut_points, event_cut_points

# The venue's own ladder (docs/VENUE_FACTS.md, captured 2026-09-18).
FULL = [70.0, 70.5, 72.5, 74.5, 76.5, 77.0]
LOWER_ONLY = [70.0, 70.5, 72.5, 74.5]  # `less` tail, no top
UPPER_ONLY = [70.5, 72.5, 74.5, 75.0]  # `greater` tail, no bottom
# NB: the tail is 75, not 77. A `greater` tail must sit exactly at the last cell's
# cap — [74,75] then Y>=76 — or 76 and 77 belong to no cell. My first draft used 77
# and this file's own tiling test caught it.


class TestTheShapesThatMustResolve:
    @pytest.mark.parametrize(
        ("ladder", "strike", "expected"),
        [
            # complete two-tail partition
            (FULL, 70.0, (None, 69.5)),
            (FULL, 70.5, (69.5, 71.5)),
            (FULL, 76.5, (75.5, 77.5)),
            (FULL, 77.0, (77.5, None)),
            # LOWER-tail-only: the tail caps the BOTTOM, intervals run off the top
            (LOWER_ONLY, 70.0, (None, 69.5)),
            (LOWER_ONLY, 70.5, (69.5, 71.5)),
            (LOWER_ONLY, 74.5, (73.5, 75.5)),
            # UPPER-tail-only: the tail caps the TOP
            (UPPER_ONLY, 75.0, (75.5, None)),
            (UPPER_ONLY, 70.5, (69.5, 71.5)),
            (UPPER_ONLY, 74.5, (73.5, 75.5)),
        ],
    )
    def test_cut_points(self, ladder, strike, expected) -> None:
        assert cell_cut_points(strike, ladder) == expected

    def test_the_single_tail_cases_point_OPPOSITE_ways(self) -> None:
        """The assertion the surviving mutation had to defeat, stated on its own.

        Reversing the orientation branch swaps exactly these two, and every other test in
        the suite is blind to it because they all register both tails.
        """
        assert cell_cut_points(70.0, LOWER_ONLY) == (None, 69.5), "a low tail caps BELOW"
        assert cell_cut_points(75.0, UPPER_ONLY) == (75.5, None), "a high tail caps ABOVE"


class TestTheShapesThatMustBeRefused:
    @pytest.mark.parametrize(
        ("ladder", "why"),
        [
            ([70.0, 72.0, 74.0], "no intervals — the pure-T ladder, 0 of 360 real events"),
            ([70.0], "a single strike has no cell to bound it"),
            ([70.5, 72.5], "no tails — the partition cannot be exhaustive"),
            ([70.0, 70.5, 74.5, 77.0], "a gap in the cells: [72,73] is missing"),
            ([70.0, 70.25, 72.25, 77.0], "a .25 strike is not this venue's interval encoding"),
            ([60.0, 70.5, 72.5, 77.0], "bottom tail is a hole away from the first interval"),
            ([70.0, 70.5, 72.5, 99.0], "top tail is a hole away from the last interval"),
            ([70.0, 71.0, 72.0, 70.5], "three tails is not a shape this grammar produces"),
        ],
    )
    def test_refused(self, ladder, why) -> None:
        got = {s: cell_cut_points(float(s), ladder) for s in ladder}
        assert all(v is None for v in got.values()), f"{why}: {got}"
        assert event_cut_points(ladder) is None, f"{why}: event cuts resolved anyway"


class TestTheCellsTile:
    @pytest.mark.parametrize("ladder", [FULL, LOWER_ONLY, UPPER_ONLY])
    def test_adjacent_cells_share_a_cut_and_leave_no_hole(self, ladder) -> None:
        """Whatever the shape, the cells must tile: each hi cut is the next lo cut."""
        bounds = [cell_cut_points(float(s), ladder) for s in sorted(ladder)]
        assert all(b is not None for b in bounds), bounds
        for (_, hi), (lo, _) in zip(bounds, bounds[1:], strict=False):
            assert hi == lo, f"cells do not tile at {hi} -> {lo}: {bounds}"
        assert bounds[0][0] is None or ladder is UPPER_ONLY
        assert bounds[-1][1] is None or ladder is LOWER_ONLY
