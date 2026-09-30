"""RSI S3a-1: the look-1 decision store (``autopilot/look1_decisions.py``, migration 072).

S3 design v3.2.1 §2. The canary acts on the FIRST DURABLE look-1 decision, read back on
every run (:func:`read_first`), never on a write's status. :func:`record_first` writes
the decision and its ``research_verdicts`` archive copy in ONE transaction, and builds
the copy FROM the stored row.

``_PgLike`` models the PostgreSQL semantics the store relies on: ``ON CONFLICT DO NOTHING``
on each table's key, a transaction that commits on success and rolls back on an
exception, and ``fetch_one_dict`` for the read.
"""

from __future__ import annotations

import json
import math
from contextlib import contextmanager
from typing import Any

import pytest

import sibyl.autopilot.look1_decisions as L


class _PgLike:
    def __init__(self) -> None:
        self.store: dict[str, dict[str, Any]] = {}
        self.archive: dict[str, tuple[Any, ...]] = {}
        self.fail_archive = False
        self.fail_read = False
        #: the COMMIT lands, and the client still sees an error (N13's shape).
        self.raise_after_commit = False

    @contextmanager
    def transaction(self) -> Any:
        staged = _Conn(self)
        try:
            yield staged
        except BaseException:
            raise  # rolled back: the staged writes are dropped
        self.store.update(staged.store)
        self.archive.update(staged.archive)
        if self.raise_after_commit:
            raise ConnectionError("server closed the connection after COMMIT")

    def fetch_one_dict(self, query: str, params: Any = None) -> Any:
        if self.fail_read:
            raise ConnectionError("connection refused")
        assert "FROM live_gate_decisions" in query, query
        row = self.store.get(params[0])
        return None if row is None else dict(row)


class _Conn:
    def __init__(self, db: _PgLike) -> None:
        self.db, self.store, self.archive = db, {}, {}

    @contextmanager
    def cursor(self) -> Any:
        yield _Cursor(self)


class _Cursor:
    def __init__(self, conn: _Conn) -> None:
        self.conn, self._row = conn, None

    def execute(self, query: str, params: Any = None) -> None:
        q = " ".join(query.split())
        if q.startswith("INSERT INTO live_gate_decisions"):
            key = params[0]
            if key not in self.conn.db.store and key not in self.conn.store:
                self.conn.store[key] = dict(
                    zip(
                        (
                            "decision_key", "domain", "model_id", "model_version",
                            "metric_kind", "outcome", "reason_code", "event_set_sha256",
                            "window_start", "window_end", "detail", "written_by",
                        ),
                        params,
                        strict=True,
                    )
                )  # fmt: skip
                self.conn.store[key]["decided_at"] = "2026-11-02T07:00:00+00:00"
        elif q.startswith("SELECT") and "FROM live_gate_decisions" in q:
            row = self.conn.store.get(params[0]) or self.conn.db.store.get(params[0])
            self._row = None if row is None else tuple(row[c] for c in L._COLUMNS)
        elif q.startswith("INSERT INTO research_verdicts"):
            if self.conn.db.fail_archive:
                raise RuntimeError("research_verdicts: permission denied")
            key = params[6]
            if key not in self.conn.db.archive and key not in self.conn.archive:
                self.conn.archive[key] = params
                self._row = (len(self.conn.db.archive) + 1,)
            else:
                self._row = None
        else:
            raise AssertionError(f"unexpected SQL: {q[:80]}")

    def fetchone(self) -> Any:
        return self._row


def _record(outcome: str = "PASS", *, sha: str = "a" * 64, **detail: Any) -> L.Look1Record:
    return L.Look1Record(
        domain="weather",
        model_id="weather_blend_x",
        model_version=1,
        metric_kind="weather_event_brier_look1",
        outcome=outcome,
        reason_code="pass_superiority" if outcome == "PASS" else "fail_superiority",
        event_set_sha256=sha,
        window_start="2026-10-19T06:30:00+00:00",
        window_end="2026-11-02T06:30:00+00:00",
        detail={
            "delta_ci_low": 0.03,
            "bar": {"min_n": 60, "superiority_n": 60},
            "n_observations": 60,
            **detail,
        },
    )


KEY = "live_look1:weather_event_brier_look1:weather_blend_x:v1"


def _archived(db: _PgLike) -> dict[str, Any]:
    """The archive row as the columns it would land in (the INSERT's params)."""
    (params,) = db.archive.values()
    cols = (
        "subject_kind", "subject_id", "subject_fingerprint", "subject_version", "domain",
        "trial_id", "idempotency_key", "outcome", "stage", "reason_code", "reason_detail",
        "bar", "evidence_start", "evidence_end", "n_observations",
    )  # fmt: skip
    return dict(zip(cols, params[: len(cols)], strict=True))


# ── the key ─────────────────────────────────────────────────────────────────────────


def test_the_key_is_s2s_archive_key_and_parses_back() -> None:
    assert _record().key == KEY == L.decision_key("weather_event_brier_look1", "weather_blend_x", 1)
    assert L.parse_decision_key(KEY) == ("weather_event_brier_look1", "weather_blend_x", 1)
    # a model id with colons in it still parses: the version is the LAST :v<n>
    assert L.parse_decision_key("live_look1:k:a:b:v12") == ("k", "a:b", 12)


@pytest.mark.parametrize("bad", ["", "live_look1:k:m", "look1:k:m:v1", "live_look1:k:m:vX"])
def test_a_key_that_is_not_a_look1_key_is_refused(bad: str) -> None:
    with pytest.raises(ValueError, match="not a look-1 decision key"):
        L.parse_decision_key(bad)


def test_an_outcome_that_is_not_a_look1_outcome_is_refused() -> None:
    with pytest.raises(ValueError, match="invalid look-1 outcome"):
        _record("ABANDONED")


# ── record_first: one transaction, the first durable record, the archive from it ─────


def test_the_first_decision_is_stored_and_archived_together() -> None:
    db = _PgLike()
    assert L.record_first(db, _record("PASS")) is True
    first = L.read_first(db, KEY)
    assert first.outcome == "PASS" and first.event_set_sha256 == "a" * 64
    row = _archived(db)
    assert (row["idempotency_key"], row["outcome"], row["stage"]) == (KEY, "PASS", "live_look1")
    assert (row["evidence_start"], row["evidence_end"], row["n_observations"]) == (
        "2026-10-19T06:30:00+00:00",
        "2026-11-02T06:30:00+00:00",
        60,
    )
    assert json.loads(row["bar"]) == {"min_n": 60, "superiority_n": 60}


def test_a_later_drifted_recompute_never_replaces_the_first() -> None:
    """The first durable record wins: a later FAIL on another event set changes neither
    the store nor the archive."""
    db = _PgLike()
    L.record_first(db, _record("PASS"))
    assert L.record_first(db, _record("FAIL", sha="b" * 64)) is True  # committed, no-op
    first = L.read_first(db, KEY)
    assert (first.outcome, first.event_set_sha256) == ("PASS", "a" * 64)
    assert _archived(db)["outcome"] == "PASS"


def test_the_archive_copy_is_built_from_the_stored_row_not_the_recompute() -> None:
    """A store row whose archive copy never landed (a pre-S3a gap): the next call, even
    with a DIFFERENT recompute, writes the archive copy of the FIRST record."""
    db = _PgLike()
    db.fail_archive = True
    assert L.record_first(db, _record("PASS")) is False
    db.fail_archive = False
    db.store[KEY] = {  # the store row alone, as if written before the archive existed
        **{c: None for c in L._COLUMNS},
        "decision_key": KEY, "domain": "weather", "model_id": "weather_blend_x",
        "model_version": 1, "metric_kind": "weather_event_brier_look1", "outcome": "PASS",
        "reason_code": "pass_superiority", "event_set_sha256": "a" * 64,
        "detail": json.dumps({"n_observations": 60}), "written_by": "auto:canary",
    }  # fmt: skip
    assert L.record_first(db, _record("FAIL", sha="b" * 64)) is True
    row = _archived(db)
    assert (row["outcome"], row["reason_code"]) == ("PASS", "pass_superiority")
    # the repair carries the STORED hash (only in the dedicated field), not the recompute's
    assert json.loads(row["reason_detail"])["event_set_sha256"] == "a" * 64


def test_store_and_archive_are_both_written_or_neither() -> None:
    db = _PgLike()
    db.fail_archive = True
    assert L.record_first(db, _record("FAIL")) is False
    assert db.store == {} and db.archive == {}
    assert L.read_first(db, KEY) is L.ABSENT


def test_a_non_finite_statistic_writes_nothing() -> None:
    db = _PgLike()
    assert L.record_first(db, _record("PASS", delta_ci_low=math.nan)) is False
    assert db.store == {} and db.archive == {}


def test_a_first_write_reported_as_failed_is_still_the_first_record() -> None:
    """N13's shape: the COMMIT lands and the client sees an error. record_first answers
    "not done", and the store holds the decision anyway. The canary acts on what
    read_first returns, never on the write's answer."""
    db = _PgLike()
    db.raise_after_commit = True
    assert L.record_first(db, _record("FAIL")) is False
    db.raise_after_commit = False
    assert L.read_first(db, KEY).outcome == "FAIL"


# ── read_first: the record, ABSENT, or UNREADABLE, never confused ───────────────────


def test_no_decision_is_absent() -> None:
    assert L.read_first(_PgLike(), KEY) is L.ABSENT


def test_an_unreadable_store_is_unreadable_never_absent(caplog: pytest.LogCaptureFixture) -> None:
    db = _PgLike()
    db.fail_read = True
    with caplog.at_level("ERROR", logger="sibyl.autopilot.look1_decisions"):
        assert L.read_first(db, KEY) is L.UNREADABLE
    assert any("could not be read" in r.getMessage() for r in caplog.records)


def test_a_row_that_cannot_be_interpreted_is_unreadable() -> None:
    db = _PgLike()
    L.record_first(db, _record("PASS"))
    db.store[KEY]["outcome"] = "MAYBE"
    assert L.read_first(db, KEY) is L.UNREADABLE


def test_the_record_round_trips() -> None:
    db = _PgLike()
    rec = _record("PASS", seed=424242)
    L.record_first(db, rec)
    first = L.read_first(db, KEY)
    for f in ("domain", "model_id", "model_version", "metric_kind", "outcome", "reason_code",
              "event_set_sha256", "window_start", "window_end", "detail"):  # fmt: skip
        assert getattr(first, f) == getattr(rec, f), f
    assert first.decided_at is not None and first.written_by == "auto:canary"


# ── the event-set hash: the dedicated field is the authority (panel, OpenAI's repro) ─────


def test_a_hash_only_in_the_dedicated_field_is_archived_where_m4_reads_it() -> None:
    """S2' archives the hash in ``reason_detail["event_set_sha256"]``, and M4's reader
    looks there. A record carrying it only in its own field archived NONE."""
    db = _PgLike()
    rec = _record("PASS")
    assert "event_set_sha256" not in rec.detail  # the missing case
    assert L.record_first(db, rec) is True
    assert json.loads(_archived(db)["reason_detail"])["event_set_sha256"] == "a" * 64


def test_a_detail_naming_another_event_set_is_refused() -> None:
    """One decision, one event set. A ``detail`` that names a DIFFERENT hash would have
    archived the conflicting one; the record is refused, so it is never written."""
    with pytest.raises(ValueError, match="one look-1 decision has one event set"):
        _record("PASS", event_set_sha256="b" * 64)
    with pytest.raises(ValueError, match="one look-1 decision has one event set"):
        _record("PASS", sha=None, event_set_sha256="b" * 64)


def test_control_a_detail_that_agrees_with_the_field_is_accepted() -> None:
    db = _PgLike()
    assert L.record_first(db, _record("PASS", event_set_sha256="a" * 64)) is True
    assert json.loads(_archived(db)["reason_detail"])["event_set_sha256"] == "a" * 64


def test_a_stored_row_naming_two_event_sets_is_unreadable_and_archives_nothing() -> None:
    """A stored row cannot be written that way now; one edited by hand reads as
    UNREADABLE (never a decision), and no archive copy is built from it."""
    db = _PgLike()
    db.store[KEY] = {
        **{c: None for c in L._COLUMNS},
        "decision_key": KEY, "domain": "weather", "model_id": "weather_blend_x",
        "model_version": 1, "metric_kind": "weather_event_brier_look1", "outcome": "PASS",
        "reason_code": "pass_superiority", "event_set_sha256": "a" * 64,
        "detail": json.dumps({"event_set_sha256": "b" * 64}), "written_by": "auto:canary",
    }  # fmt: skip
    assert L.read_first(db, KEY) is L.UNREADABLE
    assert L.record_first(db, _record("PASS")) is False
    assert db.archive == {}


# ── the window: the same rule (M4 reads reason_detail["window"] too) ─────────────────


def test_a_window_only_in_the_dedicated_fields_is_archived_in_s2s_form() -> None:
    """S2' archives ``window`` as two ISO-8601 strings in UTC, and M4 reads it there."""
    from datetime import datetime, timedelta, timezone

    db = _PgLike()
    eastern = timezone(timedelta(hours=-4))
    rec = L.Look1Record(**{**_record("PASS").__dict__,
                           "window_start": datetime(2026, 10, 19, 2, 30, tzinfo=eastern),
                           "window_end": "2026-11-02T06:30:00+00:00"})  # fmt: skip
    assert "window" not in rec.detail  # the missing case
    assert L.record_first(db, rec) is True
    assert json.loads(_archived(db)["reason_detail"])["window"] == [
        "2026-10-19T06:30:00+00:00",
        "2026-11-02T06:30:00+00:00",
    ]


def test_a_detail_naming_another_window_is_refused() -> None:
    with pytest.raises(ValueError, match="one look-1 decision has one window"):
        _record("PASS", window=["2026-10-19T06:30:00+00:00", "2026-11-09T06:30:00+00:00"])
    with pytest.raises(ValueError, match="one look-1 decision has one window"):
        _record("PASS", window="2026-10-19T06:30:00+00:00")


def test_control_a_detail_window_at_the_same_instants_is_accepted() -> None:
    """Compared as instants: the same window written in another zone agrees."""
    db = _PgLike()
    rec = _record("PASS", window=["2026-10-19T02:30:00-04:00", "2026-11-02T01:30:00-05:00"])
    assert L.record_first(db, rec) is True
    assert json.loads(_archived(db)["reason_detail"])["window"] == [
        "2026-10-19T06:30:00+00:00",
        "2026-11-02T06:30:00+00:00",
    ]


def test_a_stored_row_naming_two_windows_is_unreadable() -> None:
    db = _PgLike()
    L.record_first(db, _record("PASS"))
    db.store[KEY]["detail"] = json.dumps(
        {"window": ["2026-10-19T06:30:00+00:00", "2026-11-09T06:30:00+00:00"]}
    )
    assert L.read_first(db, KEY) is L.UNREADABLE


# ── panel round 3: naive windows, and S2's form for an absent hash or window ───────────


@pytest.mark.parametrize(
    "bound",
    [__import__("datetime").datetime(2026, 10, 19, 6, 30), "2026-10-19T06:30:00"],
    ids=["naive-datetime", "naive-iso-string"],
)
def test_a_naive_window_bound_is_refused(bound: Any) -> None:
    """A bound with no time zone names no instant: refused, never guessed as local."""
    with pytest.raises(ValueError, match="has no time zone"):
        L.Look1Record(**{**_record("PASS").__dict__, "window_start": bound})


def test_an_absent_hash_and_window_archive_in_s2s_own_form() -> None:
    """S2' wrote ``"event_set_sha256": None`` and ``"window": [None, None]`` when it had
    neither (retrain_loop.py:2113, :2127-2128). The copy keeps that form byte for byte."""
    db = _PgLike()
    rec = L.Look1Record(**{**_record("PASS").__dict__, "event_set_sha256": None,
                           "window_start": None, "window_end": None})  # fmt: skip
    assert L.record_first(db, rec) is True
    detail = json.loads(_archived(db)["reason_detail"])
    assert detail["event_set_sha256"] is None and detail["window"] == [None, None]
