"""Test helpers: a broker client mock that serves ``get_positions_snapshot`` (#2508).

The Public and Alpaca reconcilers read ONE ``PositionsSnapshot`` (the parse plus the
holdings it dropped). A ``MagicMock`` client whose ``get_positions`` a test sets is
wired here so its snapshot method serves that same list, with nothing dropped:
``return_value`` and ``side_effect`` set on ``get_positions`` keep their meaning.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sibyl.markets.base import DroppedPosition, Position, PositionsSnapshot


def snapshot(
    positions: Sequence[Position], dropped: Sequence[DroppedPosition] = ()
) -> PositionsSnapshot:
    """A snapshot whose raw count is what parsed plus what dropped."""
    return PositionsSnapshot(
        positions=tuple(positions),
        dropped=tuple(dropped),
        raw_count=len(positions) + len(dropped),
    )


def serve_snapshots(client: Any) -> Any:
    """Wire ``client.get_positions_snapshot`` to whatever ``client.get_positions`` serves."""

    async def _snapshot() -> PositionsSnapshot:
        return snapshot(list(await client.get_positions()))

    client.get_positions_snapshot = _snapshot
    return client
