# W2 — Halt panel split-brain deep-dive

**Date**: 2026-05-14
**Workstream**: 2 of 8 (audit plan: `.claude/plans/vast-sniffing-hickey.md`)
**Anchor evidence**: `/api/portal/halts/active` returning `reason=auto_halt, halted_at=null` on prod gmk at 17:41 UTC while `sibyl_events` already has 5 `event_type='trip'` rows from the last 7d.

---

## 1. Summary

**Bug**: PR #71 (`bcdc3f76`) wired the kill-switch trip write path into PG `sibyl_events` (`channel='kill_switch', event_type='trip'`) and the audit JSONL — but the read path that powers `/api/portal/halts/active` was never re-pointed. `list_active_halts` still reads only (a) the manual-halt `.halted` sidecar files and (b) paper-state `kill_switch.triggered` bool. Auto-trips synthesize `reason='auto_halt'` because paper-state's `KillSwitch.snapshot_state()` does NOT persist the reason — by design, since the durable record was supposed to live in `sibyl_events`. The halt panel just never joined the two.

**Recommended fix**: **Option A — join the latest `sibyl_events` trip row in `list_active_halts`.** The write substrate already works; we need ~30 LOC of read-side glue plus a fallback to current paper-state-only behaviour when PG is unreachable. The `.halted` sidecar path stays the manual-halt mechanism; we don't dual-write.

**Scope**: 2 files (`decision_support.py`, `portal_routes.py`) + 1 new integration test fixture. Touches no write paths. The existing `test_trip_writes_halt_file` xfail in `test_kill_switch_recovery.py` stays xfail (it tests a *different* design — Option B). One new test case proves the read-side join is correct.

---

## 2. Reproduction

### 2.1 Live-state evidence (gmk, 2026-05-14 17:41 UTC)

| Source | State |
|---|---|
| `/api/portal/halts/active` → 4 halts | `[Economics, Crypto, NHL, MLB]` all `{reason: "auto_halt", halted_at: null, layer: "KillSwitch", age_s: 9..55}` |
| Recovery checklist on each | Literally: `"... no .halted file means reason wasn't persisted"` |
| `/api/portal/risk-gates` | All 7 layers `currently_tripped=false, trips_recent=0` for ALL domains |
| `sibyl_events` last 7d | `settlement=77, trip=5, festina.run_completed=1` |
| `sibyl_events` ILIKE `%kill%` OR `%halt%` | 0 rows — confirms event_type='trip' is the only key |
| `data/kill_switches/*.halted` | empty (no manual halts active) |

**Interpretation**: The 4 halts come from paper-state JSON's `kill_switch.triggered=true` flags that the running trader trip-recovers from but never auto-clears in the checkpoint. The PG trip rows from the last 7d *are* persisted (PR #71 working) — the dashboard simply doesn't query them. Recovery-checklist text is hard-coded `_RECOVERY_HINTS["auto_halt"]` (`decision_support.py:124–131`) telling the operator the reason "wasn't persisted" — which is now FALSE since 2026-05-13.

### 2.2 Fixture pseudocode for `tests/integration/risk/test_halt_panel_split_brain.py`

Mirrors the existing `isolated_data_dir` fixture in `test_kill_switch_recovery.py`. New file because the existing test's `xfail` row tests a different design (Option B); we want a separate file that asserts Option A's contract.

```python
# tests/integration/risk/test_halt_panel_split_brain.py
"""Halt panel reads kill-switch trip reason from sibyl_events.

Closes the 2026-05-14 W2 split-brain finding: PR #71's write path landed
but the /api/portal/halts/active read path never joined the persisted
event. After the fix, a paper-state with kill_switch.triggered=true PLUS
a matching sibyl_events trip row should surface with the real reason,
not "auto_halt".
"""
from __future__ import annotations
from pathlib import Path
import json
import pytest
from sibyl.monitoring.decision_support import list_active_halts

pytestmark = pytest.mark.integration


@pytest.fixture
def isolated_data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path))
    (tmp_path / "kill_switches").mkdir()
    return tmp_path


def test_halt_panel_reads_trip_reason_from_sibyl_events(
    isolated_data_dir: Path,
    sibyl_events_table,  # existing PG integration fixture, see tests/integration/conftest.py
):
    # 1. Simulate paper-state with kill_switch.triggered=true (auto-halt)
    paper_states = [{
        "label": "crypto",
        "domain": "crypto",
        "kill_switch_active": True,
        "state_age_s": 42,
    }]

    # 2. Insert a sibyl_events row matching the prod 2026-05-14 shape
    sibyl_events_table.insert(
        channel="kill_switch",
        event_type="trip",
        domain="crypto",
        payload={
            "reason": "daily_loss_exceeded",
            "value": 0.15,
            "threshold": 0.10,
            "equity_at_trigger_cents": 85_000,
            "peak_equity_cents": 100_000,
            "trace_id": "abc123",
        },
    )

    halts = list_active_halts(paper_states=paper_states)
    assert len(halts) == 1
    h = halts[0]
    # The crux: after the fix, the panel surfaces the real reason
    assert h.reason == "daily_loss_exceeded"
    assert h.halt_type == "auto"
    assert h.layer == "KillSwitch"
    assert h.threshold == 0.10
    assert h.current_value == 0.15
    assert h.exceeded_pct == pytest.approx(50.0)  # 100 * (0.15/0.10 - 1)
    # Recovery checklist is now the daily_loss one, not the auto_halt fallback
    checklist = " ".join(h.recovery_checklist)
    assert "wait for daily PnL to reset" in checklist
```

The fixture `sibyl_events_table` is already present in `tests/integration/conftest.py` for the May 13 audit's integration backbone (used by `test_pg_event_bus.py`). Without the fix, the assertion `h.reason == "daily_loss_exceeded"` fails — actual is `"auto_halt"`.

---

## 3. Read-path trace

### 3.1 Route handler

`src/sibyl/monitoring/portal_routes.py:2265–2293`:

```python
@router.get("/api/portal/halts/active")
async def api_portal_halts_active(_role: Role = require_role(Role.ANALYST)) -> dict[str, Any]:
    from sibyl.monitoring.decision_support import list_active_halts
    try:
        paper_states = reader.read_paper_states()
        halts = [c.to_dict() for c in list_active_halts(paper_states=paper_states)]
    except Exception as exc:
        logger.warning("halts/active read failed: %s", exc)
        halts = []
    return {"halts": halts, "count": len(halts)}
```

Data sources consulted: **two**.
1. `reader.read_paper_states()` → `DashboardDataReader.read_paper_states` at `src/sibyl/monitoring/ops_dashboard.py:202–262`, which reads `data/paper_*_state.json` files; `_inject_state_extras` (lines 248–262) derives `kill_switch_active = bool(ks.get("triggered") or ks.get("active") or ks.get("killed"))`.
2. `list_active_halts(paper_states=...)` at `src/sibyl/monitoring/decision_support.py:177–252`, which also reads `data/kill_switches/*.halted` files.

### 3.2 `list_active_halts` body

`src/sibyl/monitoring/decision_support.py:177–252`. Two merge sources, **halt-file precedence**:

| Source | Lines | Provides |
|---|---|---|
| `data/kill_switches/{strategy}.halted` JSON | 206–227 | `strategy, halted_at, reason, cleared_at` (real reason because `halt_file()` wrote it) |
| Paper state with `kill_switch_active=True` | 230–251 | `strategy` only — synthesizes `reason="auto_halt"` because paper-state file has NO reason field |

### 3.3 `_RECOVERY_HINTS` mapping (the "no .halted file" string)

`src/sibyl/monitoring/decision_support.py:124–131` — the recovery_checklist text the user flagged is hard-coded here:

```python
"auto_halt": [
    "look up most recent KILL_SWITCH event in audit trail for the trigger reason",
    "review paper state for daily_loss / drawdown / consecutive_errors patterns",
    "operator clear via Settings once cause understood — "
    "no .halted file means reason wasn't persisted",
],
```

This text is a *postmortem-era TODO note in disguise*: the comment in the docstring (lines 192–194) literally says "Reason is '(unknown — auto-halt)' since the paper state file doesn't persist the trigger reason" — written before PR #71 landed.

### 3.4 What the read path does NOT consult

- `sibyl_events` table — never queried by the halts route or its callees.
- `data/audit/trading_audit.jsonl` `KILL_SWITCH` rows — only consulted by `/api/portal/risk-gates` (different panel) and `/api/portal/audit-trail/recent`.
- `KillSwitch.snapshot_state()`'s in-memory `_trigger_event` — the live engine is in a separate process; the dashboard can't reach into its memory.

---

## 4. Write-path trace

### 4.1 PR #71 evidence

Commit `bcdc3f76` (PR #71), title `feat(traceability): wire KillSwitch trips + settlement trace_id into the event substrate`. Body asserts:

> 1. PG sibyl_events via PgEventBus.publish_kill_switch — new method, channel="kill_switch", event_type="trip", payload includes reason, value, threshold, equity_at_trigger_cents, peak_equity_cents, positions_open, orders_open, domain, and (when available) trace_id from contextvars.

### 4.2 `KillSwitch._trigger` → `_persist_trip`

`src/sibyl/risk/kill_switch.py:554–675`:
- `_trigger` (554) sets `self._triggered = True` and stores the `KillSwitchEvent`.
- Calls `self._persist_trip(event, reason=, value=, threshold=)` at line 590.
- `_persist_trip` (600–675) writes to TWO durable stores:
  - `self._audit_trail.log_kill_switch(...)` → `data/audit/trading_audit.jsonl` (`audit_trail.py:248–293`, writes both `KILL_SWITCH` and companion `RISK_CHECK` rows).
  - `self._event_bus.publish_kill_switch(...)` → PG `sibyl_events`.

### 4.3 `PgEventBus.publish_kill_switch`

`src/sibyl/learning/pg_event_bus.py:164–204`:

```python
payload = {
    "reason": reason,
    "value": value,
    "threshold": threshold,
    "equity_at_trigger_cents": equity_at_trigger_cents,
    "peak_equity_cents": peak_equity_cents,
    "positions_open": positions_open,
    "orders_open": orders_open,
}
if trace_id:
    payload["trace_id"] = trace_id
self._persist_event("kill_switch", "trip", domain, payload)
```

Schema (`migrations/versions/003_registries_and_state.py:271–280`):
```sql
CREATE TABLE sibyl_events (
    id           BIGSERIAL PRIMARY KEY,
    channel      VARCHAR(40),     -- 'kill_switch'
    event_type   VARCHAR(60),     -- 'trip'
    domain       VARCHAR(30),     -- 'crypto' | 'nhl' | ...
    payload      JSONB,           -- {reason, value, threshold, equity_*, positions_open, orders_open, trace_id}
    created_at   TIMESTAMPTZ DEFAULT now(),  -- this is the halted_at
    producer_id  VARCHAR(80)
);
```

### 4.4 Paper-state write path (sibling, NOT what dashboard needs)

`KillSwitch.snapshot_state()` at `kill_switch.py:475–489` emits `{triggered, peak_equity_cents, current_equity_cents, day_start_equity_cents, current_day, consecutive_errors}` — **no reason, no halted_at, no threshold**. This dict gets piggy-backed onto the PnL checkpoint by `PnLTracker.save_checkpoint(... kill_switch_state=...)` (`pnl_tracker.py:419–482`). The dashboard reads that paper-state JSON via `DashboardDataReader.read_paper_states` and derives only `kill_switch_active: bool` from `triggered or active or killed`.

### 4.5 `.halted` file write path (different mechanism)

`src/sibyl/monitoring/strategy_kill_switch.py:137–156` — `halt_file(strategy, reason)`. Only called by **manual halt paths**: `monitoring/slack_app.py:479` (chat-ops `/halt`) and indirectly via `strategy_kill_switch.py:293` (`apply_strategy_kill_switches` in the auto-disarmer). The in-engine `KillSwitch._trigger` does **not** call this — by design, because PR #71's intent was to make `sibyl_events` the durable record.

---

## 5. Schema gap matrix

| Dashboard-needed field | paper-state | `sibyl_events` row | `.halted` file | Proposed source (Option A) |
|---|---|---|---|---|
| `strategy` (domain key) | label/domain | `domain` column | `strategy` key | Paper-state (already wired) |
| `halted: bool` | `kill_switch_active` derived | implied by row existence | implied by file existence | Paper-state (already wired) |
| `halt_type` ("auto"/"manual") | inferable | inferable from channel | always "manual" | Derive from reason (already wired) |
| `reason` | **MISSING** | `payload.reason` ✅ | `reason` key | `sibyl_events.payload.reason` |
| `layer` | n/a | always "KillSwitch" | derived | Hard-coded "KillSwitch" |
| `halted_at` | mtime proxy only | `created_at` ✅ | `halted_at` key | `sibyl_events.created_at` |
| `age_s` | from mtime | from `now - created_at` | from `halted_at` | Computed from `created_at` |
| `halted_by` (operator) | n/a | n/a | parsed from reason string | n/a for auto-trips |
| `threshold` | **MISSING** | `payload.threshold` ✅ | n/a | `sibyl_events.payload.threshold` |
| `current_value` | **MISSING** | `payload.value` ✅ | n/a | `sibyl_events.payload.value` |
| `exceeded_pct` | **MISSING** | derivable | n/a | Computed: `100 * (value/threshold - 1)` |
| `trace_id` | **MISSING** | `payload.trace_id` ✅ | n/a | `sibyl_events.payload.trace_id` |
| `recovery_checklist` | n/a | n/a | n/a | `_RECOVERY_HINTS[reason_key]` (already wired, just needs the correct reason key) |

**Three rows turn from "MISSING" to populated** with Option A and no schema changes: `threshold`, `current_value`, `exceeded_pct`. Plus `trace_id` — a brand-new field exposed to the dashboard, which gives operators a copy-pasteable trace ID to grep against `trades.jsonl`.

---

## 6. Fix proposals

### 6.1 Option A — join `sibyl_events` latest trip

**Write path**: unchanged. PR #71 already lands the row.
**Read path**: new helper that pulls the latest `event_type='trip'` row per domain and enriches each `HaltContext`. Soft-fail: if PG is unreachable, fall back to today's behaviour (synthesized `auto_halt`).

```python
# decision_support.py — new helper, ~25 LOC

def _fetch_latest_trips_from_pg(domains: list[str]) -> dict[str, dict]:
    """Return {domain: {reason, threshold, value, halted_at, trace_id, ...}}.

    Best-effort: empty dict if PG is unreachable. The halts panel
    must never 500 on a transient PG hiccup.
    """
    try:
        from sibyl.db import SibylDatabase
        db = SibylDatabase()
        with db.connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT DISTINCT ON (domain)
                    domain, payload, created_at
                FROM sibyl_events
                WHERE channel = 'kill_switch'
                  AND event_type = 'trip'
                  AND domain = ANY(%s)
                ORDER BY domain, created_at DESC
                """,
                (domains,),
            )
            out: dict[str, dict] = {}
            for domain, payload, created_at in cur.fetchall():
                if isinstance(payload, str):
                    payload = json.loads(payload)
                payload["halted_at"] = created_at.isoformat()
                out[domain] = payload
            return out
    except Exception as exc:
        logger.warning("decision_support: PG trip lookup failed: %s", exc)
        return {}
```

Then in the paper-state branch of `list_active_halts` (decision_support.py:230–251), look up the matching trip and pass it through `_build_halt_context`:

```python
# After line 229, before the for-loop, build the lookup:
tripped_domains = [
    ps.get("domain") or ps.get("label") or "?"
    for ps in (paper_states or [])
    if ps.get("kill_switch_active")
]
pg_trips = _fetch_latest_trips_from_pg(tripped_domains) if tripped_domains else {}

# Replace the auto_halt synthesis (lines 244–250) with:
trip = pg_trips.get(strategy)
if trip:
    reason = trip.get("reason", "auto_halt")
    halted_at = trip.get("halted_at")
    age_s = _parse_age(halted_at, now)
    out.append(_build_halt_context(
        strategy=strategy,
        reason=reason,
        halted_at=halted_at,
        age_s=age_s,
        threshold=trip.get("threshold"),
        current_value=trip.get("value"),
        trace_id=trip.get("trace_id"),
    ))
else:
    out.append(_build_halt_context(strategy=strategy, reason="auto_halt", halted_at=None, age_s=age_s))
```

`_build_halt_context` needs new optional kwargs: `threshold`, `current_value`, `trace_id`. Compute `exceeded_pct = 100 * (current_value/threshold - 1)` when both are present. `trace_id` slots into `detail["trace_id"]` (the dataclass already has a free-form detail dict).

**Pros**:
- Write path is untouched — PR #71's substrate is the right substrate.
- Trace-ID propagation to the dashboard comes free.
- Reuses the durable PG store both halves of the system already agree on.
- Soft-fail keeps the panel working when PG is down (degrades to current behaviour).

**Cons**:
- One extra PG query per `/api/portal/halts/active` call (rare endpoint, cheap query, indexed on `(channel, event_type, domain, created_at)`).
- `sibyl_events` retention policy could roll old trip reasons out (currently none — table is append-only, but the May 13 audit flagged the lack of a retention job; if one lands, the join becomes time-bounded).

### 6.2 Option B — write a `.halted` sidecar in `KillSwitch._trigger`

**Write path**: add `strategy_kill_switch.halt_file(domain, reason_payload)` call to `KillSwitch._persist_trip`. Reset path: `KillSwitch.reset()` calls `strategy_kill_switch.clear_halt(domain, ...)`.
**Read path**: no change — the existing source-1 branch of `list_active_halts` already reads `.halted` files.

```python
# kill_switch.py:_persist_trip, after the event_bus block (~line 675)

if self._domain:
    try:
        from sibyl.monitoring.strategy_kill_switch import halt_file as _hf
        # Encode reason + numerics so the panel has threshold/value/exceeded_pct
        encoded = (
            f"{reason}|threshold={threshold:.4f}|value={value:.4f}"
            f"|equity={event.equity_at_trigger_cents}|trace_id={trace_id or ''}"
        )
        _hf(self._domain, encoded)
    except Exception:
        logger.warning("KillSwitch: halt_file write failed", exc_info=True)
```

The reset path needs symmetric tear-down at `kill_switch.py:417–427`:

```python
def reset(self, reason: str = "operator_cleared") -> None:
    ...
    if self._domain:
        try:
            from sibyl.monitoring.strategy_kill_switch import clear_halt
            clear_halt(self._domain, reason)
        except Exception:
            logger.warning("KillSwitch: clear_halt failed", exc_info=True)
```

**Pros**:
- Matches the recovery_checklist's documented design ("no .halted file means reason wasn't persisted").
- Read path needs zero changes — `list_active_halts` source 1 already handles `.halted` files correctly.
- No PG dependency for the dashboard read.
- File co-located with paper-state on disk.

**Cons**:
- Dual write to PG + file is a consistency footgun: a partial failure (PG succeeds, file fails or vice versa) leaves the two views split-brained again, just shifted.
- Encoding `threshold/value/trace_id` into the reason string is hacky (or we extend the halt-file JSON schema, which is a bigger blast radius).
- Doesn't leverage the PG event-bus substrate PR #71 already built — duplicates a write path.
- Locking: two writers (the live engine's `KillSwitch._trigger` and `strategy_kill_switch.apply_strategy_kill_switches`) may race on the same `{domain}.halted` filename.
- The `xfail` test `test_trip_writes_halt_file` at `test_kill_switch_recovery.py:212–215` is the explicit expression of Option B — but the docstring "this test is XFAIL for the missing halves so it documents the gap" was written before PR #71, when neither read nor write was wired. PR #71 chose the PG path; making Option B work would partially un-do that decision.

---

## 7. Recommendation: **Option A**

**Why**: PR #71 is the canonical write path — it already lands, every prod trip from the last 7d is in `sibyl_events`. Option A finishes the job by adding the read-side join (~25–30 LOC) and gets us **two bonus wins**: (1) `threshold/current_value/exceeded_pct` populated for the first time, and (2) `trace_id` exposed to the dashboard, closing the May 13 audit's "trace-ID chain breaks at the PG event bus" finding. Option B re-introduces a dual-write footgun for the price of a slightly thinner read path.

### 7.1 Files to change

| File | Change | ~LOC |
|---|---|---|
| `src/sibyl/monitoring/decision_support.py` | Add `_fetch_latest_trips_from_pg`; rewrite paper-state branch of `list_active_halts`; add 3 optional kwargs to `_build_halt_context`; compute `exceeded_pct` | ~50 |
| `src/sibyl/monitoring/portal_routes.py` | None — the route already calls `list_active_halts` and renders `to_dict()`. | 0 |
| `src/sibyl/monitoring/decision_support.py` (`_RECOVERY_HINTS`) | Either delete the stale "no .halted file means reason wasn't persisted" line OR keep it as a fallback only for the genuinely-orphaned case (paper-state triggered + no matching PG row). | ~5 |
| `tests/integration/risk/test_halt_panel_split_brain.py` | New file, ~80 LOC (fixture above + a "PG unreachable" soft-fail test) | ~80 |
| `docs/audits/2026-05-14/02-halt-panel-split-brain.md` | This doc — already written | — |

Total: **2 source files** (decision_support.py only — portal_routes.py is unchanged), **1 new test file**, ~130 LOC net.

### 7.2 Pseudocode summary (concrete)

```python
def list_active_halts(*, paper_states=None) -> list[HaltContext]:
    halt_dir = _halt_dir()
    now = datetime.now(UTC)
    out: list[HaltContext] = []
    seen: set[str] = set()

    # Source 1: halt files (unchanged — manual halts)
    if halt_dir.is_dir():
        for f in sorted(halt_dir.glob("*.halted")):
            ...  # unchanged

    # Pre-fetch the latest trip per domain that has kill_switch_active
    tripped = [
        (ps.get("domain") or ps.get("label") or "?")
        for ps in (paper_states or [])
        if ps.get("kill_switch_active") and (ps.get("domain") or ps.get("label")) not in seen
    ]
    pg_trips: dict[str, dict] = _fetch_latest_trips_from_pg(tripped)

    # Source 2: paper states + PG join
    for ps in paper_states or []:
        if not ps.get("kill_switch_active"):
            continue
        strategy = ps.get("label") or ps.get("domain") or "?"
        if strategy in seen:
            continue
        trip = pg_trips.get(strategy)
        if trip:
            out.append(_build_halt_context(
                strategy=strategy,
                reason=trip.get("reason", "auto_halt"),
                halted_at=trip.get("halted_at"),
                age_s=_parse_age(trip.get("halted_at"), now),
                threshold=trip.get("threshold"),
                current_value=trip.get("value"),
                trace_id=trip.get("trace_id"),
            ))
        else:
            # Genuine orphan — paper-state says tripped, no PG row.
            # Possible in destructor-path trips before PR #71, or with PG down.
            age_s = int(ps["state_age_s"]) if isinstance(ps.get("state_age_s"), (int, float)) else None
            out.append(_build_halt_context(
                strategy=strategy, reason="auto_halt", halted_at=None, age_s=age_s,
            ))
    return out
```

---

## 8. Integration test impact

### 8.1 Existing tests

| Test | File | Today | After Option A |
|---|---|---|---|
| `test_kill_switch_trip_triggers_state` | `test_kill_switch_recovery.py:48` | pass | unchanged pass |
| `test_trip_writes_audit_row` | `:92` | pass | unchanged pass |
| `test_trip_persistence_failures_dont_propagate` | `:153` | pass | unchanged pass |
| `test_late_bound_persistence_via_setters` | `:181` | pass | unchanged pass |
| `test_trip_writes_halt_file` | `:212` | **xfail** | stays **xfail** (Option B contract — explicitly not what Option A delivers) |
| `test_dashboard_surfaces_paper_state_halts` | `:218` | pass | needs update — the "no .halted file" string assertion at `:246` becomes wrong; should assert it appears only when there's no matching PG row. Better: change to assert the new reason path. |

The xfail row at line 212 is **Option B's contract** ("`_trigger()` should write a `.halted` file"). Option A doesn't make this xpass. If we want it green, either (a) delete the test (Option A supersedes Option B's design) or (b) mark it `pytest.mark.skip(reason="superseded by sibyl_events read-join — see 2026-05-14/02-halt-panel-split-brain.md")`.

### 8.2 New tests to add

In `tests/integration/risk/test_halt_panel_split_brain.py`:

1. `test_halt_panel_reads_trip_reason_from_sibyl_events` — the fixture in §2.2. **Fails today, passes after fix.**
2. `test_halt_panel_falls_back_to_auto_halt_when_no_pg_row` — paper-state triggered, no `sibyl_events` row; assert `reason="auto_halt"`. **Passes today and after fix.**
3. `test_halt_panel_degrades_when_pg_unreachable` — monkeypatch `_fetch_latest_trips_from_pg` to throw; assert the panel still returns the (degraded) halt list. **Passes after fix.**
4. `test_halt_panel_surfaces_threshold_current_value_trace_id` — assert the new fields land in the response payload (covers `_build_halt_context`'s new kwargs). **Passes after fix.**

### 8.3 Doc updates downstream

- `monitoring/README.md` line 278 — update the `decision_support.py` description to reflect the three-source merge (halt-files + paper-state + PG events).
- `_RECOVERY_HINTS["auto_halt"]` — soften the "no .halted file means reason wasn't persisted" line to reflect that this checklist now only fires in the genuine-orphan case (PG row missing).

---

## 9. Open questions for synthesis (W8)

1. Should `auto_halt` checklist text be deleted entirely once Option A lands? It's a vestigial postmortem note; with PR #71 + Option A, the orphan case is the exception, not the rule.
2. The currently-stuck 4 halts on prod: a one-shot operator `/clear` will reset them (`clear_halt` in `strategy_kill_switch.py:159–219` handles both halt-files and paper-state). Should W8 include this as an operator action item, or is it self-resolving once Option A merges (since `kill_switch_active` will surface with a real reason and the operator will trust the panel again)?
3. Does the `sibyl_events` retention story (flagged in May 13 audit) need to be re-scoped now that the halts panel depends on a join? Suggest: keep `kill_switch` channel rows for ≥90d.
