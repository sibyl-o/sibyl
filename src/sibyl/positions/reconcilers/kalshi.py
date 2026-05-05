"""KalshiReconciler — pull live prediction-market positions into the ledger.

Wraps :class:`sibyl.exchanges.kalshi.client.KalshiClient.get_positions` and
writes both ``local_*`` and ``broker_*`` columns. Kalshi spans multiple
Sibyl domains (sports, economics, crypto, weather), so the reconciler
classifies each position by ticker prefix before writing.

Auth: ``KALSHI_KEY_ID`` + ``KALSHI_PRIVATE_KEY`` from the environment.
Errors are accumulated in :class:`ReconcilerResult.errors`; the
reconciler does not raise.

Domain classification is best-effort. The existing
``sibyl.exchanges.kalshi.schemas._infer_domain`` handles sports prefixes
(NFL/NBA/MLB/NHL); this module adds the KX-prefixed economics + crypto +
weather tickers Sibyl actively trades. Unknown tickers fall through to
``"other"`` — the runner can surface them so the classifier can be
extended.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from sibyl.positions.ledger import PositionsLedger
from sibyl.positions.reconcilers.base import Reconciler, ReconcilerResult

logger = logging.getLogger(__name__)


# Ticker-prefix → domain. Checked before the existing sports inference
# in kalshi/schemas.py. Order matters: longer prefixes first so KXBTCRY
# doesn't accidentally match KXB.
_PREFIX_TO_DOMAIN: list[tuple[str, str]] = [
    # Economics
    ("KXCPI", "economics"),
    ("KXPAYROLLS", "economics"),
    ("KXFEDDECISION", "economics"),
    ("KXJOBLESSCLAIMS", "economics"),
    ("KXUNRATE", "economics"),
    ("KXGDP", "economics"),
    ("KXPCEINDEX", "economics"),
    ("KXRETAILSALES", "economics"),
    # Crypto
    ("KXBTC", "crypto"),
    ("KXETH", "crypto"),
    ("KXBITCOIN", "crypto"),
    ("KXETHEREUM", "crypto"),
    # Weather
    ("KXHIGHTEMP", "weather"),
    ("KXLOWTEMP", "weather"),
    ("KXRAIN", "weather"),
]


def _classify_kalshi_ticker(ticker: str) -> str:
    """Map a Kalshi ticker to a Sibyl domain. Returns ``"other"`` if unknown."""
    upper = ticker.upper()
    for prefix, domain in _PREFIX_TO_DOMAIN:
        if upper.startswith(prefix):
            return domain
    # Fall back to the existing sports-aware classifier.
    from sibyl.exchanges.kalshi.schemas import _infer_domain

    inferred = _infer_domain(ticker)
    return inferred or "other"


class KalshiReconciler(Reconciler):
    name = "kalshi"

    def __init__(
        self,
        *,
        client: Any | None = None,
        ledger: PositionsLedger | None = None,
        account: str = "live:kalshi",
    ) -> None:
        self._client = client
        self._ledger = ledger or PositionsLedger()
        self.account = account

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        from sibyl.exchanges.kalshi.auth import KalshiAuth
        from sibyl.exchanges.kalshi.client import KalshiClient

        self._client = KalshiClient(auth=KalshiAuth.from_env())
        return self._client

    def reconcile(self) -> ReconcilerResult:
        from datetime import UTC, datetime

        result = self._start_result()
        broker_ts = result.started_at

        try:
            client = self._get_client()
        except Exception as exc:  # noqa: BLE001
            result.errors.append(f"kalshi client init failed: {exc}")
            result.finished_at = datetime.now(UTC)
            return result

        try:
            positions = asyncio.run(client.get_positions())
        except Exception as exc:  # noqa: BLE001
            result.errors.append(f"kalshi get_positions failed: {exc}")
            result.finished_at = datetime.now(UTC)
            return result

        for pos in positions:
            result.rows_seen += 1
            try:
                domain = _classify_kalshi_ticker(pos.contract_id)
                side_str = (
                    pos.side.value.upper() if hasattr(pos.side, "value") else str(pos.side).upper()
                )
                qty = int(pos.quantity)
                basis_cents = int(pos.avg_entry_cents) * qty

                self._ledger.upsert(
                    domain=domain,
                    account=self.account,
                    broker="kalshi",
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
                logger.warning("kalshi reconciler: %s", msg)
                result.errors.append(msg)

        result.finished_at = datetime.now(UTC)
        return result
