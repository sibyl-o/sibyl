# 11 — Worktrees & PR triage

## Worktree state (this container)

```
$ git worktree list
/home/user/sibyl  c0f8ebf [claude/pipeline-audit-Ih2OL]
```

Single worktree on our session's branch. No dangling `worktree-agent-*` branches in this container.

Per 2026-05-10 session-log inventory: 24 dangling `worktree-agent-*` branches exist gmk-side + 1 orphan (`feat/routine-21-settlement-health` on gmk local + origin). Cleanup commands ready, awaiting destructive-action sign-off.

**Operator action (gmk):**
```bash
ssh gmk
cd /home/sibyl/sibyl
# Audit dangling worktree-agent-* branches (read-only):
git for-each-ref --format='%(refname:short) %(committerdate:short)' refs/heads/worktree-agent-*
# Inventory subagent worktrees (if any survive 2026-05-10):
git worktree list --porcelain | grep -B1 'worktree-agent'
# For each surviving subagent worktree, follow the protocol:
scripts/end-claude-session.sh <tag>
```

## Local branch hygiene

```
$ git branch
* claude/pipeline-audit-Ih2OL
  main
```

Just two branches locally. Main is up to date with origin/main as of audit anchor `c0f8ebf`.

## Origin branches (remote)

```
$ git for-each-ref refs/remotes/origin --sort=-committerdate | head -10
2026-05-15 origin/main
2026-05-15 origin/claude/2026-05-15-pm-hardening-v2  (PR #95)
2026-05-15 origin/fix/alpha-decay-time-bomb          (PR #94)
2026-05-14 origin/claude/2026-05-14-fix-ocaml-yanked-compiler (PR #88)
2026-05-14 origin/audit/dashboard-2026-05-14         (PR #87)
2026-05-14 origin/claude/2026-05-14-rp14-ibkr-stage-logging  (PR #86)
2026-05-14 origin/claude/2026-05-14-pm13-zombie-check-timer  (PR #83)
2026-05-12 origin/copilot/upload-ssh-key-setup       (PR #47)
```

7 open PR branches. All others were either merged into main or pruned.

## Open PRs (snapshot 2026-05-15 10:55 UTC)

Stored at `snapshots/open_prs.json`. Triage in summary order:

### PR #94 — `fix(test): alpha_decay_watcher end-to-end fixtures must be clock-relative`

- **Base.** `c0f8ebf` (= main HEAD = audit anchor)
- **Branch.** `fix/alpha-decay-time-bomb`
- **Scope.** 2-line fixture clock fix
- **CI status.** Test runs locally green per body ("`12 passed in 0.95s`")
- **Recommendation.** **MERGE FIRST.** Unblocks CI on every other open PR's infra-bucket job (the failing alpha_decay tests are baseline-shared).
- **Risk.** Trivial.

### PR #95 — `ops: boot-time hardening (PM #10/#11/#12)`

- **Base.** `c0f8ebf` (= main HEAD)
- **Branch.** `claude/2026-05-15-pm-hardening-v2`
- **Scope.** 3 boot-time hardening items:
  - `sibyl-env-readable.service` + `scripts/check_env_files_readable.sh` (PM #10)
  - `sibyl-binary-smoketest.service` + `scripts/check_required_binaries.sh` (PM #11)
  - `scripts/outage_snapshot.sh` (PM #12)
- **CI status.** Local `bash -n` passes
- **Recommendation.** **MERGE** after #94. Postmortem actions. Closes 3 P-tracks from 2026-05-13.
- **Risk.** Read-only checks; new unit fires on failure → operator visibility, no auto-action.

### PR #88 — `ci(ocaml): pin to 5.2.0 — 5.1.1 yanked from opam`

- **Base.** `bd64535` (stale by 1 commit; rebase OK)
- **Branch.** `claude/2026-05-14-fix-ocaml-yanked-compiler`
- **Scope.** `.github/workflows/*` pin
- **Recommendation.** **MERGE.** Unblocks #83/#86/#87 OCaml CI. Operator should rebase those three after merge.
- **Risk.** None — version pin only.

### PR #87 — `docs(audit): 2026-05-14 dashboard re-examination`

- **Base.** `f51f5b9` (stale by ~6 commits)
- **Branch.** `audit/dashboard-2026-05-14`
- **Scope.** 9 markdown docs + 23 sanitized JSON snapshots. Doc-only.
- **Recommendation.** **MERGE.** This audit (`2026-05-15-pipeline/`) cross-references rather than duplicates. Two adjacent audit dirs (`2026-05-14/` and `2026-05-15-pipeline/`) is fine — each covers different surface.
- **Risk.** Doc rebase may surface conflicts with this audit's `00-summary.md` if files overlap — they don't, this is `2026-05-15-pipeline/`.
- **Operator note.** The P0 it identified (halt-panel split-brain) is **already closed** in main (PRs #89/#92/#93). The PR body lists fixes that have shipped; readers will be confused without a "POST-RESOLUTION" header. Phase B item: edit the PR body to add a current-status banner.

### PR #86 — `feat(monitoring): IBKR probe per-stage diagnostic logging (R-P1-4)`

- **Base.** `5b023c6` (stale by ~10 commits)
- **Branch.** `claude/2026-05-14-rp14-ibkr-stage-logging`
- **Scope.** One log line on every `IbkrConnectivityMonitor` state transition with probe stage info
- **CI status.** "19/19 ibkr_connectivity tests pass + ruff clean" per body
- **Recommendation.** **MERGE** after rebase onto main.
- **Risk.** Lower journald cardinality risk (state-transition-only).

### PR #83 — `deploy(ops): PM #13 zombie timer + PM #14 paper-trader guards`

- **Base.** `5b023c6` (stale by ~10 commits)
- **Branch.** `claude/2026-05-14-pm13-zombie-check-timer`
- **Scope.** 2 commits:
  - `sibyl-zombie-check.timer` (OnBootSec=2min + OnUnitActiveSec=1h)
  - 15 paper-trader `ExecStartPre` pwd guards
- **Recommendation.** **MERGE** after rebase + #94/#88 first.
- **Risk.** New `ExecStartPre` may surface latent wrong-cwd issues on restart — that's the point; mitigate by restarting paper traders during low-volume hours.

### PR #47 — Copilot SSH-key short-circuit (draft)

- **Base.** `d9a763b` (very stale — base is from 2026-05-12)
- **Branch.** `copilot/upload-ssh-key-setup`
- **Scope.** Add deterministic short-circuit in `llm_nlq.answer()` for SSH-upload requests + PR-without-owner/repo requests.
- **State.** **DRAFT** — Copilot-authored, no human follow-up since 2026-05-12 (3 days idle).
- **Recommendation.** **CLOSE.** Out of pipeline-audit scope. The behavior the PR adds (deterministic short-circuit in `llm_nlq`) is reasonable but isn't part of the autonomous-loop or trading paths this audit covers. If `llm_nlq` work resumes, file a fresh PR off main.

## Merge order

```
PR #94 (alpha_decay fix) — merge first
   ↓
PR #88 (OCaml pin) — unblocks OCaml CI for the older branches
   ↓ (rebase #83/#86/#87 onto main)
PR #83 (PM #13/#14)
PR #86 (IBKR stage logging)
PR #87 (dashboard audit doc) — optionally edit body to flag P0 already-closed
PR #95 (boot-time hardening)
```

Close PR #47 in parallel.

## Recommendations summary

| PR | Action |
|---|---|
| #94 | Merge first |
| #95 | Merge after #94 |
| #88 | Merge (parallel) |
| #83 | Rebase + merge |
| #86 | Rebase + merge |
| #87 | Rebase + add status banner + merge |
| #47 | **Close** |

The audit doesn't merge any PR — operator decides + executes.
