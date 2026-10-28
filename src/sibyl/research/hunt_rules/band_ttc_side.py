"""The ``band_ttc_side`` catalog rule (its entry, doc and parameters: the package's
``_ENTRIES``). One rule per module (#2716): its identity is this module's text and the
shared helpers it imports, never another rule's module."""

from __future__ import annotations

from collections.abc import Sequence

from sibyl.research.hunt import DecisionRow, Rule
from sibyl.research.hunt_rules._common import ttc_hours, two_sided


def _band_ttc_side(
    side: str, ask_lo_c: int, ask_hi_c: int, ttc_lo_h: float, ttc_hi_h: float,
    require_two_sided: bool, size: int,
) -> Rule:  # fmt: skip
    def band_ttc_side(rows: Sequence[DecisionRow]) -> list[tuple[str, str, int]]:
        out: list[tuple[str, str, int]] = []
        for r in rows:
            ask, _ = r.quote.ask(side)
            if ask is None or not ask_lo_c <= ask <= ask_hi_c:
                continue
            if require_two_sided and not two_sided(r.quote):
                continue
            if ttc_lo_h <= ttc_hours(r) < ttc_hi_h:
                out.append((r.ticker, side, size))
        return out

    return band_ttc_side
