# P1c.1 — Slack Incident-Channel Noise Reduction (silent recurrences + morning digest)

**Date:** 2026-07-29 · **Parent arc:** `2026-07-24-slack-github-incident-triage-design.md` (P0→P1c shipped, live)
**Panel provenance:** 6/7-leg design review 2026-07-29 (OpenAI quota-errored); findings adjudicated against source below.

## 1. Problem

The live pipeline (PG incidents → GitHub Issues → Slack notices) produced ~50 Slack messages/night.
The top-10 chronic incidents are ALL routine risk-gate rejections (liquidity block, position limit,
correlation limit, bracket concentration) at warning severity, `occurrence_count` 200–716, re-posting
a Slack notice **and a GitHub comment** every coalesce window (`claim_projection_slot`).

**Operator decisions (locked 2026-07-29):**
1. Recurrences go **silent until a state change** (rejected: logarithmic re-posting, longer windows).
2. Risk-gate rejections **stay warning-severity incidents** — a NEW rejection signature still gets
   one ticket + one Slack post (rejected: downgrade to info, auto-close-stale).
3. Add a **daily 9am ET digest** (rejected: no digest, weekly).

## 2. Verified code facts the design rests on

- `IncidentIngress.handle()`: `record()` upsert → `inserted` → project `open`; else
  `claim_projection_slot(id, rate_limit_s)` → project `recurrence` (Slack notice + GitHub
  "Recurred (occurrence #N)" comment).
- `record()`'s upsert escalates severity monotonically in SQL (`critical` wins, then `warning`) but
  does **not report that it did**. `RETURNING id, occurrence_count, (xmax=0) AS inserted, state, severity`.
- **Reopen is NOT an in-row transition.** The partial unique index covers `WHERE state='open'` only:
  a recurrence of a closed signature **inserts a new row** → flows through the `open` action →
  `ensure_issue`'s D4 routing reopens the prior GitHub issue (`most_recent_closed`). The recurrence
  branch never handles reopens.
- `last_projected_at` has exactly one reader: `claim_projection_slot`. (Audited repo-wide; the
  5-leg panel staleness concern is refuted for this codebase.)
- Close-sweep (`due_closes`) runs on `recovery_pending_since` hysteresis — pure PG state, no GitHub
  comment/`updated_at` heuristics — and `record()` NULLs `recovery_pending_since` on every
  recurrence, so a chronic incident can never be auto-closed while still occurring, projected or not.
- The recurrence branch's incidental `ensure_issue` re-adopt heal is redundant with
  `run_reconcile`'s 3-phase heal (which keys on PG rows missing `gh_issue_number`).

## 3. Design

### 3.1 Transition-gated recurrence projection

`record()` gains **atomic, single-statement** transition detection (panel-mandated: no
SELECT-before-upsert):

```sql
WITH prior AS (
    SELECT id, severity FROM incidents
    WHERE signature_hash = %s AND state = 'open'
    FOR UPDATE
)
INSERT INTO incidents (...) VALUES (...)
ON CONFLICT (signature_hash) WHERE state = 'open' DO UPDATE SET
    occurrence_count = incidents.occurrence_count + 1,
    severity = CASE ... (existing monotonic CASE) ...,
    last_seen_at = now(),
    recovery_pending_since = NULL,
    pending_escalation = incidents.pending_escalation
        OR (rank(EXCLUDED-resolved severity) > rank(incidents.severity)),
    last_escalated_at = CASE WHEN rank(new) > rank(old) THEN now()
                             ELSE incidents.last_escalated_at END
RETURNING id, occurrence_count, (xmax = 0) AS inserted, state, severity,
          pending_escalation, last_escalated_at
```

(Exact SQL shape is the plan's concern; the spec's requirements: one statement, prior severity read
under row lock or computed old-vs-EXCLUDED inside the upsert `SET`, flags computed in SQL — never
re-derived in Python — and the severity rank defined once: `info=0, warning=1, critical=2`.)

**Migration 058**: `pending_escalation boolean NOT NULL DEFAULT false`,
`last_escalated_at timestamptz NULL`.

`reopened` is **not** a `record()` flag — reopens arrive as fresh inserts (verified fact above) and
already project through the `open` action, unchanged.

**Ingress branch becomes:**

```
if res.inserted:                       project open                    (unchanged)
elif res.pending_escalation and claim_projection_slot(id, rate_limit_s):
                                       ok = projector.project(recurrence w/ transition="severity_escalated"
                                                              + severity_from/severity_to)
                                       if ok: clear_pending_escalation(id)
else:                                  silent (occurrence bump only)
```

**Projector return contract (new):** `project()` returns `bool` — `CompositeProjector` currently
swallows per-item exceptions and returns `None`, which would make "clear on success"
indistinguishable from "Slack failed". It gains `True only if every child projector succeeded`;
bare projectors return `True` on no-raise (DryRun always `True`). Ingress clears the marker only on
`True`, so a partial composite failure leaves the escalation pending for the next drain.

- **Durable pending marker (panel HIGH adopted):** `pending_escalation` is set in the upsert and
  cleared only after a successful `projector.project()` return. A crash or Slack outage between
  record and project converts a *lost* escalation into a *delayed* one — chronics recur constantly,
  so the next recurrence drains it within minutes. The flap guard (`claim_projection_slot`) still
  coalesces escalation storms to ≤1 post per window; an unclaimed drain attempt leaves the marker
  set for the next recurrence after the window.
- **Race note (panel, documented):** two concurrent recurrences may both compute the same
  escalation; the upsert's `OR` makes the marker idempotent and the claim slot admits one projector
  run per window. The slot is therefore **load-bearing for race safety** — never project a
  transition without claiming it.
- Plain recurrences no longer touch `last_projected_at` (its invariant — "advanced only on real
  projection attempts" — gets a comment on `claim_projection_slot`).
- GitHub side effect: per-window "Recurred" comments stop entirely; the issue becomes a clean
  state-change journal. `occurrence_count` lives in PG and surfaces in the digest and in any
  escalation post.
- Projectors: the `recurrence` action gains `transition` + `severity` (the post-escalation
  severity from the upsert's RETURNING — the prior severity is not recoverable from a single
  atomic statement and is not worth a second query); Slack renders "🔴 Escalated to critical
  (occurrence #N)"; GitHub comments the same line. The
  existing relabel of the issue's `sev/` label on escalation is NOT in scope (reconcile heals labels).

### 3.2 Morning digest

New `src/sibyl/monitoring/incident_digest.py` (pure builder) + `scripts/incident_digest.py` +
`deploy/systemd/sibyl-incident-digest.{service,timer}`:

- **Schedule:** `OnCalendar=*-*-* 09:00:00 America/New_York`, `Persistent=true` (host down at 9am →
  fires once at boot). Deploy verification step: `systemd-analyze calendar '*-*-* 09:00:00
  America/New_York'` (tz-suffix needs systemd ≥247; gmk runs ≥252).
- **Content** (single `as_of` timestamp taken once; honest metrics only — the schema has no
  `closed_at`, so no "closed last 24h" claim):
  - open incident counts by severity;
  - top-5 open by `occurrence_count` (signature, occ, first_seen→last_seen, muted_until if set —
    muted incidents are NOT hidden);
  - opened in last 24h (`first_seen_at >= as_of - 24h`);
  - escalations in last 24h (`last_escalated_at >= as_of - 24h`) — the backstop for any
    delayed/dropped escalation post;
  - mutes expiring in `[as_of, as_of+24h)`.
- **Empty-day suppression:** nothing open AND nothing opened/escalated in 24h → no message.
- **Flag consistency (panel adopted):** the script respects `SIBYL_INCIDENTS_SLACK` — flag off →
  exit 0 without posting.
- **Failure policy:** read-only (never writes incident state); PG statement timeout 10s; Slack post
  retried 3× with short backoff (transient blip ≠ lost day); on failure exit non-zero (journald +
  `systemctl --failed` visibility) and **never** route a digest failure through IncidentIngress
  (no alerting-about-alerting loop).

### 3.3 Snooze "next 9am ET"

`incident_slack_actions.py`: the tomorrow-9am option becomes **next** 9am ET — wall-clock date
arithmetic in `America/New_York`, convert to UTC instant at the end, never `+timedelta(hours=24)`
on a UTC value. Strict `<`: at exactly 09:00:00 ET → tomorrow. Button label changes to
"Snooze until 9am ET". Accepted edge (documented): 8:59am snooze mutes ~1 minute.

### 3.4 No new env flag

The recurrence change strictly reduces outbound posts; rollback = revert. The digest's kill switch
is its timer (+ the `SIBYL_INCIDENTS_SLACK` check). Rollout note: chronics carry a fresh
`last_projected_at` at deploy, so an escalation landing inside one window of deploy is delayed (not
lost — pending marker) by up to one window.

## 4. Testing

- `record()` transition units: first insert (no flag), plain recurrence (no flag), warning→critical
  (flag + `last_escalated_at`), critical→critical (no flag), concurrent-escalation idempotence
  (real-PG integration: two racers, marker set once, one claim wins).
- Ingress branch: plain recurrence does NOT claim the slot and does NOT project; escalation claims,
  projects, clears marker on success; projector raising leaves marker SET (drain retry); unclaimed
  window leaves marker set.
- Reopen lifecycle regression: closed row + same signature → NEW row, `inserted=True`, projects
  `open` (pins the verified fact the design rests on).
- Digest builder goldens: full message shape, empty-day suppression, single-`as_of` mute-window
  boundary, muted incidents still listed. Script: flag-off exit 0; Slack failure → retries → exit
  non-zero.
- Snooze: 04:39 ET → same-day 09:00; 08:59 → same-day (1-min mute, pinned); 09:00:00 exactly →
  tomorrow; DST pins as UTC instants (2026-11-01 fall-back → next 9am EST = 14:00Z;
  2027-03-14 spring-forward → 9am EDT = 13:00Z).

## 5. Panel adjudication record (2026-07-29)

- **Refuted (against source):** 5-leg staleness cluster (`last_projected_at`/GitHub-comment
  heuristics in reconcile) — close-sweep is `recovery_pending_since`-driven, sole
  `last_projected_at` reader is `claim_projection_slot`. Kimi HIGH-1's reopen-dropped-by-flap-guard
  case — moot, reopens are inserts (partial unique index), never slot-gated.
- **Adopted:** single-statement transition SQL (unanimous); durable `pending_escalation` marker
  (Kimi HIGH-1 case 2 / GLM HIGH-3 — Slack-outage/crash converts loss→delay); digest
  `Persistent=true`, single `as_of`, honest-metrics-only, Slack retry, no-alerting-loop rule,
  `SIBYL_INCIDENTS_SLACK` check, systemd ≥247 deploy verify; snooze strict-`<`, ET wall-clock
  arithmetic, button relabel, DST instant pins; `claim_projection_slot` invariant comment.
- **Declined:** Mistral's `Persistent=false` (contradicted by 3 legs; one catch-up fire ≠ duplicate);
  GLM's ±5-min snooze dead-zone heuristic (magic window; documented 1-min edge instead);
  keep-alive GitHub comments (fixes nothing — sweep is PG-driven).
