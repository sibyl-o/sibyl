#!/usr/bin/env python3
"""Capture REAL Alpaca response bodies as test fixtures (P2a).

The repo has ~30k tests and, until this script, zero captured vendor
responses: every test asserted against a body somebody REMEMBERED. Two live
incidents came through that gap (the two-ID bug: 19 green tests, first real
call red; the 404 exception type: guessed wrong twice in one afternoon).
`tests/shared_test_vectors/` already proves the technique for OCaml<->Python
parity — this points it at the vendor.

READ-ONLY by construction: every request here is a GET. The mutating shapes
(submit ack, 422 reject, HTTP 207 bulk-cancel) are deliberately NOT captured
by this script — they require placing/cancelling orders, and captures of those
come from the order path's own artifacts, not from a fixture script poking a
live account.

Uses raw httpx (not AlpacaClient) so the fixture records what the WIRE said —
status code and body before any client-side wrapping. That is the point: the
client's translation layer is what P2b tests AGAINST these fixtures.

Usage (gmk, where the paper credentials live):
    set -a; source /etc/sibyl/env; set +a
    .venv/bin/python scripts/capture_alpaca_fixtures.py [--out tests/fixtures/alpaca]

Scrubbing: account_number and account id are replaced with sentinels. Order
UUIDs and OCC symbols stay — they are paper-account artifacts with no
authority, and rewriting them would desynchronize cross-references between
fixtures (an order's id appears in both its submit ack and its nested fetch).
"""

from __future__ import annotations

import argparse
import json
import os
from datetime import UTC, datetime
from pathlib import Path

import httpx

PAPER_BASE = "https://paper-api.alpaca.markets"

SCRUB_KEYS = {"account_number": "SCRUBBED-ACCT-NUM", "account_id": "SCRUBBED-ACCT-ID"}


def _scrub(obj):
    if isinstance(obj, dict):
        return {
            k: (SCRUB_KEYS[k] if k in SCRUB_KEYS else _scrub(v))
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_scrub(x) for x in obj]
    return obj


def _capture(
    client: httpx.Client,
    out_dir: Path,
    name: str,
    method: str,
    path: str,
    *,
    params: dict | None = None,
    note: str,
) -> None:
    resp = client.request(method, path, params=params)
    body = resp.json() if resp.content else None
    fixture = {
        "description": (
            f"CAPTURED Alpaca paper-API response — {note}. Recorded by "
            "scripts/capture_alpaca_fixtures.py; recapture with that script "
            "rather than hand-editing (a hand-edited fixture is a remembered "
            "body wearing a captured one's provenance)."
        ),
        "captured_at": datetime.now(UTC).isoformat(),
        "endpoint": path,
        "method": method,
        "params": params or {},
        "status_code": resp.status_code,
        "scrubbed": sorted(SCRUB_KEYS),
        "body": _scrub(body),
    }
    out = out_dir / f"{name}.json"
    out.write_text(json.dumps(fixture, indent=2, sort_keys=False) + "\n")
    print(f"captured {name}: HTTP {resp.status_code} -> {out}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    p.add_argument("--out", type=Path, default=Path("tests/fixtures/alpaca"))
    args = p.parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)

    headers = {
        "APCA-API-KEY-ID": os.environ["ALPACA_API_KEY"],
        "APCA-API-SECRET-KEY": os.environ["ALPACA_API_SECRET"],
    }
    with httpx.Client(base_url=PAPER_BASE, headers=headers, timeout=30.0) as client:
        _capture(
            client,
            args.out,
            "order_mleg_filled_nested",
            "GET",
            "/v2/orders:by_client_order_id",
            params={"client_order_id": "spy_put_credit_spread-2026-08-19", "nested": "true"},
            note=(
                "a FILLED multi-leg (mleg) put credit spread fetched nested — "
                "the richest order shape the campaign consumes: order_class, "
                "negative limit_price as net credit, per-leg filled_avg_price "
                "(which exist ONLY on this nested fetch, never the submit ack)"
            ),
        )
        _capture(
            client,
            args.out,
            "order_lookup_404",
            "GET",
            "/v2/orders:by_client_order_id",
            params={"client_order_id": "fixture-capture-no-such-order"},
            note=(
                "the broker ANSWERING 'no such order' — the body behind "
                "ContractNotFoundError, and the shape the tri-state recovery "
                "treats as a confirmed absence (vs unreachable)"
            ),
        )
        _capture(
            client,
            args.out,
            "positions",
            "GET",
            "/v2/positions",
            note=(
                "the live positions list on a SHARED paper account — includes "
                "SHORT option positions (magnitude + side, never signed qty: "
                "the R1 sign convention both reconciler defects came from)"
            ),
        )
        _capture(
            client,
            args.out,
            "account",
            "GET",
            "/v2/account",
            note="the account shape (equity/cash/buying_power as STRINGS)",
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
