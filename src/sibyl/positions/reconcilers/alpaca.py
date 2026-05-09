"""AlpacaReconciler — pull live Alpaca positions into positions_ledger.

Wraps :class:`sibyl.exchanges.alpaca.client.AlpacaClient` and writes both
``local_*`` and ``broker_*`` columns. Once Phase 1.6 lands and the
trade emitter writes ``local_*`` directly, this reconciler shrinks to
broker-side-only.

Domain routing: the reconciler reads ``pos.domain`` (populated by
:meth:`AlpacaClient.get_positions` from Alpaca's per-position
``asset_class`` — ``us_equity`` → ``equities``, ``us_option`` →
``options``, ``crypto`` → ``crypto``) so options positions held at
Alpaca surface in the ledger as ``domain="options"`` and become visible
to the dashboard's per-domain views. If a Position object lacks a
domain (legacy callers, paper fixtures), falls back to ``"equities"``.

Auth: ``ALPACA_API_KEY`` + ``ALPACA_SECRET_KEY`` from the environment.
The reconciler does NOT raise on credential or network failure — errors
are accumulated in :class:`ReconcilerResult.errors` so a runner can
keep going.

Default account label: ``"live:equities-alpaca"``. Override via the
constructor if you want to point at the paper Alpaca endpoint
(``"paper:equities-alpaca"``) or run multiple accounts.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from sibyl.positions.ledger import PositionsLedger
from sibyl.positions.reconcilers.base import Reconciler, ReconcilerResult

logger = logging.getLogger(__name__)


class AlpacaReconciler(Reconciler):
    name = "alpaca"

    def __init__(
        self,
        *,
        client: Any | None = None,
        ledger: PositionsLedger | None = None,
        account: str = "live:equities-alpaca",
    ) -> None:
        # client is `Any` so tests can pass a MagicMock without dragging the
        # full AlpacaClient + httpx import path into the test surface.
        self._client = client
        self._ledger = ledger or PositionsLedger()
        self.account = account

    # ── client lazy-build ──────────────────────────────────────────────

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        # Lazy import — avoids dragging httpx / Alpaca SDK into modules that
        # don't reconcile with Alpaca. AlpacaClient takes an explicit
        # AlpacaAuth (no factory on the client itself), so build the auth
        # from env first.
        from sibyl.exchanges.alpaca.auth import AlpacaAuth
        from sibyl.exchanges.alpaca.client import AlpacaClient

        self._client = AlpacaClient(auth=AlpacaAuth.from_env())
        return self._client

    # ── reconcile ──────────────────────────────────────────────────────

    def reconcile(self) -> ReconcilerResult:
        from datetime import UTC, datetime

        result = self._start_result()
        broker_ts = result.started_at

        try:
            client = self._get_client()
        except Exception as exc:  # noqa: BLE001
            result.errors.append(f"alpaca client init failed: {exc}")
            result.finished_at = datetime.now(UTC)
            return result

        try:
            positions = asyncio.run(client.get_positions())
        except Exception as exc:  # noqa: BLE001
            result.errors.append(f"alpaca get_positions failed: {exc}")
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
                basis_cents = int(pos.avg_entry_cents) * qty
                # Domain comes from AlpacaClient.get_positions(), which maps
                # Alpaca's ``asset_class`` ("us_equity"/"us_option"/"crypto")
                # to Sibyl's domain. Legacy callers without a string domain
                # (or test mocks) fall back to "equities" — the historical
                # hardcoded value, preserving backward compatibility.
                raw_domain = getattr(pos, "domain", None)
                pos_domain = (
                    raw_domain if isinstance(raw_domain, str) and raw_domain else "equities"
                )

                self._ledger.upsert(
                    domain=pos_domain,
                    account=self.account,
                    broker="alpaca",
                    contract_id=pos.contract_id,
                    side=side_str,
                    local_qty=qty,
                    local_basis_cents=basis_cents,
                    source=self.name,
                    extras={"avg_entry_cents": int(pos.avg_entry_cents)},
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
                logger.warning("alpaca reconciler: %s", msg)
                result.errors.append(msg)

        result.finished_at = datetime.now(UTC)
        return result
