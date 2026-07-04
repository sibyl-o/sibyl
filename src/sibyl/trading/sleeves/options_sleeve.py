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


class SleeveMarkUnavailable(RuntimeError):
    """An open position has no live quote and no saved mark — withhold the point."""


def _quote_mid_cents_per_contract(snap) -> int | None:
    """Mid-quote in integer cents PER CONTRACT (×100), or None if unusable.

    A non-positive quote is UNAVAILABLE (never a $0 mark) — mirrors
    festina/sleeve_nav._close_cents: fall through to the saved mark rather than
    collapsing a position to zero and fabricating a drawdown.
    """
    bid = float(getattr(snap, "bid_price", 0.0) or 0.0)
    ask = float(getattr(snap, "ask_price", 0.0) or 0.0)
    mid = (
        (bid + ask) / 2 if (bid > 0 and ask > 0) else float(getattr(snap, "last_price", 0.0) or 0.0)
    )
    if mid <= 0:
        return None
    return int(round(mid * 100)) * 100  # dollars → cents/share, ×100 multiplier


async def mark_sleeve(state: SleeveState, snapshot_fn) -> int:
    """Mark every open position (live mid → saved mark → raise); return NAV cents.

    Equity legs (non-OCC symbols) mark per-share (×1) via the same snapshot_fn
    quote if present, else saved mark. Raises SleeveMarkUnavailable on any
    position with neither — the caller WITHHOLDS the day's point (a missing
    point, never a fabricated one — ADR-021).
    """
    symbols = sorted(state.positions)
    snaps = await snapshot_fn(symbols) if symbols else {}
    for sym in symbols:
        mark: int | None = None
        snap = snaps.get(sym)
        if snap is not None:
            per_contract = _quote_mid_cents_per_contract(snap)
            if per_contract is not None:
                mark = per_contract if is_option_symbol(sym) else per_contract // 100
        if mark is None:
            saved = state.marks.get(sym)
            mark = saved if (saved is not None and saved > 0) else None
        if mark is None:
            raise SleeveMarkUnavailable(sym)
        state.marks[sym] = mark
    return nav_cents(state)


def nav_cents(state: SleeveState) -> int:
    """NAV = capital base + cash + Σ(signed qty × mark). Integer cents."""
    marked = sum(qty * state.marks[sym] for sym, qty in state.positions.items())
    return CAPITAL_BASE_CENTS + state.cash_cents + marked


def _checkpoint_path(dir_path: Path, strategy: str) -> Path:
    return Path(dir_path) / f"options_{strategy}.json"


def save_state(state: SleeveState, dir_path: Path) -> Path:
    """Atomically persist one sleeve checkpoint (tmp+rename)."""
    path = _checkpoint_path(dir_path, state.strategy)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "strategy": state.strategy,
        "cash_cents": state.cash_cents,
        "positions": state.positions,
        "processed": sorted(state.processed),
        "marks": state.marks,
    }
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True))
    tmp.replace(path)
    return path


def load_states(dir_path: Path) -> dict[str, SleeveState]:
    """Load every options_<strategy>.json checkpoint under ``dir_path``."""
    out: dict[str, SleeveState] = {}
    d = Path(dir_path)
    if not d.exists():
        return out
    for p in sorted(d.glob("options_*.json")):
        try:
            raw = json.loads(p.read_text())
            s = SleeveState(
                strategy=str(raw["strategy"]),
                cash_cents=int(raw["cash_cents"]),
                positions={k: int(v) for k, v in (raw.get("positions") or {}).items()},
                processed=set(raw.get("processed") or []),
                marks={k: int(v) for k, v in (raw.get("marks") or {}).items()},
            )
            out[s.strategy] = s
        except (ValueError, KeyError, TypeError):
            logger.warning("options sleeve: corrupt checkpoint %s — skipped", p)
    return out
