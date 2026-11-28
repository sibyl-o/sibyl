# mypy: disable-error-code="assignment"
# FastAPI Depends() returns Callable but endpoint params are typed as Role.
"""Ops dashboard — lightweight FastAPI read-only view of Sibyl state.

Reads JSON/JSONL checkpoints, trade logs, model registry, IPC files,
and research categories. No database, no build toolchain, no npm.

Usage:
    sibyl dashboard [--port 8271] [--host 127.0.0.1] [--no-open]
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import math
import os
import secrets
import statistics
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sibyl.constants import IPC_BASE_DIR
from sibyl.monitoring.books import (
    BROKER_PAPER,
    CHECKPOINT_NO_STATE,
    DAILY_LOSS_CUTOUT_LABEL,
    LATCH_STATE,
    LEDGER,
    NO_CHECKPOINT,
    NO_STATE_FILE,
    OCAML,
    PAPER,
    PORTAL_FILE_NOTE,
    RETIRED_ATTRIBUTION,
    RETIRED_BOOKS,
    STATE_UNREADABLE,
    TRACKER,
    CheckpointMissing,
    LatchUnreadable,
    book_latch,
    daily_loss_cutout,
    dq_halt_detail,
    enumerate_books,
    kill_switch_status,
    kill_switch_triggered,
    missing_checkpoint,
    mm_never_sold,
    own_latch,
    position_exposure_cents,
    position_is_open,
    writer_stopped,
)
from sibyl.monitoring.pnl_history import (
    history_coverage,
    relabel_history_coverage,
    row_ts_epoch,
    row_ts_iso,
)

# Per-process CSP nonce (audit 2026-05-02 C1). Generated once at module
# load and reused for the lifetime of the dashboard process. Inlined
# into both the shell + page-fragment HTML, and into the
# ``Content-Security-Policy`` ``script-src 'nonce-…'`` directive so we
# can drop ``'unsafe-inline'`` while keeping the SPA-style page-fragment
# innerHTML+script-recreate flow working — when portal.js recreates a
# fragment's <script> element under the shell document's CSP, both
# documents share the same nonce so the recreated tag is allowed.
#
# Per-process (not per-response) is intentional: the page-fragment
# scripts are inserted into the shell DOM via ``createElement('script')
# + setAttribute('nonce', ...)`` AFTER the shell loaded, and CSP nonces
# are only honoured when they match the host document's nonce. Per-
# response nonces would mean each fragment fetch races with the shell's
# nonce. Single-operator threat model + Cloudflare Access make this
# acceptable; the entropy budget is still 256 bits per process restart.
CSP_NONCE = secrets.token_urlsafe(32)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# DashboardDataReader — file-backed data with mtime caching
# ---------------------------------------------------------------------------

_CacheEntry = tuple[float, float, Any]  # (mtime, mono_ts, data)

# The books (B1): ONE enumeration, ``sibyl.monitoring.books``, that every reader uses.
# This filename → (domain, label) view of its simulated-paper PnLTracker books is kept
# for its readers; it is derived, never edited (add a book to books.BOOKS).
_PAPER_STATE_REGISTRY: dict[str, tuple[str, str]] = {
    Path(b.state_file).name: (b.domain, b.label)
    for b in enumerate_books(venues=(PAPER,))
    if b.state_file is not None and b.parser == TRACKER and Path(b.state_file).parent.name == "data"
}

# The MODEL-registry domains the autopilot endpoint reports (production + shadow per
# domain). Not the book set: B1 pins the value it had when it was derived from the old
# filename registry, so the book table does not move the autopilot page.
_KNOWN_DOMAINS: tuple[str, ...] = (
    "crypto",
    "economics",
    "futures",
    "mlb",
    "nfl",
    "nhl",
    "vrp",
    "weather",
)

# Freshness-classification grace factor.
#
# `_DATA_SOURCES` declares per-source thresholds in seconds (e.g. 86400 for a
# daily source). Without a grace factor, a daily source that ingests at
# midnight UTC turns red at the *next* midnight UTC — even though "running
# once per day" is on-cadence. The pre-fix dashboard painted ~17 cells red
# every day under normal operation (audit 2026-05-24 §2.1).
#
# A 1.5× factor on the stale boundary means a daily source is red only after
# 36h (one full cadence + half), which matches "the daily writer is now late
# enough to investigate". The warn boundary (75% of threshold; line 1430)
# remains unchanged so the amber band still fires at the same point and
# operators get an early signal before stale.
STALE_GRACE_FACTOR: float = 1.5


# Data sources to check for freshness
_DATA_SOURCES: list[tuple[str, str, int, str]] = [
    # (display_name, relative_path, stale_threshold_seconds, responsible_unit)
    #
    # ``responsible_unit`` is the systemd unit (system or user scope) whose
    # job is to keep this file fresh. Surfaced on the freshness panel so an
    # operator with a stale row can `journalctl -u <unit>` directly instead
    # of grepping deploy/systemd*/ to find the writer (audit R-MARKET-1).
    # Use "(multi)" when several units write the path; "(none)" if there's
    # genuinely no scheduled writer (e.g. on-demand outputs).
    #
    # -- Crypto --
    ("BTC OHLCV (1h)", "data/crypto/BTC_1h.parquet", 7200, "sibyl-ingest-crypto-daily.timer"),
    ("ETH OHLCV (1h)", "data/crypto/ETH_1h.parquet", 7200, "sibyl-ingest-crypto-daily.timer"),
    ("Fear & Greed", "data/crypto/fear_greed.parquet", 86400, "sibyl-ingest-crypto-daily.timer"),
    ("VIX (FRED)", "data/crypto/macro_VIXCLS.parquet", 86400, "sibyl-ingest-crypto-daily.timer"),
    (
        "On-chain (BTC)",
        "data/crypto/onchain_n-transactions.parquet",
        86400,
        "sibyl-ingest-crypto-daily.timer",
    ),
    # -- Equities core --
    ("Eq Prices", "data/equities/prices/AAPL.parquet", 86400, "sibyl-ingest-equities.timer"),
    (
        "Eq Fundamentals",
        "data/equities/fundamentals/AAPL.parquet",
        604800,
        "sibyl-ingest-equities.timer",
    ),
    ("Eq Earnings", "data/equities/earnings/AAPL.parquet", 604800, "sibyl-ingest-equities.timer"),
    ("Eq Estimates", "data/equities/estimates/AAPL.parquet", 604800, "sibyl-ingest-equities.timer"),
    ("Eq News", "data/equities/news/AAPL.parquet", 86400, "sibyl-ingest-news.timer"),
    ("Eq Filings", "data/equities/filings/AAPL.parquet", 604800, "sibyl-ingest-equities.timer"),
    # -- UW data (Unusual Whales) --
    ("UW Dark Pool", "data/equities/dark_pool/AAPL.parquet", 86400, "sibyl-ingest-equities.timer"),
    ("UW Options Flow", "data/equities/uw_flow/AAPL.parquet", 86400, "sibyl-ingest-equities.timer"),
    (
        "UW Insider Txns",
        "data/equities/uw_insider/AAPL.parquet",
        86400,
        "sibyl-ingest-equities.timer",
    ),
    ("UW GEX/Greeks", "data/equities/uw_greeks/AAPL.parquet", 86400, "sibyl-ingest-equities.timer"),
    (
        "UW Volatility",
        "data/equities/uw_volatility/AAPL.parquet",
        86400,
        "sibyl-ingest-equities.timer",
    ),
    ("UW Shorts", "data/equities/uw_shorts/AAPL.parquet", 86400, "sibyl-ingest-equities.timer"),
    (
        "UW Net Premium",
        "data/equities/uw_net_premium/AAPL.parquet",
        86400,
        "sibyl-ingest-equities.timer",
    ),
    (
        "UW Options Vol",
        "data/equities/uw_options_volume/AAPL.parquet",
        86400,
        "sibyl-ingest-equities.timer",
    ),
    (
        "UW Inst Ownership",
        "data/equities/uw_inst_ownership/AAPL.parquet",
        86400,
        "sibyl-ingest-equities.timer",
    ),
    ("UW Analysts", "data/equities/uw_analysts/AAPL.parquet", 86400, "sibyl-ingest-equities.timer"),
    (
        "UW Seasonality",
        "data/equities/uw_seasonality/AAPL.parquet",
        604800,
        "sibyl-ingest-equities.timer",
    ),
    # -- FMP data --
    (
        "FMP Cash Flow",
        "data/equities/cash_flow/AAPL.parquet",
        604800,
        "sibyl-ingest-equities.timer",
    ),
    (
        "FMP Value (DCF)",
        "data/equities/fmp_value/AAPL.parquet",
        86400,
        "sibyl-ingest-equities.timer",
    ),
    (
        "FMP Extended",
        "data/equities/fmp_extended/AAPL.parquet",
        604800,
        "sibyl-ingest-equities.timer",
    ),
    # -- Weather (Phase B #21 / audit D2) --
    # Weather has no dedicated ingest timer — scans run inside the paper-trader
    # loop on-demand. The `.last_check` sidecars are written by
    # `weather/market_scanner.py:scan` and `weather/forecastex_scanner.py:scan`
    # via `monitoring.freshness_sidecar.write_last_check_sidecar`. Threshold
    # is 1d: if neither scanner has fired in 24h, the weather paper trader
    # is likely down.
    ("Weather scanner", "data/weather/.last_check", 86400, "(scanner-driven: paper-weather)"),
    # -- System --
    (
        "Model Registry",
        "models/registry.json",
        604800,
        "(multi: sibyl-train.timer, sibyl-autopilot-retrain.timer)",
    ),
    ("Supervisor", "data/supervisor_state.json", 600, "sibyl-supervisor-watch.timer"),
    ("Allocation", "data/allocation.json", 604800, "sibyl-allocate.timer"),
]


def _cadence_label(threshold_s: int) -> str:
    """Bucket a stale-threshold into a human cadence label.

    Used by ``read_data_freshness`` so the operator can see at a
    glance whether a source is meant to refresh hourly / daily /
    weekly. Without the label, the live page can't distinguish
    'this should be daily and is 8h fresh' (fine) from 'this
    should be 5min and is 8h stale' (broken).
    """
    if threshold_s <= 600:
        return "minute"
    if threshold_s <= 7200:
        return "hourly"
    if threshold_s <= 86400 * 1.5:
        return "daily"
    return "weekly"


def _freshness_state(
    *,
    age_s: float,
    threshold_s: int,
    warn_threshold_s: int,
    sidecar: dict[str, Any] | None,
) -> str:
    """Five-state classification for the data-freshness panel (audit R-P2-5).

    Operator-facing categories:

      * ``fresh``        — file age within warn band; healthy.
      * ``warn``         — file age between warn and stale thresholds.
      * ``stale``        — file age beyond stale threshold; writer is dead
                           (or has been dead long enough to matter).
      * ``writer-empty`` — file age fresh, but the most recent ``.last_check``
                           sidecar shows the writer ran with zero rows /
                           zero tickers-with-signals. Catches silent
                           partial outages where the ingest cron fires
                           but the upstream API returns nothing.
      * ``missing``      — file does not exist at all (caller emits this
                           directly without invoking us).

    The writer-empty check inspects two sidecar fields written by
    ``sibyl.domains.equities.ingestion._write_last_check_sidecar``:
    ``tickers_with_signals`` and ``global_records_seen``. Both must be
    explicitly zero (not absent) for writer-empty to fire — keeps the
    classification backwards-compatible with sidecars that don't carry
    counters yet.

    The stale boundary uses :data:`STALE_GRACE_FACTOR` (1.5×) so a daily
    source that ran on cadence doesn't flash red at the next midnight.
    """
    if age_s > threshold_s * STALE_GRACE_FACTOR:
        return "stale"
    # Writer-empty: only flag when both counters present AND both zero.
    # Either field absent → fall through to time-based classification,
    # so older sidecar formats don't false-positive.
    if sidecar is not None:
        twss = sidecar.get("tickers_with_signals")
        grs = sidecar.get("global_records_seen")
        if twss == 0 and grs == 0:
            return "writer-empty"
    if age_s > warn_threshold_s:
        return "warn"
    return "fresh"


def _shown_ts(row: dict[str, Any]) -> Any:
    """A ledger row's ``ts`` as the writer wrote it when :func:`row_ts_epoch` reads it,
    else None (R1 fold-3 MUST 3): an unparseable ts never reaches a client."""
    return row.get("ts") if row_ts_epoch(row) is not None else None


class StateUndecodable(ValueError):
    """A book's state file exists and does not decode (R1 fold-6): torn by a
    half-written write, empty, unreadable, or not a JSON object. It is never "no
    file": the book is its own unreadable row, and a total without it is partial."""


def load_state_json(path: Path) -> dict[str, Any] | None:
    """A state file's JSON object; None only when the file is gone (its writer's
    rename raced the read). Every other failure raises: :class:`StateUndecodable`,
    or the decoder's own error (a non-UTF-8 file's ``UnicodeDecodeError``)."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StateUndecodable(f"{path.name}: unreadable ({type(exc).__name__})") from exc
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise StateUndecodable(f"{path.name}: does not decode") from exc
    if not isinstance(raw, dict):
        raise StateUndecodable(f"{path.name}: not a JSON object")
    return raw


class DashboardDataReader:
    """Reads Sibyl JSON/JSONL data sources with mtime + TTL caching."""

    def __init__(
        self,
        project_root: Path,
        ipc_dir: Path = Path(IPC_BASE_DIR),
        cache_ttl_s: float = 2.0,
    ) -> None:
        self.project_root = project_root
        self.ipc_dir = ipc_dir
        self._cache_ttl_s = cache_ttl_s
        self._cache: dict[str, _CacheEntry] = {}
        # (monotonic_ts, rows) cache for the PG-backed model registry read so
        # /api/trading's per-poll model-status cross-ref doesn't query PG each cycle.
        self._pg_registry_cache: tuple[float, list[dict[str, Any]]] | None = None

    # -- cache helpers -------------------------------------------------------

    def _cached_read(self, path: Path, parser: Any, cache_key: str | None = None) -> Any:
        """Read *path* through *parser* with mtime + TTL cache.

        Returns a deepcopy of the cached data so callers can freely mutate
        the result without polluting the cache. Audit 2026-05-02 W3 H7
        flagged that downstream callers (read_paper_states, _inject_state_extras,
        read_trading) write back to the returned dict — without the deepcopy,
        those mutations leak across requests within the cache TTL window
        (e.g. an alien `model_status` field set in one request would
        appear in the next request's `read_paper_states` output).
        """
        key = cache_key or str(path)
        now = time.monotonic()

        # Check cache
        entry = self._cache.get(key)
        if entry is not None:
            cached_mtime, cached_ts, cached_data = entry
            if (now - cached_ts) < self._cache_ttl_s:
                return copy.deepcopy(cached_data)
            # TTL expired — check mtime
            try:
                current_mtime = path.stat().st_mtime
            except OSError:
                return copy.deepcopy(cached_data)  # file gone — serve stale
            if current_mtime == cached_mtime:
                # File unchanged — refresh timestamp, return cached copy
                self._cache[key] = (cached_mtime, now, cached_data)
                return copy.deepcopy(cached_data)

        # Cache miss or stale — read
        try:
            data = parser(path)
            mtime = path.stat().st_mtime
        except OSError:
            return parser(None)  # file doesn't exist
        self._cache[key] = (mtime, now, data)
        return copy.deepcopy(data)

    # -- paper states --------------------------------------------------------

    def read_paper_states(
        self, *, venues: tuple[str, ...] = (PAPER,), missing: bool = False
    ) -> list[dict[str, Any]]:
        """Every book with a state file, from :func:`books.enumerate_books` (B1).

        Never a filename glob: a sidecar (``*.signal_registry.json``,
        ``*_settled_contracts.json``, a backup, an equities residual stub) is never a
        book, and a running book is never missing because its file is named
        differently. A book whose unit's config sets no checkpoint (NFL), or whose file
        is absent, has no state here; the Strategies and Settings rows still list it.

        ``venues`` defaults to the SIMULATED paper books, so the Alpaca paper
        account's snapshot (``BROKER_PAPER``) is never counted as paper NAV. Risk and
        Settings pass both venues.

        ``missing=True`` (#2583, the halt readers: C4, ``/api/portal/halts/active`` and
        what it feeds) also returns a book that requires a checkpoint and has none on disk
        (:func:`books.missing_checkpoint`), as its own unreadable row with
        ``state_missing`` naming the file, never no row: those readers read silence as "no
        halt". The default is the reader every other consumer has always had, unchanged.

        One book's state never takes another's down (R1 fold-3): a book whose read
        raises is its own row, marked unreadable (:meth:`_unreadable_book_state`). A
        raise here emptied every reader, /api/portal/halts/active included, which then
        answered no halts while kill switches were TRIGGERED.
        """
        results: list[dict[str, Any]] = []
        for book in enumerate_books(venues=venues):
            try:
                state = self._read_book_state(book, missing=missing)
            except Exception as exc:  # noqa: BLE001 — one book's data, never every book's
                logger.warning(
                    "read_paper_states: %s %s (%s): %s",
                    book.key,
                    STATE_UNREADABLE,
                    type(exc).__name__,
                    exc,
                )
                try:
                    state = self._unreadable_book_state(book, exc)
                except Exception as again:  # noqa: BLE001 — still the book's own row (fold-4 F3)
                    logger.warning(
                        "read_paper_states: %s latch re-read failed (%s)",
                        book.key,
                        type(again).__name__,
                    )
                    state = self._unknown_book_row(book, exc)
            if state is not None:
                results.append(state)
        return results

    def _unknown_book_row(self, book: Any, exc: BaseException) -> dict[str, Any]:
        """The least a book whose read raised can say (R1 fold-4 F3), touching no file:
        its identity, why by the error's CLASS only, and a latch it could not read. It is
        :meth:`_unreadable_book_state`'s base, and the row itself when that re-read
        raises too: one book's data never takes another's row down."""
        cutout = daily_loss_cutout({})
        row: dict[str, Any] = {
            "version": book.key,
            "domain": book.domain,
            "label": book.label,
            "file": None,
            "book": book.key,
            "venue": book.venue,
            "challenger": book.challenger,
            "halt_note": book.halt_note,
            "cadence": book.cadence,
            # LatchUnreadable's message names its checkpoint and the error's class only
            # (#2589), CheckpointMissing's the absent file (#2583); any other error is
            # named by its class alone.
            "state_unreadable": str(exc)
            if isinstance(exc, LatchUnreadable | CheckpointMissing)
            else f"{STATE_UNREADABLE} ({type(exc).__name__})",
            "state_age_s": None,
            "positions": {},
            "pnl_history": [],
            "kill_switch": {},
            "metrics_coverage": history_coverage([]),
            "kill_switch_latch": None,
            "kill_switch_active": False,
            "kill_switch_status": kill_switch_status(book, None, cutout),
            "daily_loss_cutout": cutout,
            "halt_label": None,
        }
        if isinstance(exc, CheckpointMissing):
            # #2583: the reason a required book has no checkpoint, apart from a read that
            # raised. It is ALSO the row's state_unreadable, so every reader that already
            # claims nothing for an unreadable book (R1) claims nothing for this one.
            row["state_missing"] = str(exc)
        return row

    def _unreadable_book_state(self, book: Any, exc: Exception) -> dict[str, Any]:
        """The row of a book whose read raised (R1 fold-3): its identity, why it is
        unreadable by the error's CLASS only (its message can quote the file's data),
        and its own kill-switch latch where that reads on its own (the state file's
        block, or a value ledger's LiveTrader checkpoint), else unknown.

        It claims no number it could not read: no equity, P&L or count (absent, never a
        0 or a None a total would add or trip on), an empty history and no samples.
        """
        path = book.path(self.project_root)
        raw: Any = None
        age_s: float | None = None
        if path is not None:
            try:
                raw = json.loads(path.read_text())
            except Exception:  # noqa: BLE001 — the latch is read only where it reads (fold-4 F3)
                raw = None
            try:
                age_s = round(time.time() - path.stat().st_mtime, 1)
            except OSError:
                age_s = None
        try:
            latch = own_latch(book, self.project_root / "data", book_latch(book, raw))
        except LatchUnreadable:
            latch = None  # the row already says why (#2589): unknown, never armed
        flag = raw.get("kill_switch_active") if isinstance(raw, dict) else None
        cutout = daily_loss_cutout({} if flag is None else {"kill_switch_active": flag})
        data_dir = self.project_root / "data"
        row = self._unknown_book_row(book, exc)
        row.update(
            {
                "file": (
                    None
                    if path is None
                    else str(path.relative_to(data_dir))
                    if path.is_relative_to(data_dir)
                    else path.name
                ),
                "state_age_s": age_s,
                "kill_switch_latch": latch,
                "kill_switch_active": latch is True,
                "kill_switch_status": kill_switch_status(book, latch, cutout),
                "daily_loss_cutout": cutout,
                "halt_label": DAILY_LOSS_CUTOUT_LABEL if cutout else None,
            }
        )
        return row

    def _read_book_state(self, book: Any, *, missing: bool = False) -> dict[str, Any] | None:
        """One book's row of :meth:`read_paper_states`; None when it has no state, unless
        ``missing`` and the book requires a checkpoint (#2583)."""
        path = book.path(self.project_root)
        if path is None:
            return None  # nfl: its config sets no checkpoint, so it requires none
        # #2583 (the halt readers, ``missing``): a book that requires a checkpoint and has
        # none on disk is its own named row (state_missing), never no row: every halt
        # reader read silence as "no halt". An equities horizon with no ledger yet still
        # shows its residual snapshot (_parse_book's fallback); only both absent is missing.
        if missing:
            why = missing_checkpoint(book, self.project_root)
            if why is not None:
                return self._missing_book_state(book, why)
        # Any other absent file is no row.
        if not path.is_file() and book.fallback_file is None:
            return None
        parsed, source = self._parse_book(book, path)
        if parsed is None:
            # An unpriced ledger with no residual snapshot (or a file gone mid-read): for
            # a halt reader, a required book with no state is named, never silence.
            if missing and book.requires_checkpoint:
                return self._missing_book_state(book, f"{CHECKPOINT_NO_STATE} ({book.state_file})")
            return None
        parsed["domain"] = book.domain
        parsed["label"] = book.label
        parsed["file"] = (
            str(source.relative_to(self.project_root / "data"))
            if source.is_relative_to(self.project_root / "data")
            else source.name
        )
        parsed["book"] = book.key
        parsed["venue"] = book.venue
        parsed["challenger"] = book.challenger
        parsed["halt_note"] = book.halt_note
        # Its write cadence: the right edge of every windowed metric (R1 fold-1).
        parsed["cadence"] = book.cadence
        if book.parser == TRACKER:
            # The filename-derived version is meaningless for some (v8c's
            # paper_state.json gives "state"); the book's key is its identity.
            parsed["version"] = book.key
        self._inject_state_extras(parsed, source, book.cadence)
        # The book's declared latch (fold-2 MUST 5): a book that persists none
        # is unknown or "no kill switch", whatever its file's constant says; a
        # value ledger's lives in its LiveTrader's checkpoint (K1 fold).
        state_latch = parsed["kill_switch_latch"] if book.latch == LATCH_STATE else None
        try:
            latch = own_latch(book, self.project_root / "data", state_latch)
        except LatchUnreadable as exc:
            # #2589: a ledger whose own checkpoint exists but cannot be read is the
            # book's unreadable row (state_unreadable names the checkpoint), never a
            # latch None, which means "persists no latch" and reads clean to C4 and
            # /api/portal/halts/active.
            logger.warning("read_paper_states: %s %s", book.key, exc)
            return self._unreadable_book_state(book, exc)
        parsed["kill_switch_latch"] = latch
        parsed["kill_switch_active"] = latch is True
        parsed["kill_switch_status"] = kill_switch_status(
            book, latch, parsed.get("daily_loss_cutout")
        )
        return parsed

    def _missing_book_state(self, book: Any, why: str) -> dict[str, Any]:
        """A required book with no checkpoint to read (#2583): its unreadable row
        (:meth:`_unreadable_book_state`, so a latch that DOES read, e.g. a halted ledger
        checkpoint beside an absent ledger, is still a halt) with ``state_missing`` naming
        what is absent."""
        logger.warning("read_paper_states: %s %s", book.key, why)
        return self._unreadable_book_state(book, CheckpointMissing(why))

    def _parse_book(self, book: Any, path: Path) -> tuple[dict[str, Any] | None, Path]:
        """One book's state, by its parser, and the file it came from."""
        key = f"book:{book.key}"
        if book.parser == LEDGER:
            parsed = self._cached_read(path, self._parse_equities_value_ledger, cache_key=key)
            if parsed is not None or book.fallback_file is None:
                return parsed, path
            # An unpriced ledger leaves the book's residual snapshot as its fallback.
            fallback = self.project_root / book.fallback_file
            if not fallback.is_file():
                return None, path
            return self._cached_read(
                fallback, self._parse_paper_state, cache_key=f"{key}:fallback"
            ), fallback
        if book.parser == OCAML:
            return self._cached_read(path, self._parse_ocaml_checkpoint, cache_key=key), path
        return self._cached_read(path, self._parse_paper_state, cache_key=key), path

    @staticmethod
    def _inject_state_extras(parsed: dict[str, Any], path: Path, cadence: str) -> None:
        """Add state_age_s, normalize kill_switch_active, and re-derive whether the
        metrics' data has stopped at THIS read, by the book's ``cadence`` (the parse
        is cached per file mtime)."""
        try:
            parsed["state_age_s"] = round(time.time() - path.stat().st_mtime, 1)
        except OSError:
            parsed["state_age_s"] = None
        if isinstance(parsed.get("metrics_coverage"), dict):
            now = time.time()
            now_dt = datetime.fromtimestamp(now, UTC)
            parsed["metrics_coverage"] = relabel_history_coverage(
                parsed["metrics_coverage"],
                now,
                writer_stopped=lambda last: writer_stopped(cadence, last, now_dt),
            )
        # Normalize kill switch — each writer's latch shape (books.kill_switch_triggered):
        # PnLTracker triggered, market maker active, OCaml killed. kill_switch_active
        # is that LATCH only (None in kill_switch_latch: the state carries none). The
        # copy trader's top-level kill_switch_active is its daily-loss cutout, kept
        # apart with its label: never counted as a kill-switch latch (K1 fold).
        latch = kill_switch_triggered({"kill_switch": parsed.get("kill_switch")})
        parsed["kill_switch_latch"] = latch
        parsed["kill_switch_active"] = latch is True
        flag = parsed.get("kill_switch_flag")
        cutout = daily_loss_cutout({} if flag is None else {"kill_switch_active": flag})
        parsed["daily_loss_cutout"] = cutout
        parsed["halt_label"] = DAILY_LOSS_CUTOUT_LABEL if cutout else None

    @staticmethod
    def _parse_equities_value_ledger(path: Path | None) -> dict[str, Any] | None:
        """Parse an equities value-portfolio ledger into the paper-state shape.

        The real equities horizon book lives in
        ``data/equities_value_<H>d_ledger.json`` (PR #683), not the residual
        snapshot ``paper_equities_<H>d_state.json`` (which has realized_pnl but
        NO equity). ``nav_history[-1] = {date, ts, nav, cash, n_holdings}``;
        ``holdings`` is the open book. Returns ``None`` if the ledger has no
        priced NAV yet, so the caller falls back to the residual snapshot.
        """
        if path is None or not path.is_file():
            return None
        # A file that exists and does not decode raises (R1 fold-6): never "no file".
        raw = load_state_json(path)
        if raw is None:
            return None
        nav_history = raw.get("nav_history") or []
        last = nav_history[-1] if nav_history else {}
        nav = last.get("nav")
        if nav is None:
            return None  # unpriced ledger → let the residual snapshot show instead
        equity_cents = int(round(float(nav) * 100))
        cash_cents = int(round(float(last.get("cash") or 0.0) * 100))
        holdings = raw.get("holdings") or {}
        realized = int(raw.get("realized_cents", 0))
        first_nav = nav_history[0].get("nav") if nav_history else None
        initial = int(round(float(first_nav) * 100)) if first_nav else equity_cents
        total_pnl = equity_cents - initial
        # nav series → equity sparkline (bounded). Carry each entry's ``ts``
        # through — the Live page derives book age from pnl_history[-1].ts
        # and counted every ts-less ledger row as STALE (audit 2026-06-09 F#12).
        # A ts row_ts_epoch cannot read ships as None (R1 fold-3 MUST 3): a 401-digit
        # int failed orjson and 500'd /api/portal/equities-horizons. A parseable one is
        # shipped exactly as the writer wrote it.
        pnl_history = [
            {"ts": _shown_ts(h), "equity_cents": int(round(float(h.get("nav") or 0.0) * 100))}
            for h in nav_history[-64:]
            if h.get("nav") is not None
        ]
        # Risk metrics over the WHOLE nav-derived equity series (R1): the 64-point
        # pnl_history above is the sparkline, and computing Max DD / Sharpe over it
        # silently dropped every dip older than 64 rebalances. Same helper the other
        # paper books use, so SHARPE / MAX DD render instead of "—".
        full_series = [
            {"ts": _shown_ts(h), "equity_cents": int(round(float(h.get("nav") or 0.0) * 100))}
            for h in nav_history
            if h.get("nav") is not None
        ]
        equity_series = [p["equity_cents"] for p in full_series]
        metrics = _compute_metrics(equity_series, initial)
        metrics_coverage = history_coverage(full_series)
        # MODEL column: the ledger carries model_dir ("models/equities_v7");
        # its basename is the model id every other surface keys on.
        model_dir = str(raw.get("model_dir") or "")
        version = (Path(model_dir).name or None) if model_dir else None
        return {
            "version": version,
            "initial_equity_cents": initial,
            "equity_cents": equity_cents,
            "cash_cents": cash_cents,
            "realized_pnl_cents": realized,
            "unrealized_pnl_cents": total_pnl - realized,
            "total_pnl_cents": total_pnl,
            "total_pnl_pct": (total_pnl / initial * 100) if initial else 0.0,
            "trade_count": len(nav_history),  # rebalance cycles (activity proxy)
            # The ledger has no closed round-trip scoring — win-rate is not
            # derivable. None renders "—"; a hardcoded 0 pinned WIN% at 0%
            # forever (audit 2026-06-09 F#12).
            "winning_trades": None,
            "win_rate": None,
            "open_positions": len(holdings),
            "positions": holdings,
            "pnl_history": pnl_history,
            # Wk / Mo run on the whole NAV series (R1 fold-1): the 64-point pnl_history
            # above is the sparkline, and on gmk's 252d ledger its last 64 rows span
            # 13.6 d of a 94 d ledger (tau, 2026-10-14T15:07Z), so Mo read "14 d of 30".
            "full_series": full_series,
            "start_time": None,
            # Book start = first entry of the UNTRUNCATED nav_history (this
            # parser sees the full series; pnl_history above keeps only the
            # last 64 points, so ITS first entry stops being the book start
            # once the book ages). Consumed by the horizons panel's
            # cohortLeverStatus — a horizon (max_holding_days) force-exit cap
            # cannot have fired before started_at + horizon, so younger
            # cohorts are convergent by construction (2026-07-17 RC-6).
            # Epoch SECONDS (R1 fold-3 MUST 3): paper-trading.html reads it with
            # Number.isFinite, so the writer's raw ISO string read as no start; None
            # when the first row's ts does not parse.
            "started_at": row_ts_epoch(nav_history[0]) if nav_history else None,
            "kill_switch": {},
            "sharpe": metrics["sharpe"],
            "sortino": metrics["sortino"],
            "calmar": metrics["calmar"],
            "max_drawdown_pct": metrics["max_drawdown_pct"],
            # What Max DD / Sharpe / Sortino / Calmar actually span (R1).
            "metrics_coverage": metrics_coverage,
            # Holding horizon (252 for the primary book) — lets callers label
            # the bare data/equities_value_ledger.json without re-reading it.
            "max_holding_days": raw.get("max_holding_days"),
            # Equities ledger has no fee tracking; default 0 for API shape parity.
            "cumulative_fees_cents": 0,
        }

    @staticmethod
    def _parse_paper_state(path: Path | None) -> dict[str, Any] | None:
        if path is None or not path.is_file():
            return None
        # A file that exists and does not decode raises (R1 fold-6): never "no file".
        raw = load_state_json(path)
        if raw is None:
            return None

        # Extract version from filename: paper_state_v11.json → "v11"
        stem = path.stem  # "paper_state_v11"
        version = stem.replace("paper_state_", "").replace("paper_", "").replace("_state", "")

        initial = raw.get("initial_equity_cents", 0)
        cash = raw.get("cash_cents", 0)
        realized = raw.get("realized_pnl_cents", 0)
        unrealized = raw.get("unrealized_pnl_cents", 0)
        trade_count = raw.get("trade_count", 0)
        winning = raw.get("winning_trades", 0)
        positions = raw.get("positions", {})
        # A non-dict history entry must not raise and empty every reader (it is the
        # same class as the OCaml parser's guard; fold-2 SHOULD).
        pnl_history = (
            [h for h in (raw.get("pnl_history") or []) if isinstance(h, dict)]
            if isinstance(raw.get("pnl_history"), list)
            else []
        )

        total_pnl_cents = realized + unrealized
        # equity_cents: use explicit field if present, else derive
        equity_cents = raw.get("equity_cents", initial + total_pnl_cents)
        # Win-rate denominator is *closing* trades (a buy isn't a win/loss
        # until closed). closing_trades is present for books that track it
        # (equities); fall back to trade_count for books that don't.
        win_denom = raw.get("closing_trades", trade_count)
        win_rate = (winning / win_denom * 100) if win_denom > 0 else 0.0

        # Compute risk metrics from equity history: the RETAINED history, which a
        # PnLTracker caps at 10,000 samples, so the span is stated (R1).
        equity_series = [h.get("equity_cents", 0) for h in pnl_history]
        metrics = _compute_metrics(equity_series, initial)
        metrics_coverage = history_coverage(pnl_history)

        result: dict[str, Any] = {
            "version": version,
            "initial_equity_cents": initial,
            "equity_cents": equity_cents,
            "cash_cents": cash,
            "realized_pnl_cents": realized,
            "unrealized_pnl_cents": unrealized,
            "total_pnl_cents": total_pnl_cents,
            "total_pnl_pct": (total_pnl_cents / initial * 100) if initial else 0.0,
            "trade_count": trade_count,
            "winning_trades": winning,
            "win_rate": round(win_rate, 1),
            # Each writer's own position shape (B1 fold): a PnLTracker
            # {quantity, ...}, the market maker's {net_yes, avg_entry_cents,
            # cost_cents}, the copy trader's {token: shares}. A flat entry is not
            # an open position.
            "open_positions": sum(
                1
                for v in (positions.values() if isinstance(positions, dict) else positions or [])
                if position_is_open(v)
            ),
            "positions": positions,
            "pnl_history": pnl_history,
            "start_time": raw.get("start_time"),
            "kill_switch": raw.get("kill_switch", {}),
            # The copy trader's top-level flag is its daily-loss cutout, never its
            # kill-switch latch (copy_cli.py; K1+K2, books.daily_loss_cutout).
            "kill_switch_flag": raw.get("kill_switch_active"),
            "sharpe": metrics["sharpe"],
            "sortino": metrics["sortino"],
            "calmar": metrics["calmar"],
            "max_drawdown_pct": metrics["max_drawdown_pct"],
            # What Max DD / Sharpe / Sortino / Calmar actually span (R1).
            "metrics_coverage": metrics_coverage,
            "cumulative_fees_cents": int(raw.get("cumulative_fees_cents") or 0),
        }

        # Pass through domain-specific extras
        for key in (
            "last_vrp",
            "last_vix",
            "last_realized_vol",
            "vrp_snapshots",
            "signals_generated",
            "scan_count",
            "quotes_generated",
            "total_fills",
            "bid_fills",
            "ask_fills",
            "spread_captured_cents",
            "contracts_scanned",
            "last_scan",
        ):
            if key in raw:
                val = raw[key]
                # Trim vrp_snapshots to last 5
                if key == "vrp_snapshots" and isinstance(val, list):
                    val = val[-5:]
                result[key] = val

        return result

    @staticmethod
    def _parse_ocaml_checkpoint(path: Path | None) -> dict[str, Any] | None:
        """Parse OCaml sibyl-dx checkpoint → standard paper state format."""
        if path is None or not path.is_file():
            return None
        # A file that exists and does not decode raises (R1 fold-6): never "no file".
        raw = load_state_json(path)
        if raw is None:
            return None

        # Detect the OCaml format by its own blocks (checkpoint.ml), not by one
        # field: a checkpoint missing total_equity_cents is still an OCaml checkpoint
        # (its equity is then unknown), never a PnLTracker state.
        ocaml_markers = ("pnl_tracker_state", "kill_switch_state", "total_equity_cents")
        if "initial_equity_cents" in raw or not any(k in raw for k in ocaml_markers):
            # Not an OCaml checkpoint — fall back to standard parser
            return DashboardDataReader._parse_paper_state(path)

        # The OCaml tracker's snapshot (ocaml/lib/trading/pnl_tracker.ml) is
        # session_realized_cents / session_unrealized_cents / total_fills / last,
        # peak and trough equity: NO initial equity and NO lifetime realized P&L.
        # Unknown stays None. (The old parser assumed a $1M initial and derived
        # realized = equity - initial: $87,814.74 of fabricated P&L on a $97,814.74
        # account, B1 fold.)
        pnl_state = raw.get("pnl_tracker_state")
        if not isinstance(pnl_state, dict):
            pnl_state = {}

        def _int(value: Any) -> int | None:
            return value if isinstance(value, int) and not isinstance(value, bool) else None

        total_equity = _int(raw.get("total_equity_cents"))
        unrealized = _int(pnl_state.get("session_unrealized_cents"))
        trade_count = _int(raw.get("total_orders")) or 0

        # Positions: ocaml/lib/trading/checkpoint.ml checkpoint_position =
        # {instrument = ["Option"|"Future"|"Binary", spec], quantity, avg_price_cents
        # (per unit), unrealized_pnl_cents}. An option or a future carries its
        # contract multiplier in its spec (instrument.ml); a binary contract is one
        # unit. A multiplier the file does not carry is None: that position's
        # exposure is unknown, never x1.
        positions: dict[str, Any] = {}
        for p in raw.get("positions") or []:
            if not isinstance(p, dict):
                continue
            inst = p.get("instrument")
            kind, spec = (
                (inst[0], inst[1])
                if isinstance(inst, list) and len(inst) >= 2 and isinstance(inst[1], dict)
                else (None, {})
            )
            if kind == "Binary":
                multiplier: int | None = 1
            else:
                multiplier = _int(spec.get("multiplier"))
            key = str(
                spec.get("contract_id")
                or ":".join(
                    str(spec.get(k))
                    for k in ("underlying", "expiry", "strike_cents", "option_type")
                    if spec.get(k) is not None
                )
                or f"pos_{len(positions)}"
            )
            qty = _int(p.get("quantity")) or 0
            avg = _int(p.get("avg_price_cents"))
            positions[key] = {
                "quantity": qty,
                "fills_fifo": [[avg, abs(qty)]] if avg is not None else [],
                "multiplier": multiplier,
                "instrument_kind": kind,
                "unrealized_pnl_cents": _int(p.get("unrealized_pnl_cents")),
            }

        pnl_history = pnl_state.get("pnl_history") or []
        equity_series = [h.get("equity_cents", 0) for h in pnl_history if isinstance(h, dict)]
        metrics = _compute_metrics(equity_series, 0)
        metrics_coverage = history_coverage(pnl_history)

        result: dict[str, Any] = {
            "version": "dx-edge",
            "initial_equity_cents": None,
            "equity_cents": total_equity,
            "cash_cents": _int(raw.get("available_cents")),
            "realized_pnl_cents": None,
            # This engine session's realized P&L, as the tracker writes it.
            "session_realized_cents": _int(pnl_state.get("session_realized_cents")),
            "unrealized_pnl_cents": unrealized,
            "total_pnl_cents": None,
            "total_pnl_pct": None,
            "trade_count": trade_count,
            "total_fills": _int(pnl_state.get("total_fills")),
            "peak_equity_cents": _int(pnl_state.get("peak_equity_cents")),
            "trough_equity_cents": _int(pnl_state.get("trough_equity_cents")),
            "winning_trades": None,
            "win_rate": None,
            "open_positions": sum(1 for v in positions.values() if v["quantity"]),
            "positions": positions,
            "pnl_history": pnl_history,
            "start_time": raw.get("saved_at"),
            "kill_switch": raw.get("kill_switch_state", {}),
            "sharpe": metrics["sharpe"],
            "sortino": metrics["sortino"],
            "calmar": metrics["calmar"],
            "max_drawdown_pct": metrics["max_drawdown_pct"],
            # What Max DD / Sharpe / Sortino / Calmar actually span (R1).
            "metrics_coverage": metrics_coverage,
        }

        # DX-edge has no fee tracking; default 0 for API shape parity.
        result["cumulative_fees_cents"] = 0

        # DX-specific extras
        for key in ("cycle_count", "total_orders", "greeks_snapshot"):
            if key in raw:
                result[key] = raw[key]
        slippage = raw.get("slippage_state")
        if slippage:
            result["slippage_summary"] = slippage

        return result

    # -- trade logs ----------------------------------------------------------

    def read_trade_log(
        self,
        log_dir: str = "logs/trading",
        limit: int = 200,
        include_snapshots: bool = False,
        events: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Read most recent lines from trade JSONL files.

        ``trades.jsonl`` interleaves real trade events (``fill``, ``order``,
        ``signal``, ``settlement``) with periodic ``equity_snapshot`` rows used
        for chart data. By default the endpoint surfaces only actual trade events
        — pre-fix the dashboard's "Recent trades" pane was 95% snapshots which
        read as "no trading happening" even when the system was actively filling.

        ``events`` restricts to specific event types (e.g. ``{"fill"}`` for the
        Live fills tape). Because a sought event can sit far behind the tail when
        a book is idle/halted, the scan window is widened when ``events`` is set,
        so the last N matching rows are reached even if days old.
        """
        results: list[dict[str, Any]] = []
        base = self.project_root / log_dir

        # Versioned + domain dirs: logs/trading_v11, logs/trading_weather_v2, …
        # Glob ``trading_*`` (was ``trading_v*``, which missed weather_v2). The
        # base ``logs/trading`` is the generic, often fill-less book; the old code
        # read it FIRST and ``break``-ed once it filled scan_limit with its
        # signal/risk_breach rows — starving the fill-rich versioned dirs, so the
        # Live page fills tape was permanently empty (the 1034 fills in
        # trading_v11 were never reached). Read EVERY dir (each tail-capped) and
        # sort globally. 2026-06-03 fix.
        candidates = [base]
        if base.parent.is_dir():
            candidates.extend(sorted(base.parent.glob(f"{base.name}_*"), reverse=True))

        # Read more rows than ``limit`` so we still get ``limit`` actual
        # trades after filtering snapshots — typical fill:snapshot ratio
        # is ~1:20 so 5x oversample is a safe floor. When hunting a specific
        # (often sparse/old) event set, scan the whole tail aggressively.
        if events:
            scan_limit, max_bytes = 50_000, 8_000_000
        else:
            scan_limit, max_bytes = (limit if include_snapshots else max(limit * 5, 500)), 500_000
        for cand in candidates:
            jsonl = cand / "trades.jsonl"
            if jsonl.is_file():
                entries = self._cached_read(
                    jsonl,
                    lambda p: self._tail_jsonl(p, scan_limit, max_bytes),
                    cache_key=f"trades:{jsonl}:{scan_limit}:{max_bytes}",
                )
                results.extend(entries)

        if events:
            results = [r for r in results if r.get("event") in events]
        elif not include_snapshots:
            results = [r for r in results if r.get("event") != "equity_snapshot"]

        # Sort by timestamp descending, limit
        results.sort(key=lambda r: r.get("timestamp", ""), reverse=True)
        return results[:limit]

    @staticmethod
    def _tail_jsonl(
        path: Path | None, limit: int = 200, max_bytes: int = 500_000
    ) -> list[dict[str, Any]]:
        """Read last *limit* lines of a JSONL file efficiently.

        ``max_bytes`` bounds the from-end seek window for large files. The
        default (~500KB ≈ 3k lines) suits the recent-events view; callers
        hunting a *rare* event (e.g. fills, which can sit thousands of lines
        behind a wall of signal/snapshot rows when a book is halted) pass a
        larger window so those lines are actually reached.
        """
        if path is None or not path.is_file():
            return []

        lines: list[str] = []
        try:
            # Read from end — seek backwards for large files
            size = path.stat().st_size
            if size > max_bytes:  # seek from end
                with open(path, "rb") as f:
                    seek_pos = max(0, size - max_bytes)
                    f.seek(seek_pos)
                    chunk = f.read().decode("utf-8", errors="replace")
                    lines = chunk.strip().splitlines()
                    if seek_pos > 0:
                        lines = lines[1:]  # drop partial first line
            else:
                lines = path.read_text().strip().splitlines()
        except OSError:
            return []

        entries: list[dict[str, Any]] = []
        for line in lines[-limit:]:
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return entries

    # -- model registry ------------------------------------------------------

    def read_model_registry(self) -> list[dict[str, Any]]:
        """Model registry rows for the dashboard.

        Reads the **PostgreSQL** registry when ``SIBYL_REGISTRY_BACKEND=pg`` (the
        source of truth on gmk per ADR-011) so the dashboard can't serve a stale
        ``models/registry.json`` — the registry file is gitignored + regenerated
        on demand there, so a missed regen would otherwise silently show old model
        data. Falls back to the JSON file otherwise, or if PG is unreachable. PG
        reads are cached for the reader TTL (``/api/trading`` cross-references
        model status every poll). 2026-06-04.
        """
        if os.getenv("SIBYL_REGISTRY_BACKEND", "json") == "pg":
            cached = self._pg_registry_cache
            now = time.monotonic()
            if cached is not None and (now - cached[0]) < max(self._cache_ttl_s, 30.0):
                return cached[1]
            try:
                from dataclasses import asdict

                from sibyl.models.registry import ModelRegistry

                entries = ModelRegistry().list_all()
                rows = self._parse_model_registry_dict({e.model_id: asdict(e) for e in entries})
                self._pg_registry_cache = (now, rows)
                return rows
            except Exception as exc:  # noqa: BLE001 — fall back to the JSON file
                logger.warning("read_model_registry: PG read failed, using JSON: %s", exc)

        path = self.project_root / "models" / "registry.json"
        result: list[dict[str, Any]] = self._cached_read(path, self._parse_model_registry)
        return result

    @staticmethod
    def _parse_model_registry(path: Path | None) -> list[dict[str, Any]]:
        if path is None or not path.is_file():
            return []
        try:
            raw = json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            return []
        return DashboardDataReader._parse_model_registry_dict(raw)

    @staticmethod
    def _parse_model_registry_dict(raw: dict[str, Any]) -> list[dict[str, Any]]:
        """Transform a model_id-keyed registry dict (from JSON or PG) into the
        flat per-model shape the dashboard frontend renders."""
        models: list[dict[str, Any]] = []
        for model_id, entry in raw.items():
            metrics = entry.get("metrics", {})
            # Surface the metric set that's actually meaningful for each
            # model_type. Classifiers (XGBoost/LightGBM binary) populate
            # accuracy/auc/brier; rankers (LambdaRank) populate
            # rank_ic/rank_ic_ir/hit_rate/ndcg; Bayesian models leave
            # all of these null and rely on the description field.
            # Frontend reads model_type to pick which columns to render.
            models.append(
                {
                    "model_id": model_id,
                    "domain": entry.get("domain", ""),
                    "version": entry.get("version"),
                    "status": entry.get("status", ""),
                    # ``tags`` exists on every ModelEntry (PG + JSON backends);
                    # the ADR-005 dl_expert cohort carries tags=["dl_expert"].
                    # Surface it so the Models page TYPE column isn't all "—".
                    "tags": entry.get("tags") or [],
                    "model_type": entry.get("model_type")
                    or entry.get("metadata", {}).get("model_type")
                    or ("dl_expert" if "dl_expert" in (entry.get("tags") or []) else None),
                    "n_features": entry.get("n_features"),
                    "n_features_original": entry.get("n_features_original"),
                    # Classifier metrics
                    "accuracy": metrics.get("accuracy"),
                    "auc": metrics.get("auc"),
                    "brier": metrics.get("brier"),
                    # Ranker metrics — meaningless for classifiers but
                    # populated for v7-line equities and any future ranker.
                    "rank_ic": metrics.get("rank_ic"),
                    "rank_ic_ir": metrics.get("rank_ic_ir"),
                    "hit_rate": metrics.get("hit_rate"),
                    "ndcg": metrics.get("ndcg"),
                    "trained_at": entry.get("trained_at"),
                    "description": entry.get("description"),
                }
            )
        return models

    # -- IPC status ----------------------------------------------------------

    def read_ipc_status(self) -> dict[str, Any]:
        """Check all /tmp/sibyl-dx/*.json files for health.

        Each file is classified by ``category``:

        * ``required`` — must exist when DX engine is running. Missing
          here is an actual outage.
        * ``conditional`` — only written when a specific subsystem is
          active (vol_regime/vol_arb only when those strategies run;
          halt only when kill switch trips; hedge_weights only when
          deep hedger is deployed). Missing here is *operationally
          normal* and should NOT render as red on the dashboard.

        Audit 2026-05-01 caught the dashboard rendering 5 missing
        files as red "missing" badges when 4 of them are
        expected-absent given the current strategy mix.
        """
        # (filename, category, stale_threshold_seconds, missing_reason).
        #
        # Stale thresholds match each writer's actual cadence + ~50%
        # buffer so a normal mid-cycle poll doesn't flicker as
        # "stale". The 2026-05-01 audit caught a hardcoded 300s
        # threshold on every file regardless of writer cadence.
        #
        # missing_reason explains WHY a conditional file is absent
        # so the dashboard can surface it inline instead of just
        # showing a mute "n/a" with no context. Empty string for
        # required files (their absence IS a problem and the
        # 'missing' badge says enough).
        known_files: list[tuple[str, str, int, str]] = [
            # heartbeat.json: DX engine emits every cycle (~1s) —
            # 60s gives generous slack.
            ("heartbeat.json", "required", 60, ""),
            # contract_edges.json: edge_scanner_service.py interval —
            # off by design in ADR-002 live mode (equity options edge
            # harvesting is conditional on the vol-arb / edge-scan
            # strategies being active). Reclassified conditional so its
            # absence doesn't alarm when live-routing equities.
            (
                "contract_edges.json",
                "conditional",
                600,
                "off by design in ADR-002 live mode (edge scanner not active)",
            ),
            # portfolio_greeks.json: DX engine writes every cycle.
            ("portfolio_greeks.json", "required", 60, ""),
            # options_chain.json: options_chain_service.py runs every
            # 300s (--interval 300). Threshold 480s = 5min + 60% buffer.
            ("options_chain.json", "required", 480, ""),
            # options_market_data.json: options_data_service.py runs
            # every 900s (--interval 900). Threshold 1500s.
            ("options_market_data.json", "required", 1500, ""),
            # halt.json only exists when kill switch trips.
            (
                "halt.json",
                "conditional",
                86400,
                "no halt active (healthy)",
            ),
            # vol_regime.json written iff active strategy implements
            # get_vol_regime (e.g. vol arb / market making strategies).
            (
                "vol_regime.json",
                "conditional",
                600,
                "delta-hedge strategy doesn't classify vol regime",
            ),
            # vol_arb_status.json written iff strategy is vol_arb.
            (
                "vol_arb_status.json",
                "conditional",
                600,
                "no vol_arb strategy active",
            ),
            # hedge_weights.json: deep-hedger NN policy IPC.
            # Delta-hedge uses analytical Greeks, not the NN.
            (
                "hedge_weights.json",
                "conditional",
                86400,
                "deep-hedger NN not active (using analytical Greeks)",
            ),
            # metrics.json written every 50 cycles when metrics
            # config = Some in the OCaml engine TOML.
            (
                "metrics.json",
                "conditional",
                600,
                "OCaml metrics module not configured",
            ),
        ]
        now_utc = datetime.now(UTC)
        entries: list[dict[str, Any]] = []

        for name, category, stale_threshold, missing_reason in known_files:
            path = self.ipc_dir / name
            info: dict[str, Any] = {
                "file": name,
                "exists": False,
                "category": category,
                "stale_threshold_seconds": stale_threshold,
                "missing_reason": missing_reason,
            }
            if path.is_file():
                info["exists"] = True
                try:
                    stat = path.stat()
                    mtime = datetime.fromtimestamp(stat.st_mtime, tz=UTC)
                    age_s = (now_utc - mtime).total_seconds()
                    info["age_seconds"] = round(age_s, 1)
                    info["stale"] = age_s > stale_threshold
                    info["last_updated"] = mtime.isoformat()
                    # Try to read content for key fields
                    try:
                        data = json.loads(path.read_text())
                        info["updated_at"] = data.get("updated_at")
                        # Edge-specific enrichments
                        if name == "contract_edges.json":
                            edges = data.get("edges", [])
                            info["edge_count"] = len(edges)
                            info["scan_cycle"] = data.get("scan_cycle")
                            if edges:
                                domains: dict[str, int] = {}
                                for e in edges:
                                    d = e.get("domain", "?")
                                    domains[d] = domains.get(d, 0) + 1
                                info["domains"] = domains
                        elif name == "heartbeat.json":
                            info["dx_last"] = data.get("dx_last_seen")
                            info["scanner_last"] = data.get("sibyl_last_seen")
                        elif name == "halt.json":
                            info["halted"] = data.get("halted", False)
                            info["stale"] = False  # halt doesn't age out
                    except (json.JSONDecodeError, OSError):
                        pass
                except OSError:
                    pass
            entries.append(info)

        active = sum(1 for e in entries if e.get("exists"))
        stale = sum(1 for e in entries if e.get("stale"))
        return {
            "ipc_dir": str(self.ipc_dir),
            "active_files": active,
            "stale_files": stale,
            "files": entries,
        }

    # -- experiments ---------------------------------------------------------

    def read_experiments(self, limit: int = 50) -> list[dict[str, Any]]:
        """Read paper monitor experiment log."""
        path = self.project_root / "logs" / "trading" / "experiments.jsonl"
        result: list[dict[str, Any]] = self._cached_read(
            path,
            lambda p: self._tail_jsonl(p, limit),
            cache_key="experiments",
        )
        return result

    # -- research registry ---------------------------------------------------

    def read_research(self) -> dict[str, Any]:
        """Aggregate research category files."""
        cat_dir = self.project_root / "research" / "categories"
        if not cat_dir.is_dir():
            return {"total": 0, "implemented": 0, "proposed": 0, "categories": {}}

        result: dict[str, Any] = self._cached_read(
            cat_dir,
            self._parse_research,
            cache_key="research_registry",
        )
        return result

    @staticmethod
    def _parse_research(path: Path | None) -> dict[str, Any]:
        if path is None:
            return {"total": 0, "implemented": 0, "proposed": 0, "categories": {}}

        # path is actually the directory for research categories
        total = implemented = proposed = superseded = 0
        categories: dict[str, dict[str, int]] = {}

        for f in sorted(path.glob("*.json")):
            try:
                raw = json.loads(f.read_text())
            except (json.JSONDecodeError, OSError):
                continue
            cat_name = f.stem
            cat_impl = cat_prop = cat_super = 0
            for _slug, item in raw.items():
                status = item.get("status", "")
                if status == "implemented":
                    implemented += 1
                    cat_impl += 1
                elif status == "proposed":
                    proposed += 1
                    cat_prop += 1
                elif status == "superseded":
                    superseded += 1
                    cat_super += 1
                total += 1
            categories[cat_name] = {
                "implemented": cat_impl,
                "proposed": cat_prop,
                "superseded": cat_super,
                "total": cat_impl + cat_prop + cat_super,
            }

        return {
            "total": total,
            "implemented": implemented,
            "proposed": proposed,
            "superseded": superseded,
            "categories": categories,
        }

    # -- risk state (from paper state + IPC) ---------------------------------

    def read_risk_state(self) -> dict[str, Any]:
        """Derive risk state from paper states + halt files + IPC.

        Halt enumeration delegates to :func:`decision_support.list_active_halts`
        so the topbar HALTS count, ``/api/strategies``, and the portal's
        ``/api/portal/halts/active`` all read from a single source of truth.
        Pre-2026-05-02, this method duplicated halt-discovery logic with
        a different merge order — every drift between the two surfaces
        was a class of bug (cf. audit fixes 1c97c114 + 27318f18).

        The output shape preserves backward compatibility:
        ``{domain, label, active, source}`` per entry, plus a derived
        ``recovery_hint`` first-line so dashboards can render context
        without importing decision_support themselves.
        """
        from sibyl.monitoring.decision_support import list_active_halts

        states = self.read_paper_states()
        ipc = self.read_ipc_status()
        halts = list_active_halts(paper_states=states)

        # Active-halt projections — mapped from HaltContext to the dashboard
        # shape. ``halt_type='manual'`` → halt file; ``'auto'`` → paper_state.
        halt_index: dict[tuple[str, str], dict[str, Any]] = {}
        for h in halts:
            label = h.strategy
            domain = label.replace("paper_", "")
            source = (
                "halt_file"
                if h.halt_type == "manual"
                else "paper_state"
                if h.halt_type == "auto"
                else "halt_file+paper_state"
            )
            halt_index[(domain, label)] = {
                "domain": domain,
                "label": label,
                "active": True,
                "source": source,
                "reason": h.reason,
                "halted_at": h.halted_at,
                "age_s": h.age_s,
            }

        # Build the kill_switches list: every paper-state strategy gets a row
        # (active=False if not in halt_index), plus any halt-only entries
        # that don't appear in paper_states (e.g. manual halt for a domain
        # that never ran paper).
        kill_switches: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str]] = set()
        for s in states:
            domain = s.get("domain", "?")
            label = s.get("label", s.get("version", "?"))
            key = (domain, label)
            if key in halt_index:
                kill_switches.append(halt_index[key])
            else:
                kill_switches.append(
                    {
                        "domain": domain,
                        "label": label,
                        "active": False,
                        "source": "paper_state",
                    }
                )
            seen_keys.add(key)

        for key, entry in halt_index.items():
            if key not in seen_keys:
                kill_switches.append(entry)

        kill_active = any(k["active"] for k in kill_switches)
        total_positions = sum(s.get("open_positions", 0) for s in states)

        return {
            "kill_switch_active": kill_active,
            "kill_switches": kill_switches,
            "total_open_positions": total_positions,
            "ipc_active": ipc.get("active_files", 0),
            "ipc_stale": ipc.get("stale_files", 0),
            "active_versions": [
                s.get("label", s["version"]) for s in states if s.get("open_positions", 0) > 0
            ],
        }

    # -- equities ------------------------------------------------------------

    def read_equities(self) -> dict[str, Any]:
        """Read equity portfolio state from paper state and analysis cache."""
        result: dict[str, Any] = {"holdings": [], "total_value_cents": 0, "pnl_cents": 0}
        paper_dir = self.project_root / "data" / "equities" / "paper"
        if not paper_dir.exists():
            return result

        state_file = paper_dir / "state.json"
        if state_file.exists():
            data = self._cached_read(state_file, self._parse_equities_state, "equities_state")
            if isinstance(data, dict):
                result["holdings"] = data.get("positions", [])
                result["total_value_cents"] = data.get("total_value_cents", 0)
                result["pnl_cents"] = data.get("pnl_cents", 0)

        return result

    @staticmethod
    def _parse_equities_state(path: Path | None) -> dict[str, Any]:
        if path is None or not path.is_file():
            return {}
        try:
            data: dict[str, Any] = json.loads(path.read_text())
            return data
        except (json.JSONDecodeError, OSError):
            return {}

    # -- execution quality ---------------------------------------------------

    def read_execution_quality(self) -> dict[str, Any]:
        """Aggregate execution quality metrics from trade logs and paper states.

        Returns signal/order/fill counts, fill rate, edge distribution,
        and risk breach breakdown.
        """
        trades = self.read_trade_log(limit=500)
        states = self.read_paper_states()

        signals = 0
        orders = 0
        fills = 0
        blocked = 0
        edges: list[float] = []
        filled_edges: list[float] = []
        breaches_by_layer: dict[str, int] = {}

        for t in trades:
            event = t.get("event", t.get("type", ""))
            if event == "signal":
                signals += 1
                edge = t.get("edge_cents", t.get("data", {}).get("edge_cents"))
                if edge is not None:
                    edges.append(float(edge))
            elif event in ("order", "order_placed"):
                orders += 1
            elif event in ("fill", "filled", "trade"):
                fills += 1
                edge = t.get("edge_cents", t.get("data", {}).get("edge_cents"))
                if edge is not None:
                    filled_edges.append(float(edge))
            elif event in ("risk_blocked", "blocked"):
                blocked += 1
                layer = t.get("layer", t.get("data", {}).get("layer", "unknown"))
                breaches_by_layer[layer] = breaches_by_layer.get(layer, 0) + 1

        # Fall back to paper state totals if trade log is sparse
        if orders == 0:
            for s in states:
                orders += s.get("order_count", 0)
                fills += s.get("fill_count", s.get("trade_count", 0))

        fill_rate = fills / orders if orders > 0 else 0.0
        avg_edge = sum(edges) / len(edges) if edges else 0.0
        avg_filled_edge = sum(filled_edges) / len(filled_edges) if filled_edges else 0.0
        zero_edge_pct = sum(1 for e in edges if e <= 0) / len(edges) * 100 if edges else 0.0

        return {
            "signals": signals,
            "orders": orders,
            "fills": fills,
            "blocked": blocked,
            "fill_rate": round(fill_rate, 4),
            "avg_edge_cents": round(avg_edge, 2),
            "avg_filled_edge_cents": round(avg_filled_edge, 2),
            "zero_edge_pct": round(zero_edge_pct, 1),
            "breaches_by_layer": breaches_by_layer,
            "edge_distribution": {
                "count": len(edges),
                "min": round(min(edges), 2) if edges else 0,
                "max": round(max(edges), 2) if edges else 0,
                "median": round(float(sorted(edges)[len(edges) // 2]), 2) if edges else 0,
            },
        }

    # -- allocation ----------------------------------------------------------

    def read_allocation(self) -> dict[str, Any]:
        """Read portfolio allocation state from allocation.json."""
        alloc_path = self.project_root / "data" / "allocation.json"
        if not alloc_path.exists():
            return {"configured": False}
        try:
            result: dict[str, Any] = self._cached_read(
                alloc_path,
                self._parse_allocation,
                "allocation",
            )
            return result
        except Exception:
            return {"configured": False}

    @staticmethod
    def _parse_allocation(path: Path | None) -> dict[str, Any]:
        if path is None or not path.is_file():
            return {"configured": False}
        try:
            data: dict[str, Any] = json.loads(path.read_text())
            data["configured"] = True
            return data
        except (json.JSONDecodeError, OSError):
            return {"configured": False}

    # -- overall status ------------------------------------------------------

    def read_status(self) -> dict[str, Any]:
        """Top-level system health summary (excludes deprecated versions)."""
        states = self.read_paper_states()
        ipc = self.read_ipc_status()
        models = self.read_model_registry()

        # Build deprecated set from model registry
        deprecated: set[str] = set()
        for m in models:
            if m.get("status") == "deprecated":
                mid = m.get("model_id", "")
                ver = mid.split("_", 1)[-1] if "_" in mid else ""
                if ver:
                    deprecated.add(ver)

        active = [s for s in states if s["version"] not in deprecated]
        # An unreadable book has no P&L, trade or position count (R1 fold-4 F2): the
        # totals are over the readable books and the payload names the rest.
        unreadable = [str(s.get("book")) for s in active if s.get("state_unreadable")]
        total_pnl = sum(s.get("total_pnl_cents", 0) for s in active)
        total_trades = sum(s.get("trade_count", 0) for s in active)
        total_positions = sum(s.get("open_positions", 0) for s in active)
        production_models = [m for m in models if m.get("status") == "production"]

        # Halts count — single source of truth shared with /api/portal/worklist.
        # Pre-2026-04-30 the header showed "HALTS 0" because this field was
        # absent from the response, while the worklist correctly listed each
        # halted domain. Audit caught the drift via dashboard/consistency.
        risk = self.read_risk_state()
        halts = sum(1 for k in (risk.get("kill_switches") or []) if k.get("active"))

        # Per-domain P&L breakdown
        by_domain: dict[str, dict[str, int]] = {}
        for s in active:
            d = s.get("domain", "unknown")
            if d not in by_domain:
                by_domain[d] = {"pnl_cents": 0, "trades": 0, "positions": 0}
            by_domain[d]["pnl_cents"] += s.get("total_pnl_cents", 0)
            by_domain[d]["trades"] += s.get("trade_count", 0)
            by_domain[d]["positions"] += s.get("open_positions", 0)

        return {
            "total_pnl_cents": total_pnl,
            "total_pnl_dollars": round(total_pnl / 100, 2),
            "total_trades": total_trades,
            "active_positions": total_positions,
            "halts": halts,
            "paper_versions": len(states),
            "unreadable_books": unreadable,
            "models_total": len(models),
            "models_production": len(production_models),
            "ipc_active": ipc.get("active_files", 0),
            "ipc_stale": ipc.get("stale_files", 0),
            "by_domain": by_domain,
            "timestamp": datetime.now(UTC).isoformat(),
        }

    # -- settlement calendar --------------------------------------------------

    def read_settlements(self) -> dict[str, Any]:
        """Extract upcoming settlement dates from all open positions."""
        states = self.read_paper_states()
        now = datetime.now(UTC)
        settlements: list[dict[str, Any]] = []

        for s in states:
            label = s.get("label", s.get("version", "?"))
            domain = s.get("domain", "?")
            positions = s.get("positions", {})
            pos_iter: Any
            if isinstance(positions, dict):
                pos_iter = positions.values()
            elif isinstance(positions, list):
                pos_iter = positions
            else:
                continue

            for pos in pos_iter:
                if not isinstance(pos, dict):
                    continue
                # Try multiple date field names
                settle_str = (
                    pos.get("settlement_date")
                    or pos.get("expiry")
                    or pos.get("expires_at")
                    or pos.get("expiration")
                )
                if not settle_str:
                    continue
                try:
                    dt = datetime.fromisoformat(settle_str)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=UTC)
                    days_until = (dt - now).total_seconds() / 86400
                    settlements.append(
                        {
                            "trader": label,
                            "domain": domain,
                            "contract": pos.get("ticker", pos.get("contract_id", "?")),
                            "side": pos.get("side", "?"),
                            "quantity": pos.get("quantity", 0),
                            "settlement_date": settle_str,
                            "days_until": round(days_until, 1),
                            "overdue": days_until < 0,
                        }
                    )
                except (ValueError, TypeError):
                    pass

        settlements.sort(key=lambda x: x["days_until"])
        overdue = sum(1 for s in settlements if s["overdue"])
        within_24h = sum(1 for s in settlements if 0 <= s["days_until"] < 1)
        within_7d = sum(1 for s in settlements if 0 <= s["days_until"] < 7)

        return {
            "settlements": settlements,
            "total": len(settlements),
            "overdue": overdue,
            "within_24h": within_24h,
            "within_7d": within_7d,
            "timestamp": now.isoformat(),
        }

    # -- process health ------------------------------------------------------

    def read_process_health(self) -> dict[str, Any]:
        """Check liveness of paper trading processes via PID files and state mtime."""
        data_dir = self.project_root / "data"
        processes: list[dict[str, Any]] = []

        states = self.read_paper_states()

        for s in states:
            entry: dict[str, Any] = {
                "label": s.get("label", s.get("version", "?")),
                "domain": s.get("domain", "unknown"),
                "state_age_s": s.get("state_age_s"),
                "alive": False,
                "pid": None,
            }

            # Try PID file: data/paper_{domain}_pid
            domain = s.get("domain", "")
            pid_path = data_dir / f"paper_{domain}_pid"
            if pid_path.is_file():
                try:
                    pid = int(pid_path.read_text().strip())
                    entry["pid"] = pid
                    entry["alive"] = Path(f"/proc/{pid}").is_dir()
                except (ValueError, OSError):
                    pass

            # Fallback: state file modified within 120s = likely alive
            if not entry["alive"] and entry["state_age_s"] is not None:
                entry["alive"] = entry["state_age_s"] < 120

            processes.append(entry)

        alive_count = sum(1 for p in processes if p["alive"])
        stale_count = sum(
            1 for p in processes if p.get("state_age_s") is not None and p["state_age_s"] > 600
        )
        kill_switched = sum(1 for s in states if s.get("kill_switch_active"))
        return {
            "processes": processes,
            "alive": alive_count,
            "total": len(processes),
            "stale_checkpoints": stale_count,
            "kill_switches_tripped": kill_switched,
        }

    # -- supervisor state ----------------------------------------------------

    def read_supervisor_state(self) -> dict[str, Any]:
        """Read supervisor state from data/supervisor_state.json."""
        path = self.project_root / "data" / "supervisor_state.json"
        result: dict[str, Any] = self._cached_read(path, self._parse_supervisor, "supervisor")
        return result

    @staticmethod
    def _parse_supervisor(path: Path | None) -> dict[str, Any]:
        if path is None or not path.is_file():
            return {"available": False}
        try:
            data: dict[str, Any] = json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            return {"available": False}
        data["available"] = True
        last_cycle = data.get("last_watch_cycle")
        if last_cycle:
            try:
                dt = datetime.fromisoformat(last_cycle)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=UTC)
                age_s = (datetime.now(UTC) - dt).total_seconds()
                data["cycle_age_s"] = round(age_s, 1)
                data["stale"] = age_s > 600  # >10 min = stale
            except (ValueError, TypeError):
                data["stale"] = True
        return data

    # -- data freshness ------------------------------------------------------

    def read_festina(self) -> dict[str, Any]:
        """Latest Festina run + staleness probe status (ADR-002).

        Returns a dashboard-friendly dict with:
          - enabled: bool (True if festina_runs table is reachable)
          - latest: dict or None (run_id, run_at, config_hash, n_tickers,
            n_sources, has_override, notes)
          - staleness: {is_stale, probe_error, message, age_days}
          - override_rate_30d: fraction of recent runs with non-empty
            operator_override (diagnostic — too-low = operator rubber-
            stamps; too-high = engine consistently wrong)

        Failures degrade to enabled=False with a `message` rather than
        raising — dashboard must never crash on a read.
        """
        result: dict[str, Any] = {"enabled": False}
        try:
            from sibyl.supervisor.festina_check import FestinaStalenessCheck
            from sibyl.trading.festina.repo import FestinaRunRepository
        except ImportError as exc:
            result["message"] = f"festina modules unavailable: {exc}"
            return result

        try:
            repo = FestinaRunRepository()
            latest = repo.get_latest()
        except Exception as exc:  # noqa: BLE001 — dashboard read must not crash
            result["message"] = f"festina_runs read failed: {exc}"
            return result

        result["enabled"] = True
        if latest is None:
            result["latest"] = None
            result["staleness"] = {
                "is_stale": True,
                "probe_error": False,
                "message": "no festina_runs rows yet",
            }
            result["override_rate_30d"] = None
            return result

        override = latest.get("operator_override") or {}
        result["latest"] = {
            "run_id": latest["run_id"],
            "run_at": latest["run_at"].isoformat()
            if hasattr(latest["run_at"], "isoformat")
            else str(latest["run_at"]),
            "config_hash": latest["config_hash"],
            "n_tickers": latest["n_tickers"],
            "n_sources": latest["n_sources"],
            "has_override": bool(override),
            "override_count": len(override),
            "notes": latest.get("notes", ""),
        }

        # Staleness via the probe.
        try:
            probe = FestinaStalenessCheck()
            report = probe.check()
            result["staleness"] = {
                "is_stale": report.is_stale,
                "probe_error": report.probe_error,
                "message": report.message,
                "age_days": round(report.age.total_seconds() / 86400, 2)
                if report.age is not None
                else None,
                "threshold_days": round(report.threshold.total_seconds() / 86400, 1),
            }
        except Exception as exc:  # noqa: BLE001
            # probe_error=True must render distinctly from "fresh" — if
            # the probe itself failed, we don't know if the data is
            # stale, and silently muting that masks DB outages from the
            # operator. Audit 2026-05-01.
            result["staleness"] = {
                "is_stale": False,
                "probe_error": True,
                "message": f"probe failed: {exc}",
                "age_days": None,
                "threshold_days": 10.0,
            }

        # Override rate across last 30 runs (proxy for "30 days" given weekly
        # cadence → ~4 runs/month; 30 runs covers ~7 months).
        try:
            with repo.db.get_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT operator_override
                        FROM festina_runs
                        ORDER BY run_at DESC
                        LIMIT 30
                        """
                    )
                    rows = cur.fetchall()
            if rows:
                non_empty = sum(1 for (ov,) in rows if ov and len(ov) > 0)
                result["override_rate_30d"] = round(non_empty / len(rows), 3)
            else:
                result["override_rate_30d"] = None
        except Exception as exc:  # noqa: BLE001
            logging.getLogger("sibyl.dashboard").warning("override_rate_30d query failed: %s", exc)
            result["override_rate_30d"] = None

        return result

    def read_data_freshness(self) -> dict[str, Any]:
        """Check mtime of key data files for staleness.

        Each source carries:
          * ``threshold_s`` — full stale cutoff (per _DATA_SOURCES tuple).
          * ``warn_threshold_s`` — 75% of threshold; the amber-warning
            band. Was previously hardcoded 1800s in the live-page JS,
            which falsely flagged weekly-cadence sources (UW Seasonality,
            FMP Extended) as warn after 30 minutes. Audit 2026-05-01.
          * ``cadence_label`` — "minute" / "hourly" / "daily" / "weekly"
            derived from threshold_s, so the operator sees "this is
            weekly cadence" inline rather than guessing.
        """
        sources: list[dict[str, Any]] = []
        for name, rel_path, threshold_s, responsible_unit in _DATA_SOURCES:
            p = self.project_root / rel_path
            entry: dict[str, Any] = {
                "name": name,
                "path": rel_path,
                "threshold_s": threshold_s,
                "warn_threshold_s": int(threshold_s * 0.75),
                "cadence_label": _cadence_label(threshold_s),
                # Audit R-MARKET-1: name the systemd unit responsible for
                # writing this file so the operator can jump straight to
                # `journalctl -u <unit>` from a stale row instead of
                # grepping deploy/systemd*/ to find the writer.
                "responsible_unit": responsible_unit,
            }
            if p.is_file():
                # For per-ticker canary files (AAPL.parquet pattern), use the
                # newest sibling's mtime instead of AAPL specifically. The
                # 2026-05-14 follow-up to the 2026-05-13 outage found that
                # ingest rate-limits caused AAPL to skip while TOL/VTR/WMS/WRB
                # refreshed — panel went red despite ingest working. The panel
                # should answer "did the ingest run at all" (ground truth =
                # newest mtime in the dir), not "is this one specific ticker
                # refreshed" (brittle to ticker-order rate-limit truncation).
                mtime = p.stat().st_mtime
                if p.name == "AAPL.parquet":
                    siblings = list(p.parent.glob("*.parquet"))
                    if siblings:
                        mtime = max(s.stat().st_mtime for s in siblings)
                # Event-driven sparse sources (uw_analysts, sec_8k, sec_13d,
                # uw_insider) can have all tickers go silent for days while
                # the ingest is healthy — the parquet contents are still
                # valid, just no newer events to update them with. The
                # ingest writes a `.last_check` JSON sidecar after each run
                # regardless of per-ticker write count. Take the max of the
                # canary mtime and the sidecar mtime so "ingest ran today"
                # counts toward freshness even when no per-ticker file was
                # rewritten. Backwards-compatible: no sidecar → just use
                # the canary mtime, behavior unchanged.
                last_check = p.parent / ".last_check"
                sidecar_payload: dict[str, Any] | None = None
                if last_check.is_file():
                    try:
                        mtime = max(mtime, last_check.stat().st_mtime)
                    except OSError:
                        pass
                    # Audit R-P2-5: parse the sidecar contents to detect
                    # the writer-empty state — writer ran recently but
                    # produced zero rows / zero tickers-with-signals. A
                    # silent partial outage that's invisible to the binary
                    # stale/fresh check today (age_s is fresh, contents
                    # are stale).
                    try:
                        sidecar_payload = json.loads(last_check.read_text())
                    except (OSError, json.JSONDecodeError):
                        sidecar_payload = None
                age_s = time.time() - mtime
                entry["exists"] = True
                entry["age_s"] = round(age_s, 1)
                # Keep the boolean consistent with `_freshness_state`'s
                # stale boundary so `stale_count`, `_severity` sort, and
                # the per-cell `state` field never disagree (audit
                # 2026-05-24 §2.1).
                entry["stale"] = age_s > threshold_s * STALE_GRACE_FACTOR
                entry["last_updated"] = datetime.fromtimestamp(mtime, tz=UTC).isoformat()
                entry["state"] = _freshness_state(
                    age_s=age_s,
                    threshold_s=threshold_s,
                    warn_threshold_s=entry["warn_threshold_s"],
                    sidecar=sidecar_payload,
                )
            else:
                entry["exists"] = False
                entry["age_s"] = None
                entry["stale"] = True
                entry["state"] = "missing"
            sources.append(entry)

        # Sort by severity so the operator scans top→bottom and sees
        # stale rows before fresh ones. Stable on cadence within a
        # severity bucket — preserves the curated ordering.
        def _severity(s: dict[str, Any]) -> int:
            if s.get("stale"):
                return 0  # stale first
            if (s.get("age_s") or 0) > s["warn_threshold_s"]:
                return 1  # warn second
            return 2  # fresh last

        sources.sort(key=_severity)
        stale_count = sum(1 for s in sources if s.get("stale"))
        warn_count = sum(
            1
            for s in sources
            if not s.get("stale") and (s.get("age_s") or 0) > s["warn_threshold_s"]
        )
        return {
            "sources": sources,
            "stale_count": stale_count,
            "warn_count": warn_count,
            "total": len(sources),
        }


# ---------------------------------------------------------------------------
# Metrics helpers
# ---------------------------------------------------------------------------


def _compute_metrics(
    equity_series: list[int | float], initial_equity: int | float
) -> dict[str, float | None]:
    """Compute Sharpe, Sortino, Calmar from equity series (cents).

    A non-finite sample raises ValueError here, so the book reads as unreadable
    with the same class on every Python: ``statistics.stdev`` raises AttributeError
    on NaN in 3.13.5 and ValueError in 3.13.12 (CI and the Mac differ).
    """
    if not all(math.isfinite(x) for x in equity_series):
        raise ValueError("non-finite equity in history")
    if len(equity_series) < 2:
        return {
            "sharpe": None,
            "sortino": None,
            "calmar": None,
            "max_drawdown_pct": None,
        }

    # Returns as fractions
    returns: list[float] = []
    for i in range(1, len(equity_series)):
        prev = equity_series[i - 1]
        if prev > 0:
            returns.append((equity_series[i] - prev) / prev)
        else:
            returns.append(0.0)

    if not returns:
        return {
            "sharpe": None,
            "sortino": None,
            "calmar": None,
            "max_drawdown_pct": None,
        }

    mean_r = statistics.mean(returns)
    std_r = statistics.stdev(returns) if len(returns) > 1 else 0.0

    # Sharpe (annualized assuming ~252 periods if daily, but we don't assume)
    sharpe = (mean_r / std_r) if std_r > 0 else None

    # Sortino — shared canonical form (MEDIUM-2): target downside deviation
    # with the full-N denominator, NOT the old negatives-only mean which
    # overstated the ratio and disagreed with the risk page. Un-annualized
    # here (periods_per_year=1.0) to match this card's un-annualized Sharpe
    # above; the risk page annualizes the SAME helper by √252. Returns None
    # (never Infinity) when there's no downside — RFC-8259-valid JSON, renders
    # as an em-dash (audit 2026-05-02 W3 H6).
    from sibyl.monitoring.return_stats import sortino_ratio

    sortino = sortino_ratio(returns, periods_per_year=1.0, min_obs=2)

    # Max drawdown
    peak = equity_series[0] if equity_series[0] > 0 else initial_equity
    max_dd = 0.0
    for eq in equity_series:
        if eq > peak:
            peak = eq
        dd = (peak - eq) / peak if peak > 0 else 0.0
        if dd > max_dd:
            max_dd = dd

    max_dd_pct = round(max_dd * 100, 2)

    # Calmar = mean return / max drawdown
    calmar = (mean_r / max_dd) if max_dd > 0 else None

    return {
        "sharpe": round(sharpe, 3) if sharpe is not None else None,
        "sortino": round(sortino, 3) if sortino is not None else None,
        "calmar": round(calmar, 3) if calmar is not None else None,
        "max_drawdown_pct": max_dd_pct,
    }


# ---------------------------------------------------------------------------
# Autopilot read helper
# ---------------------------------------------------------------------------


def _read_autopilot_state(reader: DashboardDataReader) -> dict[str, Any]:
    """Assemble the /api/autopilot payload.

    Reads the model registry for production + shadow per domain and
    scans ``data/audit_trail.jsonl`` for the most recent autopilot
    retrain / canary events.
    """
    from sibyl.models.registry import ModelRegistry

    # Audit 2026-05-02 D6: derive from the single ``_KNOWN_DOMAINS``
    # source of truth instead of redeclaring locally. Adding a domain
    # to ``_PAPER_STATE_REGISTRY`` (top of file) makes it appear here
    # automatically.
    registry = ModelRegistry()
    domains: dict[str, Any] = {}
    for d in _KNOWN_DOMAINS:
        prod = registry.get_production(d)
        shadow = registry.get_shadow_production(d)
        domains[d] = {
            "production": (
                {
                    "model_id": prod.model_id,
                    "version": prod.version,
                    "registered_at": prod.registered_at,
                    "metrics": prod.metrics,
                }
                if prod
                else None
            ),
            "shadow": (
                {
                    "model_id": shadow.model_id,
                    "version": shadow.version,
                    "registered_at": shadow.registered_at,
                    "metrics": shadow.metrics,
                }
                if shadow
                else None
            ),
            "last_retrain_at": None,
            "last_canary_at": None,
        }

    # Tail the audit trail for autopilot_* events.
    audit_path = reader.project_root / "data" / "audit_trail.jsonl"
    decisions: list[dict[str, Any]] = []
    if audit_path.is_file():
        try:
            # Read at most the last 10000 lines (cheap tail)
            with audit_path.open("r", encoding="utf-8") as fh:
                lines = fh.readlines()
            for line in lines[-10_000:]:
                line = line.strip()
                if not line:
                    continue
                try:
                    evt = json.loads(line)
                except json.JSONDecodeError:
                    continue
                kind = evt.get("event", "")
                if kind not in ("autopilot_retrain", "autopilot_canary"):
                    continue
                dom = evt.get("domain")
                ts = evt.get("ts") or evt.get("timestamp")
                if dom in domains and ts:
                    if kind == "autopilot_retrain":
                        domains[dom]["last_retrain_at"] = ts
                    else:
                        domains[dom]["last_canary_at"] = ts
                decisions.append(evt)
        except OSError:
            pass

    # Keep only the 5 most recent across all domains.
    decisions_sorted = sorted(
        decisions,
        key=lambda e: e.get("ts") or e.get("timestamp") or "",
        reverse=True,
    )[:5]

    return {"domains": domains, "decisions": decisions_sorted}


# ---------------------------------------------------------------------------
# FastAPI application
# ---------------------------------------------------------------------------


class SettlementToLiveBridge:
    """Adapter: SettlementBus → LiveEventBus.publish_sync.

    Audit 2026-05-02 CRITICAL C3 fix. CLAUDE.md described a settlement
    → /ws/live pipeline that didn't actually exist in code: LiveTrader
    accepted a plain SettlementBus, the dashboard's PgEventBus only
    fed AnomalyToTicketSubscriber (research tickets), nothing bridged
    into LiveEventBus. Operators got zero real-time fill notifications
    despite the Live page being built around that promise.

    This adapter implements the SettlementSubscriber protocol
    (`on_settlement(event)`) and forwards each event to LiveEventBus
    as a JSON-safe dict. Settlement events arrive on the PG listener
    thread (not in an asyncio context) so we use `publish_sync` which
    schedules on the captured loop.

    Best-effort: any failure (loop closed, queue full, serialization
    error) is swallowed so the publisher chain never breaks. Operators
    still have REST polling as fallback.
    """

    def __init__(self, live_bus: Any) -> None:
        self._live_bus = live_bus

    def on_settlement(self, event: Any) -> None:  # noqa: ANN401
        try:
            self._live_bus.publish_sync(
                {
                    "event": "settlement",
                    "contract_id": getattr(event, "contract_id", None),
                    "predicted_prob": getattr(event, "predicted_prob", None),
                    "outcome": getattr(event, "outcome", None),
                    "realized_pnl_cents": getattr(event, "realized_pnl_cents", None),
                    "side": getattr(event, "side", None),
                    "domain": getattr(event, "domain", None),
                    "settled_at": (
                        event.settled_at.isoformat()
                        if hasattr(event, "settled_at") and event.settled_at is not None
                        else None
                    ),
                }
            )
        except Exception:  # noqa: BLE001
            pass


async def _run_opportunities_refresh_loop(
    get_cache_fn: Callable[[], Any],
    *,
    initial_delay_s: float = 5.0,
    default_interval_s: int = 600,
    log: logging.Logger | None = None,
) -> None:
    """Periodically refresh the Sports opportunities cache.

    The Sports page reads a process-lifetime snapshot cache. Before this
    loop the cache was only warmed *once*, ~5s after startup — a long-lived
    dashboard then served an ever-staler snapshot until the operator clicked
    Refresh. This task warms the cache and then re-runs ``cache.refresh()``
    every ``stale_after_s`` seconds so a normal page visit always sees fresh
    data without a process restart.

    Each refresh is independently guarded: a scanner failure logs and the
    loop continues rather than dying (a dead loop would silently freeze the
    snapshot until the next restart). Runs until cancelled on lifespan
    shutdown — ``asyncio.CancelledError`` is a ``BaseException`` so it
    propagates past the ``except Exception`` guard and ends the coroutine.
    """
    log = log or logging.getLogger("sibyl.dashboard")
    # Small initial delay so warm-up doesn't contend with the rest of
    # startup for the event loop / external APIs.
    await asyncio.sleep(initial_delay_s)
    first = True
    while True:
        try:
            await get_cache_fn().refresh()
            log.info(
                "Sports opportunities cache %s",
                "warmed at startup" if first else "refreshed",
            )
        except Exception:  # noqa: BLE001 — a scanner failure must not kill the loop
            log.warning("Sports opportunities cache refresh failed", exc_info=True)
        first = False
        # Re-read each iteration so a cache rebuilt with a different
        # stale_after_s is honoured; fall back to the default if the cache
        # doesn't expose the attribute.
        interval = getattr(get_cache_fn(), "stale_after_s", default_interval_s)
        await asyncio.sleep(interval)


# ---------------------------------------------------------------------------
# Topbar push loop — server-timer-driven WebSocket push for NAV / day-P&L /
# halt count / worklist signature.
#
# WHY a periodic timer rather than a pure-event PgEventBus model:
#   The topbar reads state produced by *separate* systemd units (reconcile
#   process, risk engine, autopilot, festina). Those units do not call
#   LiveEventBus.publish() directly — they write files and DB rows. A
#   pure on-change model would need a PgEventBus LISTEN bridge for every
#   producer (NAV history table, kill_switches files, recommendations dir,
#   anomaly lessons, research_queue OPS_TICKETs), each carrying its own
#   schema version risk. The timer RE-READS the underlying state every ~7s
#   and therefore captures cross-process changes naturally, with a single
#   fixed latency budget (≤7s vs ≤5s poll-per-tab today).
#
# Throughput: one compute cycle (run in asyncio.to_thread so blocking file
# I/O and DB queries don't stall the event loop) fanned to all connected
# tabs via LiveEventBus.publish(), instead of N concurrent fetchJSON() calls
# from N open tabs.  Idle (no state change) ⇒ no WebSocket traffic at all.
#
# PgEventBus bridges (chat_actions, dispatch_tasks, settlement) remain and
# can be extended for sub-7s producers; topbar is intentionally not one
# of them (NAV drifts continuously, not event-driven).
# ---------------------------------------------------------------------------


def _compute_topbar_snapshot(reader: Any) -> dict[str, Any] | None:
    """Compute a topbar snapshot from cached/file state.

    Called via ``asyncio.to_thread()`` from ``_run_topbar_push_loop`` so
    that its blocking I/O (file read for halt count; psycopg2 DB query on
    NAV cache-miss) never stalls the event loop.  On a 7s push interval the
    ``_NAV_CACHE`` (10s TTL) is cold for ~50s of every 60s, so the DB-query
    cache-miss branch fires on the majority of iterations.  Running it in a
    thread keeps ``/ws/live`` responsive.  Returns ``None`` on total failure
    so the loop skips that iteration rather than publishing stale zeros.

    Fields:
      total_nav_cents  — integer, whole-book NAV in cents.
      day_pnl_cents    — integer, day P&L in cents.
      halt_count       — integer, the halt count of /api/portal/halts/active (the SAME
                         read and judgement, :func:`portal_routes._collect_active_halts`:
                         both venues, every row judged by C4, the copy trader's cutout
                         included); None when that set was not fully read or the read
                         raised (INC, #2582 fold-1: unknown, never "0").
      halts_known      — integer, the halts that WERE read (a known halt beside an unread
                         rest); 0 when the read raised.
      halt_unread_books — list of book keys whose halt state was not read (empty when
                         halt_count is an integer, or when the read raised).
      worklist_sig     — str, cheap content hash (count + top-item id/ts)
                         that lets the client detect worklist changes without
                         receiving the full payload.
    """
    from sibyl.monitoring.portal_routes import _NAV_CACHE, _WORKLIST_CACHE

    # ── NAV / day-P&L ────────────────────────────────────────────────────
    nav_cents: int = 0
    day_pnl_cents: int = 0
    # A paper book unreadable leaves the total short of it (R1 fold-4 F2): said.
    nav_partial = False
    try:
        # curve=False is the cheapest key; matches what the client requests
        # in the topbar fast-path (refreshTopbar uses curve=false).
        cached_nav = _NAV_CACHE.get((False, 168))
        if cached_nav is not None:
            nav_cents = int(cached_nav.get("total_nav_cents") or 0)
            day_pnl_cents = int(cached_nav.get("day_pnl_cents") or 0)
            nav_partial = bool(cached_nav.get("partial"))
        else:
            # Cache miss — compute via nav module (same path as the HTTP
            # endpoint minus the curve reconstruction).
            from sibyl.positions import nav as navmod

            try:
                states = reader.read_paper_states()
                read_failed = False
            except Exception:  # noqa: BLE001
                states = []
                read_failed = True  # no paper book was read: never a whole total
            snap = navmod.compute_snapshot(states)
            nav_cents = int(snap.total_nav_cents or 0)
            nav_partial = snap.partial or read_failed
            day_open = navmod.day_open_nav_cents()
            if day_open is not None and not nav_partial:
                day_pnl_cents = nav_cents - int(day_open)
            else:
                day_pnl_cents = int(snap.paper_day_pnl_cents or 0)
    except Exception:  # noqa: BLE001
        # Keep zeros (halt_count / worklist_sig are still useful), but never claim
        # them as a whole total (R1 fold-6, Kimi F1).
        nav_partial = True

    # ── Halt count ───────────────────────────────────────────────────────
    # #2582 fold-1: the push carries /halts/active's own judgement, so it can never say 0
    # where that read says unread (read_risk_state reads PAPER only and judges no row).
    halt_count: int | None = None  # unread until the halt set is read
    halts_known = 0
    halt_unread_books: list[str] = []
    try:
        from sibyl.monitoring.portal_routes import _collect_active_halts

        hs = _collect_active_halts(reader)
        halts_known = len(hs["halts"])
        if hs.get("available") is True and type(hs.get("count")) is int:
            halt_count = hs["count"]
        else:
            halt_unread_books = [str(b) for b in hs.get("unread_books") or []]
    except Exception:  # noqa: BLE001
        logger.debug("topbar push: halt set unread; halt_count unknown", exc_info=True)

    # ── Worklist signature ────────────────────────────────────────────────
    # Build a cheap change-detector from the cached worklist when available,
    # otherwise from the halt count alone (avoids a full worklist recompute
    # every 7s — the 30s TTL cache already serves that).
    worklist_sig: str = ""
    try:
        cached_wl = _WORKLIST_CACHE.get("v1")
        if cached_wl is not None:
            n = cached_wl.get("n_items", 0)
            items = cached_wl.get("items") or []
            top_id = ""
            if items:
                top = items[0]
                top_id = str(top.get("ts") or top.get("lesson_id") or top.get("ticket_id") or "")
            worklist_sig = f"{n}:{top_id}"
        else:
            # Fallback: use halt_count so a halt still triggers a worklist refetch
            worklist_sig = f"h{halt_count}"
    except Exception:  # noqa: BLE001
        worklist_sig = f"h{halt_count}"

    return {
        "total_nav_cents": nav_cents,
        "day_pnl_cents": day_pnl_cents,
        "nav_partial": nav_partial,
        "halt_count": halt_count,
        "halts_known": halts_known,
        "halt_unread_books": halt_unread_books,
        "worklist_sig": worklist_sig,
    }


async def _run_topbar_push_loop(
    get_bus_fn: Callable[[], Any],
    reader: Any,
    *,
    interval_s: float = 7.0,
    initial_delay_s: float = 3.0,
    log: logging.Logger | None = None,
) -> None:
    """Periodically push topbar state (NAV / day-P&L / halt count / worklist sig)
    to all connected /ws/live subscribers.

    Publishes ``{event:'topbar', total_nav_cents, day_pnl_cents, halt_count,
    worklist_sig}`` only when the snapshot CHANGES since the last publish,
    so idle tabs generate zero WebSocket traffic.

    Fail-soft: one bad iteration logs a debug warning and the loop continues.
    Runs until cancelled on lifespan shutdown (CancelledError is a BaseException
    and propagates past the except-Exception guard).
    """
    log = log or logging.getLogger("sibyl.dashboard")
    await asyncio.sleep(initial_delay_s)
    last_snap: dict[str, Any] | None = None
    while True:
        try:
            # Offload to a thread: _compute_topbar_snapshot does blocking
            # file I/O (risk-state) and, on NAV cache-miss (~50s of every
            # 60s with a 7s interval / 10s TTL), a synchronous psycopg2
            # query.  Running inline would stall /ws/live on every iteration
            # — the same ENDPOINT-01 problem W3-T2 fixed on the HTTP path.
            # One global compute fanned to all tabs is still far cheaper than
            # the old N-tabs × 5s polls, but it IS a real ~7s blocking call
            # that belongs off the event loop.
            snap = await asyncio.to_thread(_compute_topbar_snapshot, reader)
            if snap is not None and snap != last_snap:
                await get_bus_fn().publish({"event": "topbar", **snap})
                last_snap = snap
        except Exception:  # noqa: BLE001 — never kill the loop on one bad iteration
            log.debug("topbar push loop iteration failed", exc_info=True)
        await asyncio.sleep(interval_s)


def _parse_timer_status(text: str) -> dict[str, Any]:
    """Parse `systemctl status <unit>.timer` output into {timer_active, next_trigger}.

    Pure helper (no I/O) so the parsing contract is unit-testable. Two
    correctness traps it guards (2026-05-29 audit):

    * ``Active:`` — match the state's FIRST TOKEN exactly, never a substring.
      ``"active" in "Active: inactive (dead)"`` is True because "active" is a
      substring of "inactive", which green-washed a dead/disabled timer as
      ACTIVE on the markets page.
    * ``Trigger:`` — a dead/disabled timer prints ``Trigger: n/a``; normalize
      that (and ``-`` / empty) to ``None`` so the UI shows no-upcoming-fire
      rather than the literal "n/a".
    """
    result: dict[str, Any] = {}
    for line in text.split("\n"):
        if "Active:" in line:
            state = line.split("Active:", 1)[1].strip()  # "inactive (dead)" / "active (waiting)"
            result["timer_active"] = bool(state) and state.split()[0] == "active"
        if "Trigger:" in line:
            trigger = line.strip().split("Trigger:")[1].strip()
            result["next_trigger"] = None if trigger in ("n/a", "-", "") else trigger
    return result


# ``/api/trading`` is a *status* surface, but it shipped each book's FULL
# pnl_history — ~6.4 MB for 17 books (99.6% history; up to 10k minute-cadence
# samples each). The Live page fetches it twice per load (bootStats +
# bootTraders), so the transfer+JSON.parse occasionally overran the visual
# audit's 2 s networkidle window, leaving the ``live-traders`` widget body empty
# when the assertion sampled → chronic intermittent ok→warn alerts, and real
# Live-page latency for operators.
#
# The endpoint's only history consumers need two small facts, which we compute
# here (where the full history already lives) and ship as scalars instead of the
# bulk:
#   • ``last_pnl_ts``           — the latest sample's ts (Live book-age);
#   • ``day_open_equity_cents`` — equity at the NY-midnight (04:00 UTC) day
#                                 boundary, or None when it can't be witnessed
#                                 (no history / >36 h stale). The portal day-P&L
#                                 fallback sums ``equity_cents - day_open``.
# pnl_history is then dropped (shipped empty), shrinking the payload from
# ~6.4 MB to a few KB. Applied in the endpoint only — read_paper_states is
# untouched, so server-side drawdown/curve math and the dedicated nav/curve
# endpoints keep full history.
_DAY_BOUNDARY_HOUR_UTC = 4  # 00:00 America/New_York ≈ 04:00 UTC (matches portal.js)
_DAY_OPEN_STALENESS = timedelta(hours=36)


def _parse_pnl_ts(sample: Any) -> datetime | None:
    """A pnl_history sample's timestamp as an AWARE UTC datetime, by
    :func:`row_ts_epoch` (``ts`` or the Equities ``timestamp`` alias; numeric or ISO;
    tz-naive read as UTC), or None when it does not parse.

    R1 fold-3 MUST 3: ``fromisoformat`` read the digits of an epoch-ms ts as the
    basic-format NAIVE date 1792-01-01T10:00, and a tz-naive ISO stayed naive, so the
    day-open compared naive with aware and /api/trading 500'd."""
    t = row_ts_epoch(sample)
    return None if t is None else datetime.fromtimestamp(t, UTC)


def _day_open_equity_cents(pnl_history: list[dict[str, Any]], now: datetime) -> int | None:
    """Equity at the start of the current NY trading day, or None if it can't be
    witnessed. Faithful port of portal.js ``App.computeDayPnlCents`` per-book
    logic: the most-recent sample at-or-before the 04:00-UTC boundary (None if
    that sample is >36 h stale), else the first post-boundary sample
    (intraday-start), else None."""
    if not pnl_history:
        return None
    today_boundary = now.replace(hour=_DAY_BOUNDARY_HOUR_UTC, minute=0, second=0, microsecond=0)
    day_start = today_boundary if now >= today_boundary else today_boundary - timedelta(days=1)
    day_open = None
    for sample in reversed(pnl_history):
        t = _parse_pnl_ts(sample)
        if t is not None and t <= day_start:
            day_open = sample
            break
    if day_open is not None:
        t = _parse_pnl_ts(day_open)
        if t is not None and (day_start - t) > _DAY_OPEN_STALENESS:
            return None  # stale → can't witness today's movement; skip
        return day_open.get("equity_cents")
    for sample in pnl_history:  # no pre-boundary sample → book started intraday
        t = _parse_pnl_ts(sample)
        if t is not None and t > day_start:
            return sample.get("equity_cents")
    return None


def _summarize_trading_pnl_history(
    states: list[dict[str, Any]], now: datetime | None = None
) -> list[dict[str, Any]]:
    """Return ``states`` with each book's bulk ``pnl_history`` replaced by the two
    scalars the ``/api/trading`` consumers need (``last_pnl_ts`` +
    ``day_open_equity_cents``), and a value ledger's ``full_series`` (its whole NAV
    series, read only by the server's Wk / Mo) dropped (R1 fold-2). Never mutates the
    input dicts (read_paper_states is cached)."""
    if now is None:
        now = datetime.now(UTC)
    out: list[dict[str, Any]] = []
    for s in states:
        s = {k: v for k, v in s.items() if k != "full_series"}
        hist = s.get("pnl_history")
        if not isinstance(hist, list):
            out.append(s)
            continue
        # Parsed once, shown as UTC ISO (R1 fold-3 MUST 3): the raw value is never
        # shipped (a 401-digit int failed orjson; a naive ISO read in the browser's zone).
        last_ts = row_ts_iso(hist[-1]) if hist else None
        s = {
            **s,
            "pnl_history": [],
            "last_pnl_ts": last_ts,
            "day_open_equity_cents": _day_open_equity_cents(hist, now),
        }
        out.append(s)
    return out


def _read_trading_with_status(reader: DashboardDataReader) -> list[dict[str, Any]]:
    """Assemble the /api/trading payload — paper-state books cross-referenced
    with the model registry for status badges, then summarized to the two
    scalars the Live page consumers need.

    Extracted verbatim from the ``/api/trading`` route closure so the
    ``/api/portal/live`` composite can reuse the identical enrichment.
    """
    states = reader.read_paper_states()
    # Cross-reference with model registry for status badges
    models = reader.read_model_registry()
    model_status: dict[str, str] = {}
    by_model_id: dict[str, str] = {}
    domain_status: dict[str, str] = {}
    for m in models:
        mid = m.get("model_id", "")
        by_model_id[mid] = m.get("status", "")
        # crypto_v11 → v11
        version_key = mid.split("_", 1)[-1] if "_" in mid else ""
        if version_key:
            model_status[version_key] = m.get("status", "")
        d = m.get("domain", "")
        s = m.get("status", "")
        if d and s == "production":
            domain_status[d] = "production"
    for s in states:
        if s.get("challenger"):
            # A challenger is never "production": its own registry row's status if
            # it has one (a production row for a challenger book is a contradiction,
            # shown as "challenger"), never the domain's production fallback.
            own = by_model_id.get(s.get("book", "")) or by_model_id.get(s.get("version", ""))
            s["model_status"] = own if own and own != "production" else "challenger"
            continue
        status = model_status.get(s["version"], "unknown")
        if status == "unknown":
            status = domain_status.get(s.get("domain", ""), "unknown")
        s["model_status"] = status
    # Replace bulk pnl_history with the two scalars consumers actually need
    # (last_pnl_ts + day_open_equity_cents) so the Live page hydrates within
    # the visual audit's settle window — see _summarize_trading_pnl_history.
    return _summarize_trading_pnl_history(states)


def _read_portfolio_greeks(reader: DashboardDataReader) -> dict[str, Any]:
    """Assemble the /api/portfolio-greeks payload from the OCaml DX IPC file.

    Returns explicit staleness status instead of zero-filling on error —
    previously a zero-fill looked identical to a genuine flat book.

    Extracted verbatim from the ``/api/portfolio-greeks`` route closure so
    the ``/api/portal/live`` composite can reuse the identical read.
    """
    import time as _time

    from sibyl.monitoring.portal_routes import _safe_error

    greeks_path = reader.ipc_dir / "portfolio_greeks.json"
    if not greeks_path.is_file():
        return {
            "status": "missing",
            "net_delta": 0.0,
            "net_gamma": 0.0,
            "net_vega": 0.0,
            "net_theta": 0.0,
            "n_options_positions": 0,
            "n_equity_positions": 0,
            "updated_at": None,
        }
    age_s = _time.time() - greeks_path.stat().st_mtime
    try:
        data: dict[str, Any] = json.loads(greeks_path.read_text())
        data["status"] = "stale" if age_s > 120 else "fresh"
        data["age_s"] = age_s
        return data
    except Exception as exc:
        return {
            "status": "corrupt",
            "error": _safe_error(exc),
            "net_delta": 0.0,
            "net_gamma": 0.0,
            "net_vega": 0.0,
            "net_theta": 0.0,
            "n_options_positions": 0,
            "n_equity_positions": 0,
            "updated_at": None,
        }


def _read_ibkr_status() -> dict[str, Any]:
    """Assemble the /api/broker/ibkr/status payload — IBKR gateway
    connectivity snapshot read from the ``IbkrConnectivityMonitor`` state file.

    When the file is absent or stale, the broker is treated as ``unknown``
    rather than green — staleness here means the probe service itself is down.

    Extracted verbatim from the ``/api/broker/ibkr/status`` route closure so
    the ``/api/portal/live`` composite can reuse the identical read.
    """
    from sibyl.monitoring.ibkr_connectivity import (
        DEFAULT_STATE_PATH,
        IbkrConnectivityMonitor,
    )

    state_path = os.environ.get("IBKR_MONITOR_STATE_PATH", DEFAULT_STATE_PATH)
    snap = IbkrConnectivityMonitor.read_state_file(state_path)
    if snap is None:
        return {
            "state": "unknown",
            "reason": "state_file_missing",
            "state_path": state_path,
        }

    # Treat probes older than 3× the expected interval as stale.
    # Default interval is 60s, so 180s is the staleness threshold.
    staleness_threshold_s = float(os.environ.get("IBKR_MONITOR_STALE_S", "180"))
    last_probe_at = snap.get("last_probe_at")
    age_s: float | None = None
    if last_probe_at:
        try:
            last_probe_dt = datetime.fromisoformat(last_probe_at)
            age_s = (datetime.now(UTC) - last_probe_dt).total_seconds()
        except (TypeError, ValueError):
            age_s = None

    snap["age_s"] = age_s
    snap["staleness_threshold_s"] = staleness_threshold_s
    if age_s is not None and age_s > staleness_threshold_s:
        snap["state"] = "stale"

    # Down-duration: seconds since the last SUCCESSFUL probe, so the
    # panel can render "down 3d (3964 fails)" instead of a raw fails
    # counter the operator has to multiply by the probe interval
    # (dashboard audit 2026-06-09 finding 51). Computed after the
    # staleness override on purpose — a stale probe is also "not
    # green". None when green or when the probe has never succeeded.
    down_duration_s: float | None = None
    last_success_at = snap.get("last_success_at")
    if snap.get("state") != "green" and last_success_at:
        try:
            last_success_dt = datetime.fromisoformat(last_success_at)
            down_duration_s = (datetime.now(UTC) - last_success_dt).total_seconds()
        except (TypeError, ValueError):
            down_duration_s = None
    snap["down_duration_s"] = down_duration_s
    return snap


def create_app(project_root: Path | None = None) -> Any:
    """Factory — creates the dashboard FastAPI app.

    Returns a FastAPI instance. FastAPI is imported lazily to keep the
    module importable even without the dashboard extra installed.
    """
    import orjson
    from fastapi import FastAPI, Query
    from fastapi.responses import JSONResponse

    from sibyl.monitoring.auth import Role, require_role
    from sibyl.monitoring.portal_routes import _safe_error
    from sibyl.monitoring.risk_analytics import PortfolioRiskAnalyzer

    class _OrjsonResponse(JSONResponse):
        """In-repo orjson response class.

        Equivalent to the (now ``@deprecated`` in fastapi 0.137) ``ORJSONResponse``:
        same orjson speed, same ``NaN``/``Infinity`` → ``null`` coercion (orjson's
        default), and ``OPT_SERIALIZE_NUMPY`` for numpy scalars. Using our own
        subclass sheds the per-request ``FastAPIDeprecationWarning`` log flood that
        ``default_response_class=ORJSONResponse`` emitted on every JSON response.
        """

        media_type = "application/json"

        def render(self, content: Any) -> bytes:
            return orjson.dumps(
                content,
                option=orjson.OPT_NON_STR_KEYS | orjson.OPT_SERIALIZE_NUMPY,
            )

    if project_root is None:
        # Infer from package location: src/sibyl/monitoring → 3 levels up
        project_root = Path(__file__).resolve().parents[3]

    reader = DashboardDataReader(project_root)
    risk_analyzer = PortfolioRiskAnalyzer()

    # Lifespan replaces the deprecated @app.on_event handlers (audit
    # 2026-05-02 W3 H5). on_event was deprecated in FastAPI 0.93 and
    # will be removed; once that lands, ChatActionsListener and
    # AnomalyToTicketSubscriber would silently stop starting and the
    # only signal would be 'polling fallback with no warning'.
    #
    # The lifespan does both subscribers' setup (before yield) and
    # teardown (after yield). Each is best-effort: PG missing → log,
    # never block startup. Holder dict carries the PgEventBus across
    # the yield so shutdown can stop it cleanly.
    from contextlib import asynccontextmanager, suppress

    _anomaly_bus_holder: dict[str, Any] = {}
    _opportunities_task_holder: dict[str, Any] = {}
    _topbar_task_holder: dict[str, Any] = {}

    @asynccontextmanager
    async def _lifespan(_app: Any):  # noqa: ANN202
        # ── Startup ───────────────────────────────────────────────
        # Cross-process chat_actions fan-out (PG LISTEN). Migration 010
        # adds a trigger that pg_notify('chat_actions_changed') on every
        # chat_actions INSERT/UPDATE. Telegram-driven approvals (CLI
        # `sibyl chatops resolve` running in a subprocess) reach the
        # portal via this listener; without it, the only path is 30s
        # polling.
        try:
            import asyncio

            from sibyl.chat_ops.notify_listener import (
                ChatActionsListener,
                set_listener,
            )
            from sibyl.db import SibylDatabaseConfig
            from sibyl.monitoring.portal_routes import get_event_bus

            bus = get_event_bus()
            loop = asyncio.get_running_loop()
            password = SibylDatabaseConfig.from_env().password
            listener = ChatActionsListener(
                on_event=bus.publish_sync,
                loop=loop,
                password=password or None,
            )
            if listener.start():
                set_listener(listener)
                logging.getLogger("sibyl.dashboard").info(
                    "ChatActionsListener started (cross-process fan-out enabled)"
                )
        except Exception:  # noqa: BLE001 — never block app startup on this
            logging.getLogger("sibyl.dashboard").warning(
                "ChatActionsListener startup failed", exc_info=True
            )

        # Cross-process dispatch_tasks fan-out (PG LISTEN). Migration 019
        # adds a trigger that pg_notify('dispatch_tasks_changed') on every
        # dispatch_tasks INSERT/UPDATE. Worker-driven status transitions
        # (claim → in_progress → completed) reach the dashboard via this
        # listener; without it, the only path is polling.
        try:
            import asyncio

            from sibyl.db import SibylDatabaseConfig
            from sibyl.dispatch.notify_listener import DispatchTasksListener
            from sibyl.dispatch.notify_listener import set_listener as set_dispatch_listener
            from sibyl.monitoring.portal_routes import get_event_bus

            bus = get_event_bus()
            loop = asyncio.get_running_loop()
            password = SibylDatabaseConfig.from_env().password
            dispatch_listener = DispatchTasksListener(
                on_event=bus.publish_sync,
                loop=loop,
                password=password or None,
            )
            if dispatch_listener.start():
                set_dispatch_listener(dispatch_listener)
                logging.getLogger("sibyl.dashboard").info(
                    "DispatchTasksListener started (cross-process fan-out enabled)"
                )
        except Exception:  # noqa: BLE001 — never block app startup on this
            logging.getLogger("sibyl.dashboard").warning(
                "DispatchTasksListener startup failed", exc_info=True
            )

        # Anomaly → ticket auto-producer (self-improving flywheel). Subscribes
        # an AnomalyToTicketSubscriber to the in-process PgEventBus so settlement
        # losses (and, when wired, drift / flash crash / alpha decay / regime
        # change events) auto-enqueue research_queue tickets.
        #
        # ALSO bridges settlement events into LiveEventBus so the dashboard's
        # /ws/live stream receives real-time fill notifications (audit
        # 2026-05-02 CRITICAL C3 — the most consequential doc-vs-code drift).
        # Before this fix, the Live page polled REST endpoints every 30s and
        # CLAUDE.md's "settlement → /ws/live" pipeline existed only in docs.
        try:
            import asyncio

            from sibyl.db import SibylDatabaseConfig
            from sibyl.learning.anomaly_to_ticket import (
                AnomalyToTicketSubscriber,
                set_subscriber,
            )
            from sibyl.learning.pg_event_bus import PgEventBus
            from sibyl.monitoring.portal_routes import get_event_bus

            sub = AnomalyToTicketSubscriber()
            password = SibylDatabaseConfig.from_env().password
            pg_bus = PgEventBus(password=password or "")
            pg_bus.subscribe(sub)

            # Forward settlement events into LiveEventBus so /ws/live
            # subscribers see them. SettlementToLiveBridge is module-level
            # (above create_app) so tests can exercise it directly.
            pg_bus.subscribe(SettlementToLiveBridge(get_event_bus()))
            pg_bus.start(loop=asyncio.get_running_loop())
            set_subscriber(sub)
            _anomaly_bus_holder["bus"] = pg_bus
            logging.getLogger("sibyl.dashboard").info(
                "PgEventBus started: AnomalyToTicketSubscriber + "
                "SettlementToLiveBridge subscribed (real-time fills via /ws/live)"
            )
        except Exception:  # noqa: BLE001 — never block app startup on this
            logging.getLogger("sibyl.dashboard").warning(
                "AnomalyToTicketSubscriber startup failed", exc_info=True
            )

        # Warm the opportunities cache shortly after startup AND keep it
        # fresh with a periodic background refresh, so the Sports tab never
        # serves an indefinitely-stale snapshot on a long-lived process
        # (previously it only refreshed at boot). Fire and forget — never
        # blocks the app from accepting requests, and the operator can still
        # trigger a manual refresh from the UI. The loop body is self-guarded
        # (a scanner failure logs and the loop survives) and the task is
        # cancelled cleanly on shutdown below.
        try:
            from sibyl.monitoring.opportunities_endpoint import get_cache

            _opportunities_task_holder["task"] = asyncio.get_running_loop().create_task(
                _run_opportunities_refresh_loop(get_cache)
            )
        except Exception:  # noqa: BLE001
            pass

        # Topbar push: a single ~7s timer recomputes NAV / day-P&L / halt count /
        # worklist signature and pushes {event:'topbar',...} to every /ws/live
        # subscriber when the snapshot changes. Replaces per-tab 5s polling with
        # one server-side compute cycle fanned to all connected tabs. Fail-open:
        # the 60s client backstop poll keeps topbar correct if the task dies.
        try:
            from sibyl.monitoring.portal_routes import get_event_bus as _get_event_bus

            _topbar_task_holder["task"] = asyncio.get_running_loop().create_task(
                _run_topbar_push_loop(_get_event_bus, reader)
            )
            logging.getLogger("sibyl.dashboard").info(
                "Topbar push loop started (~7s timer, /ws/live fan-out)"
            )
        except Exception:  # noqa: BLE001
            logging.getLogger("sibyl.dashboard").warning(
                "Topbar push loop startup failed", exc_info=True
            )

        yield

        # ── Shutdown ──────────────────────────────────────────────
        try:
            from sibyl.chat_ops.notify_listener import (
                get_listener,
                set_listener,
            )

            listener = get_listener()
            if listener is not None:
                listener.stop()
                set_listener(None)
        except Exception:  # noqa: BLE001
            pass

        try:
            from sibyl.learning.anomaly_to_ticket import set_subscriber

            bus = _anomaly_bus_holder.pop("bus", None)
            if bus is not None and hasattr(bus, "stop"):
                bus.stop()
            set_subscriber(None)
        except Exception:  # noqa: BLE001
            pass

        # Stop the periodic opportunities-refresh loop. Cancel + await so the
        # task unwinds before the lifespan exits (no "Task was destroyed but
        # it is pending" warnings); CancelledError is expected and suppressed.
        try:
            task = _opportunities_task_holder.pop("task", None)
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        except Exception:  # noqa: BLE001
            pass

        # Stop the topbar push loop (mirrors opportunities pattern above).
        try:
            task = _topbar_task_holder.pop("task", None)
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        except Exception:  # noqa: BLE001
            pass

    app = FastAPI(
        title="Sibyl Ops Dashboard",
        description="Read-only view of Sibyl trading system state",
        version="0.3.0",
        lifespan=_lifespan,
        default_response_class=_OrjsonResponse,
    )

    # -- Bearer token auth middleware (fail-closed) --------------------------
    #
    # The dashboard is reachable at sibyl.oldham.io via Cloudflare Tunnel.
    # Prior behavior: if SIBYL_DASHBOARD_TOKEN was unset the middleware
    # returned call_next() unconditionally — effectively world-readable API
    # (trading/allocation/festina). A restart after an env reset could
    # silently strip auth. Explicit opt-out via SIBYL_DASHBOARD_AUTH=off is
    # the only way to run without a token; absent both signals, we refuse
    # all non-health requests with 503.
    #
    # NOTE on the two auth layers (audit 2026-05-02 W7 F3):
    #   1. THIS Bearer middleware (Authorization: Bearer <token>) — opted
    #      out by SIBYL_DASHBOARD_AUTH=off
    #   2. The role-based check in `auth.py:require_role` (X-API-Key
    #      header or ?api_key=) — opted out by SIBYL_AUTH_DISABLED=1
    # Tests bypass both: SIBYL_DASHBOARD_AUTH=off + SIBYL_AUTH_DISABLED=1.
    # Production must opt out NEITHER.

    # Strip whitespace at config-load (audit 2026-05-02 W2 M6 defense-in-depth).
    # An operator-side typo putting leading/trailing whitespace into the env
    # var would create a comparison gap (e.g. configured token = " TOKEN",
    # `Bearer  TOKEN` with double space matches " TOKEN"). Strip on both
    # sides closes this even if the operator misconfigures.
    _dashboard_token = os.environ.get("SIBYL_DASHBOARD_TOKEN", "").strip()
    _auth_opt_out = os.environ.get("SIBYL_DASHBOARD_AUTH", "").lower() == "off"
    # Exempt: "/health" for Cloudflare/systemd probes, "/metrics" for the
    # localhost Prometheus scrape, "/api/status" for liveness checks
    # (route-level require_role(Role.PUBLIC) — was previously blocked by
    # this middleware before the role check ever ran; audit 2026-05-02 M9
    # caught the drift). Everything else still requires Bearer.
    #
    # Phase F (Apr 2026): the HTML surface comes back as the Bloomberg-
    # density Ops Portal at "/", with assets under "/static/". Cloudflare
    # Access gates the public hostname, so the bearer middleware is
    # redundant for the static shell — exempt the HTML and the static
    # asset prefix so a browser tab can render without baking an API key
    # into JS. The /api/* and /pages/* endpoints still pass through the
    # role-based dependency in require_role().
    _AUTH_EXEMPT_PATHS = {"/health", "/metrics", "/api/status", "/", "/index.html"}
    # /grafana/* is gated by the proxy's own require_role(ANALYST) — exempt
    # from the legacy Bearer middleware so iframes (which can't set custom
    # headers) reach the proxy's `?api_key=` query-param fallback. /ws/live
    # similarly hand-checks X-API-Key; HTTP middleware never runs on WS.
    # /health/* subpaths (Tier-2 audit IR #3, 2026-05-21) hold no
    # sensitive data — only PASS/FAIL summaries — so external watchers
    # (Cloudflare healthcheck, UptimeRobot) can ping them unauthenticated.
    _AUTH_EXEMPT_PREFIXES = ("/static/", "/grafana/", "/ws/", "/health/")

    if not _dashboard_token and not _auth_opt_out:
        logging.getLogger("sibyl.dashboard").error(
            "SIBYL_DASHBOARD_TOKEN not set — dashboard will REFUSE all non-health "
            "requests with 503. Set SIBYL_DASHBOARD_TOKEN (preferred) or "
            "SIBYL_DASHBOARD_AUTH=off (explicit opt-out, dev only)."
        )

    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.requests import Request
    from starlette.responses import JSONResponse

    class _BearerAuthMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next):  # type: ignore[override]
            path = request.url.path
            if path in _AUTH_EXEMPT_PATHS:
                return await call_next(request)
            if any(path.startswith(p) for p in _AUTH_EXEMPT_PREFIXES):
                return await call_next(request)
            if not _dashboard_token:
                if _auth_opt_out:
                    return await call_next(request)
                # Fail-closed: no token configured and no explicit opt-out.
                return JSONResponse(
                    {"detail": "Dashboard auth not configured. Set SIBYL_DASHBOARD_TOKEN."},
                    status_code=503,
                )
            auth_header = request.headers.get("authorization", "")
            if not auth_header.startswith("Bearer "):
                return JSONResponse(
                    {"detail": "Missing or malformed Authorization header"},
                    status_code=401,
                )
            import hmac as _hmac

            token = auth_header[7:]  # strip "Bearer "
            if not _hmac.compare_digest(token, _dashboard_token):
                return JSONResponse(
                    {"detail": "Invalid bearer token"},
                    status_code=401,
                )
            return await call_next(request)

    app.add_middleware(_BearerAuthMiddleware)

    # -- Handler-error counter (audit R-P2-4) -------------------------------
    # Mounts BEFORE the route handlers so uncaught exceptions land in the
    # per-section counter. The complementary "caught and swallowed"
    # exception path is instrumented inside ``_safe_error()`` directly,
    # so both flavours of handler failure surface in the Live page widget.
    from sibyl.monitoring.middleware.handler_errors import HandlerErrorCountMiddleware

    app.add_middleware(HandlerErrorCountMiddleware)

    # -- CSP + security headers ---------------------------------------------
    # The portal serves static JS that holds the operator's API key in
    # localStorage. A successful XSS would let an attacker exfil it. CSP
    # `script-src 'self'` is our primary defense (no inline scripts, no
    # third-party). frame-ancestors locks down clickjacking. The
    # script-src-elem 'self' 'unsafe-inline' is loosened slightly because
    # the dashboard ships small inline JSON-LD-ish blocks; tighten if
    # those get migrated to external files.
    # B3 stale-while-revalidate ALLOWLIST — only heavy, non-safety-critical
    # read endpoints. The 168h NAV curve is 173KB and re-fetched on every 30s
    # poll; measurement-health / trades are slow DB/tape reads. All tolerate a
    # few seconds of staleness. Deliberately EXCLUDES the live composite, halts,
    # risk and gate endpoints (kill-switch / halt state, re-fetched by the WS
    # handler) so safety state is never served stale.
    #
    # EXACT paths (not prefixes): ``request.url.path`` excludes the query string,
    # so query-param variants (?window_h=168, ?curve=false, ?limit=) still match,
    # while a future freshness-sensitive sibling like ``/api/trades/{id}/status``
    # or ``/api/trades-summary`` can NEVER silently inherit SWR.
    _SWR_API_PATHS = frozenset(
        {
            "/api/portal/portfolio/nav",
            "/api/portal/measurement-health",
            "/api/trades",
        }
    )

    class _SecurityHeadersMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next):  # type: ignore[override]
            response = await call_next(request)
            # Cloudflare automatically injects a Web Analytics beacon
            # (static.cloudflareinsights.com) on every response when the
            # tunnel is enabled. Without an allowlist, every page logs
            # 5 console errors (CSP block + 4 retries). Whitelist the
            # exact host — first-party scripts on portal origin still
            # require self.
            # Audit 2026-05-02 C1: ``'unsafe-inline'`` removed from
            # script-src; replaced with the per-process nonce that the
            # shell + page-fragment HTML stamp on every <script> tag.
            # Style-src keeps unsafe-inline because the dashboard's
            # rendered widget code uses ``el.style.cssText`` heavily;
            # tightening that requires extracting all inline styles.
            response.headers.setdefault(
                "Content-Security-Policy",
                "default-src 'self'; "
                f"script-src 'self' 'nonce-{CSP_NONCE}' "
                "https://static.cloudflareinsights.com; "
                "style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; "
                "connect-src 'self' wss: https:; "
                "frame-src 'self' https://sibyl.oldham.io; "
                "frame-ancestors 'self' https://sibyl.oldham.io; "
                "object-src 'none'; "
                "base-uri 'self'",
            )
            response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
            response.headers.setdefault("X-Content-Type-Options", "nosniff")
            response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
            # W3-T1 ORIGIN-02: content-fingerprinted cache strategy.
            #
            # DEPLOY-SAFETY GUARANTEE (why this doesn't break deploys):
            # The shell (``/``) is NEVER cached — it always re-fetches from
            # origin and re-renders with the current content-hash fingerprints.
            # When a static file changes, its SHA-256 hash changes → the shell
            # emits a NEW ``?v=<hash>`` URL → browsers and Cloudflare see a
            # cache miss → fresh asset fetched.  The old immutable URL at the
            # old ``?v=`` suffix is simply never requested again.  This is the
            # standard fingerprint-bust pattern; it fully preserves the
            # freshness guarantee of the original ``no-cache`` approach at
            # zero per-asset round-trips for unchanged files.
            #
            # CLOUDFLARE NOTE: CF's default cache key includes the query string
            # for static assets, so ``?v=<hash>`` is a valid edge cache buster.
            path = request.url.path
            if path.startswith("/static/"):
                # Static assets are fingerprinted by _stamp_static_fingerprints()
                # in _read_index_html().  The ?v= suffix is content-derived and
                # stable, so the response at that URL is immutable for its
                # lifetime.  Cache for one year at the edge and in browsers.
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            elif path == "/" or path.startswith("/pages/"):
                # The shell and page fragments are the BUST POINTS — must
                # always be fresh so the browser picks up new asset hashes.
                response.headers["Cache-Control"] = "no-cache, must-revalidate"
            elif request.method == "GET" and response.status_code < 400 and path in _SWR_API_PATHS:
                # B3 stale-while-revalidate — HEAVY, NON-SAFETY-CRITICAL reads
                # only (see _SWR_API_PREFIXES). The user's OWN browser serves a
                # reload / SPA-nav / 30s-poll from cache within the window while
                # revalidating in the background, turning a cold ~2s tunnel
                # round-trip into a cache hit.
                #
                # Deliberately an ALLOWLIST, not a blanket /api/ rule: the live
                # composite, halts, risk and gate endpoints carry kill-switch /
                # halt state and are re-fetched by the ``kill_switch_change`` WS
                # handler, so they must never serve stale — they are excluded and
                # stay fresh. ``private`` (browser-only, never CF/shared proxies —
                # auth-gated data), GET-only (no mutating route — all are POST),
                # ``status_code < 400`` (never cache a transient 5xx), and
                # ``setdefault`` so a handler's own Cache-Control still wins.
                response.headers.setdefault(
                    "Cache-Control", "private, max-age=10, stale-while-revalidate=60"
                )
            return response

    app.add_middleware(_SecurityHeadersMiddleware)

    # -- CSRF double-submit (audit 2026-05-02 M1) ----------------------------
    #
    # ADMIN endpoints (halt-strategy, clear-killswitch, approve-rec,
    # workspace mutations, chatops actions) previously relied entirely on
    # SameSite=Strict cookies for CSRF protection. SameSite is good as
    # defense-in-depth but not sufficient on its own — older browser
    # clients, certain mobile webviews, and some proxy edge cases bypass
    # it. The standard fix is the double-submit cookie pattern: server
    # sets a non-HttpOnly cookie containing a random token; the client
    # echoes its value in a custom header on every mutating request; the
    # server compares the two using ``hmac.compare_digest``.
    #
    # We don't add server-side state — the cookie IS the source of truth
    # (a CSRF attacker on a different origin can't read or set this
    # cookie under SameSite=Strict, so they can't satisfy the header
    # check). The token is rotated per process (CSP nonce mechanism)
    # to bound the window if a token leaks via XSS. /api/* paths
    # require the header; static assets, the shell, /health, /metrics,
    # /grafana/* and /ws/* are exempt because they don't mutate state.
    _CSRF_COOKIE_NAME = "sibyl-csrf"
    _CSRF_HEADER_NAME = "X-CSRF-Token"
    _CSRF_MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
    _CSRF_EXEMPT_PREFIXES = ("/static/", "/grafana/", "/ws/", "/health/")
    _CSRF_EXEMPT_PATHS = {"/health", "/metrics", "/api/status"}
    # The first request from a fresh client has no cookie yet — we set it
    # on the response, so the SUBSEQUENT mutating call carries it. To
    # avoid bootstrapping pain, mutating calls without a cookie at all
    # (typical first-load) are denied with a clear 'csrf_required' error
    # message; the front-end retries after issuing a non-mutating GET.
    _CSRF_TOKEN = secrets.token_urlsafe(32)

    class _CsrfMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next):  # type: ignore[override]
            import hmac as _hmac

            path = request.url.path
            method = request.method.upper()

            needs_check = (
                method in _CSRF_MUTATING_METHODS
                and path not in _CSRF_EXEMPT_PATHS
                and not any(path.startswith(p) for p in _CSRF_EXEMPT_PREFIXES)
                # Disabled when bearer-token middleware is also disabled
                # so unit-test fixtures with SIBYL_AUTH_DISABLED=1 don't
                # need to plumb CSRF tokens through every mutating call.
                and not _auth_opt_out
            )

            if needs_check:
                cookie_token = request.cookies.get(_CSRF_COOKIE_NAME) or ""
                header_token = request.headers.get(_CSRF_HEADER_NAME) or ""
                if (
                    not cookie_token
                    or not header_token
                    or not _hmac.compare_digest(cookie_token, header_token)
                ):
                    return JSONResponse(
                        {
                            "detail": (
                                f"csrf_required: missing or mismatched {_CSRF_HEADER_NAME} header"
                            )
                        },
                        status_code=403,
                    )

            response = await call_next(request)
            # (Re-)set the cookie so a fresh client picks it up on its first
            # non-static GET (the shell / a page / an API read). Idempotent:
            # a duplicate Set-Cookie with the same value is a browser no-op.
            #
            # But NEVER attach it to /static/ responses: Cloudflare refuses to
            # edge-cache any response carrying a Set-Cookie header (it assumes
            # per-user state), so this one cookie was single-handedly forcing
            # cf-cache-status: BYPASS on every immutable, fingerprinted asset.
            # Static assets never need the token (only mutating XHRs echo it,
            # and the client already holds it from the shell), so skipping them
            # unblocks edge caching with zero CSRF impact.
            if not path.startswith("/static/"):
                response.set_cookie(
                    key=_CSRF_COOKIE_NAME,
                    value=_CSRF_TOKEN,
                    httponly=False,  # JS must read it to echo as header
                    samesite="strict",
                    secure=False,  # local dev is HTTP; CF Tunnel handles HTTPS
                    path="/",
                )
            return response

    app.add_middleware(_CsrfMiddleware)

    # -- GZip compression (outermost layer) ----------------------------------
    # Registered last so it wraps all other middleware on the response path
    # (Starlette processes add_middleware() in reverse order — the last
    # registered is the first to execute on the way in, and the first to
    # compress the response on the way out). Skips WebSocket scopes
    # automatically, so /ws/live is unaffected. minimum_size=500 avoids
    # compressing tiny responses where overhead exceeds the win.
    from starlette.middleware.gzip import GZipMiddleware

    app.add_middleware(GZipMiddleware, minimum_size=500)

    # -- Health endpoint (exempt from auth) ----------------------------------

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/metrics")
    async def metrics() -> Any:
        """Prometheus exposition endpoint (T2.1).

        Exempt from bearer auth — Prometheus scrapes from localhost.
        Never crashes: failed data sources produce omitted series rather
        than a 500.
        """
        from starlette.responses import Response

        from sibyl.monitoring.metrics import render_metrics

        body, content_type = render_metrics(reader, project_root)
        return Response(content=body, media_type=content_type)

    # -- Ops Portal shell + static assets (Phase F) ---------------------------
    #
    # Bloomberg-density single-page portal. The shell HTML is server-rendered
    # at "/" (auth-exempt — Cloudflare Access does access control at the edge);
    # individual page fragments live under "/pages/<name>" and require
    # ANALYST role via portal_routes.build_router. Static CSS/JS is mounted
    # at "/static" so the relative imports in the shell resolve.
    try:
        from fastapi.responses import HTMLResponse
        from fastapi.staticfiles import StaticFiles

        from sibyl.monitoring.portal_routes import (
            PORTAL_DIR,
            _read_index_html,
        )
        from sibyl.monitoring.portal_routes import (
            build_router as _build_portal_router,
        )
        from sibyl.monitoring.portal_routes import (
            register_ws_routes as _register_portal_ws,
        )

        @app.get("/", response_class=HTMLResponse)
        async def portal_index() -> Any:
            """Serve the portal shell. Auth-exempt — gate via Cloudflare Access."""
            return HTMLResponse(content=_read_index_html())

        if PORTAL_DIR.is_dir():
            app.mount(
                "/static",
                StaticFiles(directory=str(PORTAL_DIR), check_dir=False),
                name="static",
            )
        app.include_router(_build_portal_router(project_root=project_root))
        _register_portal_ws(app)
    except ImportError as _exc:
        logger.warning("portal_routes not available: %s", _exc)

    # Mount Grafana reverse proxy at /grafana/* — lets the portal embed
    # Grafana panels via same-origin iframes (Cloudflare Access cookie covers
    # both surfaces). Falls back gracefully if the proxy module isn't importable.
    try:
        from sibyl.monitoring.portal_grafana_proxy import GrafanaProxyRouter

        app.include_router(GrafanaProxyRouter(), prefix="/grafana")
    except ImportError as _exc:
        logger.warning("portal_grafana_proxy not available: %s", _exc)

    # -- RBAC-protected endpoints -----------------------------------------------
    # PUBLIC: /health (above), /api/status
    # ANALYST: all data-read endpoints
    # ADMIN: config changes, kill switch (future)

    @app.get("/api/status")
    async def api_status(_role: Role = require_role(Role.PUBLIC)) -> dict[str, Any]:
        return reader.read_status()

    @app.get("/api/strategies")
    async def api_strategies(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Comprehensive per-strategy view (replaced 2026-04-30).

        Pre-replacement this endpoint sourced from
        ``strategy_attribution.compute_attribution`` which only returns
        strategies that have ``n_filled >= 1`` — every paper-only or
        not-yet-filled strategy was invisible. The Strategies / Settings
        / Live pages all rendered "1 row" while ~25 strategies were
        actually configured.

        Replacement aggregates four sources of "running strategy":

          1. Every live book of the book table (``books.enumerate_books``,
             both venues; B1), with or without state: numbers from
             ``reader.read_paper_states()`` (ledger-first per #811 — equities
             horizon rows come from the value ledgers, not the ADR-013
             residual stubs), the book's venue / challenger / halt_note, and
             the halted flag (strategy_kill_switch.is_halted on the book key).
             Retired books and retired attribution rows go to ``retired``.
          2. Festina (ADR-002 production strategy) — pulled from the
             latest ``festina_runs`` row + ``/api/risk`` halt state.
          3. Filled strategies from strategy_attribution — preserves
             the rolling P&L + Sharpe attribution for any strategy
             that's actually traded.
          4. Strategy keys with explicit halt files on disk (manual
             halt that hasn't fired any paper book or fill).

        Each row carries a ``source`` tag so the frontend can rank /
        differentiate origin: ``paper_book``, ``festina``, ``attributed``,
        ``halted_only``.
        """
        try:
            from sibyl.monitoring.recommendations import RecommendationQueue
            from sibyl.monitoring.strategy_attribution import compute_attribution
            from sibyl.monitoring.strategy_kill_switch import is_halted

            seen: dict[str, dict[str, Any]] = {}

            retired: list[dict[str, Any]] = []

            # 1. Filled / attributed strategies — preserves rolling P&L. A retired
            # strategy's rows (books.RETIRED_ATTRIBUTION: its writer no longer runs) go
            # to the Retired group, never ARMED.
            try:
                q = RecommendationQueue()
                rollups = compute_attribution(queue=q)
                for s in rollups.values():
                    row = s.to_dict()
                    row["source"] = "attributed"
                    if row["strategy"] in RETIRED_ATTRIBUTION:
                        retired.append(
                            {**row, "halted": False, "retired": True, "state": "RETIRED"}
                        )
                        continue
                    row["halted"] = is_halted(s.strategy)
                    seen[row["strategy"]] = row
            except Exception:
                pass

            # 2. Every live book of the book table (B1, sibyl.monitoring.books), both
            # venues: one row each, with or without a state file, so a running book is
            # never silently absent (NFL's config sets no checkpoint). Its numbers come
            # from read_paper_states (ledger-first per #811), never a filename glob.
            try:
                states = {
                    st["book"]: st
                    for st in reader.read_paper_states(venues=(PAPER, BROKER_PAPER))
                    if st.get("book")
                }
                for book in enumerate_books():
                    key = book.strategy
                    if key in seen:
                        continue
                    state = states.get(book.key)
                    # HALTED is the book's OWN kill switch (its state's latch, in each
                    # writer's shape), TRI-STATE (fold-2 MUST 5): kill_switch_status is
                    # HALTED / ARMED / unknown / "no kill switch", never ARMED for a
                    # latch the file does not carry. A portal halt file is shown as
                    # present, never as a halt: no book's trader reads it (B1 fold).
                    portal_file = is_halted(key) or is_halted(book.key)
                    dq = dq_halt_detail(book, reader.project_root)
                    book_row: dict[str, Any] = {
                        "strategy": key,
                        "domain": book.key,
                        "label": book.label,
                        "book_domain": book.domain,
                        "venue": book.venue,
                        "challenger": book.challenger,
                        "halt_note": book.halt_note,
                        "portal_halt_file": portal_file,
                        "portal_halt_note": PORTAL_FILE_NOTE if portal_file else None,
                        # The data-quality halt this book's trader reads: "enforced",
                        # "logged only", "unknown", or None (it reads none), with its
                        # basis ("per the committed unit") or why it is unknown.
                        "dq_halt": dq[0],
                        "dq_halt_note": dq[1],
                        "n_pending": 0,
                        "n_rejected": 0,
                        # Paper books don't track rolling 7d/30d realized PnL — null
                        # renders "—" instead of a fake $0.00 (2026-04-30 audit #5).
                        "realized_7d_cents": None,
                        "realized_30d_cents": None,
                        "sharpe_7d": None,
                        "sharpe_30d": None,
                        "sharpe_90d": None,
                        "last_fill_at": "",
                        "source": "paper_book",
                    }
                    if state is None:
                        # No state: only a value ledger's latch is still readable (its
                        # LiveTrader's checkpoint): "latched (no data)".
                        try:
                            latch = own_latch(book, reader.project_root / "data", None)
                        except LatchUnreadable:
                            # Unknown (#2589); one book's checkpoint never empties the
                            # whole book table.
                            latch = None
                        book_row.update(
                            {
                                "state": NO_CHECKPOINT
                                if book.state_file is None
                                else NO_STATE_FILE,
                                "n_filled": None,
                                "total_realized_cents": None,
                                "realized_90d_cents": None,
                                "halted": latch is True,
                                "kill_switch_latch": latch,
                                "kill_switch_status": kill_switch_status(book, latch),
                                "win_rate": None,
                                "open_positions": None,
                                "unrealized_pnl_cents": None,
                            }
                        )
                    else:
                        # Unknown realized stays None (the OCaml DX checkpoint carries
                        # none), never a substituted 0.
                        realized = state.get("realized_pnl_cents")
                        # Ledger rows: trade_count = nav_history rebalance cycles,
                        # matching the paper-trading page.
                        trades = state.get("trade_count") or 0
                        wins = state.get("winning_trades")
                        book_row.update(
                            {
                                "n_filled": trades,
                                "total_realized_cents": realized,
                                "realized_90d_cents": realized,
                                # HALTED: its own latch, or the copy trader's daily-
                                # loss cutout, shown with its label (K1 fold); the
                                # status is tri-state (fold-2 MUST 5).
                                "halted": state.get("kill_switch_latch") is True
                                or bool(state.get("daily_loss_cutout")),
                                "halt_label": state.get("halt_label")
                                if state.get("kill_switch_latch") is not True
                                else None,
                                "kill_switch_latch": state.get("kill_switch_latch"),
                                "kill_switch_status": state.get("kill_switch_status"),
                                # Wins over activity; None when the book can't score
                                # round-trips (value ledgers) — never a fabricated 0.
                                "win_rate": (wins / trades)
                                if (wins is not None and trades)
                                else None,
                                "open_positions": state.get("open_positions") or 0,
                                "unrealized_pnl_cents": state.get("unrealized_pnl_cents"),
                            }
                        )
                    seen[key] = book_row
                # Retired books: the Retired group only. Never counted, never ARMED.
                for book in RETIRED_BOOKS:
                    retired.append(
                        {
                            "strategy": book.strategy,
                            "domain": book.key,
                            "label": book.label,
                            "retired": True,
                            "state": "RETIRED",
                            "halted": False,
                            "source": "retired_book",
                        }
                    )
            except Exception:
                pass

            # 3. Festina meta-strategy.
            try:
                f_state = reader.read_festina()
                if f_state.get("enabled") and f_state.get("latest"):
                    seen["festina"] = {
                        "strategy": "festina",
                        "domain": "equities",
                        "n_filled": 0,
                        "n_pending": 0,
                        "n_rejected": 0,
                        "total_realized_cents": 0,
                        # Festina doesn't track rolling realized windows either —
                        # null renders "—", not a fake $0.00 (matches paper books).
                        "realized_7d_cents": None,
                        "realized_30d_cents": None,
                        "realized_90d_cents": None,
                        "sharpe_7d": None,
                        "sharpe_30d": None,
                        "sharpe_90d": None,
                        "last_fill_at": f_state["latest"].get("run_at") or "",
                        "halted": is_halted("festina"),
                        "source": "festina",
                        "n_tickers_scored": f_state["latest"].get("n_tickers"),
                        "n_sources_fired": f_state["latest"].get("n_sources"),
                    }
            except Exception:
                pass

            # 4. Halt files on disk that don't match any seen strategy
            # (operator halted a strategy that's never produced a fill
            # or paper-book entry). We surface those so the UI can
            # offer a "clear" button.
            try:
                halt_dir = reader.project_root / "data" / "halts"
                if halt_dir.is_dir():
                    retired_keys = {r["strategy"] for r in retired}
                    for f in halt_dir.glob("*.halt"):
                        key = f.stem
                        if key in seen or key in retired_keys or "cleared" in key:
                            continue
                        seen[key] = {
                            "strategy": key,
                            "domain": "—",
                            "n_filled": 0,
                            "halted": True,
                            "source": "halted_only",
                        }
            except Exception:
                pass

            strategies = sorted(
                seen.values(),
                # Halted first (operator attention), then attributed by
                # P&L magnitude, then paper books by trade volume.
                key=lambda s: (
                    not s.get("halted", False),
                    -abs(s.get("total_realized_cents") or 0),
                    -(s.get("n_filled") or 0),
                    s["strategy"],
                ),
            )

            return {
                "strategies": strategies,
                "n_strategies": len(strategies),
                "n_halted": sum(1 for s in strategies if s.get("halted")),
                # The Retired group: listed, never counted, never ARMED.
                "retired": retired,
            }
        except Exception as exc:  # noqa: BLE001 — dashboard never crashes
            return {"error": _safe_error(exc), "strategies": []}

    @app.get("/api/trading")
    async def api_trading(_role: Role = require_role(Role.ANALYST)) -> list[dict[str, Any]]:
        return _read_trading_with_status(reader)

    @app.get("/api/models")
    async def api_models(_role: Role = require_role(Role.ANALYST)) -> list[dict[str, Any]]:
        return reader.read_model_registry()

    @app.get("/api/ipc")
    async def api_ipc(_role: Role = require_role(Role.ANALYST)) -> dict[str, Any]:
        return reader.read_ipc_status()

    @app.get("/api/trades")
    async def api_trades(
        limit: int = Query(200, ge=1, le=1000),
        include_snapshots: bool = Query(False),
        event: str | None = Query(None, description="Restrict to event types, e.g. 'fill'"),
        _role: Role = require_role(Role.ANALYST),
    ) -> list[dict[str, Any]]:
        # ``?event=fill`` (comma-separable) backs the Live fills tape: returns the
        # last N fills even when a book is halted and they sit deep in the log.
        events = {e.strip() for e in event.split(",") if e.strip()} if event else None
        return reader.read_trade_log(
            limit=limit, include_snapshots=include_snapshots, events=events
        )

    @app.get("/api/experiments")
    async def api_experiments(
        limit: int = Query(50, ge=1, le=500),
        _role: Role = require_role(Role.ANALYST),
    ) -> list[dict[str, Any]]:
        return reader.read_experiments(limit=limit)

    @app.get("/api/risk")
    async def api_risk(_role: Role = require_role(Role.ANALYST)) -> dict[str, Any]:
        return reader.read_risk_state()

    @app.get("/api/research")
    async def api_research(_role: Role = require_role(Role.ANALYST)) -> dict[str, Any]:
        return reader.read_research()

    @app.get("/api/equities")
    async def api_equities(_role: Role = require_role(Role.ANALYST)) -> dict[str, Any]:
        return reader.read_equities()

    @app.get("/api/allocation")
    async def api_allocation(_role: Role = require_role(Role.ANALYST)) -> dict[str, Any]:
        return reader.read_allocation()

    @app.get("/api/execution-quality")
    async def api_execution_quality(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        return reader.read_execution_quality()

    @app.get("/api/processes")
    async def api_processes(_role: Role = require_role(Role.ANALYST)) -> dict[str, Any]:
        return reader.read_process_health()

    @app.get("/api/supervisor")
    async def api_supervisor(_role: Role = require_role(Role.ANALYST)) -> dict[str, Any]:
        return reader.read_supervisor_state()

    @app.get("/api/data-freshness")
    async def api_data_freshness(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        return reader.read_data_freshness()

    @app.get("/api/festina")
    async def api_festina(_role: Role = require_role(Role.ANALYST)) -> dict[str, Any]:
        """Festina weekly run: latest, staleness probe, override rate."""
        return reader.read_festina()

    @app.get("/api/autopilot")
    async def api_autopilot(_role: Role = require_role(Role.ANALYST)) -> dict[str, Any]:
        """Walk-forward retraining autopilot state.

        Per domain:
          * production model_id + registered_at + metrics
          * shadow_production model_id + registered_at + metrics
          * last retrain / canary timestamps (from audit trail)
          * recent 5 autopilot decisions (most recent first)
        """
        try:
            return _read_autopilot_state(reader)
        except Exception as exc:  # noqa: BLE001 — dashboard never crashes
            return {"error": _safe_error(exc), "domains": {}, "decisions": []}

    @app.get("/api/settlements")
    async def api_settlements(_role: Role = require_role(Role.ANALYST)) -> dict[str, Any]:
        return reader.read_settlements()

    # -- Risk report (daily analytics) ----------------------------------------

    @app.get("/api/risk-report")
    async def api_risk_report(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Daily risk analytics: VaR, stress testing, concentration.

        The top level is the SIMULATED paper books (``scope: "paper"``), as it was
        before B1. The broker-paper books (the Alpaca paper accounts) are a separate
        report under ``by_venue.broker_paper``, never pooled into one VaR (B1 fold).
        Each position is sized in its writer's own shape
        (``books.position_exposure_cents``); one the file cannot size is listed in
        ``unknown_exposure``, never counted at a guessed price or x1.
        """
        states = reader.read_paper_states(venues=(PAPER, BROKER_PAPER))
        ledger_books = {b.key for b in enumerate_books() if b.parser == LEDGER}
        models = reader.read_model_registry()

        # Build deprecated set
        deprecated: set[str] = set()
        for m in models:
            if m.get("status") == "deprecated":
                mid = m.get("model_id", "")
                ver = mid.split("_", 1)[-1] if "_" in mid else ""
                if ver:
                    deprecated.add(ver)

        # Per venue: VaR positions and per-strategy equity curves — NOT a single
        # flattened list. Flat-concatenating pnl_history across strategies of wildly
        # different scale ($100k futures vs ~$1k nhl) injected fake ±80% boundary
        # "days" into the return series and degenerated VaR (2026-05-29 audit).
        # daily_report pools per-strategy RETURNS instead.
        positions: dict[str, list[dict[str, Any]]] = {PAPER: [], BROKER_PAPER: []}
        curves: dict[str, list[list[int | float]]] = {PAPER: [], BROKER_PAPER: []}
        unknown: list[dict[str, Any]] = []
        # A book whose state could not be read adds nothing to VaR: named, never a
        # silent omission (R1 fold-6). The boundary is per book, of any error class
        # (fold-6 panel C1): one file that decodes to something this loop cannot use
        # (a nested document, a NaN or Infinity nav or mark, a nav_history that is not
        # a list) is that book left out, never a 500 for the whole report. Each book's
        # positions, unknowns and curve are built locally and added only once the
        # whole book has converted, so a book is in VaR whole or not at all.
        excluded: list[str] = []

        def _leave_out(key: str, exc: BaseException) -> None:
            logger.warning(
                "api_risk_report: %s left out of VaR, %s (%s): %s",
                key,
                STATE_UNREADABLE,
                type(exc).__name__,
                exc,
            )
            excluded.append(key)

        for s in states:
            if s.get("version") in deprecated:
                continue
            domain = s.get("domain", "unknown")
            venue = s.get("venue") or PAPER
            # The value-ledger books are read authoritatively from their ledgers
            # below (audit 2026-06-09 F#20): their nav series would be pooled twice
            # if also taken from here.
            if s.get("book") in ledger_books:
                continue
            if s.get("state_unreadable"):
                excluded.append(str(s.get("book")))
                continue
            try:
                raw_positions = s.get("positions") or {}
                if not isinstance(raw_positions, dict):
                    raw_positions = {}
                # The econ market maker's file can size a position only while it has
                # never sold (books.mm_never_sold; fold-2 MUST 1).
                never_sold = mm_never_sold(s)
                book_positions: list[dict[str, Any]] = []
                book_unknown: list[dict[str, Any]] = []
                for cid, pos in raw_positions.items():
                    value = position_exposure_cents(pos, mm_never_sold=never_sold)
                    if value is None:
                        # Unknown is never a 0: it is listed, never sized or dropped.
                        book_unknown.append({"book": s.get("book"), "position": str(cid)})
                    elif value > 0:
                        book_positions.append({"value_cents": value, "domain": domain})
                # Collect this strategy's own equity curve (kept separate).
                strat_equity: list[int | float] = [
                    int(h["equity_cents"])
                    for h in s.get("pnl_history", [])
                    if isinstance(h, dict) and h.get("equity_cents") is not None
                ]
            except Exception as exc:  # noqa: BLE001 — one book's state, never the report
                _leave_out(str(s.get("book")), exc)
                continue
            positions[venue].extend(book_positions)
            unknown.extend(book_unknown)
            if strat_equity:
                curves[venue].append(strat_equity)

        # Equities value books — the dominant paper book (~6 × ~$25k NAV), and
        # the one the loop above can't see. PR #683 repointed the value strategy
        # to data/equities_value_*ledger.json, whose holdings carry
        # {shares, entry_price, entry_date} (no fills_fifo) and whose equity is a
        # dollar NAV rather than a paper-state checkpoint, so VaR/stress/
        # concentration/domain-exposure saw only the ~$852 of priced
        # prediction-market contracts (audit 2026-06-09 F#20). Read the ledgers
        # directly: the book table's declared ledgers (B1), never a glob.
        for ledger_book in enumerate_books():
            if ledger_book.parser != LEDGER:
                continue
            ledger_path = ledger_book.path(reader.project_root)
            if ledger_path is None:
                continue
            if not ledger_path.is_file():
                continue  # no ledger yet: no book to leave out
            try:
                # The strict reader's decoder: a file that is not a JSON object raises
                # StateUndecodable, a non-UTF-8 one its UnicodeDecodeError.
                raw = load_state_json(ledger_path)
                if raw is None:
                    raise StateUndecodable(f"{ledger_path.name}: gone after is_file")
                # (a) One VaR position per holding: shares × mark (else entry_price,
                #     the ledger's cost basis). Cents — never floats-for-money.
                ledger_positions: list[dict[str, Any]] = []
                ledger_unknown: list[dict[str, Any]] = []
                holdings = raw.get("holdings") or {}
                if isinstance(holdings, dict):
                    for ticker, lot in holdings.items():
                        value = position_exposure_cents(lot)
                        if value is None:
                            ledger_unknown.append(
                                {"book": ledger_book.key, "position": str(ticker)}
                            )
                        elif value > 0:
                            ledger_positions.append({"value_cents": value, "domain": "equities"})
                # (b) nav_history → one pooled equity series (cents) for VaR. nav is
                #     in dollars; ×100 → cents. One ledger == one strategy curve.
                nav_series: list[int | float] = [
                    round(float(h["nav"]) * 100)
                    for h in (raw.get("nav_history") or [])
                    if isinstance(h, dict) and isinstance(h.get("nav"), (int, float))
                ]
            except Exception as exc:  # noqa: BLE001 — one ledger, never the report
                _leave_out(ledger_book.key, exc)
                continue
            positions[ledger_book.venue].extend(ledger_positions)
            unknown.extend(ledger_unknown)
            if len(nav_series) > 1:
                curves[ledger_book.venue].append(nav_series)

        def _report(venue: str) -> dict[str, Any]:
            return risk_analyzer.report_to_dict(
                risk_analyzer.daily_report(
                    positions[venue], equity_series_by_strategy=curves[venue] or None
                )
            )

        out = _report(PAPER)
        out["scope"] = "paper (simulated books)"
        out["by_venue"] = {BROKER_PAPER: {**_report(BROKER_PAPER), "scope": "broker paper"}}
        out["unknown_exposure"] = unknown
        out["excluded_from_var"] = excluded
        return out

    # -- Database health endpoint ---------------------------------------------
    #
    # Audit 2026-05-02 M8 / W3 MEDIUM: the cache check + cache write
    # were unguarded, so two concurrent ``GET /api/db-health`` calls
    # could clobber each other's partial state — observable as a
    # response with one pool's stats and another pool's error string,
    # cached for 30s. ``threading.Lock`` (not asyncio Lock — the cache
    # holds plain dicts and the route runs across uvicorn worker
    # threads) gives us critical-section semantics around both the
    # read-then-fill and the write.

    import threading as _threading

    _db_health_cache: dict[str, Any] = {}
    _db_health_ts: float = 0.0
    _db_health_lock = _threading.Lock()
    _DB_HEALTH_TTL = 30.0  # seconds

    @app.get("/api/db-health")
    async def api_db_health(_role: Role = require_role(Role.ANALYST)) -> dict[str, Any]:
        nonlocal _db_health_ts
        now = time.monotonic()
        with _db_health_lock:
            if _db_health_cache and (now - _db_health_ts) < _DB_HEALTH_TTL:
                return dict(_db_health_cache)

        result: dict[str, Any] = {}

        # System pool (model registry, events, paper state)
        try:
            from sibyl.db import get_db

            result["system"] = get_db().pool_stats()
        except Exception as exc:
            result["system"] = {"error": _safe_error(exc)}

        # Domain pools
        for domain, module_path, class_name in [
            ("nfl", "sibyl.domains.nfl.db", "NFLDatabase"),
            ("mlb", "sibyl.domains.mlb.db", "MLBDatabase"),
            ("nhl", "sibyl.domains.nhl.db", "NHLDatabase"),
        ]:
            try:
                import importlib

                mod = importlib.import_module(module_path)
                db_cls = getattr(mod, class_name)
                db = db_cls()
                result[domain] = db.pool_stats()
            except Exception as exc:
                result[domain] = {"error": _safe_error(exc)}

        # Aggregate totals across all pools
        total_max = 0
        total_used = 0
        for pool_info in result.values():
            if isinstance(pool_info, dict) and "error" not in pool_info:
                total_max += pool_info.get("max_connections", 0)
                total_used += pool_info.get("used_connections", 0)
        result["_total"] = {
            "max_connections": total_max,
            "used_connections": total_used,
        }

        with _db_health_lock:
            _db_health_cache.clear()
            _db_health_cache.update(result)
            _db_health_ts = now
        return result

    # -- Architect endpoints -------------------------------------------------

    @app.get("/api/architect/state")
    async def api_architect_state(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Current architect daemon state from DuckDB knowledge graph."""
        try:
            from sibyl.architect.knowledge_graph import KnowledgeGraph

            kg = KnowledgeGraph(
                db_path=str(reader.project_root / "data" / "architect.duckdb"),
            )
            result: dict[str, Any] = {
                "snapshots": kg.snapshot_count(),
                "decisions": kg.decision_count(),
                "track_record": kg.intervention_track_record(),
            }
            kg.close()
            return result
        except Exception:
            return {"error": "architect not available"}

    @app.get("/api/architect/decisions")
    async def api_architect_decisions(
        limit: int = Query(20, ge=1, le=100),
        _role: Role = require_role(Role.ANALYST),
    ) -> list[dict[str, Any]]:
        """Recent architect decisions from audit trail."""
        try:
            from sibyl.architect.knowledge_graph import KnowledgeGraph

            kg = KnowledgeGraph(
                db_path=str(reader.project_root / "data" / "architect.duckdb"),
            )
            decisions = kg.recent_decisions(limit=limit)
            kg.close()
            return decisions
        except Exception:
            return []

    @app.get("/api/architect/graph")
    async def api_architect_graph(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Cross-domain correlation graph data."""
        try:
            from sibyl.architect.knowledge_graph import KnowledgeGraph

            kg = KnowledgeGraph(
                db_path=str(reader.project_root / "data" / "architect.duckdb"),
            )
            result = {
                "correlations": kg.cross_correlations(),
            }
            kg.close()
            return result
        except Exception:
            return {"correlations": []}

    # ── New endpoints (Apr 2026 refactor) ──────────────────

    @app.get("/api/equities/performance")
    async def api_equities_performance(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Equities model performance: IC, top picks, equity curve data."""
        # Find production equities model dynamically from registry
        models = reader.read_model_registry()
        eq_model = "equities_v7"  # fallback
        for m in models:
            if m.get("domain") == "equities" and m.get("status") == "production":
                eq_model = m.get("model_id", eq_model)
                break
        result: dict[str, Any] = {"model": eq_model}
        try:
            import json

            meta_path = reader.project_root / "models" / eq_model / "metadata.json"
            if meta_path.exists():
                meta = json.loads(meta_path.read_text())
                result["metrics"] = meta.get("metrics", {})
                result["n_features"] = meta.get("n_features", 0)
                result["horizon"] = meta.get("target_horizon_days", 252)
        except Exception as exc:
            logger.debug("equities perf metadata read failed: %s", exc)
        # Include equity curve from paper state
        try:
            states = reader.read_paper_states()
            for s in states:
                if s.get("domain") == "equities":
                    # An unreadable ledger claims no number (R1 fold-6): None, never 0.
                    unreadable = s.get("state_unreadable")
                    result["state_unreadable"] = unreadable
                    result["equity_cents"] = None if unreadable else s.get("equity_cents", 0)
                    result["pnl_pct"] = None if unreadable else s.get("total_pnl_pct", 0)
                    result["positions"] = None if unreadable else s.get("open_positions", 0)
                    # Build equity curve — handle both "timestamp" and "ts" keys,
                    # dedup to last entry per day (LightweightCharts needs unique dates)
                    by_day: dict[str, float] = {}
                    for h in s.get("pnl_history", []):
                        ts = h.get("timestamp") or h.get("ts") or ""
                        eq = h.get("equity_cents")
                        if ts and eq is not None:
                            day = ts[:10]
                            by_day[day] = eq / 100
                    result["equity_curve"] = [
                        {"time": day, "value": val} for day, val in sorted(by_day.items())
                    ]
                    break
        except Exception as exc:
            logger.debug("equities equity_curve build failed: %s", exc)
        return result

    @app.get("/api/crypto/performance")
    async def api_crypto_performance(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Crypto model performance + kill switch state."""
        # Find production crypto model dynamically from registry
        models = reader.read_model_registry()
        cr_model = "crypto_v16b"  # fallback
        for m in models:
            if m.get("domain") == "crypto" and m.get("status") == "production":
                cr_model = m.get("model_id", cr_model)
                break
        result: dict[str, Any] = {"model": cr_model}
        try:
            import json

            meta_path = reader.project_root / "models" / cr_model / "metrics.json"
            if meta_path.exists():
                result["metrics"] = json.loads(meta_path.read_text())
            # Get crypto paper state
            states = reader.read_paper_states()
            for s in states:
                if s.get("domain") == "crypto":
                    result["equity_cents"] = s.get("equity_cents", 0)
                    result["pnl_pct"] = s.get("total_pnl_pct", 0)
                    result["kill_switch"] = s.get("kill_switch_active", False)
                    result["trade_count"] = s.get("trade_count", 0)
                    break
        except Exception as exc:
            logger.debug("crypto perf assembly failed: %s", exc)
        return result

    @app.get("/api/portfolio-greeks")
    async def api_portfolio_greeks(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Portfolio-level Greeks from OCaml DX.

        Returns explicit staleness status instead of zero-filling on error —
        previously a zero-fill looked identical to a genuine flat book.
        """
        return _read_portfolio_greeks(reader)

    @app.get("/api/broker/ibkr/status")
    async def api_broker_ibkr_status(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """IBKR gateway connectivity snapshot.

        Reads the state file written by ``IbkrConnectivityMonitor``
        (``sibyl-ibkr-connectivity.service``). When the file is absent
        or stale, the dashboard treats the broker as ``unknown`` rather
        than green — staleness here means the probe service itself is
        down, which is independently bad.
        """
        return _read_ibkr_status()

    @app.get("/api/options/status")
    async def api_options_status(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Options proxy status, pending orders, portfolio Greeks.

        proxy_mode reflects the ACTUAL running service state (inspects
        the systemd unit's ExecStart for --no-dry-run vs --dry-run).
        The prior default of 'dry-run' was misleading — it showed
        'dry-run' even when the proxy was in live mode, because this
        handler never updated the field.
        """
        import asyncio as _aio

        result: dict[str, Any] = {"proxy_mode": "unknown"}
        try:
            # Inspect the running service's ExecStart for the --no-dry-run flag.
            proc = await _aio.create_subprocess_exec(
                "systemctl",
                "--user",
                "show",
                "-p",
                "ExecStart",
                "sibyl-options-proxy.service",
                stdout=_aio.subprocess.PIPE,
                stderr=_aio.subprocess.DEVNULL,
            )
            stdout, _ = await proc.communicate()
            exec_start = stdout.decode("utf-8", errors="ignore")
            if "--no-dry-run" in exec_start:
                result["proxy_mode"] = "live"
            elif "--dry-run" in exec_start:
                result["proxy_mode"] = "dry-run"
            # Also expose whether the service is actually running.
            proc2 = await _aio.create_subprocess_exec(
                "systemctl",
                "--user",
                "is-active",
                "sibyl-options-proxy.service",
                stdout=_aio.subprocess.PIPE,
                stderr=_aio.subprocess.DEVNULL,
            )
            active_out, _ = await proc2.communicate()
            result["service_active"] = active_out.decode().strip()
        except Exception as exc:
            logger.debug("options proxy systemctl probe failed: %s", exc)

        try:
            # Check order ledger
            ledger_path = reader.project_root / "data" / "options_order_ledger.json"
            if ledger_path.exists():
                lines = ledger_path.read_text().strip().split("\n")
                result["total_orders"] = len(lines)
                pending = sum(1 for line in lines if '"pending"' in line)
                result["pending_orders"] = pending
            else:
                result["total_orders"] = 0
                result["pending_orders"] = 0
            # Check IPC options market data
            # options_market_data.json is written by options_data_service.py
            # every 900s (15min). Stale threshold matches the IPC widget's
            # 1500s; warn band at 75% = 1125s. Returning thresholds with
            # the response keeps markets.html from hardcoding (was
            # ``age > 600`` which flipped warn during normal cycles).
            omd_path = Path(IPC_BASE_DIR) / "options_market_data.json"
            result["options_data_stale_threshold_s"] = 1500
            result["options_data_warn_threshold_s"] = 1125
            if omd_path.exists():
                age = time.time() - omd_path.stat().st_mtime
                result["options_data_age_s"] = round(age, 1)
            else:
                result["options_data_age_s"] = None
        except Exception as exc:
            logger.debug("options ledger/IPC probe failed: %s", exc)
        return result

    @app.get("/api/ingestion/status")
    async def api_ingestion_status(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """Equities ingestion timer status."""
        result: dict[str, Any] = {}
        try:
            import asyncio as _aio

            proc = await _aio.create_subprocess_exec(
                "systemctl",
                "--user",
                "status",
                "sibyl-ingest-equities.timer",
                stdout=_aio.subprocess.PIPE,
                stderr=_aio.subprocess.PIPE,
            )
            stdout, _ = await _aio.wait_for(proc.communicate(), timeout=5)
            result.update(_parse_timer_status(stdout.decode()))
        except Exception:
            result["timer_active"] = None
        return result

    @app.get("/api/tournament")
    async def api_tournament(
        _role: Role = require_role(Role.ANALYST),
    ) -> dict[str, Any]:
        """A/B tournament leaderboard snapshot.

        Reads ``data/tournament/leaderboard_latest.json`` (written by
        ``scripts/tournament_rank.py``). Falls back to stale data with a
        ``stale_seconds`` field rather than blocking the endpoint on
        ranking freshness.
        """
        import json as _json
        from datetime import UTC as _UTC
        from datetime import datetime as _dt

        snapshot_path = reader.project_root / "data" / "tournament" / "leaderboard_latest.json"
        if not snapshot_path.exists():
            return {
                "leaderboard": [],
                "halted": [],
                "last_updated": "",
                "stale_seconds": -1,
            }
        try:
            payload = _json.loads(snapshot_path.read_text())
        except Exception as exc:  # noqa: BLE001 — dashboard never crashes
            return {
                "leaderboard": [],
                "halted": [],
                "last_updated": "",
                "stale_seconds": -1,
                "error": _safe_error(exc),
            }
        ts_str = payload.get("ts", "")
        stale_seconds = -1
        try:
            ts = _dt.strptime(ts_str, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=_UTC)
            stale_seconds = int((_dt.now(_UTC) - ts).total_seconds())
        except (ValueError, TypeError):
            pass
        return {
            "leaderboard": payload.get("ranking", []),
            "halted": payload.get("halted", []),
            "promoted": payload.get("promoted", []),
            "last_updated": ts_str,
            "stale_seconds": stale_seconds,
        }

    # Subscribers (ChatActionsListener + AnomalyToTicketSubscriber) are now
    # started/stopped via the lifespan context manager defined above (audit
    # 2026-05-02 W3 H5 — replaces deprecated @app.on_event decorators).

    return app


# Lazy app factory for `uvicorn sibyl.monitoring.ops_dashboard:_bg_app_factory` (background mode)
# Avoids calling create_app() at import time, which breaks test collection.
def _bg_app_factory():  # noqa: ANN202
    """Uvicorn factory callable — use with ``--factory`` flag."""
    return create_app()
