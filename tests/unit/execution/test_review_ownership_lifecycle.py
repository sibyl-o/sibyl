"""#2394 round 3 (H3-r3-1, R3-REG-2): reviews that cross VENUE_SETTLEMENT_BOUND never wall
off a backfill arm. A LIFECYCLE simulation, ported from the reviewer's demo.

Every store reader here is derived from ONE in-memory capture table, each modelled on its
statement in ``sibyl.reality.determination_store``:

* ``uncaptured_settled_tickers`` -> ``_UNCAPTURED_SETTLED``: no usable finalized capture
  AND no outstanding review (the ownership rule); last capture ASC NULLS FIRST, newest
  settlement DESC; LIMIT.
* ``review_due_for_reask`` -> ``_REVIEW_DUE_FOR_REASK``: outstanding review started at or
  after ``review_since``; no capture after ``asked_before``; last capture ASC; LIMIT.
* ``finalized_due_for_reask`` -> ``_FINALIZED_DUE_FOR_REASK``: first usable finalized
  capture at or after ``finalized_since``; no outstanding review started at or after
  ``review_since``; no capture after ``asked_before``; last capture ASC; LIMIT.
* ``outstanding_review_timing`` / ``first_finalized_at``: the same chronology.

The model's fidelity to the real SQL is pinned on PostgreSQL by
``tests/integration/test_finalized_reask_pg.py::test_one_arm_owns_a_reviewed_ticker_from_
both_sides_of_the_bound``. The real ``LiveTrader._capture_venue_determinations`` selects;
only the venue and the DB are stood in for. The reviews are never handed in past the
bound: they enter review, are asked through the real code, and cross it by the clock.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

# The module, never its Test* class: a class bound here is collected (and run) here too.
from tests.unit.execution import test_venue_determination_capture as _capture

S0 = datetime(2026, 10, 1, 12, tzinfo=UTC)
HEALTHY = "KXHIGHCHI-26OCT12-B75.5"


class _World:
    def __init__(self, reviewed: list[str], settled_at: datetime) -> None:
        self.wall = S0
        self.reviewed = reviewed
        self.settled: dict[str, datetime] = {t: settled_at for t in reviewed}
        # ticker -> [(fetched_at, status, result)]
        self.rows: dict[str, list[tuple[datetime, str, str]]] = {}
        self.healthy_final_from = S0

    # ── the venue ──
    def venue(self, t: str) -> tuple[str, str]:
        if t == HEALTHY:
            final = self.wall >= self.healthy_final_from
            return ("finalized", "yes") if final else ("determined", "yes")
        return ("disputed", "")  # a review the venue never answers

    # ── the chronology (the SQL fragments) ──
    @staticmethod
    def _usable_final(r: tuple[datetime, str, str]) -> bool:
        return r[1] == "finalized" and r[2] != ""

    def _last(self, t: str) -> datetime | None:
        return max((r[0] for r in self.rows.get(t, [])), default=None)

    def _review_start(self, t: str) -> datetime | None:
        rs = self.rows.get(t, [])
        starts = [
            r[0]
            for r in rs
            if r[1] in ("disputed", "amended")
            and not any(f[1] == "finalized" and f[0] > r[0] for f in rs)
        ]
        return min(starts, default=None)

    def _first_final(self, t: str) -> datetime | None:
        return min((r[0] for r in self.rows.get(t, []) if self._usable_final(r)), default=None)

    def _order(self, cands: list[str]) -> list[str]:
        far_past = datetime.min.replace(tzinfo=UTC)
        return sorted(
            cands,
            key=lambda t: (
                self._last(t) is not None,  # NULLS FIRST
                self._last(t) or far_past,
                -self.settled[t].timestamp(),
                t,
            ),
        )

    # ── the store readers ──
    def uncaptured(self, domain, *, since, limit, db=None):
        cands = [
            t
            for t, s in self.settled.items()
            if s >= since
            and not any(self._usable_final(r) for r in self.rows.get(t, []))
            and self._review_start(t) is None
        ]
        return self._order(cands)[: int(limit)]

    def review_due(self, domain, *, review_since, asked_before, limit, db=None):
        cands = [
            t
            for t in self.settled
            if (st := self._review_start(t)) is not None
            and st >= review_since
            and not any(r[0] > asked_before for r in self.rows.get(t, []))
        ]
        return self._order(cands)[: int(limit)]

    def reask_due(
        self, domain, *, finalized_since, asked_before, limit, review_since=None, db=None
    ):
        # ``review_since`` defaults to None (no exclusion) only so the pre-round-3 call,
        # which did not pass it, runs this model too: a red there must fail on its
        # selection, never on a TypeError the backfill swallows. The call's arguments are
        # pinned in test_venue_determination_capture.py.
        cands = [
            t
            for t in self.settled
            if (ff := self._first_final(t)) is not None
            and ff >= finalized_since
            and (review_since is None or (st := self._review_start(t)) is None or st < review_since)
            and not any(r[0] > asked_before for r in self.rows.get(t, []))
        ]
        return self._order(cands)[: int(limit)]

    def timing(self, tickers, *, domain, db=None):
        return {
            t: (st, self._last(t))
            for t in set(tickers)
            if (st := self._review_start(t)) is not None
        }

    def first_final(self, tickers, *, db=None):
        return {t: ff for t in set(tickers) if (ff := self._first_final(t)) is not None}


def _install(monkeypatch, world: _World):
    import sibyl.execution.live_trader as lt
    import sibyl.reality.determination_store as store_mod
    import sibyl.reality.kalshi_determination as fetch_mod

    events: list = []
    batches: list = []
    _capture._patch_capture(monkeypatch, events, captured_batches=batches)

    def _fetch(tickers, **_kw):
        batch = tuple(tickers)
        batches.append(batch)
        for t in batch:
            status, result = world.venue(t)
            yield fetch_mod.VenueDetermination(
                requested_ticker=t,
                venue_ticker=t,
                venue_result=result,
                venue_status=status,
                fetched_at=world.wall,
                source_url="u",
            )

    class _Store:
        def __init__(self, db=None):
            pass

        def record_many(self, determinations, *, domain):
            summary = store_mod.CaptureSummary(domain=domain)
            for det in determinations:
                summary.n_attempted += 1
                summary.n_recorded += 1
                world.rows.setdefault(det.requested_ticker, []).append(
                    (world.wall, det.venue_status, det.venue_result)
                )
                if det.venue_status == "finalized" and det.venue_result:
                    summary.n_usable += 1
                    summary.terminal_tickers.add(det.requested_ticker)
            return summary

    monkeypatch.setattr(fetch_mod, "fetch_determinations", _fetch)
    monkeypatch.setattr(store_mod, "DeterminationStore", _Store)
    monkeypatch.setattr(store_mod, "uncaptured_settled_tickers", world.uncaptured)
    monkeypatch.setattr(store_mod, "review_due_for_reask", world.review_due)
    monkeypatch.setattr(store_mod, "finalized_due_for_reask", world.reask_due)
    monkeypatch.setattr(store_mod, "first_finalized_at", world.first_final)
    monkeypatch.setattr(store_mod, "outstanding_review_timing", world.timing)
    clock = _capture.TestAFinalizedMarketIsAskedAgain._Clock()
    monkeypatch.setattr(lt, "time", clock)
    monkeypatch.setattr(lt, "_determination_wall_now", lambda: world.wall)
    return _capture._weather_trader([], events), batches, clock


def test_the_model_stands_for_the_statements():
    """The model above is honest only while the statements hold the ownership clause it
    models: the uncaptured arm and the re-ask arm each read the outstanding review's
    start (what the clause DOES is pinned on PostgreSQL)."""
    import sibyl.reality.determination_store as store_mod

    clause = store_mod._OUTSTANDING_REVIEW_START_SQL
    assert f"AND {clause} IS NULL" in store_mod._UNCAPTURED_SETTLED
    assert f"AND COALESCE({clause} < %s, TRUE)" in store_mod._FINALIZED_DUE_FOR_REASK
    assert f"AND {clause} >= %s" in store_mod._REVIEW_DUE_FOR_REASK


def _sweep_hourly(world: _World, trader, clock, hours: int, on_hour=None) -> None:
    for _ in range(hours):
        if on_hour is not None:
            on_hour(world)
        trader._capture_venue_determinations("weather", set())
        clock.now += 3600.0
        world.wall += timedelta(hours=1)


@pytest.mark.parametrize(
    "n_reviews", [200, 199], ids=["200-reviews-cross-the-bound", "CONTROL-199"]
)
def test_reviews_past_the_bound_never_wall_off_the_uncaptured_arm(monkeypatch, n_reviews):
    """H3-r3-1. N settled rows on a determined fallback go under a review the venue never
    answers, are asked through the real code, and cross the 10-day bound. A HEALTHY row
    settles on day 11 as determined, and the venue finalizes it on day 13. Held in the
    uncaptured arm past the bound, the N frozen reviews took the head of its LIMIT 200
    for good and the healthy row was never asked again; the arm now never holds an
    outstanding review, so it is asked and its finalized verdict captured."""
    reviewed = [f"KXHIGHNY-26SEP30-REV{i:03d}" for i in range(n_reviews)]
    world = _World(reviewed, S0 - timedelta(days=1))
    for t in reviewed:
        world.rows[t] = [(S0 - timedelta(days=1), "determined", "yes")]
    world.healthy_final_from = S0 + timedelta(days=13)
    trader, _, clock = _install(monkeypatch, world)

    def _healthy_settles(w: _World) -> None:
        if w.wall == S0 + timedelta(days=11):
            w.settled[HEALTHY] = w.wall
            w.rows[HEALTHY] = [(w.wall, "determined", "yes")]

    _sweep_hourly(world, trader, clock, 16 * 24, _healthy_settles)
    assert world._first_final(HEALTHY) is not None, world.rows[HEALTHY]
    # the lifecycle really ran: each review was asked on the 24 h cadence inside its
    # bound, and not after it (a never-finalized market past the bound is nobody's)
    asks = [r[0] for r in world.rows[reviewed[0]] if r[1] == "disputed"]
    assert len(asks) >= 9 and max(asks) - min(asks) <= timedelta(days=10)


@pytest.mark.parametrize("n_reviews", [200, 199], ids=["200-reviews-past-the-bound", "CONTROL-199"])
def test_reviews_past_the_bound_never_wall_off_the_re_ask_arm(monkeypatch, n_reviews):
    """The same shape in the #2396 re-ask arm (R3-REG-2). N FINALIZED markets went under a
    review the venue never answers, 11 days ago, so the review arm no longer offers them
    and the re-ask arm does. HEALTHY was finalized 8 days ago and is due its re-ask. Held
    by a ``_due`` that refused every past-bound review, the N took the head of the arm's
    LIMIT 200 for good; owned by the re-ask arm, they are asked on its terminal rule and
    rotate, so HEALTHY is re-asked too. 199 is the CONTROL for the wall (HEALTHY reached
    with 199 even by the old ``_due``); the review asked again is R3-REG-2 itself, so the
    old ``_due`` fails that in both."""
    reviewed = [f"KXHIGHNY-26SEP10-REV{i:03d}" for i in range(n_reviews)]
    world = _World(reviewed, S0 - timedelta(days=21))
    for t in reviewed:
        world.rows[t] = [
            (S0 - timedelta(days=20), "finalized", "yes"),
            (S0 - timedelta(days=11), "disputed", ""),
        ]
    world.settled[HEALTHY] = S0 - timedelta(days=9)
    world.rows[HEALTHY] = [(S0 - timedelta(days=8), "finalized", "yes")]
    trader, _, clock = _install(monkeypatch, world)
    _sweep_hourly(world, trader, clock, 2 * 24)
    assert world._last(HEALTHY) >= S0, world.rows[HEALTHY]  # the wall
    # and each review was asked again by the re-ask arm: still under review, never left
    # with nobody asking
    assert world._last(reviewed[0]) >= S0
