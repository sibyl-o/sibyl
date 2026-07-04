"""src/sibyl/trading/basis/coinbase_series.py — Coinbase CFTC perp-style funding series.

MEASUREMENT-ONLY — no execution path exists.
Polls the public keyless endpoint:
  GET https://api.coinbase.com/api/v3/brokerage/market/products?product_type=FUTURE

Keeps only CFTC-regulated perpetual-style CDE contracts:
  product_id starts with "BIP-" (nano BTC) or "EIP-" (nano ETH) AND ends with "-CDE".

Rows are written append-only to ``data/coinbase_funding/YYYY-MM-DD.jsonl`` (UTC date).
Gaps stay gaps — no interpolation anywhere.  The raw product JSON blob is preserved
verbatim (``raw_json``) for survivorship analysis.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

_COINBASE_PRODUCTS_URL = (
    "https://api.coinbase.com/api/v3/brokerage/market/products?product_type=FUTURE"
)
_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)
_TIMEOUT_S = 15.0


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FundingRow:
    """One observation of a Coinbase CFTC perp-style contract.

    Parameters
    ----------
    ts:
        UTC-aware observation timestamp (the poll time, not a market timestamp).
    product_id:
        Coinbase product identifier (e.g. ``"BIP-20DEC30-CDE"``).
    price:
        Last traded price as float, or ``None`` if the field is absent or empty.
    volume_24h:
        24-hour volume as float, or ``None`` if absent or empty.
    raw_json:
        Verbatim product object serialized as ``json.dumps(product, sort_keys=True)``.
        Byte-stable for diff / survivorship analysis.
    future_product_details:
        Structured dict containing funding_rate, funding_time, and open_interest
        (extracted from ``product["future_product_details"]``), or ``None`` if absent.
        Consumers must not re-parse raw_json for these measurements.
    schema_version:
        Bumped when the JSONL schema changes.  Consumers must gate on this field.
    """

    ts: datetime
    product_id: str
    price: float | None
    volume_24h: float | None
    raw_json: str
    future_product_details: dict | None = None
    schema_version: int = 1


# ---------------------------------------------------------------------------
# Parse
# ---------------------------------------------------------------------------


def _parse_float_or_none(value: object) -> float | None:
    """Return float(value) or None for absent/empty/zero-string values."""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def parse_products(payload: dict, *, now: datetime) -> list[FundingRow]:
    """Pure parse: keep only BIP-*-CDE and EIP-*-CDE products.

    Parameters
    ----------
    payload:
        Deserialized response from the Coinbase products endpoint.
    now:
        Observation timestamp (UTC-aware).  All rows in a poll batch share it.

    Returns
    -------
    list[FundingRow]
        Rows sorted by ``product_id``.  May be empty if no matching products.
    """
    rows: list[FundingRow] = []
    for product in payload.get("products", []):
        pid: str = product.get("product_id", "")
        if not pid.endswith("-CDE"):
            continue
        if not (pid.startswith("BIP-") or pid.startswith("EIP-")):
            continue

        rows.append(
            FundingRow(
                ts=now,
                product_id=pid,
                price=_parse_float_or_none(product.get("price")),
                volume_24h=_parse_float_or_none(product.get("volume_24h")),
                raw_json=json.dumps(product, sort_keys=True),
                future_product_details=product.get("future_product_details"),
                schema_version=1,
            )
        )

    rows.sort(key=lambda r: r.product_id)
    return rows


# ---------------------------------------------------------------------------
# Persist
# ---------------------------------------------------------------------------


def append_rows(rows: list[FundingRow], out_dir: Path) -> Path:
    """Append rows to ``out_dir/YYYY-MM-DD.jsonl`` (UTC date of rows' ts).

    Append-only: never truncates or rewrites.  Gaps in collection stay as gaps.
    Creates ``out_dir`` (and any parents) if missing.

    Parameters
    ----------
    rows:
        Rows to append.  All rows must share the same UTC date (calendar day of
        ``ts``).  Callers that span midnight should split by date before calling.
    out_dir:
        Directory for the per-date JSONL files.

    Returns
    -------
    Path
        The JSONL file that was written to.

    Raises
    ------
    ValueError
        If rows span multiple UTC dates.
    """
    if not rows:
        raise ValueError("append_rows requires at least one row")

    date_str = rows[0].ts.astimezone(UTC).strftime("%Y-%m-%d")
    # Guard: all rows must share the same UTC date
    if not all(row.ts.astimezone(UTC).strftime("%Y-%m-%d") == date_str for row in rows):
        raise ValueError("append_rows: all rows must share the same UTC date")

    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{date_str}.jsonl"

    with out_path.open("a", encoding="utf-8") as fh:
        for row in rows:
            record = asdict(row)
            record["ts"] = row.ts.isoformat()
            fh.write(json.dumps(record) + "\n")

    return out_path


# ---------------------------------------------------------------------------
# Fetch
# ---------------------------------------------------------------------------


async def fetch_products(
    http_get: Callable[[str], Awaitable[str]] | None = None,
) -> dict:
    """Fetch the products list from the Coinbase Advanced Trade public endpoint.

    Parameters
    ----------
    http_get:
        Optional injected transport: ``await http_get(url) -> json_str``.
        Production lazily builds an ``httpx.AsyncClient`` with a Mozilla UA
        and 15 s timeout.  Tests inject canned responses.
    """
    if http_get is None:
        import httpx  # noqa: PLC0415 — lazy; httpx is a core dep

        async def _get(url: str) -> str:
            async with httpx.AsyncClient(
                headers={"User-Agent": _UA},
                timeout=_TIMEOUT_S,
                follow_redirects=True,
            ) as client:
                resp = await client.get(url)
                resp.raise_for_status()
                return resp.text

        http_get = _get

    raw = await http_get(_COINBASE_PRODUCTS_URL)
    parsed: dict = json.loads(raw)
    return parsed
