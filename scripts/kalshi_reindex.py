#!/usr/bin/env python3
"""Kalshi contract bulk reindex — weekly LLM parse of active contracts.

Fires every Sunday at 06:00 UTC on the GMK box. Iterates all active
Kalshi markets (via ``KalshiClient.get_markets(status="active")``) and,
for each event, feeds the contract title + subtitle / rules text to
the local 70B with a structured-output prompt. The model returns a
parsed schema {side, thresholds, resolution_criteria, settlement_source}.

Each event ticker gets its own file at
``data/research/kalshi_contract_index/{event_ticker}.json``.
Idempotent: we hash the canonical contract text; if the file exists
and the hash hasn't changed, we skip the LLM call.

Usage:
    uv run python scripts/kalshi_reindex.py [--output-dir ...]
                                            [--limit N]     # test hook
                                            [--force]       # ignore hash skip
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import typer

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("kalshi_reindex")

app = typer.Typer(add_completion=False, help="Weekly Kalshi contract LLM reindex.")


REINDEX_PROMPT = """You are parsing a Kalshi prediction-market contract. Given the title
and any rules/subtitle text below, extract a structured description.

Return ONLY a single JSON object matching this schema:
{{
  "event_ticker": "{event_ticker}",
  "side": "<YES-resolving proposition as a plain declarative sentence>",
  "thresholds": ["<any numeric thresholds with units, or empty list>"],
  "resolution_criteria": "<what event / reading / source determines YES>",
  "settlement_source": "<the authoritative data source: BLS, Fed, ESPN, etc.; 'unknown' if absent>"
}}

Contract info:
  ticker: {ticker}
  title: {title}
  subtitle: {subtitle}
  category: {category}
"""


def _canonical_text(market: dict[str, Any]) -> str:
    """Text used for hashing + LLM input. Order-stable."""
    parts = [
        str(market.get("ticker", "")),
        str(market.get("event_ticker", "")),
        str(market.get("title", "")),
        str(market.get("subtitle", "")),
        str(market.get("category", "")),
        str(market.get("rules_primary", "")),
    ]
    return "\n".join(parts)


def _hash_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _safe_filename(event_ticker: str) -> str:
    """Guard against traversal via funky event tickers."""
    return "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in event_ticker)


async def _fetch_active_markets(client: Any) -> list[dict[str, Any]]:
    """Fetch active markets via ``client.get_markets(status='active')``.

    ``get_markets`` is async on the real KalshiClient, so we await it.
    """
    # The real client returns a list of parsed dicts via get_markets.
    return await client.get_markets(status="active")


def _build_default_client() -> Any:  # pragma: no cover - network path
    from sibyl.exchanges.kalshi.auth import KalshiAuth
    from sibyl.exchanges.kalshi.client import KalshiClient

    auth = KalshiAuth.from_env()
    return KalshiClient(auth=auth)


def run_kalshi_reindex(
    *,
    output_dir: Path = Path("data/research/kalshi_contract_index"),
    limit: int | None = None,
    force: bool = False,
    model: str = "claude-haiku-4-5-20251001",
    llm_client: Any | None = None,
    kalshi_client_factory: Any | None = None,
    markets_override: list[dict[str, Any]] | None = None,
) -> dict[str, int]:
    """Execute the reindex. Returns ``{processed, skipped, errors}``.

    ``markets_override`` short-circuits Kalshi fetching (used in tests).
    ``kalshi_client_factory`` is a zero-arg callable returning an async
    client; defaults to ``_build_default_client``.
    """
    output_dir.mkdir(parents=True, exist_ok=True)

    # Markets — either injected or fetched from Kalshi.
    if markets_override is not None:
        markets = list(markets_override)
    else:
        factory = kalshi_client_factory or _build_default_client
        client = factory()
        try:
            markets = asyncio.run(_fetch_active_markets(client))
        except Exception as exc:
            logger.error("kalshi fetch failed: %s", exc)
            return {"processed": 0, "skipped": 0, "errors": 1}

    if limit is not None:
        markets = markets[:limit]

    if not markets:
        # Graceful no-data path: touch a _meta sentinel so the operator
        # knows the job ran but returned nothing.
        sentinel = output_dir / "_meta.json"
        sentinel.write_text(
            json.dumps(
                {
                    "last_run_utc": datetime.now(timezone.utc).isoformat(),
                    "note": "kalshi returned zero active markets",
                    "processed": 0,
                }
            ),
            encoding="utf-8",
        )
        logger.info("no active markets; wrote sentinel %s", sentinel)
        return {"processed": 0, "skipped": 0, "errors": 0}

    # Pre-filter: skip unchanged files.
    items: list[dict[str, Any]] = []
    skipped = 0
    seen_events: set[str] = set()
    for m in markets:
        event_ticker = str(m.get("event_ticker") or m.get("ticker") or "").strip()
        if not event_ticker or event_ticker in seen_events:
            # Many Kalshi event groups have multiple markets per event
            # (YES variants). Index once per event.
            continue
        seen_events.add(event_ticker)
        canonical = _canonical_text(m)
        content_hash = _hash_text(canonical)
        out_path = output_dir / f"{_safe_filename(event_ticker)}.json"
        if not force and out_path.exists():
            try:
                prev = json.loads(out_path.read_text(encoding="utf-8"))
                if prev.get("content_hash") == content_hash:
                    skipped += 1
                    continue
            except (json.JSONDecodeError, OSError):
                pass  # Fall through and overwrite.
        items.append(
            {
                "event_ticker": event_ticker,
                "ticker": m.get("ticker", ""),
                "title": m.get("title", ""),
                "subtitle": m.get("subtitle", ""),
                "category": m.get("category", ""),
                "_hash": content_hash,
                "_out": out_path,
            }
        )

    if not items:
        logger.info("all %d events up to date (skipped=%d)", len(markets), skipped)
        return {"processed": 0, "skipped": skipped, "errors": 0}

    from sibyl.llm.batch_jobs import run_batch

    # Build the run_batch input without the internal _hash/_out fields.
    run_items = [
        {k: v for k, v in item.items() if not k.startswith("_")}
        for item in items
    ]
    results = run_batch(
        items=run_items,
        prompt_template=REINDEX_PROMPT,
        schema={"event_ticker": str, "resolution_criteria": str, "settlement_source": str},
        model=model,
        client=llm_client,
    )

    processed = 0
    errors = 0
    now_iso = datetime.now(timezone.utc).isoformat()
    for meta, result in zip(items, results):
        record: dict[str, Any] = {
            "event_ticker": meta["event_ticker"],
            "ticker": meta["ticker"],
            "title": meta["title"],
            "content_hash": meta["_hash"],
            "last_indexed_utc": now_iso,
            "model": model,
        }
        if result.parsed is not None:
            # Ensure parsed doesn't hallucinate a different event_ticker.
            parsed = dict(result.parsed)
            parsed["event_ticker"] = meta["event_ticker"]
            record["parsed"] = parsed
        else:
            record["parse_error"] = True
            record["raw"] = result.raw[:2000]
            errors += 1

        out_path: Path = meta["_out"]
        out_path.write_text(json.dumps(record, indent=2, sort_keys=True), encoding="utf-8")
        processed += 1

    logger.info(
        "reindex done: processed=%d skipped=%d errors=%d (events=%d)",
        processed, skipped, errors, len(seen_events),
    )
    return {"processed": processed, "skipped": skipped, "errors": errors}


@app.command()
def main(
    output_dir: Path = typer.Option(
        Path("data/research/kalshi_contract_index"), "--output-dir"
    ),
    limit: int = typer.Option(0, "--limit", help="0 = no limit"),
    force: bool = typer.Option(False, "--force", help="Ignore content-hash skip"),
    model: str = typer.Option("claude-haiku-4-5-20251001", "--model"),
) -> None:
    """Reindex all active Kalshi contracts via the local LLM."""
    counts = run_kalshi_reindex(
        output_dir=output_dir,
        limit=limit or None,
        force=force,
        model=model,
    )
    typer.echo(json.dumps(counts))


if __name__ == "__main__":
    try:
        app()
    except SystemExit:
        raise
    except Exception as exc:  # pragma: no cover
        logger.exception("kalshi_reindex failed: %s", exc)
        sys.exit(1)
