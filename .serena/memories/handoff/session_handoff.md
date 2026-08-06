# Session handoff — 2026-08-02: GH dashboard sync fix (PR #1645), datalayer2 now has a PR

**Board state:** Open PRs: #1645 (this session, see below — CI in progress), #1644
(`claude/datalayer2-2026-08-02` — equities SIP re-ingest + shadow diagnostics, opened
13:44 UTC by a separate parallel session in the `sibyl-datalayer2` worktree; NOT
reviewed by this session), #1561 (dependabot, parked). `sibyl-datalayer` worktree is
stale/safe-to-clean — its branch was fully absorbed by the already-merged #1635 squash
merge (checked via `git diff --stat origin/main claude/datalayer-2026-08-01`, confirms
nothing left, only deletions of since-superseded files).

## What this session did: fixed the Release Gate Sync workflow (PR #1645, 2 commits)

The #1622 dashboard's `Release Gate Sync` nightly workflow (GH Projects + Milestones,
shipped 2026-08-01) failed its very first scheduled run. Root cause chain, in order
discovered:
1. `gh project list/field-list/item-list/item-edit` do a CLIENT-SIDE preflight check
   for the classic `read:project` OAuth scope via the `X-OAuth-Scopes` response
   header. Fine-grained PATs never populate that header, so `gh project *` rejects
   `PROJECTS_SYNC_TOKEN` outright even with Projects: Read-and-write correctly
   granted — `cli/cli#9403`, still open, no config fix exists.
2. Fix (commit 1, 40ecb2c1): `scripts/_gh_project_lib.py`'s project/field/item
   lookups + `sync_release_gate.py`'s 3 `item-edit` calls now go through
   `gh api graphql` directly — no client-side preflight, evaluates the fine-grained
   PAT's real permissions correctly.
3. A 4-lens Claude-agent panel review (expert-panel MCP wasn't connected — see
   `mem:core/serena_workflow_tips` if that note exists, or just: it only loads from
   the MAIN checkout's untracked `.mcp.json`, never copied into worktrees) found 8
   confirmed issues in commit 1: unguarded exceptions that would crash the workflow
   (null GraphQL `nodes[]` entries, malformed JSON response), only 3/13
   `ProjectV2ItemFieldValue` union members handled, only 3/4 `ProjectV2FieldConfiguration`
   members, no pagination on any `first:100` query, no organization/user owner-type
   fallback, 2 untested error branches.
4. Hardening (commit 2, a460e962) closed all 8. Notable gotcha found mid-fix:
   `gh api graphql` exits NON-ZERO whenever the response has ANY `errors` entry,
   even when `data` still carries a fully usable result for another field in the
   SAME response — this broke the naive "query both `organization(login:)` and
   `user(login:)` in one request" owner-fallback approach until `run_graphql` was
   rewritten to inspect `stdout` directly (bypassing `run_gh`) and specifically
   tolerate the expected `NOT_FOUND` on `path: ["organization"]`/`["user"]` while
   still hard-failing on any other error.
5. Verified end-to-end 3x via `gh workflow run release-gate-sync.yml --ref
   claude/gh-sync-fix-2026-08-02` (workflow_dispatch against the branch, not main) —
   run 1 caught a wrong token pasted into `PROJECTS_SYNC_TOKEN` (classic OAuth
   scopes, not the regenerated fine-grained PAT), run 2 succeeded after fixing the
   token, run 3 succeeded again post-hardening and captured previously-dropped
   `Repository`/`Labels` field values on the real `Release Gate: v1.1` item.

**Not done / needs a follow-up session:** a second confirmatory panel review of the
hardening commit itself was started but CANCELLED mid-run (user was down to ~2% of
their Claude Max monthly usage until Tuesday 2pm reset) — the workflow task id was
`wuvm6j34g`, never completed, no findings to act on either way. Re-run it if there's
budget before merging, or just merge on the strength of: 80 passing unit tests, clean
ruff, and 3 live E2E workflow runs.

**PR #1645 is NOT merged as of this handoff** — CI was green on lint/typecheck/
secret-scan/config-validate, full test/integration suite still running when this
session ended. Don't assume the fix is live on `main` without checking
`gh pr view 1645 --repo sibyl-o/sibyl`.

## Side discoveries this session (not acted on beyond noting/fixing what was cheap)

- **`.mcp.json` worktree gap**: `expert-panel`/`public`/`firecrawl` MCP servers only
  load from `/Users/dro/rice/sibyl/.mcp.json` (gitignored, untracked) — never copied
  by `git worktree add` or `scripts/new-claude-session.sh`. Every worktree session
  lacks them. Symlink fix noted, not applied (would need a session restart to verify
  and wasn't urgent this session).
- **`sibyl-datalayer2` had 5 pushed-but-unopened-PR commits** when this session
  started (equities/measurement fixes) — flagged to the operator; a PR (#1644) has
  since appeared, presumably from that other session, so this is resolved.
- **`mcp-expert-panel`'s OpenAI leg cost**: confirmed feasible to swap to Codex CLI
  (subscription auth) instead of the metered API, but requires stripping
  `OPENAI_API_KEY` from the subprocess env or Codex silently keeps using API billing
  (verified via `codex doctor`'s `reachability mode` flipping between "API key auth"
  and "ChatGPT auth"). Deferred — both the operator's ChatGPT and Claude budgets were
  exhausted/near-exhausted this session. Pick up once both reset.
