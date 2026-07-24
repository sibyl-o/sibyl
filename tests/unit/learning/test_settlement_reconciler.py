"""Tests for the M5 aged-open settlement reconciler (ADR-026).

Policy under test (panel-adjudicated 2026-07-24): cache replay wins → one
bounded bulk-API attempt → quarantine ONLY contracts the API pass definitively
checked; anything unverified stays open for the next pass. No price-derived
settlement exists (conservative-bias: quarantine can only make a model look
worse — the safe direction for a promotion gate).
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from sibyl.learning.settlement_reconciler import (
    QUARANTINE_REASON_API_LOST,
    SETTLE_REASON_API,
    SETTLE_REASON_CACHE,
    ApiFetchResult,
    SettlementReconciler,
    _load_result_cache,
    _settlement_time_for,
)
from sibyl.markets.base import ContractNotFoundError

NOW = datetime(2026, 7, 24, 12, 0, tzinfo=UTC)


class _FakeDb:
    """Answers the reconciler's two queries: aged-open SELECT + quarantine CTE."""

    def __init__(self, groups: list[dict[str, Any]]) -> None:
        self.groups = groups
        self.quarantine_calls: list[tuple[Any, ...]] = []

    def fetch_all_dicts(self, query: str, params: tuple = ()) -> list[dict[str, Any]]:
        assert "settled_at IS NULL" in query and "quarantined" in query
        return [dict(g) for g in self.groups]

    def execute_returning(self, query: str, params: tuple = ()):
        assert query.strip().startswith("WITH upd AS")
        assert "quarantined = TRUE" in query
        self.quarantine_calls.append(params)
        reason, cid, _domain = params
        assert reason == QUARANTINE_REASON_API_LOST
        n = sum(int(g["n_rows"]) for g in self.groups if g["contract_id"] == cid)
        return (n,)


class _FakeLedger:
    """Records mark_settled_forecasts calls; returns the group's row count."""

    def __init__(self, groups: list[dict[str, Any]]) -> None:
        self._groups = groups
        self.calls: list[dict[str, Any]] = []
        self.force_zero = False

    def mark_settled_forecasts(self, **kw: Any) -> int:
        self.calls.append(kw)
        if self.force_zero:
            return 0
        return sum(
            int(g["n_rows"])
            for g in self._groups
            if g["contract_id"] == kw["contract_id"]
            and str(g["model_id"]) == kw["model_id"]
            and g["model_version"] == kw["model_version"]
        )


def _group(cid: str, model: str = "crypto_v16b", mv: int = 1, n: int = 2) -> dict[str, Any]:
    return {
        "contract_id": cid,
        "model_id": model,
        "model_version": mv,
        "n_rows": n,
        "oldest_predicted_at": datetime(2026, 6, 29, tzinfo=UTC),
        "event_ticker": cid.rsplit("-", 1)[0],
    }


def _reconciler(
    groups: list[dict[str, Any]], cache_path: Any
) -> tuple[SettlementReconciler, _FakeDb, _FakeLedger]:
    db = _FakeDb(groups)
    ledger = _FakeLedger(groups)
    rec = SettlementReconciler(db, ledger=ledger, cache_path=cache_path, now_fn=lambda: NOW)
    return rec, db, ledger


def _write_cache(tmp_path, rows: list[dict[str, str]]):
    p = tmp_path / "settled.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return p


# ── cache loading ─────────────────────────────────────────────────────


def test_load_result_cache_skips_notfound_and_junk(tmp_path) -> None:
    p = _write_cache(
        tmp_path,
        [
            {"contract_id": "A", "result": "yes"},
            {"contract_id": "B", "result": "__notfound__"},  # sentinel ≠ result
            {"contract_id": "C", "result": "no"},
            {"contract_id": "D"},  # malformed
        ],
    )
    with (tmp_path / "junkline").open("w"):
        pass
    assert _load_result_cache(p) == {"A": "yes", "C": "no"}
    assert _load_result_cache(tmp_path / "missing.jsonl") == {}


# ── settlement-time parsing ───────────────────────────────────────────


def test_settlement_time_parses_alpha_ticker() -> None:
    # KXETH-26JUL0517-B1500 → 2026-07-05 17:00 ET = 21:00 UTC (EDT).
    dt = _settlement_time_for("KXETH-26JUL0517-B1500", fallback=NOW)
    assert dt.tzinfo is not None
    assert (dt.year, dt.month, dt.day) == (2026, 7, 5)
    assert dt != NOW


def test_settlement_time_falls_back_for_unparseable() -> None:
    assert _settlement_time_for("NOT-A-CRYPTO-TICKER", fallback=NOW) == NOW


# ── reconcile dispositions ────────────────────────────────────────────


def test_cache_settles_with_reconciler_cache_reason(tmp_path) -> None:
    groups = [_group("KXETH-26JUL0517-B1500"), _group("KXETH-26JUL0517-B1500", mv=2)]
    cache = _write_cache(tmp_path, [{"contract_id": "KXETH-26JUL0517-B1500", "result": "yes"}])
    rec, db, ledger = _reconciler(groups, cache)

    s = rec.reconcile("crypto", dry_run=False)

    assert s.n_contracts == 1
    assert s.n_settled_cache == 1 and s.n_settled_api == 0 and s.n_quarantined == 0
    assert s.n_rows_settled == 4  # both model-version groups, 2 rows each
    assert len(ledger.calls) == 2
    assert all(c["settle_reason"] == SETTLE_REASON_CACHE for c in ledger.calls)
    assert all(c["outcome"] is True for c in ledger.calls)  # "yes"
    assert all(c["realized_value"] is None for c in ledger.calls)
    assert db.quarantine_calls == []


def test_api_result_settles_with_reconciler_api_reason(tmp_path) -> None:
    groups = [_group("KXBTC-26JUL0517-B118000")]
    rec, _db, ledger = _reconciler(groups, tmp_path / "empty.jsonl")

    api = ApiFetchResult(
        results={"KXBTC-26JUL0517-B118000": "no"}, checked={"KXBTC-26JUL0517-B118000"}
    )
    s = rec.reconcile("crypto", dry_run=False, api=api)

    assert s.n_settled_api == 1 and s.n_settled_cache == 0 and s.n_quarantined == 0
    (call,) = ledger.calls
    assert call["settle_reason"] == SETTLE_REASON_API
    assert call["outcome"] is False  # "no"


def test_cache_wins_over_api(tmp_path) -> None:
    cid = "KXETH-26JUL0517-B1500"
    cache = _write_cache(tmp_path, [{"contract_id": cid, "result": "no"}])
    rec, _db, ledger = _reconciler([_group(cid)], cache)

    api = ApiFetchResult(results={cid: "yes"}, checked={cid})
    s = rec.reconcile("crypto", dry_run=False, api=api)

    assert s.n_settled_cache == 1 and s.n_settled_api == 0
    (call,) = ledger.calls
    assert call["settle_reason"] == SETTLE_REASON_CACHE
    assert call["outcome"] is False  # the cache's contemporaneous "no" wins


def test_quarantine_only_api_checked_contracts(tmp_path) -> None:
    checked_cid = "KXBTC-26JUL0517-B118000"
    unchecked_cid = "KXETH-26JUL0617-B1600"
    groups = [_group(checked_cid, n=3), _group(unchecked_cid, n=2)]
    rec, db, ledger = _reconciler(groups, tmp_path / "empty.jsonl")

    api = ApiFetchResult(results={}, checked={checked_cid})
    s = rec.reconcile("crypto", dry_run=False, api=api)

    assert s.n_quarantined == 1  # checked-and-still-missing → quarantined
    assert s.n_left_open == 1  # unchecked → left open for the next pass
    assert s.n_rows_quarantined == 3
    assert ledger.calls == []
    assert [p[1] for p in db.quarantine_calls] == [checked_cid]


def test_cache_only_run_never_quarantines(tmp_path) -> None:
    groups = [_group("KXBTC-26JUL0517-B118000")]
    rec, db, _ledger = _reconciler(groups, tmp_path / "empty.jsonl")

    s = rec.reconcile("crypto", dry_run=False, api=None)  # no API tier at all

    assert s.n_quarantined == 0
    assert s.n_left_open == 1
    assert db.quarantine_calls == []


def test_dry_run_writes_nothing(tmp_path) -> None:
    cid_cached = "KXETH-26JUL0517-B1500"
    cid_lost = "KXBTC-26JUL0517-B118000"
    cache = _write_cache(tmp_path, [{"contract_id": cid_cached, "result": "yes"}])
    rec, db, ledger = _reconciler([_group(cid_cached, n=2), _group(cid_lost, n=3)], cache)

    api = ApiFetchResult(results={}, checked={cid_lost})
    s = rec.reconcile("crypto", dry_run=True, api=api)

    # Full would-be disposition reported…
    assert s.n_settled_cache == 1 and s.n_quarantined == 1
    assert s.n_rows_settled == 2 and s.n_rows_quarantined == 3
    # …with ZERO writes.
    assert ledger.calls == [] and db.quarantine_calls == []


def test_settle_returning_zero_is_surfaced(tmp_path) -> None:
    cid = "KXETH-26JUL0517-B1500"
    cache = _write_cache(tmp_path, [{"contract_id": cid, "result": "yes"}])
    rec, _db, ledger = _reconciler([_group(cid)], cache)
    ledger.force_zero = True  # fail-soft settle path returned 0

    s = rec.reconcile("crypto", dry_run=False)

    assert s.n_rows_settled == 0
    assert any(cid in e for e in s.errors)


def test_empty_aged_open_short_circuits(tmp_path) -> None:
    rec, db, ledger = _reconciler([], tmp_path / "empty.jsonl")
    s = rec.reconcile("crypto", dry_run=False)
    assert s.n_contracts == 0 and s.n_aged_rows == 0
    assert ledger.calls == [] and db.quarantine_calls == []


# ── bulk-API fetch semantics ──────────────────────────────────────────


class _FakeClient:
    def __init__(
        self,
        markets_by_chunk: list[list[dict[str, Any]] | Exception] | None = None,
        events: dict[str, Any] | None = None,
    ) -> None:
        self._markets = list(markets_by_chunk or [])
        self._events = events or {}
        self.market_calls: list[list[str]] = []
        self.event_calls: list[str] = []

    async def get_markets(self, *, tickers: list[str]) -> list[dict[str, Any]]:
        self.market_calls.append(tickers)
        resp = self._markets.pop(0) if self._markets else []
        if isinstance(resp, Exception):
            raise resp
        return resp

    async def get_event(self, event_ticker: str) -> dict[str, Any]:
        self.event_calls.append(event_ticker)
        resp = self._events.get(event_ticker)
        if resp is None:
            raise ContractNotFoundError(event_ticker)
        if isinstance(resp, Exception):
            raise resp
        return resp


def _fetch(rec: SettlementReconciler, client: _FakeClient, groups: list[dict[str, Any]]):
    return asyncio.run(rec._fetch_api_results(client, groups))


def test_api_chunk_success_marks_checked_and_collects_results(tmp_path) -> None:
    g1, g2 = _group("KXBTC-26JUL0517-B118000"), _group("KXBTC-26JUL0517-B119000")
    rec, _db, _ledger = _reconciler([g1, g2], tmp_path / "empty.jsonl")
    client = _FakeClient(
        markets_by_chunk=[[{"ticker": "KXBTC-26JUL0517-B118000", "result": "yes"}]],
        # The result-less straggler's event lookup 404s → authoritative gone.
        events={},
    )

    out = _fetch(rec, client, [g1, g2])

    assert out.results == {"KXBTC-26JUL0517-B118000": "yes"}
    # BOTH tickers checked by the successful chunk (absent = rotated out).
    assert out.checked >= {"KXBTC-26JUL0517-B118000", "KXBTC-26JUL0517-B119000"}
    assert out.n_errors == 0


def test_api_chunk_transport_error_leaves_unchecked(tmp_path) -> None:
    g = _group("KXBTC-26JUL0517-B118000")
    rec, _db, _ledger = _reconciler([g], tmp_path / "empty.jsonl")
    client = _FakeClient(
        markets_by_chunk=[RuntimeError("boom")],
        events={"KXBTC-26JUL0517": RuntimeError("also down")},
    )

    out = _fetch(rec, client, [g])

    assert out.results == {}
    assert out.checked == set()  # nothing verified → nothing quarantine-eligible
    assert out.n_errors == 2


def test_api_event_404_is_authoritative_not_an_error(tmp_path) -> None:
    g = _group("KXBTC-26JUL0517-B118000")
    rec, _db, _ledger = _reconciler([g], tmp_path / "empty.jsonl")
    client = _FakeClient(markets_by_chunk=[RuntimeError("chunk down")], events={})

    out = _fetch(rec, client, [g])

    assert out.checked == {"KXBTC-26JUL0517-B118000"}  # event 404 = rotated out
    assert out.n_errors == 1  # only the chunk failure counts


def test_api_event_lookup_recovers_result(tmp_path) -> None:
    g = _group("KXETH-26JUL0517-B1500")
    rec, _db, _ledger = _reconciler([g], tmp_path / "empty.jsonl")
    client = _FakeClient(
        markets_by_chunk=[[]],
        events={
            "KXETH-26JUL0517": {"markets": [{"ticker": "KXETH-26JUL0517-B1500", "result": "no"}]}
        },
    )

    out = _fetch(rec, client, [g])

    assert out.results == {"KXETH-26JUL0517-B1500": "no"}
    assert "KXETH-26JUL0517-B1500" in out.checked
    assert client.event_calls == ["KXETH-26JUL0517"]


# ── discovery window ──────────────────────────────────────────────────


def test_find_aged_open_uses_measurement_health_window(tmp_path) -> None:
    """The reconciler acts on the SAME window the stale_open invariant pages on."""
    from sibyl.monitoring.measurement_health import STALE_OPEN_THRESHOLD_HOURS

    captured: dict[str, Any] = {}

    class _Db(_FakeDb):
        def fetch_all_dicts(self, query, params=()):
            captured["params"] = params
            return []

    rec = SettlementReconciler(
        _Db([]), ledger=_FakeLedger([]), cache_path=tmp_path / "c.jsonl", now_fn=lambda: NOW
    )
    rec.find_aged_open("crypto")
    domain, cutoff = captured["params"]
    assert domain == "crypto"
    age_hours = (NOW - cutoff).total_seconds() / 3600
    assert age_hours == pytest.approx(STALE_OPEN_THRESHOLD_HOURS["crypto"])


# ── panel-review fixes (2026-07-24): unresolved markets, class windows ────────


def test_present_but_unresolved_market_never_quarantined(tmp_path) -> None:
    """Panel blocker: a market the API RETURNS without a terminal result exists
    and is live — it must land in ``unresolved`` and never be quarantined."""
    g = _group("KXBTC-26DEC3117-B150000")
    rec, db, ledger = _reconciler([g], tmp_path / "empty.jsonl")
    client = _FakeClient(
        markets_by_chunk=[[{"ticker": "KXBTC-26DEC3117-B150000", "result": None}]],
        events={},
    )

    out = _fetch(rec, client, [g])
    assert "KXBTC-26DEC3117-B150000" in out.checked  # chunk succeeded
    assert "KXBTC-26DEC3117-B150000" in out.unresolved  # returned, not finalized
    assert out.results == {}

    s = rec.reconcile("crypto", dry_run=False, api=out)
    assert s.n_quarantined == 0
    assert s.n_api_unresolved == 1
    assert s.n_left_open == 1
    assert db.quarantine_calls == [] and ledger.calls == []


def test_event_404_on_guessed_ticker_does_not_promote_checked(tmp_path) -> None:
    """A 404 on a ticker we merely DERIVED (ledger event_ticker NULL) proves
    nothing about the contract — it must stay unchecked (never quarantined)."""
    g = _group("KXBTC-26JUL0517-B118000")
    g["event_ticker"] = None  # ledger column missing → pass 2 guesses
    rec, _db, _ledger = _reconciler([g], tmp_path / "empty.jsonl")
    client = _FakeClient(markets_by_chunk=[RuntimeError("chunk down")], events={})

    out = _fetch(rec, client, [g])

    assert out.checked == set()  # guessed-404 promotes nothing
    assert out.n_errors == 1  # only the chunk failure counts


def test_find_aged_open_applies_class_overrides(tmp_path) -> None:
    """The discovery query shares aged_open_predicate — NFL gets the CASE
    per-class cutoff, so in-window season futures are never swept."""
    from sibyl.monitoring.measurement_health import (
        STALE_OPEN_CLASS_OVERRIDES,
        STALE_OPEN_THRESHOLD_HOURS,
    )

    captured: dict[str, Any] = {}

    class _Db(_FakeDb):
        def fetch_all_dicts(self, query, params=()):
            captured["query"] = query
            captured["params"] = params
            return []

    rec = SettlementReconciler(
        _Db([]), ledger=_FakeLedger([]), cache_path=tmp_path / "c.jsonl", now_fn=lambda: NOW
    )
    rec.find_aged_open("nfl")
    assert "CASE WHEN contract_id LIKE %s THEN predicted_at < %s" in captured["query"]
    (pattern, hours) = STALE_OPEN_CLASS_OVERRIDES["nfl"][0]
    domain, p_pattern, p_class_cutoff, p_default_cutoff = captured["params"]
    assert domain == "nfl"
    assert p_pattern == pattern
    assert (NOW - p_class_cutoff).total_seconds() / 3600 == pytest.approx(hours)
    assert (NOW - p_default_cutoff).total_seconds() / 3600 == pytest.approx(
        STALE_OPEN_THRESHOLD_HOURS["nfl"]
    )

    # Explicit window_hours is the operator escape hatch — plain cutoff.
    rec.find_aged_open("nfl", window_hours=12)
    assert "CASE" not in captured["query"]
    domain2, cutoff2 = captured["params"]
    assert domain2 == "nfl"
    assert (NOW - cutoff2).total_seconds() / 3600 == pytest.approx(12)


def test_quarantine_zero_rows_is_surfaced(tmp_path) -> None:
    cid = "KXBTC-26JUL0517-B118000"
    rec, db, _ledger = _reconciler([_group(cid)], tmp_path / "empty.jsonl")

    def _zero_rows(query, params=()):
        db.quarantine_calls.append(params)
        return (0,)

    db.execute_returning = _zero_rows  # racing settle / anomaly

    s = rec.reconcile("crypto", dry_run=False, api=ApiFetchResult(checked={cid}))

    assert s.n_quarantined == 1 and s.n_rows_quarantined == 0
    assert any(cid in e for e in s.errors)


def test_pass2_result_resolves_pass1_unresolved(tmp_path) -> None:
    """A market unresolved in pass 1 but finalized per the event endpoint must
    settle, not stay stuck in ``unresolved``."""
    g = _group("KXETH-26JUL0517-B1500")
    rec, _db, _ledger = _reconciler([g], tmp_path / "empty.jsonl")
    client = _FakeClient(
        markets_by_chunk=[[{"ticker": "KXETH-26JUL0517-B1500", "result": ""}]],
        events={
            "KXETH-26JUL0517": {"markets": [{"ticker": "KXETH-26JUL0517-B1500", "result": "yes"}]}
        },
    )

    out = _fetch(rec, client, [g])

    assert out.results == {"KXETH-26JUL0517-B1500": "yes"}
    assert "KXETH-26JUL0517-B1500" not in out.unresolved
