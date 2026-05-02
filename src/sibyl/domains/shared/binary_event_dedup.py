"""Dedupe binary-outcome Kalshi contracts that pair on a single event.

Kalshi binary-outcome games (NFL, NHL, MLB, NBA, NCAA) list each contest as
TWO contracts, one per outcome:

    KXNHLGAME-26MAY01BUFBOS-BUF   (BUF wins)
    KXNHLGAME-26MAY01BUFBOS-BOS   (BOS wins)

Buying YES on one is mathematically identical to buying NO on the other.
Trading both contracts doubles exposure on a single underlying event — a
trap that has cost real money (.claude/rules/kalshi-betting.md, 2026-04-16).

This helper groups scan results by Kalshi's event_ticker plus contract-type-
specific keys (line for spreads/totals) and keeps one canonical contract per
group. The strategy can still bet either direction on the kept contract via
Side.YES or Side.NO, so no expressiveness is lost.

Independent multi-strike contracts (totals at different lines, futures with
one team per contract) are passed through unchanged — they are not paired.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Protocol


class _ScanResult(Protocol):
    """Structural type for any scanner result with the fields we need."""

    ticker: str
    event_ticker: str
    parsed: Any  # ContractMetadata | None


def _dedup_key(r: _ScanResult) -> tuple | None:
    """Build a dedup key for a result, or None if it should pass through.

    moneyline / win:    (ctype, event_ticker)
    puck_line / spread: (ctype, event_ticker, abs(line))   — line magnitude
                        collapses both teams at the same line.
    total:              (ctype, event_ticker, line)        — collapses
                        over/under at the same line; preserves separate
                        lines as distinct events.

    Futures and unparseable contracts return None (no dedup).
    """
    if r.parsed is None:
        return None
    ctype = r.parsed.contract_type
    extra = r.parsed.extra or {}
    event = r.event_ticker

    if ctype in ("moneyline", "win"):
        return (ctype, event)
    if ctype in ("puck_line", "spread"):
        line = extra.get("line")
        if line is None:
            return None
        return (ctype, event, abs(float(line)))
    if ctype == "total":
        line = extra.get("line")
        if line is None:
            return None
        return (ctype, event, float(line))
    return None


def dedupe_binary_pairs(results: Sequence[_ScanResult]) -> list[_ScanResult]:
    """Return a new list with at most one canonical side per binary event.

    Order-preserving. Within each duplicate group, the alphabetically-first
    ticker is kept so the choice is deterministic across runs.

    Accepts ``Sequence`` (covariant) so callers can pass e.g.
    ``list[NHLScanResult]`` without a copy / cast — list invariance was
    forcing every domain caller to type-ignore the call site.
    """
    canonical: dict[tuple, str] = {}
    for r in results:
        key = _dedup_key(r)
        if key is None:
            continue
        existing = canonical.get(key)
        if existing is None or r.ticker < existing:
            canonical[key] = r.ticker

    out: list[_ScanResult] = []
    for r in results:
        key = _dedup_key(r)
        if key is None:
            out.append(r)
            continue
        if canonical[key] == r.ticker:
            out.append(r)
    return out
