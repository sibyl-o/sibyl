# Spec: Sweep-Only GitHub-Issue Creation (closes the ingress-vs-sweep race)

**Date:** 2026-07-26
**Status:** Draft (design; pending panel + operator review)
**Parent arc:** `2026-07-24-slack-github-incident-triage-design.md` — P1b follow-on
**Builds on:** P0 (#1467), P1a (#1474), P1b (#1475) — all merged to `main`

---

## 1. Context

P1b shipped the real GitHub-Issue projection: `ensure_issue()` is the single chokepoint that creates/adopts/reopens issues, gated crash-safe by adopt-by-`<!-- sig:HASH -->`-marker. P1b's own whole-branch review and a 6/7-leg expert panel both surfaced (and explicitly deemed "important but acceptable for a flag-gated soak") one residual race:

`ensure_issue()` is called from **two independent places**:
1. The live alert-dispatch path — `IncidentIngress` → `GitHubProjector._project()` on the `open` and `recurrence` actions, invoked synchronously in-process the instant a new/recurring incident is recorded.
2. `run_reconcile()`'s create/adopt phase, invoked from a separate OS process (`scripts/incident_sweep.py`) on a 10-minute systemd timer, single-flighted by an `fcntl.flock` held for the whole sweep run.

Both call sites can observe `gh_issue_number IS NULL` for the same incident row, both can snapshot `list_open_incident_issues()` before either has created (so the adopt-by-marker step finds nothing for either), and both can then call `client.create_issue(...)` — producing **two GitHub issues for one incident row**. Whichever writer's `set_gh_issue_number` commits last "wins" that number; the other issue becomes a permanently orphaned open ticket (still carrying the `incident` label and the correct `<!-- sig -->` marker, but with no PG row pointing at it, so no reconcile phase ever closes it).

This is the last item gating `SIBYL_INCIDENTS_GITHUB=1` (real writes). Everything else — the dry-run soak (`SIBYL_INCIDENTS_ENABLED=1`) — is live and recording correctly on `main`/gmk today.

## 2. Goals / Non-goals

**Goals**
- Eliminate the ingress-vs-sweep concurrent-create race **by construction** — no new lock, sentinel, or reclaim mechanism.
- Preserve instant adoption and instant D4-reopen on the live path (only raw creation of a brand-new ticket moves to the sweep).
- Zero behavior change for every existing caller/test that doesn't opt into the new restriction (backward-compatible default).

**Non-goals**
- Instant GitHub-ticket creation for a brand-new incident. Operator-confirmed acceptable: today's baseline is these alerts going **completely unnoticed** on Telegram, so a ≤10-minute delay (`OnUnitActiveSec=10min`) to first-ticket-appearance is a large improvement over the status quo, not a regression.
- Orphan-GC for issues already duplicated before this fix ships (none exist yet — `SIBYL_INCIDENTS_GITHUB` has never been flipped to `1` in production). Out of scope.
- Any change to P1a/P0 (ingress, dedup, coalesce) or to the redaction/GitHubClient layers.

## 3. Decisions

| # | Decision |
|---|---|
| A | Add one parameter to `ensure_issue()`: `allow_create: bool = True`. When `False` and none of return-existing / adopt-by-marker / D4-reopen apply, return `None` immediately **before** reaching the create block — never calls `client.create_issue`. |
| B | `GitHubProjector._project()`'s `open` and `recurrence` branches (the live alert-dispatch path) pass `allow_create=False`. |
| C | `run_reconcile()`'s create/adopt phase (the sweep, already `flock`-single-flighted) keeps the default `allow_create=True` — it becomes the **sole** call site in the entire system that can ever reach `client.create_issue`. |
| D | Rejected alternatives (see §7) — a create-claim sentinel (crash-unsafe: a claim left stranded at `gh_issue_number=-1` silently suppresses that incident's ticket forever) and a per-incident PG advisory lock held across the `gh` CLI call (same connection-lifetime failure class as the already-fixed `try_sweep_lock` bug from P1b Task 2). |

## 4. Architecture

```
  Live alert path (ingress, synchronous, in-process)
    IncidentIngress ──open/recurrence──▶ GitHubProjector._project()
                                             │
                                             ▼
                                 ensure_issue(..., allow_create=False)
                                    │            │             │
                              return-existing  adopt      D4-reopen        ✗ create (never reached)
                              (instant)       (instant)   (instant, already
                                                            idempotent)

  Sweep path (run_reconcile, one process, flock-single-flighted, every 10 min)
    incidents_needing_issue() ──▶ ensure_issue(..., allow_create=True [default])
                                    │            │             │              │
                              return-existing  adopt      D4-reopen        CREATE (sole call site)
```

The two paths share the identical `ensure_issue` chokepoint and identical adopt/reopen logic — no duplicated code between them. Only the `allow_create` flag differs by caller.

## 5. Design

### 5.1 `ensure_issue()` signature change (`incident_projector_github.py`)

```python
def ensure_issue(
    client: _GitHubClientLike,
    store: _IncidentStoreLike,
    incident_id: int,
    *,
    open_issues: list[dict[str, Any]] | None = None,
    redactor: Any = redact,
    allow_create: bool = True,
) -> int | None:
```

Immediately before the `# ── CREATE ──` block (after the D4 section, which still runs unconditionally — reopen is not gated), insert:

```python
    if not allow_create:
        return None
```

Everything above that line (return-existing, adopt, D4-reopen) is **unchanged** and runs regardless of `allow_create`. Everything below (title/body/labels construction, `client.create_issue`, `store.set_gh_issue_number`) becomes unreachable when `allow_create=False`.

### 5.2 `GitHubProjector._project()` call-site changes (same file)

```python
    def _project(self, action: dict[str, Any]) -> None:
        kind = action.get("action")
        if kind == "open":
            ensure_issue(self._client, self._store, action["incident_id"], allow_create=False)
        elif kind == "recurrence":
            number = ensure_issue(
                self._client, self._store, action["incident_id"], allow_create=False
            )
            if number is not None:
                body = self._redactor(f"Recurred (occurrence #{action.get('occurrence_count')}).")
                self._client.comment(number, body)
        else:
            logger.debug("GitHubProjector.project: no-op for action %r", kind)
```

No other change to `GitHubProjector`. The `recurrence` branch's existing `if number is not None: comment(...)` guard already does the right thing when `ensure_issue` returns `None` (no comment — nothing to comment on yet; the row's `occurrence_count` is already durably tracked in PG by P1a's `record()` regardless of projection state).

### 5.3 `run_reconcile()` — no change

`incident_reconcile.py`'s create/adopt phase already calls `ensure_issue(client, store, inc["id"], open_issues=open_issues)` with no `allow_create` argument, so it keeps the default `True`. This is the **only** remaining call site that can reach `client.create_issue`, and it is already protected by `scripts/incident_sweep.py`'s `fcntl.flock(LOCK_EX | LOCK_NB)` held for the whole run (verified sweep-vs-sweep single-flight in P1b Task 7's review).

### 5.4 Why D4-reopen is safe to leave ungated

`GitHubClient.reopen()` is already idempotent: an "already open" stderr short-circuits to success before retry classification (P1b Task 3). If the live path and a concurrent sweep both reach the D4-reopen branch for the same recurring incident, the second `reopen` call is a harmless no-op — there is no analogous "two tickets created" failure mode for reopen, because both callers target the **same existing** issue number (`prior["gh_issue_number"]`), not a new one.

### 5.5 Why adopt is safe to leave ungated

Adopt only *reads* GitHub (`list_open_incident_issues`) and then performs a `store.set_gh_issue_number` — a single UPDATE keyed on `incident_id`, which is naturally idempotent (the second writer's UPDATE just overwrites with the same value it already holds, since both scans would find the same already-created issue's marker). No new-issue creation is possible in this branch regardless of who reaches it first.

## 6. Testing

- `ensure_issue(..., allow_create=False)` with no existing/adopt/reopen candidate → returns `None`; `client.create_issue` **not called** (mock assertion).
- `ensure_issue(..., allow_create=False)` with an adopt candidate present → still adopts and returns the adopted number (create not needed, not reached).
- `ensure_issue(..., allow_create=False)` with a D4 `auto_resolved` reopen candidate → still reopens and returns that number (create not needed, not reached).
- `ensure_issue(..., allow_create=False)` with a D4 `operator_resolved` prior → returns `None` (a `relates`-linked issue requires a create, which is gated off) — this is the one case where the operator-resolved recurrence must wait for the next sweep too; document this explicitly, it falls out of the same rule as plain create.
- Default call (`allow_create` omitted) → behavior **byte-identical** to before this change; **no existing test needs modification**.
- `GitHubProjector` routing tests: `open` and `recurrence` branches assert `ensure_issue` was called with `allow_create=False` (patch `ensure_issue`, inspect call kwargs).
- `run_reconcile` tests: assert the phase-(a) call to `ensure_issue` does **not** pass `allow_create=False` (i.e., either omits the kwarg or passes `True` explicitly) — regression guard against someone later "fixing" the sweep call to match the projector by mistake.
- `just pre-push` green; no migration, no new store method, no new deploy unit.

## 7. Rejected alternatives (detail)

**Create-claim sentinel** (`UPDATE incidents SET gh_issue_number=-1 WHERE id=%s AND gh_issue_number IS NULL RETURNING id`): the atomic UPDATE correctly resolves the race for concurrent *claims*, but introduces a third state (`NULL` / `-1`-claimed / real number) and a crash window between "claim committed" and "real number stamped" during which the incident is invisible to `incidents_needing_issue()` (no longer NULL) yet has no real ticket — silently suppressing it forever unless a separate stale-claim reclaim query is added to reconcile. That reclaim logic is itself a new piece of state machinery with its own edge cases (how stale is "stale"? what if the claiming process is merely slow, not crashed?).

**Per-incident PG advisory lock held across the `gh` CLI call**: `pg_advisory_lock`/`pg_try_advisory_lock` are session-scoped — the lock only stays held if the calling code keeps one specific connection open for the entire critical section (claim → `gh` subprocess call, which can take up to the client's `timeout=120` per attempt). This is precisely the connection-lifetime failure mode that caused the `try_sweep_lock` bug fixed in P1b Task 2 (a pooled connection returned to the pool releases the lock instantly, providing zero protection). Implementing this correctly would require adding a connection-holding context manager to `IncidentStore` that `ensure_issue` threads through its whole body — a materially larger, riskier change for the same outcome the `allow_create` parameter achieves with zero new synchronization primitives.

## 8. Rollout

1. Merge this fix to `main` (small diff, flag-gated system stays inert either way — `SIBYL_INCIDENTS_GITHUB` is still `0` in production).
2. Deploy to gmk (`git pull`; no migration, no new unit).
3. Operator flips `SIBYL_INCIDENTS_GITHUB=1` once satisfied with the ongoing dry-run soak.

## 9. References

- P1b spec `2026-07-25-incident-p1b-github-projection-design.md` §8 (open items — flagged this race as future work).
- P1b whole-branch review + 6/7-leg panel (2026-07-26) — both called this "important but acceptable for a flag-gated soak," not a merge blocker; this spec closes it before the soak flag flips.
