# Self-measurement hardening: options kill-path + meta-loop resolver — Design

**Date:** 2026-08-05
**Status:** Approved (operator: "yes start on 1 and 2", 2026-08-05; refinements below discovered during verification and noted per-item)
**Origin:** flywheel RSI assessment (7-agent workflow, 2026-08-05) — panel-ranked moves #1 and #2.
**Scope:** one PR, two commit series. `scripts/write_options_sleeve_returns.py`, `src/sibyl/trading/sleeves/scoring.py`, `src/sibyl/monitoring/incident_digest.py`, `src/sibyl/learning/kill_switch_investigator.py`, `src/sibyl/learning/playbook_store.py` (read-mostly), new `scripts/resolve_playbook_applications.py` + `deploy/systemd-user/sibyl-playbook-resolver.{service,timer}`, tests.

## Verified facts this design rests on (all confirmed against source + gmk live state 2026-08-05)

1. **The crash** (`journalctl --user -u sibyl-options-sleeves`, Aug-04 run): the kill-criteria loop iterates ALL active manifest arms; for the python arm (unscored this run) it calls `score_sleeve` (script:516) → `register_challenger` (scoring.py:43) → `ValueError: max_active=10` (tournament.py:488) because the 10 ocaml sleeves fill the board exactly. The single family-level `try/except` ("kill-criteria evaluation failed — skipped") aborts the WHOLE loop: `kill_recommendations.json` is never written, mid-loop verdicts (incl. butterfly 357.9% / gamma_scalp 670.7% drawdown) are discarded. This resurrects the exact "non-evaluable arm blocks the campaign FALSIFIED branch" failure the 2026-07-31 change was written to fix.
2. **The main scoring loop has the same latent bomb** (script:367-370, no try/except): any NEW manifest sleeve name would crash the entire oneshot at the same registration.
3. `points_written: 0` today is the honesty floor working (n_obs=19 < MIN_OBSERVATIONS=30, points REFUSED not faked) — NOT the bug. A naive "0 points ⇒ fail" tripwire would false-alarm until ~mid-September.
4. The oneshot exits 0 unconditionally (`main()` → `return 0`); systemd logs "Finished" on a run whose kill evaluator crashed. Silent-zero class.
5. `evaluate_kill` (kill_criteria.py:46-79) already tolerates `psr=None`/`n_obs=0` — drawdown criteria still evaluate from NAV history; a PSR-floor-only arm (the python arm) silently becomes unkillable when psr is None, so a scoring failure must stamp an explicit reason on the verdict.
6. **Playbook contradiction settled**: `SIBYL_PLAYBOOK_AUTODEPRECATE` is unset on gmk; the 13/16 deprecated rows came from the weekly synthesis SUPERSEDE path (store.py:426 — healthy versioning), not auto-deprecation. All 16 rows have `times_applied=0`, `success_score=0.000` — because `record_application` is only ever called with `status="pending"` (KSI:837) and nothing ever resolves them (store.py:43-48 documents this exact disease).
7. **Move 2(c) from the assessment is ALREADY IMPLEMENTED**: `recompute_scores` (store.py:378-420) quarantines auto-deprecation behind the env flag AND `MAX(times_succeeded)>0` fail-safe AND `times_applied >= DEPRECATE_MIN_APPLICATIONS`. No change needed — PR body documents this.
8. `pr_url` (KSI:393) is never persisted anywhere durable — packet artifact `<artifact_dir>/<trip_id>.json` lacks it; applications are recorded as `ref="trip:<id>"` pending BEFORE the outcome exists (by design; the resolver was never built).

## Commit series A — options kill-path + exit honesty (Move 1)

**A1. Root fix — board sized to the family.** `run_once` constructs `StrategyTournament(..., max_active=max(MAX_ACTIVE_CHALLENGERS, (family_size or 0) + n_reserved_slack))` with slack 2. The manifest family (incl. the python arm) always fits; the cap still bounds runaway registration.

**A2. `score_sleeve` never aborts a caller.** Registration moves behind a helper that (a) no-ops when present, (b) on `ValueError` logs `ERROR` and returns False; scoring proceeds (`score_round_for_strategy_pnl` needs no registration); `record_round` is skipped when unregistered. The function returns `(RoundResult | None, degraded_reason | None)` — callers aggregate reasons. (Signature change is internal; both call sites are in the driver.)

**A3. Kill-loop per-arm isolation.** Each arm's score+evaluate wrapped in try/except: a failure appends a REAL `KillVerdict` via `evaluate_kill(row, nav_history, psr=None, n_obs=0)` with an appended reason `scoring failed: <exc>` marked in a new `non_evaluable` field on the verdict dict (added post-`asdict`, so `KillVerdict` itself is untouched), and records the arm in `degraded`. The family loop always completes; `kill_recommendations.json` always writes; non-evaluable arms are VISIBLE (per §5 they block the FALSIFIED branch — honestly, in the artifact).

**A4. Exit honesty.** `run_once` summary gains `degraded: list[str]` (scoring failures, kill-eval failures, registration failures). `main()` exits 1 iff `degraded` non-empty OR (`points_written == 0` AND some scored sleeve has `n_obs >= MIN_OBSERVATIONS`). The n_obs guard makes the tripwire immune to the honesty-floor period (fact 3). systemd then records failure → existing service-failure digest surfaces it.

**A5. Options measurement-writer release clock.** `load_release_clocks` gains `options_writer`: file-based — `data/research/kill_recommendations.json` age + `non_evaluable` count parsed from it (D10: builder reads snapshots, never re-reads the world). `_release_clock_lines` renders: OK (age < 26h AND non_evaluable == 0), STALLED (age ≥ 26h), DEGRADED (non_evaluable > 0), UNKNOWN (file unreadable) — UNKNOWN never renders OK; a populated clock defeats empty-day suppression (existing contract).

## Commit series B — meta-loop measurement (Move 2)

**B1. pr_url writeback.** After `_open_pr` succeeds (KSI:401), rewrite the packet artifact atomically with `pr_url` + `pr_opened_at` (reuse `_write_packet`'s tmp-replace). Fail-soft (a writeback failure logs, never kills the investigation). The artifact becomes the trip→PR join the resolver reads.

**B2. Resolver.** New `scripts/resolve_playbook_applications.py` (pure core + thin CLI, tested directly):
- Inputs: playbook rows with pending applications (`PlaybookStore.pending_applications()` — new read-only method: SELECT id, applications FROM playbooks, filter status=='pending' in Python; no schema change), the artifact dir, `gh` CLI, now().
- For each pending `trip:<id>`: packet artifact gives `pr_url` + `signature`. No artifact or no pr_url → stays pending (investigation-only trips resolve `failed` after GRACE_DAYS=14 with reason `no_pr`? NO — an investigation that produced no PR is not the playbook's failure; leave pending forever is also wrong. Decision: applications whose trip produced no PR resolve `failed` only when a same-signature trip RECURRED ≥1 day after the application; otherwise stay pending. Conservative: never credit success without a merged PR).
- With pr_url: `gh pr view --json state,mergedAt,closedAt`. Merged: if ≥ `QUIET_DAYS=7` elapsed since mergedAt AND no same-signature packet artifact newer than mergedAt → `succeeded`; a newer same-signature artifact → `failed`. Not yet 7d → pending. Closed unmerged → `failed`.
- Recurrence source = artifact dir (same-signature packets). Known blind spot, documented: recurrences swallowed by the 24h dedup window leave no artifact; acceptable — direction of error is "slower to credit success" only when artifacts missing... actually a missed recurrence CREDITS success wrongly. Mitigation: QUIET_DAYS=7 » 24h dedup window, so any persistent recurrence re-artifacts within the quiet window. Residual risk: a single recurrence inside 24h post-merge then permanent silence — tolerable (the trip class did effectively stop).
- Ends with `store.recompute_scores(auto_deprecate=True)` (still env-quarantined).
- Exit: 0 with a summary line `resolved=N succeeded=N failed=N pending=N`; nonzero on store/gh hard failure.

**B3. Units.** `deploy/systemd-user/sibyl-playbook-resolver.service` (oneshot) + `.timer` daily 12:15 ET (before the Sun 12:30 playbook-synthesis so distillation sees fresh outcomes weekly).

**B4. Improvement-loop release clock.** `load_release_clocks` gains `improvement_loop`: dispatch-listener `ActiveState` (via existing `run_cmd` systemctl pattern), KSI artifact-dir newest-mtime age, resolver summary sidecar age (`data/research/playbook_resolver_last.json`, written by B2 each run). Render: each sub-source UNKNOWN-never-OK, one line.

## Out of scope
- Relighting dispatch / ops-tickets bridge (operator intent check first — arms-down context).
- Any change to scored series, sleeve booking, trial counts, manifest rows (pre-Aug-8/Aug-19 freeze).
- Auto-deprecation enablement (stays env-quarantined).
- The `SIBYL_KILL_ENFORCE` actuation path (ADR-005: observe-only forever until staged policy).

## Testing
- Unit: board sizing (family 11 → cap 13); score_sleeve degraded-tuple on full board (still returns RoundResult, no record_round); kill loop completes past a raising arm with a non_evaluable verdict + kill_path written; exit-code matrix (degraded/points-written × n_obs floor); clock renderers (OK/STALLED/DEGRADED/UNKNOWN); pr_url writeback atomicity + fail-soft; resolver decision table (merged+quiet→succeeded, merged+recurred→failed, closed→failed, young→pending, no-pr+recurred→failed, no-pr quiet→pending); pending_applications extraction.
- Mutation checks: remove per-arm try/except → kill-loop test reddens; remove n_obs guard → honesty-floor test reddens; remove writeback → resolver join test reddens.
- Live verify (post-merge, gmk): next 18:15 sleeves fire exits 0, kill_recommendations.json written with 11 arms incl. python arm verdict; resolver first run leaves everything pending (no artifacts with pr_url yet) and writes its sidecar.
