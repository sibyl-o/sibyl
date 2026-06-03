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


def _yes_no_mark_cents(md: Any, side_str: str) -> int | None:
    """Current per-unit mark for a held Kalshi side, from its MarketData.

    Kalshi quotes the YES leg 1-99¢; a held NO contract is worth ``100 - YES``.
    Prefer the YES mid (bid/ask); fall back to last trade. Returns None when no
    usable price exists (so the reconciler leaves the row unmarked rather than
    fabricating a value — dashboard audit C1).
    """
    bid = getattr(md, "yes_bid_cents", 0) or 0
    ask = getattr(md, "yes_ask_cents", 0) or 0
    last = getattr(md, "last_price_cents", 0) or 0
    if bid > 0 and ask > 0 and bid <= ask:
        yes_mid = (bid + ask) / 2.0
    elif last > 0:
        yes_mid = float(last)
    else:
        return None
    yes_mid = max(1.0, min(99.0, yes_mid))
    mark = yes_mid if side_str == "YES" else 100.0 - yes_mid
    return int(round(mark))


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

    def cash_balances(self) -> list[tuple[str, str, int]]:
        """Kalshi portfolio cash balance for the cash row."""
        try:
            cents = asyncio.run(self._get_client().get_balance_cents())
            return [(self.account, "kalshi", int(cents))]
        except Exception:  # noqa: BLE001 — never break the reconcile job
            logger.debug("kalshi get_balance_cents failed", exc_info=True)
            return []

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

        # Fetch positions AND their current marks in ONE event loop: KalshiClient
        # holds a persistent httpx.AsyncClient bound to its loop, so a second
        # asyncio.run() would hit a closed loop. Mark fetches are per-position and
        # individually fail-soft (a price miss leaves that row unmarked, NULL).
        async def _collect() -> tuple[list[Any], dict[tuple[str, str], int | None]]:
            poss = await client.get_positions()
            marks: dict[tuple[str, str], int | None] = {}
            for p in poss:
                s = p.side.value.upper() if hasattr(p.side, "value") else str(p.side).upper()
                try:
                    md = await client.get_market_data(p.contract_id)
                    marks[(p.contract_id, s)] = _yes_no_mark_cents(md, s)
                except Exception:  # noqa: BLE001 — a single mark miss never fails the reconcile
                    marks[(p.contract_id, s)] = None
            return poss, marks

        try:
            positions, marks = asyncio.run(_collect())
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
                # Mark-to-market (audit C1): the live YES/NO mid fetched above.
                mark = marks.get((pos.contract_id, side_str))
                if mark is not None:
                    self._ledger.apply_mark(
                        account=self.account,
                        contract_id=pos.contract_id,
                        side=side_str,
                        mark_cents=mark,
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
