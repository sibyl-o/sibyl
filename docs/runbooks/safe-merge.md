# Safe-merge — the preventive red-main guardrail

## The gap

This repo is **private**, so GitHub branch protection / required-status-checks
are Pro-gated: the API returns `403 "Upgrade to GitHub Pro or make this
repository public"`. There is **no server-side block** on merging a PR whose CI
is red. The merge button (and `gh pr merge`) will happily land a red PR on
`main`.

The 2026-06-03 red main was exactly this: PR #674's `test (non-domains)` shard
was already failing and it was merged anyway — a reflex click past a visible
red ✗.

The existing controls are **detective / corrective**, not preventive:

| Workflow | When it fires | What it does |
|---|---|---|
| `notify-red-main.yml` | CI/Test go red **on main** | Telegram page to the operator |
| `ci-fail-dispatch.yml` | CI/Test go red **on main** | Spawns a Claude session to draft a fix |

Both run *after* main is already red. `safe-merge` is the missing piece: a
client-side gate on the merge itself.

## Usage

```bash
just safe-merge            # gate + squash-merge the current branch's PR
just safe-merge 678        # gate + squash-merge PR #678
just safe-merge 678 --force        # override the gate (logs why)
just safe-merge 678 -- --merge     # gate, then merge with a merge commit
# or call the script directly:
scripts/safe-merge.sh [<pr>] [--force] [-- <extra gh pr merge args>]
```

It reads the PR's `statusCheckRollup`, normalises every check to
`pass | fail | pending`, and **refuses to merge** if any *blocking* check isn't
green. Default merge method is `--squash`.

## Advisory (non-blocking) checks

Known-flaky checks warn but never block. The default advisory list is
`integration` — the postgres-service-container readiness race tracked in
**#751**. Extend it (substring match on the check name) per-invocation:

```bash
SIBYL_SAFE_MERGE_ADVISORY="integration,some-other-flaky-job" just safe-merge 678
```

## Verified behaviour

- **#674** (the incident): `test (non-domains)` fail → not advisory → **BLOCKED**.
- **#678** (the fix): only `integration` red → advisory → **ALLOWED**.

## Limits (be honest)

This is client-side and **defeatable** — plain `gh pr merge`, the web button, or
`--force` all bypass it. It targets the actual failure mode (the reflex click),
not a determined override. The only true enforcing gate needs GitHub Pro or a
public repo.
