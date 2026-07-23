"""Append-only served-snapshot log (data/crypto/llm_signal_snapshots.jsonl).

WS2-A PR-A2 — the accrual clock. #1425 produced the 12 ``llm_*`` features but
persisted nothing: :class:`LLMSignalCache` is in-memory, ``record_prediction``
stores no feature vector, and the raw headlines are fetched-and-discarded — so
flipping ``SIBYL_CRYPTO_LLM_SIGNALS=1`` served the features to a frozen
production model that ignores them, then threw them away. Nothing accrued, and
nothing was reconstructable offline (headlines aren't stored with timestamps).

This module closes that gap: one JSONL row per *refreshed* snapshot, stamped
with a wall-clock ``refreshed_at`` so a future challenger's training run can
as-of-join the exact ``llm_*`` values that were live at each market tick.

TRAIN==SERVE EXACT (the #1363 skew trap): we log what the cache would *serve*,
degraded neutrals included. On a refresh failure the refresher returns the
neutral snapshot and the model consumes neutral — so training must see that
same neutral, not a gap. A row is therefore the ground truth of "what the model
saw", never an idealized reading.

Dedup by construction: the write is wired around the cache's ``refresh_fn``, so
one row is written per refresh cycle per asset (~1/300s/asset) PER PROCESS, NOT
per ``get()`` (which re-serves the same cached snapshot for the whole 900s TTL).

Concurrency: MULTIPLE paper processes share one WorkingDirectory and append to
this single file — production ``sibyl-paper-crypto`` plus the tournament
``crypto_*`` configs and the v17-cohort shadow, each launched
``sibyl run --paper --config <path>``. POSIX ``O_APPEND`` keeps each sub-
``PIPE_BUF`` line write atomic (a row is ~0.4-0.9 KiB, well under the 4 KiB
limit), so interleaving never corrupts a line — but rows from the different
processes commingle. The ``writer_id`` column (the config-file stem) tags each
row so a training run can isolate ONE process's served sequence (production's,
for the same-tick train==serve join); without it the file is a several-times-
redundant union of indistinguishable rows. No ``flock`` is needed BECAUSE the
appends are already atomic — writer_id solves provenance, not corruption.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from sibyl.domains.crypto.llm_signals.signal_cache import LLMSignalSnapshot

logger = logging.getLogger(__name__)

DEFAULT_SNAPSHOT_LOG_PATH = Path("data/crypto/llm_signal_snapshots.jsonl")

# Bump when the row shape changes so a training loader can branch on it. The 12
# snapshot fields are flattened at top level (a clean tabular row); the join
# keys (refreshed_at, asset) and provenance (writer_id, llm_backed, ttl_seconds)
# sit beside them.
#   v1 → v2: added ``writer_id`` (the config-file stem of the writing process)
#   so commingled rows from the several paper writers sharing this file are
#   attributable. A loader can treat v1 rows as unattributed-provenance.
#   v2 → v3: added ``news_rate_limited`` (#1442 follow-through) — whether the
#   news fetch backing this snapshot was a CryptoCompare rate-limited body
#   (HTTP 200 Type=99). Such rows carry degraded zero-article news signal; the
#   training join excludes them. ``None`` = unknown (no fetch yet / older row).
SNAPSHOT_LOG_SCHEMA_VERSION = 3


def _json_safe(value: object) -> object:
    """Non-finite floats (NaN/±Inf) → None so every row stays valid JSON.

    ``json.dumps`` emits bare ``NaN``/``Infinity`` tokens for non-finite floats
    — invalid per the JSON spec, and a single such row silently breaks the
    downstream training parse (the exact "looks healthy, poisons training"
    failure mode this accrual exists to avoid). ``null`` faithfully records
    "the served value was degenerate/missing" while keeping the file parseable.
    """
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def append_snapshot(
    path: Path,
    *,
    asset: str,
    snapshot: LLMSignalSnapshot,
    writer_id: str,
    llm_backed: bool,
    ttl_seconds: float,
    news_rate_limited: bool | None = None,
) -> None:
    """Append one refreshed-snapshot row; best-effort (a write failure never raises).

    ``refreshed_at`` is wall-clock UTC stamped the instant the refresh produced
    this snapshot — i.e. its VALID-FROM time. The snapshot is then served
    unchanged until the next refresh, so a point-in-time training join is
    ``refreshed_at <= tick_time < next(refreshed_at)`` (a backward as-of join),
    NOT an exact-time match. ``llm_backed`` records whether the analyzer used
    the LLM or its keyword fallback, so a training run can filter to one
    consistent regime. ``writer_id`` identifies the writing process (the
    config-file stem) so a training run can isolate one process's rows out of
    the several paper writers that commingle in this one file.

    The entire body is inside the try/except: row construction (``asdict`` /
    ``datetime``) must not be able to raise into the single refresh-daemon
    thread that calls this — a broken write degrades to "no accrual", never to
    a dead daemon.
    """
    try:
        row = {
            "schema_version": SNAPSHOT_LOG_SCHEMA_VERSION,
            "refreshed_at": datetime.now(UTC).isoformat(),
            "asset": asset,
            "writer_id": writer_id,
            "llm_backed": bool(llm_backed),
            # Sanitized like the snapshot floats: a non-finite TTL (exotic
            # config) must degrade to null, not raise json.dumps into a
            # silently-dropped row — the "every row is valid JSON" invariant
            # has to hold for EVERY float in the row, not just the 12 fields.
            "ttl_seconds": _json_safe(float(ttl_seconds)),
            # v3: was the backing news fetch rate-limited? None = unknown.
            "news_rate_limited": news_rate_limited,
            **{k: _json_safe(v) for k, v in asdict(snapshot).items()},
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except Exception:
        # WARNING, not debug: this IS the accrual — a persistent write failure
        # (disk full, permissions) silently starves the future challenger's
        # training set while the flag looks healthy.
        logger.warning(
            "LLM snapshot log write FAILED for %s (path=%s) — NOT accrued",
            asset,
            path,
            exc_info=True,
        )


def persisting_refresh_fn(
    inner: Callable[[str], LLMSignalSnapshot],
    *,
    path: Path,
    writer_id: str,
    llm_backed: bool,
    ttl_seconds: float,
    rate_limited_fn: Callable[[str], bool | None] | None = None,
) -> Callable[[str], LLMSignalSnapshot]:
    """Wrap a ``refresh_fn`` so each produced snapshot is appended to *path*.

    The refresher stays pure (it never touches disk); persistence is a
    decorator around its output. Returns the snapshot unchanged so the cache
    behaves identically to the unwrapped path — the write is a pure side
    effect and :func:`append_snapshot` swallows its own failures, so a broken
    disk degrades to "no accrual", never to "no signal". ``writer_id`` is
    stamped onto every row so commingled rows from the several paper writers
    remain attributable.
    """

    def _wrapped(asset: str) -> LLMSignalSnapshot:
        snapshot = inner(asset)
        # Rate-limit provenance (v3, #1442): asked AFTER the refresh so the
        # probe reflects the fetch that produced THIS snapshot. Fail-soft — a
        # broken probe degrades to "unknown", never to a dead refresh thread.
        rate_limited: bool | None = None
        if rate_limited_fn is not None:
            try:
                rate_limited = rate_limited_fn(asset)
            except Exception:  # noqa: BLE001 — provenance only, never blocks
                rate_limited = None
        append_snapshot(
            path,
            asset=asset,
            snapshot=snapshot,
            writer_id=writer_id,
            llm_backed=llm_backed,
            ttl_seconds=ttl_seconds,
            news_rate_limited=rate_limited,
        )
        return snapshot

    return _wrapped
