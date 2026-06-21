"""Snapshot orchestrator + cache — pure unit tests with stub scanners."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from sibyl.monitoring.opportunities.base import (
    DomainStatus,
    EventOpportunity,
    OpportunityStatus,
)
from sibyl.monitoring.opportunities.snapshot import (
    SnapshotCache,
    compute_snapshot,
)


class _StubScanner:
    """Minimal scanner that lets tests inject status + opportunities."""

    def __init__(self, domain: str, status: OpportunityStatus, opps=None, raise_on_scan=False):
        self.domain = domain
        self._status = status
        self._opps = opps or []
        self._raise = raise_on_scan

    async def status(self, today=None):
        return DomainStatus(
            domain=self.domain,
            status=self._status,
            season_label=f"{self.domain.upper()} · {self._status.value}",
        )

    async def scan(self):
        if self._raise:
            raise RuntimeError("scan exploded")
        return self._opps


def _make_opp(contract_id="X-1", model_prob=0.50, ref_prob=None, event_id=None):
    return EventOpportunity(
        domain="nhl",
        contract_id=contract_id,
        # Distinct event per contract by default so the binary-pair dedup in
        # compute_snapshot doesn't collapse unrelated stub opps; a test wanting
        # to exercise dedup passes a shared event_id explicitly.
        event_id=event_id or contract_id,
        event_type="moneyline",
        title="A @ B",
        starts_at=datetime(2026, 5, 10, 23, 0, tzinfo=UTC),
        closes_at=None,
        status="scheduled",
        yes_ask_cents=40,
        yes_bid_cents=39,
        yes_last_cents=40,
        volume=100,
        open_interest=1000.0,
        model_prob=model_prob,
        model_confidence=0.7,
        reference_prob=ref_prob,
        edge_vs_market_cents=100 * model_prob - 40,
        edge_vs_reference_cents=(100 * ref_prob - 40) if ref_prob is not None else None,
        ev_per_dollar=((ref_prob or model_prob) - 0.40) / 0.40,
    )


class TestComputeSnapshot:
    @pytest.mark.asyncio
    async def test_runs_all_scanners_concurrently(self):
        s1 = _StubScanner("nhl", OpportunityStatus.PLAYOFFS, [_make_opp("A")])
        s2 = _StubScanner("mlb", OpportunityStatus.REGULAR_SEASON, [_make_opp("B"), _make_opp("C")])
        snap = await compute_snapshot([s1, s2])
        assert set(snap.domains.keys()) == {"nhl", "mlb"}
        assert len(snap.domains["nhl"].opportunities) == 1
        assert len(snap.domains["mlb"].opportunities) == 2
        assert snap.last_updated  # ISO string set
        assert snap.stale_after_s == 600

    @pytest.mark.asyncio
    async def test_one_scanner_exception_does_not_kill_others(self):
        s1 = _StubScanner("nhl", OpportunityStatus.PLAYOFFS, raise_on_scan=True)
        s2 = _StubScanner("mlb", OpportunityStatus.REGULAR_SEASON, [_make_opp("B")])
        snap = await compute_snapshot([s1, s2])
        assert "nhl" in snap.domains
        assert snap.domains["nhl"].scanner_error is not None
        assert "exploded" in snap.domains["nhl"].scanner_error
        assert len(snap.domains["nhl"].opportunities) == 0
        # MLB still produced its single opportunity.
        assert len(snap.domains["mlb"].opportunities) == 1

    @pytest.mark.asyncio
    async def test_serialization_round_trip(self):
        s = _StubScanner("nhl", OpportunityStatus.PLAYOFFS, [_make_opp("A", ref_prob=0.45)])
        snap = await compute_snapshot([s])
        d = snap.to_dict()
        # JSON-safe
        s_str = json.dumps(d)
        loaded = json.loads(s_str)
        assert loaded["domains"]["nhl"]["opportunities"][0]["contract_id"] == "A"
        # starts_at_ms is present alongside the ISO form
        assert loaded["domains"]["nhl"]["opportunities"][0]["starts_at_ms"] is not None
        assert loaded["domains"]["nhl"]["opportunities"][0]["starts_at"]


class TestOffseasonGate:
    """ST5 — OFFSEASON domains skip scan(); non-offseason domains still scan."""

    @pytest.mark.asyncio
    async def test_offseason_produces_empty_opportunities_without_calling_scan(self):
        """OFFSEASON domain: status block present, opportunities empty, scan() NOT called."""
        scan_called = {"n": 0}

        class _SpyScanner(_StubScanner):
            async def scan(self):
                scan_called["n"] += 1
                return [_make_opp("OFFSEASON-1")]

        scanner = _SpyScanner("nhl", OpportunityStatus.OFFSEASON)
        # Inject next_milestone so we can assert it passes through.
        scanner._next_milestone = "Regular season · ~Oct 1"

        # Patch status() to include the milestone.
        async def _status(today=None):
            return DomainStatus(
                domain="nhl",
                status=OpportunityStatus.OFFSEASON,
                season_label="NHL · Offseason",
                next_milestone="Regular season · ~Oct 1",
            )

        scanner.status = _status  # type: ignore[method-assign]

        snap = await compute_snapshot([scanner])

        assert scan_called["n"] == 0, "scan() must NOT be called during OFFSEASON"
        ds = snap.domains["nhl"]
        assert ds.status == "offseason"
        assert ds.season_label == "NHL · Offseason"
        assert ds.next_milestone == "Regular season · ~Oct 1"
        assert ds.opportunities == []
        assert ds.scanner_error is None

    @pytest.mark.asyncio
    async def test_regular_season_still_scans(self):
        """REGULAR_SEASON domain: scan() IS called and opportunities are returned."""
        scanner = _StubScanner("mlb", OpportunityStatus.REGULAR_SEASON, [_make_opp("MLB-1")])
        snap = await compute_snapshot([scanner])
        assert len(snap.domains["mlb"].opportunities) == 1

    @pytest.mark.asyncio
    async def test_playoffs_still_scans(self):
        """PLAYOFFS domain: scan() IS called."""
        scanner = _StubScanner("nhl", OpportunityStatus.PLAYOFFS, [_make_opp("NHL-P1")])
        snap = await compute_snapshot([scanner])
        assert len(snap.domains["nhl"].opportunities) == 1

    @pytest.mark.asyncio
    async def test_preseason_still_scans(self):
        """PRESEASON futures are relevant — scan() IS called (do not suppress)."""
        scanner = _StubScanner("nfl", OpportunityStatus.PRESEASON, [_make_opp("NFL-PRE-1")])
        snap = await compute_snapshot([scanner])
        assert len(snap.domains["nfl"].opportunities) == 1

    @pytest.mark.asyncio
    async def test_unknown_status_falls_back_to_scan(self):
        """UNKNOWN (e.g. status() failed) must NOT suppress scan — fall through."""
        scanner = _StubScanner("mlb", OpportunityStatus.UNKNOWN, [_make_opp("MLB-UNK-1")])
        snap = await compute_snapshot([scanner])
        assert len(snap.domains["mlb"].opportunities) == 1

    @pytest.mark.asyncio
    async def test_dormant_status_falls_back_to_scan(self):
        """DORMANT must NOT suppress scan — configured-but-disabled states fall through."""
        scanner = _StubScanner("crypto", OpportunityStatus.DORMANT, [_make_opp("CRYPTO-1")])
        snap = await compute_snapshot([scanner])
        assert len(snap.domains["crypto"].opportunities) == 1

    @pytest.mark.asyncio
    async def test_offseason_with_status_error_scans_normally(self):
        """If status() raises, the gate must NOT fire — scan() is called as usual."""
        scan_called = {"n": 0}

        class _ErrorStatusScanner(_StubScanner):
            async def status(self, today=None):
                raise RuntimeError("calendar API down")

            async def scan(self):
                scan_called["n"] += 1
                return [_make_opp("NHL-ERR-1")]

        scanner = _ErrorStatusScanner("nhl", OpportunityStatus.OFFSEASON)
        snap = await compute_snapshot([scanner])

        # status() failed → UNKNOWN fallback → gate does NOT fire → scan() runs
        assert scan_called["n"] == 1
        assert snap.domains["nhl"].status == "unknown"
        assert len(snap.domains["nhl"].opportunities) == 1


class TestSnapshotCache:
    @pytest.mark.asyncio
    async def test_get_or_load_returns_empty_on_first_call(self, tmp_path):
        cache = SnapshotCache(
            lambda: [_StubScanner("nhl", OpportunityStatus.PLAYOFFS)],
            persist_path=tmp_path / "snap.json",
        )
        snap = await cache.get_or_load()
        assert snap.domains == {}

    @pytest.mark.asyncio
    async def test_refresh_then_get_returns_cached(self, tmp_path):
        cache = SnapshotCache(
            lambda: [_StubScanner("nhl", OpportunityStatus.PLAYOFFS, [_make_opp("A")])],
            persist_path=tmp_path / "snap.json",
        )
        snap = await cache.refresh()
        assert "nhl" in snap.domains
        # Persisted to disk.
        assert (tmp_path / "snap.json").is_file()
        # Subsequent get_or_load returns the cached snapshot.
        again = await cache.get_or_load()
        assert again is snap

    @pytest.mark.asyncio
    async def test_partial_refresh_only_replaces_one_domain(self, tmp_path):
        # Initial: NHL has 1 opp, MLB has 1 opp.
        def factory_initial():
            return [
                _StubScanner("nhl", OpportunityStatus.PLAYOFFS, [_make_opp("A")]),
                _StubScanner("mlb", OpportunityStatus.REGULAR_SEASON, [_make_opp("B")]),
            ]

        cache = SnapshotCache(factory_initial, persist_path=tmp_path / "snap.json")
        await cache.refresh()
        assert len(cache.snapshot.domains["nhl"].opportunities) == 1
        assert len(cache.snapshot.domains["mlb"].opportunities) == 1

        # Now only re-run NHL; expect MLB preserved.
        def factory_partial():
            return [
                _StubScanner("nhl", OpportunityStatus.PLAYOFFS, [_make_opp("A2"), _make_opp("A3")]),
                _StubScanner("mlb", OpportunityStatus.REGULAR_SEASON, [_make_opp("BX")]),
            ]

        cache._scanner_factory = factory_partial  # type: ignore[attr-defined]
        await cache.refresh(only_domain="nhl")
        # NHL has 2 new opps; MLB still has the original "B".
        assert len(cache.snapshot.domains["nhl"].opportunities) == 2
        assert cache.snapshot.domains["mlb"].opportunities[0]["contract_id"] == "B"

    @pytest.mark.asyncio
    async def test_persistence_round_trip(self, tmp_path):
        path = tmp_path / "snap.json"
        cache1 = SnapshotCache(
            lambda: [_StubScanner("nhl", OpportunityStatus.PLAYOFFS, [_make_opp("A")])],
            persist_path=path,
        )
        await cache1.refresh()
        # Fresh cache instance reads from disk.
        cache2 = SnapshotCache(lambda: [], persist_path=path)
        snap = await cache2.get_or_load()
        assert "nhl" in snap.domains
        assert snap.domains["nhl"].opportunities[0]["contract_id"] == "A"

    def test_stale_after_s_property_exposes_configured_value(self, tmp_path):
        # The dashboard's periodic refresh loop reads this to set its cadence.
        cache = SnapshotCache(lambda: [], stale_after_s=123, persist_path=tmp_path / "s.json")
        assert cache.stale_after_s == 123

    @pytest.mark.asyncio
    async def test_concurrent_refreshes_serialise(self, tmp_path):
        # Two concurrent refresh() calls should not double-fan-out scanners.
        call_count = {"n": 0}

        def factory():
            call_count["n"] += 1
            return [_StubScanner("nhl", OpportunityStatus.PLAYOFFS)]

        cache = SnapshotCache(factory, persist_path=tmp_path / "s.json")

        import asyncio

        await asyncio.gather(cache.refresh(), cache.refresh())
        # Lock serialises but both calls do execute (each gets the lock once);
        # this just ensures we don't crash on concurrency.
        assert call_count["n"] == 2
