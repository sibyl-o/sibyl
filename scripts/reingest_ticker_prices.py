#!/usr/bin/env python3
# scripts/reingest_ticker_prices.py
"""Targeted full-history OVERWRITE re-ingest for one or more equity tickers.

The operator remediation for a price-cache **scale seam** — a same-day close
discontinuity near a dyadic ratio (e.g. CRWD 2023-06-29: 144.98 -> 35.98, a ~4x
step) in a name that never split/paid a dividend/crashed. Such a seam is data
corruption (a "source seam" at an ingest boundary), it survives the R halt-gap
guard (`GAP_MAX_CAL_DAYS` — the rows are consecutive, not a missing-row gap),
and it feeds every rstrat sleeve panel a fabricated -75%-style day. The wave-2
P1 T2 auditor (`scripts/audit_price_cache_adjustment.py`) DETECTS these; this
script REPAIRS them. See `docs/runbooks/price_cache_seam_repair.md`.

Why a dedicated tool instead of `sibyl ingest equities prices --tickers CRWD`:
the normal daily ingest path (`EquityIngestion._ingest_prices`) has two traps
that make a naive re-ingest silently fail to repair a prefix seam —

  1. **Freshness skip** — `_is_fresh` no-ops the re-fetch when the parquet's
     mtime is < 24h old, so a same-day repair does nothing.
  2. **Merge + bounded lookback** — it merges via `keep="last"` over only the
     last `lookback_days` (~1100-1300d ≈ back to ~2023). Rows OLDER than the
     window are never re-fetched, so the merge keeps the stale/mis-scaled
     prefix; a partial re-fetch can even introduce a NEW seam at the window
     edge.

This script instead fetches the FULL available history from `EquityPriceFetcher`
(bypassing the freshness cache) and does a whole-file OVERWRITE
(`save_prices(..., overwrite=True)`) so no stale prefix can survive, then
VERIFIES the result with the auditor and exits non-zero if any split signature
remains (a residual signature means the freshly-fetched series still looks raw
— a genuine unadjusted split, not our seam — and needs manual review).

    # repair one name, verify, write:
    python scripts/reingest_ticker_prices.py --ticker CRWD

    # several names, preview only (fetch + verify, no write):
    python scripts/reingest_ticker_prices.py -t CRWD -t VTRS --dry-run

    # custom cache dir / history start:
    python scripts/reingest_ticker_prices.py -t CRWD --data-dir data/equities --start 2015-01-01

Requires `ALPACA_API_KEY` + `ALPACA_API_SECRET` (same as `EquityPriceFetcher`).
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import logging
import sys
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

# Full-history default start. Alpaca IEX caps at its earliest available bar for
# each name, so a start older than any universe IPO just fetches "everything
# available" — the point is to span the ENTIRE corrupt prefix, not a window.
DEFAULT_START = date(2010, 1, 1)

_AUDIT_PATH = Path(__file__).resolve().parent / "audit_price_cache_adjustment.py"


def _load_auditor():
    """Load the sibling auditor module by path.

    `scripts/` is not an importable package, so we load
    `audit_price_cache_adjustment.py` the same way its own tests do. Registering
    in `sys.modules` before `exec_module` is required for its frozen dataclasses
    (they look up `sys.modules` during decoration on 3.13+).
    """
    spec = importlib.util.spec_from_file_location("audit_price_cache_adjustment", _AUDIT_PATH)
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise RuntimeError(f"cannot load auditor module at {_AUDIT_PATH}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["audit_price_cache_adjustment"] = mod
    spec.loader.exec_module(mod)
    return mod


@dataclass
class ReingestResult:
    """Outcome of a single-ticker repair attempt."""

    ticker: str
    rows_fetched: int
    wrote: bool
    # ISO dates of any split signatures still present in the freshly-fetched
    # series (empty == clean == repair verified). None == verification skipped.
    residual_signatures: list[str] | None = field(default=None)
    error: str | None = None

    @property
    def ok(self) -> bool:
        """True when the fetch returned data AND no residual signature remains.

        A residual signature (or a fetch error) is NOT ok — the operator must
        review. ``dry_run`` results with a clean verify are ok (the preview
        confirms a real re-fetch would repair the seam).
        """
        if self.error is not None or self.rows_fetched == 0:
            return False
        # None == not verified (verify disabled) → treat as ok (nothing to fail on).
        return not self.residual_signatures


async def reingest_ticker(
    fetcher,
    store,
    ticker: str,
    *,
    start: date = DEFAULT_START,
    end: date | None = None,
    verify: bool = True,
    dry_run: bool = False,
    force: bool = False,
    auditor=None,
) -> ReingestResult:
    """Fetch a ticker's full history and OVERWRITE its price parquet.

    Injectable ``fetcher`` (needs ``async fetch_daily(ticker, start, end)``) and
    ``store`` (needs ``save_prices(ticker, df, overwrite=True)``) so this is
    unit-testable without network or credentials.

    Two data-loss guards protect the destructive overwrite:
      * an empty fetch NEVER writes (overwriting with nothing destroys the series);
      * a **truncated** fetch — fewer rows than the existing series — is REFUSED
        unless ``force=True``. A full-history repair should return >= the existing
        rows; fewer means an upstream pagination/date-range glitch that would
        silently replace good history with a short prefix (worse than the seam).
    Before any successful overwrite the prior series is backed up
    (``store.backup_prices``) so the repair is reversible.
    Both refusals are reported as (not-ok) failures for operator review.
    """
    ticker = ticker.upper()
    end = end or datetime.now(UTC).date()

    try:
        df = await fetcher.fetch_daily(ticker, start, end)
    except Exception as exc:  # noqa: BLE001 - one bad fetch must not kill the batch
        logger.warning("reingest %s: fetch failed: %s", ticker, exc)
        return ReingestResult(ticker=ticker, rows_fetched=0, wrote=False, error=str(exc))

    rows = 0 if df is None else len(df)
    if rows == 0:
        logger.warning(
            "reingest %s: fetch returned 0 rows — NOT overwriting (refusing to "
            "destroy the existing series)",
            ticker,
        )
        return ReingestResult(
            ticker=ticker, rows_fetched=0, wrote=False, error="empty fetch (no write)"
        )

    # Truncation guard: a full-history re-fetch should not be SHORTER than what we
    # already have. If it is, a partial/glitched fetch would overwrite good history
    # with a short prefix — the exact silent data-loss the repair must never cause.
    existing = store.load_prices(ticker)
    existing_rows = 0 if existing is None or existing.empty else len(existing)
    if not force and existing_rows > 0 and rows < existing_rows:
        logger.warning(
            "reingest %s: fetched %d rows < existing %d — NOT overwriting "
            "(truncation guard; pass force=True to override)",
            ticker,
            rows,
            existing_rows,
        )
        return ReingestResult(
            ticker=ticker,
            rows_fetched=rows,
            wrote=False,
            error=(
                f"fetched {rows} rows < existing {existing_rows} rows — refused "
                "(truncation guard; --force to override)"
            ),
        )

    residual: list[str] | None = None
    if verify:
        auditor = auditor or _load_auditor()
        audit = auditor.detect_split_signatures(df)
        residual = [hit.date for hit in audit.signatures]

    wrote = False
    if not dry_run:
        store.backup_prices(ticker)  # reversible: back up the prior series first
        store.save_prices(ticker, df, overwrite=True)
        wrote = True

    result = ReingestResult(
        ticker=ticker,
        rows_fetched=rows,
        wrote=wrote,
        residual_signatures=residual,
    )
    logger.info(
        "reingest %s: %d rows, wrote=%s, residual_signatures=%s%s",
        ticker,
        rows,
        wrote,
        "n/a" if residual is None else (residual or "none"),
        " (dry-run)" if dry_run else "",
    )
    return result


def format_report(results: list[ReingestResult], *, dry_run: bool) -> str:
    """Render the per-ticker + summary report `main()` prints."""
    lines: list[str] = []
    for r in sorted(results, key=lambda x: x.ticker):
        if r.error is not None:
            lines.append(f"  {r.ticker}: FAILED — {r.error}")
        elif r.residual_signatures:
            lines.append(
                f"  {r.ticker}: {r.rows_fetched} rows, wrote={r.wrote} — "
                f"STILL FLAGGED at {', '.join(r.residual_signatures)} "
                "(freshly-fetched series still looks raw — MANUAL REVIEW)"
            )
        else:
            verified = "verified clean" if r.residual_signatures == [] else "not verified"
            lines.append(f"  {r.ticker}: {r.rows_fetched} rows, wrote={r.wrote} ({verified})")

    n_ok = sum(1 for r in results if r.ok)
    lines.append("")
    action = "would repair" if dry_run else "repaired"
    lines.append(f"SUMMARY: {n_ok}/{len(results)} ticker(s) {action} cleanly.")
    if n_ok != len(results):
        lines.append(
            "GATE: at least one ticker failed or is still flagged — exit 1. "
            "See docs/runbooks/price_cache_seam_repair.md."
        )
    return "\n".join(lines)


async def _run(args: argparse.Namespace) -> int:
    from sibyl.domains.equities.data.price_fetcher import EquityPriceFetcher
    from sibyl.domains.equities.data.store import EquityDataStore

    start = date.fromisoformat(args.start) if args.start else DEFAULT_START
    end = date.fromisoformat(args.end) if args.end else None
    store = EquityDataStore(data_dir=args.data_dir)
    fetcher = EquityPriceFetcher()
    auditor = None if args.no_verify else _load_auditor()

    results: list[ReingestResult] = []
    try:
        for ticker in args.ticker:
            results.append(
                await reingest_ticker(
                    fetcher,
                    store,
                    ticker,
                    start=start,
                    end=end,
                    verify=not args.no_verify,
                    dry_run=args.dry_run,
                    force=args.force,
                    auditor=auditor,
                )
            )
    finally:
        await fetcher.close()

    print(format_report(results, dry_run=args.dry_run))
    return 0 if all(r.ok for r in results) else 1


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument(
        "-t",
        "--ticker",
        action="append",
        default=[],
        required=True,
        help="Ticker to re-ingest (repeatable, e.g. -t CRWD -t VTRS).",
    )
    ap.add_argument("--data-dir", default="data/equities", help="EquityDataStore root.")
    ap.add_argument("--start", default=None, help=f"History start (ISO). Default {DEFAULT_START}.")
    ap.add_argument("--end", default=None, help="History end (ISO). Default today.")
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch + verify + report only; do NOT overwrite the parquet.",
    )
    ap.add_argument(
        "--no-verify",
        action="store_true",
        help="Skip the post-fetch split-signature verification.",
    )
    ap.add_argument(
        "--force",
        action="store_true",
        help="Override the truncation guard — allow overwriting with FEWER rows "
        "than the existing series (deliberate shortening only).",
    )
    args = ap.parse_args(argv)
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
