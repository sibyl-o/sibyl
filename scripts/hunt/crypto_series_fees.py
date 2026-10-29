#!/usr/bin/env python3
"""Read the venue's fee terms for the crypto series at card build (tau 2026-10-29).

Usage::

    scripts/hunt/crypto_series_fees.py --out series_fees.json

Public, read-only GETs (no auth, no order), one second apart, for each series in
``hunt_packets.CRYPTO_FEE_TERMS``: ``GET /series/{ticker}`` and ``GET
/series/fee_changes?series_ticker={ticker}&show_historical=true``. Writes ``{"retrieved_at":
<UTC, Z>, "series": {ticker: {"fee_type", "fee_multiplier", "last_updated_ts"}},
"fee_changes": {ticker: [<the venue's entries>]}}``: the WHOLE file is what the crypto card
build hands to ``hunt_packets.terms_card("crypto", ..., fee=...)``, which refuses a read
more than a day from the card's ``as_of`` (TERMS_FEE_STALE), a fee term or a scheduled fee
change it has not seen (TERMS_FEE_DRIFT), and anything not read (TERMS_FEE_UNREAD).

Fail closed: a non-200 (a 429 included), a redirect, a final URL that is not the one asked,
a connection or timeout error, or a body that is not the expected JSON stops at once with
nothing written; never retried in a loop. The file is written to an exclusive temp file
beside ``--out`` and linked into place only when ``--out`` does not exist (never a partial
file, never an overwrite).
"""

from __future__ import annotations

import argparse
import json
import os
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

Get = Callable[[str], Any]


class FetchRefused(RuntimeError):
    """The venue's answer cannot be used (see the module docstring)."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]  # noqa: ANN001
        raise FetchRefused(f"{req.full_url}: redirected ({code}) to {newurl}")


_OPENER = urllib.request.build_opener(_NoRedirect)


def _get(url: str) -> Any:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with _OPENER.open(req, timeout=TIMEOUT_S) as r:
            if r.geturl() != url:
                raise FetchRefused(f"{url}: answered from {r.geturl()}")
            return json.load(r)
    except FetchRefused:
        raise
    except urllib.error.HTTPError as exc:
        raise FetchRefused(f"{url}: HTTP {exc.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise FetchRefused(f"{url}: {type(exc).__name__}: {exc}") from None
    except ValueError as exc:  # json.JSONDecodeError, a bad encoding
        raise FetchRefused(f"{url}: not JSON: {exc}") from None


def fetch(get: Get = _get, *, sleep: Callable[[float], None] = time.sleep,
          base: str = PROD_BASE_URL) -> dict[str, Any]:  # fmt: skip
    """Every series' fee fields and its whole fee-change history."""
    series: dict[str, dict[str, Any]] = {}
    changes: dict[str, list[Any]] = {}
    first = True
    for ticker in sorted(CRYPTO_FEE_TERMS):
        for kind in ("series", "fee_changes"):
            if not first:
                sleep(PACE_S)
            first = False
            if kind == "series":
                body = get(f"{base}/series/{ticker}")
                obj = body.get("series") if isinstance(body, Mapping) else None
                if not isinstance(obj, Mapping) or obj.get("ticker") != ticker:
                    raise FetchRefused(f"{ticker}: not a series object for {ticker}")
                series[ticker] = {k: obj.get(k) for k in KEEP}
            else:
                url = f"{base}/series/fee_changes?series_ticker={ticker}&show_historical=true"
                body = get(url)
                arr = body.get("series_fee_change_arr") if isinstance(body, Mapping) else None
                if not isinstance(arr, list) or not all(
                    isinstance(c, Mapping) and c.get("series_ticker") == ticker for c in arr
                ):
                    raise FetchRefused(f"{ticker}: not a fee-change list for {ticker}")
                changes[ticker] = list(arr)
    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return {"retrieved_at": stamp, "series": series, "fee_changes": changes}


def write_new(out: Path, data: Mapping[str, Any]) -> None:
    """``data`` at ``out``, atomically: an exclusive temp file beside it, hard-linked into
    place only when ``out`` does not exist (FileExistsError otherwise); the temp file is
    always removed."""
    tmp = out.with_name(f".{out.name}.{os.getpid()}.partial")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(data, indent=1, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        # link, not replace: it fails (FileExistsError) if ``out`` exists, atomically, so a
        # file that appeared after main's check is never overwritten
        os.link(tmp, out)
    finally:
        tmp.unlink(missing_ok=True)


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
    try:
        write_new(args.out, got)
    except FileExistsError:
        print(f"REFUSED {args.out} exists", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
