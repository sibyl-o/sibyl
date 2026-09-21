# Spec: Sweep-Only GitHub-Issue Creation (closes the ingress-vs-sweep race)

**Date:** 2026-07-26
**Status:** Draft v2 — revised after 6/7-leg panel review (see §10)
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

**Precise scope of the claim** (panel-requested wording fix, §10): this design eliminates every path that can produce **two distinct GitHub issues for one incident row** — the actual harmful outcome. It does not eliminate every conceivable *race* in the general sense: two writers can still both reach the *same* outcome concurrently (e.g., both adopt the same already-created issue, or both reopen the same existing number) and briefly both call PG with the same value. These are convergent, benign races by construction (§5.4, §5.5) — the second writer's call is either a no-op or writes the identical value the first writer already wrote. Only divergent races (two different outcomes for one row) are the problem this spec closes, and only `create_issue` can produce a divergent outcome (a new, distinct issue number each time it's called).

## 2. Goals / Non-goals

**Goals**
- Eliminate the ingress-vs-sweep concurrent-create race **by construction** — no new lock, sentinel, or reclaim mechanism.
- Preserve instant adoption and instant D4-reopen on the live path (only raw creation of a brand-new ticket moves to the sweep).
- Make the "only the sweep creates" property enforced by the type signature (fail-closed default, §3 Decision A), not by caller discipline — zero behavior change for the two live-path callers (`GitHubProjector`'s `open`/`recurrence`, which already omit the new parameter), at the small, one-time cost of adding `allow_create=True` to the handful of existing tests that exercise the create branch directly (§6).

**Non-goals**
- Instant GitHub-ticket creation for a brand-new incident. Operator-confirmed acceptable: today's baseline is these alerts going **completely unnoticed** on Telegram, so a ≤10-minute delay (`OnUnitActiveSec=10min`) to first-ticket-appearance is a large improvement over the status quo, not a regression.
- **Recurrence comments during the delay window are dropped, not deferred** (panel-requested explicit statement, §10): if a recurrence fires while `gh_issue_number` is still `NULL` (before the first sweep tick creates the ticket, or before an `operator_resolved` Relates-to ticket exists), `GitHubProjector`'s `if number is not None: comment(...)` guard skips the comment — it is never replayed once the ticket exists. This is safe (PG's `occurrence_count` is the durable record — see Assumption 3 below) but is a real behavior change from today's synchronous-create path, where every recurrence always had a ticket to comment on. Accepted: the ticket body itself is built from the *current* PG state at creation time, so the count is never wrong — only the blow-by-blow comment history for the pre-ticket window is missing.
- A brand-new incident that resolves (by any means) before its first reconcile pass may never get a GitHub ticket at all (§10, Assumption 1) — accepted as a rare, low-priority edge case.
- Orphan-GC for issues already duplicated before this fix ships (none exist yet — `SIBYL_INCIDENTS_GITHUB` has never been flipped to `1` in production). Out of scope.
- Any change to P1a/P0 (ingress, dedup, coalesce) or to the redaction/GitHubClient layers.

## 3. Decisions

| # | Decision |
|---|---|
| A | Add one parameter to `ensure_issue()`: **`allow_create: bool = False`** (fail-closed default — revised from an initial fail-open draft per panel review, §10). When `False` and none of return-existing / adopt-by-marker / D4-reopen apply, return `None` immediately **before** reaching the create block — never calls `client.create_issue`. |
| B | `GitHubProjector._project()`'s `open` and `recurrence` branches (the live alert-dispatch path) call `ensure_issue` **without** passing `allow_create` — they get the safe default. |
| C | `run_reconcile()`'s create/adopt phase (the sweep, already `flock`-single-flighted) is the **only** call site that passes `allow_create=True` **explicitly**. It is the sole call site in the entire system that can ever reach `client.create_issue`. |
| D | Rejected alternatives (see §7) — a create-claim sentinel (crash-unsafe: a claim left stranded at `gh_issue_number=-1` silently suppresses that incident's ticket forever) and a per-incident PG advisory lock held across the `gh` CLI call (same connection-lifetime failure class as the already-fixed `try_sweep_lock` bug from P1b Task 2). |

**Why fail-closed (Decision A revision):** with a fail-open default (`allow_create: bool = True`), a future caller — plausibly a fresh SDD implementer on P1c/P1d who never reads this spec — that calls `ensure_issue(client, store, incident_id)` without the kwarg silently regains the exact race this spec closes. A fail-closed default makes the safety property a matter of the type signature, not caller discipline: only the one explicit `allow_create=True` call site (the sweep) can ever create. The cost is trivial — a handful of existing `ensure_issue` unit tests that exercise the create branch need `allow_create=True` added to their call (see §6); this is not the "zero test changes" goal originally stated, and that goal is revised accordingly.

## 4. Architecture

```
  Live alert path (ingress, synchronous, in-process)
    IncidentIngress ──open/recurrence──▶ GitHubProjector._project()
                                             │
                                             ▼
                                 ensure_issue(...)  [allow_create defaults False]
                                    │            │             │
                              return-existing  adopt      D4-reopen        ✗ create (never reached)
                              (instant)       (instant)   (instant, already
                                                            idempotent)

  Sweep path (run_reconcile, one process, flock-single-flighted, every 10 min)
    incidents_needing_issue() ──▶ ensure_issue(..., allow_create=True)  [explicit — the ONLY True call site]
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
    allow_create: bool = False,
) -> int | None:
```

Immediately before the `# ── CREATE ──` block (after the D4 section, which still runs unconditionally — reopen is not gated), insert:

```python
    if not allow_create:
        return None
```

Everything above that line (return-existing, adopt, D4-reopen) is **unchanged** and runs regardless of `allow_create`. Everything below (title/body/labels construction, `client.create_issue`, `store.set_gh_issue_number`) becomes unreachable unless the caller explicitly opts in with `allow_create=True`.

**Invariant this insertion point depends on (panel-verified against the merged source, §10):** every branch above the insertion point must be pure or idempotent-only — no branch above the gate may perform a mutation that isn't safe to repeat on every gated call. This already holds for the current code: the `auto_resolved` branch's `reopen`/`set_gh_issue_number`/`increment_reopen_count` calls are intentionally ungated and independently justified as idempotent in §5.4. Any future edit to the D4 section must preserve this property.

**AMENDED 2026-09-16 (see the D4 amendment in `2026-07-25-incident-p1b-github-projection-design.md`).** This paragraph used to add that "the `operator_resolved` branch only sets a local variable (`relates = prior_number`, no I/O)". That is no longer true: `operator_resolved` and `ttl_expired` now take the same reopen branch as `auto_resolved`, so they too perform ungated GitHub and PG writes above the gate. The INVARIANT is unchanged and still holds — it was always "pure **or idempotent-only**", not "pure" — because `GitHubClient.reopen` short-circuits an already-open issue to success in `_run_idempotent_or_retry`, and the first success stamps `gh_issue_number` so the next call returns at the top of `ensure_issue`.

### 5.2 `GitHubProjector._project()` — no change needed

```python
    def _project(self, action: dict[str, Any]) -> None:
        kind = action.get("action")
        if kind == "open":
            ensure_issue(self._client, self._store, action["incident_id"])
        elif kind == "recurrence":
            number = ensure_issue(self._client, self._store, action["incident_id"])
            if number is not None:
                body = self._redactor(f"Recurred (occurrence #{action.get('occurrence_count')}).")
                self._client.comment(number, body)
        else:
            logger.debug("GitHubProjector.project: no-op for action %r", kind)
```

Neither branch changes at all — they already omit `allow_create`, so they get the new safe default automatically. (The `open` branch's return value was always ignored; it remains so — `_project` does not retry, log, or otherwise react to a `None` from `open`, matching current behavior exactly.) The `recurrence` branch's existing `if number is not None: comment(...)` guard already does the right thing when `ensure_issue` returns `None` (no comment — nothing to comment on yet; the row's `occurrence_count` is already durably tracked in PG by P1a's `record()`, confirmed independent of projection outcome — see Assumption 3 in §10).

### 5.3 `run_reconcile()` — one-line change

`incident_reconcile.py`'s create/adopt phase currently calls `ensure_issue(client, store, inc["id"], open_issues=open_issues)`. Add `allow_create=True` explicitly:

```python
n = ensure_issue(client, store, inc["id"], open_issues=open_issues, allow_create=True)
```

This is the **only** call site in the system that passes `allow_create=True`, and therefore the only one that can reach `client.create_issue`. It is already protected by `scripts/incident_sweep.py`'s `fcntl.flock(LOCK_EX | LOCK_NB)` held for the whole run (verified sweep-vs-sweep single-flight in P1b Task 7's review).

### 5.4 Why D4-reopen is safe to leave ungated

`GitHubClient.reopen()` is already idempotent: an "already open" stderr short-circuits to success before retry classification (P1b Task 3). If the live path and a concurrent sweep both reach the D4-reopen branch for the same recurring incident, the second `reopen` call is a harmless no-op — there is no analogous "two tickets created" failure mode for reopen, because both callers target the **same existing** issue number (`prior["gh_issue_number"]`), not a new one.

### 5.5 Why adopt is safe to leave ungated

Adopt only *reads* GitHub (`list_open_incident_issues`) and then performs a `store.set_gh_issue_number` — a single UPDATE keyed on `incident_id`, which is naturally idempotent (the second writer's UPDATE just overwrites with the same value it already holds, since both scans would find the same already-created issue's marker). No new-issue creation is possible in this branch regardless of who reaches it first.

**Dependency on the P0 invariant (inherited, not introduced by this spec — §10):** adopt matches by `signature_hash` marker alone, not by `incident_id`. Its safety therefore assumes P0's partial-unique-index (at most one **active** row per `signature_hash`) holds. This dependency is a pre-existing property of P1b's adopt-by-marker design — this spec does not touch adopt logic and does not change this dependency's severity. If the P0 invariant were ever violated, adopt would make two PG rows point at one GitHub issue (a data-quality bug, not a duplicate-issue bug) — a materially safer failure mode than what this spec exists to prevent, and no worse than what P1b already tolerated.

### 5.6 Concurrency matrix (panel-requested, §10)

Every pairwise interleaving of the live path (`allow_create` defaults `False`) against the sweep (`allow_create=True`), for the same incident row:

| Live path reaches → | Sweep reaches → | Outcome |
|---|---|---|
| adopt (finds marker) | create (in flight) | Live adopts the number the sweep is about to stamp; sweep's own stamp writes the identical value. Convergent, safe. |
| adopt (marker not yet visible — GitHub list lag) | create (in flight) | Live returns `None` (gate blocks fallthrough); sweep stamps normally on completion. Safe — this is the intended degradation from "duplicate ticket" (pre-fix) to "wait one more tick" (post-fix). |
| D4-reopen (`auto_resolved` prior) | D4-reopen (same prior, same incident) | Both target the identical existing `prior["gh_issue_number"]`; `GitHubClient.reopen` is idempotent on "already open." Convergent, safe. |
| D4-reopen (`auto_resolved` prior) | create | Impossible for the same row in the same call: whichever process's D4 section runs sees the same PG state (a prior row's `gh_issue_number` is either set or it isn't); if D4 applies for one caller it applies for both, so both reopen — neither reaches create. |
| gate blocks (`allow_create=False`, no candidate) | create | The only case that changes an outcome: live returns `None` immediately; sweep is the sole path to a stamped number. This is the fix. |

No cell produces two distinct GitHub issues for one incident row.

## 6. Testing

- Default call (`allow_create` omitted, i.e. `False`) with no existing/adopt/reopen candidate → returns `None`; `client.create_issue` **not called** (mock assertion). This is the new default behavior.
- `ensure_issue(..., allow_create=False)` (or default) with an adopt candidate present → still adopts and returns the adopted number (create not needed, not reached).
- `ensure_issue(..., allow_create=False)` (or default) with a D4 `auto_resolved` reopen candidate → still reopens and returns that number (create not needed, not reached).
- ~~`ensure_issue(..., allow_create=False)` (or default) with a D4 `operator_resolved` prior → returns `None`~~ **AMENDED 2026-09-16:** it now reopens and returns the prior number, exactly as the `auto_resolved` case above does. An operator-resolved recurrence no longer waits for the next sweep, and no longer needs a create at all. `allow_create=False` still blocks the create, so the only case that now waits is a reopen that RAISES — its `Relates to #N` issue still needs a create (`test_ensure_issue_default_still_blocks_create_on_operator_resolved_reopen_failure`).
- ~~**Repeated-gated-call purity test**~~ **AMENDED 2026-09-16 → repeated-gated-call IDEMPOTENCY test**: the invariant above the gate is "pure or idempotent-only", and `operator_resolved` moved from the pure half to the idempotent half. The test now asserts zero creates and an idempotent reopen on both calls (`test_ensure_issue_repeated_gated_calls_on_operator_resolved_are_idempotent`), with the reason a MagicMock store cannot reproduce the real early-return spelled out in its docstring.
- `ensure_issue(..., allow_create=True)` — existing create-path tests (plain create, D4-relates-on-reopen-failure create, marker-survives-redaction, `GitHubError`-on-create-returns-`None`) now need `allow_create=True` added to their call. This is the one place the original "zero test changes" goal doesn't hold — a direct, cheap consequence of the fail-closed default (§3, Decision A revision).
- `GitHubProjector` routing tests: `open` and `recurrence` branches assert `ensure_issue` is called **without** `allow_create` (i.e., relies on the default) — not "with `allow_create=False`" as literal text, since the projector never passes the kwarg at all.
- `GitHubProjector` `open`-branch `None`-handling test: `ensure_issue` returns `None` → `_project` completes with no exception, no retry, and does not attempt to read a `gh_issue_number` from the return value (there is none to read).
- `run_reconcile` tests: assert the phase-(a) call to `ensure_issue` passes `allow_create=True` **explicitly** — regression guard against a future edit accidentally dropping the only opt-in the whole system has.
- `just pre-push` green; no migration, no new store method, no new deploy unit.

## 7. Rejected alternatives (detail)

**Create-claim sentinel** (`UPDATE incidents SET gh_issue_number=-1 WHERE id=%s AND gh_issue_number IS NULL RETURNING id`): the atomic UPDATE correctly resolves the race for concurrent *claims*, but introduces a third state (`NULL` / `-1`-claimed / real number) and a crash window between "claim committed" and "real number stamped" during which the incident is invisible to `incidents_needing_issue()` (no longer NULL) yet has no real ticket — silently suppressing it forever unless a separate stale-claim reclaim query is added to reconcile. That reclaim logic is itself a new piece of state machinery with its own edge cases (how stale is "stale"? what if the claiming process is merely slow, not crashed?).

**Per-incident PG advisory lock held across the `gh` CLI call**: `pg_advisory_lock`/`pg_try_advisory_lock` are session-scoped — the lock only stays held if the calling code keeps one specific connection open for the entire critical section (claim → `gh` subprocess call, which can take up to the client's `timeout=120` per attempt). This is precisely the connection-lifetime failure mode that caused the `try_sweep_lock` bug fixed in P1b Task 2 (a pooled connection returned to the pool releases the lock instantly, providing zero protection). Implementing this correctly would require adding a connection-holding context manager to `IncidentStore` that `ensure_issue` threads through its whole body — a materially larger, riskier change for the same outcome the `allow_create` parameter achieves with zero new synchronization primitives. (Note: `pg_advisory_xact_lock` doesn't avoid this either — the transaction, and therefore the connection, would still need to span the `gh` subprocess call.)

**Considered and not adopted (panel-suggested, §10) — event-triggered sweep kick:** rather than waiting up to 10 minutes for the next scheduled tick, the ingress could kick off an immediate one-shot `run_reconcile` (e.g., `systemd-run` a transient unit, reusing the same flock) whenever it records a brand-new incident, cutting the delay to seconds while keeping the single-creator property intact. Not adopted for this fix: it adds a new runtime interaction (ingress → systemd) for a delay the operator already confirmed is acceptable. Worth revisiting if operational experience shows 10 minutes is too slow in practice.

## 8. Rollout

1. Merge this fix to `main` (small diff, flag-gated system stays inert either way — `SIBYL_INCIDENTS_GITHUB` is still `0` in production).
2. Deploy to gmk (`git pull`; no migration, no new unit).
3. Operator flips `SIBYL_INCIDENTS_GITHUB=1` once satisfied with the ongoing dry-run soak.

**Operational dependency introduced by this fix:** ticket creation now depends entirely on the sweep timer's liveness — if `sibyl-incident-sweep.timer` were disabled or the sweep script crashed on every run, zero new tickets would ever appear (silently regressing toward the "completely unnoticed" baseline this whole system exists to fix). This is a pre-existing systemd unit (P1b Task 8), not something this spec adds — no new monitoring is being built here, but it's worth confirming the sweep's own success/failure is visible via existing `journalctl`/dashboard conventions before treating the soak as unattended.

## 9. References

- P1b spec `2026-07-25-incident-p1b-github-projection-design.md` §8 (open items — flagged this race as future work).
- P1b whole-branch review + 6/7-leg panel (2026-07-26) — both called this "important but acceptable for a flag-gated soak," not a merge blocker; this spec closes it before the soak flag flips.

## 10. Panel review disposition (2026-07-26, 6/7 legs — OpenAI quota-errored)

Split verdict: DeepSeek and GLM found the v1 draft ready to implement as-is; Grok, Kimi, and Mistral found real gaps; Gemini found one lifecycle gap. Two claims were verified directly against the merged source (not taken on faith) and refuted:

- **Kimi's concern that the D4-`operator_resolved` branch might mutate state above the new gate** (which would repeat that mutation on every gated recurrence) — checked against `incident_projector_github.py`: the branch does exactly `relates = prior_number`, a pure local assignment, no I/O. Refuted. Codified as an explicit invariant in §5.1 anyway, and covered by a new "repeated-gated-call purity" test (§6).
- **Grok's "must verify before implement" on whether P1a's `record()` commits independent of projection outcome** — checked against `incident_ingress.py`: `record()` executes and returns before `_project()` is ever called, and `_project`'s own try/except means a projection outcome (including `None`) can't affect what was already committed. Confirmed true, not a risk.

Adopted from the panel (now reflected inline above):
1. **Assumption 1 (Gemini's "transient incident" gap):** `incidents_needing_issue()` only selects active rows, so an incident that resolves before its first reconcile pass never gets a ticket. Mitigated by an existing numeric invariant, not a code change: the default `stability_seconds=900` (15 min, `run_close_sweep`'s auto-resolve eligibility window) exceeds the sweep's own `OnUnitActiveSec=10min` cadence, so a genuinely-active incident always gets at least one reconcile pass — and therefore a ticket — before it could possibly become auto-close-eligible. An incident resolved by other means (operator action, external process) within one sweep cycle of opening could still be missed; accepted as low-priority (§2 non-goals) since the operator was already aware of it by whatever means resolved it that fast. **Operational invariant to preserve:** if `SIBYL_INCIDENTS_STABILITY_S` is ever configured below the sweep's `OnUnitActiveSec`, this guarantee no longer holds.
2. **Assumption 2 (P0 partial-unique-index dependency, raised independently by Grok/Kimi/GLM/Mistral):** documented in §5.5 as inherited from P1b's pre-existing adopt-by-marker design, not introduced by this spec. Mistral's framing of this as a "new, critical failure mode" is not accurate — the dependency and its (safer-than-duplication) failure mode both predate this fix.
3. **Assumption 3 (recurrence-comment-loss during the delay window):** named explicitly in §2 non-goals rather than left implicit, per Grok/Kimi/Mistral all independently flagging the original spec's silence on it.
4. **Fail-closed default (Kimi):** adopted — see Decision A's revision note in §3. Cheapest way to make "only the sweep creates" a construction-level guarantee rather than a caller-discipline convention, at the cost of a few existing tests needing one added kwarg.
5. **Concurrency matrix (§5.6, Grok's suggestion):** added for completeness — the "eliminates ALL forms of the race" claim is now backed by an explicit walkthrough of every interleaving instead of asserted.
6. **Sweep-liveness SPOF (Kimi):** noted in §8 rollout as an operational dependency; no new monitoring built (out of scope for this fix).
7. **Fourth alternative — event-triggered sweep kick (Grok):** documented as considered-and-deferred in §7.

Not adopted: Mistral's suggestion to treat the P0-invariant dependency as a merge blocker (it's pre-existing, not new — see Assumption 2); a repo-wide CI lint enumerating every `ensure_issue` call site (the fail-closed default already makes this unnecessary — a forgotten `allow_create=True` fails safe, not open).
