## 20:45 EDT 2026-09-05 | /sync close: A9 launch chain ARMED on 2690f293; fires ~00:45

**OPEN — Sep-22 NFL-props look (calendar-gated, prereg §1 LOCKED):** Kalshi n=19 GO/STOP look ~2026-09-22 via `scripts/score_nfl_prop_history.py` against the §4 bar (excess ≥ +0.01 AND Brier ≤ 0.25). SIGN CONVENTION (a panel leg once inverted this — do not repeat): excess = market − model; NEGATIVE ⇒ market better ⇒ STOP-direction. Detail: mem systems/nfl_props_observer_2026-08-30.

State to inherit: gmk sibyl-a9-baseline recording since 17:15:53 (exit 4 expected ~00:45) -> sibyl-a9-chain launches sibyl-a9-c4 --workers 16 automatically (§6 gates re-fire; ~282h all-in vs 336h; VERDICT ~2026-09-17). Confirm ignition: `ssh gmk-ts systemctl --user is-active sibyl-a9-c4`. **TAILSCALE GOTCHA: off-LAN, `ssh gmk` (192.168.1.5) times out — use `ssh gmk-ts` (100.77.241.4, same user/key). Runners-online + LAN-dead = dro is remote, NOT a gmk outage (both 09-05 "outages" were this).** F26 = GLM catch-up leg (operator-directed): confirmed all five invariants, caught the refusal-manifest worker_pids false-0 (fixed #2124). VS-20 calibration inputs banked (see auto-memory wave3b appendix): nine corrected-basis draws, mean -0.0028, scatter 0.028-0.044; both candidate band pairs unpassable on replay. Peer sessions: #2091 edits closed per my F20 ruling by "verify-agent-band-changes" (bb9dc0541, unmerged); revscope branch = operator's call. OpenAI codex leg usage-capped until Sep 7.

## 17:25 EDT 2026-09-05 | A9 ARC COMPLETE: amendment signed, parallel driver merged, gmk chain LIVE to launch

Operator adjudications 09-05: "#2093 stands, supersede #2087" (PR #2103 f24cee5a; two parallel operator signatures 4min31s apart, both real, collision resolved not rewritten) → "sign it" → Amendment 1 REGISTERED (#2114: 336h @ W=16, serial islands, hard identity gate) → #2120 merged (amendment-gated parallel driver, 276 tests, W=2 byte-identical via real spawn pool). Panels F23/F24/F25 raw-persisted + adjudicated (F25's convergent CRITICAL — baseline mode ceiling-deadlocked — fixed with registered-scale proof). OpenAI codex leg usage-limited until Sep 7; GLM still unpaid.

gmk (HEAD 2690f293 after the F26/GLM fix #2124 — refusal manifests record the live worker-pid tally; chain paused+re-armed around that deploy): sibyl-a9-baseline RUNNING since 17:15:53 (W=1 digests, ~7.4h, exit 4) → sibyl-a9-chain auto-launches sibyl-a9-c4 --workers 16 on success (§6 gates re-fire fail-closed; expected ~282h all-in < 336h). STUDY COMPLETION ≈ 2026-09-17. Watch: systemctl --user status sibyl-a9-{baseline,chain,c4}; artifacts data/research/rsi_a9_c4/. Verdict branches per prereg §7 (VACUOUS predicted likelier); VALID licenses only A10 + a fresh-collection prereg.

## 15:45 EDT 2026-09-05 | sibyl-2d closeout — "do all" batch DELIVERED: re-stagger deployed, atomic checkpoints live, A9 two-signature collision adjudicated, docs synced

Operator "do all" on the parked queue (five items), all closed:

- **#2100 MERGED + DEPLOYED** (4ab6875b, gmk 19:04Z via `gmk-ts`): NFL weekly retrain Sun 03:00 → 06:30 UTC (clears mlb's oneshot worst case ~06:12). NEXT verified Sun 2026-09-06 06:30 UTC (+291s jitter). Deploy fired ONE accepted catch-up retrain (fail-closed gate; ran the fresh #2101 code): **stamp REMOVAL causes the catch-up fire, it does not prevent it** — new runbook `docs/runbooks/systemd_timer_calendar_change.md` (single sequence: stop → cp → PRE-TOUCH stamp → daemon-reload → start → verify NEXT).
- **#2101 MERGED** (4839914b): atomic checkpoint saves for the dl-experts weekly-retrain blast radius (5 crypto v17 model dirs OVERWRITTEN LIVE weekly; normalizer lives in config.json → the old crash window loaded silently wrong). New root-level `src/sibyl/atomic_io.py`; final design = **`atomic_checkpoint_save` with config-FIRST/weights-LAST commit order** (every crash state fails loud incl. over legacy hashless artifacts), streaming sha256 both sides, dir fsyncs, `S_IMODE`+chown carry (the root/0600 trap: `sibyl-retrain-dl-experts.service` has NO `User=` — tracked as **TODOS CKPT-FU-1 P1**). Also CKPT-FU-2 (~12 out-of-radius sites), CKPT-FU-3 (consumer behavior on `CheckpointIntegrityError`), PREREG-FU-1 (mechanical registration-collision check).
- **A9 TWO-SIGNATURE COLLISION found + adjudicated**: #2087 (`DRAFT-...a9-c4-tolerance-calibration.md`, p95, signed via sibyl-61's pre-compaction arc) merged 4m31s after my #2093 (q90, the doc the merged driver #2097 binds exclusively). Operator: **"#2093 stands, supersede #2087, then profile and re-probe"** — header landed as **#2103** (f24cee5a, sibyl-61). C4 profile/re-probe remains sibyl-61's (§7.5-licensed; feasibility STRUCTURAL_REFUSAL stands: 4,417.5s/corpus → 3,929h vs 24h).
- **VS-11 confirmed DONE elsewhere** (gate signed via #2088 09-02) — TODOS checked.
- **Docs synced**: #2104 + #2116 (SESSION_LOG 09-05 entry, WORKLOG week bullets + incidents, TODOS: VS-11 + GMK-RETURN-1 checked, 5 new follow-ups filed). #2116 auto-merges on green (watcher armed at close, operator-authorized).
- **gmk was NEVER down** (21-day uptime): the Mac's LAN route (192.168.1.5) broke; **use `gmk-ts` (Tailscale 100.77.241.4)**. NFL-props accrual verified healthy (hourly capture live, ~103K rows) — **Kalshi n=19 look ≈ Sep 22 on track**.
- Worktrees cleaned: shepherd/restagger/checkpoint/docs removed + branches deleted. KEPT: `sibyl-a9c4` (sibyl-61's ledger lives there), `sibyl-docs2` (until #2116 merges).

Cross-session lessons (auto-memory): uncommissioned worktree changes ⇒ check OTHER SESSIONS first (ListAgents) — two SDD controllers interleaved 09-02; stamp-file semantics inversion; LAN-vs-host outage discrimination.

**OPEN for next sessions**: CKPT-FU-1..3, PREREG-FU-1 (TODOS); C4 profile/re-probe (sibyl-61); MLB successor forward-watch (per #2088); VS-19/VS-20; NFL props Sep 22 look; Sunday 06:30 UTC slot's first scheduled fire = tomorrow.

---

## 07:55 EDT 2026-09-05 | A9 CHAIN: driver MERGED (#2097, 7a0e6ac6); launch REFUSED by its own feasibility gate — OPERATOR DECISION PENDING

Operator authorized the full A9 calibration chain 09-02 17:09. Delivered: driver built via SDD (6 tasks, 2 controllers reconciled after a cross-session collision — sibyl-2d stood down cleanly), 210 tests, ~20 mutation-verified pins, fable whole-branch APPROVED, 7-leg F22 panel (6 returned; GLM 429 unpaid; raw legs .claude/handoff/2026-09-03/; every claimed CRITICAL refuted against the prereg text; 19 findings adopted as e3039a3a), merged 09-03 08:14 as 7a0e6ac6, gmk pulled + verified.

**LAUNCH BLOCKED BY THE REGISTERED §6.1.6 GATE:** probe measured 4,417.5s (~74 min)/corpus -> 3,202 x 74min = 3,929h vs the 24h A9-Q3 ceiling (~164x). STRUCTURAL REFUSAL, sealed artifacts in gmk:data/research/rsi_a9_c4/. The ~27s/corpus assumption behind Q3 was never measured pre-signature — the probe exists for exactly this.

**NEXT (dro's call):** (1) profile + optimize A9-side hot path (prime suspect: §2.2 seam identity rebuilds every event ladder per proposal) then re-probe — §7.5-LICENSED, no amendment needed if it fits 24h; (2) parallelize corpora + signed ceiling amendment (A7 sweep precedent); (3) signed R-reduction (weak — guts MC precision); (4) close the lane. Session cut twice by machine sleep + API 529; gmk unreachable at close (SSH timeout).

**gmk OPERATIONAL STATE:** HEAD 7a0e6ac6 (now 4ab6875b post-09-05 deploys); sealed run-4 corpus MOVED to data/research/.sealed-aside/rsi_run4_a7 (seal 0b342b41 verified before+after; restore = plain mv; §4.4 requires it out of the working set for any A9 run). SDD ledger: sibyl-a9c4 worktree .superpowers/sdd/2026-09-02-a9-c4-driver/progress.md (20 rulings). Worktree sibyl-a9c4 KEPT (branch merged; ledger + reports live there).

# Session handoff — 2026-09-01/02 (VS-10 + VS-13 shipped AND merged; VS-4/VS-11 drafted)

## 2026-09-02 afternoon — sign-offs + F20 consensus execution (operator: "yes draft signed… go")
- **#2087 (A9)** signed (⚠️ quantile = p95 per recommendation) — **SUPERSEDED 09-05 by operator adjudication (#2103); #2093 is the operative A9.** Its §5 chain is dead with it.
- **#2088 (MLB gate)** signed as v3 — sign-off diligence found the 08-09 weekly retrain had registered `mlb_20260809` STRAIGHT TO PRODUCTION ungated; §0b records it; **demoted at signature**; floor re-based to absolute legs + Brier≤0.25 + acc≥0.53.
- **Panel consult F20 (7/7 both)**: VS-10 §8 → accept-unanswerable; VS-15 → replace-with-noise-aware-gate, interim HALT demotion.
- **F20 execution = PR #2096**: §8 closure entry; `equities_revalidate.HALT_AUTHORITY=False`; `festina_ic_alert.sh` → collapse-only −0.02; ADR-002 §5.1 note; **TODOS VS-20** (K-seed floor, due before the 2027-01 fire).
- **ALL LANDED: #2087 + #2088 + #2096 MERGED; gmk carries HALT_AUTHORITY=False (the 2026-10-01 fire is defused).** Open: MLB gate's next-weekly candidate + forward-watch; VS-19 (digest wiring); VS-20.

## VS-10 (2026-09-01/02) — the dangling shadow label became a pre-registered paired retrain; trial ran and STOPPED AS DESIGNED
`equities_v8_use_meta_features_2026-05-31` had NO artifact anywhere; 0.158 quarantined across 22 files; label VOIDED; pre-reg LOCKED at #2080's merge. Trial (sibyl-da/61 chain): determinism license GREEN → **verdict INVALID at the feasibility gate** (noise floor 0.0227 vs 0.0100, above the extension band; NO treatment trained; question UNANSWERED BY DESIGN). §8 arithmetic in docs/adjudications/vs10/ (re-run rail ±0.045, or ~16 seeds — operator decisions). VS-15 defused via #2096.

## Standing lessons
- A registry label with no artifact is a corpse the canary reads as "no evidence yet" (VS-16 defenses).
- Binding claims rest on MEASURED determinism (trial-level hash-chained ledger; license bound to store+configs+code/runtime identity).
- Corrected-basis weekly draws of the equities recipe: sd ≈ 0.03–0.04 — a one-shot "clears 0.0563" is a coin flip; hence feasibility gates.
