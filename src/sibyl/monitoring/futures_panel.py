"""Futures dashboard panel — ADR-003 production-layer visibility.

Builds the data payload for the new ``/portal/futures`` page. The
ADR-003 futures production layer (ES/MES/NQ/MNQ/ZN/ZB/VX via IBKR or
paper book) had zero dashboard surface pre-2026-05-25; the strategies
existed (TSMOM, equity-index beta hedge) but the operator could only
see their effects via the unified positions ledger.

This module aggregates four substrate sources into one read for the
dashboard:

1. **Active positions** — filter unified positions ledger to
   ``domain == "futures"``. Already on disk; nothing to write.

2. **TSMOM signal state** — read ``data/tsmom_state.jsonl`` if the
   TSMOM strategy has been wired to persist its per-cycle signals.
   Graceful empty when the writer isn't yet active so the dashboard
   widget shows "writer not yet wired" instead of erroring.

3. **Beta-hedge ratio** — read ``data/equity_index_beta_hedge.json``
   when the strategy persists its computed beta + target contracts.
   Same graceful-empty pattern.

4. **Roll calendar** — pure compute from
   ``FuturesContractRegistry.front_month()``. No state needed.

5. **Allocation snapshot** — read ``configs/paper_futures.toml`` for
   the configured base capital + per-family caps; compute realized
   from the positions read at #1.

The endpoint that consumes this is ``/api/portal/futures`` in
``portal_routes.py``. Module is kept separate from portal_routes
because the assembly logic + state-file reads are heavy enough that
they'd bloat the routes file past the point where the next audit can
scan it.
"""

from __future__ import annotations

import json
import logging
import time
import tomllib
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


# State-file paths (relative to project_root). Each is best-effort:
# absent files yield the "writer not yet wired" empty state, not an
# error. This matches the freshness panel's writer-empty UX.
TSMOM_STATE_FILENAME = "data/tsmom_state.jsonl"
BETA_HEDGE_STATE_FILENAME = "data/equity_index_beta_hedge.json"
PAPER_FUTURES_STATE_FILENAME = "data/paper_futures_state.json"
PAPER_FUTURES_CONFIG_FILENAME = "configs/paper_futures.toml"

# The futures paper book has no real price feed yet (ADR-003 gap, dashboard
# audit 2026-06-09 finding #52). The binary-market PaperMarketClient defaults
# every futures contract to mid=50¢ and clamps the book to 1-99¢, so CME ids
# like MESM26/VXM26 fill at the 50¢ placeholder — making avg-entry and P&L
# fictional. We flag such books as ``synthetic_pricing`` so the dashboard can
# label the price column "prices not real" instead of rendering a fake $0.50.
SYNTHETIC_PLACEHOLDER_CENTS = 50


def _is_synthetic_pricing(
    pos: dict[str, Any],
    fill_prices: list[int],
    avg_cents: float | None,
) -> bool:
    """True when a position's prices are the 50¢ paper placeholder, not a
    real futures quote (see ``SYNTHETIC_PLACEHOLDER_CENTS``).

    Either detector is sufficient:

    1. Every FIFO fill is priced at exactly 50¢ — the clamp/default mid.
    2. ``mark_cents == 50`` *and* the weighted avg entry rounds to 50¢ —
       catches a marked-but-placeholder book whose fills weren't recorded
       as a clean all-50 list.
    """
    if fill_prices and all(p == SYNTHETIC_PLACEHOLDER_CENTS for p in fill_prices):
        return True
    mark = pos.get("mark_cents")
    return (
        mark == SYNTHETIC_PLACEHOLDER_CENTS
        and avg_cents is not None
        and round(avg_cents) == SYNTHETIC_PLACEHOLDER_CENTS
    )


@dataclass
class FuturesPanelPayload:
    """The complete /api/portal/futures payload, ready to render."""

    positions: list[dict[str, Any]] = field(default_factory=list)
    tsmom: dict[str, Any] = field(default_factory=dict)
    beta_hedge: dict[str, Any] = field(default_factory=dict)
    roll_calendar: list[dict[str, Any]] = field(default_factory=list)
    allocation: dict[str, Any] = field(default_factory=dict)
    generated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "positions": self.positions,
            "tsmom": self.tsmom,
            "beta_hedge": self.beta_hedge,
            "roll_calendar": self.roll_calendar,
            "allocation": self.allocation,
            "generated_at": self.generated_at,
        }


class FuturesPanelReader:
    """Reads + aggregates futures substrate into one dashboard payload.

    Each sub-section soft-fails to an empty result with an ``error``
    key when its source is unavailable, so a single missing state
    file doesn't blank the whole page. This mirrors the pattern in
    ``api_portal_tomorrow`` (the seven-section composer).
    """

    def __init__(
        self,
        project_root: Path,
        *,
        now: datetime | None = None,
    ) -> None:
        self.project_root = Path(project_root)
        self._now = now or datetime.now(UTC)

    # ── section readers ───────────────────────────────────────────

    def read_positions(self) -> list[dict[str, Any]]:
        """Return open futures positions across all books.

        Two read paths — both surface the same shape:

        1. Paper book state file
           (``data/paper_futures_state.json``) — only populated when
           the futures paper trader is running.
        2. (Future) live IBKR ledger via unified positions reader —
           filter ``domain == 'futures'``. Not yet wired here because
           the positions module's import surface is heavier than this
           module needs; left as a TODO until a live operator session
           justifies the dependency.

        Empty list when no state file exists — paper trader hasn't
        written yet.

        Each row carries ``synthetic_pricing`` (bool): True when the book
        is filled at the 50¢ paper placeholder rather than a real futures
        quote (see ``_is_synthetic_pricing``), so the dashboard can label
        the avg-entry column "prices not real" instead of showing $0.50.
        """
        path = self.project_root / PAPER_FUTURES_STATE_FILENAME
        if not path.is_file():
            return []
        try:
            blob = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("futures positions read failed: %s", exc)
            return []
        positions_raw = blob.get("positions") or {}
        if not isinstance(positions_raw, dict):
            return []
        out: list[dict[str, Any]] = []
        for contract_id, pos in positions_raw.items():
            if not isinstance(pos, dict):
                continue
            qty = pos.get("quantity") or pos.get("local_qty") or 0
            fills = pos.get("fills_fifo") or []
            avg_cents: float | None = None
            fill_prices: list[int] = []
            if isinstance(fills, list) and fills:
                # FIFO entries are typically [price_cents, qty]; weight by qty
                tot_qty = 0
                tot_val = 0
                for entry in fills:
                    if isinstance(entry, list | tuple) and len(entry) >= 2:
                        p, q = entry[0], entry[1]
                        try:
                            ip, iq = int(p), int(q)
                        except (TypeError, ValueError):
                            continue
                        tot_qty += iq
                        tot_val += ip * iq
                        fill_prices.append(ip)
                if tot_qty > 0:
                    avg_cents = tot_val / tot_qty
            out.append(
                {
                    "contract_id": str(contract_id),
                    "side": pos.get("side") or "?",
                    "quantity": qty,
                    "avg_entry_cents": avg_cents,
                    "synthetic_pricing": _is_synthetic_pricing(pos, fill_prices, avg_cents),
                }
            )
        out.sort(key=lambda p: p["contract_id"])
        return out

    def read_tsmom(self) -> dict[str, Any]:
        """Read the latest TSMOM signal state per root.

        Source: ``data/tsmom_state.jsonl`` (JSONL — one entry per cycle).
        Falls back to a stub when the writer hasn't been wired in
        ``TSMOMStrategy.generate_cycle_signals`` yet.
        """
        path = self.project_root / TSMOM_STATE_FILENAME
        if not path.is_file():
            return {
                "status": "writer_not_wired",
                "detail": (
                    f"{TSMOM_STATE_FILENAME} not found. The TSMOM strategy "
                    "computes per-cycle signals but does not yet persist them. "
                    "Add a 2-line writer in TSMOMStrategy.generate_cycle_signals "
                    "to populate this widget."
                ),
                "by_root": {},
            }
        try:
            # JSONL — last non-empty line is the most recent cycle.
            lines = [line for line in path.read_text().splitlines() if line.strip()]
            if not lines:
                return {"status": "empty", "by_root": {}}
            latest = json.loads(lines[-1])
        except (OSError, json.JSONDecodeError) as exc:
            return {"status": "error", "detail": str(exc), "by_root": {}}
        # Expected shape: {"ts": iso, "by_root": {"ES": {...}, "MES": {...}}}
        if not isinstance(latest, dict):
            return {"status": "error", "detail": "not a dict", "by_root": {}}
        return {
            "status": "ok",
            "ts": latest.get("ts"),
            "by_root": latest.get("by_root") or {},
        }

    def read_beta_hedge(self) -> dict[str, Any]:
        """Read the equity-index beta hedge's current target.

        Source: ``data/equity_index_beta_hedge.json``. Falls back to
        the same "writer not yet wired" pattern as TSMOM.
        """
        path = self.project_root / BETA_HEDGE_STATE_FILENAME
        if not path.is_file():
            return {
                "status": "writer_not_wired",
                "detail": (
                    f"{BETA_HEDGE_STATE_FILENAME} not found. The JSON writer "
                    "already exists (EquityIndexBetaHedge._write_state_snapshot, "
                    "atomic). The widget is empty because the strategy has no "
                    "production caller — nothing invokes generate_hedge_signal / "
                    "hedge_signal_from_book on a cycle — and state_dir defaults to "
                    "None (deliberate, post-#679: a 'data' default once shipped a "
                    "fake +$500M dollar-beta to the live dashboard). Populates once "
                    "a cycle reads the canonical book, runs the analytical hedger, "
                    "and sets an explicit absolute state_dir."
                ),
            }
        try:
            blob = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            return {"status": "error", "detail": str(exc)}
        return {
            "status": "ok",
            "computed_at": blob.get("computed_at"),
            "hedge_root": blob.get("hedge_root"),
            "dollar_beta_cents": blob.get("dollar_beta_cents"),
            "target_hedge_quantity": blob.get("target_hedge_quantity"),
            "front_month": blob.get("front_month"),
        }

    def read_roll_calendar(self, roots: list[str] | None = None) -> list[dict[str, Any]]:
        """Compute the next-roll snapshot per family — pure math via
        ``FuturesContractRegistry.front_month()``.

        ``roots`` defaults to the active set from
        ``configs/paper_futures.toml`` ``[strategy.futures] enabled_roots``,
        falling back to ES/MES/NQ/MNQ when the config isn't readable.
        Returns one row per root with the front-month contract + days
        to last-trading-day.
        """
        if roots is None:
            roots = self._read_enabled_roots() or ["ES", "MES", "NQ", "MNQ"]
        try:
            from sibyl.markets.futures_registry import FuturesContractRegistry

            registry = FuturesContractRegistry()
        except Exception as exc:  # noqa: BLE001 — registry init can raise on missing config
            logger.warning("futures registry init failed: %s", exc)
            return []
        as_of = self._now.date()
        out: list[dict[str, Any]] = []
        for root in roots:
            try:
                front = registry.front_month(root, as_of)
            except Exception as exc:  # noqa: BLE001 — unknown root / no contracts
                out.append(
                    {
                        "root": root,
                        "error": str(exc),
                    }
                )
                continue
            # `FutureInstrument.last_trading_day` is typed `date | None`
            # for unusual roots that don't have a calendar-derived
            # expiry; guard so a None value doesn't crash the panel.
            ltd = front.last_trading_day
            fnd = front.first_notice_day
            out.append(
                {
                    "root": root,
                    "contract_month": front.contract_month,
                    "last_trading_day": ltd.isoformat() if ltd is not None else None,
                    "first_notice_day": fnd.isoformat() if fnd is not None else None,
                    "days_to_roll": ((ltd - as_of).days if ltd is not None else None),
                    "exchange": getattr(front.exchange, "value", str(front.exchange)),
                }
            )
        return out

    def read_allocation(self) -> dict[str, Any]:
        """Read configured futures allocation from
        ``configs/paper_futures.toml`` and compute realized %
        deployed from open positions.
        """
        cfg_path = self.project_root / PAPER_FUTURES_CONFIG_FILENAME
        if not cfg_path.is_file():
            return {"status": "config_missing", "detail": f"{cfg_path} not found"}
        try:
            cfg = tomllib.loads(cfg_path.read_text())
        except (OSError, tomllib.TOMLDecodeError) as exc:
            return {"status": "error", "detail": str(exc)}
        strategy_block = cfg.get("strategy", {}).get("futures", {})
        base_capital_cents = strategy_block.get("base_capital_cents")
        enabled_roots = strategy_block.get("enabled_roots") or []
        max_contracts_per_family = strategy_block.get("max_contracts_per_family")
        max_leverage_per_family = strategy_block.get("max_leverage_per_family")
        target_vol = strategy_block.get("target_vol_annualized")
        # Realized: count open contracts. Notional ≈ qty × point_value_cents
        # would need the price for each contract; cheap heuristic now is
        # just contract count vs the per-family cap, which is what an
        # operator actually wants on the dashboard.
        positions = self.read_positions()
        n_open_contracts = sum(int(p.get("quantity") or 0) for p in positions)
        return {
            "status": "ok",
            "base_capital_cents": base_capital_cents,
            "enabled_roots": enabled_roots,
            "max_contracts_per_family": max_contracts_per_family,
            "max_leverage_per_family": max_leverage_per_family,
            "target_vol_annualized": target_vol,
            "realized_open_contracts": n_open_contracts,
            "realized_open_positions": len(positions),
        }

    def _read_enabled_roots(self) -> list[str] | None:
        cfg_path = self.project_root / PAPER_FUTURES_CONFIG_FILENAME
        if not cfg_path.is_file():
            return None
        try:
            cfg = tomllib.loads(cfg_path.read_text())
        except (OSError, tomllib.TOMLDecodeError):
            return None
        roots = cfg.get("strategy", {}).get("futures", {}).get("enabled_roots")
        if isinstance(roots, list) and all(isinstance(r, str) for r in roots):
            return roots
        return None

    # ── composer ──────────────────────────────────────────────────

    def assemble(self) -> FuturesPanelPayload:
        """Top-level: build the full payload, swallowing per-section
        errors into ``error`` keys so the page renders even if one
        section's source is broken.
        """
        t0 = time.time()
        payload = FuturesPanelPayload(generated_at=self._now.isoformat())
        try:
            payload.positions = self.read_positions()
        except Exception as exc:  # noqa: BLE001
            logger.warning("futures positions assembly failed: %s", exc)
            payload.positions = []
        try:
            payload.tsmom = self.read_tsmom()
        except Exception as exc:  # noqa: BLE001
            payload.tsmom = {"status": "error", "detail": str(exc), "by_root": {}}
        try:
            payload.beta_hedge = self.read_beta_hedge()
        except Exception as exc:  # noqa: BLE001
            payload.beta_hedge = {"status": "error", "detail": str(exc)}
        try:
            payload.roll_calendar = self.read_roll_calendar()
        except Exception as exc:  # noqa: BLE001
            payload.roll_calendar = []
            logger.warning("futures roll calendar assembly failed: %s", exc)
        try:
            payload.allocation = self.read_allocation()
        except Exception as exc:  # noqa: BLE001
            payload.allocation = {"status": "error", "detail": str(exc)}
        logger.debug(
            "futures_panel.assemble: %d positions, %d roll rows, %.3fs",
            len(payload.positions),
            len(payload.roll_calendar),
            time.time() - t0,
        )
        return payload


def _today(now: datetime | None = None) -> date:
    """Convenience for tests."""
    return (now or datetime.now(UTC)).date()
