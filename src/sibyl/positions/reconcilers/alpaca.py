"""AlpacaReconciler — pull live Alpaca positions into positions_ledger.

Wraps :class:`sibyl.exchanges.alpaca.client.AlpacaClient` and writes both
``local_*`` and ``broker_*`` columns. Once Phase 1.6 lands and the
trade emitter writes ``local_*`` directly, this reconciler shrinks to
broker-side-only.

Domain routing: the reconciler reads ``pos.domain`` (populated by
:meth:`AlpacaClient.get_positions` from Alpaca's per-position
``asset_class``: ``us_equity`` → ``equities``, ``us_option`` →
``options``, ``crypto`` → ``crypto``) so options positions held at
Alpaca surface in the ledger as ``domain="options"`` and become visible
to the dashboard's per-domain views. The raw asset_class string also
flows through ``extras["asset_class"]`` for downstream OCaml-DX
consumers (Greeks, deep hedger). If a Position lacks a domain (legacy
mocks, paper fixtures), falls back to ``"equities"`` for backward compat.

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

    def cash_balances(self) -> list[tuple[str, str, int]]:
        """Alpaca account equity (cash + positions value) for the cash row."""
        try:
            cents = asyncio.run(self._get_client().get_balance_cents())
            return [(self.account, "alpaca", int(cents))]
        except Exception:  # noqa: BLE001 — never break the reconcile job
            logger.debug("alpaca get_balance_cents failed", exc_info=True)
            return []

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
                # Apply the contract multiplier (options ×100) so an option's
                # basis isn't understated 100× vs IBKR for the same economic
                # position (audit H10). Equities/crypto are ×1.
                multiplier = int(getattr(pos, "multiplier", 1) or 1)
                basis_cents = int(pos.avg_entry_cents) * qty * multiplier

                # Domain comes from AlpacaClient.get_positions(), which maps
                # Alpaca's ``asset_class`` ("us_equity"/"us_option"/"crypto")
                # to Sibyl's domain. Legacy callers without a string domain
                # (or duck-typed test mocks) fall back to "equities" — the
                # historical hardcoded value, preserving backward compat.
                raw_domain = getattr(pos, "domain", None)
                pos_domain = (
                    raw_domain if isinstance(raw_domain, str) and raw_domain else "equities"
                )
                # asset_class flows through extras for downstream OCaml-DX
                # consumers (Greeks library, deep hedger) and the Festina
                # portfolio gates that need to distinguish equities from
                # options exposures even within the same domain.
                raw_asset_class = getattr(pos, "asset_class", None)
                asset_class = (
                    raw_asset_class if isinstance(raw_asset_class, str) and raw_asset_class else ""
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
                    extras={
                        "avg_entry_cents": int(pos.avg_entry_cents),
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
                # Mark-to-market (audit C1): Alpaca's positions API returns the
                # live per-unit mid (current_price_cents); store it × multiplier
                # so market_value = mark × qty matches the multiplier-scaled basis.
                # Fail-soft — no price → leave the row unmarked (NULL).
                if pos.current_price_cents is not None:
                    self._ledger.apply_mark(
                        account=self.account,
                        contract_id=pos.contract_id,
                        side=side_str,
                        mark_cents=int(pos.current_price_cents) * multiplier,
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
