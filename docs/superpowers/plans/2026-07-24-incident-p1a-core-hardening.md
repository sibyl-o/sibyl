# Incident Core Hardening (P1a) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax.

**Goal:** Close P0's dedup-only boundary — make inhibition/recovery fire on the live path via the real `event_type` source, canonicalize the overlapping AlertManager events so both stacks collapse into one incident, move coalescing into durable PG state, bound the PG connect before flag-on, and prove the upsert against real Postgres. Still writes NOTHING external.

**Architecture:** `WebhookNotifier.from_env()` auto-attaches a process-singleton `IncidentIngress` (built flag-gated + a bounded PG probe), so all ~34 webhook callers feed the incident core with real `event_type`s. The 3 overlapping AlertManager convenience methods stamp an explicit `event_type` so cross-stack duplicates collapse. Coalescing becomes an atomic `claim_projection_slot` UPDATE on a new `last_projected_at` column (replaces the in-memory map + clock). Real-Postgres integration tests prove concurrent upsert + end-to-end inhibition.

**Tech Stack:** Python 3.12, psycopg2 (`sibyl.db.get_db()`), Alembic (raw-SQL), pytest (mocked unit + `@pytest.mark.integration` real-DB).

**Spec:** `docs/superpowers/specs/2026-07-24-incident-p1a-core-hardening-design.md`.

## Global Constraints

- **Still no external writes.** Projector stays `DryRunProjector`. No `gh`, no GitHub.
- **Flag-gated off preserved.** `SIBYL_INCIDENTS_ENABLED` unset ⇒ `get_ingress()` returns `None` ⇒ inert. The new bounded PG probe must ALSO return `None` (no-op wiring) when PG is unreachable.
- **Migrations raw SQL**, `revision="057"`, `down_revision="056"`. `ADD COLUMN IF NOT EXISTS` / `DROP COLUMN IF EXISTS`. `SET lock_timeout` first.
- **DB idiom:** `get_db()` singleton; `self._db.transaction()` for writes (commits), `%s` params tuple. `_ACTIVE_STATES` is an f-string SQL fragment — reuse it.
- **Unit tests mock the DB** (`fake_db` MagicMock, `patch("sibyl.monitoring.<mod>.get_db")`, assert `cur.execute.call_args`). **Integration tests** (`@pytest.mark.integration`, real dev DB) use a per-file `db` fixture (`SibylDatabase.from_env()` + skip-if-unavailable) and clean up rows in a `finally` DELETE keyed on a synthetic `signature_hash`. Run: `uv run pytest tests/integration/monitoring/test_incident_store_pg.py -m integration -o "addopts=" -q`.
- **Before committing each task:** `uv run ruff check <files>` AND `uv run ruff format --check <files>` AND `uv run mypy <changed src files>` (P0's per-task work initially missed format + mypy — do not repeat). Commit with `git -C /Users/dro/rice/sibyl-slack-incident-p1a commit -F <msgfile>` (the `cd && git commit` form is hook-blocked). NO AI-attribution trailer.
- Work in the worktree: `/Users/dro/rice/sibyl-slack-incident-p1a` (branch `claude/slack-incident-p1a-2026-07-24`, off P0). The dev DB `sibyl-db-1` is up; migration `056` is applied.

## File Structure

| File | Change |
|---|---|
| `migrations/versions/057_incidents_last_projected.py` | CREATE — add `last_projected_at` column |
| `src/sibyl/monitoring/incident_store.py` | MODIFY — `record()` sets `last_projected_at` on INSERT; add `claim_projection_slot()` |
| `src/sibyl/monitoring/incident_ingress.py` | MODIFY — coalesce via `claim_projection_slot`, drop `_last_projected` map + `clock` |
| `src/sibyl/monitoring/incident_hook.py` | MODIFY — `get_ingress()` singleton + bounded PG probe + `reset_ingress()` |
| `src/sibyl/monitoring/webhooks.py` | MODIFY — `from_env()` auto-attaches the singleton |
| `src/sibyl/cli/factory.py` | MODIFY — AlertManager uses `get_ingress().alert_hook` |
| `src/sibyl/monitoring/alert_manager.py` | MODIFY — 3 convenience methods stamp `event_type` |
| `scripts/incident_replay_harness.py` | MODIFY — `FakeIncidentStore.claim_projection_slot` (keeps the exit gate green) |
| `tests/integration/monitoring/test_incident_store_pg.py` | CREATE — real-PG concurrent upsert + inhibition |
| (test files for each above) | MODIFY/CREATE |

---

### Task 1: Migration 057 — `last_projected_at` column

**Files:** Create `migrations/versions/057_incidents_last_projected.py`; Test `tests/unit/monitoring/test_incident_p1a_migration_chain.py`.

- [ ] **Step 1: Failing chain test**
```python
# tests/unit/monitoring/test_incident_p1a_migration_chain.py
from __future__ import annotations
import importlib.util
from pathlib import Path

def _load(p: Path):
    spec = importlib.util.spec_from_file_location(p.stem, p)
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); return m

def test_057_chains_off_056():
    m = _load(Path("migrations/versions/057_incidents_last_projected.py"))
    assert m.revision == "057"
    assert m.down_revision == "056"
    assert callable(m.upgrade) and callable(m.downgrade)
```
- [ ] **Step 2: Run RED** — `uv run pytest tests/unit/monitoring/test_incident_p1a_migration_chain.py -q` → FileNotFound.
- [ ] **Step 3: Write migration**
```python
# migrations/versions/057_incidents_last_projected.py
"""incidents.last_projected_at — durable coalesce state (spec P1a §5.3)."""
from __future__ import annotations
from alembic import op

revision: str = "057"
down_revision: str | None = "056"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

def upgrade() -> None:
    op.execute("SET lock_timeout = '10s'")
    op.execute("ALTER TABLE incidents ADD COLUMN IF NOT EXISTS last_projected_at TIMESTAMPTZ")

def downgrade() -> None:
    op.execute("ALTER TABLE incidents DROP COLUMN IF EXISTS last_projected_at")
```
- [ ] **Step 4: Run GREEN** — chain test passes (2 assertions).
- [ ] **Step 5: Round-trip on live DB** — `uv run alembic upgrade head && uv run alembic downgrade -1 && uv run alembic upgrade head` (each exit 0; run from repo root per the db_cli gotcha — if it errors on script_location, `cd migrations` and retry). Verify: `uv run python -c "from sibyl.db import get_db; print(get_db().fetch_one(\"SELECT 1 FROM information_schema.columns WHERE table_name='incidents' AND column_name='last_projected_at'\"))"` prints `(1,)`.
- [ ] **Step 6: Commit** — `feat(incidents): migration 057 — last_projected_at for durable coalesce`.

---

### Task 2: `IncidentStore` — `last_projected_at` on INSERT + `claim_projection_slot`

**Files:** Modify `incident_store.py` + `tests/unit/monitoring/test_incident_store.py`.

**Interfaces produced:** `IncidentStore.claim_projection_slot(self, incident_id: int, window_seconds: float) -> bool` — atomically claims the projection slot; True ⇒ project now.

- [ ] **Step 1: Failing tests (append to test_incident_store.py)**
```python
def test_record_stamps_last_projected_at_on_insert(fake_db):
    db, cur = fake_db
    cur.fetchone.return_value = (1, 1, True, "open", "critical")
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        IncidentStore().record(
            signature_hash="s", signature_debug="d", event_type="ledger_drift",
            domain="crypto", entity="k", severity="critical", payload={},
        )
    sql, _ = cur.execute.call_args[0]
    assert "last_projected_at" in sql
    # set on INSERT VALUES (now()), NOT reset on the DO UPDATE bump branch
    assert sql.count("last_projected_at") == 1

def test_claim_projection_slot_true_when_row_returned(fake_db):
    db, cur = fake_db
    cur.fetchone.return_value = (7,)
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        assert IncidentStore().claim_projection_slot(7, 3600.0) is True
    sql, args = cur.execute.call_args[0]
    assert "UPDATE incidents SET last_projected_at = now()" in sql
    assert "last_projected_at IS NULL" in sql and "interval '1 second'" in sql
    assert args == (7, 3600.0)

def test_claim_projection_slot_false_when_coalesced(fake_db):
    db, cur = fake_db
    cur.fetchone.return_value = None
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        assert IncidentStore().claim_projection_slot(7, 3600.0) is False
```
- [ ] **Step 2: Run RED** — `test_incident_store.py` fails (`last_projected_at` not in SQL / no `claim_projection_slot`).
- [ ] **Step 3a: Modify `record()` INSERT** — in `incident_store.py`, change the INSERT column list + VALUES to add `last_projected_at` set to `now()` on insert (do NOT add it to the `DO UPDATE SET` — a recurrence bump must not reset the coalesce window):
```python
                "INSERT INTO incidents "
                "(signature_hash, signature_debug, event_type, domain, entity, "
                " severity, state, occurrence_count, last_projected_at, payload) "
                "VALUES (%s, %s, %s, %s, %s, %s, 'open', 1, now(), %s::jsonb) "
```
(the `ON CONFLICT … DO UPDATE SET …` block and the params tuple are unchanged — `now()` is a bare literal like `'open'`/`1`.)
- [ ] **Step 3b: Add `claim_projection_slot`** (after `record`):
```python
    def claim_projection_slot(self, incident_id: int, window_seconds: float) -> bool:
        """Atomically claim the projection slot for a recurrence (durable coalesce).

        Returns True if this caller won the slot (project now), False if a prior
        projection is still within ``window_seconds`` (coalesce). Race-safe across
        processes: two concurrent claims can never both return True.
        """
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE incidents SET last_projected_at = now() "
                "WHERE id = %s AND (last_projected_at IS NULL "
                "OR last_projected_at < now() - (%s * interval '1 second')) "
                "RETURNING id",
                (incident_id, window_seconds),
            )
            return cur.fetchone() is not None
```
- [ ] **Step 4: GREEN** — `uv run pytest tests/unit/monitoring/test_incident_store.py -q` all pass; `ruff check/format` + `mypy src/sibyl/monitoring/incident_store.py` clean.
- [ ] **Step 5: Commit** — `feat(incidents): durable coalesce — last_projected_at on insert + claim_projection_slot`.

---

### Task 3: Ingress coalesce via `claim_projection_slot` (drop in-memory map + clock) + harness

**Files:** Modify `incident_ingress.py`, `tests/unit/monitoring/test_incident_ingress.py`, `scripts/incident_replay_harness.py`, `tests/unit/monitoring/test_incident_replay_harness.py`.

**Rationale:** replace the amnesic `_last_projected` in-memory map with the durable `claim_projection_slot`. Ingress no longer needs `clock` — Postgres `now()` is the clock. The harness's `FakeIncidentStore` gains a `claim_projection_slot` (with an injected clock) so the exit gate still simulates the window.

- [ ] **Step 1: Update ingress tests** — the coalesce test now drives `store.claim_projection_slot`:
```python
def test_new_incident_projects_open(monkeypatch):
    store, projector = MagicMock(), MagicMock()
    store.record.return_value = IncidentUpsert(id=1, occurrence_count=1, inserted=True)
    store.active_incident.return_value = None
    IncidentIngress(store, projector).handle(
        event_type="ledger_drift", message="d", severity="critical",
        domain="crypto", entity="k", details={})
    assert projector.project.call_args[0][0]["action"] == "open"
    store.claim_projection_slot.assert_not_called()  # inserts always project

def test_recurrence_projects_only_when_slot_claimed():
    store, projector = MagicMock(), MagicMock()
    store.record.return_value = IncidentUpsert(id=1, occurrence_count=2, inserted=False)
    store.active_incident.return_value = None
    store.claim_projection_slot.return_value = False  # coalesced
    IncidentIngress(store, projector).handle(
        event_type="ledger_drift", message="d", severity="critical",
        domain="crypto", entity="k", details={})
    projector.project.assert_not_called()
    store.claim_projection_slot.return_value = True   # slot won
    IncidentIngress(store, projector).handle(
        event_type="ledger_drift", message="d", severity="critical",
        domain="crypto", entity="k", details={})
    assert projector.project.call_args[0][0]["action"] == "recurrence"
```
(Keep the existing info-ignored, recovery-schedules-close, inhibition, fail-soft tests; delete the old clock-based `test_recurrence_within_window_is_coalesced_not_reprojected` and its `_Clock`.)
- [ ] **Step 2: Run RED.**
- [ ] **Step 3: Modify `IncidentIngress`** — drop `clock` + `_last_projected`; keep `rate_limit_seconds` (default 3600.0, the coalesce window passed to the store). In `handle`, replace the coalesce block:
```python
        now_res = self._store.record(...)  # unchanged call
        res = now_res
        if res.inserted:
            self._project({"action": "open", "incident_id": res.id, "inserted": True,
                           "signature": sig_debug, "occurrence_count": res.occurrence_count})
        elif self._store.claim_projection_slot(res.id, self._rate_limit_s):
            self._project({"action": "recurrence", "incident_id": res.id, "inserted": False,
                           "signature": sig_debug, "occurrence_count": res.occurrence_count})
```
Update `__init__` to `def __init__(self, store, projector, *, rate_limit_seconds: float = 3600.0)` (remove `clock`); delete `import time` if now unused and the `_last_projected` dict.
- [ ] **Step 4: Update the harness** — `FakeIncidentStore` gains a clock + `claim_projection_slot`; `record` stamps a per-incident `last_projected`:
```python
class FakeIncidentStore:
    def __init__(self, clock=None) -> None:
        self._by_sig = {}; self._next_id = 1
        self._clock = clock or (lambda: 0.0)
        self._last_projected = {}  # incident_id -> float
    def record(self, *, signature_hash, ...):
        ...  # unchanged insert/bump; on INSERT: self._last_projected[row["id"]] = self._clock()
    def claim_projection_slot(self, incident_id, window_seconds):
        last = self._last_projected.get(incident_id, float("-inf"))
        if self._clock() - last >= window_seconds:
            self._last_projected[incident_id] = self._clock(); return True
        return False
```
`run_storm` passes the clock to `FakeIncidentStore(clock=lambda: t["v"])` (not to the ingress), advancing `t["v"]` per event. The exit-gate assertions are unchanged.
- [ ] **Step 5: GREEN** — `uv run pytest tests/unit/monitoring/test_incident_ingress.py tests/unit/monitoring/test_incident_replay_harness.py -q` pass; the 500-storm gate still `opens<=5`; ruff+mypy clean.
- [ ] **Step 6: Commit** — `feat(incidents): durable coalesce in ingress + harness (drop in-memory map/clock)`.

---

### Task 4: `incident_hook.get_ingress()` singleton + bounded PG probe + `from_env` auto-attach + factory

**Files:** Modify `incident_hook.py`, `webhooks.py`, `cli/factory.py`, `tests/unit/monitoring/test_incident_hooks.py`.

**Interfaces:** `get_ingress() -> IncidentIngress | None` (cached singleton); `reset_ingress()` (test hook).

- [ ] **Step 1: Failing tests (append to test_incident_hooks.py)**
```python
def test_get_ingress_none_when_flag_off(monkeypatch):
    monkeypatch.delenv("SIBYL_INCIDENTS_ENABLED", raising=False)
    from sibyl.monitoring import incident_hook as ih
    ih.reset_ingress()
    assert ih.get_ingress() is None

def test_get_ingress_none_when_pg_unreachable(monkeypatch):
    monkeypatch.setenv("SIBYL_INCIDENTS_ENABLED", "1")
    from sibyl.monitoring import incident_hook as ih
    ih.reset_ingress()
    # Force the bounded probe to fail.
    monkeypatch.setattr(ih, "_pg_reachable", lambda: False)
    assert ih.get_ingress() is None

def test_get_ingress_singleton_cached(monkeypatch):
    monkeypatch.setenv("SIBYL_INCIDENTS_ENABLED", "1")
    from sibyl.monitoring import incident_hook as ih
    ih.reset_ingress()
    monkeypatch.setattr(ih, "_pg_reachable", lambda: True)
    a = ih.get_ingress(); b = ih.get_ingress()
    assert a is not None and a is b  # built once, cached

@pytest.mark.asyncio
async def test_from_env_auto_attaches_ingress(monkeypatch):
    from sibyl.monitoring import incident_hook as ih
    from sibyl.monitoring.webhooks import WebhookNotifier
    sentinel = object()
    monkeypatch.setattr(ih, "get_ingress", lambda: type("I", (), {"webhook_hook": sentinel})())
    n = WebhookNotifier.from_env()
    assert n._incident_hook is sentinel
```
- [ ] **Step 2: Run RED.**
- [ ] **Step 3a: Rewrite `incident_hook.py`** — add the bounded probe + singleton (keep `build_ingress` as the un-cached builder for reuse):
```python
_INGRESS = None
_BUILT = False

def _pg_reachable(timeout_s: int = 3) -> bool:
    try:
        import psycopg2
        from sibyl.db import SibylDatabaseConfig
        cfg = SibylDatabaseConfig.from_env()
        conn = psycopg2.connect(
            host=cfg.host, port=cfg.port, dbname=cfg.dbname, user=cfg.user,
            password=cfg.password, connect_timeout=timeout_s,
        )
        conn.close()
        return True
    except Exception:  # noqa: BLE001
        logger.warning("incident: PG unreachable, disabling incident wiring", exc_info=True)
        return False

def build_ingress():
    if not _truthy("SIBYL_INCIDENTS_ENABLED"):
        return None
    if not _pg_reachable():
        return None
    try:
        from sibyl.monitoring.incident_ingress import IncidentIngress
        from sibyl.monitoring.incident_projector_dryrun import DryRunProjector
        from sibyl.monitoring.incident_store import IncidentStore
        return IncidentIngress(IncidentStore(), DryRunProjector())
    except Exception:  # noqa: BLE001
        logger.warning("incident ingress unavailable; incidents disabled", exc_info=True)
        return None

def get_ingress():
    """Process-singleton ingress (built once, flag-gated + PG-probed)."""
    global _INGRESS, _BUILT  # noqa: PLW0603
    if not _BUILT:
        _INGRESS = build_ingress()
        _BUILT = True
    return _INGRESS

def reset_ingress() -> None:
    """Test-only: drop the cached singleton."""
    global _INGRESS, _BUILT  # noqa: PLW0603
    _INGRESS = None; _BUILT = False
```
(Confirm `SibylDatabaseConfig` exposes `host/port/dbname/user/password` — from `sibyl.db`; if `password` isn't an attr, read it via the config's env accessor, matching `chat_ops/notify_listener._default_dsn`.)
- [ ] **Step 3b: `from_env()` auto-attach** — in `webhooks.py`, change the default so a caller that passes no hook gets the singleton:
```python
    @classmethod
    def from_env(cls, *, incident_hook: Any = None) -> WebhookNotifier:
        ...  # existing body building WebhookConfig(...)
        if incident_hook is None:
            from sibyl.monitoring.incident_hook import get_ingress
            ingress = get_ingress()
            if ingress is not None:
                incident_hook = ingress.webhook_hook
        return cls(WebhookConfig(...), incident_hook=incident_hook)
```
- [ ] **Step 3c: factory → singleton** — in `cli/factory.py`, replace the P0 `build_ingress()` wiring with the singleton so both stacks share one instance:
```python
    from sibyl.monitoring.incident_hook import get_ingress as _get_incident_ingress
    _incident_ingress = _get_incident_ingress()
    alert_manager = AlertManager(
        incident_hook=_incident_ingress.alert_hook if _incident_ingress is not None else None,
    )
```
- [ ] **Step 4: GREEN** — `uv run pytest tests/unit/monitoring/test_incident_hooks.py tests/unit/monitoring/test_webhooks.py -q` pass (existing webhook tests unaffected — from_env with no ingress still returns a notifier with `_incident_hook=None`); ruff+mypy clean on all 3 src files.
- [ ] **Step 5: Commit** — `feat(incidents): singleton ingress + bounded PG probe + from_env auto-attach`.

---

### Task 5: AlertManager cross-stack canonicalization

**Files:** Modify `alert_manager.py` + `tests/unit/monitoring/test_alert_manager.py` (or `test_incident_hooks.py` if no alert_manager unit test file — check first).

- [ ] **Step 1: Failing tests** — stamp `event_type` in the 3 overlapping convenience methods so both stacks converge:
```python
def test_alert_kill_switch_stamps_event_type():
    calls = []
    am = AlertManager(AlertConfig(), incident_hook=lambda lvl, t, m, meta: calls.append(meta))
    am.alert_kill_switch("drawdown", 92000)
    assert calls[0]["event_type"] == "kill_switch"

def test_alert_drawdown_warning_stamps_event_type():
    calls = []
    am = AlertManager(AlertConfig(), incident_hook=lambda lvl, t, m, meta: calls.append(meta))
    am.alert_drawdown_warning(0.08, 92000)
    assert calls[0]["event_type"] == "drawdown"

def test_alert_risk_breach_stamps_event_type():
    calls = []
    am = AlertManager(AlertConfig(), incident_hook=lambda lvl, t, m, meta: calls.append(meta))
    am.alert_risk_breach("cvar", "limit hit", "KXBTC")
    assert calls[0]["event_type"] == "risk_breach"
```
- [ ] **Step 2: Run RED.**
- [ ] **Step 3: Add `event_type` to the 3 metadata dicts** — e.g. `alert_kill_switch`: `{"event_type": "kill_switch", "reason": reason, "equity_cents": equity_cents}`; `alert_drawdown_warning`: `{"event_type": "drawdown", ...}`; `alert_risk_breach`: `{"event_type": "risk_breach", ...}`. Do NOT change `alert_fill` (INFO, ignored).
- [ ] **Step 4: GREEN** — tests pass; existing alert_manager tests unaffected; ruff+mypy clean.
- [ ] **Step 5: Commit** — `feat(incidents): canonicalize overlapping AlertManager events with explicit event_type`.

---

### Task 6: Real-Postgres integration tests

**Files:** Create `tests/integration/monitoring/test_incident_store_pg.py` (+ `tests/integration/monitoring/__init__.py` if the package marker is needed — check whether sibling integration dirs have one).

- [ ] **Step 1: Write the integration tests** (run against real dev DB; migration 057 applied). Use a per-file `db` fixture and `finally` cleanup keyed on a synthetic signature prefix.
```python
"""Real-PG integration tests for IncidentStore (spec P1a §5.5).

Run: uv run pytest tests/integration/monitoring/test_incident_store_pg.py -m integration -o "addopts=" -q
(dev DB up + alembic at 057.)
"""
from __future__ import annotations
import threading
import pytest

pytestmark = [pytest.mark.integration]
_SIG = "p1a_integ_"  # synthetic prefix for cleanup

@pytest.fixture
def db():
    try:
        from sibyl.db import SibylDatabase
    except ImportError as e:  # pragma: no cover
        pytest.skip(f"sibyl.db import failed: {e}")
    try:
        inst = SibylDatabase.from_env()
        inst.fetch_one("SELECT 1")
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"devdb unavailable: {e}")
    if inst.fetch_one("SELECT to_regclass('public.incidents')") == (None,):
        pytest.skip("incidents table missing — run `sibyl db migrate` to 057")
    if inst.fetch_one(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name='incidents' AND column_name='last_projected_at'"
    ) is None:
        pytest.skip("incidents.last_projected_at missing — migrate to 057")
    yield inst
    inst.execute("DELETE FROM incidents WHERE signature_hash LIKE %s", (_SIG + "%",))

def _store():
    from sibyl.monitoring.incident_store import IncidentStore
    return IncidentStore()

def test_concurrent_record_yields_one_row_and_bumps(db):
    sig = _SIG + "concurrent"
    db.execute("DELETE FROM incidents WHERE signature_hash = %s", (sig,))
    store = _store()
    N = 12
    results = []
    barrier = threading.Barrier(N)
    def worker():
        barrier.wait()
        results.append(store.record(
            signature_hash=sig, signature_debug="d", event_type="ledger_drift",
            domain="crypto", entity="k", severity="critical", payload={}))
    threads = [threading.Thread(target=worker) for _ in range(N)]
    for t in threads: t.start()
    for t in threads: t.join()
    # Exactly one active row; exactly one insert; occurrence_count == N.
    row = db.fetch_one(
        "SELECT count(*), max(occurrence_count) FROM incidents "
        "WHERE signature_hash = %s AND state IN ('open','investigating','draft_pending_review')",
        (sig,))
    assert row[0] == 1 and row[1] == N
    assert sum(1 for r in results if r.inserted) == 1
    assert len({r.id for r in results}) == 1

def test_claim_projection_slot_is_atomic(db):
    sig = _SIG + "claim"
    db.execute("DELETE FROM incidents WHERE signature_hash = %s", (sig,))
    store = _store()
    r = store.record(signature_hash=sig, signature_debug="d", event_type="ledger_drift",
                     domain="crypto", entity="k", severity="critical", payload={})
    # Two concurrent claims within the window: exactly one wins.
    wins = []
    barrier = threading.Barrier(2)
    def claim():
        barrier.wait()
        wins.append(store.claim_projection_slot(r.id, 3600.0))
    ts = [threading.Thread(target=claim) for _ in range(2)]
    for t in ts: t.start()
    for t in ts: t.join()
    assert sum(1 for w in wins if w) == 1  # record() already stamped last_projected_at, so both may be False — see note
```
> **Note for the implementer:** `record()` stamps `last_projected_at=now()` on insert, so immediately after insert BOTH claims may coalesce (return False) — that is correct behavior (the open projection already happened). Adjust this test to first age the row: `db.execute("UPDATE incidents SET last_projected_at = now() - interval '2 hours' WHERE id=%s", (r.id,))` before the concurrent claims, THEN assert exactly one wins. Fix the test to match the real semantics.

- [ ] **Step 2: Recovery→close→reopen + end-to-end inhibition tests** (append):
```python
def test_recovery_close_reopen_by_close_reason(db):
    sig = _SIG + "reopen"
    db.execute("DELETE FROM incidents WHERE signature_hash = %s", (sig,))
    store = _store()
    r1 = store.record(signature_hash=sig, signature_debug="d", event_type="paper_daemon_down",
                      domain="crypto", entity="k", severity="critical", payload={})
    assert store.schedule_close(r1.id) is True
    assert store.close(r1.id, close_reason="auto_resolved") is True
    # Same signature after auto-close: a fresh active row (partial index no longer covers closed).
    r2 = store.record(signature_hash=sig, signature_debug="d", event_type="paper_daemon_down",
                      domain="crypto", entity="k", severity="critical", payload={})
    assert r2.inserted is True and r2.id != r1.id

def test_end_to_end_inhibition_real_pg(db):
    from sibyl.monitoring.incident_ingress import IncidentIngress
    from sibyl.monitoring.incident_projector_dryrun import DryRunProjector
    from sibyl.monitoring.incident_store import IncidentStore
    ks = _SIG + "ks"; rb = _SIG + "rb"
    db.execute("DELETE FROM incidents WHERE signature_hash LIKE %s", (_SIG + "%",))
    ing = IncidentIngress(IncidentStore(), DryRunProjector())
    # kill_switch opens an incident; risk_breach in the same domain is inhibited (no row).
    ing.webhook_hook("kill_switch", "ks-" + _SIG, "critical", {"domain": "crypto"})
    ing.webhook_hook("risk_breach", "rb-" + _SIG, "critical", {"domain": "crypto"})
    rb_rows = db.fetch_one(
        "SELECT count(*) FROM incidents WHERE event_type='risk_breach' AND domain='crypto' "
        "AND signature_debug LIKE %s", ("%rb-" + _SIG + "%",))
    assert rb_rows[0] == 0  # inhibited by the active kill_switch
```
> **Implementer note:** the inhibition test's signatures use the message text; ensure cleanup covers both (the `_SIG` prefix appears in the messages so `signature_debug LIKE _SIG%` + the fixture's `signature_hash LIKE` may not both catch them — clean up by `event_type IN ('kill_switch','risk_breach') AND domain='crypto' AND created_at > now()-interval '5 min'` in the fixture, or make the messages carry `_SIG` into a field the signature includes. Verify cleanup leaves no rows.)

- [ ] **Step 3: Run** — `uv run pytest tests/integration/monitoring/test_incident_store_pg.py -m integration -o "addopts=" -q`. All pass (or skip cleanly if DB down). Verify NO leftover rows: `uv run python -c "from sibyl.db import get_db; print(get_db().fetch_one(\"SELECT count(*) FROM incidents WHERE signature_hash LIKE 'p1a_integ_%'\"))"` prints `(0,)`.
- [ ] **Step 4: Commit** — `test(incidents): real-PG integration — concurrent upsert, claim atomicity, reopen, inhibition`.

---

### Task 7: Coverage-inventory + docs update

**Files:** Modify `scripts/incident_replay_harness.py` (`_EMIT_SITES` note) + the P1a spec's coverage note.

- [ ] **Step 1** — Update the `_EMIT_SITES` AlertManager note: it is no longer "dedup-only" — the overlapping convenience methods (`alert_kill_switch`/`alert_drawdown_warning`/`alert_risk_breach`) now carry explicit `event_type`, so inhibition/recovery fire; the WebhookNotifier stack is auto-wired via `from_env`. State that free-title AlertManager callers remain title-keyed (distinct incidents). Update the module docstring's dedup-only caveat accordingly.
- [ ] **Step 2** — `uv run pytest tests/unit/monitoring/test_incident_replay_harness.py -q` still green; ruff+format clean.
- [ ] **Step 3: Commit** — `docs(incidents): coverage inventory reflects event_type wiring (full state machine soakable)`.

---

## Final verification
- [ ] `cd /Users/dro/rice/sibyl-slack-incident-p1a && just pre-push` (green — incl. ruff format + mypy).
- [ ] Integration suite: `uv run pytest tests/integration/monitoring/test_incident_store_pg.py -m integration -o "addopts=" -q` (green; no leftover rows).
- [ ] Migration round-trips 056↔057.

## Self-review (spec coverage)
- §5.1 webhook wiring → Task 4. §5.2 canonicalization → Task 5. §5.3 durable coalesce → Tasks 1,2,3. §5.4 bounded connect → Task 4. §5.5 integration tests → Task 6. Harness stays green → Task 3. Coverage honesty → Task 7.
- **Out of P1a (documented):** GitHub projection (P1b), Slack (P1c), self-health (P1d).
