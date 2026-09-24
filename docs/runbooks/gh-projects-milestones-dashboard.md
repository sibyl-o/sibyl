# GH Projects + Milestones dev dashboard

**Audience:** operator using or maintaining the release-tracking dashboard on
`sibyl-o/sibyl`.
**Architecture reference:** `docs/superpowers/specs/2026-08-01-gh-projects-dev-dashboard-design.md`
(the full design rationale — read that first if you're changing the shape of
the dashboard, not just using it). This runbook is the day-to-day "how do I
actually interact with this" complement to that spec.

## What it is

Two things, built together (PR #1622) but serving different questions:

- **Milestones** (`v1.1` → `v3.0`, repo-level: `gh issue list --milestone v1.1`
  or the GitHub UI's Milestones tab) — "what rung is a piece of work targeting,
  and how close is that rung to done." Cross-cuts every Project.
- **6 GH Projects (v2)** — **Measurement / Data / Models / Execution-Trading /
  Ops-Infra** (5 tactical "bucket" boards, one per work area) + **Release
  Ladder** (1 strategic board: one row per rung, `Gate Status` /
  `Criteria Detail` / `Last Synced`).

## Viewing it

- Projects: `https://github.com/orgs/sibyl-o/projects` (or `gh project list --owner sibyl-o`).
- A rung's full cross-Project picture: click that Milestone
  (`https://github.com/sibyl-o/sibyl/milestone/<N>`) — lists every issue tagged
  to it across all 6 Projects plus its own Release Ladder gate-status item.
- A rung's current gate status at a glance: the Release Ladder Project's table
  view, or its tracking issue directly (`Release Gate: v1.1` is issue #1627;
  the others are #1628–#1633 in rung order).

## How the automated sync works

`.github/workflows/release-gate-sync.yml`, on a **self-hosted gmk runner**:

- **Triggers:** nightly cron, plus `push` to `main` touching
  `docs/adr/026-v1.1-readiness.md` or `scripts/verify_release_criteria.sh`
  (a criteria-definition change reflects same-day, not next cron).
- **What it does:** runs `scripts/verify_release_criteria.sh --v11 --remote gmk`,
  parses the table rows, aggregates the COUNTED ones to one status (FAIL beats
  WARN beats SKIP beats PASS), and writes `Gate Status`/`Criteria Detail`/
  `Last Synced` onto the `Release Gate: v1.1` Project item. Since #2318 three
  things cap it: the scorecard's own `VERDICT:` line is a ceiling (READY → PASS,
  INCOMPLETE → SKIP, NOT READY → FAIL; no VERDICT line → SKIP); any table line
  that looks like a row but does not parse caps it at SKIP and is named as an
  `UNPARSED` row; and per-domain rows (`R1/weather`, `M5/mlb`) and `VOID` rows
  are listed but not aggregated (they are ANCHOR's inputs / the M tally's). `Last Synced`
  moves on EVERY run, so a stale date is itself the "the sync job is broken"
  signal. A history comment is posted on the tracking issue only when the
  aggregate status or detail actually changed (flood control).
- **Only `--v11` exists today** — the other 6 rungs' tracking issues sit at
  `Gate Status = PENDING` until their own scorecards get written (design spec §6,
  explicitly deferred, not a bug).

**Manually trigger a sync run** (e.g. after a criteria fix, without waiting for
cron): `gh workflow run release-gate-sync.yml` (add `--ref <branch>` to test a
script change on a branch before merging — this is how PR #1645 was verified
end-to-end without needing to land on `main` first).

## Filing work into a bucket Project

**This is a manual step by design** (design spec §6: auto-filing by label was
considered and explicitly deferred). To put an issue/PR on the board:

1. Open the issue/PR, use the Projects side panel to add it to the right
   bucket (Measurement / Data / Models / Execution-Trading / Ops-Infra —
   see the spec §1 table for which directories map to which bucket).
2. Set its `Milestone` (native GH field) to the rung it targets.
3. Set its `Work Type` field (bucket Projects only — `feature`/`bug`/
   `research`/`hardening`). Named `Work Type`, not `Type` — GitHub Projects v2
   reserves the literal field name `Type`.

## Troubleshooting

**Sync workflow failing with `gh project list ... exited 1`, any flavor of
"not accessible" / "missing required scopes":** almost certainly the
`PROJECTS_SYNC_TOKEN` repo secret. Known failure modes, in the order they were
actually hit standing this up (PR #1645):

1. **Wrong token type entirely.** `PROJECTS_SYNC_TOKEN` must be a
   **fine-grained** PAT (starts `github_pat_...`), not classic (`ghp_...`).
   If `gh project` commands fail with GraphQL's classic-OAuth-style
   `"...token has only been granted the: [...] scopes"` message naming
   scopes like `repo`/`gist`/`read:org`, a classic token got pasted in by
   mistake — regenerate the fine-grained one and re-paste.
2. **Fine-grained PAT missing Projects permission.** Projects lives under
   **Organization permissions**, not Repository permissions, on a
   fine-grained token — it only appears once the token's **Resource owner**
   is set to the `sibyl-o` org (not your personal account). Set
   `Projects: Read and write` there. Also needs `Contents: Read-only`,
   `Administration: Read-only`, `Issues: Read and write` under Repository
   permissions (design spec §5's full table) since the sync step's
   `verify_release_criteria.sh` half makes its own `gh api` calls under the
   same token.
3. **A correctly-permissioned fine-grained PAT STILL fails `gh project *`
   commands** with `missing required scopes [read:project]` — this is a
   real `gh` CLI limitation ([cli/cli#9403](https://github.com/cli/cli/issues/9403)),
   not a config problem. `gh project list/field-list/item-list/item-edit` do
   a client-side preflight check reading the classic `X-OAuth-Scopes`
   response header, which fine-grained PATs never populate. **No token
   configuration fixes this** — it's why `scripts/_gh_project_lib.py` talks
   to `gh api graphql` directly instead of `gh project <subcommand>` (see
   that file's module docstring for the technical detail). If you're
   debugging Projects data by hand from a terminal and `gh project ...`
   won't cooperate even though the token looks right, that's this bug, not
   a bad token — use `gh api graphql` or the GitHub web UI instead.
4. **When updating the secret, `gh secret set` never confirms the new
   value's shape** — GitHub doesn't let you read a secret back once
   stored. If a sync starts failing right after a token rotation and you
   suspect the wrong string got pasted, the only way to confirm is to
   **regenerate** the token again (not just re-view/re-save its
   permissions — GitHub only shows a PAT's value once, at creation or
   regeneration) and re-paste deliberately.

**A field/item you expect to see is missing from the sync's output:**
`scripts/_gh_project_lib.py`'s GraphQL reader covers every real Projects v2
field-value type as of 2026-08-02 (verified against GitHub's schema) — an
unrecognized future type still surfaces as a labeled
`<unparsed TypeName field value>` placeholder rather than vanishing, so check
for that placeholder string before assuming data loss.

## Extending it

- **New Milestone/rung:** `gh api repos/sibyl-o/sibyl/milestones -f title=vX.Y`
  (or `scripts/setup_gh_dashboard.py`'s milestone-creation path — it's
  idempotent, safe to re-run).
- **New scorecard for a rung beyond v1.1:** extend
  `scripts/verify_release_criteria.sh`, then the existing sync workflow/script
  picks it up unchanged (only the `--rung`/scorecard-mode flag needs a new
  invocation).
- **New custom field:** `scripts/setup_gh_dashboard.py` is the idempotent
  creator for fields/projects/labels — re-run it after adding to its field
  definitions rather than clicking through the GitHub UI, so the setup script
  stays the source of truth.
