"""The single-look live gate's decision store (RSI S3; migration 072).

Weather decides ONCE, at look-1 (``research.weather_live_gate``). The canary acts on the
FIRST DURABLE decision per trial, on every run, and never on a later recompute (S3
design v3.2.1 §2-§3). That record lives HERE, in ``live_gate_decisions``, and not in
``research_verdicts``: the archive's spec (§6.1.1) says it is never used to compute live
verdicts.

- :func:`record_first` writes the decision and its ``research_verdicts`` archive copy in
  ONE transaction: both rows or neither. The copy is built FROM the stored row, i.e. the
  FIRST decision, whoever wrote it, never from this run's recompute. Its only result is
  done / not done: the canary never gates an action on a write's status (N13: a committed
  first write can be reported otherwise), it reads :func:`read_first`.
- :func:`read_first` answers the record, :data:`ABSENT`, or :data:`UNREADABLE`, kept
  apart: "no decision yet" must never read as "could not read".

"First" means first DURABLE. Look-1 is deterministic (the same ledger gives the same
look-1), so a later recompute can differ only after a retroactive ledger edit inside
look-1's window. That is drift, which the canary reports and never acts on.

Only the gate path writes this store (``retrain_loop``), and research code never touches
it (``tests/unit/research/test_verdicts_containment.py``).
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sibyl.research.verdicts import insert_verdict_on

logger = logging.getLogger(__name__)

#: The ``research_verdicts`` stage of the archive copy (S2's, unchanged).
LOOK1_STAGE = "live_look1"
LOOK1_OUTCOMES = frozenset({"PASS", "FAIL", "INSUFFICIENT"})

_KEY_RE = re.compile(r"^live_look1:(?P<metric_kind>[^:]+):(?P<model_id>.+):v(?P<version>\d+)$")

_COLUMNS = (
    "decision_key",
    "domain",
    "model_id",
    "model_version",
    "metric_kind",
    "outcome",
    "reason_code",
    "event_set_sha256",
    "window_start",
    "window_end",
    "detail",
    "decided_at",
    "written_by",
)

_INSERT = """
    INSERT INTO live_gate_decisions (
        decision_key, domain, model_id, model_version, metric_kind, outcome, reason_code,
        event_set_sha256, window_start, window_end, detail, written_by
    )
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (decision_key) DO NOTHING
"""

_SELECT = f"""
    SELECT {", ".join(_COLUMNS)}
    FROM live_gate_decisions
    WHERE decision_key = %s
"""


def decision_key(metric_kind: str, model_id: str, model_version: int) -> str:
    """The trial's key: S2's archive idempotency key, unchanged."""
    return f"{LOOK1_STAGE}:{metric_kind}:{model_id}:v{int(model_version)}"


def parse_decision_key(key: str) -> tuple[str, str, int]:
    """``(metric_kind, model_id, model_version)`` from a key; ValueError if it is not one.
    ``research_verdicts`` has no metric_kind column, so the backfill reads it from here."""
    match = _KEY_RE.match(key or "")
    if match is None:
        raise ValueError(f"not a look-1 decision key: {key!r}")
    return match["metric_kind"], match["model_id"], int(match["version"])


#: Where S2' archives the look-1 event-set hash and window inside ``reason_detail``
#: (``retrain_loop``'s look-1 write), and where M4's reader looks for them.
DETAIL_SHA_KEY = "event_set_sha256"
DETAIL_WINDOW_KEY = "window"


def _instant(value: Any) -> datetime | None:
    """A window bound as an aware instant: a datetime, or an ISO-8601 string."""
    if value is None:
        return None
    instant = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    if instant.tzinfo is None:
        raise ValueError(f"window bound {value!r} has no time zone")
    return instant


def _utc_iso(value: Any) -> str | None:
    """S2's archived form of a window bound: an ISO-8601 string in UTC."""
    instant = _instant(value)
    return None if instant is None else instant.astimezone(UTC).isoformat()


@dataclass(frozen=True)
class Look1Record:
    """One look-1 decision, as stored."""

    domain: str
    model_id: str
    model_version: int
    metric_kind: str
    outcome: str
    reason_code: str
    event_set_sha256: str | None = None
    window_start: Any = None
    window_end: Any = None
    #: The decision's statistics, the archive's ``reason_detail``. ``bar`` and
    #: ``n_observations`` inside it also fill the archive copy's own columns.
    detail: dict[str, Any] = field(default_factory=dict)
    decided_at: datetime | None = None
    written_by: str = "auto:canary"

    def __post_init__(self) -> None:
        if self.outcome not in LOOK1_OUTCOMES:
            raise ValueError(
                f"invalid look-1 outcome {self.outcome!r}; expected one of {sorted(LOOK1_OUTCOMES)}"
            )
        # One decision, one event set. The dedicated field is the authority; a ``detail``
        # naming ANOTHER set is a contradiction, REFUSED (never silently resolved either
        # way), so no such record is written and no such stored row reads as a decision.
        claimed = self.detail.get(DETAIL_SHA_KEY, self.event_set_sha256)
        if claimed != self.event_set_sha256:
            raise ValueError(
                f"{self.key}: detail names event set {claimed!r} but event_set_sha256 is "
                f"{self.event_set_sha256!r}; one look-1 decision has one event set"
            )
        # The same for the window, compared as INSTANTS (a PG read returns datetimes in
        # the session's zone; the canary and S2' write ISO strings).
        window = [_instant(self.window_start), _instant(self.window_end)]
        if DETAIL_WINDOW_KEY in self.detail:
            named = self.detail[DETAIL_WINDOW_KEY]
            if (
                not isinstance(named, list | tuple)
                or len(named) != 2
                or [_instant(b) for b in named] != window
            ):
                raise ValueError(
                    f"{self.key}: detail names window {named!r} but the record's window is "
                    f"[{self.window_start!r}, {self.window_end!r}]; one look-1 decision has "
                    "one window"
                )

    @property
    def key(self) -> str:
        return decision_key(self.metric_kind, self.model_id, self.model_version)


class _Marker:
    def __init__(self, name: str) -> None:
        self._name = name

    def __repr__(self) -> str:
        return self._name


#: :func:`read_first`: no decision is recorded for the key (the read succeeded).
ABSENT: Any = _Marker("ABSENT")
#: :func:`read_first`: the store could not be read. Never "no decision".
UNREADABLE: Any = _Marker("UNREADABLE")


def record_first(db: Any, record: Look1Record) -> bool:
    """Write ``record`` if it is the FIRST for its key, and the archive copy of whichever
    record is first, in ONE transaction. True when the transaction committed, False on
    any error (logged at ERROR; nothing was written). A later run that finds the store row
    present re-inserts the archive copy idempotently, which repairs a missing one."""
    try:
        with db.transaction() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    _INSERT,
                    (
                        record.key,
                        record.domain,
                        record.model_id,
                        int(record.model_version),
                        record.metric_kind,
                        record.outcome,
                        record.reason_code,
                        record.event_set_sha256,
                        record.window_start,
                        record.window_end,
                        json.dumps(record.detail, default=str, allow_nan=False),
                        record.written_by,
                    ),
                )
                cur.execute(_SELECT, (record.key,))
                row = cur.fetchone()
                if row is None:  # the INSERT above either wrote it or found it
                    raise RuntimeError(f"live_gate_decisions: {record.key} vanished mid-write")
                insert_verdict_on(cur, **_archive_fields(_record_from_row(row)))
        return True
    except Exception:  # noqa: BLE001 — "not done" is an answer; the canary reads the store
        logger.error(
            "live_gate_decisions: recording %s (%s) FAILED; nothing was written",
            record.key,
            record.outcome,
            exc_info=True,
        )
        return False


def read_first(db: Any, key: str) -> Any:
    """The FIRST durable decision for ``key`` (a :class:`Look1Record`), :data:`ABSENT`, or
    :data:`UNREADABLE` (logged at ERROR)."""
    try:
        row = db.fetch_one_dict(_SELECT, (key,))
    except Exception:  # noqa: BLE001 — an unreadable store is its own answer
        logger.error("live_gate_decisions: %s could not be read", key, exc_info=True)
        return UNREADABLE
    if row is None:
        return ABSENT
    try:
        return _record_from_row(row)
    except Exception:  # noqa: BLE001 — a row we cannot interpret is unreadable, not absent
        logger.error("live_gate_decisions: %s has an unreadable row", key, exc_info=True)
        return UNREADABLE


def _record_from_row(row: Any) -> Look1Record:
    """A stored row (a mapping, or a tuple in ``_COLUMNS`` order) as a record."""
    values = dict(row) if isinstance(row, dict) else dict(zip(_COLUMNS, row, strict=True))
    detail = values.get("detail") or {}
    if isinstance(detail, str):
        detail = json.loads(detail)
    return Look1Record(
        domain=values["domain"],
        model_id=values["model_id"],
        model_version=int(values["model_version"]),
        metric_kind=values["metric_kind"],
        outcome=values["outcome"],
        reason_code=values["reason_code"],
        event_set_sha256=values.get("event_set_sha256"),
        window_start=values.get("window_start"),
        window_end=values.get("window_end"),
        detail=dict(detail),
        decided_at=values.get("decided_at"),
        written_by=values.get("written_by") or "",
    )


def _archive_fields(first: Look1Record) -> dict[str, Any]:
    """The ``research_verdicts`` copy of the FIRST record: S2's archive row, field for
    field, built from the stored decision alone. Its ``reason_detail["event_set_sha256"]``
    and ``reason_detail["window"]`` (where S2' puts them, and where M4 reads them) come
    FROM the stored dedicated fields, the window as UTC ISO-8601 strings as S2' writes it:
    a record carrying them only there still archives them."""
    detail = {
        **first.detail,
        DETAIL_SHA_KEY: first.event_set_sha256,
        DETAIL_WINDOW_KEY: [_utc_iso(first.window_start), _utc_iso(first.window_end)],
    }
    return {
        "subject_kind": "model",
        "subject_id": first.model_id,
        "subject_version": int(first.model_version),
        "domain": first.domain,
        "definition": {"challenger_id": first.model_id, "metric_kind": first.metric_kind},
        "outcome": first.outcome,
        "stage": LOOK1_STAGE,
        "reason_code": first.reason_code,
        "reason_detail": detail,
        "bar": detail.get("bar"),
        "evidence_start": first.window_start,
        "evidence_end": first.window_end,
        "n_observations": detail.get("n_observations"),
        "idempotency_key": first.key,
        "source": "autopilot",
        "written_by": first.written_by or "auto:canary",
        "write_trigger": "look1_decisions.record_first",
    }
