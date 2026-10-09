"""PaperStateReconciler — read paper_*_state.json files into the ledger.

Paper accounts have no external broker; the on-disk JSON file written
by the per-domain paper trader script IS the source of truth. So the
reconciler writes BOTH local_* and broker_* columns (drift will be 0
by construction). Once Phase 1.6 lands and the paper trader scripts
write to the ledger directly, this reconciler can shrink to only
populating the broker_* side as a confirmation against the trader's
own local writes.

Files scanned: ``data/paper_<domain>_state.json``.
Domains we recognize as canonical (filename → domain):

    paper_crypto_state.json     → crypto   (broker=kalshi)
    paper_economics_state.json  → economics (broker=kalshi)
    paper_nhl_state.json        → nhl      (broker=kalshi)
    paper_mlb_state.json        → mlb      (broker=kalshi)
    paper_vrp_state.json        → vrp      (broker=paper)

Other paper_*_state.json files (copy_trader, harvester, mm_economics)
are skipped — they're either dormant or auxiliary.
paper_equities_state.json + paper_weather_fx_state.json retired 2026-06-04
(orphan zombie books — see ops_dashboard._PAPER_STATE_REGISTRY note).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.positions.ledger import VALID_SIDES, PositionsLedger
from sibyl.positions.reconcilers.base import Reconciler, ReconcilerResult

logger = logging.getLogger(__name__)


# Filename stem → (domain, broker_label). The broker_label says "what's
# behind this paper account" so dashboards can show e.g. "paper:equities
# (paper-of-alpaca)".
_DOMAIN_MAP: dict[str, tuple[str, str]] = {
    "paper_crypto_state": ("crypto", "paper"),
    "paper_economics_state": ("economics", "paper"),
    "paper_nhl_state": ("nhl", "paper"),
    "paper_mlb_state": ("mlb", "paper"),
    "paper_vrp_state": ("vrp", "paper"),
    # paper_equities_state + paper_weather_fx_state retired 2026-06-04 (orphans).
}


@dataclass
class _ParsedPosition:
    """Intermediate shape after parsing one entry from a paper state file."""

    contract_id: str
    side: str  # already uppercased + validated
    qty: int
    basis_cents: int
    extras: dict[str, Any]
    mark_cents: int | None = None  # per-unit MTM price from the paper book, if priced


def _basis_from_fills(fills_fifo: list[Any]) -> int:
    """Sum (price × qty) over a FIFO fills list. Tolerant of bad shapes."""
    total = 0
    for entry in fills_fifo:
        if not isinstance(entry, list | tuple) or len(entry) < 2:
            continue
        price, qty = entry[0], entry[1]
        if not isinstance(price, int | float) or not isinstance(qty, int | float):
            continue
        total += int(price) * int(qty)
    return total


def _normalize_side(raw: str) -> str | None:
    """Map paper-state side strings to ledger side enum. Returns None if unrecognized."""
    s = raw.strip().upper() if isinstance(raw, str) else ""
    return s if s in VALID_SIDES else None


def _parse_state_file(path: Path) -> list[_ParsedPosition]:
    """Parse one paper_*_state.json into a list of validated positions.

    Skips entries with missing/invalid quantity or unrecognized side.
    Closed positions (quantity == 0) are returned so the reconciler can
    explicitly zero out the ledger row.
    """
    raw = json.loads(path.read_text())
    positions = raw.get("positions") or {}
    if not isinstance(positions, dict):
        return []

    out: list[_ParsedPosition] = []
    for contract_id, entry in positions.items():
        if not isinstance(entry, dict):
            continue
        side = _normalize_side(entry.get("side", ""))
        if side is None:
            logger.debug("skipping %s: bad side %r", contract_id, entry.get("side"))
            continue
        qty = entry.get("quantity")
        if not isinstance(qty, int) or qty < 0:
            continue
        fills = entry.get("fills_fifo") or []
        basis = _basis_from_fills(fills)
        # Stash original fills + any extras so future debuggers can find them.
        extras: dict[str, Any] = {}
        if fills:
            extras["fills_fifo"] = fills
        for k in ("entry_time", "model_prob_at_entry"):
            if k in entry:
                extras[k] = entry[k]
        raw_mark = entry.get("mark_cents")
        mark = int(raw_mark) if isinstance(raw_mark, (int, float)) and raw_mark > 0 else None
        out.append(
            _ParsedPosition(
                contract_id=contract_id,
                side=side,
                qty=qty,
                basis_cents=basis,
                extras=extras,
                mark_cents=mark,
            )
        )
    return out


class PaperStateReconciler(Reconciler):
    """Read paper_*_state.json files and apply them to positions_ledger.

    Parameters
    ----------
    data_dir:
        Directory containing the paper state files. Defaults to
        ``data/`` relative to the repo root.
    ledger:
        Optional pre-built :class:`PositionsLedger`. Tests inject a
        mocked one here.
    """

    name = "paper-state"

    def __init__(
        self,
        *,
        data_dir: Path | str = Path("data"),
        ledger: PositionsLedger | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self._ledger = ledger or PositionsLedger()

    def reconcile(self) -> ReconcilerResult:
        result = self._start_result()

        for stem, (domain, broker) in _DOMAIN_MAP.items():
            path = self.data_dir / f"{stem}.json"
            if not path.is_file():
                logger.debug("paper-state: %s missing, skipping", path)
                continue

            try:
                # "Reconciled" is when the BOOK last wrote its state, not when this
                # job read it: a dead daemon's frozen file read "51s ago" (#2508,
                # positions-04). Stat before reading, so a file replaced in between
                # is stamped older than its content, never newer.
                broker_ts = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
                positions = _parse_state_file(path)
            except (OSError, json.JSONDecodeError) as exc:
                msg = f"failed to read {path.name}: {exc}"
                logger.warning("paper-state: %s", msg)
                result.errors.append(msg)
                continue

            account = f"paper:{domain}"
            for p in positions:
                result.rows_seen += 1
                try:
                    # Paper IS the broker — write both local and broker truth in
                    # one transaction-ish pair. The version-bump on upsert makes
                    # this safe to re-run.
                    self._ledger.upsert(
                        domain=domain,
                        account=account,
                        broker=broker,
                        contract_id=p.contract_id,
                        side=p.side,
                        local_qty=p.qty,
                        local_basis_cents=p.basis_cents,
                        source=self.name,
                        extras=p.extras,
                    )
                    updated = self._ledger.apply_broker_truth(
                        account=account,
                        contract_id=p.contract_id,
                        side=p.side,
                        broker_qty=p.qty,
                        broker_basis_cents=p.basis_cents,
                        ts=broker_ts,
                    )
                    if updated:
                        result.rows_updated += 1
                    else:
                        # apply_broker_truth saw no row — should never happen
                        # because we just upserted, but track it.
                        result.rows_inserted += 1
                    # Mark-to-market: the paper book serializes its last mark per
                    # position; carry it to the ledger so the Positions page shows
                    # market value, not just cost basis. Fail-soft — an unpriced
                    # position simply stays unmarked.
                    if p.mark_cents is not None:
                        self._ledger.apply_mark(
                            account=account,
                            contract_id=p.contract_id,
                            side=p.side,
                            mark_cents=p.mark_cents,
                            ts=broker_ts,
                        )
                except Exception as exc:  # noqa: BLE001
                    msg = f"{account}:{p.contract_id}:{p.side} failed: {exc}"
                    logger.warning("paper-state: %s", msg)
                    result.errors.append(msg)

            # Orphan-close pass: the paper state file self-prunes — a position
            # that settled/expired or rolled to the next intraday event is
            # simply ABSENT from the file (PnLTracker.save_checkpoint only
            # serializes quantity>0), never written as a quantity:0 close. Before
            # this pass the reconciler only ever upserted positions PRESENT in
            # the file, so a vanished position's ledger row froze forever at
            # local_qty>0 / broker_qty>0 / mark=NULL — exactly the 96 expired
            # KXBTC-26JUN0407 brackets that drove the stale "8.5h ago" red badge
            # and "—" value on the Positions page. Zero BOTH qtys so
            # snapshot(open_only=True) drops the row.
            #
            # Guarded by the `if not path.is_file(): continue` skip above: a
            # transiently-missing state file is a no-op, never a mass-close.
            seen = {(p.contract_id, p.side) for p in positions}
            try:
                for pos in self._ledger.snapshot(account=account, open_only=True):
                    if (pos.contract_id, pos.side) in seen:
                        continue
                    self._ledger.upsert(
                        domain=domain,
                        account=account,
                        broker=broker,
                        contract_id=pos.contract_id,
                        side=pos.side,
                        local_qty=0,
                        local_basis_cents=0,
                        source=self.name,
                    )
                    self._ledger.apply_broker_truth(
                        account=account,
                        contract_id=pos.contract_id,
                        side=pos.side,
                        broker_qty=0,
                        broker_basis_cents=0,
                        ts=broker_ts,
                    )
                    result.rows_orphaned += 1
            except Exception as exc:  # noqa: BLE001
                msg = f"{account}: orphan-close pass failed: {exc}"
                logger.warning("paper-state: %s", msg)
                result.errors.append(msg)

        result.finished_at = datetime.now(UTC)
        return result
