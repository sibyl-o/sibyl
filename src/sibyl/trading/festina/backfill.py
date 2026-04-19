"""Festina autofit backfill — historical signal observations for autofit.

Reads persisted `festina_runs` rows, joins each (source, ticker,
observed_at) record to its realized T+horizon excess return vs a
benchmark, and yields `SourceObservation` records. The CLI wrapper
consumes this generator and writes JSONL; the autofit command at
`sibyl festina weights --autofit PATH` then loads that JSONL.

Design notes (plan at docs/festina/... or ADR-002 context):

- Mode selection is per-row. New runs (post the raw_magnitudes
  persistence addition) carry per-source raw signals in `scores`.
  Old runs lack that field — we fall back to a proxy computation
  `by_source[s] / normalized_weight[s]` that is biased on absolute
  IC IR but UNBIASED on rank-IC (since Spearman is rank-invariant
  under monotone transforms within a cohort, and decay is ~uniform
  per run). Both modes feed the same downstream tracker.

- `observed_at` in emitted observations is the trading-day-snapped
  date (UTC midnight), not the raw `run_at`. This collapses
  intra-day timestamp variation into a single cohort so
  `FestinaSourcePerformanceTracker._by_source_period` clusters
  them correctly.

- Sources with `raw_magnitudes[source] == 0.0` in proxy mode divide
  safely — we skip those (can't recover raw from weighted zero).

- Sources with `composite = 0` are emitted with magnitude 0 in proxy
  mode only if `by_source[source] == 0`; otherwise the proxy is
  undefined and we skip.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, Protocol

from sibyl.trading.festina import DEFAULT_WEIGHTS
from sibyl.trading.festina.autofit import SourceObservation
from sibyl.trading.festina.forward_returns import excess_forward_return

logger = logging.getLogger(__name__)

Mode = Literal["auto", "raw", "proxy"]


@dataclass
class BackfillStats:
    """Counters for a single backfill invocation — used by CLI summary + tests.

    Mutable by design: `iter_observations` increments fields in place so the
    caller sees a live count while the generator runs. Do not share a single
    instance across threads — the increments aren't atomic.
    """

    runs_read: int = 0
    runs_in_window: int = 0
    tickers_emitted: int = 0
    observations_emitted: int = 0
    skipped_no_forward_return: int = 0
    skipped_no_raw_magnitudes: int = 0  # proxy mode needed but composite=0
    skipped_wrong_mode: int = 0  # --mode raw on a row with no raw_magnitudes


class _PriceStore(Protocol):
    def load_prices(self, ticker: str) -> object: ...


class _RunIterator(Protocol):
    """Structural type for the repo-backed run iterator.

    Callers pass something that yields rows shaped like
    `FestinaRunRepository.get_latest()` output — i.e. dicts with
    `run_id`, `run_at`, `scores` (JSONB-parsed dict), `config_hash`.
    The real repo doesn't currently have an `iter_runs_in_window`
    method; we add one in the backfill CLI wrapper.
    """

    def __iter__(self) -> Iterator[dict]: ...


def iter_observations(
    runs: _RunIterator,
    store: _PriceStore,
    *,
    horizon_days: int = 90,
    benchmark: str = "SPY",
    mode: Mode = "auto",
    max_slippage_days: int = 5,
    stats: BackfillStats | None = None,
) -> Iterator[SourceObservation]:
    """Yield SourceObservation per (run, ticker, source).

    Callers usually construct `runs` by querying `festina_runs` for rows
    in a date window — this generator is DB-agnostic.

    Args:
        runs: Iterable of run-dict rows. Each must have:
            - `run_id`: int
            - `run_at`: datetime (tz-aware)
            - `scores`: dict[ticker → score_dict] where score_dict has
              `by_source`, optionally `raw_magnitudes`.
        store: Price store with `load_prices(ticker) -> DataFrame`.
        horizon_days: Forward-return horizon (trading days ≈ calendar
            days; the snap handles mis-alignment).
        benchmark: Excess-return reference ticker.
        mode: 'auto' uses raw_magnitudes when present, proxy otherwise.
            'raw' skips rows without raw_magnitudes. 'proxy' always uses
            the by_source/weight fallback even when raw is available
            (for A/B comparison).
        max_slippage_days: Passed through to `excess_forward_return`.
        stats: Optional mutable counter object. If provided, fields are
            replaced on the frozen dataclass via `object.__setattr__`
            — the caller gets a live count.

    Yields:
        SourceObservation records, one per (ticker, source) per run.
    """
    stats = _ensure_stats(stats)
    normalized_weights = _normalized_default_weights()

    for run in runs:
        _increment(stats, "runs_read")
        run_id = run.get("run_id", "?")
        run_at = run.get("run_at")
        scores_by_ticker = run.get("scores") or {}
        if not scores_by_ticker or run_at is None:
            continue

        observed_at = _to_utc_midnight(run_at)
        if observed_at is None:
            logger.warning("run_id=%s missing or non-parseable run_at", run_id)
            continue
        _increment(stats, "runs_in_window")

        for ticker, score_dict in scores_by_ticker.items():
            raw_map = score_dict.get("raw_magnitudes") or {}
            by_source = score_dict.get("by_source") or {}

            # Compute forward return once per ticker (all sources share it).
            forward_return = excess_forward_return(
                store,
                ticker,
                benchmark,
                observed_at,
                horizon_days,
                max_slippage_days=max_slippage_days,
            )
            if forward_return is None:
                _increment(stats, "skipped_no_forward_return")
                continue
            _increment(stats, "tickers_emitted")

            for source in _union_sources(raw_map, by_source):
                magnitude = _resolve_magnitude(
                    source=source,
                    raw_map=raw_map,
                    by_source=by_source,
                    normalized_weights=normalized_weights,
                    mode=mode,
                    stats=stats,
                )
                if magnitude is None:
                    continue
                _increment(stats, "observations_emitted")
                yield SourceObservation(
                    source=source,
                    ticker=ticker,
                    observed_at=observed_at,
                    magnitude=magnitude,
                    realized_target=forward_return,
                )


def _resolve_magnitude(
    *,
    source: str,
    raw_map: dict[str, float],
    by_source: dict[str, float],
    normalized_weights: dict[str, float],
    mode: Mode,
    stats: BackfillStats,
) -> float | None:
    """Return the magnitude to emit, or None to skip.

    Mode semantics:
    - 'raw': only emit if raw_magnitudes has the source. Else skip.
    - 'proxy': always compute proxy, skip only if the source is unknown
      (no normalized weight). A by_source contribution of 0.0 is emitted
      as magnitude 0 — rank correlation cares about relative ordering
      within a cohort, and a source that produced *no* contribution is
      information (it differs from a source that produced +1.0).
    - 'auto': prefer raw, fall back to proxy.

    The "skip" counters increment only on unrecoverable cases (missing
    weight, missing contribution entry). Zero contributions are not
    skipped — see above.
    """
    if mode == "raw":
        if source not in raw_map:
            _increment(stats, "skipped_wrong_mode")
            return None
        return float(raw_map[source])

    if mode == "auto" and source in raw_map:
        return float(raw_map[source])

    # Proxy path: by_source[s] / normalized_weight[s]. Undefined if weight
    # is unknown (source not in DEFAULT_WEIGHTS) or the contribution key
    # isn't present at all. A contribution of 0.0 *is* defined → emit.
    weight = normalized_weights.get(source)
    if weight is None or weight == 0.0:
        _increment(stats, "skipped_no_raw_magnitudes")
        return None
    contribution = by_source.get(source)
    if contribution is None:
        _increment(stats, "skipped_no_raw_magnitudes")
        return None
    return float(contribution) / float(weight)


def _union_sources(raw_map: dict[str, float], by_source: dict[str, float]) -> list[str]:
    """Stable ordering over the union of source keys. Sorted for determinism."""
    return sorted(set(raw_map) | set(by_source))


def _normalized_default_weights() -> dict[str, float]:
    """Normalize DEFAULT_WEIGHTS to sum to 1.0, matching ConvictionComposite.

    Proxy mode needs the same normalization the composite applied at
    run time. DEFAULT_WEIGHTS is assumed stable across the backfill
    window — if the operator has changed weights mid-window, the proxy
    is biased in proportion to the weight drift. Documented as a gotcha
    in the plan.
    """
    total = sum(DEFAULT_WEIGHTS.values())
    if total <= 0:
        return {}
    return {k: v / total for k, v in DEFAULT_WEIGHTS.items()}


def _to_utc_midnight(value: object) -> datetime | None:
    """Coerce a run_at value into the most-recent-market-close anchor.

    Naive datetimes are assumed to be UTC. `festina_runs.run_at` is a
    `TIMESTAMPTZ` column and psycopg2 returns tz-aware datetimes, so this
    branch is a fallback for test fixtures and string inputs parsed without
    a tz offset. If an operator starts feeding in local-time strings the
    UTC assumption will silently shift the cohort — document and move on.

    Despite the function name, the result is the UTC-midnight key of the
    most recent COMPLETED 16:00 ET market close (not just the same
    calendar day). This must match `forward_returns._normalize` exactly
    so backfill emits observed_at values that the forward-return lookup
    can find without forward-leakage. Both call into
    `forward_returns._normalize` so the anchor logic stays in one place.
    """
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value)
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    # Reuse forward_returns' anchor so backfill + forward-return are
    # guaranteed consistent. Imported lazily to avoid a circular dep
    # at module import time.
    from sibyl.trading.festina.forward_returns import _normalize as _close_anchor

    return _close_anchor(dt)


# BackfillStats helpers — callers hand us an instance so they keep a live
# handle on the counters while the generator runs. Nothing fancy.


def _ensure_stats(stats: BackfillStats | None) -> BackfillStats:
    return stats if stats is not None else BackfillStats()


def _increment(stats: BackfillStats, field_name: str) -> None:
    setattr(stats, field_name, getattr(stats, field_name) + 1)
