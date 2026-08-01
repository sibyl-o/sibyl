# Session 2026-07-31/08-01 — amendments 02/03 merged; #1593 deploy postcondition through 6 panel rounds + a human review

## Shipped (merged)
- **#1597** amendment 02 — the LIVE non-quarantined `strategy_trials` count (52) governs Gate 2, not the frozen 12. Standing rule for future ambiguity is deliberately worded around CHECKABLE properties: trigger is "the text admits two defensible readings" (not "the operator noticed" — an unverifiable mental event), tiebreak is "less favourable to GO, assessed ex ante from the mathematics" (not "against the operator's preference" — unfalsifiable). §4a POSTPONES a look whose registry is unreadable rather than proceeding on a pin; §4b binds Gate 2 to `status == verified_pinned`.
- **#1601** amendment 03 + the §4 kill-path repair. `_load_kill_states` returned `{}` on every run — four writer/reader mismatches, and (4) was decisive: writer emitted the bare manifest name, reader expected the `ocaml_` stem, and since every active options arm is `runner="ocaml"` the key sets did not intersect AT ALL, so fixing 1–3 alone would have looked fixed and matched zero sleeves. Recorded despite the unfavourable direction (VALIDATED was more reachable than intended; a sleeve that gave back 193.4% of base was eligible).
- Runbook `docs/runbooks/killpath-repair-deploy.md` — the reader now REFUSES a pre-fix artifact; that hard-fail is the feature, regenerate rather than relax.

## OPEN: #1593 (draft, all 10 CI checks green, 13 commits, MERGEABLE)
The deploy postcondition. Origin: a deploy printed "Deploy complete" over an entirely stale fleet.

**Six panel rounds, each finding the same disease one level up** — command status → single-shot verdict → per-scope lister status → set membership → verdict totality — and each round's fix introduced the next round's instance. Ended at: every passing bucket carries POSITIVE PROOF, every absent-or-failed query lands fatal.
- Round 5: an evidence FLOOR. `current=0 stale=0 silent=0 unstamped=51` satisfied every check and was byte-identical to the live gmk measurement taken while nothing was wired. `SIBYL_DEPLOY_ALLOW_UNVERIFIED=1` is the named bypass.
- Round 6: `Result=success` does NOT prove a worker finished — a cleanly-stopped unit, a `Restart=always` daemon mid-restart, and a daemon that exited 0 and never returns all report it. `Type` cannot discriminate (lister already filters oneshot ⇒ dead code) and neither can `Restart` (`on-failure` does not restart after a clean exit, so a DEAD on-failure daemon is indistinguishable from a completed worker — live on this fleet, n=1). Resolved by requiring a DECLARATION (`SIBYL_DEPLOY_FINITE_UNITS`).

**Refuted by measurement, do not re-file:** 4/6 legs called `[ "$x" -eq 2 ] && fail` a `set -e` abort (a false `&&` list at top level is EXEMPT — measured, bash 5.3); one called the `mapfile` herestring a phantom-element bug (`$( )` strips trailing newlines). CONFIRMED: the lister's "2 = could not ask" contract held only because the caller used `$( )` — a bare call returns systemctl's raw status (measured rc 1), so `|| rc=$?` now makes it a property of the function.

**The human review (7 findings) beat all six panel rounds**, because it looked at the deploy TRANSACTION rather than at `verify_scope`. All confirmed against source:
1. default convergence would SIGTERM 9 shared-account options engines; each flattens EVERY `us_option` position the account reports (reproduced live 2026-07-30 — an engine owning nothing placed 2 buy-to-close orders against a sibling's short puts). Protection existed for ONE unit and in SYSTEM scope while all 9 are USER scope.
4. `daemon-reload` re-reads INSTALLED units (plain copies under `~/.config/systemd/user`, verified: regular files, not symlinks) and nothing installed them — so this PR's `EnvironmentFile=` would never have reached systemd, and the floor would have hard-failed the first real deploy.
5/6. the post-merge path (`restart_stale_daemons.sh`) never rewrote `build.env` (daemons reported the PREVIOUS sha for their whole lifetime), never synced units, was blind to `deploy/systemd-user/` and `ocaml/` changes, and still discarded the lister status at the one call site round 3 never reached.
2/3/7. `build.py`: non-object JSON (`[]`/`null`/`"sha"`) raised AttributeError past the `(OSError, ValueError)` catch and escaped a fail-soft boundary AFTER an order was placed; the measurement row resolved the CHECKOUT not the process; `build_provenance()` was eager.

**LESSON (the durable one):** increasingly fine-grained analysis of one function cannot find defects that live at its BOUNDARIES. Six rounds refined `verify_scope` while the real defects were in which units get restarted, which artifacts get installed, and which sibling scripts share the contract.

## Key invariants now enforced
- `scripts/lib/build_stamp.sh` = ONE build-provenance writer, shared by `deploy-local.sh` + `restart_stale_daemons.sh` (two writers of one artifact drift).
- `sibyl_unit_flattens_on_stop` (scripts/lib/systemd_targets.sh) = DERIVED, not a name list: ExecStart runs `paper-alpaca` AND KillSignal != SIGKILL. `sibyl-strat@` is a template, so a roster would miss the next instance. Measured live: 9 held / 29 kept.
- **The actuator and the verifier resolve uncertainty in OPPOSITE directions, on purpose.** Actuator: could-not-ask EXCLUDES (safe default is inaction — skipping leaves a unit on old code, which the postcondition reports honestly; restarting on a guess can move money). Verifier: could-not-ask is FATAL (safe default is refusal).
- `build_sha_pinned()` = env-only for the MEASUREMENT path, matching `trade_log.ml` (`Sys.getenv`, no fallback). The two writers of `data/options_trades.jsonl` had been emitting the same key with different meanings.

## gmk (08-01 07:37) — NOT a freeze
`tailscale0` went unmanaged 07:36:24 → `resolv.conf` lost nameservers → 204 name-resolution failures in ~40s → unreachable over tailscale. It was HEALTHY and still writing journal entries right up to the power-key press; a hung box stops logging. Answered on **#1612**: the 5 failed units are a boot-ordering race (sibyl user units order on `network-online.target`; PG is a Docker container that comes up later), all self-healing.
Filed **#1613**: `sibyl-process-watchdog` detects flapping correctly and exits 1 to SAY so, so "found a problem" and "I am broken" are the same systemd state.
Also noted: `sibyl-tournament@crypto_conservative` OOM-killed 3× (Jul 29 / Jul 31 / Aug 1), `CONSTRAINT_MEMCG`, contained — those runs silently produced nothing.

## Next
- #1593 needs a merge decision: round-7 panel on the accumulated diff (6 commits of new code since round 6), or merge on adjudication. `just safe-merge 1593`.
- Delete local ref `backup-identity-rewrite` (cd33a739) after merge — retained as the pre-rewrite backup.
- Deploy ordering after merge: the runbook's regenerate step, and note gmk has NOT been deployed with any of this.
