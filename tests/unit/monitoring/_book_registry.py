"""Seed every registered book's files in its writer's shape (#2583).

Since #2583 a book that requires a checkpoint and has none is a named, unread row, so a
fixture that writes one book's file into an empty ``data/`` no longer models a healthy
fleet: every other required book reads as missing. A test that means "the fleet is
healthy" seeds the whole registry here and then breaks what it is about.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from sibyl.monitoring.books import BOOKS, LEDGER, OCAML


def ks_block(*, triggered: bool, domain: str = "nhl") -> dict[str, Any]:
    """The writer's own block: ``KillSwitch.snapshot_state()`` after two equity updates."""
    from sibyl.risk.kill_switch import KillSwitch, KillSwitchConfig

    ks = KillSwitch(100_000, KillSwitchConfig(max_drawdown_pct=0.15), domain=domain)
    ks.update_equity(120_000 if triggered else 101_000)
    ks.update_equity(101_000 if triggered else 100_500)
    return ks.snapshot_state()


def ledger_body() -> dict[str, Any]:
    """A priced equities value ledger (``nav_history[-1]`` carries a NAV)."""
    return {
        "nav_history": [
            {
                "date": "2026-10-15",
                "ts": "2026-10-15T20:00:00Z",
                "nav": 100000.0,
                "cash": 50000.0,
                "n_holdings": 3,
            },
            {
                "date": "2026-10-16",
                "ts": "2026-10-16T20:00:00Z",
                "nav": 100500.0,
                "cash": 50000.0,
                "n_holdings": 3,
            },
        ],
        "holdings": {},
        "realized_cents": 0,
    }


def seed_registry(root: Path, *, halted: tuple[str, ...] = ()) -> None:
    """Every registered book's state file (and a value ledger's kill-switch checkpoint),
    in its writer's shape; the books in ``halted`` latched, every other one armed.

    ``nfl`` is skipped: its config sets no checkpoint, so it has no file to write.
    """
    for book in BOOKS:
        if book.state_file is None:
            continue
        path = root / book.state_file
        path.parent.mkdir(parents=True, exist_ok=True)
        tripped = book.key in halted
        if book.parser == LEDGER:
            path.write_text(json.dumps(ledger_body()))
            if book.kill_switch_file is not None:
                ckpt = {"kill_switch": ks_block(triggered=tripped, domain="equities")}
                (root / book.kill_switch_file).write_text(json.dumps(ckpt))
        elif book.parser == OCAML:
            ks = {
                "killed": tripped,
                "peak_equity_cents": 9_781_474,
                "current_equity_cents": 9_781_474,
            }
            body = {
                "kill_switch_state": ks,
                "positions": [],
                "total_equity_cents": 9_781_474,
                "saved_at": "2026-10-17T20:00:00Z",
            }
            path.write_text(json.dumps(body))
        else:
            state: dict[str, Any] = {"initial_equity_cents": 100_000, "cash_cents": 100_000}
            # The block's day basis is per domain; only the latch matters here.
            state["kill_switch"] = ks_block(triggered=tripped)
            path.write_text(json.dumps(state))


def required_rows(*, but: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    """One clean ``read_paper_states`` row, as the allowlist reads it, for every book that
    requires a checkpoint (except ``but``): the hand-made rows a consumer test sets beside
    the row it is about, so the consumer's every-required-book-has-a-row check (#2583) is
    satisfied and only that row is judged."""
    from sibyl.monitoring.books import required_books

    return [
        {"book": b.key, "kill_switch_active": False, "kill_switch_latch": False}
        for b in required_books()
        if b.key not in but
    ]
