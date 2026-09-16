"""Unit cover for the weather truncated-local-day quarantine.

``classify()`` is the decision about WHICH rows are contaminated — the only thing
standing between an operator and flagging the wrong rows out of measurement — and
it is pure: no database, no network, no clock. Every verdict is a function of the
row's own ``contract_id`` and ``settled_at``.

The oracle is NOT faked. ``local_day_has_closed``, ``WeatherContractParser`` and
``normalize_city`` are the real ones, because they are the settler's own and
substituting a test's idea of a station-day would test the wrong thing entirely.

``main()`` IS driven here, against an in-memory stand-in for the database. The
stand-in honours the ``quarantined`` guard on both the scan and the update, so
the idempotency and restore-scoping claims are exercised rather than asserted. It
remains a double taught the shape of these queries, and it can only confirm the
shape it was taught: whether Postgres agrees that ``prediction_id = ANY(...)``
binds a Python list of ``str`` to ``uuid[]`` is a question for a real server, and
that is what ``tests/integration/`` is for.
"""

from __future__ import annotations

import importlib.util
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[3]
_SPEC_PATH = _ROOT / "scripts" / "quarantine_weather_truncated_local_day.py"


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("_q_wx_trunc", _SPEC_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


script = _load()


def _row(
    contract_id: str,
    settled_at: datetime,
    realized_value: float = 80.0,
    *,
    model: str = "weather_v2",
    version: int = 2,
    prediction_id: str | None = None,
) -> tuple:
    """A scanned ledger row in ``_SCAN``'s column order."""
    return (
        prediction_id or str(uuid.uuid4()),
        model,
        version,
        contract_id,
        settled_at,
        realized_value,
    )


# ── the predicate ─────────────────────────────────────────────────────────────


class TestTheTruncationPredicate:
    def test_a_pacific_row_settled_at_0001z_is_flagged(self) -> None:
        # 2026-09-09T00:01:24Z is 2026-09-08 17:01 PDT — the LAX local day for
        # 2026-09-08 still has nearly 7 hours to run. This is the real shape of
        # the defect: the live ledger's LAX rows for that day settled here.
        rows = [_row("KXHIGHLAX-26SEP08-B88.5", datetime(2026, 9, 9, 0, 1, 24, tzinfo=UTC))]
        out = script.classify(rows)
        assert len(out["to_flag"]) == 1
        assert out["checked"] == 1

    def test_the_same_row_settled_after_local_close_is_left_alone(self) -> None:
        rows = [_row("KXHIGHLAX-26SEP08-B88.5", datetime(2026, 9, 10, 23, 48, 28, tzinfo=UTC))]
        out = script.classify(rows)
        assert out["to_flag"] == []
        assert out["checked"] == 1

    @pytest.mark.parametrize(
        ("contract", "settled", "flagged"),
        [
            # Each station's own offset is the boundary. 04:00Z is local midnight
            # for an Eastern station in EDT and still mid-afternoon for Pacific.
            ("KXHIGHNY-26SEP08-T88", datetime(2026, 9, 9, 3, 59, tzinfo=UTC), True),
            ("KXHIGHNY-26SEP08-T88", datetime(2026, 9, 9, 5, 1, tzinfo=UTC), False),
            ("KXHIGHCHI-26SEP08-T88", datetime(2026, 9, 9, 4, 59, tzinfo=UTC), True),
            ("KXHIGHCHI-26SEP08-T88", datetime(2026, 9, 9, 6, 1, tzinfo=UTC), False),
            ("KXHIGHDEN-26SEP08-T88", datetime(2026, 9, 9, 5, 59, tzinfo=UTC), True),
            ("KXHIGHDEN-26SEP08-T88", datetime(2026, 9, 9, 7, 1, tzinfo=UTC), False),
            ("KXHIGHLAX-26SEP08-T88", datetime(2026, 9, 9, 6, 59, tzinfo=UTC), True),
            ("KXHIGHLAX-26SEP08-T88", datetime(2026, 9, 9, 8, 1, tzinfo=UTC), False),
        ],
    )
    def test_the_boundary_is_per_station(
        self, contract: str, settled: datetime, flagged: bool
    ) -> None:
        out = script.classify([_row(contract, settled)])
        assert bool(out["to_flag"]) is flagged

    def test_the_sixty_minute_margin_is_part_of_the_predicate(self) -> None:
        """A row settled inside the margin is flagged, not spared.

        The margin exists because the last routine METAR of a local day is
        stamped :53 and published after it, so a row settled at local midnight +
        30 minutes may still be missing the day's final observation. Eighteen
        rows on the live ledger sit in exactly this band.
        """
        inside = datetime(2026, 9, 9, 4, 30, tzinfo=UTC)  # 00:30 EDT on 09-09
        outside = datetime(2026, 9, 9, 5, 30, tzinfo=UTC)  # 01:30 EDT
        assert script.classify([_row("KXHIGHNY-26SEP08-T88", inside)])["to_flag"]
        assert not script.classify([_row("KXHIGHNY-26SEP08-T88", outside)])["to_flag"]

    def test_the_legacy_ticker_grammar_is_placed_too(self) -> None:
        # Both grammars live in the ledger; only the shared parser knows both.
        assert script.locate("KXHIGH-26JAN15-CHI-T35") == ("CHI", date(2026, 1, 15))
        assert script.locate("KXHIGHDEN-26AUG01-B92.5") == ("DEN", date(2026, 8, 1))


class TestFailsClosed:
    def test_an_unparseable_contract_is_unresolved_not_flagged(self) -> None:
        out = script.classify([_row("NOT-A-WEATHER-TICKER", datetime(2026, 9, 9, tzinfo=UTC))])
        assert out["to_flag"] == []
        assert out["unresolved"] == {"unparsed_or_unknown_city": 1}
        assert out["checked"] == 0

    def test_an_unknown_city_is_unresolved_not_flagged(self) -> None:
        # PHL parses as a city token but has no CITY_COORDS entry, so it cannot
        # be placed on a calendar — and must not be flagged on a guess.
        assert script.locate("KXHIGHPHL-26SEP08-T88") is None
        out = script.classify([_row("KXHIGHPHL-26SEP08-T88", datetime(2026, 9, 9, tzinfo=UTC))])
        assert out["to_flag"] == []
        assert out["unresolved"] == {"unparsed_or_unknown_city": 1}

    def test_a_city_whose_timezone_vanishes_is_unresolved_not_flagged(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The ``closed is None`` branch, which no real row reaches.

        Every city in the ledger resolves today, so this branch was unreachable
        from data and therefore untested — deleting it left the suite green while
        ``None`` became falsy and the rows got flagged on a verdict the pass never
        made. Driven here by removing a zone the way a stripped container without
        tzdata would.
        """
        import sibyl.domains.weather.station_tz as st

        monkeypatch.setattr(st, "city_timezone", lambda _city: None)
        rows = [_row("KXHIGHLAX-26SEP08-B88.5", datetime(2026, 9, 9, 0, 1, tzinfo=UTC))]
        out = script.classify(rows)
        assert out["to_flag"] == []
        assert out["unresolved"] == {"no_station_timezone": 1}
        assert out["checked"] == 0

    def test_a_naive_settled_at_is_unresolved_rather_than_raising(self) -> None:
        """One misconfigured row must not abort a population of thousands."""
        rows = [_row("KXHIGHNY-26SEP08-T88", datetime(2026, 9, 9, 3, 59))]  # noqa: DTZ001
        out = script.classify(rows)
        assert out["to_flag"] == []
        assert out["unresolved"] == {"settled_at_not_aware": 1}

    def test_unresolvable_rows_do_not_inflate_the_checked_count(self) -> None:
        rows = [
            _row("KXHIGHNY-26SEP08-T88", datetime(2026, 9, 9, 3, 59, tzinfo=UTC)),
            _row("NOPE", datetime(2026, 9, 9, tzinfo=UTC)),
        ]
        out = script.classify(rows)
        assert out["scanned"] == 2
        assert out["checked"] == 1
        assert len(out["to_flag"]) == 1


class TestPerModelTallies:
    def test_models_are_kept_apart(self) -> None:
        early = datetime(2026, 9, 9, 0, 1, tzinfo=UTC)
        late = datetime(2026, 9, 10, 23, 48, tzinfo=UTC)
        rows = [
            _row("KXHIGHLAX-26SEP08-T88", early, model="weather_v2", version=2),
            _row("KXHIGHLAX-26SEP08-T90", late, model="weather_v2", version=2),
            _row("KXHIGHLAX-26SEP08-T92", early, model="weather_v3", version=1),
        ]
        out = script.classify(rows)
        assert out["per_model"]["weather_v2 v2"] == {"scanned": 2, "checked": 2, "TRUNCATED": 1}
        assert out["per_model"]["weather_v3 v1"] == {"scanned": 1, "checked": 1, "TRUNCATED": 1}


# ── the split city-days ───────────────────────────────────────────────────────


class TestSplitCityDays:
    def test_a_split_resolved_by_the_predicate_is_counted_resolved(self) -> None:
        """The LAX 2026-09-08 shape, from the live ledger.

        Truncated rows read 89.6; the row settled after local close reads 91.4.
        Flagging the truncated ones leaves exactly one value standing, and that
        value is the truth this pass adopts — chosen by provenance, not by size.
        """
        rows = [
            _row("KXHIGHLAX-26SEP08-B88.5", datetime(2026, 9, 9, 0, 1, 24, tzinfo=UTC), 89.6),
            _row("KXHIGHLAX-26SEP08-B90.5", datetime(2026, 9, 9, 0, 2, 10, tzinfo=UTC), 89.6),
            _row("KXHIGHLAX-26SEP08-T88", datetime(2026, 9, 10, 23, 48, 28, tzinfo=UTC), 91.4),
        ]
        out = script.classify(rows)
        assert out["splits"] == 1
        assert out["splits_resolved"] == 1
        assert out["splits_unresolved"] == []
        assert len(out["to_flag"]) == 2

    def test_the_truncated_row_may_read_HIGH_and_is_still_flagged(self) -> None:
        """The CHI 2026-08-01 shape: truncated 80.6, post-close 73.4.

        Before the 2026-08-02 fetcher fix the UTC window reached into the
        previous local afternoon and caught the PRIOR day's peak, so the
        truncated row reads high. The predicate is about provenance, so it cuts
        the same way regardless of which direction the error went — a value rule
        would need to know the sign, and the sign flips across 2026-08-02.
        """
        rows = [
            _row("KXHIGHCHI-26AUG01-B70.5", datetime(2026, 8, 2, 0, 6, 29, tzinfo=UTC), 80.6),
            _row("KXHIGHCHI-26AUG01-T76", datetime(2026, 8, 2, 10, 48, 3, tzinfo=UTC), 73.4),
        ]
        out = script.classify(rows)
        assert out["splits_resolved"] == 1
        assert len(out["to_flag"]) == 1
        assert out["to_flag"] == [rows[0][0]]

    def test_a_split_with_no_surviving_row_is_reported_not_silently_inherited(self) -> None:
        """All rows truncated and disagreeing: the predicate cannot pick."""
        rows = [
            _row("KXHIGHLAX-26SEP08-B88.5", datetime(2026, 9, 9, 0, 1, tzinfo=UTC), 89.6),
            _row("KXHIGHLAX-26SEP08-T88", datetime(2026, 9, 9, 0, 13, tzinfo=UTC), 91.4),
        ]
        out = script.classify(rows)
        assert out["splits"] == 1
        assert out["splits_resolved"] == 0
        assert out["splits_unresolved"] == [("LAX", date(2026, 9, 8), [89.6, 91.4], [])]
        # Still flagged — the residual disagreement is an open question, not a
        # reason to leave a truncated row in measurement.
        assert len(out["to_flag"]) == 2

    def test_a_split_whose_survivors_disagree_is_reported(self) -> None:
        rows = [
            _row("KXHIGHLAX-26SEP08-B88.5", datetime(2026, 9, 10, 23, 48, tzinfo=UTC), 89.6),
            _row("KXHIGHLAX-26SEP08-T88", datetime(2026, 9, 11, 23, 48, tzinfo=UTC), 91.4),
        ]
        out = script.classify(rows)
        assert out["splits_unresolved"] == [("LAX", date(2026, 9, 8), [89.6, 91.4], [89.6, 91.4])]
        assert out["to_flag"] == []
        # Two survivors is NOT resolved. Asserting only `splits_unresolved` let a
        # loosened `== 1` count this split as resolved AND unresolved at once.
        assert out["splits_resolved"] == 0

    def test_resolved_and_unresolved_always_partition_the_splits(self) -> None:
        """They are one decision. A report where they overlap is a wrong report."""
        rows = [
            # resolved: one survivor
            _row("KXHIGHLAX-26SEP08-B88.5", datetime(2026, 9, 9, 0, 1, tzinfo=UTC), 89.6),
            _row("KXHIGHLAX-26SEP08-T88", datetime(2026, 9, 10, 23, 48, tzinfo=UTC), 91.4),
            # unresolved: two survivors
            _row("KXHIGHMIA-26SEP08-B88.5", datetime(2026, 9, 10, 23, 48, tzinfo=UTC), 93.2),
            _row("KXHIGHMIA-26SEP08-T90", datetime(2026, 9, 11, 23, 48, tzinfo=UTC), 96.8),
            # unresolved: no survivor
            _row("KXHIGHCHI-26SEP08-B70.5", datetime(2026, 9, 9, 2, 0, tzinfo=UTC), 80.6),
            _row("KXHIGHCHI-26SEP08-T76", datetime(2026, 9, 9, 3, 0, tzinfo=UTC), 73.4),
        ]
        out = script.classify(rows)
        assert out["splits"] == 3
        assert out["splits_resolved"] == 1
        assert len(out["splits_unresolved"]) == 2
        assert out["splits_resolved"] + len(out["splits_unresolved"]) == out["splits"]

    def test_one_value_across_many_strikes_is_not_a_split(self) -> None:
        rows = [
            _row("KXHIGHMIA-26SEP08-B88.5", datetime(2026, 9, 9, 3, 0, tzinfo=UTC), 93.2),
            _row("KXHIGHMIA-26SEP08-T90", datetime(2026, 9, 9, 3, 0, tzinfo=UTC), 93.2),
        ]
        out = script.classify(rows)
        assert out["city_days"] == 1
        assert out["splits"] == 0

    def test_different_cities_on_one_day_are_different_city_days(self) -> None:
        rows = [
            _row("KXHIGHMIA-26SEP08-T90", datetime(2026, 9, 9, 3, 0, tzinfo=UTC), 93.2),
            _row("KXHIGHLAX-26SEP08-T90", datetime(2026, 9, 9, 3, 0, tzinfo=UTC), 89.6),
        ]
        out = script.classify(rows)
        assert out["city_days"] == 2
        assert out["splits"] == 0


# ── the on-disk contract ──────────────────────────────────────────────────────


class TestTheReasonStamp:
    def test_the_reason_is_pinned_by_value_not_only_by_distinctness(self) -> None:
        """A reword between an apply and a restore orphans every flagged row.

        That is exactly how the 171 IEM rows lost their restore path. Distinctness
        alone let any reword through (hand mutation R9 survived the suite), so the
        stamp is pinned the way ``PRIOR_REASON`` already was.
        """
        assert script.REASON == (
            "settled before the station-local day closed (weather gate, PR #2134, migration 052)"
        )

    def test_it_is_distinct_from_the_earlier_iem_pass(self) -> None:
        assert script.REASON != script.PRIOR_REASON
        assert script.PRIOR_REASON == "weather_settle:iem_delta_gt_3f"

    def test_every_statement_is_pinned_character_for_character(self) -> None:
        """Substring guards cannot see an edit to the part they do not quote.

        The in-memory stand-in below dispatches on ``sql == script._FLAG``, so it
        follows the constant wherever it is moved: mutating ``SET quarantined =
        TRUE`` to ``FALSE``, or dropping ``quarantine_reason = %(reason)s``, left
        every test green while the apply did nothing or stamped a NULL reason
        (hand mutations R2 and R10, both SURVIVED before this test existed). A
        golden string is the only thing that pins the whole statement.
        """
        assert script._SCAN == (
            "SELECT prediction_id, model_id, model_version, contract_id, settled_at, "
            "realized_value "
            "FROM alpha_event_ledger "
            "WHERE domain = %(domain)s "
            "AND settled_at IS NOT NULL "
            "AND realized_value IS NOT NULL "
            "AND NOT COALESCE(quarantined, FALSE) "
            "ORDER BY contract_id, settled_at, prediction_id"
        )
        assert script._FLAG == (
            "UPDATE alpha_event_ledger "
            "SET quarantined = TRUE, quarantine_reason = %(reason)s "
            "WHERE prediction_id = ANY(%(ids)s::uuid[]) "
            "AND NOT COALESCE(quarantined, FALSE)"
        )
        assert script._RESTORE == (
            "UPDATE alpha_event_ledger "
            "SET quarantined = FALSE, quarantine_reason = NULL "
            "WHERE quarantine_reason = %(reason)s"
        )

    def test_it_is_distinct_from_every_other_merged_quarantine_pass(self) -> None:
        """Reason-scoped restore is only safe while each pass owns its key."""
        others = []
        for path in sorted((_ROOT / "scripts").glob("quarantine_*.py")):
            if path == _SPEC_PATH:
                continue
            spec = importlib.util.spec_from_file_location(f"_q_{path.stem}", path)
            assert spec and spec.loader
            mod = importlib.util.module_from_spec(spec)
            try:
                spec.loader.exec_module(mod)
            except Exception:  # pragma: no cover — a sibling that needs more env
                continue
            reason = getattr(mod, "REASON", None)
            if isinstance(reason, str):
                others.append((path.name, reason))
        assert others, "no sibling quarantine passes found — this test would be vacuous"
        assert script.REASON not in [r for _, r in others]

    def test_the_scan_excludes_already_quarantined_rows(self) -> None:
        assert "NOT COALESCE(quarantined, FALSE)" in script._SCAN

    def test_the_update_repeats_the_guard(self) -> None:
        """Two mechanisms give idempotency, not one."""
        assert "NOT COALESCE(quarantined, FALSE)" in script._FLAG

    def test_restore_is_scoped_to_this_passs_reason(self) -> None:
        assert "quarantine_reason = %(reason)s" in script._RESTORE
        assert "domain" not in script._RESTORE  # keyed on the stamp, nothing else


# ── main(), driven ────────────────────────────────────────────────────────────


class _Cur:
    def __init__(self, db: _FakeDB) -> None:
        self._db = db
        self._result: list[tuple] = []
        self.rowcount = 0

    def __enter__(self) -> _Cur:
        return self

    def __exit__(self, *a: Any) -> None:
        return None

    def execute(self, sql: str, params: dict[str, Any]) -> None:
        self._db.executed.append(sql)
        if sql == script._SCAN:
            self._result = [
                r
                for r in self._db.rows
                if r["domain"] == params["domain"]
                and r["settled_at"] is not None
                and r["realized_value"] is not None
                and not r["quarantined"]
            ]
            self._result = [
                (
                    r["prediction_id"],
                    r["model_id"],
                    r["model_version"],
                    r["contract_id"],
                    r["settled_at"],
                    r["realized_value"],
                )
                for r in self._result
            ]
        elif sql == script._FLAG:
            ids = set(params["ids"])
            n = 0
            for r in self._db.rows:
                if r["prediction_id"] in ids and not r["quarantined"]:
                    r["quarantined"] = True
                    r["quarantine_reason"] = params["reason"]
                    n += 1
            self.rowcount = n
        elif sql == script._RESTORE:
            n = 0
            for r in self._db.rows:
                if r["quarantine_reason"] == params["reason"]:
                    r["quarantined"] = False
                    r["quarantine_reason"] = None
                    n += 1
            self.rowcount = n
        elif sql == script._COUNT_RESTORABLE:
            self._result = [
                (sum(1 for r in self._db.rows if r["quarantine_reason"] == params["reason"]),)
            ]
        elif sql == script._COUNT_PRIOR_PASS:
            self._result = [
                (
                    sum(
                        1
                        for r in self._db.rows
                        if r["domain"] == params["domain"]
                        and r["quarantine_reason"] == params["prior"]
                    ),
                )
            ]
        elif sql == script._COUNT_SETTLED_WITHOUT_VALUE:
            self._result = [
                (
                    sum(
                        1
                        for r in self._db.rows
                        if r["domain"] == params["domain"]
                        and r["settled_at"] is not None
                        and r["realized_value"] is None
                    ),
                )
            ]
        elif sql == script._COUNT_SERIES_POINTS:
            self._result = [(self._db.series_points,)]
        else:  # pragma: no cover — an unrecognised query must not pass silently
            raise AssertionError(f"unexpected SQL: {sql}")

    def fetchall(self) -> list[tuple]:
        return self._result

    def fetchone(self) -> tuple | None:
        return self._result[0] if self._result else None


class _Conn:
    def __init__(self, db: _FakeDB) -> None:
        self._db = db

    def __enter__(self) -> _Conn:
        return self

    def __exit__(self, *a: Any) -> None:
        return None

    def cursor(self) -> _Cur:
        return _Cur(self._db)


class _FakeDB:
    """In-memory stand-in that honours the ``quarantined`` guard on both sides."""

    def __init__(self, rows: list[dict], series_points: int = 48) -> None:
        self.rows = rows
        self.series_points = series_points
        self.executed: list[str] = []

    @classmethod
    def make(cls, rows: list[dict], series_points: int = 48) -> Any:
        db = cls(rows, series_points)

        class _Factory:
            @staticmethod
            def from_env() -> _FakeDB:
                return db

        return db, _Factory

    def get_connection(self) -> _Conn:
        return _Conn(self)

    def transaction(self) -> _Conn:
        return _Conn(self)


def _ledger_row(
    contract_id: str,
    settled_at: datetime | None,
    realized_value: float | None = 80.0,
    *,
    quarantined: bool = False,
    quarantine_reason: str | None = None,
    domain: str = "weather",
) -> dict:
    return {
        "prediction_id": str(uuid.uuid4()),
        "model_id": "weather_v2",
        "model_version": 2,
        "contract_id": contract_id,
        "settled_at": settled_at,
        "realized_value": realized_value,
        "quarantined": quarantined,
        "quarantine_reason": quarantine_reason,
        "domain": domain,
    }


EARLY = datetime(2026, 9, 9, 0, 1, 24, tzinfo=UTC)  # LAX local day still running
LATE = datetime(2026, 9, 10, 23, 48, 28, tzinfo=UTC)  # well after local close


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch):
    import sibyl.db as sibyl_db

    def _install(rows: list[dict], series_points: int = 48) -> _FakeDB:
        db, factory = _FakeDB.make(rows, series_points)
        monkeypatch.setattr(sibyl_db, "SibylDatabase", factory)
        return db

    return _install


class TestMainIsDriven:
    def test_dry_run_is_the_default_and_writes_nothing(self, wired) -> None:
        rows = [_ledger_row("KXHIGHLAX-26SEP08-B88.5", EARLY)]
        db = wired(rows)
        assert script.main([]) == 0
        assert rows[0]["quarantined"] is False
        assert script._FLAG not in db.executed

    def test_execute_flags_exactly_the_truncated_rows(self, wired) -> None:
        rows = [
            _ledger_row("KXHIGHLAX-26SEP08-B88.5", EARLY),
            _ledger_row("KXHIGHLAX-26SEP08-T88", LATE),
        ]
        wired(rows)
        assert script.main(["--execute"]) == 0
        assert rows[0]["quarantined"] is True
        assert rows[0]["quarantine_reason"] == script.REASON
        assert rows[1]["quarantined"] is False

    def test_a_second_execute_flags_nothing_new(self, wired) -> None:
        rows = [
            _ledger_row("KXHIGHLAX-26SEP08-B88.5", EARLY),
            _ledger_row("KXHIGHLAX-26SEP08-T88", LATE),
        ]
        db = wired(rows)
        assert script.main(["--execute"]) == 0
        before = [dict(r) for r in rows]
        db.executed.clear()
        assert script.main(["--execute"]) == 0
        assert [dict(r) for r in rows] == before
        # Nothing was even offered to the UPDATE the second time.
        assert script._FLAG not in db.executed

    def test_an_already_quarantined_row_is_never_re_stamped(self, wired) -> None:
        rows = [
            _ledger_row(
                "KXHIGHLAX-26SEP08-B88.5",
                EARLY,
                quarantined=True,
                quarantine_reason=script.PRIOR_REASON,
            )
        ]
        wired(rows)
        assert script.main(["--execute"]) == 0
        assert rows[0]["quarantine_reason"] == script.PRIOR_REASON

    def test_restore_reverses_exactly_this_passs_rows(self, wired) -> None:
        rows = [
            _ledger_row("KXHIGHLAX-26SEP08-B88.5", EARLY),
            _ledger_row(
                "KXHIGHLAX-26SEP07-B88.5",
                EARLY,
                quarantined=True,
                quarantine_reason=script.PRIOR_REASON,
            ),
        ]
        wired(rows)
        assert script.main(["--execute"]) == 0
        assert rows[0]["quarantined"] is True
        assert script.main(["--restore", "--execute"]) == 0
        assert rows[0]["quarantined"] is False
        assert rows[0]["quarantine_reason"] is None
        # The other pass's row is untouched.
        assert rows[1]["quarantined"] is True
        assert rows[1]["quarantine_reason"] == script.PRIOR_REASON

    def test_restore_dry_run_writes_nothing(self, wired) -> None:
        rows = [_ledger_row("KXHIGHLAX-26SEP08-B88.5", EARLY)]
        db = wired(rows)
        assert script.main(["--execute"]) == 0
        db.executed.clear()
        assert script.main(["--restore"]) == 0
        assert rows[0]["quarantined"] is True
        assert script._RESTORE not in db.executed

    def test_restore_never_reaches_the_scan(self, wired) -> None:
        """An outage-free pass still must not do a full scan to undo itself."""
        db = wired([_ledger_row("KXHIGHLAX-26SEP08-B88.5", EARLY)])
        assert script.main(["--restore", "--execute"]) == 0
        assert script._SCAN not in db.executed

    def test_unsettled_and_valueless_rows_never_reach_classify(self, wired) -> None:
        rows = [
            _ledger_row("KXHIGHLAX-26SEP08-B88.5", None),
            _ledger_row("KXHIGHLAX-26SEP08-T88", EARLY, realized_value=None),
        ]
        wired(rows)
        assert script.main(["--execute"]) == 0
        assert all(not r["quarantined"] for r in rows)

    def test_another_domains_rows_are_untouched(self, wired) -> None:
        rows = [
            _ledger_row("KXHIGHLAX-26SEP08-B88.5", EARLY, domain="crypto"),
            _ledger_row("KXHIGHLAX-26SEP08-T88", EARLY),
        ]
        wired(rows)
        assert script.main(["--execute"]) == 0
        assert rows[0]["quarantined"] is False
        assert rows[1]["quarantined"] is True

    def test_an_empty_population_returns_early_without_flagging(self, wired) -> None:
        db = wired([])
        assert script.main(["--execute"]) == 0
        assert script._FLAG not in db.executed
