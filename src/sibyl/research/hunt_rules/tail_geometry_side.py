"""The ``tail_geometry_side`` catalog rule (its entry, doc and parameters: the package's
``_ENTRIES``). One rule per module (#2716): its identity is this module's text and the
shared helpers it imports, never another rule's module."""

from __future__ import annotations

from collections.abc import Sequence

from sibyl.research.hunt import DecisionRow, Rule
from sibyl.research.hunt_rules._common import is_threshold_strike, two_sided


def _tail_geometry_side(
    side: str, ask_lo_c: int, ask_hi_c: int, require_two_sided: bool, size: int
) -> Rule:
    def tail_geometry_side(rows: Sequence[DecisionRow]) -> list[tuple[str, str, int]]:
        out: list[tuple[str, str, int]] = []
        for r in rows:
            if not is_threshold_strike(r.ticker):
                continue
            ask, _ = r.quote.ask(side)
            if ask is None or not ask_lo_c <= ask <= ask_hi_c:
                continue
            if require_two_sided and not two_sided(r.quote):
                continue
            out.append((r.ticker, side, size))
        return out

    return tail_geometry_side
