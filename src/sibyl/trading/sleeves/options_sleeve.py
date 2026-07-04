"""Per-strategy options sleeve — isolated NAV from the strategy-tagged trade log.

The OCaml dx-paper strategies share ONE Alpaca paper account, so the broker
cannot attribute PnL per strategy. This read-model replays
``data/options_trades.jsonl`` (written by ``OptionsOrderProxy._log_trade``,
strategy-tagged via ``OrderRequest.strategy``) into per-strategy cash +
signed-position state. NAV = capital_base + cash + Σ(qty × mark) is
cost-basis-convention-free (mirrors festina/sleeve_nav.py's argument), so no
FIFO lot engine is needed — the PSR/drawdown consumers only read NAV.

Money is INTEGER CENTS throughout (.claude/rules/positions-ledger.md).
Option legs book at price × qty × 100 (contract multiplier); equity legs ×1.
Multi-leg entries book each leg at its LIMIT price (the proxy response carries
only a net price; Alpaca paper fills limits at-or-better) — documented
convention, encoded in the golden test, superseded by the Phase-5 fill sim.
Partial fills book min(leg.qty, filled_quantity) per leg — exact for
single-leg and equal-qty spread legs (multi-leg spread orders fill as a
unit); under-books the 2x leg of ratio spreads, which are not wired yet.
Sole writer of checkpoints: scripts/write_options_sleeve_returns.py (oneshot).
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

# $10,000 pre-registered micro-size risk unit per sleeve (Phase-4 seeding sizes
# against this same base so PSRs are comparable across sleeves).
CAPITAL_BASE_CENTS = 1_000_000

# OCC option symbol: ROOT(1-6 alnum) + YYMMDD + C/P + 8-digit strike (mills).
_OCC_RE = re.compile(r"^[A-Z][A-Z0-9]{0,5}\d{6}[CP]\d{8}$")

_BOOKABLE_STATUSES = frozenset({"filled", "partial"})


def is_option_symbol(symbol: str) -> bool:
    """True when ``symbol`` is an OCC option symbol (else an equity leg)."""
    return bool(_OCC_RE.match(symbol or ""))


def _leg_multiplier(symbol: str) -> int:
    return 100 if is_option_symbol(symbol) else 1


@dataclass
class SleeveState:
    """One strategy's isolated sleeve (integer cents; convention-free NAV)."""

    strategy: str
    cash_cents: int = 0
    positions: dict[str, int] = field(default_factory=dict)  # symbol → signed qty
    processed: set[str] = field(default_factory=set)  # booked request_ids
    marks: dict[str, int] = field(default_factory=dict)  # symbol → cents/contract


class OptionsSleeveLedger:
    """Replay the strategy-tagged options trade log into per-strategy sleeves."""

    def __init__(self, states: dict[str, SleeveState] | None = None) -> None:
        self._states: dict[str, SleeveState] = states or {}

    @property
    def states(self) -> dict[str, SleeveState]:
        return self._states

    def replay(self, entries: Iterable[dict]) -> dict[str, SleeveState]:
        """Book unprocessed filled entries; idempotent on ``request_id``."""
        for e in entries:
            status = str(e.get("status") or "").lower()
            if status not in _BOOKABLE_STATUSES:
                continue
            strategy = str(e.get("strategy") or "").strip()
            request_id = str(e.get("request_id") or "").strip()
            legs = e.get("legs") or []
            if not strategy or not request_id or not legs:
                continue
            filled_quantity = int(e.get("filled_quantity") or 0)
            state = self._states.setdefault(strategy, SleeveState(strategy=strategy))
            if request_id in state.processed:
                continue  # idempotent replay
            single_leg = len(legs) == 1
            for leg in legs:
                symbol = str(leg.get("symbol") or "")
                side = str(leg.get("side") or "").lower()
                qty = int(leg.get("qty") or 0)
                if status == "partial":
                    qty = min(qty, filled_quantity)
                if not symbol or qty <= 0 or side not in ("buy", "sell"):
                    continue
                # Single-leg: actual fill price. Multi-leg: per-leg limit price
                # (documented convention — see module docstring).
                price_cents = (
                    int(e.get("fill_price_cents") or 0)
                    if single_leg
                    else int(leg.get("limit_price_cents") or 0)
                )
                notional = price_cents * qty * _leg_multiplier(symbol)
                signed_qty = qty if side == "buy" else -qty
                state.cash_cents += -notional if side == "buy" else notional
                new_qty = state.positions.get(symbol, 0) + signed_qty
                if new_qty == 0:
                    state.positions.pop(symbol, None)
                else:
                    state.positions[symbol] = new_qty
            state.processed.add(request_id)
        return self._states


def load_trade_log(path: Path) -> list[dict]:
    """Parse the JSONL trade log; a corrupt line is skipped loudly, never fatal."""
    if not path.exists():
        return []
    out: list[dict] = []
    for i, line in enumerate(path.read_text().splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            logger.warning("options sleeve: corrupt trade-log line %d in %s — skipped", i, path)
    return out
