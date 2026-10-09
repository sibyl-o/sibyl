"""PublicReconciler — pull live Public.com positions into positions_ledger.

Closes dashboard audit C2: Public.com — the brokerage CLAUDE.md calls
"primary" — had no reconciler, so its live positions could never enter the
unified ledger and were invisible on every dashboard surface (latent until
capital lands at Public, an active blind-spot the instant it does).

Mirrors :class:`AlpacaReconciler`: wraps
:class:`sibyl.exchanges.public.client.PublicClient`, writes both ``local_*`` and
``broker_*`` columns, applies the contract multiplier to basis (options ×100),
and marks from the position's ``current_price_cents`` when present (fail-soft —
no price leaves the row unmarked). Domain comes from ``pos.domain`` (set by
``PublicClient.get_positions`` from the SDK asset type).

Auth: ``PUBLIC_API_SECRET`` + ``PUBLIC_ACCOUNT_ID`` from the environment. Does
NOT raise on credential/network failure — errors accumulate in
:class:`ReconcilerResult.errors`.

Default account label: :data:`DEFAULT_ACCOUNT` (``"live:public"``).

``--dry-run`` (``absent_policy.write=False``) writes nothing to the ledger: the
reported positions are counted, never refreshed (#2508).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from sibyl.markets.base import PositionsSnapshot
from sibyl.positions.ledger import PositionsLedger
from sibyl.positions.reconcilers.base import (
    ABSENT_REASON,
    Reconciler,
    ReconcilerResult,
    require_snapshot,
)

logger = logging.getLogger(__name__)

#: The account label a ``PublicReconciler`` writes under unless told otherwise.
DEFAULT_ACCOUNT = "live:public"


class PublicReconciler(Reconciler):
    name = "public"
    dry_run_read_only = True

    def __init__(
        self,
        *,
        client: Any | None = None,
        ledger: PositionsLedger | None = None,
        account: str = DEFAULT_ACCOUNT,
    ) -> None:
        # client is `Any` so tests can pass a MagicMock without dragging the
        # Public SDK import path into the test surface.
        self._client = client
        self._ledger = ledger or PositionsLedger()
        self.account = account

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        # Lazy import — keeps the Public SDK out of modules that don't reconcile
        # with Public.
        from sibyl.exchanges.public.auth import PublicAuth
        from sibyl.exchanges.public.client import PublicClient

        self._client = PublicClient(auth=PublicAuth.from_env())
        return self._client

    def fetch_snapshot(self) -> PositionsSnapshot:
        """ONE broker read: every position Public reports. Raises on failure.

        What it returns is the whole account: ``get_portfolio`` is a single
        unpaginated snapshot. A sub-share holding is not a position (int
        quantity) and comes back in ``dropped``, never silently omitted. A
        portfolio whose ``positions`` field is missing comes back as an empty
        snapshot, the one :class:`~sibyl.positions.reconcilers.base.AbsentPolicy`
        guards.
        """
        return require_snapshot(asyncio.run(self._get_client().get_positions_snapshot()))

    def reconcile(self) -> ReconcilerResult:
        from datetime import UTC, datetime

        result = self._start_result()
        broker_ts = result.started_at

        try:
            self._get_client()
        except Exception as exc:  # noqa: BLE001
            result.errors.append(f"public client init failed: {exc}")
            result.finished_at = datetime.now(UTC)
            return result

        before = self._open_rows_before_fetch(self._ledger, result, account=self.account)
        try:
            snapshot = self.fetch_snapshot()
        except Exception as exc:  # noqa: BLE001
            result.errors.append(f"public get_positions failed: {exc}")
            result.finished_at = datetime.now(UTC)
            return result

        seen = self._seen_with_dropped(snapshot, result, account=self.account)
        open_keys = {(p.contract_id, p.side) for p in before or ()}
        for pos in snapshot.positions:
            result.rows_seen += 1
            try:
                side_str = (
                    pos.side.value.upper() if hasattr(pos.side, "value") else str(pos.side).upper()
                )
                seen.add((pos.contract_id, side_str))
                if not self.absent_policy.write:
                    # --dry-run writes nothing to the ledger (#2508 round 2): count
                    # what a real run would refresh, and refresh nothing.
                    if (pos.contract_id, side_str) in open_keys:
                        result.rows_would_update += 1
                    else:
                        result.rows_would_insert += 1
                    continue
                qty = int(pos.quantity)
                # Contract multiplier (options ×100); equities/crypto ×1.
                multiplier = int(getattr(pos, "multiplier", 1) or 1)
                basis_cents = int(pos.avg_entry_cents) * qty * multiplier

                raw_domain = getattr(pos, "domain", None)
                pos_domain = (
                    raw_domain if isinstance(raw_domain, str) and raw_domain else "equities"
                )
                raw_asset_class = getattr(pos, "asset_class", None)
                asset_class = (
                    raw_asset_class if isinstance(raw_asset_class, str) and raw_asset_class else ""
                )

                self._ledger.upsert(
                    domain=pos_domain,
                    account=self.account,
                    broker="public",
                    contract_id=pos.contract_id,
                    side=side_str,
                    local_qty=qty,
                    local_basis_cents=basis_cents,
                    source=self.name,
                    extras={
                        "avg_entry_cents": int(pos.avg_entry_cents),
                        "asset_class": asset_class,
                        # reported again: clear a stamp an earlier run left (#2508)
                        ABSENT_REASON: None,
                    },
                )
                updated = self._ledger.apply_broker_truth(
                    account=self.account,
                    contract_id=pos.contract_id,
                    side=side_str,
                    broker_qty=qty,
                    broker_basis_cents=basis_cents,
                    ts=broker_ts,
                )
                # Mark-to-market (audit C1): use the per-unit mark × multiplier
                # when the position carries one; fail-soft otherwise (NULL).
                mark = getattr(pos, "current_price_cents", None)
                if mark is not None:
                    self._ledger.apply_mark(
                        account=self.account,
                        contract_id=pos.contract_id,
                        side=side_str,
                        mark_cents=int(mark) * multiplier,
                        ts=broker_ts,
                    )
                if updated:
                    result.rows_updated += 1
                else:
                    result.rows_inserted += 1
            except Exception as exc:  # noqa: BLE001
                msg = f"{self.account}:{pos.contract_id} failed: {exc}"
                logger.warning("public reconciler: %s", msg)
                result.errors.append(msg)

        self._reconcile_absent(
            self._ledger, result, account=self.account, seen=seen, ts=broker_ts, before=before
        )
        result.finished_at = datetime.now(UTC)
        return result
