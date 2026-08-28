#!/usr/bin/env python3
"""Earnings call transcript LLM feature extractor.

Walks the equities watchlist, fetches transcripts whose call date
is within ``since_days`` of today, and feeds each transcript through
``sibyl.llm.batch_jobs.run_batch`` with a structured prompt asking
the local 70B for guidance/tone/risk/growth feature extraction.

Per-ticker per-call output is written as JSON to::

    data/equities_earnings_features/{TICKER}_{YYYY-MM-DD}.json

If no API keys are set, no transcripts are returned, or no transcripts
exist within the window, an empty placeholder is written to
``__meta__/empty_{date}.json`` and the script exits 0 — the systemd
timer should not fail just because earnings season is quiet.

Schema returned by the LLM:

    {
      "guidance_revision": "raised" | "lowered" | "maintained",
      "tone_shift": "more_optimistic" | "neutral" | "more_cautious",
      "key_risk_factors": [str, ...],
      "key_growth_drivers": [str, ...]
    }

Usage::

    uv run python scripts/earnings_transcript_features.py run \\
        --config configs/equities_watchlist.toml \\
        --output-dir data/equities_earnings_features
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import typer

# Make ``src/`` importable when run directly.
HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from sibyl.domains.equities.earnings_transcripts import (  # noqa: E402
    EarningsTranscriptFetcher,
    Transcript,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("earnings_transcript_features")

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Extract earnings-call LLM features for the equities watchlist.",
)


# Hard-coded fallback when the watchlist config is missing — keeps the
# systemd timer producing output even on a fresh checkout.
DEFAULT_TICKERS: list[str] = [
    "AAPL",
    "MSFT",
    "NVDA",
    "GOOGL",
    "GOOG",
    "AMZN",
    "META",
    "AVGO",
    "TSLA",
    "BRK-B",
    "LLY",
    "JPM",
    "V",
    "UNH",
    "XOM",
    "MA",
    "JNJ",
    "PG",
    "HD",
    "COST",
    "MRK",
    "ABBV",
    "ORCL",
    "CVX",
    "BAC",
    "KO",
    "WMT",
    "ADBE",
    "CRM",
    "NFLX",
    "AMD",
    "PEP",
    "TMO",
    "LIN",
    "ACN",
    "MCD",
    "CSCO",
    "ABT",
    "WFC",
    "DHR",
    "INTU",
    "DIS",
    "TXN",
    "QCOM",
    "IBM",
    "CMCSA",
    "VZ",
    "GE",
    "AMGN",
    "PFE",
]

DEFAULT_MODEL = "claude-haiku-4-5-20251001"

EARNINGS_PROMPT = """You are a sell-side equity analyst. The text below is an excerpt of
the earnings call transcript for {ticker} ({year}Q{quarter}, call dated
{date}). Read it and extract a structured feature set.

Return ONLY a single JSON object matching this schema (no prose):
{{
  "guidance_revision": "raised" | "lowered" | "maintained",
  "tone_shift": "more_optimistic" | "neutral" | "more_cautious",
  "key_risk_factors": ["short risk phrase", ...],
  "key_growth_drivers": ["short growth phrase", ...]
}}

Rules:
- ``guidance_revision`` reflects forward-looking guidance vs the prior
  quarter; if no comparison is possible, return "maintained".
- ``tone_shift`` reflects management's overall tone vs the prior call;
  if you cannot tell, return "neutral".
- Each list should contain 0-5 short noun phrases (no full sentences).
- Output VALID JSON only.

Transcript excerpt:
---
{text}
---
"""

# Schema accepted by run_batch. Lists are not coerced (run_batch only
# coerces scalar types) but JSON parses them natively.
EARNINGS_SCHEMA: dict[str, type] = {
    "guidance_revision": str,
    "tone_shift": str,
}


# Allowed enum values; anything else is normalized to the safe default.
_ALLOWED_GUIDANCE = {"raised", "lowered", "maintained"}
_ALLOWED_TONE = {"more_optimistic", "neutral", "more_cautious"}


def _load_watchlist(config: Path) -> tuple[list[str], int]:
    """Return ``(tickers, since_days)`` from a TOML watchlist.

    Falls back to ``DEFAULT_TICKERS`` and ``since_days=14`` if the file
    is missing or malformed.
    """
    if not config.exists():
        logger.info("watchlist %s missing; using built-in top-50 fallback", config)
        return list(DEFAULT_TICKERS), 14
    try:
        data = tomllib.loads(config.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        logger.warning("watchlist parse failed (%s); using fallback", exc)
        return list(DEFAULT_TICKERS), 14
    tickers_raw = data.get("tickers")
    if isinstance(tickers_raw, list) and tickers_raw:
        tickers = [str(t).upper() for t in tickers_raw if t]
    else:
        tickers = list(DEFAULT_TICKERS)
    since = int(data.get("since_days", 14))
    return tickers, since


def _normalize_features(parsed: dict[str, Any] | None) -> dict[str, Any]:
    """Coerce LLM-returned features to a stable schema.

    Unknown enum values fall back to neutral/maintained; non-list fields
    become empty lists; everything else is preserved best-effort.
    """
    p: dict[str, Any] = dict(parsed or {})
    g = str(p.get("guidance_revision", "")).strip().lower()
    if g not in _ALLOWED_GUIDANCE:
        g = "maintained"
    t = str(p.get("tone_shift", "")).strip().lower()
    if t not in _ALLOWED_TONE:
        t = "neutral"
    risks = p.get("key_risk_factors", [])
    drivers = p.get("key_growth_drivers", [])
    if not isinstance(risks, list):
        risks = []
    if not isinstance(drivers, list):
        drivers = []
    return {
        "guidance_revision": g,
        "tone_shift": t,
        "key_risk_factors": [str(x) for x in risks][:5],
        "key_growth_drivers": [str(x) for x in drivers][:5],
    }


def _truncate(text: str, max_chars: int) -> str:
    """Keep the call's tail if too long — Q&A is usually the most
    information-dense section for guidance/tone."""
    if len(text) <= max_chars:
        return text
    return text[-max_chars:]


def _write_placeholder(output_dir: Path, reason: str) -> Path:
    """Drop a __meta__ file so callers can prove the job ran."""
    meta_dir = output_dir / "__meta__"
    meta_dir.mkdir(parents=True, exist_ok=True)
    date_tag = datetime.now(UTC).strftime("%Y-%m-%d")
    out = meta_dir / f"empty_{date_tag}.json"
    out.write_text(
        json.dumps(
            {
                "date": date_tag,
                "status": "empty",
                "reason": reason,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return out


async def _fetch_all(
    fetcher: EarningsTranscriptFetcher,
    tickers: list[str],
    since_days: int,
) -> list[Transcript]:
    """Walk the watchlist; collect transcripts in window across tickers."""
    transcripts: list[Transcript] = []
    for tk in tickers:
        try:
            trs = await fetcher.fetch_recent(tk, since_days=since_days)
        except Exception:
            logger.exception("transcript fetch failed for %s", tk)
            continue
        transcripts.extend(trs)
    return transcripts


def run_earnings_features(
    *,
    output_dir: Path,
    tickers: list[str],
    since_days: int,
    model: str = DEFAULT_MODEL,
    max_chars_per_transcript: int = 18_000,
    fetcher: EarningsTranscriptFetcher | None = None,
    client: Any | None = None,
) -> list[Path]:
    """Main entry point — testable, returns list of files written.

    Tests inject ``fetcher`` and ``client`` to bypass network/LLM calls.
    """
    output_dir.mkdir(parents=True, exist_ok=True)

    own_fetcher = fetcher is None
    if fetcher is None:
        fetcher = EarningsTranscriptFetcher()

    if not fetcher.has_credentials:
        out = _write_placeholder(output_dir, "no_api_keys")
        logger.info("no FINNHUB_API_KEY/FMP_API_KEY set; wrote %s", out)
        if own_fetcher:

            async def _close_only():
                try:
                    await fetcher.close()
                except Exception:
                    logger.warning("fetcher close failed", exc_info=True)

            asyncio.run(_close_only())
        return [out]

    # CRITICAL: fetch and close MUST share one event loop. asyncio.run()
    # creates+destroys a loop per call; httpx clients bind to the loop
    # they were created in, so calling .close() in a fresh loop raises
    # "Event loop is closed" from anyio's TLS transport. Combining the
    # work and the cleanup into a single coroutine keeps both on the
    # same loop and lets the cleanup actually run.
    async def _fetch_and_close():
        try:
            return await _fetch_all(fetcher, tickers, since_days)
        finally:
            if own_fetcher:
                try:
                    await fetcher.close()
                except Exception:
                    logger.warning("fetcher close failed", exc_info=True)

    transcripts = asyncio.run(_fetch_and_close())

    if not transcripts:
        out = _write_placeholder(output_dir, "no_transcripts_in_window")
        logger.info("no transcripts in %d-day window; wrote %s", since_days, out)
        return [out]

    # Build LLM batch items — one per transcript with non-empty text.
    items: list[dict[str, Any]] = []
    for tr in transcripts:
        text = tr.text.strip()
        if not text:
            # Metadata-only record (free-tier Finnhub) — emit a record with
            # empty features so downstream systems can still ingest.
            continue
        items.append(
            {
                "ticker": tr.ticker,
                "date": tr.date,
                "quarter": tr.quarter,
                "year": tr.year,
                "text": _truncate(text, max_chars_per_transcript),
                "_transcript": tr,
            }
        )

    paths: list[Path] = []

    # Always write metadata-only stubs first.
    for tr in transcripts:
        if tr.text.strip():
            continue
        path = _write_record(
            output_dir,
            tr,
            features=_normalize_features({}),
            extra={"status": "metadata_only", "source": tr.source},
        )
        paths.append(path)

    if items:
        from sibyl.llm.batch_jobs import run_batch

        results = run_batch(
            items=items,
            prompt_template=EARNINGS_PROMPT,
            schema=EARNINGS_SCHEMA,
            model=model,
            client=client,
        )

        for r in results:
            item = r.item if isinstance(r.item, dict) else {}
            tr = item.get("_transcript")
            if not isinstance(tr, Transcript):
                continue
            features = _normalize_features(r.parsed)
            extra: dict[str, Any] = {
                "status": "ok" if r.parsed is not None else "parse_error",
                "source": tr.source,
                "elapsed_s": round(r.elapsed_s, 2),
                "raw_excerpt": (r.raw or "")[:200],
            }
            if r.error:
                extra["error"] = r.error
            path = _write_record(output_dir, tr, features=features, extra=extra)
            paths.append(path)

    logger.info("wrote %d earnings feature file(s) to %s", len(paths), output_dir)
    return paths


def _write_record(
    output_dir: Path,
    tr: Transcript,
    *,
    features: dict[str, Any],
    extra: dict[str, Any],
) -> Path:
    """Emit a single ``{TICKER}_{DATE}.json`` file."""
    safe_ticker = tr.ticker.replace("/", "-")
    out = output_dir / f"{safe_ticker}_{tr.date}.json"
    payload: dict[str, Any] = {
        "ticker": tr.ticker,
        "date": tr.date,
        "year": tr.year,
        "quarter": tr.quarter,
        "title": tr.title,
        "features": features,
        **extra,
        "generated_at": datetime.now(UTC).isoformat(),
    }
    out.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return out


@app.command()
def run(
    config: Path = typer.Option(
        Path("configs/equities_watchlist.toml"),
        "--config",
        help="Watchlist TOML (tickers, since_days). Falls back to top-50.",
    ),
    output_dir: Path = typer.Option(
        Path("data/equities_earnings_features"),
        "--output-dir",
        help="Per-ticker JSON output directory.",
    ),
    model: str = typer.Option(
        DEFAULT_MODEL,
        "--model",
        help="Claude-style model name; routed by SIBYL_LLM_BACKEND.",
    ),
    max_chars: int = typer.Option(
        18_000,
        "--max-chars",
        help="Truncate each transcript body to this many chars (tail kept).",
    ),
    since_days: int = typer.Option(
        0,
        "--since-days",
        help="Override since_days from config (0 = use config / default 14).",
    ),
) -> None:
    """Fetch transcripts and extract LLM features."""
    tickers, cfg_since = _load_watchlist(config)
    effective_since = since_days if since_days > 0 else cfg_since
    paths = run_earnings_features(
        output_dir=output_dir,
        tickers=tickers,
        since_days=effective_since,
        model=model,
        max_chars_per_transcript=max_chars,
    )
    typer.echo(json.dumps({"files_written": len(paths)}))


if __name__ == "__main__":
    try:
        app()
    except SystemExit:
        raise
    except Exception as exc:  # pragma: no cover
        logger.exception("earnings_transcript_features failed: %s", exc)
        sys.exit(1)
