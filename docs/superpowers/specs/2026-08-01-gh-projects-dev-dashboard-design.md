# Design Spec: GitHub Projects + Milestones Dev Dashboard

- **Date:** 2026-08-01
- **Status:** Approved (interactive brainstorm, 2026-08-01) — ready for implementation plan
- **Author:** raold (with Claude Code)
- **Motivation:** repo owner currently tracks release/version status by reading
  `docs/ROADMAP.md` and ADR files directly (confirmed stale during this same
  session — see the 2026-08-01 ROADMAP drift audit). Goal: a GitHub-native
  dashboard that surfaces both **strategic** position (where are we on the
  v1.0→v3.0 trust ladder, which gate criteria are green/red) and **tactical**
  status (what's actionable right now) without reading long markdown.
- **Derives into:** GH Milestones, 6 GH Projects (v2), one new GH Actions
  workflow, one new `release-gate` issue label.

---

## 1. Context

`sibyl-o/sibyl` currently has **zero** GitHub Milestones and **zero** GitHub
Projects. Version/release status lives entirely in `docs/ROADMAP.md` (a
trust-ladder: v1.0.0 GA ✅ → v1.x minors → v2.0.0 model-trust → v3.0.0
capital-trust) and per-rung ADRs (e.g. `docs/adr/026-v1.1-readiness.md`'s nine
M-criteria). `scripts/verify_release_criteria.sh --v11` already *mechanically*
computes a PASS/FAIL/WARN/SKIP row per M-criterion but only prints to a
terminal — nothing persists that state anywhere browsable.

Separately, ~22 open issues / 6 open PRs exist with no Milestone or Project
assignment. About half of open issues are auto-filed operational incidents
(`incident`, `sev/critical` labels) from the incident-management pipeline,
which already surface via a 9am Slack digest (`incident_digest.py`) — these
are explicitly **out of scope** for this dashboard (see §6).

Commit-scope and directory-touch analysis over the last 300 commits (this
session, 2026-08-01) showed development work clusters into five areas that
don't map 1:1 onto any single `src/sibyl/` subsystem (e.g. `monitoring/` spans
both measurement and ops concerns):

| Bucket | Primary source dirs | What it covers |
|---|---|---|
| **Measurement** | `monitoring/scoreboard*`, `learning/alpha_event_ledger`, `monitoring/measurement_health`, `docs/preregistration/`, tournament scoring | ADR-021/023/026 honest-evaluation work |
| **Data** | `domains/*/data/`, R ingestion, freshness/ingest scripts | getting market/feature data in |
| **Models** | `domains/*/model.py`, `research/`, `learning/`, `models/`, `autopilot/` | forecasting models + the flywheel that improves them |
| **Execution-Trading** | `execution/`, `trading/`, `positions/`, `risk/`, `markets/`, `exchanges/` | signals → orders, sizing, risk gates |
| **Ops-Infra** | `deploy/`, `cli/`, `dispatch/`, `.github/`, `db.py`, `security/`, `configs/`, dashboard infra | deployment, tooling, CI, dev-loop |

This taxonomy was confirmed as-is by the repo owner (not adjusted).

## 2. Decisions locked (interactive brainstorm, 2026-08-01)

| Decision | Choice | Rationale |
|---|---|---|
| **View goal** | Strategic + tactical, unified (not two disconnected systems) | Owner wants one place to check, not a doc hunt |
| **Incident scope** | Excluded — dev work only | Incidents already have a home (Slack digest); duplicating is noise, not signal |
| **Milestone mapping** | One Milestone per ladder rung: `v1.1`, `v1.2`, `v1.3`, `v1.4`, `v1.5`, `v2.0`, `v3.0` (created now, empty is fine) | Milestones are free, repo-wide, and give a place to file work against a rung immediately; %-closed is treated as a rough work-queue signal, **not** the gate itself |
| **Gate-status representation** | One `release-gate` tracking issue per Milestone, holding custom fields synced from the verify script | Milestone *descriptions* don't render inside a Project view — a tracking issue does, which is what makes gate status visible in the same board as real work |
| **Project structure** | **6 separate GH Projects** (v2): 5 bucket Projects (Measurement / Data / Models / Execution-Trading / Ops-Infra) + 1 "Release Ladder" Project holding only the 7 `release-gate` issues | Owner explicitly chose per-bucket separation over one Project with an Area field, despite the fragmentation tradeoff |
| **Cross-cutting ladder view** | Solved by Milestones, not by Projects | Milestones are repo-level, not Project-scoped — GitHub's native milestone page already lists every issue tagged to a rung across all 6 Projects for free, no extra tooling |
| **Automation** | Scheduled GH Actions workflow on the existing **self-hosted gmk runner pool**, syncing `verify_release_criteria.sh` output into the Release Ladder Project's fields | Owner is a solo operator; manual upkeep defeats the "don't want to comb through docs" goal. gmk already hosts 8 self-hosted runners (existing infra, no new SSH-out path needed) |

## 3. Architecture

### 3.1 Milestones (7, repo-level)

`v1.1`, `v1.2`, `v1.3`, `v1.4`, `v1.5`, `v2.0`, `v3.0` — created immediately,
all empty at creation. No due dates except where `docs/ROADMAP.md` pins a hard
date (currently none of the rungs themselves are date-pinned; the 2026-08-19
pre-registered *look* is an event inside v1.1, not v1.1's completion date, so
it does **not** become the v1.1 Milestone due date).

Every issue/PR filed in any of the 6 Projects gets a Milestone assignment
matching the rung its work belongs to. This is what lets a rung's status be
viewed independent of which bucket Project the work lives in — click the
`v1.1` milestone and GitHub lists every issue tagged to it, across Measurement,
Data, Models, Execution-Trading, Ops-Infra, and its own Release Ladder gate
issue.

### 3.2 The 5 bucket Projects (tactical)

One GH Project (v2) each: **Measurement**, **Data**, **Models**,
**Execution-Trading**, **Ops-Infra**.

Each holds real dev issues/PRs for that area, each with:
- `Milestone` (native GH field) — which rung this work belongs to.
- `Work Type` (new single-select custom field: `feature` / `bug` / `research` / `hardening`) — the only bucket-Project-specific custom field; kept deliberately lean. (Named `Work Type`, **not** `Type`: GitHub Projects v2 reserves `Type`, so `gh project field-create --name Type` collides with the built-in field. Implementation, 2026-08-01.)

Each Project gets one default view: a flat table, `is:open`, sorted by
last-updated — the "what's actionable in this area right now" view. Grouping
by Milestone is available as a saved alternate view but is not the default,
since the tactical use case is "what needs me today," not "what rung is this."

### 3.3 The Release Ladder Project (strategic)

One GH Project (v2) named **Release Ladder**. Contains exactly 7 items: the
`release-gate` tracking issues, one per Milestone (`Release Gate: v1.1`
through `Release Gate: v3.0`), each labeled `release-gate` and assigned its
matching Milestone.

Custom fields on this Project:
- `Gate Status` (single-select: `PASS` / `FAIL` / `WARN` / `SKIP` / `PENDING`) — the rung's aggregate status. `PENDING` is the default for rungs where the verify script has no corresponding mode yet (currently only `--v11` exists; v1.2–v1.5, v2, v3 scorecards don't exist yet — see §6).
- `Criteria Detail` (text, multi-line) — the per-criterion table (e.g. `M1 FAIL ... / M2 FAIL ... / M8 PASS ...`) as of the last sync, so the summary is inspectable without leaving the board. **Hard 1024-UTF-8-BYTE cap** — see §4's clipping note; the untruncated table lives in the issue comment.
- `Last Synced` (date) — auto-set by the Action; lets the owner immediately see if a gate's status is stale (e.g. sync job broken) rather than trusting a silently-frozen field.

This Project's default view is a simple table, one row per rung, in ladder
order (v1.1 → v3.0) — the single glance the owner asked for.

### 3.4 Labels

One new label: `release-gate` (applied only to the 7 tracking issues, so
they're filterable/identifiable outside the Project UI too, e.g. via
`gh issue list -l release-gate`). No other new labels — existing `bug`,
`enhancement`, `documentation`, domain labels, etc. continue to apply normally
to bucket-Project issues.

## 4. Automation

New workflow: `.github/workflows/release-gate-sync.yml`.

- **Runner:** self-hosted (gmk pool) — the runner already has local filesystem
  + network access matching what `verify_release_criteria.sh`'s `--remote`
  checks need, without an SSH-out hop from GitHub-hosted infra. **Open
  implementation detail:** the script defaults `REMOTE_HOST=gmk` and SSHes to
  it for the remote-dependent checks (M1/M2/M4/M5); since the runner *is*
  gmk, this only works unchanged if passwordless self-SSH (`ssh gmk` from
  gmk) is already configured — true for other existing gmk-resident
  automation in this repo, but should be verified rather than assumed at
  implementation time. If not, invoke with `--remote localhost` or add a
  local-mode short-circuit to the script.
- **Triggers:** (a) scheduled nightly (`schedule: cron`), (b) `push` to `main`
  touching `docs/adr/026-v1.1-readiness.md` or
  `scripts/verify_release_criteria.sh`, so a criteria-definition change
  reflects same-day rather than waiting for the nightly run.
- **Steps:**
  1. Run `scripts/verify_release_criteria.sh --v11` (the only scorecard mode
     that exists today — see §6 for the other 6 rungs).
  2. Parse the script's fixed-width output rows (format:
     `printf '%-4s %-5s %s\n' "$gate" "$status" "$detail"`, e.g.
     `M2   FAIL  control_1n frozen at 6 rows since 2026-07-16 ...`) into a
     structured `(criterion, status, detail)` list. No `--json` flag exists on
     the script today; the Action does its own regex parse
     (`^([A-Z]+\d+)\s+(PASS|FAIL|WARN|SKIP)\s+(.*)$`) rather than requiring a
     script change as a prerequisite (adding `--json` to the script is a
     nice-to-have, not a blocker — noted in §6).

     **The label prefix is deliberately not `M`-only.** `check_m7` in
     `verify_release_criteria.sh` delegates to `check_c8` / `check_c10` /
     `check_c11`, which `record` their rows under their original **C**-labels
     — so real `--v11` output is ELEVEN rows, `M1 M2 M3 M4 M5 M6 C8 C10 C11 M8
     M9`, with no literal `M7` row at all. An `M\d+`-only pattern silently
     drops those three, which means a C-row `FAIL` never reaches the aggregate
     and the board can read `PASS` while the script itself exits `NOT READY`.
     (Fixed post-implementation, 2026-08-01; regression-guarded by
     `tests/unit/scripts/test_sync_release_gate.py`, whose fixture is now
     captured verbatim from a real `--v11 --no-remote` run rather than
     hand-written.)
  3. Roll the per-criterion list into one aggregate `Gate Status` for the rung
     (`FAIL` if any criterion is `FAIL`; else `WARN` if any is `WARN`; else
     `SKIP` if any is `SKIP` and none is `WARN`; else `PASS`).
  4. Write the result back to the `Release Gate: v1.1` issue by two distinct
     mechanisms (there is no `gh issue edit` in this path — the issue *body*
     is never touched):
     - `gh project item-edit` — overwrite the Project item's `Gate Status` /
       `Criteria Detail` / `Last Synced` fields with current state. Runs
       **every** sync, so a `Last Synced` date that stops moving is itself the
       signal that the job broke.
     - `gh issue comment` — append the full criteria table as a new comment,
       preserving history so the owner can see *when* a criterion flipped, not
       just its current value. Posted **only when the aggregate status or the
       criteria detail actually changed** since the last sync (read back from
       the item's own field values, which `gh project item-list --format json`
       already returns inline). Nightly cron + push triggers would otherwise
       bury the one comment that matters under identical daily noise — the
       same flood-control discipline as the incident digest. The comparison
       fails *open*: an unreadable current value counts as changed, so the
       worst case is a redundant comment, never a swallowed gate flip.
- **`Criteria Detail` is clipped to 1024 UTF-8 BYTES.** A Projects v2 TEXT
  column rejects anything larger with an opaque `GraphQL: Column value must be
  a valid value for text column`. Measured against the live API 2026-08-01:
  1024 ASCII bytes accepted / 1025 rejected; 341 em-dashes (1023 bytes)
  accepted / 342 (1026 bytes) rejected — the cap counts **bytes, not
  characters**, which matters because the criteria details contain em-dashes
  and `§`. The real `--v11 --remote gmk` table is 1055 chars / **1065 bytes**,
  i.e. already over the cap, so this is not a theoretical edge: unclipped, the
  very first scheduled run aborts mid-sync with `Gate Status` written but
  `Criteria Detail` + `Last Synced` stale and no comment posted. The sync
  therefore degrades in signal order — every non-PASS row verbatim, PASS rows
  collapsed to one `PASS: M3, C8, ...` line, and only then a hard byte-truncate
  with an explicit marker. The **comment always carries the full table**, so
  nothing is lost; only the at-a-glance field is condensed.
- **Idempotency:** safe to re-run — field values are overwritten (current
  state), the comment is additive but change-gated (history without flood),
  no other side effects.
- **Failure mode:** if the verify script itself fails to run (e.g. gmk
  unreachable), the Action sets `Gate Status = SKIP` with a `Criteria Detail`
  explaining the sync failure — never silently leaves a stale PASS/FAIL
  standing, consistent with the verify script's own "SKIP is never a vacuous
  PASS" discipline (`scripts/verify_release_criteria.sh` header comment).

## 5. Prerequisite: `gh` auth scope

The `gh` CLI in this environment currently lacks the `project` scope
(confirmed 2026-08-01: `gh project list` → `missing required scopes
[read:project]`). Implementation cannot create/populate Projects until the
repo owner runs, locally:

```
gh auth refresh -s project
```

This is an account-auth action the owner must run themselves (not something
Claude Code should run on their behalf).

Separately, the **GH Actions workflow itself** needs equivalent access: the
default `GITHUB_TOKEN` GitHub injects into a workflow run does **not** carry
Projects v2 GraphQL scope, regardless of runner. The sync job needs a
fine-grained PAT (or GitHub App installation token) stored as a repo/org
secret (e.g. `PROJECTS_SYNC_TOKEN`) and passed to `gh` via `GH_TOKEN` in the
workflow — a distinct prerequisite from the owner's interactive CLI auth
above, easy to miss since local testing with the owner's own refreshed `gh`
session would appear to work fine while the scheduled CI run silently fails on
Project field writes.

**`project: write` alone is NOT enough.** The workflow runs
`verify_release_criteria.sh` and `sync_release_gate.py` in the *same* step,
under the *same* `GH_TOKEN`, and the verify script makes its own `gh` calls
against the repo. Required permissions on that PAT:

| Permission | Needed by |
|---|---|
| `project: write` | `gh project item-edit` — the `Gate Status` / `Criteria Detail` / `Last Synced` writes |
| `contents: read` | repo reads (checkout, `gh api` repo endpoints) |
| `administration: read` | `check_m8` / `check_c8`'s `gh api repos/<repo>/branches/main/protection` |
| `issues: read` + `issues: write` | reading the tracking issue and `gh issue comment` |

A Projects-only token does not fail loudly here — the branch-protection call
just errors, the criterion records `FAIL`/`SKIP`, and the synced gate status
is silently *wrong* in the pessimistic direction. The same table is repeated
as a comment beside the `GH_TOKEN:` line in
`.github/workflows/release-gate-sync.yml` so whoever provisions the secret
sees it at the point of use.

## 6. Out of scope / explicitly deferred

- **Incident issues** (`incident`, `sev/*` labels) — stay off this dashboard
  entirely; they already have the 9am Slack digest home. Not revisited unless
  the owner says the digest isn't enough.
- **Scorecards for v1.2–v1.5, v2.0, v3.0** — `scripts/verify_release_criteria.sh`
  currently only implements `--v11` (and the original v1.0 `C`-criteria mode).
  Their `Release Gate` tracking issues start life at `Gate Status = PENDING`
  with a `Criteria Detail` noting "no scorecard implemented yet" — writing
  those scorecards is separate future work per-rung, not part of this spec.
- **`--json` flag on `verify_release_criteria.sh`** — would make the Action's
  parsing step more robust than fixed-width regex, but isn't a blocker; noted
  as a nice-to-have follow-up, not required for v1 of this dashboard.
- **A `Domain` field** (nfl/mlb/nhl/crypto/equities/weather/economics/futures)
  — considered and explicitly declined by the owner in favor of the simpler
  5-bucket + Milestone structure.
- **Auto-filing new issues into buckets** — this spec covers the board
  structure and the gate-status sync only. Whether/how new issues get
  auto-assigned a bucket Project (e.g. via a label-based GH Action) is not
  designed here; for now, filing into the right bucket Project is manual.
