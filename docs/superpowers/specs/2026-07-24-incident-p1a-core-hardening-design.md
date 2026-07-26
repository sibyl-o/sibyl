# Spec: P1a — Incident Core Hardening ("make it real")

**Date:** 2026-07-24
**Status:** Draft (design; pending review)
**Parent arc:** `2026-07-24-slack-github-incident-triage-design.md` (P1 sub-phase a)
**Builds on:** P0 (draft PR #1467, flag-gated off)

---

## 1. Context

P0 shipped the incident dedup core in dry-run, but the whole-branch review + expert panel found it soaks only *half* the state machine: the policy layer keys on webhook `event_type` **constants**, yet P0 wired only `AlertManager` (prose titles, no metadata), so **inhibition and recovery/auto-close are unreachable on the live path** — and the coalesce window is an amnesic in-memory map, and the load-bearing `ON CONFLICT` upsert was only ever exercised against an in-memory fake store, never real Postgres.

P1a closes those gaps so the incident core is **production-grade and fully shadow-soakable** — still writing NOTHING external (GitHub projection is P1b). It is the panel's **hard gate**: durable coalesce + real-PG proof must land before any external write.

## 2. Goals / Non-goals

**Goals**
- Inhibition + recovery/auto-close **actually fire** on the live path (real `event_type` source).
- The same fault arriving via **either** alert stack has its **policy vocabulary aligned** via `active_incident(event_type, domain)`, making inhibition/recovery **reachable** across stacks (though residual split-brain remains for message-different emissions — P1b).
- Coalescing is **durable** (survives restart; coordinates across instances/processes).
- Flipping `SIBYL_INCIDENTS_ENABLED=1` never adds unbounded latency to the alert path.
- The `ON CONFLICT`/partial-index/`xmax` behavior is proven against **real Postgres**, not a fake store.

**Non-goals (P1a)**
- No GitHub writes (P1b). Projector stays dry-run.
- No Slack notice/approvals (P1c), no off-box self-health (P1d).
- No new event types / no producer changes beyond the canonicalization in §5.2.

## 3. Decisions (settled by the panel / arc spec)

| # | Decision |
|---|---|
| A | Real `event_type` source = **wire the webhook stack** (all `WebhookNotifier.from_env()` notifiers), NOT a fragile title-parsing map. |
| B | Overlapping `AlertManager` convenience methods get an **explicit** `event_type` in metadata (canonicalization), so both stacks speak the **policy vocabulary** for inhibition/recovery (`active_incident(event_type, domain)` keys), making those gates **reachable**. |
| C | Durable coalesce = a `last_projected_at` column on `incidents` + an **atomic claim-slot UPDATE** (cross-process safe), replacing the in-memory map. |
| D | Bounded PG reachability check in `build_ingress` before returning a wired ingress (flag-on + PG-down ⇒ no-op wiring, not a slow alert path). |
| E | Add `@pytest.mark.integration` tests against real Postgres: concurrent `record()`, and an end-to-end inhibition assertion. |

## 4. Non-goal reminder: still dry-run

The projector remains `DryRunProjector` (log-only). What changes is that the dry-run soak now exercises the **full** state machine (dedup **and** inhibition **and** recovery/close), because the real `event_type` source + durable coalesce make those paths reachable. That is exactly the evidence P0 could not produce.

## 5. Design

### 5.1 Wire the webhook stack via a process singleton (Decision A)

There is no central `WebhookNotifier` — ~34 call sites each do `WebhookNotifier.from_env()`. Rather than edit 34 sites, `from_env()` **auto-attaches** a process-level singleton ingress:

- New `incident_hook.get_ingress()` — builds once (flag-gated + bounded PG check, §5.4), caches a module singleton, returns it (or `None`).
- `WebhookNotifier.from_env()` calls `get_ingress()` and, if non-None, passes `incident_hook=ingress.webhook_hook`. Zero per-site edits; flag-off ⇒ `None` ⇒ inert.
- Multiple notifiers in one process now share **one** ingress; multiple processes coordinate via the PG coalesce column (§5.3), so a per-instance in-memory window is no longer the only guard.

The P0 factory wiring of `AlertManager` switches to the **same** singleton (`get_ingress().alert_hook`), so both stacks share one ingress.

### 5.2 Cross-stack canonicalization (Decision B)

Both stacks now feed ingress. The overlapping `AlertManager` convenience methods must declare an explicit `event_type` so the same fault's **policy vocabulary is aligned** with the webhook stack rather than opening a title-keyed duplicate. Alignment means inhibition/recovery gates can key off `active_incident(event_type, domain)` and reach both stacks:

| Convenience method | `event_type` to stamp in metadata |
|---|---|
| `alert_kill_switch` | `kill_switch` |
| `alert_drawdown_warning` | `drawdown` |
| `alert_risk_breach` | `risk_breach` |
| `alert_fill` | *(none — INFO, not actionable, ignored)* |

`ingress.alert_hook` already reads `event_type = metadata.get("event_type", title)`, so stamping the metadata is sufficient — no adapter parsing. Free-title `AlertManager` callers with no webhook equivalent (e.g. `"Calibration Drift"`, `"Data Anomaly"`) stay title-keyed: they're distinct incidents, and dedup still works within the stack.

**Residual latent split-brain:** if the same fault is emitted by both AlertManager AND the webhook stack with **different templated messages**, the full signature (event_type | domain | entity | templated_message) will differ → two incident rows. Collapsing those requires canonicalizing the message/scope itself — deferred to P1b.

**Recovery pairing note:** `RECOVERY_PAIRS` today apply only to `paper_daemon_down`. The three canonicalized events (`kill_switch`, `drawdown`, `risk_breach`) have no recovery pairs — canonicalization enables **inhibition** for these events (the policy gates that matter); recovery/auto-close is inapplicable to them.

### 5.3 Durable coalesce (Decision C)

Migration `057` adds `last_projected_at TIMESTAMPTZ` to `incidents`. Ingress replaces the in-memory `_last_projected` map with an **atomic claim-slot** on the store:

```sql
-- IncidentStore.claim_projection_slot(incident_id, window_seconds) -> bool
UPDATE incidents SET last_projected_at = now()
WHERE id = %s
  AND (last_projected_at IS NULL
       OR last_projected_at < now() - (%s * interval '1 second'))
RETURNING id
```

Returns a row ⇒ this caller won the slot (project); no row ⇒ coalesced. Atomic + cross-process safe (two racing workers can't both project). On a NEW incident the `record()` upsert sets `last_projected_at = now()` and projects `open` unconditionally; on recurrence, ingress calls `claim_projection_slot`. Survives restart (state is the row, not memory).

### 5.4 Bounded connect before flag-on (Decision D)

`get_ingress()`: after the flag check, do a **bounded** PG reachability probe (a direct `psycopg2.connect(..., connect_timeout=3)` + `SELECT 1`, closed immediately). On failure → log + return `None` (no-op wiring). This ensures flag-on + PG-down degrades to inert instead of paying a lazy pool connect-timeout on the alert-path tail. Cached: probe once at singleton-build; a later PG outage is still swallowed fail-soft by the hook wrappers (unchanged from P0).

### 5.5 Real-PG integration tests (Decision E)

New `tests/integration/monitoring/test_incident_store_pg.py` (`@pytest.mark.integration`, needs the dev DB + migration `057`):
- **Concurrent record:** N threads call `record()` with the same signature against real PG; assert exactly one row, `occurrence_count == N`, exactly one `inserted=True`. Proves the partial-index/`xmax` contract the storm test faked.
- **`claim_projection_slot` atomicity:** two concurrent claims within the window → exactly one wins.
- **Recovery→close→reopen (D4):** record → schedule_close → close(auto_resolved) → re-record ⇒ reopen path; record → close(operator_resolved) → re-record ⇒ new row.
- **End-to-end inhibition:** drive `ingress.webhook_hook("kill_switch", …)` then `("risk_breach", …)` against real PG; assert the risk_breach is inhibited (no row / inhibited marker). Proves the seam is closed with real `event_type`s.

## 6. Tasks (preview — full plan in writing-plans)

1. Migration `057` — `last_projected_at` column (+ chain test + round-trip).
2. `IncidentStore.claim_projection_slot` (mocked unit tests).
3. Ingress: swap in-memory coalesce → `claim_projection_slot`; keep the fail-soft/ordering behavior (unit tests updated).
4. `incident_hook.get_ingress()` singleton + bounded PG probe; `from_env()` auto-attach; factory → singleton (unit tests; flag-off inertness preserved).
5. AlertManager convenience-method `event_type` canonicalization (unit tests: the 3 overlaps stamp event_type; free-title callers unchanged).
6. Real-PG integration test suite (§5.5).
7. Coverage-inventory + docs update: AlertManager path is now event_type-canonicalized for the overlaps; soak validates the full state machine.

## 7. Testing

- Unit (mocked DB) for tasks 1–5, mirroring P0's `fake_db` convention; run `uv run pytest tests/unit/monitoring/ -q`.
- Integration (`@pytest.mark.integration`, real dev DB) for task 6; run `uv run pytest -m integration tests/integration/monitoring/ -q`.
- `just pre-push` green (incl. `ruff format --check` + `mypy` — the two gates P0's per-task work initially missed).

## 8. Open items / risks

- **Singleton lifecycle:** `get_ingress()` caches per-process. Confirm no import-time side effect (build is lazy, on first `from_env()`), and that tests can reset the singleton (add a `reset_ingress()` test hook mirroring `chat_ops` `reset_listener`).
- **Still no external writes:** P1a keeps the projector dry-run; P1b turns on GitHub. The durable-coalesce column is used by the dry-run projector now so it's proven before P1b relies on it.
- **P1b cutover (carried):** when P1b's real projection attaches GitHub issue numbers, the P0-era dry-run rows should be truncated/closed first (signature space unchanged in P1a, so no re-key here — the re-key risk is retired by wiring event_type NOW rather than at P1b).

## 9. References

- Panel gate + whole-branch finding: `project_slack_incident_devops_2026-07-24` memory; P0 PR #1467.
- Arc spec: `2026-07-24-slack-github-incident-triage-design.md`.
