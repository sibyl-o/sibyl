"""IbkrReconciler — pull live IBKR positions into positions_ledger.

Wraps :class:`sibyl.exchanges.ibkr.client.IBKRClient` and writes both
``local_*`` and ``broker_*`` columns. IBKR is multi-product unlike Alpaca:
a single account holds equities (SMART), CME futures, ForecastEx
prediction-market contracts, and (with G7's multiplier=100 fix in place)
US-listed options. Each lands in a different domain.

Domain routing comes from :func:`parse_position_data` (G2) which sets
``Position.domain`` from the IBKR sec_type+exchange pair:

* STK → equities
* OPT on FORECASTX → economics
* OPT elsewhere → equities (us_option asset class)
* FUT → crypto (current scope: micro BTC/ETH)

The reconciler reads ``pos.domain`` directly so all four product types
flow through the same path. ``asset_class`` is stashed in ``extras``
until Stream 8 promotes it to a column on ``positions_ledger``.

Connection: socket to IB Gateway (localhost:4001 live, 4002 paper). No
credentials in env — Gateway handles auth after manual login. The
reconciler does NOT raise on connection or network failure — errors are
accumulated in :class:`ReconcilerResult.errors` so a runner can keep
going.

Default account label: ``"live:ibkr"``. Override via the constructor for
a paper-Gateway endpoint (``"paper:ibkr"``).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from sibyl.positions.ledger import PositionsLedger
from sibyl.positions.reconcilers.base import Reconciler, ReconcilerResult

logger = logging.getLogger(__name__)


class IbkrReconciler(Reconciler):
    name = "ibkr"

    def __init__(
        self,
        *,
        client: Any | None = None,
        ledger: PositionsLedger | None = None,
        account: str = "live:ibkr",
    ) -> None:
        # client is `Any` so tests can pass a MagicMock without dragging
        # the full IBKRClient + ib_async import path into the test surface.
        self._client = client
        self._ledger = ledger or PositionsLedger()
        self.account = account

    # ── client lazy-build ──────────────────────────────────────────────

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        # Lazy import — avoids dragging ib_async into modules that don't
        # reconcile with IBKR. IBKRAuth is required by IBKRClient.__init__
        # even though the Gateway itself handles login: the auth dataclass
        # carries host/port/client_id from env vars (IBKR_HOST, IBKR_PORT,
        # IBKR_CLIENT_ID, IBKR_PAPER), which the socket connection uses.
        from sibyl.exchanges.ibkr.auth import IBKRAuth
        from sibyl.exchanges.ibkr.client import IBKRClient

        self._client = IBKRClient(auth=IBKRAuth.from_env())
        return self._client

    # ── reconcile ──────────────────────────────────────────────────────

    def reconcile(self) -> ReconcilerResult:
        from datetime import UTC, datetime

        result = self._start_result()
        broker_ts = result.started_at

        try:
            client = self._get_client()
        except Exception as exc:  # noqa: BLE001
            result.errors.append(f"ibkr client init failed: {exc}")
            result.finished_at = datetime.now(UTC)
            return result

        try:
            positions = asyncio.run(client.get_positions())
        except Exception as exc:  # noqa: BLE001
            result.errors.append(f"ibkr get_positions failed: {exc}")
            result.finished_at = datetime.now(UTC)
            return result

        for pos in positions:
            result.rows_seen += 1
            try:
                # Side enum is StrEnum with lowercase values; ledger wants upper.
                side_str = (
                    pos.side.value.upper() if hasattr(pos.side, "value") else str(pos.side).upper()
                )
                qty = int(pos.quantity)
                # G7: parse_position_data resolves multiplier from sec_type
                # (OPT=100, FUT=family multiplier, STK/ForecastEx=1) so a
                # qty * avg_entry alone is wrong for options/futures —
                # scale by multiplier to get the true cash basis in cents.
                multiplier = int(getattr(pos, "multiplier", 1) or 1)
                basis_cents = int(pos.avg_entry_cents) * qty * multiplier

                # G2: domain comes from parse_position_data via the IBKR
                # sec_type+exchange routing. Fall back to "equities" for
                # the unlikely case of an untagged position so we never
                # write an empty domain (the ledger has no NOT NULL guard
                # but downstream rollups assume a value).
                domain = pos.domain or "equities"

                # asset_class is set by parse_position_data on the Position
                # dataclass when PR #18 (Stream 2) is merged. Until then
                # the field is silently dropped; either way we stash it in
                # extras so the reconciler is idempotent across both
                # orderings of the two PRs landing.
                asset_class = getattr(pos, "asset_class", "") or ""

                self._ledger.upsert(
                    domain=domain,
                    account=self.account,
                    broker="ibkr",
                    contract_id=pos.contract_id,
                    side=side_str,
                    local_qty=qty,
                    local_basis_cents=basis_cents,
                    source=self.name,
                    extras={
                        "avg_entry_cents": int(pos.avg_entry_cents),
                        "multiplier": multiplier,
                        "asset_class": asset_class,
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
                if updated:
                    result.rows_updated += 1
                else:
                    result.rows_inserted += 1
            except Exception as exc:  # noqa: BLE001
                msg = f"{self.account}:{pos.contract_id} failed: {exc}"
                logger.warning("ibkr reconciler: %s", msg)
                result.errors.append(msg)

        result.finished_at = datetime.now(UTC)
        return result
