"""Training-side consumer of the LLM-signal accrual log (flywheel actuation close).

The WS2-A accrual (``data/crypto/llm_signal_snapshots.jsonl``) records EXACTLY
what the serve-time cache handed the extractor — one row per refresh cycle per
asset, stamped with its VALID-FROM time. Until this module, that file had zero
readers: the newest generation fuel was write-only exhaust. This is the read
side:

* :func:`load_snapshots` — schema-tolerant (v1/v2/v3) loader with the
  provenance filters a trustworthy training set needs (writer allowlist,
  LLM-backed only, rate-limited rows out).
* :class:`LlmSignalLookup` — the backward as-of join the snapshot log's own
  docstring prescribes (``refreshed_at <= ts < next(refreshed_at)``),
  reconstructing :class:`LLMSignalSnapshot` objects so training rows flow
  through the SAME extractor path (``extract(..., llm_signals=...)`` →
  ``_llm_signal_features``) as serving — train==serve parity by construction,
  never a parallel feature implementation (the #1363 skew class).
* :func:`accrual_status` — the pre-registered maturity gate. A challenger
  trained before the accrual matures would see ~all-NaN llm history and learn
  nothing (or worse, an artifact of the short window). Thresholds are declared
  here, BEFORE the data exists to argue with (prereg discipline).

Fail-soft throughout: a malformed line is skipped, never fatal — this reads a
file that several paper writers append to concurrently.
"""

from __future__ import annotations

import bisect
import json
import logging
import os
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.domains.crypto.llm_signals.signal_cache import LLMSignalSnapshot
from sibyl.domains.crypto.llm_signals.snapshot_log import DEFAULT_SNAPSHOT_LOG_PATH

logger = logging.getLogger(__name__)

# The snapshot dataclass's own field names — the row columns that reconstruct it.
SNAPSHOT_FIELDS: tuple[str, ...] = tuple(f.name for f in fields(LLMSignalSnapshot))

# Serving staleness ceiling for the as-of join: beyond this, serving would have
# handed the extractor a neutral/expired snapshot, so training must too (return
# None → extractor emits its NaN defaults — the degraded-serving twin). Default
# = the 900s serve-cache TTL exactly (panel gate #1446, 6-leg consensus):
# training must be AT LEAST as strict as serving — a looser bound would train
# on delayed signals the live system structurally never sees (the #1363 skew
# class in a new disguise). Healthy accrual writes every ~300s, so this costs
# nothing in normal operation; it only bites in degraded windows, where biting
# is correct.
DEFAULT_MAX_STALENESS_SECONDS = 900.0

# Pre-registered maturity thresholds (declared before the accrual existed to
# argue with). Span: 4 weeks of forward accrual so the set crosses multiple
# news/quiet regimes. Differentiated rows: enough non-neutral observations
# that a tree can actually split on the llm_* columns. Env-overridable for
# experiments; the seed script logs effective values every run.
DEFAULT_MIN_SPAN_DAYS = 28.0
DEFAULT_MIN_DIFFERENTIATED_ROWS = 3000

_TRUSTED_WRITERS: tuple[str, ...] = ("paper-crypto",)


@dataclass(frozen=True)
class AccrualStatus:
    """Structured maturity report for the accrual log."""

    n_rows_total: int
    n_rows_kept: int  # post-filter (writer, llm_backed, not rate-limited)
    n_rows_differentiated: int  # kept rows carrying non-neutral news signal
    n_rows_rate_limited: int
    span_days: float  # first→last kept row
    min_span_days: float
    min_differentiated_rows: int
    ready: bool

    def summary(self) -> str:
        return (
            f"accrual: {self.n_rows_kept}/{self.n_rows_total} kept "
            f"({self.n_rows_differentiated} differentiated, "
            f"{self.n_rows_rate_limited} rate-limited excluded), "
            f"span {self.span_days:.1f}d / need {self.min_span_days:.0f}d, "
            f"differentiated {self.n_rows_differentiated} / need "
            f"{self.min_differentiated_rows} → "
            f"{'READY' if self.ready else 'NOT_READY'}"
        )


def _parse_ts(raw: object) -> datetime | None:
    try:
        ts = datetime.fromisoformat(str(raw))
    except (TypeError, ValueError):
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


def _row_is_differentiated(row: dict) -> bool:
    """Non-neutral news signal: the analyzer actually saw something.

    Quiet-market rows (all-neutral) are legitimate serving states and stay in
    the TRAINING SET (the extractor should learn quiet weeks too) — but they
    don't count toward MATURITY, because a set of pure constants is exactly
    what the #1430 degenerate-accrual bug produced and a tree can't split on.
    """
    for col in ("news_sentiment", "news_confidence", "event_count", "event_severity"):
        v = row.get(col)
        if isinstance(v, (int, float)) and v:
            return True
    return False


def load_snapshots(
    path: Path | None = None,
    *,
    writer_ids: tuple[str, ...] = _TRUSTED_WRITERS,
    require_llm_backed: bool = True,
    include_rate_limited: bool = False,
) -> list[dict]:
    """Parse the accrual log into filtered, time-sorted row dicts.

    Schema tolerance: v1 rows carry no ``writer_id`` → excluded whenever a
    writer allowlist is given (they are ALSO the pre-#1430 degenerate era, so
    this is a feature, not a loss). v2 rows carry no ``news_rate_limited`` →
    treated as ``None`` (unknown) and KEPT — only a positive ``True`` marker
    excludes (v3, #1442); unknown-provenance rows predate the quota incident's
    fix and were individually inspected as healthy.
    """
    p = path or DEFAULT_SNAPSHOT_LOG_PATH
    rows: list[dict] = []
    if not p.exists():
        return rows
    with open(p, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue  # torn/partial line from a concurrent writer
            if not isinstance(row, dict):
                continue
            ts = _parse_ts(row.get("refreshed_at"))
            if ts is None or not row.get("asset"):
                continue
            if writer_ids and row.get("writer_id") not in writer_ids:
                continue
            if require_llm_backed and not row.get("llm_backed"):
                continue
            if not include_rate_limited and row.get("news_rate_limited") is True:
                continue
            row["_ts"] = ts
            rows.append(row)
    rows.sort(key=lambda r: (r["asset"], r["_ts"]))
    return rows


class LlmSignalLookup:
    """Backward as-of lookup: ``(asset, ts) → LLMSignalSnapshot | None``.

    ``refreshed_at <= ts < next(refreshed_at)`` per the snapshot log's join
    contract, bounded by ``max_staleness_seconds`` (past it, serving would have
    handed the extractor an expired/neutral snapshot, so training returns None
    and the extractor emits its own NaN defaults — the degraded-serving twin).
    """

    def __init__(
        self,
        rows: list[dict],
        *,
        max_staleness_seconds: float = DEFAULT_MAX_STALENESS_SECONDS,
    ) -> None:
        self._max_staleness = float(
            os.environ.get("SIBYL_LLM_JOIN_MAX_STALENESS_S", max_staleness_seconds)
        )
        self._by_asset: dict[str, tuple[list[datetime], list[LLMSignalSnapshot]]] = {}
        for row in rows:
            asset = str(row["asset"]).upper()
            kwargs: dict[str, Any] = {}
            for name in SNAPSHOT_FIELDS:
                v = row.get(name)
                if isinstance(v, (int, float)):
                    kwargs[name] = v
            ts_list, snap_list = self._by_asset.setdefault(asset, ([], []))
            ts_list.append(row["_ts"])
            snap_list.append(LLMSignalSnapshot(**kwargs))

    def assets(self) -> list[str]:
        return sorted(self._by_asset)

    def __call__(self, asset: str, ts: datetime) -> LLMSignalSnapshot | None:
        entry = self._by_asset.get(asset.upper())
        if entry is None:
            return None
        ts = ts if ts.tzinfo else ts.replace(tzinfo=UTC)
        ts_list, snap_list = entry
        i = bisect.bisect_right(ts_list, ts) - 1
        if i < 0:
            return None
        if (ts - ts_list[i]).total_seconds() > self._max_staleness:
            return None
        return snap_list[i]


def accrual_status(
    path: Path | None = None,
    *,
    min_span_days: float | None = None,
    min_differentiated_rows: int | None = None,
) -> AccrualStatus:
    """The maturity gate: is the accrual deep enough to train on?

    NOT_READY is the expected answer for ~4 weeks after the key provisioning
    (2026-07-22) — read it as "in-flight", not failure. The absence of a
    trained challenger before maturity is this gate WORKING (training earlier
    would encode the #1363 train/serve skew on a degenerate window).
    """
    span_floor = float(
        os.environ.get("SIBYL_LLM_JOIN_MIN_SPAN_DAYS", min_span_days or DEFAULT_MIN_SPAN_DAYS)
    )
    diff_floor = int(
        os.environ.get(
            "SIBYL_LLM_JOIN_MIN_DIFF_ROWS",
            min_differentiated_rows or DEFAULT_MIN_DIFFERENTIATED_ROWS,
        )
    )
    p = path or DEFAULT_SNAPSHOT_LOG_PATH
    n_total = 0
    if p.exists():
        with open(p, encoding="utf-8") as f:
            n_total = sum(1 for line in f if line.strip())
    # Parse-based counting (panel gate: a substring scan can false-match other
    # fields): n_rate_limited = rows that pass every OTHER filter but carry the
    # marker — i.e. exactly the rows the exclusion removed from the kept set.
    kept_incl = load_snapshots(p, include_rate_limited=True)
    kept = [r for r in kept_incl if r.get("news_rate_limited") is not True]
    n_rate_limited = len(kept_incl) - len(kept)
    n_diff = sum(1 for r in kept if _row_is_differentiated(r))
    span = 0.0
    if len(kept) >= 2:
        ts_sorted = sorted(r["_ts"] for r in kept)
        span = (ts_sorted[-1] - ts_sorted[0]).total_seconds() / 86400.0
    return AccrualStatus(
        n_rows_total=n_total,
        n_rows_kept=len(kept),
        n_rows_differentiated=n_diff,
        n_rows_rate_limited=n_rate_limited,
        span_days=span,
        min_span_days=span_floor,
        min_differentiated_rows=diff_floor,
        ready=span >= span_floor and n_diff >= diff_floor,
    )
