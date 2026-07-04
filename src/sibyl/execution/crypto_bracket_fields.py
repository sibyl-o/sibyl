"""Crypto scalar-bracket geometry + decision->settle horizon bucket.

Shared by two callers that must stamp IDENTICAL bracket geometry onto a
crypto ``alpha_event_ledger`` row:

* ``LiveTrader._record_alpha_prediction`` (the production record path).
* ``ShadowForecaster.observe`` (Phase 1, ADR-023) via the seam in
  ``directional.py``/``hybrid.py``.

A row missing ``floor_strike`` isn't dropped -- it's silently mis-scored:
the RPS scoreboard's bracket sort (``scoreboard.py::_bracket_sort_key``)
defaults a missing floor to ``-inf``, so the partition degrades to
arbitrary order instead of raising. Both callers deriving geometry from
this ONE module (instead of two independently-maintained copies) is what
keeps that guarantee honest.

Lifted verbatim out of ``live_trader.py`` (2026-07-04, Phase 1 Task 3 Step
0 -- the geometry-forwarding hard prerequisite); ``live_trader.py``
re-exports both names for backward compatibility with its existing tests
and call site.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from sibyl.domains.crypto.parser import CryptoContractParser

logger = logging.getLogger(__name__)

# Module-level, reused crypto parser (stateless regex + in-memory bracket
# cache, no I/O). Both callers run this on the trade path (once per scored
# signal / shadow observation), so we construct ONE instance here rather
# than per call.
_CRYPTO_PARSER = CryptoContractParser()


def crypto_scalar_bracket_fields(
    signal: Any,
) -> tuple[str | None, str | None, float | None, float | None]:
    """Bracket geometry + event key for a crypto scalar-bracket prediction.

    Returns ``(event_ticker, strike_type, floor_strike, cap_strike)``.

    ``signal`` is duck-typed: any object exposing ``.contract_id`` (str)
    satisfies this — a real ``Signal``, or a lightweight stand-in built at a
    seam that has a contract_id but no full Signal yet.

    The values feed ``AlphaEventLedger.record_prediction`` so the settled
    ledger row carries the ORDERED-partition geometry the RPS scoreboard
    needs (``_bracket_sort_key`` orders on ``floor_strike``;
    ``scalar_bracket_event_id`` groups the legs). Best-effort: any parse
    miss yields ``None`` so the row still lands (the completeness gate
    drops geometry-less events). Authoritative geometry comes from the live
    scan cache via ``CryptoContractParser.parse``; when only the ticker
    string is available (offline/CI) we map the tail direction onto
    ``greater``/``less`` so a tail still orders correctly.
    """
    event_ticker: str | None = None
    strike_type: str | None = None
    floor_strike: float | None = None
    cap_strike: float | None = None
    try:
        from sibyl.domains.shared.scalar_bracket import scalar_bracket_event_id

        cid = getattr(signal, "contract_id", "") or ""
        event_ticker = scalar_bracket_event_id(cid)
        meta = _CRYPTO_PARSER.parse(cid)
        if meta is not None:
            extra = meta.extra or {}
            st = extra.get("strike_type")
            if st is not None:
                strike_type = str(st)
                fl = extra.get("floor")
                cp = extra.get("cap")
                floor_strike = float(fl) if fl is not None else None
                cap_strike = float(cp) if cp is not None else None
            else:
                # String-only fallback (no live scan cache): the ticker encodes a
                # single tail threshold. Map it onto the partition's tail geometry
                # so the bracket still orders on floor_strike.
                direction = extra.get("direction")
                strike = extra.get("strike")
                if direction == "above" and strike is not None:
                    strike_type, floor_strike = "greater", float(strike)
                elif direction == "below" and strike is not None:
                    strike_type, cap_strike = "less", float(strike)
    except Exception:  # noqa: BLE001 — never block the trade path
        logger.debug("crypto scalar-bracket geometry parse failed", exc_info=True)
    return event_ticker, strike_type, floor_strike, cap_strike


def crypto_horizon_bucket(signal: Any) -> str:
    """Decision->settle horizon bucket for a crypto prediction (NOT a constant).

    ``signal`` is duck-typed: any object exposing ``.contract_id`` (str) and
    ``.created_at`` (datetime) satisfies this.

    Computes hours from the decision time (``signal.created_at``) to the
    contract expiry (parsed from the ticker) and buckets it. Crypto Kalshi
    events span intraday -> multi-day, so a single constant bucket would be
    a lie; this returns a real per-prediction bucket and only falls back to
    ``"unknown"`` when the expiry truly cannot be parsed.
    """
    try:
        meta = _CRYPTO_PARSER.parse(getattr(signal, "contract_id", "") or "")
        if meta is None:
            return "unknown"
        extra = meta.extra or {}
        y = extra.get("expiry_year")
        mo = extra.get("expiry_month")
        d = extra.get("expiry_day")
        if not (y and mo and d):
            return "unknown"
        hh = int(extra.get("expiry_hour_utc", 23))
        mm = int(extra.get("expiry_minute_utc", 59))
        expiry = datetime(int(y), int(mo), int(d), hh, mm, tzinfo=UTC)
        decided = getattr(signal, "created_at", None) or datetime.now(UTC)
        hours = (expiry - decided).total_seconds() / 3600.0
        if hours <= 1:
            return "<=1h"
        if hours <= 4:
            return "1-4h"
        if hours <= 24:
            return "4-24h"
        if hours <= 168:
            return "1-7d"
        return ">7d"
    except Exception:  # noqa: BLE001
        logger.debug("crypto horizon bucket compute failed", exc_info=True)
        return "unknown"
