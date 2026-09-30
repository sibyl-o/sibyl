"""``scripts/quarantine_weather_post_cutoff_quotes.py``: the weather cohort legs whose
QUOTE was observed after the forecast cutoff (tau's ruling, 2026-09-30).

The selection, the zones, both cutoff bounds and the scorer's reading after the
quarantine are driven here. The SQL (the cohort filters, the write, idempotence, the
restore) is pinned on real Postgres in
``tests/integration/test_quarantine_weather_post_cutoff_quotes_pg.py``, because a double
that ignores the query text cannot fail a dropped predicate.
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sibyl.research import weather_fitness as wf
from unit.research.test_weather_venue_fitness import _FakeDB

_SPEC_PATH = (
    Path(__file__).resolve().parents[3] / "scripts" / "quarantine_weather_post_cutoff_quotes.py"
)


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("_q_wx_post_cutoff", _SPEC_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # a dataclass resolves its module through sys.modules
    spec.loader.exec_module(mod)
    return mod


Q = _load()

NY = "WX:DAILY_HIGH:2026-09-22:NY"
#: 10:00 EDT on 2026-09-22.
NY_CUTOFF = datetime(2026, 9, 22, 14, 0, tzinfo=UTC)
US = timedelta(microseconds=1)
HOUR = timedelta(hours=1)


def _row(pid: str, leg: str, predicted: datetime, quoted: datetime | None, *,
         event: str = NY, p: float = 0.3) -> dict[str, Any]:  # fmt: skip
    """A cohort row as the scan returns it, plus the columns the scorer reads."""
    return {
        "prediction_id": pid,
        "contract_id": f"KXHIGHNY-26SEP22-{leg}",
        "event_ticker": event,
        "predicted_at": predicted,
        "quote_observed_at": quoted,
        "predicted_prob": p,
        "side": "yes",
        "quote_bid_cents": 20,
        "quote_ask_cents": 30,
    }


def _flagged(rows: list[dict[str, Any]]) -> list[str]:
    return [r["prediction_id"] for r in Q.classify(rows).to_flag]


def test_the_oracle_is_the_scorers_own():
    """Imported, never retyped: this script and the scorer cannot disagree about the
    cutoff instant, the event's place, or which rows are scored."""
    assert Q.forecast_cutoff_utc is wf.forecast_cutoff_utc
    assert Q._parse_event_key is wf._parse_event_key
    assert Q.COHORT_STRATEGY == wf.COHORT_STRATEGY == "weather_baseline"
    assert Q.WEATHER_FITNESS_EPOCH_UTC == wf.WEATHER_FITNESS_EPOCH_UTC
    assert Q.REASON == "weather: quote observed after the forecast cutoff (look-ahead)"


def _where(sql: str) -> set[str]:
    """The WHERE clauses of a statement, one per ``AND``, whitespace normalised."""
    where = " ".join(sql.split()).split(" WHERE ", 1)[1].split(" ORDER BY ", 1)[0]
    return {clause.strip() for clause in where.split(" AND ")}


def test_the_scan_is_the_scorers_cohort_less_its_window_plus_a_quote_time():
    """The scan's WHERE is written out here, so it is pinned clause by clause against
    ``weather_fitness._COHORT_SQL`` (tau, 2026-09-30). It drops only the settlement window:
    unsettled rows are scanned too, since they will be scored once they settle. It adds
    only the quote time. A clause added to the scorer's cohort turns this red until the
    scan is reviewed."""
    cohort = _where(wf._COHORT_SQL)
    scan = {
        c.replace("%(domain)s", "'weather'")
        .replace("%(strategy)s", "%s")
        .replace("%(epoch)s", "%s")
        for c in _where(Q._SCAN)
    }
    assert cohort - scan == {"settled_at IS NOT NULL", "settled_at >= %s", "settled_at < %s"}
    assert scan - cohort == {"quote_observed_at IS NOT NULL"}


def test_a_leg_quoted_after_the_cutoff_is_selected_and_one_quoted_before_is_not():
    """The finding: a pass predicted before the cutoff, gap-filled with a leg whose quote
    was observed after it. The leg quoted before the cutoff is a forecast; it stays."""
    rows = [
        _row("clean", "B67.5", NY_CUTOFF - HOUR, NY_CUTOFF - HOUR),
        _row("leaked", "B69.5", NY_CUTOFF - HOUR, NY_CUTOFF + HOUR / 2),
    ]
    scan = Q.classify(rows)
    assert _flagged(rows) == ["leaked"]
    assert scan.quote_before_cutoff == 1 and scan.predicted_after_cutoff == 0
    assert scan.by_city_date() == {("NY", "2026-09-22"): 1}


def test_a_quote_exactly_at_the_cutoff_is_look_ahead_and_one_microsecond_before_is_not():
    """The quote bound is `>=`, pinned from both sides at the exact instant."""
    rows = [
        _row("at", "B67.5", NY_CUTOFF - HOUR, NY_CUTOFF),
        _row("before", "B69.5", NY_CUTOFF - HOUR, NY_CUTOFF - US),
    ]
    assert _flagged(rows) == ["at"]


def test_a_pass_predicted_at_the_cutoff_is_left_to_the_scorer():
    """The prediction bound, pinned from both sides: a row predicted AT the cutoff is
    already excluded by the scorer (after_forecast_cutoff) and is left alone; one
    predicted a microsecond before, with its quote at the cutoff, is look-ahead."""
    rows = [
        _row("scorer-excludes", "B67.5", NY_CUTOFF, NY_CUTOFF + HOUR),
        _row("leaked", "B69.5", NY_CUTOFF - US, NY_CUTOFF),
    ]
    scan = Q.classify(rows)
    assert _flagged(rows) == ["leaked"]
    assert scan.predicted_after_cutoff == 1


@pytest.mark.parametrize(
    ("event", "cutoff"),
    [
        ("WX:DAILY_HIGH:2026-09-28:DEN", datetime(2026, 9, 28, 16, 0, tzinfo=UTC)),
        ("WX:DAILY_HIGH:2026-09-28:LAX", datetime(2026, 9, 28, 17, 0, tzinfo=UTC)),
        ("WX:DAILY_HIGH:2027-01-15:DEN", datetime(2027, 1, 15, 17, 0, tzinfo=UTC)),
    ],
    ids=["DEN-daylight", "LAX-daylight", "DEN-standard"],
)
def test_the_cutoff_is_10_local_in_the_stations_own_zone(event, cutoff):
    """Hand-computed UTC instants: Denver 10:00 MDT = 16:00Z and MST = 17:00Z; Los
    Angeles 10:00 PDT = 17:00Z. A cutoff taken in another zone (UTC, New York, or a
    fixed offset across the DST change) moves the bound and one of these goes red."""
    rows = [
        _row("at", "B1", cutoff - HOUR, cutoff, event=event),
        _row("before", "B2", cutoff - HOUR, cutoff - US, event=event),
    ]
    assert _flagged(rows) == ["at"]


@pytest.mark.parametrize(
    "event", ["KXHIGHNY-26SEP22", "WX:DAILY_HIGH:not-a-date:NY", "WX:DAILY_HIGH:2026-09-22:ZZZ"],
    ids=["not-an-event-key", "bad-date", "unknown-city"],
)  # fmt: skip
def test_an_event_that_cannot_be_placed_is_reported_never_flagged(event):
    """No station calendar, no cutoff: refusing to guess, the row is kept and listed."""
    rows = [_row("unplaceable", "B1", NY_CUTOFF - HOUR, NY_CUTOFF + HOUR, event=event)]
    scan = Q.classify(rows)
    assert scan.to_flag == [] and [r["prediction_id"] for r in scan.unplaceable] == ["unplaceable"]


def test_the_scorer_prices_the_quarantined_leg_as_rest_of_ladder_and_keeps_the_event():
    """Driven through the REAL scorer. Before: the leaked leg is a priced cell of its
    event. After the quarantine (the flagged row leaves the cohort, which is what
    ``_COHORT_SQL``'s ``NOT COALESCE(quarantined, FALSE)`` does; pinned on PG): the leg is
    in the event's rest-of-ladder cell, one more leg is unpriced, and the event is still
    scored."""
    legs = ("KXHIGHNY-26SEP22-B67.5", "KXHIGHNY-26SEP22-B69.5", "KXHIGHNY-26SEP22-T70")
    captures = {t: ["yes" if t.endswith("B69.5") else "no"] for t in legs}
    rows = [
        _row("a", "B67.5", NY_CUTOFF - 2 * HOUR, NY_CUTOFF - 2 * HOUR, p=0.2),
        _row("leaked", "B69.5", NY_CUTOFF - 2 * HOUR, NY_CUTOFF + HOUR, p=0.5),
        _row("c", "T70", NY_CUTOFF - 2 * HOUR, NY_CUTOFF - 2 * HOUR, p=0.3),
    ]
    window = {"window_start": datetime(2026, 9, 20, tzinfo=UTC),
              "window_end": datetime(2026, 9, 30, tzinfo=UTC)}  # fmt: skip
    leaked = "KXHIGHNY-26SEP22-B69.5"

    before = wf.load_weather_fitness_rows(_FakeDB(cohort=rows, captures=captures), **window)
    assert [r.is_rest for r in before.rows if r.contract_id == leaked] == [False]

    flagged = set(_flagged(rows))
    assert flagged == {"leaked"}
    kept = [r for r in rows if r["prediction_id"] not in flagged]
    after = wf.load_weather_fitness_rows(_FakeDB(cohort=kept, captures=captures), **window)
    assert after.n_events == before.n_events == 1
    assert after.unpriced_legs == before.unpriced_legs + 1
    assert [r.is_rest for r in after.rows if r.contract_id == leaked] == [True]
    assert all(not r.is_rest for r in after.rows if r.contract_id != leaked)


class _Ledger:
    """``run``'s handles over hand-built scan rows. The UPDATE's own predicate is
    Postgres's (pinned there); this records what was sent. ``lands`` is how many
    selected rows a re-read finds flagged (default: all of them); ``foreign`` are the
    rows already quarantined under another reason; ``restorable`` is the count a restore
    reads before and after its write."""

    def __init__(self, rows: list[dict[str, Any]], *, lands: int | None = None,
                 foreign: list[dict[str, Any]] | None = None,
                 restorable: tuple[int, int] = (0, 0)) -> None:  # fmt: skip
        self.rows, self.lands, self.foreign, self.executed = rows, lands, foreign or [], []
        self.restorable = list(restorable)

    def fetch_all_dicts(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        if sql is Q._SCAN:
            assert params == {"domain": "weather", "strategy": "weather_baseline",
                              "epoch": wf.WEATHER_FITNESS_EPOCH_UTC}  # fmt: skip
            return self.rows
        if sql is Q._SCAN_FOREIGN:
            assert params["reason"] == Q.REASON
            return self.foreign
        if sql is Q._COUNT_FLAGGED:
            return [{"n": len(params["ids"]) if self.lands is None else self.lands}]
        if sql is Q._COUNT_RESTORABLE:
            return [{"n": self.restorable.pop(0)}]
        raise AssertionError(f"unexpected statement: {sql[:60]!r}")

    def execute(self, sql: str, params: Any = None) -> None:
        self.executed.append((sql, params))


def test_a_dry_run_writes_nothing_and_prints_each_row_and_the_city_date_counts(capsys):
    db = _Ledger([_row("leaked", "B69.5", NY_CUTOFF - HOUR, NY_CUTOFF + HOUR)])
    assert Q.run(db) == 0
    assert db.executed == []
    out = capsys.readouterr().out
    assert "LOOK-AHEAD, to quarantine: 1" in out and "NY 2026-09-22: 1" in out
    assert "leaked KXHIGHNY-26SEP22-B69.5 predicted_at=2026-09-22T13:00:00+00:00" in out
    assert "quote_observed_at=2026-09-22T15:00:00+00:00 cutoff=2026-09-22T14:00:00+00:00" in out
    assert "DRY-RUN" in out


def test_apply_flags_exactly_the_selected_rows_with_the_reason(capsys):
    rows = [
        _row("clean", "B67.5", NY_CUTOFF - HOUR, NY_CUTOFF - HOUR),
        _row("leaked", "B69.5", NY_CUTOFF - HOUR, NY_CUTOFF + HOUR),
    ]
    db = _Ledger(rows)
    assert Q.run(db, apply=True) == 0
    assert db.executed == [(Q._FLAG, {"reason": Q.REASON, "ids": ["leaked"]})]
    assert "flagged 1 of 1 row(s)" in capsys.readouterr().out


def test_apply_with_nothing_selected_writes_nothing():
    db = _Ledger([_row("clean", "B67.5", NY_CUTOFF - HOUR, NY_CUTOFF - HOUR)])
    assert Q.run(db, apply=True) == 0
    assert db.executed == []


def test_apply_that_lands_short_exits_one(capsys):
    """Fewer rows carry the reason afterwards than were selected (another pass flagged
    one in between): said, and the exit code is 1."""
    db = _Ledger([_row("a", "B67.5", NY_CUTOFF - HOUR, NY_CUTOFF + HOUR),
                  _row("b", "B69.5", NY_CUTOFF - HOUR, NY_CUTOFF + HOUR)], lands=1)  # fmt: skip
    assert Q.run(db, apply=True) == 1
    assert "flagged 1 of 2 row(s)" in capsys.readouterr().out


def test_the_verify_counts_only_rows_flagged_true_with_the_reason():
    """Round 2 (OpenAI, Kimi): "landed" means quarantined IS TRUE with this reason, never
    the reason alone."""
    assert "quarantined IS TRUE AND quarantine_reason = %(reason)s" in " ".join(
        Q._COUNT_FLAGGED.split()
    )


def test_a_write_that_did_not_persist_exits_one(capsys):
    """Round 2: the write goes to one handle, and the re-read goes to ANOTHER (``main``
    opens a second). Here the write never persisted: the verify handle finds nothing
    flagged, and the exit code is 1."""
    rows = [_row("leaked", "B69.5", NY_CUTOFF - HOUR, NY_CUTOFF + HOUR)]
    writer, verify = _Ledger(rows), _Ledger(rows, lands=0)
    assert Q.run(writer, apply=True, verify_db=verify) == 1
    assert [sql for sql, _ in writer.executed] == [Q._FLAG] and verify.executed == []
    assert "flagged 0 of 1 row(s)" in capsys.readouterr().out


@pytest.mark.parametrize(("after", "rc"), [(0, 0), (1, 1)], ids=["all-unflagged", "one-left"])
def test_restore_re_reads_and_reports_what_it_actually_unflagged(capsys, after, rc):
    writer, verify = _Ledger([], restorable=(3, 0)), _Ledger([], restorable=(after, 0))
    assert Q.run(writer, restore=True, apply=True, verify_db=verify) == rc
    assert [sql for sql, _ in writer.executed] == [Q._RESTORE]
    assert (
        f"un-flagged {3 - after} row(s); {after} still carry the reason" in capsys.readouterr().out
    )


def test_a_pass_whose_every_leg_is_flagged_is_reported_whole(capsys):
    """Round 2 (OpenAI): 'the event is still scored' holds only while the pass keeps a
    clean leg. A pass whose EVERY scanned leg is flagged is gone: the scorer drops the
    event or scores an older pass. It is reported (not refused)."""
    pass_at = NY_CUTOFF - HOUR
    other = "WX:DAILY_HIGH:2026-09-22:CHI"
    rows = [
        _row("partial-leaked", "B69.5", pass_at, NY_CUTOFF + HOUR),
        _row("partial-clean", "B67.5", pass_at, pass_at),
        _row("whole-a", "B1", pass_at, NY_CUTOFF + 2 * HOUR, event=other),
        _row("whole-b", "B2", pass_at, NY_CUTOFF + 2 * HOUR, event=other),
    ]
    assert Q.classify(rows).passes() == [(other, pass_at, 2, 2), (NY, pass_at, 1, 2)]
    assert Q.run(_Ledger(rows)) == 0
    out = capsys.readouterr().out
    assert f"{NY} @ {pass_at.isoformat()}: 1 of 2\n" in out
    assert f"{other} @ {pass_at.isoformat()}: 2 of 2  WHOLE-PASS" in out


def test_a_look_ahead_row_under_another_reason_is_reported_and_never_written(capsys):
    """Round 2 (Grok): the same predicate over rows already quarantined under ANOTHER
    reason, counted by that reason. They are never selected and never overwritten."""
    foreign = [
        {**_row("theirs", "B69.5", NY_CUTOFF - HOUR, NY_CUTOFF + HOUR), "quarantine_reason": "x"},
        {**_row("theirs-clean", "B67.5", NY_CUTOFF - HOUR, NY_CUTOFF - HOUR),
         "quarantine_reason": "x"},
    ]  # fmt: skip
    db = _Ledger([], foreign=foreign)
    assert Q.run(db, apply=True) == 0
    assert db.executed == []
    out = capsys.readouterr().out
    assert "already quarantined under ANOTHER reason (report only, never overwritten): 1" in out
    assert "'x': 1" in out


def test_the_remediate_script_can_never_release_these_rows():
    """Round 2's blast-radius audit: ``remediate_weather_from_venue.py`` un-quarantines
    rows under the reasons it OWNS (by prefix). None of them is a prefix of this reason, so
    a remediate run never releases a look-ahead row."""
    spec = importlib.util.spec_from_file_location(
        "_remediate_for_prefixes", _SPEC_PATH.with_name("remediate_weather_from_venue.py")
    )
    assert spec is not None and spec.loader is not None
    remediate = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = remediate
    spec.loader.exec_module(remediate)
    assert remediate._OWNED_REASON_PREFIXES, "the remediate script owns no prefix?"
    assert not [p for p in remediate._OWNED_REASON_PREFIXES if Q.REASON.startswith(p)]


class _Counting(_Ledger):
    """A ledger that records which statements it was asked to READ."""

    def __init__(self, *a: Any, **kw: Any) -> None:
        super().__init__(*a, **kw)
        self.read: list[str] = []

    def fetch_all_dicts(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.read.append(sql)
        return super().fetch_all_dicts(sql, params)


def test_main_writes_on_one_handle_and_verifies_on_a_second(monkeypatch):
    """Round 2: ``main`` opens TWO database handles; the write goes to the first, and the
    re-read of what landed to the second (its own pool, so its own connection)."""
    rows = [_row("leaked", "B69.5", NY_CUTOFF - HOUR, NY_CUTOFF + HOUR)]
    handles = [_Counting(rows), _Counting(rows)]
    opened = iter(handles)
    monkeypatch.setattr(Q, "_open_db", lambda: next(opened))
    assert Q.main(["--apply"]) == 0
    writer, verify = handles
    assert [sql for sql, _ in writer.executed] == [Q._FLAG] and verify.executed == []
    assert Q._COUNT_FLAGGED in verify.read and Q._COUNT_FLAGGED not in writer.read
