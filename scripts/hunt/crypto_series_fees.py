#!/usr/bin/env python3
"""Read the venue's fee terms for the crypto series at card build (tau 2026-10-29).

Usage::

    scripts/hunt/crypto_series_fees.py --out series_fees.json

ONE public, read-only GET per series (``GET /series/{ticker}``, no auth, no order; the
series in ``hunt_packets.CRYPTO_FEE_TERMS``), one second apart. Writes ``{"retrieved_at":
<UTC>, "series": {ticker: {"fee_type", "fee_multiplier", "last_updated_ts"}}}``, which the
crypto card build hands to ``hunt_packets.terms_card("crypto", ..., fee_series=...)``: a
series whose object differs from the card's fee terms refuses the card (TERMS_FEE_DRIFT),
and one not read refuses it too (TERMS_FEE_UNREAD). Any non-200 (a 429 included) stops at
once with nothing written: never retried in a loop, never a partial file.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.exchanges.kalshi.client import PROD_BASE_URL
from sibyl.research.hunt_packets import CRYPTO_FEE_TERMS

PACE_S = 1.0
TIMEOUT_S = 30
#: The series object's fee fields this keeps (the rest is not the card's business).
KEEP = ("fee_type", "fee_multiplier", "last_updated_ts")

Get = Callable[[str], Mapping[str, Any]]


class FetchRefused(RuntimeError):
    """The venue did not answer 200 (or answered something that is not a series object)."""


def _get(url: str) -> Mapping[str, Any]:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:  # noqa: S310 — fixed https base
            body: Mapping[str, Any] = json.load(r)
    except urllib.error.HTTPError as exc:
        raise FetchRefused(f"{url}: HTTP {exc.code}") from None
    return body


def fetch(get: Get = _get, *, sleep: Callable[[float], None] = time.sleep,
          base: str = PROD_BASE_URL) -> dict[str, Any]:  # fmt: skip
    """The series objects' fee fields, one GET per series."""
    out: dict[str, dict[str, Any]] = {}
    for i, ticker in enumerate(sorted(CRYPTO_FEE_TERMS)):
        if i:
            sleep(PACE_S)
        body = get(f"{base}/series/{ticker}")
        obj = body.get("series") if isinstance(body, Mapping) else None
        if not isinstance(obj, Mapping) or obj.get("ticker") != ticker:
            raise FetchRefused(f"{ticker}: not a series object for {ticker}")
        out[ticker] = {k: obj.get(k) for k in KEEP}
    return {"retrieved_at": datetime.now(UTC).isoformat(), "series": out}


def main(argv: list[str] | None = None, *, get: Get = _get) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args(argv)
    if args.out.exists():
        print(f"REFUSED {args.out} exists", file=sys.stderr)
        return 2
    try:
        got = fetch(get)
    except FetchRefused as exc:
        print(f"REFUSED {exc}", file=sys.stderr)
        return 1
    args.out.write_text(json.dumps(got, indent=1, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
