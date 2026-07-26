# Spec: P1b — Real GitHub-Issue Projection ("the tickets")

**Date:** 2026-07-25
**Status:** Draft (design; pending review)
**Parent arc:** `2026-07-24-slack-github-incident-triage-design.md` (P1 sub-phase b)
**Builds on:** P1a (draft PR #1474, stacked on P0 #1467)

---

## 1. Context

P0 built the incident dedup core (dry-run); P1a made inhibition/recovery reachable + durable-coalesced + real-PG-proven — still writing nothing external. **P1b turns on the actual GitHub-Issue projection** — the "tickets" the operator asked for — behind its own flag, so incident recording can be soaked (dry-run) before external writes ever fire.

## 2. Goals / Non-goals

**Goals**
- Actionable incidents become **GitHub Issues** on `sibyl-o/sibyl`: open → create, recurrence → comment, close → close, with **D4 reopen** semantics.
- **Idempotent + crash-safe:** creation gated on `gh_issue_number IS NULL` (never `last_projected_at`); a failed write leaves the incident un-issued so the next recurrence/reconcile retries — no lost or duplicate issues.
- **Write-mostly + reconcile-on-boot:** gmk has no ingress, so `gh issue list` on startup + periodically heals PG↔GitHub both directions (incl. detecting operator-closed issues).
- **Secrets-redacted** before any off-box write.
- **Separate flag** `SIBYL_INCIDENTS_GITHUB` — dry-run recording (`SIBYL_INCIDENTS_ENABLED`) and external writes are independently switchable.

**Non-goals (P1b)**
- No Slack notice/approvals (P1c), no off-box self-health (P1d).
- No automated test that writes to real GitHub (would pollute the repo) — unit tests mock the `gh` subprocess; real-GitHub validation is the operator-gated soak.
- No new incident columns — `incidents.gh_issue_number` + `gh_last_synced_at` already exist (migration 056). (One tiny migration `058` MAY add `gh_projection_error TEXT` for observability — see §5.6; decide during planning.)

## 3. Decisions

| # | Decision |
|---|---|
| A | **Separate flag:** `SIBYL_INCIDENTS_GITHUB` (truthy) swaps `DryRunProjector` → `GitHubProjector`. Requires `SIBYL_INCIDENTS_ENABLED=1` (GitHub implies recording) AND a PAT; missing PAT ⇒ fail-soft to dry-run with a loud warning. |
| B | **`gh` CLI** client (shell out to `gh issue create/comment/close/reopen/list`, `GH_TOKEN` + `--repo`), consistent with `kill_switch_investigator`/`dispatch`. |
| C | **Gate create on `gh_issue_number IS NULL`** (panel precondition). Store the number on success. |
| D | **Reopen policy (locked D4):** recurrence while open → comment; after **auto_resolved** → reopen the same issue (`reopen_count++`); after **operator_resolved** → new issue `Relates to #N`. |
| E | **Fine-scoped PAT** (single-repo `sibyl-o/sibyl`, issues+PR write) in `/etc/sibyl/env` as `SIBYL_INCIDENTS_GH_TOKEN` — **operator action**, cannot be minted here. |
| F | **Redaction** is mandatory on every off-box string (title/body/comment). |

## 4. Architecture

```
  IncidentIngress (unchanged) ── .project(action) ──▶ GitHubProjector (NEW; behind DryRunProjector's interface)
                                                          │  reads/writes incidents.gh_issue_number via IncidentStore
                                                          │  redact() every off-box string
                                                          ▼
                                                     GitHubClient (gh CLI, serialized + Retry-After backoff)
                                                          ▼
                                                     GitHub Issues (sibyl-o/sibyl, label `incident`)

  incident_sweep (NEW timer): due_closes → store.close(auto_resolved) → project "close"
                              + reconcile: `gh issue list --label incident` ↔ PG active incidents (heal both ways)
```

The ingress and store's dedup/coalesce/hysteresis are untouched — P1b only swaps the projector and adds the sweep/reconcile runtime + a few store read/write helpers.

## 5. Design

### 5.1 Flag + projector selection (`incident_hook.py`)
`get_ingress()` (P1a) currently builds `IncidentIngress(IncidentStore(), DryRunProjector())`. P1b: if `SIBYL_INCIDENTS_GITHUB` is truthy AND a token is present, build `GitHubProjector(GitHubClient.from_env(), IncidentStore())` instead; else `DryRunProjector` (fail-soft). The bounded-PG-probe + singleton + flag-off inertness (P1a) are unchanged.

### 5.2 Redaction (`incident_redact.py`, pure)
`redact(text) -> str` strips, before any off-box write: bearer/API tokens (`xox[bap]-`, `ghp_`/`github_pat_`, `sk-`, long base64/hex ≥ 32), emails, absolute `/home/…`/`/Users/…` paths, and obvious account-ish long digit runs. Golden-corpus tested. Applied to title, body, and every comment.

### 5.3 GitHub client (`incident_github.py`)
`GitHubClient(repo, token)` with `from_env()` (`SIBYL_INCIDENTS_GH_REPO` default `sibyl-o/sibyl`, `SIBYL_INCIDENTS_GH_TOKEN`). Methods shell out to `gh` with `GH_TOKEN` in the env and `--repo`:
- `create_issue(title, body, labels) -> int` (returns the new number)
- `comment(number, body)`, `close(number, comment)`, `reopen(number, comment)`
- `list_open_incident_issues() -> list[dict]` (`gh issue list --state open --label incident --json number,title,body`)
All writes go through a single in-process serialization lock + bounded retry honoring `gh`'s rate-limit exit / `Retry-After` (write-mostly, never hammer). Every method is fail-soft-friendly (raises a typed error the projector catches). Issue bodies embed `<!-- sig:<signature_hash> -->` for cheap reconcile matching (panel).

### 5.4 GitHubProjector (`incident_projector_github.py`)
`.project(action)` maps incident transitions (reads the incident via the store to get `gh_issue_number`, `signature_hash`, `severity`, `domain`):
- **open** → if `gh_issue_number IS NULL`: `create_issue(redacted title, redacted body incl. sig marker, labels [incident, sev/<s>, domain/<d>])` → `store.set_gh_issue_number(id, n)`. If already set, no-op (idempotent).
- **recurrence** → if issue exists: `comment(n, "recurred ×<count>")` (redacted, coalesced by the P1a claim-slot). If `gh_issue_number IS NULL` (a prior create failed): retry the create.
- **close** (emitted by the sweep) → `close(n, "auto-resolved")`.
- **reopen** (D4 auto path) → `reopen(n, "recurred after auto-resolve")`.
- **open-relates** (D4 operator path) → new issue whose body links `Relates to #<old>`.
Every branch is fail-soft: a `gh` failure logs + leaves `gh_issue_number` as-is (NULL ⇒ retried later), never raises into the ingress. The ingress's `_project` wrapper (P0) is the outer net.

### 5.5 Store helpers (`incident_store.py`)
- `set_gh_issue_number(incident_id, number)` — stamp the number + `gh_last_synced_at=now()`.
- `get(incident_id)` — fetch the row fields the projector needs (add if absent).
- `incidents_needing_issue()` — active incidents with `gh_issue_number IS NULL` (reconcile: (re)create).
- `active_with_issue()` — active incidents with a number (reconcile: verify still open on GitHub).
- `most_recent_closed(signature_hash)` — `{id, gh_issue_number, close_reason}` of the latest closed incident for a signature (drives D4 reopen-vs-new at record time).
- `mark_operator_resolved(incident_id)` — reconcile: an issue an operator closed on GitHub with no PG close.

### 5.6 D4 reopen at record time (ingress/store)
When `record()` returns `inserted=True` (a NEW active row for a signature), consult `most_recent_closed(signature_hash)`:
- prior close `auto_resolved` (within a reopen window) → carry its `gh_issue_number` onto the new row, emit **reopen** (not open).
- prior close `operator_resolved` → emit **open-relates** (new issue, `Relates to #old`).
- none → emit **open**.
(Implemented in the ingress after `record()`, using the store helper; the projector just executes the emitted action.)

### 5.7 Sweep + reconcile-on-boot (`incident_reconcile.py` + `scripts/incident_sweep.py` + a timer)
A periodic job (systemd `sibyl-incident-sweep.timer`, user-scope, gated on both flags):
1. **Close sweep:** `due_closes(stability_s)` → `store.close(id, auto_resolved)` → project `close` (closes the GitHub issue). This is the runtime executor the panel flagged missing.
2. **Reconcile:** `gh issue list --label incident` vs PG. Missing GitHub issue for an active PG incident → project `open` (retry). GitHub issue closed with no PG close → `mark_operator_resolved`. Both directions; `<!-- sig -->` marker for matching.
Runs on boot + every N minutes. Fail-soft; never blocks.

### 5.8 Deploy
`deploy/systemd-user/sibyl-incident-sweep.{service,timer}` (OnBootSec + OnUnitActiveSec, `EnvironmentFile=/etc/sibyl/env`, self-disabled until both flags + the PAT are set). `.env.example` gains `SIBYL_INCIDENTS_GITHUB`, `SIBYL_INCIDENTS_GH_TOKEN`, `SIBYL_INCIDENTS_GH_REPO` (documented in `docs/SECRETS.md`).

## 6. Testing
- Unit (mock the `gh` subprocess): the client builds the right `gh` argv; the projector gates on `gh_issue_number IS NULL`, redacts, and handles each action + fail-soft; the store helpers' SQL (mocked DB); the D4 reopen branch selection; redaction golden corpus.
- Reconcile logic: mocked `gh issue list` + mocked store → assert heal decisions.
- **No real-GitHub automated test.** Acceptance = the operator soak: flip `SIBYL_INCIDENTS_GITHUB=1` on gmk, watch real issues appear/close on the `incident` label, verify no dupes.
- `just pre-push` green (ruff+format+mypy+unit+drift).

## 7. Rollout (operator-gated)
1. Merge P1a (#1474) → merge P1b behind flags (inert).
2. Operator mints the fine-scoped PAT → `/etc/sibyl/env`.
3. Enable `sibyl-incident-sweep.timer`; flip `SIBYL_INCIDENTS_ENABLED=1` (dry-run soak, no GitHub).
4. After the dry-run soak looks right, flip `SIBYL_INCIDENTS_GITHUB=1` → real issues. Watch for a cycle; reconcile is the safety net.

## 8. Open items / risks
- **Reconcile matching** relies on the `<!-- sig -->` marker + the `incident` label; a manually-edited body could break matching (low risk; label + PG `gh_issue_number` are the primary keys).
- **Rate limits:** write-mostly + serialized keeps us well under; a storm still opens ≤ (distinct signatures) issues (P1a coalescing bounds recurrence comments).
- **Domain-contingent inhibition** (P1a note) still applies — canonical scope is a P1c/tidy item, not a P1b blocker.
- The `gh` CLI must be on the daemon's PATH with the PAT; `from_env` validates + fail-soft.

## 9. References
- Arc spec §8 (projection), D4 (reopen), §9 (redaction/PR-safety). Panel P1b preconditions in `project_slack_incident_devops_2026-07-24` memory. P1a PR #1474.
