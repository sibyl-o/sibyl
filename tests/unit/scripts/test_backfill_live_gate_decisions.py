"""RSI S3a-1: the fenced backfill of ``live_gate_decisions`` from S2's archived look-1 rows.

S3 design v3.2.1 §2 (F9): it refuses unless the canary service is ``inactive``, and fails
closed when that cannot be read; it copies decided_at (never now()), the window, the
sha, and a metric_kind parsed from the key; it refuses a row it cannot map; and it
writes nothing in a dry run.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "backfill_live_gate_decisions.py"


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("backfill_live_gate_decisions", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


B = _load()

KEY = "live_look1:weather_event_brier_look1:weather_blend_x:v1"


def _archived(**over: Any) -> dict[str, Any]:
    row = {
        "idempotency_key": KEY,
        "subject_id": "weather_blend_x",
        "subject_version": 1,
        "domain": "weather",
        "outcome": "PASS",
        "reason_code": "pass_superiority",
        # S2's own reason_detail carries the window beside the hash (retrain_loop's
        # look-1 write), and its evidence_start/end are that window.
        "reason_detail": json.dumps(
            {
                "event_set_sha256": "a" * 64,
                "delta_ci_low": 0.03,
                "window": ["2026-10-19T06:30:00+00:00", "2026-11-02T06:30:00+00:00"],
            }
        ),  # fmt: skip
        "bar": {"min_n": 60, "superiority_n": 60},
        "evidence_start": "2026-10-19T06:30:00+00:00",
        "evidence_end": "2026-11-02T06:30:00+00:00",
        "n_observations": 60,
        "decided_at": "2026-11-02T07:00:03+00:00",
    }
    row.update(over)
    return row


class _Db:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.store: dict[str, tuple[Any, ...]] = {}
        self.reads = 0

    def fetch_all_dicts(self, query: str, params: Any = None) -> list[dict[str, Any]]:
        assert "stage = 'live_look1'" in query and "ORDER BY decided_at" in query
        self.reads += 1
        return self.rows

    @contextmanager
    def transaction(self) -> Any:
        staged: dict[str, tuple[Any, ...]] = {}
        yield _Conn(staged, self.store)
        self.store.update(staged)


class _Conn:
    def __init__(self, staged: dict, committed: dict) -> None:
        self.staged, self.committed = staged, committed

    @contextmanager
    def cursor(self) -> Any:
        yield self

    def execute(self, query: str, params: Any = None) -> None:
        assert (
            "INSERT INTO live_gate_decisions" in query
            and "ON CONFLICT (decision_key) DO NOTHING" in query
        )
        if params[0] not in self.committed and params[0] not in self.staged:
            self.staged[params[0]] = params


_COLS = ("decision_key", "domain", "model_id", "model_version", "metric_kind", "outcome",
         "reason_code", "event_set_sha256", "window_start", "window_end", "detail",
         "decided_at", "written_by")  # fmt: skip


@pytest.mark.parametrize(
    "state",
    ["active", "activating", "deactivating", "failed", "unknown: FileNotFoundError: systemctl"],
)
def test_the_fence_refuses_unless_the_canary_service_is_inactive(state: str) -> None:
    db = _Db([_archived()])
    assert B.main(["--apply"], _db=db, _state=state) == 2
    assert db.reads == 0 and db.store == {}


def _systemctl(load: str, active: str, active_rc: int) -> Any:
    """A fake ``subprocess.run`` answering ``systemctl show -p LoadState`` and
    ``systemctl is-active`` as systemd does."""

    def run(argv: list[str], **kw: Any) -> Any:
        if argv[1] == "show":
            return subprocess.CompletedProcess(argv, 0, stdout=load + "\n")
        assert argv[1] == "is-active", argv
        return subprocess.CompletedProcess(argv, active_rc, stdout=active + "\n")

    return run


def test_without_systemctl_the_fence_fails_closed() -> None:
    def no_systemctl(*a: Any, **k: Any) -> Any:
        raise FileNotFoundError("systemctl")

    assert B.canary_service_state(run=no_systemctl).startswith("unknown:")


def test_the_fence_opens_only_for_a_loaded_inactive_unit() -> None:
    assert B.canary_service_state(run=_systemctl("loaded", "inactive", 3)) == "inactive"


@pytest.mark.parametrize(
    ("load", "active", "rc", "named"),
    [
        # tau's verify: a unit that does not exist prints "inactive" (rc 4) to is-active
        ("not-found", "inactive", 4, "LoadState=not-found"),
        # a MASKED unit answers "inactive" with rc 3: only the LoadState check refuses it
        ("masked", "inactive", 3, "LoadState=masked"),
        ("loaded", "inactive", 4, "inactive (is-active rc=4)"),
        ("loaded", "active", 0, "active (is-active rc=0)"),
        ("loaded", "activating", 3, "activating (is-active rc=3)"),
        ("loaded", "failed", 3, "failed (is-active rc=3)"),
    ],
    ids=["missing-unit", "masked", "inactive-but-rc4", "active", "activating", "failed"],
)
def test_the_fence_refuses_anything_else_and_names_it(
    load: str, active: str, rc: int, named: str
) -> None:
    state = B.canary_service_state(run=_systemctl(load, active, rc))
    assert state != "inactive" and named in state
    db = _Db([_archived()])
    assert B.main(["--apply"], _db=db, _state=state) == 2
    assert db.store == {}


def test_a_dry_run_writes_nothing() -> None:
    db = _Db([_archived()])
    assert B.main([], _db=db, _state="inactive") == 0
    assert db.store == {}


def test_apply_copies_the_archived_decision_exactly() -> None:
    db = _Db([_archived()])
    assert B.main(["--apply"], _db=db, _state="inactive") == 0
    row = dict(zip(_COLS, db.store[KEY], strict=True))
    assert row["metric_kind"] == "weather_event_brier_look1"  # parsed from the key
    assert (row["model_id"], row["model_version"], row["outcome"]) == ("weather_blend_x", 1, "PASS")
    assert row["decided_at"] == "2026-11-02T07:00:03+00:00"  # copied, never now()
    assert (row["window_start"], row["window_end"]) == (
        "2026-10-19T06:30:00+00:00",
        "2026-11-02T06:30:00+00:00",
    )
    assert row["event_set_sha256"] == "a" * 64
    detail = json.loads(row["detail"])
    assert detail["bar"] == {"min_n": 60, "superiority_n": 60} and detail["n_observations"] == 60
    assert row["written_by"] == "backfill:072"


def test_it_is_idempotent_and_never_replaces_a_first_decision() -> None:
    db = _Db([_archived()])
    B.main(["--apply"], _db=db, _state="inactive")
    first = db.store[KEY]
    db.rows = [_archived(outcome="FAIL", reason_code="fail_superiority")]
    B.main(["--apply"], _db=db, _state="inactive")
    assert db.store[KEY] == first


@pytest.mark.parametrize(
    ("over", "why"),
    [
        ({"idempotency_key": "live_look1:no_version"}, "not a look-1 decision key"),
        ({"outcome": "ABANDONED"}, "not a look-1 outcome"),
        ({"subject_id": "another_model"}, "disagrees"),
        # the store's own rules, applied at plan time (never an UNREADABLE row later)
        ({"evidence_end": "2026-11-09T06:30:00+00:00"}, "one look-1 decision has one window"),
    ],
)
def test_a_row_it_cannot_map_is_refused_and_listed(over: dict[str, Any], why: str) -> None:
    inserts, refused = B.plan([_archived(**over)])
    assert inserts == [] and len(refused) == 1 and why in refused[0]["why"]


@pytest.mark.parametrize("argv", [["--apply"], []], ids=["apply", "dry-run"])
def test_one_refused_row_writes_nothing_and_exits_nonzero(argv: list[str], capsys) -> None:  # noqa: ANN001
    """ALL OR NOTHING (tau's ruling): a fenced one-shot cutover. One row that cannot be
    mapped means NO row is written, even the good ones, and the exit is non-zero."""
    db = _Db([_archived(), _archived(idempotency_key="look1:not-a-key")])
    assert B.main(argv, _db=db, _state="inactive") == 1
    assert db.store == {}
    out = json.loads(capsys.readouterr().out)
    assert [r["key"] for r in out["refused_rows"]] == ["look1:not-a-key"]
    assert out["written_or_already_present"] == 0


def test_a_row_with_a_naive_window_is_refused_and_listed_never_a_type_error() -> None:
    inserts, refused = B.plan([_archived(evidence_start="2026-10-19T06:30:00")])
    assert inserts == [] and len(refused) == 1 and "has no time zone" in refused[0]["why"]
