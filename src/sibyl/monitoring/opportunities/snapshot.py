"""Cross-domain opportunity snapshot — orchestrator + cache.

Coordinates all configured :class:`OpportunityScanner` instances in
parallel, packs the results into a serialisable :class:`OpportunitySnapshot`,
and caches the result in-process with a TTL stamp. The dashboard endpoint
serves the cache; an explicit refresh recomputes.

Persistence to ``data/sports_snapshot.json`` survives a dashboard restart
so a freshly-booted process doesn't blank the page until the first scan
completes.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .base import (
    DomainStatus,
    EventOpportunity,
    OpportunityScanner,
    OpportunityStatus,
    dedupe_event_opportunities,
)

logger = logging.getLogger(__name__)

DEFAULT_STALE_AFTER_S = 600  # 10 minutes
DEFAULT_PERSIST_PATH = Path("data") / "sports_snapshot.json"


@dataclass
class DomainSnapshot:
    """Per-domain payload included in the unified snapshot."""

    domain: str
    status: str  # OpportunityStatus.value
    season_label: str
    next_milestone: str | None
    notes: str | None
    opportunities: list[dict[str, Any]] = field(default_factory=list)
    scanner_error: str | None = None  # populated if scan() raised


@dataclass
class OpportunitySnapshot:
    """Wire format for /api/portal/opportunities/snapshot."""

    last_updated: str  # ISO-8601 UTC
    stale_after_s: int
    domains: dict[str, DomainSnapshot] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "last_updated": self.last_updated,
            "stale_after_s": self.stale_after_s,
            "domains": {k: asdict(v) for k, v in self.domains.items()},
        }


def _opportunity_to_dict(op: EventOpportunity) -> dict[str, Any]:
    """Serialise EventOpportunity to JSON-safe dict (datetimes → ISO + ms).

    The dashboard JS expects ``starts_at_ms`` and ``starts_at`` both;
    the milliseconds form is for client-side countdown math without
    re-parsing ISO strings every tick.
    """
    out = asdict(op)
    # tuple → list for JSON
    if isinstance(out.get("reference_books"), tuple):
        out["reference_books"] = list(out["reference_books"])
    # datetimes → ISO + ms
    sa = op.starts_at
    out["starts_at"] = sa.isoformat() if sa is not None else None
    out["starts_at_ms"] = op.starts_at_ms
    ca = op.closes_at
    out["closes_at"] = ca.isoformat() if ca is not None else None
    return out


async def _scan_one(scanner: OpportunityScanner) -> DomainSnapshot:
    domain = scanner.domain
    try:
        status: DomainStatus = await scanner.status()
    except Exception as exc:
        logger.warning("opportunities.%s status() raised: %s", domain, exc)
        status = DomainStatus(
            domain=domain,
            status=OpportunityStatus.UNKNOWN,
            season_label="unknown",
        )

    op_dicts: list[dict[str, Any]] = []
    err: str | None = None
    # Gate: skip scan() when the domain is OFFSEASON.  The status badge +
    # next_milestone ("Regular season · ~Oct 1") still render in the pane; we
    # just don't show a wall of low-signal next-season futures.
    #
    # ONLY gate on OFFSEASON — preseason futures are legitimately relevant so
    # let those through.  UNKNOWN/DORMANT fall through to scan() so a status()
    # failure never silently empties a live domain.
    if status.status is OpportunityStatus.OFFSEASON:
        logger.debug("opportunities.%s offseason — skipping scan()", domain)
    else:
        try:
            opps = await scanner.scan()
            # Scanners intentionally emit both sides of each binary game (NO on
            # A == YES on B); collapse them to the single highest-edge side so
            # the Sports page doesn't present the Kalshi correlated-bet trap.
            op_dicts = [_opportunity_to_dict(o) for o in dedupe_event_opportunities(opps)]
        except Exception as exc:
            logger.warning("opportunities.%s scan() raised: %s", domain, exc)
            err = str(exc)

    return DomainSnapshot(
        domain=domain,
        status=status.status.value,
        season_label=status.season_label,
        next_milestone=status.next_milestone,
        notes=status.notes,
        opportunities=op_dicts,
        scanner_error=err,
    )


async def compute_snapshot(
    scanners: list[OpportunityScanner],
    *,
    stale_after_s: int = DEFAULT_STALE_AFTER_S,
) -> OpportunitySnapshot:
    """Run all scanners concurrently. Errors per-scanner are isolated."""
    results = await asyncio.gather(
        *[_scan_one(s) for s in scanners],
        return_exceptions=False,  # _scan_one already swallows
    )
    snap = OpportunitySnapshot(
        last_updated=datetime.now(UTC).isoformat(),
        stale_after_s=stale_after_s,
        domains={ds.domain: ds for ds in results},
    )
    return snap


# ────────────────────────────────────────────────────────────────────────
# CACHE
# ────────────────────────────────────────────────────────────────────────


class SnapshotCache:
    """In-process cache with optional JSON persistence.

    Single-writer guarded by an :class:`asyncio.Lock` so concurrent
    refresh calls don't double-fan-out scanners (which makes external
    API calls and DB queries — wasteful and rate-limit-relevant).
    """

    def __init__(
        self,
        scanner_factory,  # callable returning list[OpportunityScanner]
        *,
        stale_after_s: int = DEFAULT_STALE_AFTER_S,
        persist_path: Path | None = DEFAULT_PERSIST_PATH,
    ) -> None:
        self._scanner_factory = scanner_factory
        self._stale_after_s = stale_after_s
        self._persist_path = persist_path
        self._snapshot: OpportunitySnapshot | None = None
        self._lock = asyncio.Lock()

    @property
    def snapshot(self) -> OpportunitySnapshot | None:
        return self._snapshot

    @property
    def stale_after_s(self) -> int:
        """Staleness budget (seconds). Drives the dashboard's periodic
        background refresh cadence as well as the served snapshot's TTL."""
        return self._stale_after_s

    async def get_or_load(self) -> OpportunitySnapshot:
        """Return cached snapshot, loading from disk if process is fresh.

        First call after process boot tries to load the persisted JSON.
        If that fails or is missing, returns an empty snapshot — the
        dashboard renders the empty domain frames and the operator can
        click Refresh.
        """
        if self._snapshot is not None:
            return self._snapshot
        loaded = self._load_from_disk()
        if loaded is not None:
            self._snapshot = loaded
            return loaded
        # Empty placeholder so the dashboard has structure to render.
        self._snapshot = OpportunitySnapshot(
            last_updated=datetime.now(UTC).isoformat(),
            stale_after_s=self._stale_after_s,
            domains={},
        )
        return self._snapshot

    async def refresh(self, *, only_domain: str | None = None) -> OpportunitySnapshot:
        """Recompute the snapshot. Single-flight via the lock."""
        async with self._lock:
            scanners = self._scanner_factory()
            if only_domain is not None:
                scanners = [s for s in scanners if s.domain == only_domain]
            if only_domain is None or self._snapshot is None:
                snap = await compute_snapshot(
                    scanners,
                    stale_after_s=self._stale_after_s,
                )
                # If we did partial refresh but no prior snapshot, just
                # use it as-is.
                if only_domain is not None and self._snapshot is None:
                    self._snapshot = snap
                else:
                    self._snapshot = snap
            else:
                # Partial refresh: replace only the requested domain.
                partial = await compute_snapshot(
                    scanners,
                    stale_after_s=self._stale_after_s,
                )
                merged_domains = dict(self._snapshot.domains)
                merged_domains.update(partial.domains)
                self._snapshot = OpportunitySnapshot(
                    last_updated=partial.last_updated,
                    stale_after_s=self._stale_after_s,
                    domains=merged_domains,
                )
            self._persist_to_disk(self._snapshot)
            return self._snapshot

    # ── persistence ─────────────────────────────────────────────────
    def _load_from_disk(self) -> OpportunitySnapshot | None:
        if self._persist_path is None or not self._persist_path.is_file():
            return None
        try:
            raw = json.loads(self._persist_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.info("snapshot persist read failed: %s", exc)
            return None
        domains: dict[str, DomainSnapshot] = {}
        for k, v in (raw.get("domains") or {}).items():
            domains[k] = DomainSnapshot(
                domain=v.get("domain", k),
                status=v.get("status", "unknown"),
                season_label=v.get("season_label", ""),
                next_milestone=v.get("next_milestone"),
                notes=v.get("notes"),
                opportunities=list(v.get("opportunities") or []),
                scanner_error=v.get("scanner_error"),
            )
        return OpportunitySnapshot(
            last_updated=raw.get("last_updated") or datetime.now(UTC).isoformat(),
            stale_after_s=int(raw.get("stale_after_s") or self._stale_after_s),
            domains=domains,
        )

    def _persist_to_disk(self, snap: OpportunitySnapshot) -> None:
        if self._persist_path is None:
            return
        try:
            self._persist_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._persist_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(snap.to_dict(), indent=2), encoding="utf-8")
            tmp.replace(self._persist_path)
        except OSError as exc:
            logger.warning("snapshot persist write failed: %s", exc)
