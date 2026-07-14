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

P1b hardening: the settlement sweep resolves ~188 brackets per event via this
fetcher, and a live burst probe (2026-07-14) showed that volume transiently
rate-limits (4/188 GETs came back non-200 on a cold burst, all cleared on a
throttled retry). ``_fetch_one`` now retries a bounded number of times with
exponential backoff on genuinely RETRYABLE outcomes (429 / 5xx / a network
exception), and ``fetch_kalshi_public_results`` paces the burst with a small
inter-request throttle. A market that is reachable but genuinely not
``finalized`` (active/closed) is NOT retried — that is real market state, not a
transient failure, and is still reported as ``None`` immediately. The caller's
strict ``any(None)`` skip-gate is unchanged; this module only makes ``None``
rarer for the transient case, it never relaxes the gate.

Observe-only: this module reads, it never trades.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterable

logger = logging.getLogger(__name__)

# Public market endpoint — settlement ``result`` + ``status`` are readable without
# auth (verified against finalized crypto markets). Same host as the authenticated
# client (PROD_BASE_URL) but no signing.
_PUBLIC_MARKET_URL = "https://api.elections.kalshi.com/trade-api/v2/markets/{ticker}"

_DEFAULT_TIMEOUT_S = 10.0
_DEFAULT_MAX_RETRIES = 3
_DEFAULT_THROTTLE_S = 0.05


def fetch_kalshi_public_results(
    contract_ids: Iterable[str],
    *,
    timeout_s: float = _DEFAULT_TIMEOUT_S,
    max_retries: int = _DEFAULT_MAX_RETRIES,
    throttle_s: float = _DEFAULT_THROTTLE_S,
) -> dict[str, str | None]:
    """Map each contract id to Kalshi's authoritative ``"yes"|"no"``, or ``None``.

    ``None`` = the market is not ``finalized`` / not found (404) / the response was
    unreadable / retries were exhausted on a persistent transient failure. The
    caller treats ``None`` as "do not settle" (skip, leave open) — there is no
    fallback guess. One bad contract never blanks the batch.

    ``max_retries`` / ``throttle_s`` hardens against the rate-limit burst seen
    resolving ~188 brackets per event: each GET gets bounded exponential-backoff
    retry on a RETRYABLE outcome (429 / 5xx / network exception — see
    ``_fetch_one``), and requests are paced ``throttle_s`` apart.
    """
    ids = [c for c in contract_ids if c]
    out: dict[str, str | None] = {}
    if not ids:
        return out
    try:
        import httpx

        with httpx.Client(timeout=timeout_s) as client:
            for i, cid in enumerate(ids):
                if i > 0:
                    time.sleep(throttle_s)  # pace the burst between contracts
                out[cid] = _fetch_one(client, cid, max_retries=max_retries, throttle_s=throttle_s)
    except Exception:  # noqa: BLE001 — fetcher must never raise into the settle sweep
        logger.warning("kalshi public results: client setup/error", exc_info=True)
        for cid in ids:
            out.setdefault(cid, None)
    return out


def _fetch_one(
    client: object,
    contract_id: str,
    *,
    max_retries: int = _DEFAULT_MAX_RETRIES,
    throttle_s: float = _DEFAULT_THROTTLE_S,
) -> str | None:
    """One public GET (with bounded retry) → ``"yes"|"no"|None``. Never raises.

    Retryable (transient — retried with exponential backoff ``throttle_s *
    2**attempt``, up to ``max_retries`` times before giving up as ``None``):
    HTTP 429, HTTP 5xx, or a network exception raised by ``client.get``.

    NOT retryable (a real, immediate ``None`` — no retry, because retrying
    can't change the answer): HTTP 404 / other 4xx, a 200 whose market status
    isn't ``finalized`` (active/closed-but-unsettled), or a malformed/garbage
    200 body.
    """
    url = _PUBLIC_MARKET_URL.format(ticker=contract_id)
    for attempt in range(max_retries + 1):
        try:
            resp = client.get(url)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 — network exception is retryable
            if attempt < max_retries:
                time.sleep(throttle_s * (2**attempt))
                continue
            return None

        status = getattr(resp, "status_code", None)
        if status == 429 or (isinstance(status, int) and status >= 500):
            if attempt < max_retries:
                time.sleep(throttle_s * (2**attempt))
                continue
            return None

        if status != 200:
            return None  # not retryable (404 / other 4xx) — market not found

        try:
            market = (resp.json() or {}).get("market") or {}
            # Only a FINALIZED market carries an authoritative result — an
            # active/closed but un-settled market is real state, not a
            # transient failure, and must not be retried or scored.
            if str(market.get("status") or "").lower() != "finalized":
                return None
            result = str(market.get("result") or "").lower()
            return result if result in ("yes", "no") else None
        except Exception:  # noqa: BLE001 — malformed body, not retryable
            return None
    return None  # unreachable — loop always returns
