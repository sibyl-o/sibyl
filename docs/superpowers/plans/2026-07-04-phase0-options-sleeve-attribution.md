# Phase 0: Options Sleeve-NAV Attribution — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Per-strategy isolated PnL attribution for the OCaml options strategies sharing the single Alpaca paper account — each strategy gets its own NAV series, daily returns.jsonl, StrategyTournament round, and `model_performance_series` row.

**Architecture:** A read-model ledger (`OptionsSleeveLedger`) replays the strategy-tagged trade log (`data/options_trades.jsonl`, written by `OptionsOrderProxy._log_trade` — the `strategy` tag already flows from OCaml via `OrderRequest.strategy`) into per-strategy **cash + signed-positions** state (convention-free NAV, mirroring `festina/sleeve_nav.py`'s rationale — no FIFO lot accounting needed since the drawdown/PSR consumers only read NAV). Open positions are marked via Alpaca option snapshots (mid-quote) with checkpoint-saved-mark fallback; an unmarkable position **withholds that day's point** (a missing point, never a fabricated one — ADR-021). A daily oneshot emits per-strategy returns.jsonl (R-CONTRACT shape) → `score_round_for_strategy_pnl` → `StrategyTournament(domain="options")` + `persist_strategy_series_point(domain="options", metric_kind="psr", sim=True)`.

**Tech Stack:** Python 3.13, pytest, orjson-free stdlib json (matches sleeve_nav), systemd user units, PG via `sibyl.db`.

## Global Constraints

- **Money is integer cents everywhere. No floats on any fill/settle/PnL path** (`.claude/rules/positions-ledger.md`). Option notional = `price_cents × qty × 100` (contract multiplier); equity legs ×1.
- **Never fabricate a mark or a series point.** Unmarkable position → withhold the day's point for that sleeve (log it). Mirrors `futures_efficacy` mark-provenance honesty.
- **`sim=True` on every scoreboard write** — these are paper fills; the `:sim` discriminator is mandatory.
- **Domain attribution:** every sleeve tagged `domain="options"`.
- **Idempotency:** replay is keyed by `request_id`; re-running the oneshot over the same log reproduces identical state.
- **Multi-leg fill convention (documented decision):** single-leg entries book at `fill_price_cents`; multi-leg entries book each leg at its `limit_price_cents` (Alpaca paper fills limit orders at-or-better; the proxy's response carries only a net price). Encoded in the golden test; refined when the Phase-5 fill simulator replaces Alpaca fills.
- **Partial-fill convention (operator-ratified 2026-07-04, generalized by the panel fix wave to CUMULATIVE tracking):** `SleeveState.filled_by_request` tracks cumulative filled qty per `request_id`; each entry books the INCREMENT (`min(leg.qty, cum) − min(leg.qty, prior)` per leg), so `partial(4)` → `filled(10)` books 4 then 6, idempotently. Exact for single-leg + equal-qty spread legs; warns on unequal-leg partials (ratio spreads not wired).
- **Panel-wave conventions (2026-07-04, post-review — all 6 external legs):** mid-quote precision computed at full precision before rounding (`int(round(mid × 100 × multiplier))` — never round per-share first); a leg with resolved `price_cents ≤ 0` skips the WHOLE entry unprocessed (no free positions); `n_trials = len(states)` (the hypothesis FAMILY, not today's scored subset); `mark_sleeve` updates marks atomically (all-or-nothing); marks popped on position close; `write_returns_jsonl` emits only 1-business-day-gap returns (a withheld day's spanning return is also withheld); an OCC symbol expired vs `as_of` raises `SleeveMarkUnavailable` (loud withhold — intrinsic settlement is a recorded follow-up); torn/corrupt log lines skipped, never half-parsed.
- **Sole writer:** the daily oneshot. Checkpoints at `data/sleeves/options_<strategy>.json`.
- **Before ANY merge:** `just pre-push` green → open PR → `mcp__expert-panel__panel_review` on the diff → address CONFIRMED findings → `just safe-merge`. (Standing operator directive 2026-07-04.)
- Worktree: run everything from `/Users/dro/rice/sibyl/.claude/worktrees/refactored-skipping-seal`. Commit with `git -C <worktree-path>` (literal path).

**Verified interfaces consumed (do not re-derive):**
- `options_trades.jsonl` entry: `{timestamp, request_id, strategy, underlying, legs:[{symbol, side, qty, limit_price_cents}], status, fill_price_cents, filled_quantity, order_id, error}` (`src/sibyl/execution/options_proxy.py:67-96`).
- `AlpacaClient.get_options_snapshot(symbols: list[str]) -> dict[str, AlpacaOptionsSnapshot]` with fields `bid_price: float, ask_price: float, last_price: float` (`exchanges/alpaca/client.py:889`, `schemas.py:249`).
- `score_round_for_strategy_pnl(*, challenger_name, as_of, domain="futures", returns=None, returns_path=None, n_trials=1, cohort_label="") -> RoundResult` — PSR lands in `.ic` (`research/strategy_tournament.py:116`).
- `StrategyTournament(domain=..., state_path=...)`, `.register_challenger(ChallengerSpec(name=..., parent_model_id=...))`, `.record_round(result)`, `.compute_leaderboard()` (template: `scripts/run_r_strategies.py:50-77`).
- `persist_strategy_series_point(db, *, model_id, model_version, domain, metric_kind, n_observations, min_observations, window_anchor, window_days, sim, psr=..., psr_ci_low=..., psr_ci_high=..., dsr=..., low_sample=..., data_root=...)` (`monitoring/scoreboard.py:1377`). Floors: refuse below `min_observations` — we pass **30** (the canonical futures floor; points are *refused, not faked* until ~6 weeks of dailies accrue — expected and honest).
- Returns.jsonl contract: `{"date": "YYYY-MM-DD", "return": 0.0012}` one line per day ascending; empty file = valid no-signal (`r_strategies/CONTRACT.md`).

---

### Task 1: `OptionsSleeveLedger` — trade-log replay into per-strategy cash+positions

**Files:**
- Create: `src/sibyl/trading/sleeves/__init__.py`
- Create: `src/sibyl/trading/sleeves/options_sleeve.py`
- Test: `tests/unit/trading/sleeves/test_options_sleeve.py` (+ empty `tests/unit/trading/sleeves/__init__.py`)

**Interfaces:**
- Produces: `SleeveState` dataclass (`strategy: str, cash_cents: int, positions: dict[str, int], processed: set[str], marks: dict[str, int]`); `OptionsSleeveLedger.replay(entries: Iterable[dict]) -> dict[str, SleeveState]` (strategy → state); `load_trade_log(path: Path) -> list[dict]`; `is_option_symbol(symbol: str) -> bool`; `CAPITAL_BASE_CENTS = 1_000_000` ($10k pre-registered micro-size risk unit per sleeve).
- Consumes: `data/options_trades.jsonl` shape above.

- [ ] **Step 1: Write the failing tests**

```python
"""tests/unit/trading/sleeves/test_options_sleeve.py"""
from sibyl.trading.sleeves.options_sleeve import (
    CAPITAL_BASE_CENTS,
    OptionsSleeveLedger,
    is_option_symbol,
)

def _entry(request_id, strategy, legs, status="filled", fill_price_cents=0, filled_quantity=1):
    return {
        "timestamp": "2026-07-01T15:00:00+00:00",
        "request_id": request_id,
        "strategy": strategy,
        "underlying": "AAPL",
        "legs": legs,
        "status": status,
        "fill_price_cents": fill_price_cents,
        "filled_quantity": filled_quantity,
        "order_id": f"oid-{request_id}",
        "error": None,
    }

def test_is_option_symbol():
    assert is_option_symbol("AAPL260117C00230000")
    assert not is_option_symbol("AAPL")

def test_single_leg_sell_books_credit_times_multiplier():
    # Sell 2 calls at fill 450¢/share → cash += 450 * 2 * 100 = 90_000¢
    e = _entry("r1", "covered_call",
               [{"symbol": "AAPL260117C00230000", "side": "sell", "qty": 2, "limit_price_cents": 440}],
               fill_price_cents=450, filled_quantity=2)
    states = OptionsSleeveLedger().replay([e])
    s = states["covered_call"]
    assert s.cash_cents == 90_000
    assert s.positions == {"AAPL260117C00230000": -2}

def test_multi_leg_books_per_leg_limit_prices():
    # Iron-condor-style 2-leg: sell put 300¢, buy put 120¢, qty 1 each →
    # cash += 300*100 - 120*100 = 18_000¢ (per-leg LIMIT prices, documented convention)
    e = _entry("r2", "iron_condor",
               [{"symbol": "AAPL260117P00200000", "side": "sell", "qty": 1, "limit_price_cents": 300},
                {"symbol": "AAPL260117P00190000", "side": "buy", "qty": 1, "limit_price_cents": 120}],
               fill_price_cents=180, filled_quantity=1)
    s = OptionsSleeveLedger().replay([e])["iron_condor"]
    assert s.cash_cents == 18_000
    assert s.positions == {"AAPL260117P00200000": -1, "AAPL260117P00190000": 1}

def test_replay_is_idempotent_on_request_id():
    e = _entry("r3", "csp",
               [{"symbol": "AAPL260117P00200000", "side": "sell", "qty": 1, "limit_price_cents": 300}],
               fill_price_cents=300)
    ledger = OptionsSleeveLedger()
    once = ledger.replay([e])
    twice = ledger.replay([e])  # same request_id again → no double book
    assert twice["csp"].cash_cents == once["csp"].cash_cents == 30_000

def test_non_filled_entries_are_skipped():
    e = _entry("r4", "csp",
               [{"symbol": "AAPL260117P00200000", "side": "sell", "qty": 1, "limit_price_cents": 300}],
               status="rejected", fill_price_cents=0, filled_quantity=0)
    states = OptionsSleeveLedger().replay([e])
    assert "csp" not in states or states["csp"].cash_cents == 0

def test_strategies_isolate():
    e1 = _entry("r5", "covered_call",
                [{"symbol": "AAPL260117C00230000", "side": "sell", "qty": 1, "limit_price_cents": 450}],
                fill_price_cents=450)
    e2 = _entry("r6", "csp",
                [{"symbol": "AAPL260117P00200000", "side": "sell", "qty": 1, "limit_price_cents": 300}],
                fill_price_cents=300)
    states = OptionsSleeveLedger().replay([e1, e2])
    assert states["covered_call"].cash_cents == 45_000
    assert states["csp"].cash_cents == 30_000
    assert CAPITAL_BASE_CENTS == 1_000_000
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/trading/sleeves/test_options_sleeve.py -q`
Expected: FAIL — `ModuleNotFoundError: No module named 'sibyl.trading.sleeves'`

- [ ] **Step 3: Implement `options_sleeve.py`**

```python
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
Sole writer of checkpoints: scripts/write_options_sleeve_returns.py (oneshot).
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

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
            state = self._states.setdefault(strategy, SleeveState(strategy=strategy))
            if request_id in state.processed:
                continue  # idempotent replay
            single_leg = len(legs) == 1
            for leg in legs:
                symbol = str(leg.get("symbol") or "")
                side = str(leg.get("side") or "").lower()
                qty = int(leg.get("qty") or 0)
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
```

Create `src/sibyl/trading/sleeves/__init__.py`:

```python
"""Per-strategy sleeve-NAV attribution (Phase 0 of the fast-domain flywheel)."""
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/trading/sleeves/test_options_sleeve.py -q`
Expected: 6 passed

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl/.claude/worktrees/refactored-skipping-seal add src/sibyl/trading/sleeves/ tests/unit/trading/sleeves/
git -C /Users/dro/rice/sibyl/.claude/worktrees/refactored-skipping-seal commit -m "feat(sleeves): OptionsSleeveLedger — per-strategy replay of the options trade log"
```

---

### Task 2: Checkpoint persistence + marking (Alpaca mid-quote, saved-mark fallback, withhold-on-unmarkable)

**Files:**
- Modify: `src/sibyl/trading/sleeves/options_sleeve.py` (append)
- Test: `tests/unit/trading/sleeves/test_options_sleeve.py` (append)

**Interfaces:**
- Produces: `SleeveMarkUnavailable(RuntimeError)`; `save_state(state, dir_path) -> Path` / `load_states(dir_path) -> dict[str, SleeveState]` (checkpoint `data/sleeves/options_<strategy>.json`); `async mark_sleeve(state, snapshot_fn) -> int` (returns nav_cents, raises `SleeveMarkUnavailable`); `nav_cents(state) -> int` (marks already applied).
- Consumes: `snapshot_fn: Callable[[list[str]], Awaitable[dict[str, Any]]]` — injected; production passes `AlpacaClient.get_options_snapshot`; tests pass a fake. Snapshot objects expose `bid_price/ask_price/last_price` **floats in dollars** (`schemas.py:249`) — convert to integer cents at the boundary, mid-quote, ×100 multiplier.

- [ ] **Step 1: Write the failing tests** (append to the test file)

```python
import asyncio
import pytest
from dataclasses import dataclass as _dc
from sibyl.trading.sleeves.options_sleeve import (
    SleeveMarkUnavailable,
    SleeveState,
    load_states,
    mark_sleeve,
    nav_cents,
    save_state,
)

@_dc
class _Snap:
    bid_price: float
    ask_price: float
    last_price: float

def _snap_fn(quotes):
    async def fn(symbols):
        return {s: quotes[s] for s in symbols if s in quotes}
    return fn

def test_mark_sleeve_mid_quote_times_multiplier():
    # Short 1 call, quote mid = (4.40 + 4.60)/2 = 4.50 → mark 450¢ × 100 = 45_000¢/contract
    s = SleeveState(strategy="covered_call", cash_cents=45_000,
                    positions={"AAPL260117C00230000": -1})
    nav = asyncio.run(mark_sleeve(s, _snap_fn({"AAPL260117C00230000": _Snap(4.40, 4.60, 4.50)})))
    # NAV = base + cash + (-1 × 45_000) = 1_000_000 + 45_000 - 45_000
    assert nav == 1_000_000
    assert s.marks["AAPL260117C00230000"] == 45_000

def test_mark_sleeve_falls_back_to_saved_mark():
    s = SleeveState(strategy="csp", cash_cents=30_000,
                    positions={"AAPL260117P00200000": -1},
                    marks={"AAPL260117P00200000": 28_000})
    nav = asyncio.run(mark_sleeve(s, _snap_fn({})))  # no live quote
    assert nav == 1_000_000 + 30_000 - 28_000

def test_mark_sleeve_raises_when_unmarkable():
    s = SleeveState(strategy="csp", positions={"AAPL260117P00200000": -1})
    with pytest.raises(SleeveMarkUnavailable):
        asyncio.run(mark_sleeve(s, _snap_fn({})))

def test_zero_or_negative_quote_is_unavailable_not_a_zero_mark():
    s = SleeveState(strategy="csp", positions={"AAPL260117P00200000": -1},
                    marks={"AAPL260117P00200000": 28_000})
    nav = asyncio.run(mark_sleeve(s, _snap_fn({"AAPL260117P00200000": _Snap(0.0, 0.0, 0.0)})))
    assert nav == 1_000_000 - 28_000  # fell through to saved mark, never marked to 0

def test_checkpoint_roundtrip(tmp_path):
    s = SleeveState(strategy="csp", cash_cents=30_000,
                    positions={"AAPL260117P00200000": -1},
                    processed={"r1"}, marks={"AAPL260117P00200000": 28_000})
    save_state(s, tmp_path)
    loaded = load_states(tmp_path)["csp"]
    assert loaded == s
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/unit/trading/sleeves/test_options_sleeve.py -q`
Expected: FAIL — `ImportError: cannot import name 'SleeveMarkUnavailable'`

- [ ] **Step 3: Implement** (append to `options_sleeve.py`)

```python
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
    mid = (bid + ask) / 2 if (bid > 0 and ask > 0) else float(getattr(snap, "last_price", 0.0) or 0.0)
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
```

- [ ] **Step 4: Run tests**

Run: `uv run pytest tests/unit/trading/sleeves/test_options_sleeve.py -q`
Expected: 11 passed

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl/.claude/worktrees/refactored-skipping-seal add -u && git -C /Users/dro/rice/sibyl/.claude/worktrees/refactored-skipping-seal commit -m "feat(sleeves): checkpoints + mid-quote marking with withhold-on-unmarkable"
```

---

### Task 3: NAV history + daily returns.jsonl (R-CONTRACT shape)

**Files:**
- Create: `src/sibyl/trading/sleeves/returns_writer.py`
- Test: `tests/unit/trading/sleeves/test_returns_writer.py`

**Interfaces:**
- Produces: `append_nav_point(history_path: Path, date_iso: str, nav_cents: int) -> None` (idempotent per date — same date+nav re-append is a no-op; same date different nav overwrites: intraday re-run updates today's point); `write_returns_jsonl(history_path: Path, out_path: Path) -> int` (returns n lines; daily fractional `round((nav_t - nav_{t-1}) / nav_{t-1}, 8)`; <2 history points → empty file, the CONTRACT's valid no-signal).
- Consumes: NAV history JSONL `{"date": "YYYY-MM-DD", "nav_cents": 1000000}` ascending, one per date.

- [ ] **Step 1: Write the failing tests**

```python
"""tests/unit/trading/sleeves/test_returns_writer.py"""
import json
from sibyl.trading.sleeves.returns_writer import append_nav_point, write_returns_jsonl

def _read(p):
    return [json.loads(x) for x in p.read_text().splitlines() if x.strip()]

def test_append_and_derive_returns(tmp_path):
    hist = tmp_path / "hist.jsonl"
    out = tmp_path / "returns.jsonl"
    append_nav_point(hist, "2026-07-01", 1_000_000)
    append_nav_point(hist, "2026-07-02", 1_010_000)   # +1.0%
    append_nav_point(hist, "2026-07-03", 1_004_950)   # -0.5%
    n = write_returns_jsonl(hist, out)
    rows = _read(out)
    assert n == 2 and [r["date"] for r in rows] == ["2026-07-02", "2026-07-03"]
    assert rows[0]["return"] == 0.01
    assert rows[1]["return"] == -0.005

def test_same_date_overwrites_not_duplicates(tmp_path):
    hist = tmp_path / "hist.jsonl"
    append_nav_point(hist, "2026-07-01", 1_000_000)
    append_nav_point(hist, "2026-07-01", 1_002_000)  # intraday re-run
    assert _read(hist) == [{"date": "2026-07-01", "nav_cents": 1_002_000}]

def test_single_point_yields_empty_returns(tmp_path):
    hist = tmp_path / "hist.jsonl"
    out = tmp_path / "returns.jsonl"
    append_nav_point(hist, "2026-07-01", 1_000_000)
    assert write_returns_jsonl(hist, out) == 0
    assert out.read_text() == ""  # valid no-signal per CONTRACT.md
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/unit/trading/sleeves/test_returns_writer.py -q`
Expected: FAIL — `ModuleNotFoundError`

- [ ] **Step 3: Implement `returns_writer.py`**

```python
"""Sleeve NAV history → daily fractional returns.jsonl (r_strategies CONTRACT shape).

History is OURS (unlike the OCaml snapshot the ocaml_paper_returns accumulator
wraps), so no reset detection is needed: one {"date","nav_cents"} line per date,
ascending, same-date re-append overwrites (intraday re-runs update today's
point). Output feeds strategy_tournament._load_returns verbatim.
"""

from __future__ import annotations

import json
from pathlib import Path


def append_nav_point(history_path: Path, date_iso: str, nav_cents: int) -> None:
    """Upsert one (date, nav) into the ascending JSONL history."""
    history_path.parent.mkdir(parents=True, exist_ok=True)
    rows: dict[str, int] = {}
    if history_path.exists():
        for line in history_path.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            r = json.loads(line)
            rows[str(r["date"])] = int(r["nav_cents"])
    rows[date_iso] = int(nav_cents)
    lines = [json.dumps({"date": d, "nav_cents": rows[d]}) for d in sorted(rows)]
    tmp = history_path.with_suffix(".jsonl.tmp")
    tmp.write_text("\n".join(lines) + "\n")
    tmp.replace(history_path)


def write_returns_jsonl(history_path: Path, out_path: Path) -> int:
    """Derive daily fractional returns from consecutive NAV points; return count."""
    navs: list[tuple[str, int]] = []
    if history_path.exists():
        for line in history_path.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            r = json.loads(line)
            navs.append((str(r["date"]), int(r["nav_cents"])))
    navs.sort()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for (_, prev), (date, cur) in zip(navs, navs[1:]):
        if prev <= 0:
            continue  # never divide by a non-positive NAV
        lines.append(json.dumps({"date": date, "return": round((cur - prev) / prev, 8)}))
    out_path.write_text(("\n".join(lines) + "\n") if lines else "")
    return len(lines)
```

- [ ] **Step 4: Run tests** — `uv run pytest tests/unit/trading/sleeves/ -q` — Expected: 14 passed

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl/.claude/worktrees/refactored-skipping-seal add src/sibyl/trading/sleeves/returns_writer.py tests/unit/trading/sleeves/test_returns_writer.py
git -C /Users/dro/rice/sibyl/.claude/worktrees/refactored-skipping-seal commit -m "feat(sleeves): NAV history + CONTRACT-shape daily returns writer"
```

---

### Task 4: Tournament round + scoreboard series tap

**Files:**
- Create: `src/sibyl/trading/sleeves/scoring.py`
- Test: `tests/unit/trading/sleeves/test_scoring.py`

**Interfaces:**
- Produces: `score_sleeve(tournament, *, strategy: str, returns_path: str, as_of: str, n_trials: int) -> RoundResult | None` (register `ChallengerSpec(name=f"ocaml_{strategy}", parent_model_id=f"ocaml_{strategy}")` if new, `score_round_for_strategy_pnl(domain="options", ...)`, `record_round`; None when the round has <2 returns — nothing recorded); `persist_sleeve_point(db, *, strategy, round_result, window_anchor, n_observations) -> dict | None` (thin wrapper over `persist_strategy_series_point(domain="options", metric_kind="psr", sim=True, min_observations=30, model_id=f"ocaml_{strategy}", model_version=1, window_days=90, data_root=Path("data"))`, psr from `round_result.ic`, low_sample=`n_observations < 30`).
- Consumes: Task 3's returns.jsonl; verified signatures in Global Constraints. `n_trials` = number of sleeves scored this run (honest within-batch multiple-testing penalty; the global counter arrives in Phase 5).

- [ ] **Step 1: Write the failing tests**

```python
"""tests/unit/trading/sleeves/test_scoring.py"""
import json
from sibyl.research.strategy_tournament import StrategyTournament
from sibyl.trading.sleeves.scoring import persist_sleeve_point, score_sleeve

def _returns_file(tmp_path, rows):
    p = tmp_path / "ocaml_csp.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in rows) + ("\n" if rows else ""))
    return p

def test_score_sleeve_records_round(tmp_path):
    t = StrategyTournament(domain="options", state_path=str(tmp_path / "state.json"))
    rp = _returns_file(tmp_path, [
        {"date": "2026-07-01", "return": 0.001},
        {"date": "2026-07-02", "return": -0.0004},
        {"date": "2026-07-03", "return": 0.0007},
    ])
    rr = score_sleeve(t, strategy="csp", returns_path=str(rp), as_of="2026-07-03", n_trials=5)
    assert rr is not None and rr.ic is not None  # PSR landed in .ic
    assert "ocaml_csp" in t.state.challengers

def test_score_sleeve_short_series_records_nothing(tmp_path):
    t = StrategyTournament(domain="options", state_path=str(tmp_path / "state.json"))
    rp = _returns_file(tmp_path, [{"date": "2026-07-01", "return": 0.001}])
    assert score_sleeve(t, strategy="csp", returns_path=str(rp), as_of="2026-07-01", n_trials=5) is None

class _FakeDb:
    def __init__(self):
        self.executed = []
    def execute(self, sql, params=None):
        self.executed.append((sql, params))

def test_persist_sleeve_point_below_floor_is_refused(tmp_path):
    from datetime import UTC, datetime
    from sibyl.research.tournament import RoundResult
    rr = RoundResult(challenger="ocaml_csp", as_of="2026-07-03", ic=0.61,
                     n_observations=3, pred_std=0.0006)
    out = persist_sleeve_point(_FakeDb(), strategy="csp", round_result=rr,
                               window_anchor=datetime(2026, 7, 3, tzinfo=UTC),
                               n_observations=3)
    assert out is None  # 3 < min_observations=30 → refused, never faked (ADR-021)
```

NOTE for implementer: `RoundResult`'s exact constructor lives in `src/sibyl/research/tournament.py` — if fields differ from `(challenger, as_of, ic, n_observations, pred_std)`, build the test fixture via `score_round_for_strategy_pnl(challenger_name="ocaml_csp", as_of="2026-07-03", domain="options", returns=[0.001, -0.0004, 0.0007], n_trials=5)` instead, which is guaranteed-correct construction. Do not change `persist_sleeve_point`'s contract.

- [ ] **Step 2: Run to verify failure** — `uv run pytest tests/unit/trading/sleeves/test_scoring.py -q` — Expected: FAIL `ModuleNotFoundError`

- [ ] **Step 3: Implement `scoring.py`**

```python
"""Score sleeve return series into the options StrategyTournament + scoreboard.

Template: scripts/run_r_strategies.py::score_into_tournament (the proven
R-strategy path). PSR lands in RoundResult.ic; the scoreboard point goes through
persist_strategy_series_point(domain="options", metric_kind="psr", sim=True) —
paper fills, honestly discriminated. min_observations=30 (the canonical futures
floor): points are REFUSED (not faked) until ~6 weeks of dailies accrue.
"""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from sibyl.monitoring.scoreboard import persist_strategy_series_point
from sibyl.research.strategy_tournament import StrategyTournament, score_round_for_strategy_pnl
from sibyl.research.tournament import ChallengerSpec, RoundResult

logger = logging.getLogger(__name__)

MODEL_ID_PREFIX = "ocaml_"
MIN_OBSERVATIONS = 30  # canonical floor (futures_psr_passes / panel hygiene)
WINDOW_DAYS = 90


def sleeve_model_id(strategy: str) -> str:
    return f"{MODEL_ID_PREFIX}{strategy}"


def score_sleeve(
    tournament: StrategyTournament,
    *,
    strategy: str,
    returns_path: str,
    as_of: str,
    n_trials: int,
) -> RoundResult | None:
    """Register (if new) + score one sleeve's round; None ⇒ nothing recorded."""
    name = sleeve_model_id(strategy)
    if name not in tournament.state.challengers:
        tournament.register_challenger(ChallengerSpec(name=name, parent_model_id=name))
    result = score_round_for_strategy_pnl(
        challenger_name=name,
        as_of=as_of,
        domain="options",
        returns_path=returns_path,
        n_trials=max(1, int(n_trials)),
    )
    if result.ic is None:  # <2 returns → no PSR → record nothing (no fake zero)
        return None
    tournament.record_round(result)
    return result


def persist_sleeve_point(
    db: Any,
    *,
    strategy: str,
    round_result: RoundResult,
    window_anchor: datetime,
    n_observations: int,
) -> dict[str, Any] | None:
    """One per-sleeve PSR point → model_performance_series (sim, fail-closed)."""
    return persist_strategy_series_point(
        db,
        model_id=sleeve_model_id(strategy),
        model_version=1,
        domain="options",
        metric_kind="psr",
        n_observations=int(n_observations),
        min_observations=MIN_OBSERVATIONS,
        window_anchor=window_anchor,
        window_days=WINDOW_DAYS,
        sim=True,
        psr=round_result.ic,
        low_sample=int(n_observations) < MIN_OBSERVATIONS,
        data_root=Path("data"),
    )
```

- [ ] **Step 4: Run tests** — `uv run pytest tests/unit/trading/sleeves/ -q` — Expected: 17 passed

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl/.claude/worktrees/refactored-skipping-seal add src/sibyl/trading/sleeves/scoring.py tests/unit/trading/sleeves/test_scoring.py
git -C /Users/dro/rice/sibyl/.claude/worktrees/refactored-skipping-seal commit -m "feat(sleeves): tournament round + sim-discriminated scoreboard PSR tap"
```

---

### Task 5: Oneshot CLI — `scripts/write_options_sleeve_returns.py`

**Files:**
- Create: `scripts/write_options_sleeve_returns.py`
- Test: `tests/unit/scripts/test_write_options_sleeve_returns.py`

**Interfaces:**
- Produces: CLI `uv run python scripts/write_options_sleeve_returns.py [--trade-log data/options_trades.jsonl] [--sleeves-dir data/sleeves] [--out-dir data/research/options_sleeve_returns] [--state-path data/research/options_tournament_state.json] [--as-of YYYY-MM-DD] [--no-db] [--no-mark]`. Orchestration per run: load checkpoints → replay trade log → mark each sleeve (AlpacaClient snapshots; `SleeveMarkUnavailable` ⇒ **skip that sleeve's point today**, log WARNING, still save the replayed checkpoint) → append NAV → write returns.jsonl → score into tournament (`n_trials` = sleeves scored) → persist scoreboard points (unless `--no-db`). Fail-soft per sleeve; exit 0 unless the trade log itself is unreadable.
- Consumes: Tasks 1–4 exports, `AlpacaClient(auth=AlpacaAuth.from_env())` + `.get_options_snapshot` (exact pattern: `options_proxy.py:108-112`), `sibyl.db` for the PG handle.

- [ ] **Step 1: Write the failing test** (drives the pure orchestration function, injected ports, no network)

```python
"""tests/unit/scripts/test_write_options_sleeve_returns.py"""
import asyncio
import json
from pathlib import Path
import sys

sys.path.insert(0, "scripts")
from write_options_sleeve_returns import run_once  # noqa: E402

def test_run_once_end_to_end(tmp_path):
    trade_log = tmp_path / "options_trades.jsonl"
    trade_log.write_text(json.dumps({
        "timestamp": "2026-07-01T15:00:00+00:00", "request_id": "r1",
        "strategy": "covered_call", "underlying": "AAPL",
        "legs": [{"symbol": "AAPL260117C00230000", "side": "sell", "qty": 1,
                   "limit_price_cents": 450}],
        "status": "filled", "fill_price_cents": 450, "filled_quantity": 1,
        "order_id": "o1", "error": None}) + "\n")

    class _Snap:
        bid_price, ask_price, last_price = 4.40, 4.60, 4.50
    async def fake_snapshots(symbols):
        return {s: _Snap() for s in symbols}

    summary = asyncio.run(run_once(
        trade_log=trade_log, sleeves_dir=tmp_path / "sleeves",
        out_dir=tmp_path / "returns", state_path=str(tmp_path / "state.json"),
        as_of="2026-07-01", snapshot_fn=fake_snapshots, db=None,
    ))
    assert summary["sleeves_processed"] == ["covered_call"]
    assert (tmp_path / "sleeves" / "options_covered_call.json").exists()
    hist = (tmp_path / "sleeves" / "history_covered_call.jsonl").read_text()
    assert json.loads(hist)["nav_cents"] == 1_000_000  # 45_000 credit − 45_000 marked short

def test_run_once_withholds_on_unmarkable(tmp_path):
    trade_log = tmp_path / "options_trades.jsonl"
    trade_log.write_text(json.dumps({
        "timestamp": "2026-07-01T15:00:00+00:00", "request_id": "r1",
        "strategy": "csp", "underlying": "AAPL",
        "legs": [{"symbol": "AAPL260117P00200000", "side": "sell", "qty": 1,
                   "limit_price_cents": 300}],
        "status": "filled", "fill_price_cents": 300, "filled_quantity": 1,
        "order_id": "o1", "error": None}) + "\n")
    async def no_quotes(symbols):
        return {}
    summary = asyncio.run(run_once(
        trade_log=trade_log, sleeves_dir=tmp_path / "sleeves",
        out_dir=tmp_path / "returns", state_path=str(tmp_path / "state.json"),
        as_of="2026-07-01", snapshot_fn=no_quotes, db=None,
    ))
    assert summary["sleeves_withheld"] == ["csp"]
    # checkpoint still saved (replay is not lost); NO nav point appended
    assert (tmp_path / "sleeves" / "options_csp.json").exists()
    assert not (tmp_path / "sleeves" / "history_csp.jsonl").exists()
```

- [ ] **Step 2: Run to verify failure** — `uv run pytest tests/unit/scripts/test_write_options_sleeve_returns.py -q` — Expected: FAIL (module missing)

- [ ] **Step 3: Implement the script**

```python
#!/usr/bin/env python3
"""Oneshot: options trade log → per-strategy sleeve NAV → returns → tournament + scoreboard.

Phase 0 of the fast-domain flywheel (see docs/superpowers/specs/
2026-07-04-flywheel-fast-domain-design.md). SOLE WRITER of the sleeve
checkpoints. Per-sleeve fail-soft: an unmarkable sleeve WITHHOLDS today's point
(never fabricates a mark — ADR-021) but keeps its replayed checkpoint. Exit 0
unless the trade log itself is unreadable.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.research.strategy_tournament import StrategyTournament
from sibyl.trading.sleeves.options_sleeve import (
    OptionsSleeveLedger,
    SleeveMarkUnavailable,
    load_states,
    load_trade_log,
    mark_sleeve,
    save_state,
)
from sibyl.trading.sleeves.returns_writer import append_nav_point, write_returns_jsonl
from sibyl.trading.sleeves.scoring import persist_sleeve_point, score_sleeve

logger = logging.getLogger("options_sleeves")

DEFAULT_TRADE_LOG = "data/options_trades.jsonl"
DEFAULT_SLEEVES_DIR = "data/sleeves"
DEFAULT_OUT_DIR = "data/research/options_sleeve_returns"
DEFAULT_STATE_PATH = "data/research/options_tournament_state.json"


async def run_once(
    *,
    trade_log: Path,
    sleeves_dir: Path,
    out_dir: Path,
    state_path: str,
    as_of: str,
    snapshot_fn,
    db: Any,
) -> dict[str, Any]:
    """One full pass; returns a summary dict (tested directly, ports injected)."""
    ledger = OptionsSleeveLedger(load_states(sleeves_dir))
    states = ledger.replay(load_trade_log(trade_log))
    tournament = StrategyTournament(domain="options", state_path=state_path)
    processed: list[str] = []
    withheld: list[str] = []
    scored: list[tuple[str, str]] = []  # (strategy, returns_path)
    for strategy in sorted(states):
        state = states[strategy]
        try:
            nav = await mark_sleeve(state, snapshot_fn)
        except SleeveMarkUnavailable as exc:
            logger.warning("sleeve %s: unmarkable (%s) — point WITHHELD today", strategy, exc)
            save_state(state, sleeves_dir)  # replay survives; the POINT is withheld
            withheld.append(strategy)
            continue
        save_state(state, sleeves_dir)
        hist = sleeves_dir / f"history_{strategy}.jsonl"
        append_nav_point(hist, as_of, nav)
        rp = out_dir / f"ocaml_{strategy}.jsonl"
        n = write_returns_jsonl(hist, rp)
        processed.append(strategy)
        if n > 0:
            scored.append((strategy, str(rp)))
    n_trials = max(1, len(scored))
    points_written = 0
    for strategy, rp in scored:
        rr = score_sleeve(
            tournament, strategy=strategy, returns_path=rp, as_of=as_of, n_trials=n_trials
        )
        if rr is None or db is None:
            continue
        anchor = datetime.fromisoformat(as_of).replace(tzinfo=UTC)
        if persist_sleeve_point(
            db, strategy=strategy, round_result=rr,
            window_anchor=anchor, n_observations=rr.n_observations,
        ):
            points_written += 1
    tournament.compute_leaderboard()
    return {
        "sleeves_processed": processed,
        "sleeves_withheld": withheld,
        "rounds_scored": len(scored),
        "points_written": points_written,
    }


def _real_ports(no_db: bool, no_mark: bool):
    """Wire production snapshot_fn + db (import here: keep run_once test-pure)."""
    if no_mark:
        async def _no_quotes(symbols):  # saved-mark fallback only
            return {}
        snapshot_fn = _no_quotes
    else:
        from sibyl.exchanges.alpaca.auth import AlpacaAuth
        from sibyl.exchanges.alpaca.client import AlpacaClient

        client = AlpacaClient(auth=AlpacaAuth.from_env())  # options_proxy.py:108 pattern
        snapshot_fn = client.get_options_snapshot
    db = None
    if not no_db:
        try:
            from sibyl.db import SibylDatabase

            db = SibylDatabase()
        except Exception:  # noqa: BLE001 — scoreboard tap is fail-soft off the hot path
            logger.warning("options sleeves: DB unavailable — scoreboard points skipped")
    return snapshot_fn, db


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--trade-log", default=DEFAULT_TRADE_LOG)
    p.add_argument("--sleeves-dir", default=DEFAULT_SLEEVES_DIR)
    p.add_argument("--out-dir", default=DEFAULT_OUT_DIR)
    p.add_argument("--state-path", default=DEFAULT_STATE_PATH)
    p.add_argument("--as-of", default=datetime.now(UTC).date().isoformat())
    p.add_argument("--no-db", action="store_true", help="skip scoreboard persistence")
    p.add_argument("--no-mark", action="store_true", help="saved-mark fallback only (no API)")
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    snapshot_fn, db = _real_ports(args.no_db, args.no_mark)
    summary = asyncio.run(run_once(
        trade_log=Path(args.trade_log), sleeves_dir=Path(args.sleeves_dir),
        out_dir=Path(args.out_dir), state_path=args.state_path,
        as_of=args.as_of, snapshot_fn=snapshot_fn, db=db,
    ))
    logger.info("options sleeves: %s", summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
```

NOTE for implementer: verify `SibylDatabase` construction with `rg -n "class SibylDatabase" -A 12 src/sibyl/db.py` and match how `csp_executor` acquires its handle (`rg -n "persist_strategy_series_point" src/sibyl/execution/csp_executor/measurement.py -B 20`). Adapt ONLY `_real_ports`'s acquisition lines if the constructor differs — `run_once`'s injected contract must not change.

- [ ] **Step 4: Run tests** — `uv run pytest tests/unit/scripts/test_write_options_sleeve_returns.py tests/unit/trading/sleeves/ -q` — Expected: 19 passed

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl/.claude/worktrees/refactored-skipping-seal add scripts/write_options_sleeve_returns.py tests/unit/scripts/test_write_options_sleeve_returns.py
git -C /Users/dro/rice/sibyl/.claude/worktrees/refactored-skipping-seal commit -m "feat(sleeves): oneshot CLI — trade log → sleeve NAV → returns → tournament + scoreboard"
```

---

### Task 6: systemd units + golden cent-level reconciliation

**Files:**
- Create: `deploy/systemd-user/sibyl-options-sleeves.service`
- Create: `deploy/systemd-user/sibyl-options-sleeves.timer`
- Test: append `test_golden_reconciliation` to `tests/unit/trading/sleeves/test_options_sleeve.py`

- [ ] **Step 1: Golden reconciliation test (the Phase-0 exit criterion in executable form)**

```python
def test_golden_reconciliation_two_strategies_cent_exact(tmp_path):
    """Two strategies, shared account, multi-day — NAVs match hand arithmetic to the cent.

    Hand ledger (all integer cents):
      covered_call: sell 2 C@450 → cash +90_000; day2 mark C mid 5.00 → 50_000/ct
                    NAV_d2 = 1_000_000 + 90_000 + (−2×50_000) = 990_000
      csp:          sell 1 P@300 → cash +30_000; buy-to-close 1 P@fill 120 → cash −12_000
                    NAV_d2 = 1_000_000 + 18_000 + 0 (flat)     = 1_018_000
    """
    from sibyl.trading.sleeves.options_sleeve import OptionsSleeveLedger, mark_sleeve, nav_cents
    entries = [
        _entry("g1", "covered_call",
               [{"symbol": "AAPL260117C00230000", "side": "sell", "qty": 2,
                 "limit_price_cents": 440}], fill_price_cents=450, filled_quantity=2),
        _entry("g2", "csp",
               [{"symbol": "AAPL260117P00200000", "side": "sell", "qty": 1,
                 "limit_price_cents": 300}], fill_price_cents=300),
        _entry("g3", "csp",
               [{"symbol": "AAPL260117P00200000", "side": "buy", "qty": 1,
                 "limit_price_cents": 130}], fill_price_cents=120),
    ]
    states = OptionsSleeveLedger().replay(entries)

    @_dc
    class _Snap:
        bid_price: float
        ask_price: float
        last_price: float
    quotes = {"AAPL260117C00230000": _Snap(4.90, 5.10, 5.00)}
    assert asyncio.run(mark_sleeve(states["covered_call"], _snap_fn(quotes))) == 990_000
    assert states["csp"].positions == {}          # closed flat — no marks needed
    assert nav_cents(states["csp"]) == 1_018_000
```

- [ ] **Step 2: Run** — `uv run pytest tests/unit/trading/sleeves/ -q` — Expected: all pass (fix arithmetic bugs NOW if not — this test is the keystone's warrant)

- [ ] **Step 3: Write the systemd units** (pattern: existing oneshot returns writer `sibyl-ocaml-returns-writer.{service,timer}` — run `cat deploy/systemd-user/sibyl-ocaml-returns-writer.service deploy/systemd-user/sibyl-ocaml-returns-writer.timer` first and mirror its `WorkingDirectory`/`ExecStart` prefix exactly; the content below is the expected shape, adjust ONLY paths/env to match that file's conventions)

`deploy/systemd-user/sibyl-options-sleeves.service`:
```ini
[Unit]
Description=Sibyl options sleeve NAV attribution (per-strategy returns + tournament)
After=network-online.target

[Service]
Type=oneshot
WorkingDirectory=%h/sibyl
ExecStart=%h/sibyl/.venv/bin/python scripts/write_options_sleeve_returns.py
TimeoutStartSec=300

[Install]
WantedBy=default.target
```

`deploy/systemd-user/sibyl-options-sleeves.timer`:
```ini
[Unit]
Description=Daily options sleeve attribution (after futures MTM settle 21:45)

[Timer]
OnCalendar=Mon..Fri 22:15 UTC
Persistent=true
RandomizedDelaySec=120

[Install]
WantedBy=timers.target
```

- [ ] **Step 4: Validate units parse** — `systemd-analyze verify deploy/systemd-user/sibyl-options-sleeves.service 2>&1 | grep -v "Cannot resolve user" || true` — Expected: no output beyond the harmless %h-resolution note (macOS: skip; verification happens on gmk in Task 7)

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl/.claude/worktrees/refactored-skipping-seal add deploy/systemd-user/sibyl-options-sleeves.* tests/
git -C /Users/dro/rice/sibyl/.claude/worktrees/refactored-skipping-seal commit -m "feat(sleeves): daily attribution timer + golden cent-level reconciliation test"
```

---

### Task 7: Ship — full CI mirror, PR, panel review, merge, gmk deploy + live verify

- [ ] **Step 1: Full local CI mirror** — `just pre-push` — Expected: ALL green (ruff, mypy+pytest on branch diff, config validate, OpenAPI/guard drift). Fix anything red before proceeding — no `--no-verify`.

- [ ] **Step 2: Push + open PR**

```bash
git -C /Users/dro/rice/sibyl/.claude/worktrees/refactored-skipping-seal push origin HEAD
# PR body via file (backticks in body — never inline):
# Write /tmp-scratchpad path pr_body.md describing: keystone rationale, the
# multi-leg limit-price convention + its Phase-5 supersession, withhold-on-
# unmarkable honesty, sim=True discrimination, min_observations=30 refusal.
gh pr create --title "feat(sleeves): Phase 0 — per-strategy options sleeve-NAV attribution" --body-file <scratchpad>/pr_body.md --draft
```

- [ ] **Step 3: Expert-panel code review (STANDING MERGE GATE — operator directive 2026-07-04)**

Call `mcp__expert-panel__panel_review` with the full PR diff (`git -C <worktree> diff main...HEAD`). Address every CONFIRMED finding with a fix commit; re-run `just pre-push`. Only then mark the PR ready.

- [ ] **Step 4: Merge** — `just safe-merge <pr#>` (gates on green required checks).

- [ ] **Step 5: Deploy to gmk + LIVE verify** (per the gmk surgical-deploy runbook — stale-daemon gotcha does not apply to a new oneshot, but the timer must be installed and enabled):

```bash
ssh gmk 'cd ~/sibyl && git pull && ./scripts/sync_user_units.sh && systemctl --user daemon-reload && systemctl --user enable --now sibyl-options-sleeves.timer'
# First manual run + hard-state verification (verify vs LIVE state, not CI):
ssh gmk 'cd ~/sibyl && export PATH=$HOME/.local/bin:$PATH && .venv/bin/python scripts/write_options_sleeve_returns.py --no-db && ls -la data/sleeves/ && head data/sleeves/history_*.jsonl'
```

Expected: one `options_<strategy>.json` checkpoint per strategy present in `data/options_trades.jsonl` on gmk; NAV history lines with plausible integer cents; WARNING (not crash) for any unmarkable sleeve.

- [ ] **Step 6: Exit-criteria check (Phase 0 done ⇔ ALL true)**
  1. ≥2 strategies show **distinct** NAV histories from the one shared account.
  2. Golden reconciliation test green in CI.
  3. After the floor accrues (or via a backfilled fixture in a follow-up), `model_performance_series` receives `ocaml_<strategy>:sim` PSR rows — until then the refusal path logs the honest "below floor" DEBUG line.
  4. Task #2 in the session task list marked completed; Phase-1 plan authoring unblocked.

---

## Out of Scope (explicitly)

- Per-leg broker-fill truth for multi-leg orders (superseded by the Phase-5 OCaml fill simulator).
- The `@shadow` sentinel, offline gate, Bayesian work, seeding — Phases 1–4, each gets its own plan grounded in this one's landed interfaces.
- `paper_ledger_events` emission — the sleeve is a derived READ-MODEL; the write site (`options_proxy`) already logs `options_trades.jsonl`. Double-emitting would double-count.

## Self-Review Notes

- Spec coverage: Phase 0's components (ledger, marking, returns, tap, timer) and exit criteria all have tasks; the spec's "client_order_id tagging" was **superseded by ground truth** (the trade log already carries `strategy`) — recorded here and to be folded back into the spec at ADR-023 time.
- Type consistency: `SleeveState`/`mark_sleeve`/`nav_cents`/`score_sleeve`/`persist_sleeve_point` names and signatures are used identically across Tasks 1–5.
- Two bounded verify-before-adapting notes exist (RoundResult ctor, SibylDatabase ctor) — each pins the contract that must NOT change and gives the exact verification command.
