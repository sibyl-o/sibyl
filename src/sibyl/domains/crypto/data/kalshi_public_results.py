"""Read-only PUBLIC Kalshi settlement-result fetcher (ADR-021 #44 crypto-void).

The authoritative per-contract ``result`` for a settled Kalshi market is exposed on
the **public** market endpoint with NO authentication. The crypto MEASUREMENT
settlement sweep (``LiveTrader._settle_crypto_brackets``) uses this — deliberately
NOT the authenticated ``KalshiClient`` — because the paper unit has no Kalshi
credentials, which is the root cause of the crypto 0-settled void: the position
settler's ``KalshiAuth.from_env()`` path returns nothing, so ``between`` brackets
never resolve.

This is the panel-mandated resolution source (a unanimous 6-provider review of the
#44 design REJECTED spot-at-expiry: a price-vs-bracket guess flips two adjacent
brackets at a boundary and poisons the RPS, and mixing sources stratifies the
bootstrap CIs). Kalshi already resolves each bracket of the partition; we read that
verdict directly. ``None`` (not finalized / not found / unreachable) means the
caller SKIPS — it never guesses an outcome.

Observe-only: this module reads, it never trades.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable

logger = logging.getLogger(__name__)

# Public market endpoint — settlement ``result`` + ``status`` are readable without
# auth (verified against finalized crypto markets). Same host as the authenticated
# client (PROD_BASE_URL) but no signing.
_PUBLIC_MARKET_URL = "https://api.elections.kalshi.com/trade-api/v2/markets/{ticker}"

_DEFAULT_TIMEOUT_S = 10.0


def fetch_kalshi_public_results(
    contract_ids: Iterable[str], *, timeout_s: float = _DEFAULT_TIMEOUT_S
) -> dict[str, str | None]:
    """Map each contract id to Kalshi's authoritative ``"yes"|"no"``, or ``None``.

    ``None`` = the market is not ``finalized`` / not found (404) / the response was
    unreadable / the network failed. The caller treats ``None`` as "do not settle"
    (skip, leave open) — there is no fallback guess. One bad contract never blanks
    the batch.
    """
    ids = [c for c in contract_ids if c]
    out: dict[str, str | None] = {}
    if not ids:
        return out
    try:
        import httpx

        with httpx.Client(timeout=timeout_s) as client:
            for cid in ids:
                out[cid] = _fetch_one(client, cid)
    except Exception:  # noqa: BLE001 — fetcher must never raise into the settle sweep
        logger.warning("kalshi public results: client setup/error", exc_info=True)
        for cid in ids:
            out.setdefault(cid, None)
    return out


def _fetch_one(client: object, contract_id: str) -> str | None:
    """One public GET → ``"yes"|"no"|None``. Finalized-only; never raises."""
    try:
        resp = client.get(_PUBLIC_MARKET_URL.format(ticker=contract_id))  # type: ignore[attr-defined]
        if resp.status_code != 200:
            return None
        market = (resp.json() or {}).get("market") or {}
        # Only a FINALIZED market carries an authoritative result — an active/closed
        # but un-settled market must not be scored.
        if str(market.get("status") or "").lower() != "finalized":
            return None
        result = str(market.get("result") or "").lower()
        return result if result in ("yes", "no") else None
    except Exception:  # noqa: BLE001 — one bad contract never blanks the batch
        return None
