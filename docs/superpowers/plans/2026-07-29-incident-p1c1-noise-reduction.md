# P1c.1 Slack Noise Reduction Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Silence plain incident recurrences (Slack + GitHub) while durably projecting severity escalations, add a daily 9am-ET digest, and fix snooze-to-next-9am.

**Architecture:** `record()`'s single upsert statement gains SQL-computed escalation flags persisted in a durable `pending_escalation` marker (migration 058); the ingress recurrence branch projects only when the marker is set and the flap-guard slot is claimed, clearing the marker only after every projector succeeded (`CompositeProjector` gains a boolean return). A new pure digest builder + oneshot script + `Persistent=true` systemd timer posts one morning summary.

**Tech Stack:** psycopg2 raw SQL (存 store idiom), alembic, slack Block Kit via existing `SlackClient`, systemd timer, zoneinfo.

**Spec:** `docs/superpowers/specs/2026-07-29-incident-p1c1-noise-reduction-design.md` (user-approved, panel-adjudicated).

## Global Constraints

- Severity rank defined ONCE per language: `info=0, warning=1, critical=2` — SQL computes flags; Python NEVER re-derives transition logic.
- Transition detection must be a SINGLE SQL statement (the existing `ON CONFLICT DO UPDATE` — old row referenced as `incidents.*`, incoming as `EXCLUDED.*`). No SELECT-before-upsert.
- `pending_escalation` cleared ONLY after `projector.project()` reports full success, CAS-guarded on `last_escalated_at`.
- `claim_projection_slot` is load-bearing for race safety: never project a transition without claiming it. Its invariant comment: "advanced only on real projection attempts".
- Digest: read-only (never writes incidents), single `as_of` taken once, honest metrics only (NO "closed last 24h" — schema has no closed_at), empty-day suppression, respects `SIBYL_INCIDENTS_SLACK`, digest failures NEVER route through IncidentIngress, exit non-zero on failure.
- Snooze: wall-clock arithmetic in `America/New_York` (`_LOCAL_TZ` already exists), strict `<` (exactly 09:00:00 → tomorrow), button label "Snooze until 9am ET".
- All tests: `cd /Users/dro/rice/sibyl-p1c1-noise && .venv/bin/python -m pytest <path> -q` (run `uv sync --extra dev --extra ops` once if `.venv` missing). Integration-marked tests need devdb01: add `-o "addopts="` and `-m integration`.
- Commit style: plain messages, NO Co-Authored-By/AI attribution. Commit via `git -C /Users/dro/rice/sibyl-p1c1-noise ...` (worktree path literal).

---

### Task 1: Migration 058 + `record()` escalation flags + `clear_pending_escalation`

**Files:**
- Create: `migrations/versions/058_incidents_pending_escalation.py`
- Modify: `src/sibyl/monitoring/incident_store.py` (`IncidentUpsert`, `record()`, new method, `claim_projection_slot` comment)
- Test: `tests/unit/monitoring/test_incident_store_escalation.py` (new)

**Interfaces:**
- Produces: `IncidentUpsert` gains `pending_escalation: bool = False` and `last_escalated_at: datetime | None = None` fields (frozen dataclass — later tasks read `res.pending_escalation` / `res.last_escalated_at`).
- Produces: `IncidentStore.clear_pending_escalation(incident_id: int, as_of: datetime | None) -> bool` — CAS clear; returns True if cleared.

- [ ] **Step 1: Write the migration**

```python
"""incidents.pending_escalation + last_escalated_at — P1c.1 transition marker.

pending_escalation: durable marker set by record()'s upsert when a recurrence
escalated severity; cleared only after a successful projection (converts a
crash/Slack-outage between record and project into a DELAY, not a loss).
last_escalated_at: CAS anchor for the clear + digest's "escalations last 24h".
"""

from __future__ import annotations

from alembic import op

revision: str = "058"
down_revision: str | None = "057"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute("SET lock_timeout = '10s'")
    op.execute(
        "ALTER TABLE incidents ADD COLUMN IF NOT EXISTS "
        "pending_escalation BOOLEAN NOT NULL DEFAULT FALSE"
    )
    op.execute(
        "ALTER TABLE incidents ADD COLUMN IF NOT EXISTS last_escalated_at TIMESTAMPTZ"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE incidents DROP COLUMN IF EXISTS pending_escalation")
    op.execute("ALTER TABLE incidents DROP COLUMN IF EXISTS last_escalated_at")
```

- [ ] **Step 2: Write the failing store tests**

The store tests are real-PG integration tests (the P1a lesson: the load-bearing
upsert must not be tested only through a stand-in). Mirror the fixture idiom of
`tests/unit/monitoring/test_incident_p1a_integration.py` (read it first — reuse
its db-availability skip guard and table-cleanup fixture verbatim).

```python
"""record() escalation-flag integration tests (P1c.1).

Real-PG: the single-statement upsert computes pending_escalation/last_escalated_at
in SQL (old row vs EXCLUDED); Python never re-derives the transition.
"""

from __future__ import annotations

import pytest

pytest.importorskip("psycopg2")
# ... (copy the db-availability skip + cleanup fixture from
#      test_incident_p1a_integration.py — same database, same idiom)

from sibyl.monitoring.incident_store import IncidentStore


def _record(store, sev, sig="p1c1-esc-sig"):
    return store.record(
        signature_hash=sig,
        signature_debug=f"test|{sig}",
        event_type="risk_breach",
        domain="crypto",
        entity=None,
        severity=sev,
        payload={"message": "m", "details": {}},
    )


@pytest.mark.integration
class TestEscalationFlags:
    def test_first_insert_no_flag(self, store):
        res = _record(store, "warning")
        assert res.inserted is True
        assert res.pending_escalation is False
        assert res.last_escalated_at is None

    def test_plain_recurrence_no_flag(self, store):
        _record(store, "warning")
        res = _record(store, "warning")
        assert res.inserted is False
        assert res.pending_escalation is False

    def test_warning_to_critical_sets_flag_and_timestamp(self, store):
        _record(store, "warning")
        res = _record(store, "critical")
        assert res.inserted is False
        assert res.pending_escalation is True
        assert res.last_escalated_at is not None

    def test_critical_to_critical_no_flag(self, store):
        _record(store, "critical")
        res = _record(store, "critical")
        assert res.pending_escalation is False

    def test_info_arrival_on_warning_no_flag_no_deescalation(self, store):
        _record(store, "warning")
        res = _record(store, "warning")  # severity CASE keeps warning
        assert res.pending_escalation is False

    def test_flag_sticky_until_cleared(self, store):
        _record(store, "warning")
        r1 = _record(store, "critical")   # escalates, marker set
        r2 = _record(store, "critical")   # plain recurrence — marker STAYS set
        assert r2.pending_escalation is True
        assert r2.last_escalated_at == r1.last_escalated_at

    def test_clear_cas_matches(self, store):
        _record(store, "warning")
        res = _record(store, "critical")
        assert store.clear_pending_escalation(res.id, res.last_escalated_at) is True
        r3 = _record(store, "critical")
        assert r3.pending_escalation is False

    def test_clear_cas_stale_anchor_refuses(self, store):
        """A NEW escalation between project-success and clear must survive the clear."""
        _record(store, "warning")
        res = _record(store, "critical")
        # simulate a stale anchor (older timestamp) — clear must refuse
        import datetime as dt
        stale = res.last_escalated_at - dt.timedelta(seconds=5)
        assert store.clear_pending_escalation(res.id, stale) is False
        r = _record(store, "critical")
        assert r.pending_escalation is True
```

- [ ] **Step 3: Run tests to verify they fail**

Run: `.venv/bin/python -m pytest tests/unit/monitoring/test_incident_store_escalation.py -o "addopts=" -m integration -q`
Expected: FAIL — `IncidentUpsert` has no attribute `pending_escalation` (after `alembic upgrade head` applies 058 to the dev DB; run `uv run alembic upgrade head` first).

- [ ] **Step 4: Implement store changes**

`IncidentUpsert` (add two fields, keep frozen):

```python
@dataclass(frozen=True)
class IncidentUpsert:
    id: int
    occurrence_count: int
    inserted: bool  # True = new incident row, False = recurrence bump
    pending_escalation: bool = False
    last_escalated_at: datetime | None = None
    severity: str = "warning"  # post-upsert (monotonically escalated) severity
```

and the constructor call returns `severity=row_severity` (already captured).
Add one assertion to `test_warning_to_critical_sets_flag_and_timestamp`:
`assert res.severity == "critical"`.

`record()` — replace the upsert SQL with (ONLY the SET/RETURNING lines change;
severity rank is inlined as a CASE because the escalation predicate must live in
the same statement — old severity via `incidents.severity`, incoming via
`EXCLUDED.severity`; monotonic-new-severity == escalated iff incoming outranks old):

```python
            cur.execute(
                "INSERT INTO incidents "
                "(signature_hash, signature_debug, event_type, domain, entity, "
                " severity, state, occurrence_count, last_projected_at, payload) "
                "VALUES (%s, %s, %s, %s, %s, %s, 'open', 1, now(), %s::jsonb) "
                f"ON CONFLICT (signature_hash) WHERE state IN {_ACTIVE_STATES} "
                "DO UPDATE SET "
                "  occurrence_count = incidents.occurrence_count + 1, "
                "  last_seen_at = now(), "
                "  recovery_pending_since = NULL, "
                "  severity = CASE "
                "    WHEN EXCLUDED.severity = 'critical' OR incidents.severity = 'critical' "
                "      THEN 'critical' "
                "    WHEN EXCLUDED.severity = 'warning'  OR incidents.severity = 'warning' "
                "      THEN 'warning' "
                "    ELSE 'info' END, "
                # P1c.1: escalation detected IN the same statement (old row =
                # incidents.*, incoming = EXCLUDED.*) — rank info=0/warning=1/
                # critical=2. Marker is sticky (OR) until a successful
                # projection clears it via clear_pending_escalation.
                "  pending_escalation = incidents.pending_escalation OR ( "
                "    CASE EXCLUDED.severity WHEN 'critical' THEN 2 "
                "         WHEN 'warning' THEN 1 ELSE 0 END > "
                "    CASE incidents.severity WHEN 'critical' THEN 2 "
                "         WHEN 'warning' THEN 1 ELSE 0 END), "
                "  last_escalated_at = CASE WHEN ( "
                "    CASE EXCLUDED.severity WHEN 'critical' THEN 2 "
                "         WHEN 'warning' THEN 1 ELSE 0 END > "
                "    CASE incidents.severity WHEN 'critical' THEN 2 "
                "         WHEN 'warning' THEN 1 ELSE 0 END) "
                "    THEN now() ELSE incidents.last_escalated_at END "
                "RETURNING id, occurrence_count, (xmax = 0) AS inserted, state, severity, "
                "  pending_escalation, last_escalated_at",
                (
                    signature_hash,
                    signature_debug,
                    event_type,
                    domain,
                    entity,
                    severity,
                    json.dumps(payload),
                ),
            )
            row = cur.fetchone()
            incident_id, count, inserted = int(row[0]), int(row[1]), bool(row[2])
            row_state, row_severity = str(row[3]), str(row[4])
            pending_escalation, last_escalated_at = bool(row[5]), row[6]
```

and the return:

```python
        return IncidentUpsert(
            id=incident_id,
            occurrence_count=count,
            inserted=inserted,
            pending_escalation=pending_escalation,
            last_escalated_at=last_escalated_at,
        )
```

New method (after `claim_projection_slot`):

```python
    def clear_pending_escalation(self, incident_id: int, as_of: datetime | None) -> bool:
        """CAS-clear the escalation marker after a fully-successful projection.

        Guarded on ``last_escalated_at = as_of`` so an escalation landing
        BETWEEN the projector's success and this clear survives (it re-stamps
        last_escalated_at, the CAS misses, the marker drains next recurrence).
        """
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE incidents SET pending_escalation = FALSE "
                "WHERE id = %s AND pending_escalation "
                "AND last_escalated_at IS NOT DISTINCT FROM %s",
                (incident_id, as_of),
            )
            return cur.rowcount > 0
```

Add one line to `claim_projection_slot`'s docstring: `Invariant: last_projected_at advances ONLY on real projection attempts (P1c.1 — plain recurrences no longer touch it); nothing else may read it.`

- [ ] **Step 5: Run tests to verify they pass**

Run: `uv run alembic upgrade head && .venv/bin/python -m pytest tests/unit/monitoring/test_incident_store_escalation.py -o "addopts=" -m integration -q`
Expected: 8 passed. Also run the pre-existing store suites to prove no regression: `.venv/bin/python -m pytest tests/unit/monitoring/ -q -k "incident" 2>&1 | tail -2` — all green.

- [ ] **Step 6: Commit**

```bash
git -C /Users/dro/rice/sibyl-p1c1-noise add migrations/versions/058_incidents_pending_escalation.py src/sibyl/monitoring/incident_store.py tests/unit/monitoring/test_incident_store_escalation.py
git -C /Users/dro/rice/sibyl-p1c1-noise commit -m "feat(incidents): migration 058 + SQL-computed escalation marker in record()"
```

---

### Task 2: `CompositeProjector` boolean return

**Files:**
- Modify: `src/sibyl/monitoring/incident_projector_composite.py`
- Test: `tests/unit/monitoring/test_incident_projector_composite.py` (extend existing)

**Interfaces:**
- Produces: `CompositeProjector.project(action) -> bool` — True iff EVERY child projector returned without raising. (Bare projectors keep returning `None`; Task 3's ingress maps `None` → success.)

- [ ] **Step 1: Write the failing tests** (append to the existing file, reusing its fake-projector helpers — read the file first and follow its naming)

```python
class TestCompositeReturn:
    def test_all_succeed_returns_true(self):
        calls: list[str] = []
        comp = CompositeProjector([_Recorder("a", calls), _Recorder("b", calls)])
        assert comp.project({"action": "open"}) is True

    def test_any_child_raises_returns_false_but_still_runs_rest(self):
        calls: list[str] = []
        comp = CompositeProjector([_Raiser(), _Recorder("b", calls)])
        assert comp.project({"action": "open"}) is False
        assert calls == ["b"]  # the raiser did not short-circuit the loop

    def test_last_child_raises_returns_false(self):
        calls: list[str] = []
        comp = CompositeProjector([_Recorder("a", calls), _Raiser()])
        assert comp.project({"action": "open"}) is False
        assert calls == ["a"]
```

(`_Recorder`/`_Raiser`: if the existing file lacks equivalents, define
`class _Recorder:` with `project()` appending its name, `class _Raiser:` with
`project()` raising `RuntimeError("boom")`.)

- [ ] **Step 2: Run to verify they fail**

Run: `.venv/bin/python -m pytest tests/unit/monitoring/test_incident_projector_composite.py -q`
Expected: new tests FAIL — `project()` returns `None`, `None is True` is False.

- [ ] **Step 3: Implement**

```python
    def project(self, action: dict[str, Any]) -> bool:
        """Fan out; returns True iff EVERY projector succeeded.

        P1c.1: the ingress clears the durable pending_escalation marker only
        on True — a partial failure (e.g. GitHub ok, Slack down) keeps the
        escalation pending so the next recurrence retries it.
        """
        all_ok = True
        for p in self._projectors:
            try:
                p.project(action)
            except Exception:
                all_ok = False
                logger.warning(
                    "CompositeProjector: %s raised on action %r",
                    type(p).__name__,
                    action,
                    exc_info=True,
                )
        return all_ok
```

(Also update the `_ProjectorLike` Protocol comment — children may return
`None`; only the composite's own return is meaningful.)

- [ ] **Step 4: Run to verify green**

Run: `.venv/bin/python -m pytest tests/unit/monitoring/test_incident_projector_composite.py -q`
Expected: all pass (existing bidirectional regression tests must stay green).

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl-p1c1-noise add src/sibyl/monitoring/incident_projector_composite.py tests/unit/monitoring/test_incident_projector_composite.py
git -C /Users/dro/rice/sibyl-p1c1-noise commit -m "feat(incidents): CompositeProjector reports full-success as bool"
```

---

### Task 3: Ingress transition-gated recurrence branch

**Files:**
- Modify: `src/sibyl/monitoring/incident_ingress.py` (`handle()` step-5 block + `_project`)
- Test: `tests/unit/monitoring/test_incident_ingress.py` (extend existing — read its FakeStore/FakeProjector idioms first; the FakeStore must gain `pending_escalation`/`last_escalated_at` on its record-result plus `clear_pending_escalation` recording calls)

**Interfaces:**
- Consumes: `IncidentUpsert.pending_escalation/.last_escalated_at` (Task 1), `clear_pending_escalation(id, as_of) -> bool` (Task 1), `projector.project(action) -> bool | None` (Task 2).
- Produces: escalation action shape `{"action": "recurrence", "transition": "severity_escalated", "severity": <new>, "incident_id", "inserted": False, "signature", "occurrence_count"}` (Task 4 renders it).

- [ ] **Step 1: Write the failing tests** (extend the existing ingress test file; shapes below assume its FakeStore pattern — adapt names to the file's own fakes)

```python
class TestTransitionGatedRecurrence:
    def test_plain_recurrence_is_silent_and_does_not_claim(self):
        store = FakeStore(record_result=upsert(inserted=False, pending_escalation=False))
        proj = FakeProjector()
        ingress = IncidentIngress(store, proj)
        ingress.handle(**WARNING_ALERT)
        assert proj.actions == []                    # nothing projected
        assert store.claim_calls == []               # slot untouched

    def test_escalation_claims_projects_and_clears(self):
        ts = datetime(2026, 7, 29, 12, 0, tzinfo=UTC)
        store = FakeStore(record_result=upsert(
            inserted=False, pending_escalation=True, last_escalated_at=ts),
            claim_result=True)
        proj = FakeProjector(result=True)
        IncidentIngress(store, proj).handle(**CRITICAL_ALERT)
        assert proj.actions[0]["transition"] == "severity_escalated"
        assert store.cleared == [(store.record_result.id, ts)]

    def test_projector_failure_leaves_marker(self):
        store = FakeStore(record_result=upsert(inserted=False, pending_escalation=True,
                                               last_escalated_at=TS), claim_result=True)
        proj = FakeProjector(result=False)          # composite partial failure
        IncidentIngress(store, proj).handle(**CRITICAL_ALERT)
        assert store.cleared == []                  # marker survives for the drain

    def test_lost_claim_leaves_marker_and_does_not_project(self):
        store = FakeStore(record_result=upsert(inserted=False, pending_escalation=True,
                                               last_escalated_at=TS), claim_result=False)
        proj = FakeProjector()
        IncidentIngress(store, proj).handle(**CRITICAL_ALERT)
        assert proj.actions == []
        assert store.cleared == []

    def test_bare_projector_none_return_counts_as_success(self):
        store = FakeStore(record_result=upsert(inserted=False, pending_escalation=True,
                                               last_escalated_at=TS), claim_result=True)
        proj = FakeProjector(result=None)           # DryRun/bare projector
        IncidentIngress(store, proj).handle(**CRITICAL_ALERT)
        assert store.cleared != []                  # None maps to success

    def test_new_incident_path_unchanged(self):
        store = FakeStore(record_result=upsert(inserted=True))
        proj = FakeProjector()
        IncidentIngress(store, proj).handle(**CRITICAL_ALERT)
        assert proj.actions[0]["action"] == "open"
```

- [ ] **Step 2: Run to verify they fail**

Run: `.venv/bin/python -m pytest tests/unit/monitoring/test_incident_ingress.py -q`
Expected: new tests FAIL (recurrence branch still projects plain recurrences / никогда clears).

- [ ] **Step 3: Implement** — replace the step-5 block of `handle()`:

```python
        # 5. Transition-gated projection (P1c.1): a NEW incident always projects;
        #    a recurrence projects ONLY when it carries a pending severity
        #    escalation AND wins the durable flap-guard slot. Plain recurrences
        #    are silent — occurrence_count still bumped, GitHub/Slack untouched.
        #    The slot claim is load-bearing for race safety (two concurrent
        #    escalation detections admit one projector run per window).
        if res.inserted:
            self._project(
                {
                    "action": "open",
                    "incident_id": res.id,
                    "inserted": True,
                    "signature": sig_debug,
                    "occurrence_count": res.occurrence_count,
                }
            )
        elif res.pending_escalation and self._store.claim_projection_slot(
            res.id, self._rate_limit_s
        ):
            ok = self._project(
                {
                    "action": "recurrence",
                    "transition": "severity_escalated",
                    "severity": res.severity,
                    "incident_id": res.id,
                    "inserted": False,
                    "signature": sig_debug,
                    "occurrence_count": res.occurrence_count,
                }
            )
            if ok:
                # CAS on the escalation timestamp: an escalation landing after
                # the projector succeeded re-stamps it and survives this clear.
                self._store.clear_pending_escalation(res.id, res.last_escalated_at)
```

**Severity field:** use `"severity": res.severity` — the authoritative
post-upsert severity Task 1 returns. Never re-derive it from the incoming
alert's severity (the CASE may have kept a higher prior).

And `_project` gains the success mapping:

```python
    def _project(self, action: dict[str, Any]) -> bool:
        """Returns True iff projection fully succeeded (None → True: bare
        projectors and DryRun return None on success)."""
        try:
            result = self._projector.project(action)
        except Exception:  # noqa: BLE001 — projector must never break ingress
            logger.warning("incident projector raised", exc_info=True)
            return False
        return True if result is None else bool(result)
```

- [ ] **Step 4: Run to verify green**

Run: `.venv/bin/python -m pytest tests/unit/monitoring/test_incident_ingress.py -q`
Expected: all pass, including every pre-existing ingress test (the storm/coalesce suite exercises plain recurrences — those tests MUST be updated only where they assert the old always-project behavior; each such edit gets a comment citing this plan).

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl-p1c1-noise add src/sibyl/monitoring/incident_ingress.py tests/unit/monitoring/test_incident_ingress.py
git -C /Users/dro/rice/sibyl-p1c1-noise commit -m "feat(incidents): transition-gated recurrence projection (silent chronic incidents)"
```

---

### Task 4: Escalation rendering in Slack + GitHub projectors

**Files:**
- Modify: `src/sibyl/monitoring/incident_slack.py` (`SlackProjector` recurrence text), `src/sibyl/monitoring/incident_projector_github.py` (recurrence comment)
- Test: `tests/unit/monitoring/test_incident_slack.py`, `tests/unit/monitoring/test_incident_projector_github.py` (extend both)

**Interfaces:**
- Consumes: action dict with `transition == "severity_escalated"` and `severity` (Task 3). Plain recurrences no longer reach projectors, but the renderers must not ASSUME that — an action without `transition` keeps today's generic text.

- [ ] **Step 1: Write failing tests** (extend both files following their golden-shape idioms)

```python
# test_incident_slack.py
def test_escalation_recurrence_renders_transition_line(...):
    action = {"action": "recurrence", "transition": "severity_escalated",
              "severity": "critical", "incident_id": 7, "inserted": False,
              "signature": "risk_breach|...", "occurrence_count": 42}
    # project via SlackProjector with captured poster; assert the section text
    # contains "Escalated to critical" and "occurrence #42"

# test_incident_projector_github.py
def test_escalation_recurrence_comment_names_severity(...):
    # same action; assert client.comment called with body containing
    # "Escalated to critical (occurrence #42)"
def test_plain_recurrence_comment_unchanged(...):
    # action WITHOUT transition key -> body still "Recurred (occurrence #42)."
```

- [ ] **Step 2: Run to verify they fail**

Run: `.venv/bin/python -m pytest tests/unit/monitoring/test_incident_slack.py tests/unit/monitoring/test_incident_projector_github.py -q`
Expected: new tests FAIL (renderers ignore `transition`).

- [ ] **Step 3: Implement.** GitHub (`_project`, recurrence branch):

```python
        elif kind == "recurrence":
            number = ensure_issue(self._client, self._store, action["incident_id"])
            if number is not None:
                if action.get("transition") == "severity_escalated":
                    body = self._redactor(
                        f"Escalated to {action.get('severity', 'critical')} "
                        f"(occurrence #{action.get('occurrence_count')})."
                    )
                else:
                    body = self._redactor(
                        f"Recurred (occurrence #{action.get('occurrence_count')})."
                    )
                self._client.comment(number, body)
```

Slack: in `SlackProjector`'s notice builder, when
`action.get("transition") == "severity_escalated"`, prefix the header/section
line with `f"🔴 Escalated to {action.get('severity', 'critical')} — "` (mrkdwn-escaped
via the existing pipeline; follow the module's existing text-assembly style —
redact→truncate→escape ORDER MUST NOT change).

- [ ] **Step 4: Run to verify green**

Run: `.venv/bin/python -m pytest tests/unit/monitoring/test_incident_slack.py tests/unit/monitoring/test_incident_projector_github.py -q`

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl-p1c1-noise add src/sibyl/monitoring/incident_slack.py src/sibyl/monitoring/incident_projector_github.py tests/unit/monitoring/test_incident_slack.py tests/unit/monitoring/test_incident_projector_github.py
git -C /Users/dro/rice/sibyl-p1c1-noise commit -m "feat(incidents): render severity escalations distinctly in Slack + GitHub"
```

---

### Task 5: Snooze next-9am ET

**Files:**
- Modify: `src/sibyl/monitoring/incident_slack_actions.py` (`_tomorrow_9am` → `_next_9am` + call site), `src/sibyl/monitoring/incident_slack.py` (button label)
- Test: `tests/unit/monitoring/test_incident_slack_actions.py` (extend)

- [ ] **Step 1: Write failing tests**

```python
class TestNext9am:
    def _at(self, y, m, d, hh, mm, tz="America/New_York"):
        return datetime(y, m, d, hh, mm, tzinfo=ZoneInfo(tz))

    def test_0439_snoozes_to_same_day_9am(self):
        out = _next_9am(self._at(2026, 7, 29, 4, 39))
        assert out == self._at(2026, 7, 29, 9, 0)

    def test_0859_same_day_one_minute_mute_pinned(self):
        out = _next_9am(self._at(2026, 7, 29, 8, 59))
        assert out == self._at(2026, 7, 29, 9, 0)   # documented 1-min edge

    def test_exactly_0900_goes_tomorrow(self):
        out = _next_9am(self._at(2026, 7, 29, 9, 0))
        assert out == self._at(2026, 7, 30, 9, 0)   # strict <

    def test_dst_fall_back_utc_instant(self):
        # 2026-11-01 02:00 EDT→EST. Snooze 2026-11-01 10:00 ET → 11-02 09:00 EST = 14:00Z
        out = _next_9am(self._at(2026, 11, 1, 10, 0))
        assert out.astimezone(UTC) == datetime(2026, 11, 2, 14, 0, tzinfo=UTC)

    def test_dst_spring_forward_utc_instant(self):
        # 2027-03-14 02:00→03:00. Snooze 2027-03-13 22:00 ET → 03-14 09:00 EDT = 13:00Z
        out = _next_9am(self._at(2027, 3, 13, 22, 0))
        assert out.astimezone(UTC) == datetime(2027, 3, 14, 13, 0, tzinfo=UTC)

    def test_utc_caller_near_midnight(self):
        # 2026-07-30 01:00Z == 2026-07-29 21:00 ET → next 9am = 07-30 09:00 ET
        out = _next_9am(datetime(2026, 7, 30, 1, 0, tzinfo=UTC))
        assert out == self._at(2026, 7, 30, 9, 0)
```

- [ ] **Step 2: Run to verify they fail** (`_next_9am` not defined)

Run: `.venv/bin/python -m pytest tests/unit/monitoring/test_incident_slack_actions.py -q`

- [ ] **Step 3: Implement**

```python
def _next_9am(now: datetime) -> datetime:
    """NEXT 9am America/New_York (P1c.1 — replaces literal-tomorrow: a 4:39am
    snooze previously muted 28h). Strict <: at exactly 09:00:00 ET → tomorrow.
    Wall-clock date arithmetic in the zone; never +timedelta on a UTC value."""
    local_now = now.astimezone(_LOCAL_TZ)
    target = datetime.combine(local_now.date(), time(9, 0), tzinfo=_LOCAL_TZ)
    if local_now >= target:
        target = datetime.combine(
            local_now.date() + timedelta(days=1), time(9, 0), tzinfo=_LOCAL_TZ
        )
    return target
```

Replace `_tomorrow_9am(now())` with `_next_9am(now())` at the
`incident_snooze_tomorrow` call site (keep the action_id STRING unchanged —
Slack payloads in flight reference it). Delete `_tomorrow_9am`. In
`incident_slack.py` change the button text `"Snooze until tomorrow 9am"`
(whatever the exact current label is — read it) to `"Snooze until 9am ET"`.
Update any existing `_tomorrow_9am` tests to `_next_9am` semantics, each edit
commented with the plan reference.

- [ ] **Step 4: Run to verify green**

Run: `.venv/bin/python -m pytest tests/unit/monitoring/test_incident_slack_actions.py tests/unit/monitoring/test_incident_slack.py -q`

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl-p1c1-noise add src/sibyl/monitoring/incident_slack_actions.py src/sibyl/monitoring/incident_slack.py tests/unit/monitoring/test_incident_slack_actions.py tests/unit/monitoring/test_incident_slack.py
git -C /Users/dro/rice/sibyl-p1c1-noise commit -m "fix(incidents): snooze goes to NEXT 9am ET, not literal tomorrow"
```

---

### Task 6: Digest builder (`incident_digest.py`)

**Files:**
- Create: `src/sibyl/monitoring/incident_digest.py`
- Test: `tests/unit/monitoring/test_incident_digest.py` (new)

**Interfaces:**
- Produces: `DigestSnapshot` (frozen dataclass: `as_of: datetime`, `open_by_severity: dict[str, int]`, `top_open: list[dict]` (keys: signature_debug, severity, occurrence_count, first_seen_at, last_seen_at, muted_until), `opened_24h: int`, `escalated_24h: int`, `mutes_expiring: list[dict]` (signature_debug, muted_until)).
- Produces: `load_snapshot(as_of: datetime) -> DigestSnapshot` (reads PG via `get_db()`, read-only, `SET LOCAL statement_timeout = '10s'` inside its transaction).
- Produces: `build_digest(snap: DigestSnapshot) -> tuple[str, list[dict]] | None` — `(text, blocks)` or `None` for empty-day suppression.

- [ ] **Step 1: Write failing builder tests** (pure — construct `DigestSnapshot` directly, no DB)

```python
def _snap(**kw):
    base = dict(
        as_of=datetime(2026, 7, 29, 13, 0, tzinfo=UTC),
        open_by_severity={"critical": 1, "warning": 3},
        top_open=[{"signature_debug": "risk_breach|||liquidity block: ...",
                   "severity": "warning", "occurrence_count": 716,
                   "first_seen_at": datetime(2026, 7, 26, 1, 0, tzinfo=UTC),
                   "last_seen_at": datetime(2026, 7, 29, 12, 59, tzinfo=UTC),
                   "muted_until": None}],
        opened_24h=2, escalated_24h=1, mutes_expiring=[],
    )
    base.update(kw)
    return DigestSnapshot(**base)

class TestBuildDigest:
    def test_full_digest_shape(self):
        text, blocks = build_digest(_snap())
        assert "4 open" in text                      # 1 critical + 3 warning
        assert "716" in str(blocks)                  # top-open occurrence
        assert "1 escalation" in str(blocks)         # escalations section

    def test_empty_day_suppressed(self):
        assert build_digest(_snap(open_by_severity={}, top_open=[],
                                  opened_24h=0, escalated_24h=0,
                                  mutes_expiring=[])) is None

    def test_open_but_quiet_day_still_posts(self):
        # something open ⇒ post even if nothing new in 24h
        out = build_digest(_snap(opened_24h=0, escalated_24h=0))
        assert out is not None

    def test_muted_incident_listed_with_mute(self):
        snap = _snap(top_open=[{**_snap().top_open[0],
                                "muted_until": datetime(2026, 7, 30, 13, 0, tzinfo=UTC)}])
        _, blocks = build_digest(snap)
        assert "muted" in str(blocks).lower()

    def test_signature_is_redact_escaped(self):
        # signature text passes redact() then mrkdwn-escape (reuse incident_slack helpers)
        snap = _snap(top_open=[{**_snap().top_open[0],
                                "signature_debug": "a & b <c> TOKEN=" + "x" * 45}])
        _, blocks = build_digest(snap)
        s = str(blocks)
        assert "&amp;" in s and "TOKEN=" not in s
```

- [ ] **Step 2: Run to verify they fail**

Run: `.venv/bin/python -m pytest tests/unit/monitoring/test_incident_digest.py -q`
Expected: FAIL — module does not exist.

- [ ] **Step 3: Implement `incident_digest.py`**

```python
"""Morning incident digest (P1c.1) — one Slack message replacing per-window
recurrence spam.

Pure builder + read-only loader. NEVER writes incident state; digest failures
must never route back through IncidentIngress (no alerting-about-alerting).
Schema coupling (read-only): incidents(severity, state, signature_debug,
occurrence_count, first_seen_at, last_seen_at, muted_until, last_escalated_at).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sibyl.db import get_db
from sibyl.monitoring.incident_redact import redact
from sibyl.monitoring.incident_slack import _escape_mrkdwn

_ACTIVE_STATES = "('open', 'investigating', 'draft_pending_review')"
_TOP_N = 5


@dataclass(frozen=True)
class DigestSnapshot:
    as_of: datetime
    open_by_severity: dict[str, int]
    top_open: list[dict[str, Any]]
    opened_24h: int
    escalated_24h: int
    mutes_expiring: list[dict[str, Any]]


def load_snapshot(as_of: datetime) -> DigestSnapshot:
    """Single-transaction, read-only PG snapshot; every query bound to as_of."""
    db = get_db()
    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute("SET statement_timeout = '10s'")
        cur.execute(
            f"SELECT severity, count(*) FROM incidents WHERE state IN {_ACTIVE_STATES} "
            "GROUP BY severity"
        )
        open_by_severity = {str(r[0]): int(r[1]) for r in cur.fetchall()}
        cur.execute(
            "SELECT signature_debug, severity, occurrence_count, first_seen_at, "
            "last_seen_at, muted_until FROM incidents "
            f"WHERE state IN {_ACTIVE_STATES} "
            "ORDER BY occurrence_count DESC LIMIT %s",
            (_TOP_N,),
        )
        top_open = [
            {
                "signature_debug": r[0], "severity": r[1], "occurrence_count": int(r[2]),
                "first_seen_at": r[3], "last_seen_at": r[4], "muted_until": r[5],
            }
            for r in cur.fetchall()
        ]
        cur.execute(
            "SELECT count(*) FROM incidents WHERE first_seen_at >= %s", (as_of - timedelta(hours=24),)
        )
        opened_24h = int(cur.fetchone()[0])
        cur.execute(
            "SELECT count(*) FROM incidents WHERE last_escalated_at >= %s",
            (as_of - timedelta(hours=24),),
        )
        escalated_24h = int(cur.fetchone()[0])
        cur.execute(
            "SELECT signature_debug, muted_until FROM incidents "
            f"WHERE state IN {_ACTIVE_STATES} AND muted_until >= %s AND muted_until < %s "
            "ORDER BY muted_until",
            (as_of, as_of + timedelta(hours=24)),
        )
        mutes_expiring = [{"signature_debug": r[0], "muted_until": r[1]} for r in cur.fetchall()]
    return DigestSnapshot(
        as_of=as_of, open_by_severity=open_by_severity, top_open=top_open,
        opened_24h=opened_24h, escalated_24h=escalated_24h, mutes_expiring=mutes_expiring,
    )


def _sig(s: str) -> str:
    """Redact → truncate → escape, the SlackProjector pipeline order."""
    return _escape_mrkdwn(redact(s)[:120])


def build_digest(snap: DigestSnapshot) -> tuple[str, list[dict[str, Any]]] | None:
    total_open = sum(snap.open_by_severity.values())
    if total_open == 0 and snap.opened_24h == 0 and snap.escalated_24h == 0 and not snap.mutes_expiring:
        return None  # empty-day suppression

    sev_bits = ", ".join(
        f"{snap.open_by_severity[s]} {s}"
        for s in ("critical", "warning", "info")
        if snap.open_by_severity.get(s)
    ) or "none"
    text = f"Incident digest — {total_open} open ({sev_bits}); {snap.opened_24h} opened, {snap.escalated_24h} escalation(s) in 24h"

    lines: list[str] = []
    for row in snap.top_open:
        mark = " _(muted)_" if row["muted_until"] else ""
        lines.append(
            f"• `{_sig(row['signature_debug'])}` — {row['severity']}, "
            f"occ {row['occurrence_count']}{mark}"
        )
    if snap.mutes_expiring:
        lines.append(
            "*Mutes expiring today:* "
            + ", ".join(f"`{_sig(m['signature_debug'])}`" for m in snap.mutes_expiring)
        )
    blocks = [
        {"type": "section", "text": {"type": "mrkdwn", "text": f"*{text}*"}},
        {"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(lines) or "_no open incidents_"}},
    ]
    return text, blocks
```

(If `_escape_mrkdwn` is underscore-private, import it anyway with a
`# noqa` — same-package reuse — OR promote it to `escape_mrkdwn` with an alias;
follow whichever the incident_slack module's own tests do.)

- [ ] **Step 4: Run to verify green**

Run: `.venv/bin/python -m pytest tests/unit/monitoring/test_incident_digest.py -q`

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl-p1c1-noise add src/sibyl/monitoring/incident_digest.py tests/unit/monitoring/test_incident_digest.py
git -C /Users/dro/rice/sibyl-p1c1-noise commit -m "feat(incidents): morning digest builder (pure, read-only, empty-day suppressed)"
```

---

### Task 7: Digest script + systemd units

**Files:**
- Create: `scripts/incident_digest.py`, `deploy/systemd/sibyl-incident-digest.service`, `deploy/systemd/sibyl-incident-digest.timer`
- Test: `tests/unit/scripts/test_incident_digest_script.py` (new)
- Modify: `docs/api/portal_openapi.yaml` — NOT touched (no portal route added; listed here so the implementer does not invent one).

**Interfaces:**
- Consumes: `load_snapshot`, `build_digest` (Task 6); `SlackClient.from_env()` + `.post(text, blocks)` (existing, raises `SlackError` on failure).

- [ ] **Step 1: Write failing script tests** (import `main` from the script via the tests' existing sys.path idiom for scripts — see how `tests/unit/scripts/` tests import other scripts; if none import Python scripts, place the logic in a `_run(post, load, build, env) -> int` function inside the script and import THAT)

```python
def test_flag_off_exits_zero_without_posting():
    calls = []
    rc = _run(post=lambda t, b: calls.append(1), env={})
    assert rc == 0 and calls == []

def test_empty_day_exits_zero_without_posting():
    rc = _run(post=..., build=lambda s: None, env={"SIBYL_INCIDENTS_SLACK": "1"})
    assert rc == 0  # suppressed, success

def test_post_retries_then_succeeds():
    attempts = {"n": 0}
    def flaky(t, b):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise SlackError("boom")
    rc = _run(post=flaky, ..., env={"SIBYL_INCIDENTS_SLACK": "1"})
    assert rc == 0 and attempts["n"] == 3

def test_post_exhausted_exits_nonzero():
    rc = _run(post=lambda t, b: (_ for _ in ()).throw(SlackError("down")), ...)
    assert rc == 1
```

- [ ] **Step 2: Run to verify they fail**

Run: `.venv/bin/python -m pytest tests/unit/scripts/test_incident_digest_script.py -q`

- [ ] **Step 3: Implement `scripts/incident_digest.py`**

```python
#!/usr/bin/env python
"""Post the morning incident digest to Slack (P1c.1). Oneshot, timer-driven.

Read-only against PG; NEVER routes its own failure through IncidentIngress.
Exit codes: 0 = posted or legitimately nothing to post (flag off / empty day),
1 = digest failed (journald + systemctl --failed are the observability)."""

from __future__ import annotations

import logging
import os
import sys
import time as time_mod
from datetime import UTC, datetime

logging.basicConfig(level=logging.INFO, format="[incident-digest] %(message)s")
logger = logging.getLogger(__name__)

_RETRIES = 3
_BACKOFF_S = 5.0


def _run(*, post, load, build, env, sleep=time_mod.sleep) -> int:
    if env.get("SIBYL_INCIDENTS_SLACK", "").strip() not in {"1", "true", "yes"}:
        logger.info("SIBYL_INCIDENTS_SLACK not enabled — nothing to do")
        return 0
    snap = load(datetime.now(UTC))
    built = build(snap)
    if built is None:
        logger.info("empty day — digest suppressed")
        return 0
    text, blocks = built
    for attempt in range(1, _RETRIES + 1):
        try:
            post(text, blocks)
            logger.info("digest posted (attempt %d)", attempt)
            return 0
        except Exception:  # noqa: BLE001 — SlackError or transport
            logger.warning("digest post attempt %d/%d failed", attempt, _RETRIES, exc_info=True)
            if attempt < _RETRIES:
                sleep(_BACKOFF_S)
    logger.error("incident_digest_failed — all %d attempts exhausted", _RETRIES)
    return 1


def main() -> int:
    from sibyl.monitoring.incident_digest import build_digest, load_snapshot
    from sibyl.monitoring.incident_slack import SlackClient

    client = SlackClient.from_env()
    if client is None:
        logger.info("SlackClient unconfigured — nothing to do")
        return 0
    return _run(
        post=client.post, load=load_snapshot, build=build_digest, env=dict(os.environ)
    )


if __name__ == "__main__":
    sys.exit(main())
```

- [ ] **Step 4: Write the units** (`deploy/systemd/sibyl-incident-digest.service`):

```ini
[Unit]
Description=Sibyl incident morning digest — one Slack summary at 9am ET (P1c.1)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
EnvironmentFile=/etc/sibyl/env
WorkingDirectory=/home/sibyl/sibyl
ExecStart=/home/sibyl/sibyl/.venv/bin/python scripts/incident_digest.py
TimeoutStartSec=120
MemoryMax=512M
NoNewPrivileges=yes
StandardOutput=journal
StandardError=journal
SyslogIdentifier=sibyl-incident-digest
```

(`deploy/systemd/sibyl-incident-digest.timer`):

```ini
[Unit]
Description=Daily 9am ET incident digest (P1c.1)

[Timer]
# Timezone suffix needs systemd >= 247 (gmk >= 252). Deploy verification:
#   systemd-analyze calendar '*-*-* 09:00:00 America/New_York'
OnCalendar=*-*-* 09:00:00 America/New_York
# Host down at 9am -> fire once at boot instead of losing the day.
Persistent=true
RandomizedDelaySec=60

[Install]
WantedBy=timers.target
```

- [ ] **Step 5: Run script tests + full monitoring suite**

Run: `.venv/bin/python -m pytest tests/unit/scripts/test_incident_digest_script.py tests/unit/monitoring/ -q 2>&1 | tail -2`
Expected: all green.

- [ ] **Step 6: Commit**

```bash
git -C /Users/dro/rice/sibyl-p1c1-noise add scripts/incident_digest.py deploy/systemd/sibyl-incident-digest.service deploy/systemd/sibyl-incident-digest.timer tests/unit/scripts/test_incident_digest_script.py
git -C /Users/dro/rice/sibyl-p1c1-noise commit -m "feat(incidents): digest script + 9am-ET Persistent timer"
```

---

### Task 8: Docs sync + full gate

**Files:**
- Modify: `docs/superpowers/specs/2026-07-24-slack-github-incident-triage-design.md` (append one P1c.1 line to its phasing section), `src/sibyl/monitoring/README.md` (add incident_digest.py row to its component table; note the transition-gated recurrence rule on the incident rows)
- No CLAUDE.md module-map edit (monitoring row already generic); Stats regenerate via `just stats-fix` (migration count changed).

- [ ] **Step 1: Make the doc edits** (one-line additions matching each file's existing style)
- [ ] **Step 2: Run `just stats-fix`** (regenerates the generated Stats lines — never hand-edit them)
- [ ] **Step 3: Run the full local gate**

Run: `cd /Users/dro/rice/sibyl-p1c1-noise && just pre-push 2>&1 | tail -5`
Expected: green (known pre-existing exception: `test_retrain_dl_experts_shell.py` reds locally under Mac `/bin/bash` 3.2 — identical at main base; CI's modern bash is authoritative).

- [ ] **Step 4: Commit**

```bash
git -C /Users/dro/rice/sibyl-p1c1-noise add -A
git -C /Users/dro/rice/sibyl-p1c1-noise commit -m "docs: P1c.1 digest + transition-gated recurrence sync"
```

---

## Post-plan (controller, not a task)

Whole-branch review (opus) → push → PR → **7-leg panel review of the PR diff** (operator-mandated) → adjudicate findings against source → CI green → `just safe-merge` → gmk deploy: `git pull` (verify HEAD sha), `uv run alembic upgrade head` (migration 058), `sudo cp` digest units + `systemctl daemon-reload && systemctl enable --now sibyl-incident-digest.timer`, `systemd-analyze calendar '*-*-* 09:00:00 America/New_York'`, restart alert-emitting daemons (post-merge hook handles), restart `sibyl-slack-app.service` (snooze fix lives in its process). Rollout note from spec §3.4: escalations within one window of deploy are delayed, not lost.
