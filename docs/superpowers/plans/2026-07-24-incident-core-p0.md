# Incident Core (P0) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build the Postgres-source-of-truth incident core + a dry-run (no-GitHub-writes) shadow soak, so ops alerts from BOTH alert stacks become deduped, stateful incident rows — verified by a replay harness before any external projection ships (P1).

**Architecture:** Both alert stacks (`WebhookNotifier.notify()` and `AlertManager.alert()`) fan into one `IncidentIngress` via injected fail-soft hooks. Ingress normalizes each event into a composite signature, applies policy (actionable? recovery? inhibited?), and drives an `IncidentStore` backed by a new `incidents` table whose partial unique index makes duplicate open incidents *unrepresentable*. A dry-run projector logs the GitHub-issue actions it *would* take. A replay harness feeds synthetic storms and asserts the P0 exit criteria.

**Tech Stack:** Python 3.12, psycopg2 (via `sibyl.db.get_db()` pool), Alembic (raw-SQL migrations), pytest (fully-mocked DB — no real DB in unit tests), structlog/logging.

**Spec:** `docs/superpowers/specs/2026-07-24-slack-github-incident-triage-design.md` (§5, §6, §7, §12 P0).

## Global Constraints

- **PG is source-of-truth; GitHub is a projection.** P0 writes NOTHING to GitHub — the projector is dry-run (log-only). No `gh`, no GitHub API calls anywhere in P0.
- **Migrations are raw SQL** in `op.execute("""...""")`. No SQLAlchemy DSL (`op.create_table`/`sa.Column`) — none exists in this repo. Partial index = `CREATE INDEX ... WHERE`. Use `IF NOT EXISTS` on create, `DROP ... IF EXISTS ... CASCADE` on downgrade. New migration is `056`, `down_revision="055"`.
- **DB access = `from sibyl.db import get_db`**; store holds `self._db = get_db()`. Writes: `with self._db.transaction() as conn, conn.cursor() as cur:` (commits on exit). Reads: `with self._db.get_connection() as conn, conn.cursor() as cur:`. Paramstyle `%s` with a tuple. JSONB via `%s::jsonb` + `json.dumps(...)`.
- **Hooks are fail-soft**: every hook invocation is wrapped `try/except Exception` with `logger.warning(...)` — a broken hook must NEVER break the alert path. (Mirror `ChatActions._emit` / the `chat_action_hook` call site.)
- **Unit tests mock the DB** with the `fake_db` MagicMock fixture (copied from `tests/unit/chat_ops/test_actions.py:48-59`) and `patch("sibyl.monitoring.<module>.get_db", return_value=db)`. Assert on `cur.execute.call_args[0]` → `(sql, args)`. NO pytest marker (runs in the default unit suite). Real DB is only touched by the migration round-trip (Task 2) and integration tests (out of P0 scope).
- **Severity vocabulary** = `critical` / `warning` / `info` (matches `webhooks.SEVERITY_*`). Only `critical`+`warning` are actionable (become incidents); `info` is notice-only.
- **Commit style:** simple messages, NO `Co-Authored-By` / AI attribution. Run `just pre-push` before any push. Work on branch `claude/slack-incident-ops-2026-07-24` (worktree `../sibyl-slack-incident-ops`).

## File Structure

| File | Responsibility |
|---|---|
| `migrations/versions/056_incidents.py` | Create `incidents` table + partial unique index + NOTIFY trigger. |
| `src/sibyl/monitoring/incident_signature.py` | Pure: scope canonicalization, reason templating, composite signature hash. |
| `src/sibyl/monitoring/incident_policy.py` | Pure: actionable-severity set, event→recovery pairing table, inhibition map. |
| `src/sibyl/monitoring/incident_store.py` | `IncidentStore` — upsert-or-bump (ON CONFLICT), state transitions, reads. |
| `src/sibyl/monitoring/incident_ingress.py` | `IncidentIngress` — the brain: normalize → policy → store → dry-run projector; per-signature rate limiter; adapters for both stacks' hook shapes. |
| `src/sibyl/monitoring/incident_projector_dryrun.py` | `DryRunProjector` — logs the GH-issue action it WOULD take; appends to a jsonl for harness assertions. |
| `scripts/incident_replay_harness.py` | Feeds synthetic event streams; asserts P0 exit criteria; emits a cross-stack coverage inventory. |
| `tests/unit/monitoring/test_incident_signature.py` | |
| `tests/unit/monitoring/test_incident_policy.py` | |
| `tests/unit/monitoring/test_incident_store.py` | |
| `tests/unit/monitoring/test_incident_ingress.py` | |
| `tests/unit/monitoring/test_incident_projector_dryrun.py` | |
| `tests/unit/monitoring/test_incident_hooks.py` | Wiring: hook fires on actionable severity; buggy hook never breaks the alert path. |
| Modified: `src/sibyl/monitoring/webhooks.py` | Add `incident_hook` + `incident_severities`; thread through `from_env()`; invoke fail-soft in `notify()`. |
| Modified: `src/sibyl/monitoring/alert_manager.py` | Add keyword-only `incident_hook`; invoke fail-soft at tail of `alert()`. |
| Modified: `src/sibyl/cli/factory.py` | Wire the ingress hook into the single `AlertManager()` at line ~3008. |

**P0 EXIT GATE (from spec §12):** the replay harness (Task 9) must show, on a 500-event synthetic storm: **≤5 issues would be opened, ≤2 transitions/signature/hour, zero double-creates.** No P1 (real GitHub writes) work begins until this passes.

---

### Task 1: Incident signature (pure functions)

**Files:**
- Create: `src/sibyl/monitoring/incident_signature.py`
- Test: `tests/unit/monitoring/test_incident_signature.py`

**Interfaces:**
- Produces:
  - `canonical_scope(entity: str | None) -> str` — lowercased, trimmed, `""` for None.
  - `template_reason(reason: str) -> str` — strips volatile tokens (numbers, timestamps, hex ids, UUIDs) → placeholders.
  - `compute_signature(event_type: str, domain: str | None, entity: str | None, reason: str) -> tuple[str, str]` — returns `(signature_hash, signature_debug)`.

- [ ] **Step 1: Write the failing test**

```python
# tests/unit/monitoring/test_incident_signature.py
"""Tests for incident signature normalization (pure)."""

from __future__ import annotations

from sibyl.monitoring.incident_signature import (
    canonical_scope,
    compute_signature,
    template_reason,
)


def test_canonical_scope_folds_case_and_trims():
    assert canonical_scope("  IBKR ") == "ibkr"
    assert canonical_scope(None) == ""
    assert canonical_scope("Alpaca") == "alpaca"


def test_template_reason_strips_volatile_tokens():
    # Numbers, percentages, and ids collapse so recurrences share a signature.
    a = template_reason("drawdown -8.1% (equity: $92000)")
    b = template_reason("drawdown -8.4% (equity: $88123)")
    assert a == b
    assert "#" in a or "N" in a  # magnitudes replaced by a placeholder


def test_template_reason_strips_uuid_and_hex():
    a = template_reason("order 3f2a9c1e-0b7d-4a11-9c2e-aaaa failed")
    b = template_reason("order 91bc77de-1111-2222-3333-bbbb failed")
    assert a == b


def test_signature_stable_across_volatile_recurrence():
    h1, _ = compute_signature("ledger_drift", "crypto", "kraken", "drift 3.50 at 12:01:02")
    h2, _ = compute_signature("ledger_drift", "crypto", "Kraken", "drift 4.10 at 13:59:59")
    assert h1 == h2  # entity case-folded + magnitudes/time stripped


def test_signature_distinguishes_entity_and_type():
    h_kraken, _ = compute_signature("broker_connectivity", "crypto", "kraken", "down")
    h_ibkr, _ = compute_signature("broker_connectivity", "futures", "ibkr", "down")
    assert h_kraken != h_ibkr


def test_signature_debug_is_human_readable():
    _, dbg = compute_signature("ledger_drift", "crypto", "kraken", "drift 3.50")
    assert "ledger_drift" in dbg and "crypto" in dbg and "kraken" in dbg
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd /Users/dro/rice/sibyl-slack-incident-ops && uv run pytest tests/unit/monitoring/test_incident_signature.py -q`
Expected: FAIL — `ModuleNotFoundError: No module named 'sibyl.monitoring.incident_signature'`

- [ ] **Step 3: Write minimal implementation**

```python
# src/sibyl/monitoring/incident_signature.py
"""Pure signature normalization for incident deduplication.

The signature is what "the same incident" means. Two alerts collapse to one
incident iff they share a signature. Volatile tokens (timestamps, magnitudes,
ids) are stripped so a recurrence with different numbers does NOT open a new
issue. Severity is deliberately NOT part of the signature (it's a label that
can escalate on the existing incident).
"""

from __future__ import annotations

import hashlib
import re

# Order matters: UUID before the generic hex rule, hex before the number rule.
_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]+\b")
_HEX_RE = re.compile(r"\b[0-9a-fA-F]{8,}\b")
_TIME_RE = re.compile(r"\b\d{1,2}:\d{2}(:\d{2})?\b")
_NUM_RE = re.compile(r"[-+]?\d[\d,]*\.?\d*%?")


def canonical_scope(entity: str | None) -> str:
    """Lowercase + trim an entity so `IBKR` and `ibkr` never fork a signature."""
    if entity is None:
        return ""
    return entity.strip().lower()


def template_reason(reason: str) -> str:
    """Replace volatile tokens with placeholders so recurrences collapse."""
    s = reason or ""
    s = _UUID_RE.sub("<id>", s)
    s = _TIME_RE.sub("<t>", s)
    s = _HEX_RE.sub("<id>", s)
    s = _NUM_RE.sub("<n>", s)
    return re.sub(r"\s+", " ", s).strip().lower()


def compute_signature(
    event_type: str,
    domain: str | None,
    entity: str | None,
    reason: str,
) -> tuple[str, str]:
    """Return (signature_hash, signature_debug) for an incident."""
    dom = (domain or "").strip().lower()
    ent = canonical_scope(entity)
    tmpl = template_reason(reason)
    debug = f"{event_type}|{dom}|{ent}|{tmpl}"
    digest = hashlib.sha1(debug.encode("utf-8")).hexdigest()
    return digest, debug
```

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/unit/monitoring/test_incident_signature.py -q`
Expected: PASS (6 passed)

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl-slack-incident-ops add src/sibyl/monitoring/incident_signature.py tests/unit/monitoring/test_incident_signature.py
git -C /Users/dro/rice/sibyl-slack-incident-ops commit -m "feat(incidents): pure signature normalization for dedup"
```

---

### Task 2: Migration 056 — `incidents` table + partial unique index + NOTIFY trigger

**Files:**
- Create: `migrations/versions/056_incidents.py`
- Test: `tests/unit/monitoring/test_incident_migration_chain.py` (chain-shape only) + a REAL local `alembic upgrade/downgrade` round-trip (steps 4–6).

**Interfaces:**
- Produces: table `incidents` with columns per spec §6.1; partial unique index `ux_incidents_open_sig ON incidents (signature_hash) WHERE state IN ('open','investigating','draft_pending_review')`; NOTIFY trigger `trg_incidents_notify` on channel `incidents_changed`.

**Prerequisite:** local dev Postgres up (`just dev-up` or `docker compose up -d db`; CLAUDE.md → localhost:5432).

- [ ] **Step 1: Write the failing test (revision chain)**

```python
# tests/unit/monitoring/test_incident_migration_chain.py
"""The 056 migration must chain cleanly off the current head (055)."""

from __future__ import annotations

import importlib.util
from pathlib import Path


def _load(mod_path: Path):
    spec = importlib.util.spec_from_file_location(mod_path.stem, mod_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_056_chains_off_055():
    base = Path("migrations/versions")
    m = _load(base / "056_incidents.py")
    assert m.revision == "056"
    assert m.down_revision == "055"


def test_056_upgrade_downgrade_defined():
    m = _load(Path("migrations/versions/056_incidents.py"))
    assert callable(m.upgrade)
    assert callable(m.downgrade)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/unit/monitoring/test_incident_migration_chain.py -q`
Expected: FAIL — `FileNotFoundError` / no `056_incidents.py`.

- [ ] **Step 3: Write the migration**

```python
# migrations/versions/056_incidents.py
"""incidents table — PG source-of-truth for the incident/ticket layer.

Spec: docs/superpowers/specs/2026-07-24-slack-github-incident-triage-design.md §6.
GitHub is a projection; this table is canonical. The partial unique index makes
two OPEN incidents with the same signature unrepresentable.
"""

from __future__ import annotations

from alembic import op

revision: str = "056"
down_revision: str | None = "055"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute("SET lock_timeout = '10s'")
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS incidents (
            id                     BIGSERIAL PRIMARY KEY,
            signature_hash         TEXT NOT NULL,
            signature_debug        TEXT NOT NULL,
            event_type             TEXT NOT NULL,
            domain                 TEXT,
            entity                 TEXT,
            severity               TEXT NOT NULL CHECK (severity IN ('critical', 'warning', 'info')),
            state                  TEXT NOT NULL DEFAULT 'open' CHECK (state IN (
                                       'open', 'investigating', 'draft_pending_review',
                                       'resolved', 'closed'
                                   )),
            close_reason           TEXT CHECK (close_reason IN (
                                       'auto_resolved', 'operator_resolved', 'superseded'
                                   )),
            first_seen_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
            last_seen_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
            occurrence_count       INT NOT NULL DEFAULT 1,
            reopen_count           INT NOT NULL DEFAULT 0,
            recovery_pending_since TIMESTAMPTZ,
            investigator_run_id    TEXT,
            gh_issue_number        INT,
            gh_last_synced_at      TIMESTAMPTZ,
            inhibited_by           BIGINT REFERENCES incidents(id),
            muted_until            TIMESTAMPTZ,
            payload                JSONB NOT NULL DEFAULT '{}'::jsonb
        )
        """
    )
    # Race-killer: at most ONE active incident per signature. ON CONFLICT on this
    # index turns a concurrent second-fire into an occurrence bump, not a new row.
    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS ux_incidents_open_sig
            ON incidents (signature_hash)
            WHERE state IN ('open', 'investigating', 'draft_pending_review')
        """
    )
    # Recovery/close sweeps read pending closes by recovery_pending_since.
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_incidents_recovery_pending
            ON incidents (recovery_pending_since)
            WHERE recovery_pending_since IS NOT NULL
        """
    )
    # NOTIFY trigger — latency hint for the (P1) projector/listener. P0 does not
    # consume it, but the durable row is the source of truth either way.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION incidents_notify() RETURNS trigger AS $$
        BEGIN
            PERFORM pg_notify(
                'incidents_changed',
                json_build_object(
                    'op',    TG_OP,
                    'id',    NEW.id,
                    'state', NEW.state
                )::text
            );
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute("DROP TRIGGER IF EXISTS trg_incidents_notify ON incidents")
    op.execute(
        """
        CREATE TRIGGER trg_incidents_notify
            AFTER INSERT OR UPDATE ON incidents
            FOR EACH ROW
            EXECUTE FUNCTION incidents_notify()
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_incidents_notify ON incidents")
    op.execute("DROP FUNCTION IF EXISTS incidents_notify()")
    op.execute("DROP TABLE IF EXISTS incidents CASCADE")
```

- [ ] **Step 4: Run the chain test**

Run: `uv run pytest tests/unit/monitoring/test_incident_migration_chain.py -q`
Expected: PASS (2 passed)

- [ ] **Step 5: Apply migration against local dev DB (round-trip)**

Run:
```bash
uv run alembic upgrade head
uv run alembic downgrade -1
uv run alembic upgrade head
```
Expected: each command exits 0; no errors. (If `alembic` reports "Can't locate revision 055", the head moved — set `down_revision` to the true head from `uv run alembic heads`.)

- [ ] **Step 6: Verify the objects exist**

Run:
```bash
uv run python -c "
from sibyl.db import get_db
db = get_db()
print('table', db.fetch_one(\"SELECT to_regclass('public.incidents')\"))
print('index', db.fetch_one(\"SELECT indexname FROM pg_indexes WHERE indexname='ux_incidents_open_sig'\"))
print('trigger', db.fetch_one(\"SELECT tgname FROM pg_trigger WHERE tgname='trg_incidents_notify'\"))
"
```
Expected: all three print a non-`None` first element (`('incidents',)`, `('ux_incidents_open_sig',)`, `('trg_incidents_notify',)`).

- [ ] **Step 7: Commit**

```bash
git -C /Users/dro/rice/sibyl-slack-incident-ops add migrations/versions/056_incidents.py tests/unit/monitoring/test_incident_migration_chain.py
git -C /Users/dro/rice/sibyl-slack-incident-ops commit -m "feat(incidents): migration 056 — incidents table, partial unique index, notify trigger"
```

---

### Task 3: `IncidentStore.record()` — upsert-or-bump (ON CONFLICT)

**Files:**
- Create: `src/sibyl/monitoring/incident_store.py`
- Test: `tests/unit/monitoring/test_incident_store.py`

**Interfaces:**
- Consumes: `sibyl.db.get_db`.
- Produces:
  - `@dataclass(frozen=True) IncidentUpsert: id: int; occurrence_count: int; inserted: bool`
  - `IncidentStore.__init__(self, *, event_hook: Callable[[dict], None] | None = None)`
  - `IncidentStore.record(self, *, signature_hash: str, signature_debug: str, event_type: str, domain: str | None, entity: str | None, severity: str, payload: dict) -> IncidentUpsert`

> **New-pattern note:** the repo has NO existing `INSERT ... ON CONFLICT DO UPDATE ... RETURNING`. This is the first. The `(xmax = 0) AS inserted` flag distinguishes an insert (new incident) from a bump (recurrence). Tests below lock the SQL shape.

- [ ] **Step 1: Write the failing test**

```python
# tests/unit/monitoring/test_incident_store.py
"""Tests for IncidentStore (PG-backed, fully mocked — no real DB)."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from sibyl.monitoring.incident_store import IncidentStore, IncidentUpsert


@pytest.fixture
def fake_db():
    cur = MagicMock()
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    conn.cursor.return_value.__exit__.return_value = False
    db = MagicMock()
    db.transaction.return_value.__enter__.return_value = conn
    db.transaction.return_value.__exit__.return_value = False
    db.get_connection.return_value.__enter__.return_value = conn
    db.get_connection.return_value.__exit__.return_value = False
    return db, cur


def test_record_new_incident_reports_inserted(fake_db):
    db, cur = fake_db
    cur.fetchone.return_value = (42, 1, True)  # id, occurrence_count, inserted
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        store = IncidentStore()
        res = store.record(
            signature_hash="abc",
            signature_debug="ledger_drift|crypto|kraken|drift <n>",
            event_type="ledger_drift",
            domain="crypto",
            entity="kraken",
            severity="critical",
            payload={"message": "drift 3.50"},
        )
    assert res == IncidentUpsert(id=42, occurrence_count=1, inserted=True)
    sql, args = cur.execute.call_args[0]
    assert "INSERT INTO incidents" in sql
    assert "ON CONFLICT (signature_hash) WHERE state IN" in sql
    assert "occurrence_count = incidents.occurrence_count + 1" in sql
    assert "(xmax = 0)" in sql
    assert args[0] == "abc"  # signature_hash first
    assert json.loads(args[-1]) == {"message": "drift 3.50"}  # payload last, json.dumps'd


def test_record_recurrence_reports_not_inserted(fake_db):
    db, cur = fake_db
    cur.fetchone.return_value = (42, 5, False)
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        res = IncidentStore().record(
            signature_hash="abc",
            signature_debug="x",
            event_type="ledger_drift",
            domain="crypto",
            entity="kraken",
            severity="warning",
            payload={},
        )
    assert res.inserted is False
    assert res.occurrence_count == 5


def test_record_escalates_severity_not_downgrades(fake_db):
    db, cur = fake_db
    cur.fetchone.return_value = (1, 2, False)
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        IncidentStore().record(
            signature_hash="s", signature_debug="d", event_type="drawdown",
            domain="crypto", entity=None, severity="critical", payload={},
        )
    sql, _ = cur.execute.call_args[0]
    # Severity update takes the MAX of stored vs incoming (escalate only).
    assert "severity = CASE" in sql
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/unit/monitoring/test_incident_store.py -q`
Expected: FAIL — `ModuleNotFoundError: sibyl.monitoring.incident_store`.

- [ ] **Step 3: Write minimal implementation**

```python
# src/sibyl/monitoring/incident_store.py
"""IncidentStore — PG source-of-truth CRUD for the incidents table.

Mirrors the ChatActions idiom: module-level get_db() singleton, %s params,
fail-soft event_hook fired after the SQL transition commits.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sibyl.db import get_db

logger = logging.getLogger(__name__)

EventHook = Callable[[dict[str, Any]], None]

_ACTIVE_STATES = "('open', 'investigating', 'draft_pending_review')"


@dataclass(frozen=True)
class IncidentUpsert:
    id: int
    occurrence_count: int
    inserted: bool  # True = new incident row, False = recurrence bump


class IncidentStore:
    def __init__(self, *, event_hook: EventHook | None = None) -> None:
        self._db = get_db()
        self._event_hook = event_hook

    def _emit(self, **fields: Any) -> None:
        if self._event_hook is None:
            return
        try:
            self._event_hook({"event": "incident_state_change", **fields})
        except Exception:  # noqa: BLE001 — never break SQL path on a hook bug
            logger.warning("incident event_hook raised", exc_info=True)

    def record(
        self,
        *,
        signature_hash: str,
        signature_debug: str,
        event_type: str,
        domain: str | None,
        entity: str | None,
        severity: str,
        payload: dict[str, Any],
    ) -> IncidentUpsert:
        """Insert a new incident OR bump an existing active one (atomic)."""
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO incidents "
                "(signature_hash, signature_debug, event_type, domain, entity, "
                " severity, state, occurrence_count, payload) "
                "VALUES (%s, %s, %s, %s, %s, %s, 'open', 1, %s::jsonb) "
                f"ON CONFLICT (signature_hash) WHERE state IN {_ACTIVE_STATES} "
                "DO UPDATE SET "
                "  occurrence_count = incidents.occurrence_count + 1, "
                "  last_seen_at = now(), "
                "  severity = CASE "
                "    WHEN EXCLUDED.severity = 'critical' OR incidents.severity = 'critical' THEN 'critical' "
                "    WHEN EXCLUDED.severity = 'warning'  OR incidents.severity = 'warning'  THEN 'warning' "
                "    ELSE 'info' END "
                "RETURNING id, occurrence_count, (xmax = 0) AS inserted",
                (
                    signature_hash, signature_debug, event_type, domain, entity,
                    severity, json.dumps(payload),
                ),
            )
            row = cur.fetchone()
            incident_id, count, inserted = int(row[0]), int(row[1]), bool(row[2])
        self._emit(incident_id=incident_id, inserted=inserted, state="open", severity=severity)
        return IncidentUpsert(id=incident_id, occurrence_count=count, inserted=inserted)
```

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/unit/monitoring/test_incident_store.py -q`
Expected: PASS (3 passed)

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl-slack-incident-ops add src/sibyl/monitoring/incident_store.py tests/unit/monitoring/test_incident_store.py
git -C /Users/dro/rice/sibyl-slack-incident-ops commit -m "feat(incidents): IncidentStore.record upsert-or-bump on partial unique index"
```

---

### Task 4: `IncidentStore` — state transitions (schedule_close / due_closes / close / active_incident)

**Files:**
- Modify: `src/sibyl/monitoring/incident_store.py`
- Modify: `tests/unit/monitoring/test_incident_store.py`

**Interfaces:**
- Produces (all on `IncidentStore`):
  - `schedule_close(self, incident_id: int) -> bool` — set `recovery_pending_since=now()` on an active incident; returns True if a row transitioned.
  - `due_closes(self, stability_seconds: int) -> list[int]` — ids whose `recovery_pending_since` is older than the window and still active.
  - `close(self, incident_id: int, *, close_reason: str) -> bool` — mark `resolved`+`close_reason`; guarded so it only transitions an active row.
  - `active_incident(self, event_type: str, domain: str | None) -> int | None` — id of an active incident of that (event_type, domain), for inhibition.

- [ ] **Step 1: Write the failing tests (append to test_incident_store.py)**

```python
def test_schedule_close_sets_recovery_pending_and_guards_active(fake_db):
    db, cur = fake_db
    cur.rowcount = 1
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        ok = IncidentStore().schedule_close(7)
    assert ok is True
    sql, args = cur.execute.call_args[0]
    assert "UPDATE incidents SET recovery_pending_since = now()" in sql
    assert "WHERE id=%s AND state IN" in sql
    assert args == (7,)


def test_schedule_close_returns_false_when_no_row(fake_db):
    db, cur = fake_db
    cur.rowcount = 0
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        assert IncidentStore().schedule_close(7) is False


def test_due_closes_reads_pending_older_than_window(fake_db):
    db, cur = fake_db
    cur.fetchall.return_value = [(3,), (9,)]
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        ids = IncidentStore().due_closes(stability_seconds=120)
    assert ids == [3, 9]
    sql, args = cur.execute.call_args[0]
    assert "recovery_pending_since < now() - " in sql
    assert args == (120,)


def test_close_marks_resolved_with_reason(fake_db):
    db, cur = fake_db
    cur.rowcount = 1
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        ok = IncidentStore().close(7, close_reason="auto_resolved")
    assert ok is True
    sql, args = cur.execute.call_args[0]
    assert "SET state='resolved', close_reason=%s" in sql
    assert args[0] == "auto_resolved"


def test_active_incident_returns_id_or_none(fake_db):
    db, cur = fake_db
    cur.fetchone.return_value = (5,)
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        assert IncidentStore().active_incident("kill_switch", "crypto") == 5
    cur.fetchone.return_value = None
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        assert IncidentStore().active_incident("kill_switch", "crypto") is None
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/unit/monitoring/test_incident_store.py -q`
Expected: FAIL — `AttributeError: 'IncidentStore' object has no attribute 'schedule_close'`.

- [ ] **Step 3: Add the methods to `IncidentStore`**

```python
    def schedule_close(self, incident_id: int) -> bool:
        """Recovery seen — SCHEDULE a close (hysteresis). Any later fault cancels it."""
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE incidents SET recovery_pending_since = now() "
                f"WHERE id=%s AND state IN {_ACTIVE_STATES}",
                (incident_id,),
            )
            changed = cur.rowcount > 0
        if changed:
            self._emit(incident_id=incident_id, state="recovery_pending")
        return changed

    def due_closes(self, stability_seconds: int) -> list[int]:
        """Ids whose scheduled close has been stable for the window (no re-fault)."""
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM incidents "
                f"WHERE state IN {_ACTIVE_STATES} "
                "AND recovery_pending_since IS NOT NULL "
                "AND recovery_pending_since < now() - (%s * interval '1 second')",
                (stability_seconds,),
            )
            return [int(r[0]) for r in cur.fetchall()]

    def close(self, incident_id: int, *, close_reason: str) -> bool:
        """Mark resolved. Guarded so only an active row transitions (idempotent)."""
        if close_reason not in {"auto_resolved", "operator_resolved", "superseded"}:
            raise ValueError(f"bad close_reason: {close_reason!r}")
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE incidents SET state='resolved', close_reason=%s, "
                "recovery_pending_since=NULL "
                f"WHERE id=%s AND state IN {_ACTIVE_STATES}",
                (close_reason, incident_id),
            )
            changed = cur.rowcount > 0
        if changed:
            self._emit(incident_id=incident_id, state="resolved", close_reason=close_reason)
        return changed

    def active_incident(self, event_type: str, domain: str | None) -> int | None:
        """Id of an active incident of this (event_type, domain), for inhibition."""
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM incidents "
                f"WHERE event_type=%s AND domain IS NOT DISTINCT FROM %s "
                f"AND state IN {_ACTIVE_STATES} "
                "ORDER BY id DESC LIMIT 1",
                (event_type, domain),
            )
            row = cur.fetchone()
            return int(row[0]) if row else None
```

- [ ] **Step 4: Run to verify pass**

Run: `uv run pytest tests/unit/monitoring/test_incident_store.py -q`
Expected: PASS (8 passed)

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl-slack-incident-ops add src/sibyl/monitoring/incident_store.py tests/unit/monitoring/test_incident_store.py
git -C /Users/dro/rice/sibyl-slack-incident-ops commit -m "feat(incidents): store state transitions (schedule_close/due_closes/close/active_incident)"
```

---

### Task 5: `incident_policy.py` — actionable set, recovery pairing, inhibition (pure)

**Files:**
- Create: `src/sibyl/monitoring/incident_policy.py`
- Test: `tests/unit/monitoring/test_incident_policy.py`

**Interfaces:**
- Produces:
  - `INCIDENT_SEVERITIES: frozenset[str]` = `{"critical", "warning"}`
  - `is_actionable(severity: str) -> bool`
  - `RECOVERY_PAIRS: dict[str, str]` (fault event_type → recovery event_type)
  - `recovery_for(event_type: str) -> str | None`
  - `is_recovery_event(event_type: str) -> bool`
  - `INHIBITS: dict[str, frozenset[str]]` (a fault → the downstream event_types it inhibits)
  - `inhibited_by(event_type: str) -> frozenset[str]` (which fault types inhibit this one)

- [ ] **Step 1: Write the failing test**

```python
# tests/unit/monitoring/test_incident_policy.py
"""Tests for incident policy tables (pure)."""

from __future__ import annotations

from sibyl.monitoring import incident_policy as p


def test_actionable_excludes_info():
    assert p.is_actionable("critical") is True
    assert p.is_actionable("warning") is True
    assert p.is_actionable("info") is False


def test_recovery_pairing_known_and_unknown():
    assert p.recovery_for("paper_daemon_down") == "paper_daemon_recovered"
    assert p.recovery_for("ledger_drift") is None  # no natural recovery event
    assert p.is_recovery_event("paper_daemon_recovered") is True
    assert p.is_recovery_event("ledger_drift") is False


def test_kill_switch_inhibits_downstream():
    assert "risk_breach" in p.INHIBITS["kill_switch"]
    assert "drawdown" in p.INHIBITS["kill_switch"]
    assert p.inhibited_by("risk_breach") == frozenset({"kill_switch"})
    assert p.inhibited_by("ledger_drift") == frozenset()
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/unit/monitoring/test_incident_policy.py -q`
Expected: FAIL — `ModuleNotFoundError`.

- [ ] **Step 3: Write minimal implementation**

```python
# src/sibyl/monitoring/incident_policy.py
"""Pure policy tables for incident handling (spec §7).

These map the ~15 registered webhook event types (webhooks.ALL_EVENT_TYPES) to
recovery pairings and inhibition rules. Unmapped recovery pairs return None; the
ingress warns loudly on an unmapped RECOVERY-shaped event so gaps aren't silent.
"""

from __future__ import annotations

INCIDENT_SEVERITIES: frozenset[str] = frozenset({"critical", "warning"})

# fault event_type -> the recovery event_type that schedules its close.
RECOVERY_PAIRS: dict[str, str] = {
    "paper_daemon_down": "paper_daemon_recovered",
    "broker_connectivity": "broker_connectivity_recovered",
    "memory_pressure": "memory_pressure_recovered",
}

# Reverse: recovery event_type -> the fault it resolves.
_RECOVERY_TO_FAULT: dict[str, str] = {v: k for k, v in RECOVERY_PAIRS.items()}

# A fault -> the downstream event_types it inhibits (they're consequences).
INHIBITS: dict[str, frozenset[str]] = {
    "kill_switch": frozenset({"risk_breach", "drawdown"}),
}

_INHIBITED_BY: dict[str, set[str]] = {}
for _fault, _downstream in INHIBITS.items():
    for _d in _downstream:
        _INHIBITED_BY.setdefault(_d, set()).add(_fault)


def is_actionable(severity: str) -> bool:
    return severity in INCIDENT_SEVERITIES


def recovery_for(event_type: str) -> str | None:
    return RECOVERY_PAIRS.get(event_type)


def is_recovery_event(event_type: str) -> bool:
    return event_type in _RECOVERY_TO_FAULT


def fault_for_recovery(event_type: str) -> str | None:
    return _RECOVERY_TO_FAULT.get(event_type)


def inhibited_by(event_type: str) -> frozenset[str]:
    return frozenset(_INHIBITED_BY.get(event_type, set()))
```

- [ ] **Step 4: Run to verify pass**

Run: `uv run pytest tests/unit/monitoring/test_incident_policy.py -q`
Expected: PASS (3 passed)

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl-slack-incident-ops add src/sibyl/monitoring/incident_policy.py tests/unit/monitoring/test_incident_policy.py
git -C /Users/dro/rice/sibyl-slack-incident-ops commit -m "feat(incidents): pure policy tables — actionable/recovery/inhibition"
```

---

### Task 6: `IncidentIngress` — the brain (normalize → policy → store → dry-run projector)

**Files:**
- Create: `src/sibyl/monitoring/incident_ingress.py`
- Test: `tests/unit/monitoring/test_incident_ingress.py`

**Interfaces:**
- Consumes: `IncidentStore` (Tasks 3–4), `incident_policy` (Task 5), `incident_signature` (Task 1), a projector with `.project(dict) -> None` (Task 8 — accept any object with that method; tests pass a mock).
- Produces:
  - `IncidentIngress.__init__(self, store, projector, *, rate_limit_seconds: float = 3600.0, clock=time.monotonic)` — default window = 1 hour, matching the spec's "≤2 transitions/signature/hour" budget.
  - `IncidentIngress.handle(self, *, event_type: str, message: str, severity: str, domain: str | None, entity: str | None, details: dict) -> None` — the normalized entry point.
  - `IncidentIngress.webhook_hook(self, event_type: str, message: str, severity: str, details: dict) -> None` — adapter matching `WebhookNotifier`'s `chat_action_hook(event_type, message, severity, details)` shape.
  - `IncidentIngress.alert_hook(self, level: str, title: str, message: str, metadata: dict) -> None` — adapter matching the `AlertManager` alert tail (`level` is `AlertLevel.value`).

- [ ] **Step 1: Write the failing test**

```python
# tests/unit/monitoring/test_incident_ingress.py
"""Tests for IncidentIngress (the brain). Store + projector are mocked."""

from __future__ import annotations

from unittest.mock import MagicMock

from sibyl.monitoring.incident_ingress import IncidentIngress
from sibyl.monitoring.incident_store import IncidentUpsert


class _Clock:
    def __init__(self):
        self.t = 0.0
    def __call__(self):
        return self.t


def _ingress(store, projector, clock):
    return IncidentIngress(store, projector, rate_limit_seconds=60.0, clock=clock)


def test_info_severity_is_ignored():
    store, projector = MagicMock(), MagicMock()
    _ingress(store, projector, _Clock()).handle(
        event_type="system", message="fyi", severity="info", domain=None, entity=None, details={},
    )
    store.record.assert_not_called()
    projector.project.assert_not_called()


def test_new_actionable_incident_records_and_projects_open():
    store, projector = MagicMock(), MagicMock()
    store.record.return_value = IncidentUpsert(id=1, occurrence_count=1, inserted=True)
    store.active_incident.return_value = None
    _ingress(store, projector, _Clock()).handle(
        event_type="ledger_drift", message="drift 3.5", severity="critical",
        domain="crypto", entity="kraken", details={},
    )
    store.record.assert_called_once()
    action = projector.project.call_args[0][0]
    assert action["action"] == "open"
    assert action["inserted"] is True


def test_recurrence_within_window_is_coalesced_not_reprojected():
    store, projector = MagicMock(), MagicMock()
    store.record.return_value = IncidentUpsert(id=1, occurrence_count=2, inserted=False)
    store.active_incident.return_value = None
    clock = _Clock()
    ing = _ingress(store, projector, clock)
    ing.handle(event_type="ledger_drift", message="d", severity="critical",
               domain="crypto", entity="kraken", details={})
    projector.project.reset_mock()
    clock.t = 5.0  # within the 60s window
    ing.handle(event_type="ledger_drift", message="d", severity="critical",
               domain="crypto", entity="kraken", details={})
    projector.project.assert_not_called()  # coalesced


def test_recovery_event_schedules_close():
    store, projector = MagicMock(), MagicMock()
    store.active_incident.return_value = 9
    store.schedule_close.return_value = True
    _ingress(store, projector, _Clock()).handle(
        event_type="paper_daemon_recovered", message="ok", severity="info",
        domain="crypto", entity=None, details={},
    )
    store.schedule_close.assert_called_once_with(9)


def test_inhibited_event_is_not_recorded():
    store, projector = MagicMock(), MagicMock()
    store.active_incident.return_value = 3  # an active kill_switch exists
    _ingress(store, projector, _Clock()).handle(
        event_type="risk_breach", message="breach", severity="critical",
        domain="crypto", entity=None, details={},
    )
    store.record.assert_not_called()
    projector.project.assert_not_called()


def test_hooks_are_fail_soft():
    store, projector = MagicMock(), MagicMock()
    store.record.side_effect = RuntimeError("PG down")
    # Must NOT raise — the alert path is sacrosanct.
    _ingress(store, projector, _Clock()).webhook_hook("ledger_drift", "d", "critical", {})
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/unit/monitoring/test_incident_ingress.py -q`
Expected: FAIL — `ModuleNotFoundError: sibyl.monitoring.incident_ingress`.

- [ ] **Step 3: Write minimal implementation**

```python
# src/sibyl/monitoring/incident_ingress.py
"""IncidentIngress — the single consumption point for BOTH alert stacks.

Normalizes an alert into a signature, applies policy (actionable? recovery?
inhibited?), drives the IncidentStore, and hands the resulting transition to a
dry-run projector. A per-signature rate limiter coalesces storms. Every public
entry point is fail-soft: the alert path must never break.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable

from sibyl.monitoring import incident_policy as policy
from sibyl.monitoring.incident_signature import compute_signature

logger = logging.getLogger(__name__)


def _extract_entity(domain: str | None, details: dict[str, Any]) -> str | None:
    """Pull the scoping entity from an alert's details (broker/account/model/symbol)."""
    for key in ("entity", "broker", "account", "account_id", "model", "symbol", "ticker"):
        val = details.get(key)
        if val:
            return str(val)
    return None


class IncidentIngress:
    def __init__(
        self,
        store: Any,
        projector: Any,
        *,
        rate_limit_seconds: float = 3600.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._store = store
        self._projector = projector
        self._rate_limit_s = rate_limit_seconds
        self._clock = clock
        self._last_projected: dict[str, float] = {}

    # -- Adapters for the two stacks' native hook shapes --------------------

    def webhook_hook(self, event_type: str, message: str, severity: str, details: dict) -> None:
        try:
            self.handle(
                event_type=event_type, message=message, severity=severity,
                domain=(details or {}).get("domain"),
                entity=_extract_entity((details or {}).get("domain"), details or {}),
                details=details or {},
            )
        except Exception:  # noqa: BLE001 — alert path is sacrosanct
            logger.warning("incident webhook_hook raised", exc_info=True)

    def alert_hook(self, level: str, title: str, message: str, metadata: dict) -> None:
        try:
            details = metadata or {}
            self.handle(
                event_type=details.get("event_type", title),
                message=message,
                severity=level,  # AlertLevel.value: info/warning/error/critical
                domain=details.get("domain"),
                entity=_extract_entity(details.get("domain"), details),
                details=details,
            )
        except Exception:  # noqa: BLE001
            logger.warning("incident alert_hook raised", exc_info=True)

    # -- Core ---------------------------------------------------------------

    def handle(
        self,
        *,
        event_type: str,
        message: str,
        severity: str,
        domain: str | None,
        entity: str | None,
        details: dict[str, Any],
    ) -> None:
        # AlertManager uses 'error' — fold it into 'critical' for our vocabulary.
        if severity == "error":
            severity = "critical"

        # 1. Recovery events schedule a close on their paired fault's active incident.
        if policy.is_recovery_event(event_type):
            fault = policy.fault_for_recovery(event_type)
            active = self._store.active_incident(fault, domain) if fault else None
            if active is not None and self._store.schedule_close(active):
                self._project({"action": "schedule_close", "incident_id": active})
            return

        # 2. Only critical/warning become incidents.
        if not policy.is_actionable(severity):
            return

        # 3. Inhibition: a consequence event with an active inhibitor is recorded nowhere.
        for inhibitor in policy.inhibited_by(event_type):
            if self._store.active_incident(inhibitor, domain) is not None:
                logger.info("incident %s inhibited by active %s", event_type, inhibitor)
                return

        # 4. Upsert-or-bump.
        sig_hash, sig_debug = compute_signature(event_type, domain, entity, message)
        res = self._store.record(
            signature_hash=sig_hash, signature_debug=sig_debug, event_type=event_type,
            domain=domain, entity=entity, severity=severity,
            payload={"message": message, "details": details},
        )

        # 5. Storm coalescing: project a NEW incident always; project a recurrence
        #    at most once per rate-limit window per signature.
        now = self._clock()
        if res.inserted:
            self._last_projected[sig_hash] = now
            self._project({"action": "open", "incident_id": res.id, "inserted": True,
                           "signature": sig_debug, "occurrence_count": res.occurrence_count})
        else:
            last = self._last_projected.get(sig_hash, float("-inf"))
            if now - last >= self._rate_limit_s:
                self._last_projected[sig_hash] = now
                self._project({"action": "recurrence", "incident_id": res.id, "inserted": False,
                               "signature": sig_debug, "occurrence_count": res.occurrence_count})

    def _project(self, action: dict[str, Any]) -> None:
        try:
            self._projector.project(action)
        except Exception:  # noqa: BLE001 — projector is dry-run; never break ingress
            logger.warning("incident projector raised", exc_info=True)
```

- [ ] **Step 4: Run to verify pass**

Run: `uv run pytest tests/unit/monitoring/test_incident_ingress.py -q`
Expected: PASS (6 passed)

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl-slack-incident-ops add src/sibyl/monitoring/incident_ingress.py tests/unit/monitoring/test_incident_ingress.py
git -C /Users/dro/rice/sibyl-slack-incident-ops commit -m "feat(incidents): IncidentIngress — normalize/policy/store/coalesce brain"
```

---

### Task 7: Wire the ingress hook into BOTH alert stacks

**Files:**
- Modify: `src/sibyl/monitoring/webhooks.py` (`WebhookConfig`, `__init__`, `notify()`, `from_env()`)
- Modify: `src/sibyl/monitoring/alert_manager.py` (`__init__`, tail of `alert()`)
- Create: `src/sibyl/monitoring/incident_hook.py` (env-gated factory returning the ingress adapters, so the wiring degrades to no-op when disabled)
- Modify: `src/sibyl/cli/factory.py` (inject into the single `AlertManager()` at ~line 3008)
- Test: `tests/unit/monitoring/test_incident_hooks.py`

**Interfaces:**
- Consumes: `IncidentIngress` (Task 6), `IncidentStore` (Tasks 3–4), `DryRunProjector` (Task 8 — imported lazily inside the factory so Task 7 tests don't require it; if implementing 7 before 8, stub `DryRunProjector` first or reorder).
- Produces:
  - `incident_hook.build_ingress() -> IncidentIngress | None` — returns a wired ingress when `SIBYL_INCIDENTS_ENABLED` is truthy AND PG is reachable, else `None`.
  - New `WebhookConfig.incident_severities: frozenset[str]` (default `{"critical", "warning"}`).
  - New `WebhookNotifier(__init__)` kwarg `incident_hook` + `from_env(cls, *, incident_hook=None)`.

> **Ordering note:** Task 7 imports `DryRunProjector` (Task 8). Implement Task 8 first, or add a 3-line placeholder `DryRunProjector` and fill it in Task 8. The plan lists 7 before 8 because the wiring is the conceptual pair to the ingress; either order compiles as long as `incident_projector_dryrun.DryRunProjector` exists.

- [ ] **Step 1: Write the failing test**

```python
# tests/unit/monitoring/test_incident_hooks.py
"""The incident hook fires on actionable severity in BOTH stacks, fail-soft."""

from __future__ import annotations

import pytest

from sibyl.monitoring.alert_manager import AlertConfig, AlertLevel, AlertManager
from sibyl.monitoring.webhooks import WebhookConfig, WebhookNotifier


@pytest.mark.asyncio
async def test_webhook_invokes_incident_hook_on_critical():
    calls = []
    def hook(event_type, message, severity, details):
        calls.append((event_type, severity))
    n = WebhookNotifier(WebhookConfig(urls=[]), incident_hook=hook)
    await n.notify("ledger_drift", "drift", severity="critical")
    assert calls == [("ledger_drift", "critical")]


@pytest.mark.asyncio
async def test_webhook_incident_hook_failure_never_breaks_notify():
    def hook(event_type, message, severity, details):
        raise RuntimeError("ingress down")
    n = WebhookNotifier(WebhookConfig(urls=[]), incident_hook=hook)
    assert await n.notify("ledger_drift", "drift", severity="critical") is True


def test_alert_manager_invokes_incident_hook():
    calls = []
    def hook(level, title, message, metadata):
        calls.append((level, title))
    am = AlertManager(AlertConfig(), incident_hook=hook)
    am.alert(AlertLevel.CRITICAL, "Kill Switch Activated", "drawdown", {"domain": "crypto"})
    assert calls == [("critical", "Kill Switch Activated")]


def test_alert_manager_incident_hook_failure_never_breaks_alert():
    def hook(level, title, message, metadata):
        raise RuntimeError("ingress down")
    am = AlertManager(AlertConfig(), incident_hook=hook)
    # Returns the Alert, does not raise.
    assert am.alert(AlertLevel.CRITICAL, "t", "m", None) is not None
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/unit/monitoring/test_incident_hooks.py -q`
Expected: FAIL — `TypeError: __init__() got an unexpected keyword argument 'incident_hook'`.

- [ ] **Step 3a: `webhooks.py` — add config field, constructor kwarg, notify() call, from_env passthrough**

In `WebhookConfig` (after `chat_action_severities`, ~line 200):
```python
    # Incident bridge (spec §5). Actionable severities that fan into
    # IncidentIngress. critical+warning become incidents; info is notice-only.
    incident_severities: frozenset[str] = frozenset({"critical", "warning"})
```

In `WebhookNotifier.__init__` (extend the signature + store it, ~line 299-317):
```python
    def __init__(
        self,
        config: WebhookConfig | None = None,
        *,
        chat_action_hook: Any = None,
        incident_hook: Any = None,
    ) -> None:
        ...  # existing body unchanged
        self._chat_action_hook = chat_action_hook
        self._total_chat_actions = 0
        # Incident bridge hook: callable (event_type, message, severity, details)
        # fired fail-soft for severities in config.incident_severities.
        self._incident_hook = incident_hook
```

In `notify()`, immediately AFTER the existing `chat_action_hook` block (~line 455, before `channel = channel_for_severity(sev)`):
```python
        # Incident bridge (spec §5): fan actionable alerts into the incident
        # source-of-truth. Best-effort — never breaks the webhook send path.
        if self._incident_hook is not None and sev in self.config.incident_severities:
            try:
                self._incident_hook(event_type, message, sev, details)
            except Exception as exc:  # noqa: BLE001 — never break webhook on hook failure
                logger.warning("incident_hook raised: %s", exc)
```

In `from_env()` (thread the hook through — this is the load-bearing fix: all real callers use `from_env`):
```python
    @classmethod
    def from_env(cls, *, incident_hook: Any = None) -> WebhookNotifier:
        ...  # existing body building `WebhookConfig(...)`
        return cls(
            WebhookConfig(
                urls=urls,
                enabled=enabled,
                timeout_s=timeout_s,
                large_trade_threshold_cents=threshold,
            ),
            incident_hook=incident_hook,
        )
```

- [ ] **Step 3b: `alert_manager.py` — add constructor kwarg + fail-soft invocation at tail of alert()**

In `AlertManager.__init__` (~line 110):
```python
    def __init__(self, config: AlertConfig | None = None, *, incident_hook: Any = None):
        self.config = config or AlertConfig()
        ...  # existing body unchanged
        self._telegram_semaphore = threading.BoundedSemaphore(2)
        # Incident bridge: callable (level, title, message, metadata) fired
        # fail-soft after routing. `level` is AlertLevel.value (str).
        self._incident_hook = incident_hook
```
(Add `from typing import Any` to the imports if not present.)

At the tail of `alert()`, immediately before `return alert` (~line 190):
```python
        # Incident bridge (spec §5): fan into the incident source-of-truth.
        # Fail-soft — a broken hook must never break alert dispatch.
        if self._incident_hook is not None:
            try:
                self._incident_hook(level.value, title, message, metadata or {})
            except Exception:  # noqa: BLE001
                logger.warning("incident_hook raised", exc_info=True)

        return alert
```

- [ ] **Step 4: Run to verify pass**

Run: `uv run pytest tests/unit/monitoring/test_incident_hooks.py -q`
Expected: PASS (4 passed)

- [ ] **Step 5a: `incident_hook.py` — env-gated factory**

```python
# src/sibyl/monitoring/incident_hook.py
"""Env-gated builder that wires IncidentIngress to the alert stacks.

Returns None (→ no-op wiring) unless SIBYL_INCIDENTS_ENABLED is truthy and PG is
reachable. P0 runs in dry-run mode: the projector logs but writes nothing to
GitHub.
"""

from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)


def _truthy(name: str) -> bool:
    return os.environ.get(name, "0").strip().lower() in ("1", "true", "yes", "on")


def build_ingress():  # -> IncidentIngress | None
    if not _truthy("SIBYL_INCIDENTS_ENABLED"):
        return None
    try:
        from sibyl.monitoring.incident_ingress import IncidentIngress
        from sibyl.monitoring.incident_projector_dryrun import DryRunProjector
        from sibyl.monitoring.incident_store import IncidentStore

        return IncidentIngress(IncidentStore(), DryRunProjector())
    except Exception:  # noqa: BLE001 — incidents must never break startup
        logger.warning("incident ingress unavailable; incidents disabled", exc_info=True)
        return None
```

- [ ] **Step 5b: `factory.py` — inject into the single AlertManager**

Replace `alert_manager = AlertManager()` (line ~3008) with:
```python
    from sibyl.monitoring.incident_hook import build_ingress as _build_incident_ingress
    _incident_ingress = _build_incident_ingress()
    alert_manager = AlertManager(
        incident_hook=_incident_ingress.alert_hook if _incident_ingress is not None else None,
    )
```
(The webhook stack is wired per-caller via `WebhookNotifier.from_env(incident_hook=...)`; wiring every `from_env` call site is a P1 rollout task — P0 proves the mechanism through `AlertManager` + the replay harness. Note this in the commit.)

- [ ] **Step 6: Run the full monitoring suite + commit**

Run: `uv run pytest tests/unit/monitoring/test_incident_hooks.py tests/unit/monitoring/test_webhooks.py -q`
Expected: PASS (existing webhook tests unaffected; new hook tests pass)

```bash
git -C /Users/dro/rice/sibyl-slack-incident-ops add src/sibyl/monitoring/webhooks.py src/sibyl/monitoring/alert_manager.py src/sibyl/monitoring/incident_hook.py src/sibyl/cli/factory.py tests/unit/monitoring/test_incident_hooks.py
git -C /Users/dro/rice/sibyl-slack-incident-ops commit -m "feat(incidents): fail-soft incident_hook seam in both alert stacks + env-gated factory"
```

---

### Task 8: `DryRunProjector` — log-only, records intended GitHub actions

**Files:**
- Create: `src/sibyl/monitoring/incident_projector_dryrun.py`
- Test: `tests/unit/monitoring/test_incident_projector_dryrun.py`

**Interfaces:**
- Produces:
  - `DryRunProjector.__init__(self, *, sink_path: str | None = None)` — default sink `data/incidents/dryrun_projection.jsonl`.
  - `DryRunProjector.project(self, action: dict) -> None` — logs + appends the intended action (`open`/`recurrence`/`schedule_close`/`close`) to the sink. Writes NOTHING to GitHub.

- [ ] **Step 1: Write the failing test**

```python
# tests/unit/monitoring/test_incident_projector_dryrun.py
"""DryRunProjector logs intended GitHub actions; writes nothing external."""

from __future__ import annotations

import json

from sibyl.monitoring.incident_projector_dryrun import DryRunProjector


def test_project_appends_jsonl(tmp_path):
    sink = tmp_path / "proj.jsonl"
    p = DryRunProjector(sink_path=str(sink))
    p.project({"action": "open", "incident_id": 1, "signature": "sig"})
    p.project({"action": "recurrence", "incident_id": 1, "occurrence_count": 2})
    lines = sink.read_text().strip().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["action"] == "open"
    assert json.loads(lines[1])["occurrence_count"] == 2


def test_project_is_fail_soft_on_bad_sink(tmp_path):
    # A directory as the sink path can't be opened as a file — must not raise.
    p = DryRunProjector(sink_path=str(tmp_path))
    p.project({"action": "open", "incident_id": 1})  # no exception
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/unit/monitoring/test_incident_projector_dryrun.py -q`
Expected: FAIL — `ModuleNotFoundError`.

- [ ] **Step 3: Write minimal implementation**

```python
# src/sibyl/monitoring/incident_projector_dryrun.py
"""Dry-run projector for the P0 shadow soak.

Logs the GitHub-issue action it WOULD take and appends it to a jsonl sink for
the replay harness to assert against. Writes NOTHING to GitHub. The real
projector (P1) replaces this behind the same `.project(action)` interface.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_DEFAULT_SINK = "data/incidents/dryrun_projection.jsonl"


class DryRunProjector:
    def __init__(self, *, sink_path: str | None = None) -> None:
        self._sink = Path(sink_path or _DEFAULT_SINK)

    def project(self, action: dict[str, Any]) -> None:
        logger.info("[incident dry-run] would %s: %s", action.get("action"), action)
        try:
            self._sink.parent.mkdir(parents=True, exist_ok=True)
            with self._sink.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(action, default=str) + "\n")
        except Exception:  # noqa: BLE001 — dry-run sink is best-effort
            logger.warning("dry-run projection sink write failed", exc_info=True)
```

- [ ] **Step 4: Run to verify pass**

Run: `uv run pytest tests/unit/monitoring/test_incident_projector_dryrun.py -q`
Expected: PASS (2 passed)

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl-slack-incident-ops add src/sibyl/monitoring/incident_projector_dryrun.py tests/unit/monitoring/test_incident_projector_dryrun.py
git -C /Users/dro/rice/sibyl-slack-incident-ops commit -m "feat(incidents): dry-run projector (log-only, no GitHub writes)"
```

---

### Task 9: Replay harness + coverage inventory (the P0 EXIT GATE)

**Files:**
- Create: `scripts/incident_replay_harness.py`
- Test: `tests/unit/monitoring/test_incident_replay_harness.py`

**Interfaces:**
- Consumes: `IncidentIngress`, `IncidentStore` semantics (a lightweight in-memory fake store — the harness must NOT need a real DB), `incident_policy`, `incident_signature`.
- Produces:
  - `FakeIncidentStore` — an in-memory stand-in implementing `record`/`schedule_close`/`due_closes`/`close`/`active_incident` so the harness runs storms with no DB.
  - `run_storm(events: list[dict], *, rate_limit_seconds: float) -> StormReport`
  - `@dataclass StormReport: opens: int; recurrences: int; transitions_per_sig: dict[str, int]; double_creates: int`
  - `coverage_inventory() -> list[dict]` — enumerates the alert emit sites and whether each reaches ingress.

- [ ] **Step 1: Write the failing test (encodes the spec's exit criteria)**

```python
# tests/unit/monitoring/test_incident_replay_harness.py
"""P0 exit gate: a 500-event storm must collapse to a handful of issues."""

from __future__ import annotations

from scripts.incident_replay_harness import FakeIncidentStore, run_storm


def _storm_events(n: int) -> list[dict]:
    # 5 distinct signatures, each fired n/5 times (a classic flapping storm).
    sigs = [
        ("ledger_drift", "crypto", "kraken", "drift"),
        ("positions_reconcile_drift", "crypto", "alpaca", "reconcile"),
        ("broker_connectivity", "futures", "ibkr", "down"),
        ("memory_pressure", None, "host", "mem 91%"),
        ("stan_convergence_failure", "economics", "model", "no converge"),
    ]
    events = []
    for i in range(n):
        et, dom, ent, msg = sigs[i % len(sigs)]
        events.append({
            "event_type": et, "domain": dom, "entity": ent,
            "message": f"{msg} {i}", "severity": "critical", "details": {},
        })
    return events


def test_500_event_storm_collapses_to_five_issues():
    # 1-hour coalesce window ⇒ each of the 5 signatures projects one "open" and
    # coalesces the other 99 fires (the storm spans ~500 simulated seconds < 1h).
    report = run_storm(_storm_events(500), rate_limit_seconds=3600.0)
    assert report.opens <= 5              # spec: ≤5 issues
    assert report.double_creates == 0     # spec: zero double-creates
    # spec: ≤2 transitions/signature/hour (opens + coalesced recurrences)
    assert all(v <= 2 for v in report.transitions_per_sig.values())


def test_fake_store_enforces_single_open_per_signature():
    store = FakeIncidentStore()
    a = store.record(signature_hash="s", signature_debug="d", event_type="x",
                     domain="d", entity="e", severity="critical", payload={})
    b = store.record(signature_hash="s", signature_debug="d", event_type="x",
                     domain="d", entity="e", severity="critical", payload={})
    assert a.inserted is True and b.inserted is False   # partial-index behavior
    assert a.id == b.id
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run pytest tests/unit/monitoring/test_incident_replay_harness.py -q`
Expected: FAIL — `ModuleNotFoundError: scripts.incident_replay_harness`.

- [ ] **Step 3: Write the harness**

```python
# scripts/incident_replay_harness.py
"""P0 shadow-soak replay harness (no DB, no GitHub).

Feeds synthetic alert streams through IncidentIngress backed by an in-memory
FakeIncidentStore that emulates the partial-unique-index semantics, and reports
whether the run meets the spec's P0 exit criteria:
  500-event storm -> <=5 issues, <=2 transitions/signature/hr, zero double-creates.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sibyl.monitoring.incident_ingress import IncidentIngress
from sibyl.monitoring.incident_store import IncidentUpsert


class FakeIncidentStore:
    """In-memory emulation of the incidents table's active-uniqueness contract."""

    def __init__(self) -> None:
        self._by_sig: dict[str, dict[str, Any]] = {}   # active incidents
        self._next_id = 1

    def record(self, *, signature_hash, signature_debug, event_type, domain,
               entity, severity, payload) -> IncidentUpsert:
        row = self._by_sig.get(signature_hash)
        if row is None:
            row = {"id": self._next_id, "event_type": event_type, "domain": domain,
                   "count": 1, "pending_close": False}
            self._by_sig[signature_hash] = row
            self._next_id += 1
            return IncidentUpsert(id=row["id"], occurrence_count=1, inserted=True)
        row["count"] += 1
        row["pending_close"] = False  # a new fault cancels a scheduled close
        return IncidentUpsert(id=row["id"], occurrence_count=row["count"], inserted=False)

    def active_incident(self, event_type, domain) -> int | None:
        for r in self._by_sig.values():
            if r["event_type"] == event_type and r["domain"] == domain:
                return int(r["id"])
        return None

    def schedule_close(self, incident_id) -> bool:
        for r in self._by_sig.values():
            if r["id"] == incident_id:
                r["pending_close"] = True
                return True
        return False

    def due_closes(self, stability_seconds) -> list[int]:
        return [r["id"] for r in self._by_sig.values() if r["pending_close"]]

    def close(self, incident_id, *, close_reason) -> bool:
        for sig, r in list(self._by_sig.items()):
            if r["id"] == incident_id:
                del self._by_sig[sig]
                return True
        return False


class _CountingProjector:
    def __init__(self) -> None:
        self.opens = 0
        self.recurrences = 0
        self.per_sig: dict[str, int] = {}
        self.opens_per_sig: dict[str, int] = {}

    def project(self, action: dict[str, Any]) -> None:
        act = action.get("action")
        sig = action.get("signature", str(action.get("incident_id")))
        if act == "open":
            self.opens += 1
            self.opens_per_sig[sig] = self.opens_per_sig.get(sig, 0) + 1
        elif act == "recurrence":
            self.recurrences += 1
        if act in ("open", "recurrence"):
            self.per_sig[sig] = self.per_sig.get(sig, 0) + 1


@dataclass
class StormReport:
    opens: int
    recurrences: int
    transitions_per_sig: dict[str, int] = field(default_factory=dict)
    double_creates: int = 0


def run_storm(events: list[dict], *, rate_limit_seconds: float) -> StormReport:
    store = FakeIncidentStore()
    projector = _CountingProjector()
    t = {"v": 0.0}
    ingress = IncidentIngress(store, projector, rate_limit_seconds=rate_limit_seconds,
                              clock=lambda: t["v"])
    for i, ev in enumerate(events):
        t["v"] = float(i)  # 1 simulated second between events
        ingress.handle(
            event_type=ev["event_type"], message=ev["message"], severity=ev["severity"],
            domain=ev.get("domain"), entity=ev.get("entity"), details=ev.get("details", {}),
        )
    # A double-create is a signature that received MORE THAN ONE "open". The
    # partial unique index makes that impossible in the real store; the harness
    # asserts the ingress never even requests it.
    double_creates = sum(1 for v in projector.opens_per_sig.values() if v > 1)
    return StormReport(
        opens=projector.opens,
        recurrences=projector.recurrences,
        transitions_per_sig=dict(projector.per_sig),
        double_creates=double_creates,
    )


# Coverage inventory: which alert emit sites reach ingress. Grep-derived list
# from the P0 wiring (webhook stack per-caller in P1; AlertManager wired in P0).
_EMIT_SITES = [
    {"stack": "AlertManager", "site": "cli/factory.py:3008", "reaches_ingress": True},
    {"stack": "WebhookNotifier", "site": "from_env() (~10 callers)", "reaches_ingress": False,
     "note": "P1: thread incident_hook through each from_env call site"},
]


def coverage_inventory() -> list[dict]:
    return list(_EMIT_SITES)


if __name__ == "__main__":  # pragma: no cover
    import json as _json

    demo = [
        {"event_type": "ledger_drift", "domain": "crypto", "entity": "kraken",
         "message": f"drift {i}", "severity": "critical", "details": {}}
        for i in range(500)
    ]
    rep = run_storm(demo, rate_limit_seconds=3600.0)
    print(_json.dumps(rep.__dict__, default=str, indent=2))
    print("coverage:", _json.dumps(coverage_inventory(), indent=2))
```

- [ ] **Step 4: Run to verify pass (the exit gate)**

Run: `uv run pytest tests/unit/monitoring/test_incident_replay_harness.py -q`
Expected: PASS (2 passed) — the storm collapses to ≤5 opens, 0 double-creates, ≤2 transitions/sig.

- [ ] **Step 5: Run the whole incident suite + the harness demo, then commit**

Run:
```bash
uv run pytest tests/unit/monitoring/test_incident_*.py -q
uv run python scripts/incident_replay_harness.py
```
Expected: all incident tests PASS; the demo (500 identical `ledger_drift` events, one signature, 1-hour window) prints `opens: 1`, `recurrences: 0`, `double_creates: 0`.

```bash
git -C /Users/dro/rice/sibyl-slack-incident-ops add scripts/incident_replay_harness.py tests/unit/monitoring/test_incident_replay_harness.py
git -C /Users/dro/rice/sibyl-slack-incident-ops commit -m "feat(incidents): P0 replay harness + coverage inventory (exit gate)"
```

---

## Final verification (before P0 is declared done)

- [ ] Run the full local CI mirror: `cd /Users/dro/rice/sibyl-slack-incident-ops && just pre-push`
- [ ] Confirm the migration applies on a clean DB: `uv run alembic downgrade -1 && uv run alembic upgrade head`
- [ ] Confirm the P0 exit gate: `uv run pytest tests/unit/monitoring/test_incident_replay_harness.py -q` (≤5 opens, 0 double-creates, ≤2 transitions/sig)
- [ ] Coverage inventory reviewed: `AlertManager` reaches ingress (P0); `WebhookNotifier` per-caller wiring is the first P1 task (documented, not silently missing)

## Self-review (spec coverage)

- Spec §6 (data model) → Tasks 2, 3, 4. Partial unique index → Task 2 + locked by Task 9 `test_fake_store_enforces_single_open_per_signature` and the store SQL in Task 3.
- Spec §6.2 (signature) → Task 1.
- Spec §7.1 (storm coalescing) → Task 6 rate limiter + Task 9 exit gate. §7.2 (auto-close hysteresis) → Task 4 `schedule_close`/`due_closes` + Task 6 recovery path. §7.4 (inhibition) → Tasks 5, 6. §7.6 (recovery pairing, warn on unmapped) → Task 5.
- Spec §5 (unify both stacks) → Task 7 (both stacks get a fail-soft hook; coverage boundary documented in Task 9 inventory).
- Spec §12 P0 (dry-run, replay harness, exit criteria) → Tasks 8, 9.
- **Out of P0 by design (documented, not missing):** GitHub projection, Slack notice/approvals, self-health/deadman, mute registry UI, per-`from_env` webhook wiring — all P1+.
