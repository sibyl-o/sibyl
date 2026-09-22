# Session handoff — 2026-09-05/06

## What this session did

Reviewed and repaired three open equities PRs, all feeding **TODOS VS-20**, which will derive
a live trading halt floor as `reference − k·sd`. That framing ranked every finding: **any
defect that narrows the measured dispersion raises the floor and halts a healthy book.**

### PR #2091 — the revalidation gate (branch `claude/revalidate-2026-09-02`, 3 new commits)
- Durable proof the gate had **never produced a verdict**: `model_revalidations` holds exactly
  ONE row ever — a hand-authored 2026-05-10 proof row carrying the retired 0.1391.
- Three live defects, two found by querying systemd's **rendered** `ExecStart`, not the file:
  the unit invokes `sibyl revalidate-equities` (does not exist); `%s` is the user-shell
  specifier so Slack rendered `/usr/bin/zsh` three times; and **systemd consumes `$?`**, so
  `EXIT=$?` became `EXIT=` and every verdict reported exit 0. Only unit of 274 using `$?`.
- Fixed by deleting the shell from `ExecStart` (bare path; Slack moved into the runner behind
  one `finish()`). The old suite's bash-syntax check `.replace("%%","%")`'d the escaping away —
  re-introducing `%s` left all 59 tests green; it now reddens 5.
- **Band restatement 0.0478/0.0394 WITHDRAWN** — a peer session's standing F20 ruling (no
  numeric band before VS-20 without an operator-signed prereg ID), and independently invalid:
  mis-scaled 7–10× (within-run SE gating a between-run draw) and mis-centred (0.0563 is the
  largest draw on record; 0 PASS of 9 on replay). Retired bands kept, labelled RETIRED BASIS.
- Operator **blessed exit 3** (`SuccessExitStatus=0 3`) — #2010's no-blessing argument assumed
  exit 3 is rare; with retired bands it is the guaranteed quarterly outcome. The blessing pays
  for itself: a page attempted-and-failed on the advisory escalates 3 → 10.

### PR #2113 — draw-series harvester + the trainer hook (branch `claude/drawseries-2026-09-05`, 5 new commits)
- 7 review findings fixed, then an **11-agent adversarial workflow refuted 6 of the 7** — three
  were regressions the first fix introduced.
- Substantive: v7 admitted as a peer retrain when it is a RE-SCORE
  (`artifact_trained_on_basis="per_ticker_phase"`); determinism replicates minted independent
  draws (8 rows / 4 runs, seed sd 0.0278 → 0.0154); `models/_archive/` invisible to the default
  walk; `METADATA_MISSING` unreachable; NaN reaching an append-only file as a bare token; and
  the trainer's no-data sentinel (`rank_ic=0.0, n_periods=0`) admitted as a real draw (−18% sd).
- **Trainer hook shipped.** The contract moved to `src/sibyl/domains/equities/draw_series.py`
  (script became a CLI over it) because reimplementing an identity hash is how two writers
  drift. `append_live_row` reads back the `metadata.json` just written through the SAME parser —
  identical by construction, inherits every refusal. A second panel found the fail-soft contract
  covered raising but not **mis-targeting**: a CWD-relative default path + `mkdir(parents=True)`
  meant a trainer started elsewhere SUCCEEDED into an orphan file. Now repo-anchored, scoped to
  the canonical models root, `flock`ed, scan-capped, and logging on failure AND refusal.

### PR #2112 — LambdaRank early-stop diagnostic (1 new commit)
- `stop_on_rank_ic` correlates against 4-level integer GRADES, not the continuous target, so
  the arm cannot answer its own question. Its CI red was `ModuleNotFoundError: lightgbm` —
  the `crypto-ml` extra, absent from the `domains` shard. Guarded with `pytest.importorskip`.

## Verified on gmk (over Tailscale)
12 rows → **9 distinct observations**; weeklies sd 0.0369, frozen-store seeds 0.0278,
quadrature 0.0462. The collapse rule measured rather than argued: over 9 observations a −2σ
floor sits at **−0.0361**; over the 12 raw rows at **+0.0031**, which 4 of 8 non-treatment
draws fall below instead of 2 — the replicate bug would have **doubled the halt rate**.

## CI triage (the reusable finding)
Of 5 red PRs, **4 carried verdicts predating the fix that already landed**. `test_a6_derivation`
timed out at the GLOBAL 60s because those runs pre-date #2092's 240s conftest (#2085's failing
run was 7 hours before it merged). `actions/checkout` takes the merge ref on `pull_request`, so
`gh pr update-branch` clears them with zero code — applied to #2085 and #2066.
**A check result has no visible age**: 16 of 18 open PRs are behind main (up to 130 commits,
verdicts as old as 08-17), and GitHub renders a three-week-old red identically to a fresh one.

## Open / next
- None of #2091, #2112, #2113 merged. #1874 genuinely conflicts (130 behind); #2046 is a
  do-not-merge draft.
- `draw_series.py` + the two scripts are UNMERGED — deliberately absent from CLAUDE.md's module
  map and `docs/KEY_CLASSES.md`; write those entries WITH the merge.
- Suggested next move: triage the 18 open PRs into land / close / needs-work. Inventory is what
  generates stale reds; tooling only annotates them.

See `mem:systems/equities_measurement_chain_2026-09-06`.
