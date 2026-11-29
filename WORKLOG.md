# WORKLOG — sibyl, weekly engineering timeline

<!-- FORMAT CONTRACT (machine-readable; keep stable):
  One `## <week_start> → <week_end>` section per ISO week (Mon → Sun), newest first.
  Fixed field lines inside every section, always present, in this order:
    **areas:** comma-separated tags from {infra, ops, models, math/stats, exchanges,
      risk, monitoring, research, docs, ci, security}
    **shipped:** bullet list; every bullet carries (#PR) refs, or (hash) for the
      pre-PR era (before 2026-03-30)
    **decisions:** bullet list (ADRs, gates, promotions/revocations, pre-registration
      freezes) — or the literal bullet `- none recorded`
    **incidents:** bullet list (what broke + the durable lesson) — or `- none recorded`
    **state:** one sentence — what was running/live at week end
  Provenance: reconstructed 2026-08-15 from git history (authoritative for `shipped`),
  docs/SESSION_LOG.md (decisions/incidents color), docs/adr/ and docs/preregistration/.
  Weeks before 2026-03-30 predate the PR workflow — refs are commit hashes.
  Maintenance: append/update the CURRENT week's section at each /sync; do not rewrite
  history sections (fix factual errors in place, note the fix in the commit message).
  TODOS.md cross-link (bidirectional, greppable):
    - anchor week = the ISO week the work SHIPPED (PR merge date), never the /sync date.
      <week_start> is that week's Monday, YYYY-MM-DD, exactly as it appears in the week
      heading here.
    - a bullet that closes a TODOS.md item cites its code inline as `(closes TODOS <CODE>)`
      — <CODE> is the item's exact id (e.g. GA-FU-2), no angle brackets. Work-closes go in
      `shipped`; decision-closes (obsolete/wontfix/superseded) go in `decisions`. One
      parenthetical per code, repeatable in one bullet:
      `(closes TODOS GA-FU-2) (closes TODOS 866-FU-3)`.
    - the matching pointer in TODOS.md: the checked-off item gains `→ WORKLOG <week_start>`.
    - at /sync, find newly checked items via `git diff` of TODOS.md since the last /sync
      commit (checkmarks are undated — do not try to infer check-off time from the file).
      An item checked off late is backfilled into the week it SHIPPED: adding a missing
      `(closes TODOS …)` citation to a past week is an allowed additive fix, like the
      factual-fix rule above — never reorganize or regenerate a past week.
  WORKLOG has NO automation feeder — nothing enqueues work from this file. (TODOS.md feeds
  the dispatch queue ONLY via explicit `(auto-dev)` tags on OPEN `- [ ]` items; see
  TODOS.md's header.)
-->

Purpose: a solo operator's cross-area timeline (infra ⇄ ops ⇄ models ⇄ math), built to
be pasted into LLM conversations as context. Ask it questions like "what was I doing in
mid-June" or "when did the equities rebaseline happen".

## 2026-11-23 → 2026-11-29

> Partial: written 2026-11-29 from that day's session only. The weeks 10-26 → 11-22 are not yet written; the next /sync fills them from git history.

**areas:** ops, infra, monitoring, risk, models, ci, docs

**shipped:**
- Pager signal: state-change paging, PG-first incident closes, wait-for-PG at boot (#2769); kill-switch bot findings (#2768); soupsieve 4.0 (#2765).
- Festina shadow P&L: entry price, benchmark and net at maturity (#2770), backfilled on gmk (21,154 rows).
- RSI S3: the weather book can serve the registry's paper_active θ, flag off (#2771).
- TradeLogger drops a dead instance's handlers on id reuse (#2772); the release-gate venue-settled query plans without nested loops (#2773).
- Autopilot prune: MLB/NHL books and retrains retired, season gate, registry re-filing (#2774); paper-book correctness: ruin trip with an operator-only clear, futures fills, economics universe, Fed codes (#2775).

**decisions:**
- MLB and NHL paper books retired with their retrains (operator decision 2026-11-28, #2774).
- The GitHub incident token will not be rotated (operator, 2026-11-29); the projection stays on, since its flag gates the whole sweep.

**incidents:**
- 11-26 utility outage: gmk powered off and stayed off until 11-28; nothing paged. It is now on a UPS outlet; no NUT client yet.
- Release Gate Sync cancelled nightly since at least 11-05 (a per-ticker probe through the wrong index); fixed in #2773.
- The IB Gateway paper login has failed since 11-06: the account has no paper user.

**state:** gmk at `96d04c6f` (both batches deployed 2026-11-29); paper books nfl, economics, equities, weather active; no domain live-routed.

## 2026-10-19 → 2026-10-25

> Partial: written on branch `claude/nfl-sign-convention-2026-10-25` before it had a PR, and
> covering only that branch. The next /sync completes the week from git history, fills in the
> PR number, and moves the `shipped` bullet if the PR merges after 2026-10-25.

**areas:** models, research, ci, docs

**shipped:**
- **NFL spread sign (PR pending, branch `claude/nfl-sign-convention-2026-10-25`):**
  - The backtest grades nflverse `games.spread_close` (positive = home favored) through the new `domains/nfl/spread_convention.py`, and a push is no longer a loss. On v2's 2025 regular season the old rule read 201/272 = 73.9% ATS; the correct grade is 131-140-1 = 48.3%.
  - `scripts/check_spread_sign_convention.py` runs in pre-commit, `just pre-push` and the test.yml `lint` job, with real-game and fixture tests and an integration check on CI's seeded 2024 lines.
  - News ingest stores an article under a week only if it was published by that week's last kickoff, and `backfill` no longer files articles published after the season's last regular-season kickoff under week 1. This changes what the 2-hourly `sibyl-ingest-news.timer` writes (TODOS NFL-NEWS-3); per-game look-ahead remains until `semantic_features` reads as of kickoff (NFL-NEWS-2).
  - After the panel review of 2026-10-25: the backtest refuses a test season whose lines disagree with the moneyline favorite; `sibyl backtest nfl` and `sibyl calibrate nfl` run for the first time (both were added on 2026-02-21 importing a module that never existed); the sign lint gains two rules for Sibyl-named rewrites and an anchored NFL path scope; the news window's boundary is pinned; the integration convention check fails when CI's seeded season is missing.
  - After the second panel (same day): the backtest checks every test season's lines before the first fold trains; `implied_probability` refuses a price that is not American odds; R1c no longer exempts any line that mentions `cover_margin`, and R3c spares the away side; the agreement threshold, the 20-game minimum and the empty-season skip are pinned; the integration test's pinned games are per season; the CLI wiring tests check wiring, not grades.

**decisions:**
- **The bundled `game_outcome_v2` is DO-NOT-DEPLOY** (2025: 48.9% ATS, MAE 11.05 vs 9.67 for the line), and `[domains.nfl]` stays disabled in `deploy/config.prod.toml`, now with that reason in place of "off-season".
- **The legacy `KXNFL-*-SPREAD-*` Phi(home_spread + line) is recorded as latent, not changed.** No nflverse number reaches it, but no venue record pins its book-line reading either (TODOS NFL-SPREAD-MKT-1).
- **`sibyl-train.service` writes its weekly retrain to gmk's `models/game_outcome_v2`, the frozen model's name,** and registers it with any existing status kept; what gmk holds there is [UNVERIFIED]; recorded, not changed (TODOS NFL-TRAIN-1).

**incidents:**
- **The NFL backtest added the line instead of subtracting it** (sportsbook rule on nflverse numbers), so every NFL ATS, CLV and Kelly figure it computed before 2026-10-25 was inflated. The autopilot's walk-forward computed them, but its canary reads only win-probability metrics, so promotion did not rest on them; the CLI that prints them had never run. Lesson, ported from nfl-analytics, where the same bug recurred three times: one helper, real-game pins, a commit-time guard.
- **devdb01's `semantic_news` held 66 rows stamped 2024 week 1 that were published 2026-02-10..14,** written by Sibyl's per-team news ingest from the then-current feed.

**state:** not recorded on this branch; gmk was not read.

## 2026-09-28 → 2026-10-04

**areas:** research (weather RSI), reality (venue settlement), release (v1.1.1), exchanges (Kalshi), ledger, ci, ops, docs

**shipped:**
- **The weather RSI loop, armed end to end:**
  - #2410: RSI S3-pre (the freeze, fail-closed reads, experimental-only promotion to shadow).
  - #2428: S3a-1 (the look-1 decision store, conditional registry transitions, the transactional weather flip).
  - #2452: S3a-2a (the single-look canary, weather's shadow → paper_active actuator).
  - #2467: the weather freeze guards through look-1.
  - #2439: a weekly round with no bar refuses and names the baseline to seed.
  - #2423: weather refuses ticket mode.
  - #2451: the straddle tripwire pages before a round scores an event twice.
  - #2448: a repeated infrastructure failure at a flip pages instead of hiding as INSUFFICIENT.
- **The cohort's integrity:**
  - #2438 and #2440: a leg counts only if its quote was observed before the forecast cutoff.
  - #2412, #2426 and #2430: side-relative model_prob, the stamped P(YES), and per-book settlement retry files (#2165).
  - #2468: the ensemble book stops running tail_harvester (#2466).
- **ADR-026 v1.1.1 (weather):**
  - #2415: the scorecard scores v1.1.1.
  - #2435: the M4 reader.
  - #2441: check_r3, the paper-weather account reconciliation.
  - #2429 and #2454: R4, every settlement-rule branch through the scorer on venue bytes, and its status from the fixture registry.
  - #2431: the gate sync runs locally on gmk (#1627).
  - **R4's B-branches (reality):**
    - #2433: a live 404 asks the venue's archive.
    - #2449: a late verdict is still asked up to the settlement bound.
    - #2460: a finalized market is re-asked (B8).
    - #2462: a last-fair-price settle is booked at the venue's price.
    - #2469: a market under outcome review is never settled on its pre-review verdict (B6).
    - #2471: each capture keeps its station, source and terms, with a daily check (B9, migration 074).
  - #2425: sibyl.reality's independence from the settle path, as an AST allowlist plus a runtime tripwire.
  - #2421: settled Kalshi markets are archived, not erased (the ADR-026/031 errata).
- **v4-next:**
  - #2453: v4 R1+R4 (the venue's settlement stations by series, a daily venue-rules check).
  - #2472: the Kalshi-free daily IEM forward capture on gmk, a user timer. The first run (10-03) captured 10-02 completely with 22 IEM requests.
- **Ops/CI:**
  - #2408: the registry follow-ups to #2365 (#2368).
  - #2458: the non-domains test job split in 3 by measured duration.
  - #2442: urllib3 CVEs.
  - #2407: one owner per checkpoint file (#2366).
  - #2409: economics resolves "@production" before its model sees it (#2389).
  - #2424: the econ-mm and weather-fx loops ping their watchdog (#1886).
  - #2456: ForecastEx test clock.

**decisions:**
- **The v4 falsifier is a registered NO-GO (10-02),** after a pre-unseal adjudication and correction (8). The v4-next plan is a forward capture plus S2+ maker research.
- **Operator, 10-03, the G2 false-complete fix:** an event whose listed leg was one-sided (so missing from baseline observations) gets a REST CELL 1−S, via an ADR-026 amendment. It must merge before 10-12 06:45Z.
- **Operator, 10-03:** accepted the revised ETAs (flip ~10-26, M4 ~11-08/09), and that an M4 PASS may be met by a market-copy θ.
- **Operator, 10-03:** enabled the #2472 daily capture timer on gmk.
- **Quiet windows (tau):** no merges/deploys 12:30–17:00Z daily or Sun 20:00 – Mon 04:30 EDT.
- **Kalshi (10-02 full API re-read):**
  - The venue removed the integer cent/count fields the client reads, so #2473 is in progress. Its listing-price carve-out stays byte-identical through look-1, because the v3 challenger reads mid_yes. The WS recovery redesign moved to #2476.
  - Perps: this account is ENABLED, but funding carry is marginal, so parked until after look-1.
- **r2guard (#2474) is approved:** the R2d cast is guarded against venue prose. It merges between the 10-05 round and 10-19.

**incidents:**
- **The G2 max-stat blow-up** (round 1 holds NY 09-30, S=0.922, crit 1416): every θ FAILs round 1, so the flip moved from 10-19 to ~10-26.
- **The crypto RV soak never traded:** 0 of 13,291,954 rows over 72 days, because every live book parsed empty. Its measuring phase starts at #2473 PR-1's deploy.
- **The R2d SQL failure mode:** one prose `venue_expiration_value` from any date would leave R2 UNMEASURED for every later round (no window floor, append-only). It was found before it fired (0 of 3,295 live captures), and r2guard is the fix.

**state:** main `c55021fbe`, which gmk runs (alembic 074). R1, R2 and R4 PASS; R3 is at 45 settles on 5 dates (ETA 10-04/05). The first scored v3 round is Mon 10-05 02:45 EDT. Sessions are parked for the weekly budget; #2473 PR-1 (local `41b0b6493`), the G2 rest-cell build and the release tooling (`7b98fdc3a`) resume after the reset.

## 2026-09-21 → 2026-09-27

**areas:** math/stats, risk, exchanges, ci, infra, ops, docs, research (weather RSI), reality (venue settlement), ledger (prob_convention)

**shipped:**
- **The doc-only convergence arc, 7 PRs merged:** #2209, #2310, #2308 (earlier in the arc), then #2211 option pricing limits + the no-arbitrage envelope's slack pinned by value rather than shared by reference, #2307 the POT tail-risk estimator refusing impossible fits instead of returning a fail-open `0.0` into `CVaRGate.check()` (`max(0.0, nan)` is `0.0` in CPython), #2210 contract units preserved through accounting and hedging (a 100-share option had booked 100c instead of 10,000c), #2311 untracking dune's root `_build` tree.
- **#2311 removed 594 tracked dune artifacts from `main`** and closed the ignore gap that admitted them: `.gitignore`'s `build/` does not match `_build/`, and `ocaml/.gitignore` covers only `ocaml/_build/`. Verified with a probe file plus `git check-ignore -v`, not asserted.
- Open at session end (09-22), adjudicated through round 6–7 with CI running: #2212 (SVI deploy gate failing open on NaN), #2303 (Gauss-Laguerre wrong-n hole plus four rounds of guard-hardening). Adjudicated through round 6: #2305 (the backfill's idempotency contract), #2306 (crypto `between` brackets priced as P(S > midpoint) — 49c quoted where 2c was true, on 98.8% of rows).
- **09-23/24, step zero of the vector (the settler reads the venue):**
  - #2313: weather settles on the venue's determination. Deployed 09-23 23:56Z.
  - #2320: the old settler was wrong about 46% of the time.
  - #2321: tournament fitness on the venue's verdict.
  - #2317: an inherited row holds its verdict, and R2 was redefined on measurement.
  - #2326: re-ask until the venue finalizes.
  - The four PRs open at the 09-22 close merged: #2303, #2212, #2306, #2305. Also merged: #2314 (safe-merge `--squash`), #2323, #2324, and #2312 (the 09-22 /sync).
- **09-25, 12 PRs merged:**
  - #2327: the v1.1 scorecard scores R1-R4 first.
  - #2330: migration 071, where every ledger row declares which event `predicted_prob` is a probability of.
  - #2340: backfill tooling. `--apply` refuses until PR-2b's proof horizon.
  - #2329: under mandatory canary, no live verdict means no promote.
  - #2337: a quarantined row is not a live game (closes #2333).
  - #2335: the autopilot audit trail stays out of the checkout under test (closes #2328).
  - #2339 and #2342.
  - **The weather RSI chain PR-2 → PR-5:** #2331 (a pre-registered, latched bar), #2334 (scoring by event), #2343 (an executable challenger behind one registration door and an advisory-locked budget), and #2344 (the hash-committed 12-θ family).
  - Late 09-25 (23:41Z): #2350, the sports cohort shadow daemons produce again (one event loop per daemon, P(YES) per contract).
- **09-26 morning (UTC), the 09-25 queue drained:**
  - #2351: a held weather position is asked about too, so it settles (the #2345 circular dependency).
  - #2352: the committed weather family is exempt from auto-prune (DESIGN D7).
  - #2356: the weather-ensemble book runs its own forecast sweep (#2346).
  - #2355: a position settled on the venue's verdict records `settle_reason`.
  - #2360: a position settle may upgrade another book's venue-sweep settle (#2353).
  - #2367: ledger identity recovery is scoped to the settling book's own model (#2357).
  - #2369: each book persists its signal registry to its own file, atomically (#2365).
  - #2354 (the FRED fallback in one event loop, key never logged), #2364 (the Gemini key in a header, never a URL), and #2371 (no hypothesis deadline on the kill-switch property tests).
- **09-26/27, the weather RSI gate and its live check:**
  - #2372, RSI PR-3b: the paired, event-level weather promotion gate, bar `weather-venue-bar-v3` (`research/weather_paired_gate.py`, `research/weather_r2.py`). G2 is a family-corrected bootstrap-t lower bound on the per-event Brier gain, with Bonferroni over K as the fail-closed fallback. A pass reaches `shadow_production` only.
  - #2381: the gate's events are sorted by key, so a bound no longer depends on the ledger's row order.
  - #2383 (RSI F1): the archived verdict records the round G2 judged, pass or fail, and a non-finite bound no longer loses the row.
  - #2379 (RSI S2'): the weather live gate confirms a promoted θ at look-1 on post-flip cohort cells against `weather_v2`. Weather joins `LIVE_GATE_DOMAINS`, and a serving interlock holds automatic weather serving-tier writes until S3.
  - #2388: S2' follow-up. A dry run's look-1 says it is a dry run (`UNKNOWN_DRY_RUN`), and the strict halt read is pinned as a property.
- **09-26/27, release line:** #2377 (C10 reads the drift checker's `--json` report, so a checker that could not run is SKIP, never drift), and #2391 (the ADR-026 amendment: v1.1 ships per anchored domain, and v1.1.1 is weather).
- **09-27, ledger and ops:**
  - #2387: an operator script quarantines the 26 rows the ensemble book borrowed (#2357(c)). Dry run by default; not yet run with `--apply`.
  - #2386 (walk-dup): one weather round is one record for every consumer, and `--as-of` is stored as UTC.
  - #2392 (#2373): a tripped kill switch stops orders, never observation.
  - #2398 (#2347): `end-claude-session.sh` never re-creates a squash-merged branch on origin.

**decisions:**
- **Doc-only convergence rule (operator, carried from the prior session):** re-round each PR; merge when a round yields no finding that changes executable behaviour. It terminated — but rounds 1–3 found subject-matter defects while rounds 4–7 found test-structure defects, and a 60-second local mutation sweep out-yielded a six-leg panel 3:0 at round 4. **Standing change for the next arc: sweep first, panel second.**
- Two disputed facts settled against the database rather than by counting panel votes: `UPDATE t AS l SET l.a = 1` is illegal Postgres (`ERROR: column "l" of relation "t" does not exist`), and `ISNULL` is a valid non-standard spelling (`SELECT 1 WHERE NULL ISNULL` returns a row). Both are now cases in #2305's contract test.
- **AUDIT 09-22 (read-only, gmk 11:51–12:05Z) CORRECTED the snapshot this week opened with.** Economics `realized_value` is **18.11% (799/4,413), not 83%** — and 83% reproduces from no count on record (799 of 938 settled is 85.2%; this line first said the 83% "was 799/938"). Re-measured 2026-09-23 23:23:56Z: 4,413 rows, 938 settled, 799 valued. Crypto's 0 of 1.87M is **by design** (`realized_value=None, # RPS scores the partition, not a scalar`). MLB ledger writes died 08-08, crypto's 08-29 with the unit `disabled`. Equities carries `predicted_prob = NaN` on all 8,175 rows and has **never produced a paper fill**. **ADR-026 was amended 09-17**: M1–M9 demoted to consequences, v1.1 now requires **R1–R4 on ≥1 anchored domain**; measured R2 is **FAIL** on weather (46 disagreements, 20 multi-YES events in 4 days), R3 has no mechanism, A9 has never started (16-day-stale verdict), and the bus carries **zero anomaly/tournament/shadow events ever** with `research_verdicts` 0 PASS.
- **Vector recorded for the next arc** (see SESSION_LOG 2026-09-21/22): close the MEASUREMENT half before pointing RSI at anything, because an RSI loop with an untrustworthy fitness function optimises confidently toward the wrong thing. **Revised by the audit — step zero is cheaper and more urgent:** fix `cli/factory.py::_resolve_outcome` to read weather cell geometry and wrap it in crypto's exactly-one-YES guard (**#2289 fixed the PRICER and never touched the SETTLER**, and `reality/README.md:156-158` already describes the bug — the lesson written above code that violates it, in production). Then: (1) make one prediction scoreable end-to-end — `predicted_prob` means P(YES) in some domains and P(bet side) in others, unrecorded per row; (2) give the score a reality-contact assertion per ADR-031; (3) then amend A9/#2093's composition criterion against that fitness function; (4) actuation in parallel, not first.
- **09-25, operator decisions on the weather RSI** (each after a 7-leg panel; recorded in `.claude/handoff/2026-09-24/rsi_pr3b_operator_decisions.md`):
  - the θ grid (the panel consensus);
  - G4 counts TARGET dates;
  - the event bootstrap stands (same-date events are uncorrelated, and the dependence is by city);
  - family registration is HELD until a prune exemption is deployed;
  - the family is EXEMPT from auto-prune.
- **Base-gate measurements behind those decisions:** the DSR is vacuous on 1−Brier (the identity θ scores 0.953), and `mean_ic ≥ bar + 0.02` is unpaired, so the PR-3b paired LB is the only real guard.
- **Operating model from 09-25:** tau acts as PM with two dev sessions (sibyl-0c, sibyl-e2). The PM never authors critical-path PRs. Verification runs in private detached worktrees, pushes are serialised, and each dev holds at most 2 items in progress.
- **09-27, ADR-026 amendment ACCEPTED by the operator** (#2391; "Accept as written (Recommended)" on the text at d09e10a07). v1.1 is rebound to weather (decision 1), and weather ships as v1.1.1 with RELEASE.md amended (decision 2). It names five relaxations, each with its decider, cost and restore condition: (a) R3's venue-statement leg is not applicable for a paper book; (b) M4 needs no serving, so a look-1 PASS is enough (decision 3); (c) M5 does not fold the VOID `crps` series; (d) M5 reads the release's domain only; (e) M2's floor is 10 paired events per judged round. Schedule: M1–M3 at Mon 2026-10-12 at the earliest, M4 at ~2026-11-02 best case. Still open: whether a fix-only release after v1.1.1 takes the next patch number.
- **09-27, RSI S3 design v3.2.1 accepted** (v3.2 accepted by tau, plus tau's two conditions on retiring a θ that has no pre-registration). S3a must be live before ~Nov 2.
- **09-27, operator:** the six legacy per-domain daily tournament timers were disabled on gmk (`sibyl-tournament-weather.timer`, then `sibyl-tournament-{crypto,economics,mlb,nfl,nhl}.timer`). These are the ticket-mode round-runners #667 removed from the repo in June, which re-score and double-count rounds. 9 issues were closed after a read-only triage of 108 open issues. Approved: restart `sibyl-paper-economics` when #2389 merges.
- **Deadline:** PR-A (the v1.1.1 scorecard) must merge before Mon 2026-10-12 02:30 EDT.
- TODOS.md: no items were checked off since the 09-25 sync (`git diff 02643c6d4..HEAD -- TODOS.md` is empty), so this week has no `(closes TODOS …)` cross-links.

**incidents:**
- **594 dune build artifacts reached `main` via `git add -A`** from an OCaml worktree where `dune build` had just run (#2211). #2212 carried 319 of its own, #2303 carried 102. The damage was visible an hour before it was understood: #2212 went DIRTY the instant #2211 landed and the ENTIRE conflict was these files — first diagnosed as a source conflict between two OCaml PRs. Untracking them made the same merge resolve with zero conflicts. **Lesson: never `git add -A` in a worktree where a build has run; in #2212's worktree `git status --short | wc -l` showed 321 status lines for a two-file edit (its 319 artifacts + the 2 files), on screen, every time.**
- **CI "CANCELLED" on `test (non-domains, …)` was a 35-minute timeout, not concurrency cancellation** — the same class this log already recorded for 2026-09-07/13, re-derived the hard way. Tell: every OTHER job in the run is green and that one spans ~35 minutes. Root cause was self-inflicted: pushing several branches within minutes put three runs on gmk's 16 shared cores at `load average: 20.26, 23.47, 26.54`. Serialised, the job completes in 14–25 minutes. `gh pr close` + `reopen` ADDS a run to a saturated host; it was used four times before the diagnosis.
- **A serialised CI driver then reported failure anyway**, because `statusCheckRollup` keeps one entry per run and stale CANCELLED entries read as current — the "a red check has no visible age" lesson, walked into while building the tool meant to avoid it.
- **The same defect recurred six times, including inside the fix for the fifth.** "A second reference to the thing under test tracks nothing": #2211's `arb_slack`, #2306's `_DEFAULT_VOL["BTC"]` and `_UNKNOWN_ASSET`, #2303's bound and its `0.1` floor, then #2303's `scanned` — bound once but READ twice, so pointing only the loop at `weights` survived. **Diagnosis: the rule had been generalised one level too narrow** — every fix collapsed a duplicated VALUE, while the sixth instance duplicated the PATH from assertion to subject. Second tell, more general: the commit comment narrated the lesson while the code below violated it. Recorded as an enumerable procedure, not a description.
- **`Float.compare nan 0.1 >= 0` is FALSE in OCaml.** Asserting the opposite in a panel prompt hid a hole for a full round: #2303's ratio-form pin overflowed to `inf/inf` = nan past bound ~539 and went silent at `bound = 100000.0`. One reviewer refused the parenthetical and asked for verification.
- **The merge gate refused a correct verdict for a correct reason:** `PANEL-VERDICT:` must be the record's FINAL non-blank line. The block said "0 markers across 1 record", which was precise, and was misread as an allowlist problem before the contract in `scripts/_claude_action_predicates.py` was read.

- **09-25: weather HELD paper positions never settle (#2345).**
  - Since #2313, settlement waits on a venue verdict, but the capture never asks about contracts that the sweep skips because they are held. It is a circular dependency.
  - 28 contracts are stranded, including 170 weather_baseline rows, and the RSI evidence floor cannot fill.
  - My #2326 hypothesis was refuted by a bucketed read-only query.
  - Also found: #2346 (the ensemble book never sweeps).
- **09-25: a rebase with ZERO conflicts was broken.** #2343 renamed a local next to a line PR-5 added, which would have raised UnboundLocalError on every registered challenger. Caught by running the suite on the rebased tree.
- **09-25: #2343 went CI-red on mypy and the module map**, both hidden by the Mac's always-red `just pre-push`.
- **09-25: two panels missed that pruning uses the criteria they had ruled unfit for promotion.**
- **09-26: PR-3b round 2 found a fail-open in the new gate (C1).** A bootstrap replicate whose draws were all equal was DROPPED. On a minority-event shape those were exactly the replicates above the mean, so the lower bound collapsed toward the mean. Fixed before merge: such a replicate is scored by the sign of its shift. Lesson: a "degenerate" case that is filtered out is a decision about the statistic, and it needs its own pin.
- **09-26: the v1.1 scorecard read "C10 FAIL portal API drift" at a `main` with no drift.** It ran in a worktree venv made by a plain `uv run`, with no dashboard extra; `create_app` raised, the checker exited 1, and `check_c10` read any non-zero exit as drift. Fixed by #2377: a check that could not run is SKIP.
- **09-26/27: two order-dependence bugs in the new weather gate:** the bound depended on the ledger's row order (#2381), and a same-`round_at` re-run let a stale 3-streak promote while the correction was skipped as "not spaced" (#2386, measured through the real decision seam).
- **09-27: the kill-switch trip had been silencing observation.** The per-contract loop broke on a trip, so a tripped paper-weather book stopped recording the cohort S2' reads. Fixed by #2392; the remaining trip-path gaps (five trip paths never `cancel_all`) are #2385.
- **09-27: #2347 round 5 regressed before merge.** On a detached HEAD it removed a worktree that had unpushed commits. The end-to-end verify caught it, and round 6 refuses first.

**state (09-27 close-out):**
- `main` at `0558c40eb` (#2398). Per the PM log, gmk HEAD was asserted at 0558c40eb after deploy (18:15:29Z) [UNVERIFIED here: no ssh in this sync]. The session stopped on budget (operator at 95% of the weekly quota).
- Queued: PR-A (before Oct 12) → PR-B; the #2358 restatement r6 → CI → the operator's `--apply`; S3-pre r2 → S3a-1/S3a-2; #2366, #2368, #2389; the #2387 quarantine run (operator).
- Equities v7 frozen production; no domain live-routed. The weather serving interlock holds every automatic weather serving-tier write until RSI S3.

## 2026-09-14 → 2026-09-20

**areas:** models, math/stats, exchanges, monitoring, ci, security, docs

**shipped:**
- **#2281 — the outcome column existed all along.** `alpha_event_ledger.realized_value` has been in the schema since migration 046 and was simply never populated for three domains: weather 100%, economics 83% [CORRECTED 09-22: 18.11% (799/4,413); the 83% reproduces from no count on record, see the 2026-09-21 week's AUDIT line], but **mlb 0 / nfl 0 / crypto 0 of 1.87M**. Backfilled MLB (statsapi) and NFL (ESPN — no User-Agent header; it 403s with one), 1,483 rows, 0% → 99.4%/100%. The 20 MLB disagreements reproduce the existing audit EXACTLY and were already quarantined. Crypto's backfill was DROPPED, not forgotten: its geometry is sound (`T` maps to both `greater` and `less`), but Kalshi settles on CF Benchmarks BRTI 60-second average, not our `_DEFAULT_ORACLE = "CoinMarketCap"` (#2282), and the wrong letter heuristic is armed in prod (#2283).
- **#2288 — two packages, four CVEs, one red gate.** soupsieve ≥ 2.9.0 AND anyio ≥ 4.14.2. `config-validate` runs pip-audit as a BLOCKING step that reports everything it finds, so raising one floor and not the other left the gate red on every open PR and made the first fix read as inert. The real blocker was an Intel-Mac entry left in `tool.uv.environments`, which made every re-resolve unsatisfiable. Merged by the operator through the web UI (the CLI path is gated on a panel verdict this PR deliberately never had).

**decisions:**
- **Measuring costs nothing and needs no sign-off; only ACTING with capital does.** Operator ruling, verbatim in intent: a prediction recorded without its outcome is unacceptable, and shadow→live is a separate question from whether the loop is closed at all. The `realized_value` backfill needed no ADR.
- **A panel payload's SIZE governs how many legs answer.** A 76KB review timed out 5 of 7 legs; the same review split into three 20–35KB subsystem rounds returned 21 of 21. Standing: keep any single payload under ~35KB, and scope a panel to the smallest surface that contains the question — the headline bug of this arc was in the smallest payload and 6 of 7 legs flagged it.
- **The action predicate was not bypassed.** #2288 and #2289 both hit the `PANEL-VERDICT`-names-the-current-head gate. It exists because #2112 merged against a recorded do-not-merge verdict, so the CLI path stayed blocked and the operator merged through the web UI instead.

**incidents:**
- **The ticker letter never encoded a direction, and a mass-sum invariant cannot see it.** Weather events are PARTITIONS of integer temperatures (`T` = the `less` tail at the bottom and the `greater` tail at the top; `B{x}.5` = the interval `[x, x+1]`), captured from the venue with one unauthenticated curl into `docs/VENUE_FACTS.md`. The old reading gave a CORRECT 95°F forecast the exceedance curve `[0.0, 1.0, 1.0, 1.0, 1.0, 1.0]` — rising — so **CRPS 2.3389°F is void**. Venue agreement 48.0% → 85.3% on geometry alone; the residual is NWS-centroid-vs-TWC-station and is boundary-localized. The durable lesson: **a mass-sum invariant proves normalization, not event identity** — two incompatible representations both sum to 1 while pricing different outcomes, and every defect in this arc passed a sum-to-1 check.
- **A representation change is a contract change.** Fixing the model's subtraction left four consumers reading the old meaning: five strategies guarding `if prediction is None` against a DICT carrying a 0.5 placeholder (a refusal became a tradeable 50% opinion — reproduced), `daily_low` differencing an increasing CDF as a survival curve (both tails inverted), the baseline recorder looking up contract strikes in a grid of half-integer cuts and going silently dark, and the backtester scoring refusals as 0.5. `hrrr_override` was a fifth and predates the arc by seven months (`36ee9176d`): it computed `P(high > strike)` for every leg and had never read the leg's direction at all.
- **An invented fixture defended the same bug in four separate files** — `(75,79,83)`, `[30,32,34]`, `(80.5,84.5,86.5)`, and a helper that made the tested threshold the top tail for BOTH metrics. Measured: 360 events, 5 stations, 100% carry intervals, ZERO pure-T ladders. An invented fixture does not merely miss a bug; it makes the wrong behaviour load-bearing so the correct fix looks like a regression.
- **A measurement in prose is a screenshot; a test is a tripwire.** A commit message published `95F -> [0,0,0,0,0,1]` that was TRUE when measured and false when written, because a later commit routed the path through a clamp. The same shape let a 1.04 overround past self-verification — the helper was measured, never the number the strategy emits. Six external legs caught it.

**state:** #2288 and #2281 merged; repo-wide `config-validate` red cleared. #2289 (weather cell geometry, head `b4e8b3008`) and #2291 (weather scoring population, head `978ef39c2`) open and unmergeable pending a panel verdict at their current heads, with four verified blocking items on #2289. `origin/main` is itself red on `test_check_determination_agreement.py::test_main_returns_zero_when_both_arms_agree` — verified on a clean worktree, unrelated to either PR. No domain live-routed; weather remains paper.

## 2026-09-07 → 2026-09-13

**areas:** infra, ops, models, math/stats, risk, monitoring, ci, docs

**shipped:**
- **The context arc (ADR-030), 5 PRs:** #2168 `CLAUDE.md` cut 332 → 101 lines (pointers + rules that fire; the removed prose extracted byte-identically to `docs/OPERATING_CONTEXT.md` and `docs/MODULE_NOTES.md`); #2169 four enforcement hooks + generated `docs/MODULE_MAP.md`, including the author-bound `PANEL-VERDICT: MERGEABLE head=<40hex>` merge-record contract; #2171 `sibyl doctor state` — a five-section, sha-stamped, ≤8KB live-state oracle (7,409 B on gmk) + `scripts/session_start_state.sh`; #2170 `scripts/context_telemetry.py`; #2173 the dispatch pilot (migration 067 `safe_timestamptz`, WIP=1, pilot classes empty = PAUSED by design). Follow-ons: #2175 wired the SessionStart oracle hook, #2176 fixed the units probe (`systemctl show` splits on the blank line, not the next `Id` — gmk prints `Id` last), #2179 made `new-claude-session.sh` carry `.claude/settings.local.json` into worktrees, #2177 pointed the dispatch batch report at that same `SIBYL_PANEL_AUTHORS` allowlist (a dispatch/authorship fix — NOT a civil-day call site; its diff touches `dispatch/` only).
- **The time-basis arc (ADR-029), 9 PRs:** #2149 the contract `src/sibyl/civil.py` + `scripts/check_civil_day_basis.py` as a CI-enforced ratchet (10 rules; 507 sites at #2149's own sweep, 510 when the checker is run on `4213fe4cd`); then the eight call sites — #2152 FOMC train/serve parity (a required `contract=` keyword, no default), #2147 NFL season/week resolved from the schedule with a refusal when it cannot (closes #2110), #2164 the Festina decision price (11/11 wrong before, 0/11 after) which also retired the `civil.py` DARK_DEFERRED wiring waiver, #2163 per-book kill-switch civil days + OCaml twin + the reset timer daily → hourly, #2162 the Fed decision settler, #2159 MLB `game_date` as the game's LOCAL day, #2183 `sibyl-dx-paper`'s missing `day_basis` plus `scripts/check_day_basis_declared.py`, a guard that resolves the config each unit's ExecStart ACTUALLY names (the class was 15 files, not 1). #2134 weather settles on the STATION-LOCAL day.
- **#2192 the runner disk probe:** weekly → 6-hourly, measures `docker system df` attributed to its real data-root, names the largest consumer, reaps Actions service-container volumes with `--volumes`, and stops printing `(webhook fired)` for a delivery it never verified. DEPLOYED; timer NEXT verified at the next 00/06/12/18 UTC boundary.
- **#2180 the expert panel on glm-5.3** (z.ai released it 2026-08-13 vs 5.2's 06-16) — and the bump alone would have been a silent downgrade twice over: the thinking dial was gated by an inline `"glm-5.2" in model` unreachable from any test, and glm-5.3 REJECTS `reasoning_effort=medium` with HTTP 400 where 5.2 accepts it, so every medium-effort panel would have lost the GLM leg. Kimi stays k3 (no k4 exists); Mistral's "newer" 2604 is the same model aliased.
- **#2156 reverted #2112**, which had been merged against a standing "do not merge as-is" verdict with two unresolved CRITICALs still in the merged head.

**decisions:**
- **ADR-030** — `CLAUDE.md` is a pointer file; prose lives in `docs/OPERATING_CONTEXT.md` / `docs/MODULE_NOTES.md`, read on demand.
- **ADR-029** — every civil-day derivation names its calendar; `scripts/civil_baseline.txt` is a RATCHET, not an allowlist: a site leaves it only by ceasing to be a derivation.
- Operator approved the MLB historical backfill (11,712 rows, 2010–2025, one season per run) and the quarantine of measurement rows produced on a wrong basis, using the established `alpha_event_ledger.quarantined` flag from migration 052. Both APPROVED and NOT YET RUN.
- Panel records are author-bound via `SIBYL_PANEL_AUTHORS`, set in the gitignored `.claude/settings.local.json`; the tracked settings file must stay unset (pinned by test). Residual, disclosed: the allowlist names the same account the agent posts with, so it restores the ability to merge rather than adding independent review.

**incidents:**
- **gmk `/home` reached 0 bytes free (09-11).** 2,783 dangling anonymous Docker volumes, 379GB, accumulated since 2026-06-02 from the Actions `services:` block — the runner's post-job step runs `docker rm --force` with no `-v`, so each job's service-container volume outlives it (~136 MB/job, ~27 jobs/day). `sibyl-db-1` went unhealthy; the runners crashed writing their own diagnostic logs and all 8 went offline; every PR blocked ~4 hours. `docker volume prune` reclaimed 378.9GB and the database recovered in the same moment. **Lesson: `du` summed 369G against `df`'s 750G because docker's data-root is unreadable to the operator account and `du 2>/dev/null` skips silently — the discrepancy was the finding.** Second lesson: the 80% probe DID fire on 09-06 at 97%, but whether it was delivered is unknowable, because the send discards stdout, stderr and exit status and then asserts success regardless. An absent env var is not proof a channel is absent — find the sender and read how it authenticates.
- **A test in #2180's own required CI check was sending live Telegram messages on every run of that PR's check** (2 runs before it was caught; it was fixed pre-merge, so `main` never ran it). `telegram_notify.sh` invokes its gateway by ABSOLUTE path, so the test's PATH stub could not intercept it, and CI runs on the host where that binary exists. Found by CI; no panel leg caught it. Fixed at the root with an overridable binary path, and hermeticity was MEASURED (the real gateway's log was never created) rather than asserted.
- **A ratchet merged ahead of its siblings blocks the work it was built for.** #2149's baseline was a photograph of a `main` without the five PRs behind it; three of them add civil-day derivations by their nature. 7 sites blocked. Budget one re-resolution per PR behind the first merge — a green check on a superseded head is not a mergeable head.
- **A red check at ~`timeout-minutes` with no assertion in its log is runner contention, not a defect.** One required check died at 35m06s against a 35-minute cap at 99% complete with 826 clean log lines, and passed in 19m on re-run. `ci.yml` already documents that 8 runners sharing one box roughly doubles wall-clock under overlap.
- **Seven Opus agents, ~2 hours, ~3M tokens, zero merges**, while two already-built-and-recorded PRs merged by hand in six API calls. Build-and-review is ~99% of a change's cost; merging is ~1%. On a budget signal, stop what is burning first — declining to launch more is not the same thing.

**state:** `main` at `4213fe4cd`; gmk deployed through `233af9fd9` (#2192) — re-verified 2026-09-15: `git rev-parse HEAD` on gmk returns `233af9fd9`, and `systemctl --user show -p TimersCalendar runner-health.timer` returns #2192's `OnCalendar=*-*-* 00,06,12,18:00:00 UTC`, active. The last two merges of the week, #2156 and #2134, are NOT on the box. alembic at 067, 29 user + 10 system services running, disk 53%, all 8 runners online, the kill-switch reset timer hourly and the disk probe 6-hourly. The civil-day CONTRACT is live and CI-enforced; the MIGRATION has barely started — weather still derives its day from UTC in three trainer/strategy files, 42 of 189 timers carry no timezone token, and crypto (#2109) and the frozen equities model (#2105) carry their own time-basis defects, which are an expiry-hour mismatch and a one-session market lag rather than unnamed civil-day derivations. Unmerged but pushed: `claude/ff5skip-2026-09-12`, `claude/docshow-2026-09-12`, `claude/dxlatch-2026-09-12`; #2184/#2186/#2188 hold records on moved heads. Approved and unrun: the MLB backfill and the measurement-row quarantine.

## 2026-08-31 → 2026-09-06

**areas:** research (RSI agent layer, new), models, math/stats, monitoring, deploy, cli, docs

**shipped:**
- **Parked-follow-ups batch (09-05, operator "do all"):** #2100 NFL weekly retrain Sun 03:00 → 06:30 UTC (the #2069 re-stagger; jitter-adjusted vs mlb's oneshot worst case ~06:12, back-reference in the mlb timer, stamp-clear deploy sequence for the `Persistent=true` calendar-change gotcha; DEPLOYED 09-05 19:04Z via gmk-ts, NEXT verified Sun 06:30 UTC; one accepted catch-up fire at deploy — see incidents); #2101 atomic checkpoint saves for the dl-experts blast radius (new `atomic_io.py`, weights-sha256 commit marker, `CheckpointIntegrityError` on torn pairs, legacy back-compat; controller-caught root/0600 permission trap — `sibyl-retrain-dl-experts.service` has no `User=`; panel-driven streaming hash + single-fd w+b + dir fsyncs; ~12 out-of-radius sites deferred by name).
- **F20 consensus executed (closes TODOS VS-15):** VS-10 §8 closure filed (accept-unanswerable, 7/7; named reopen trigger — a future baseline must clear a pre-registered positive-signal floor); VS-15 resolved as option 2c — `equities_revalidate.HALT_AUTHORITY=False` (the retired-basis 0.08 would have false-HALTed the 2026-10-01 quarterly fire with p≈0.85; the band still persists+pages, sentinel machinery preserved behind a test), `festina_ic_alert.sh` recalibrated to collapse-only −0.02 (the live composite runs −0.003…+0.017; 0.08 paged EVERY week), ADR-002 §5.1 amendment note added, VS-20 filed (calibrated K-seed floor, due before the 2027-01 fire). Same day: #2087 (A9; operator ADJUDICATED for supersession 09-05 — #2093 is the operative A9; header landed as #2103) + #2088 (MLB gate) SIGNED (closes TODOS VS-11) — sign-off diligence on #2088 found the 08-09 weekly retrain had registered `mlb_20260809` straight to production ungated (24 days unnoticed, nothing serving it); demoted at signature per the gate's own rules (§0b).
- **VS-10 trial executed end-to-end and stopped AS DESIGNED (closes TODOS VS-10):** label voided + backfill applied on gmk; determinism license GREEN (identical bytes, both arms × 2); trial verdict **INVALID — feasibility `infeasible`** (floor 0.0227 vs 0.0100, above the extension band; per-seed IC −0.0425/−0.0075/+0.0124 at 1/1/3 trees). Question UNANSWERED by design; §8 arithmetic filed in `docs/adjudications/vs10/`. The immutable-manifest guard caught a live cross-session collision (unit stopped + store polluted mid-run) — refused, recovered, re-verified.
- **VS-13 — Wave-3b REGISTERED (§9 amendment #2 FILED) + the weekly M2/M4 accrual health check** (closes TODOS VS-13) (closes TODOS PROD-5): registration gate measured MET on gmk 2026-09-01 (`evaluate_registration`: 11 consecutive green sessions, 2 verified fills — the 08-19 fill recovered by the §2.6a reconciler; recent sessions decline on `position_limit`, the §1b cap binding as designed). Filed `docs/preregistration/2026-09-02-wave3b-registration-amendment-2.md` (DRAFT → FILED; items 5/6 resolved — the FIRST LOOK is an event-derived RULE: the first date K ≥ 6 complete post-cutover benchmark-realization windows exist, expected ≈ 2027-Q2 since the VIX filter can skip months) + the dated §9 entry appended to the frozen protocol. Shipping WITH the filing per Decision 1: `MIN_CREDIT_RATIO = 0.10` on executable credit replaces `MIN_CREDIT_CENTS = 60` (a width filter in disguise; derived floor 50c at $5 — 43c/48c still decline, 57c/59c/73c trade), plus the frozen `sleeves/campaign.py::WAVE_3B` record (membership, control, K floor, the filed doc's sha256) that the successor-control computation now keys on instead of file presence (#1871's forgeable pattern), plus the weekly check `monitoring/accrual_health.py` + `scripts/check_accrual_health.py` + `sibyl-accrual-health.{service,timer}` (Mon 13:30 UTC, `SuccessExitStatus=0 42`): Wave-3b K clock/producer liveness/benchmark freshness/filed-doc sha, M4 sidecar age + settlement-starvation eyeball (settled MLB rows/14d; 0 = STARVED out loud), `control_1n` echoed never re-alarmed; ok/detected/unmeasurable with broken-gauge-is-exit-42 semantics. Panel F16 (7 legs, raw in `.claude/handoff/2026-09-01/vs13_panel_F16_raw.md`) hardened before merge: the FIRST-LOOK LATCH (five legs converged — the first K≥6 run freezes the announcement date, the chronologically first K windows and the input hashes exclusive-create, so waiting cannot grow the sample; one look, final), an internal-control freshness reading (`control_1n_w3b` is written fail-soft — the exact M2 freeze mode, now watched), M4 season-awareness (off-season stale/starved = expected, not detections), a future-mtime guard, `evaluate_exit_code([])==42`, calibration 43/48/49/50/57 through the REAL rule, and a retirement guard test on `MIN_CREDIT_CENTS`. Refuted with evidence: the benchmark carries DAILY rows (5-bday bound correct); `ReadWritePaths` is absolute; None→unmeasurable is pinned by test.
- **Verdict Shepherd M1 — built, quadruple-reviewed, merged, deployed, and proven with a real adjudication in ~36 hours** (#2054 `23ebde81`; hotfixes #2064 push-HTTPS-first + #2068 MemoryMax-768M-measured; adjudication #2067 `258e64fb`): four new monitoring modules (store/pack/memo/runtime), CLI `sibyl monitor verdict-shepherd` (0/42/1), `sibyl-verdict-shepherd.{service,timer}` in the new `sibyl-research.slice`, `scripts/rsi_launch_preflight.py`, B-4 liveness coalescing, automerge fence for `docs/adjudications/`. Review gauntlet: per-task mutation-proofed reviews → fable whole-branch (re-poll closure wedge) → 21-leg panel F8 (CN-1: gh closed ⊇ merged — every fake modeled them disjoint) → panels F9/F10 on the hotfixes. 25 controller rulings.
- **First operator adjudication through the loop**: A7 `terminal_non_powerable` → adopt/option-1 (C4 tolerance calibration — the F1 forensic's remedy, identification-safe; successor amendment renumbered A9), recorded in `adjudications.log` by the poll tick, six days after the verdict fired.
- B-3 #1948 merged (disabled+failed units report exit code); six B-4 flood issues closed (#2043 #2034 #2023 #2002 #1936 #1987).
- **VS-10 — the equities v8 shadow was a DANGLING LABEL, and the "re-score" became a pre-registered paired retrain** (PR: void + quarantine + harness + pre-registration): `equities_v8_use_meta_features_2026-05-31` has no artifact anywhere (gmk, `_archive/`, every surviving borg archive), never accrued a live-IC row, and its 0.158 was retired-basis AND non-recipe. Shipped: `label VOID` quarantine across 22 files (incl. resolving merge-conflict markers committed in the forensic doc since 2026-05-31), the `research_verdicts` backfill row, trainer sidecars (`rank_ic_per_period.json`, `test_predictions.parquet`, `best_iteration`) + a `random_state` knob, `domains/equities/paired_lever_trial.py` (mechanical feasibility gate on the baseline seeds' scatter, then pinned KILL/HOLD/PROCEED on the paired ΔIC; identity/cohort mismatches INVALID; the null simulated once through the same `classify` path), `scripts/run_equities_paired_retrain.py` (immutable manifest, attempts log, byte-level store hash, derived end date, refuses the live store), the recovered `scripts/rescore_equities_artifact.py`, and `docs/preregistration/2026-09-01-equities-use-meta-features-paired-retrain.md` (LOCKED at merge). Panels F12 + F13 + F14 + F15 (7 legs each) forced four redesigns before lock — F15 bound the determinism license to the store/configs/code+runtime identity and anchored it in the ledger (stale licenses die with what they measured), replaced en-masse amendment retrains with `--supersede <slot>`, and made malformed-K/git-failure paths fail closed — F14 made the hash-chained ledger the authority for artifact state (a deleted `arm_manifest` used to read as `incomplete` and retrain for free), bound untracked file BYTES into the code identity, required a K=5 verdict to re-derive its `extend` read, and added a measured `--determinism-check` that gates every phase — the first draft's A/A-range guard, 0.10 ceiling and unbound artifacts are gone; artifacts now bind by their bytes, the code identity is re-validated per invocation, the persisted IC series is verified against the persisted predictions, and the feasibility gate carries one pre-registered K-extension (3→5).

- **The equities measurement chain reviewed and repaired — three PRs, none merged (#2091 #2112 #2113):** every one feeds TODOS VS-20, which re-arms a live halt floor as `reference − k·sd`, so the ranking rule throughout was that **a narrower measured dispersion RAISES the floor and halts a healthy book**. #2091: durable proof the quarterly gate had never produced a verdict (`model_revalidations` holds ONE row ever — a hand-authored 2026-05-10 proof row on the retired 0.1391), and three live unit defects, two found only by reading systemd's RENDERED `ExecStart` — a command that does not exist, `%s` expanding to the user-shell specifier, and **systemd consuming `$?`** so `EXIT=$?` became `EXIT=` and every verdict ever reported exit 0 (the only one of 274 user units using `$?`). Fixed by deleting the shell from `ExecStart` entirely; the old suite's bash-syntax check `.replace("%%","%")`'d the escaping away, so re-introducing `%s` left all 59 unit-file tests green — it now reddens 5. The 0.0478/0.0394 band restatement was **withdrawn** (F20 governance + independently mis-scaled 7–10× and mis-CENTRED; 0 PASS of 9 on replay), retired bands kept and labelled RETIRED BASIS on every operator surface. #2113: 7 review findings fixed, then an **11-agent adversarial workflow refuted 6 of the 7** (three were regressions the first fix introduced) — v7 admitted as a peer retrain when it is a RE-SCORE, determinism replicates minted as independent draws, `models/_archive/` invisible to the default walk, `METADATA_MISSING` unreachable, NaN reaching an append-only file as a bare token, and the trainer's no-data sentinel admitted as a real draw. Then the **trainer hook**: the contract moved to `src/sibyl/domains/equities/draw_series.py` so both writers share one identity, and `append_live_row` re-reads the just-written `metadata.json` through the SAME parser — identical by construction. Measured on gmk: 12 rows → **9 observations**, weeklies sd 0.0369 / seeds 0.0278 / quadrature 0.0462; over 9 observations a −2σ floor sits at −0.0361 (2 of 8 halt) versus +0.0031 over the 12 raw rows (4 of 8) — **the replicate bug would have doubled the halt rate**.
- **CI red triaged to its cause (no code):** of 5 red PRs, 4 carried verdicts predating the fix that had already landed — `test_a6_derivation` timed out at the GLOBAL 60s because those runs pre-date #2092's 240s conftest (#2085's failing run was 7 hours before it merged). `actions/checkout` takes the merge ref on `pull_request`, so `gh pr update-branch` clears them; applied to #2085 and #2066. #2112's red was the one real failure — `ModuleNotFoundError: lightgbm`, the `crypto-ml` extra absent from the `domains` shard, passing locally only because the worktree venv was synced richer than CI; guarded with `pytest.importorskip`.
**decisions:**
- Exit 3 BLESSED on `sibyl-equities-revalidate` (`SuccessExitStatus=0 3`, operator 09-05), reversing the unit's own #2010 no-blessing argument: that argument assumed exit 3 is rare, and with retired-basis bands it is the guaranteed quarterly outcome — a unit that fails on schedule teaches the operator to ignore failed units. Paid for by escalating 3 → 10 when the advisory's page fails, so the fallback surface returns exactly when the primary one is gone. **Revisit when VS-20 lands.**
- No numeric equities band ships before VS-20 without an operator-signed pre-registration ID (peer session's standing F20 ruling, applied to withdraw the 0.0478/0.0394 restatement).
- Ruling 5: A8 has NO verdict-ledger row (VOID lives only in the prereg doc) — M1 live scope is A7-only; never seed a synthetic row; §6 falsifier runs at n=1 until A8's real identity pins.
- Ruling 18: the exit truth table outranks the F7-pinned return shape — `PollOutcome` grew so a conflict page is a detection.
- Adjudication: adopt option-1; the memo's "A8" amendment number collides with the voided re-gate campaign → **A9** (operator note records the renumber).
- VS-10 pre-registration filed BEFORE any arm trains: baseline = the ADR-028 gate-bar recipe, treatment = +`use_meta_features`, K=3 seeds paired by seed on a frozen store with LightGBM determinism pinned; a mechanical feasibility gate (baseline scatter × √(2/K) ≤ 0.01) must pass before any treatment compute; KILL = D ≤ −0.02 ∧ all pairs negative, PROCEED = D ≥ +0.02 ∧ all pairs positive ∧ S_T ≥ the strict 0.0563 bar; HOLD pre-declared modal. PROCEED licenses a promotion pre-reg for a FRESH recipe artifact judged by live confirmation only — never a promotion, never a trial artifact. Operator voids the label (`deprecated`) and launches after the lock.

**incidents:**
- `scripts/sync_stats.py` counted the 15 Workflow git worktrees under `.claude/worktrees/` (9.7 GB of full repo copies, gitignored but invisible to `find`), so `just stats-fix` would have written **1360 R files** into README against a true 85. Skip set widened; the same blind spot was in /sync's own Layer-1 command.
- A red X carries no visible age: 16 of 18 open PRs are behind main (up to 130 commits, verdicts as old as 08-17), and GitHub renders a three-week-old red identically to a fresh one — I dismissed one as a runner flake on nothing but its shape before measuring.
- Stamp-file semantics inverted (observed on systemd 257; longstanding `Persistent=` behavior): REMOVING the stamp before a calendar change CAUSES an immediate catch-up fire at timer start, it does not prevent one — the #2100 deploy triggered a Saturday NFL retrain (accepted: fail-closed gate + the fresh #2101 atomic-save code). Procedure now a real runbook: `docs/runbooks/systemd_timer_calendar_change.md` (single standard sequence: pre-touch the stamp BEFORE daemon-reload).
- TWO SIGNED A9 registrations discovered 09-05 (#2093 q90 vs #2087 p95, merged 4 min 31 s apart on 09-02 by parallel sessions that could not see each other; the merged driver binds only #2093). Operator adjudicated: #2093 stands, #2087 superseded; the C4 study itself was already STRUCTURALLY REFUSED by its own §6.1.6 feasibility gate (4,417.5s/corpus → 3,929h vs 24h — ~160× over budget; profile + re-probe owned by the sibyl-61 chain). Durable lesson: parallel sessions signing same-numbered amendments need a registration-collision check before merge.
- gmk falsely presumed down ~2026-09-05T12:15Z: the box was UP (21-day uptime) — only the controller Mac's LAN route (192.168.1.5) failed; the Tailscale alias (`gmk-ts`) worked. Durable lesson: probe BOTH routes before declaring a host outage; a route failure and a host failure demand different responses.
- gmk deploy SSH key is READ-ONLY — first live push died after a successful draft; every push path must go HTTPS via the gh credential helper (#2064). Host drop-in carries `SIBYL_CLAUDE_CLI_BIN` for the unit.
- Transient Anthropic 429s killed two parallel implementer agents mid-task (both resumed cleanly from their interruption points).
- A `shadow_production` model sat with NO ARTIFACT for 13 weeks while every consumer reported green: the canary's "missing ic for shadow" hold is indistinguishable from "no evidence yet", the shadow-ic-log unit keys success on the incumbent's writes, and `registry_artifacts_match` fired at `warn` but was muted by a `surface::check_id`-only dedup signature (four chronic entries). Untracked serving-tier model dirs in the deploy checkout have no protection against working-tree operations — the 05-25 ablation dirs were lost the same way. Defenses filed as TODOS VS-16; the live retired-0.139 tournament bar (VS-14) and the 2026-10-01 revalidate HALT<0.08 (VS-15, P0) surfaced by the same map.

**state:** shepherd timer LIVE (15-min, quiet exit-0 until a new eligible verdict); A7 pinned identity adjudicated; preflight shows only the sibling outcome-kind row. Next science: draft the A9/C4 calibration amendment. NFL props Kalshi look ≈ Sep 22. MLB still has no production model. Equities has NO usable shadow (label void pending operator demotion); the corrected-basis `use_meta_features` question is pre-registered and awaits the post-merge paired run.

- shipped: A9 arc registration→launch (closes TODOS VS-4): driver #2097; supersession adjudication #2103 ("#2093 stands"); Amendment 1 signed #2114 (336h @ W=16, serial islands, identity hard gate); parallel driver #2120 + GLM follow-up #2124; launch chain armed on gmk 09-05 (verdict ~09-17). Feasibility gate fired as designed (74min/corpus = 3,929h vs 24h) before the amendment answered it.
- decisions: two parallel operator signatures (q90 #2093 vs p95 #2087, 4min31s apart) adjudicated — supersede, never rewrite; W is execution metadata, never §7.5 identity; registered 24.0 stays in the parameter file to preserve param_sha.

## 2026-08-24 → 2026-08-30

**areas:** nfl_props (new), research, autopilot, ledger, prereg, deploy, docs

**shipped:**
- **NFL player-prop observer, Phase 0 — designed, built, quadruple-reviewed, merged, deployed, and reading, in two days** (#2013 `abd424d5`, #2019 `95c01682`, #2028 `0e0faf67`; closes TODOS none — NFLP-1..12 opened): new `nfl_props` package (parser/resolver/ladder/baselines/store/box_score_ddl), migrations 064/065 (065 a conditional no-op without the R-owned `plays`/`games`), hourly capture + weekly backfill units, offline paired-read scorer with fail-closed censuses, Odds-API prop module with a hard CreditBudget. Review gauntlet: per-task reviews → fable whole-branch review (2 Criticals every scoped review had MISSED: the sweep×resume×candlestick interlock scoring the in-season read as zero ladders silently; the missing `_alternate` market key) → CI fresh-DB catch (065 vs `plays`) → panel pass 1 (exec-EV floored at 0 disarmed the pre-registered STOP; per-ticker anchor; `observed_at` column) → panel pass 2 on the fix diff (belt backfill, per-response stamps, empty-schedule = can't-answer). Rulings 1-39 in `.claude/handoff/2026-08-30/props_phase0_sdd_ledger.md` (1-36 at #2013's merge; 37-39 with #2028)
- gmk deploy + first readings: acceptance capture 325/325 markets exit 0; backfill 8,306 candles + 394 results; preseason read structurally unmeasurable (nflverse carries no preseason schedule/pbp) — recorded as §1's result; funded sportsbook pull (Over-only alternates → Ruling-38 anchored devig, 143/285 games, 2,943/3,000 credits) → **first measurable paired read: n=275 ladders/142 game clusters (of 143 pulled games; one fell wholly to the unresolved-player census), baseline excess −0.01471, 95% CI [−0.02088, −0.00857] — books beat the cheap baseline; STOP-direction prior**; prereg §1 filled + LOCKED before the first Sep-10 settlement (#2028)
- research_verdicts terminal-verdict archive Phases 1-2 (#1992/#1993, 08-28) + verdict-key/promotion-streak/gate-floor production fixes from its first live runs (#1999 #2001 #2003 #2009 #2011)
- Ledger honesty fixes: refused realizations must not advance the book (#2015); equities ledger↔log gap made attributable (#2008); Kalshi team-code translation for kickoff lookups (#2004); three follow-ups shipped, one REVERTED as unsound (#2020)
- A8: amendment №1 (the voided signature's parameters survive in the body, #2016); sealed corpus found, bound recomputed 44.84x (corpus burned for confirmation, #2029)

**decisions:**
- Props premise ruled FALSE in dollars (count caps make an 8¢ rung a $4 wager) — value re-framed as information per game; observer-first C→B under ADR-027; GO/STOP at n=19 game clusters ≈ Sep 22 (no Kalshi 2025 history exists — the venue rotates settled markets out at ~2-3 months; the observer IS the archive)
- Ruling 26/panel: a pre-registered "≤ 0" gate must be simulated under the null once — `max(best, 0)` had made the STOP conjunct unsatisfiable and five reviews missed it (memory: feedback_floored_statistic_disarms_a_gate)
- Ruling 38: Over-only alternates devigged via the book's own main pair (multiplicative anchor), stride-2 coverage at the real 20-credit tariff

**incidents:**
- Host slept repeatedly on battery (pmset sleep=1) killing 5 agent turns mid-review; caffeinate blocks only idle sleep — keep the Mac plugged in for long agent sessions
- Backfill exit 2 on first run = KXNFLREC's 161 listed events all rotated out (the designed detection, not a failure); SF DSAMUEL19 unresolved (roster drift, fail-closed)

**state:** observer LIVE on gmk (hourly capture + Tue backfill, OnFailure paging); prereg LOCKED; sportsbook prior says the bar is high; next event is the Sep-22 n=19 look. MLB still has no production model; A7 terminal; A8 blocked on identification.

## 2026-08-17 → 2026-08-23

**areas:** research, math/stats, ops, infra, monitoring, docs, ci

**shipped:**
- Producer test-infrastructure arc P1→P5, panel-sequenced and two-round-adjudicated per PR: MockTransport fails closed (#1901), captured vendor fixtures + adapter contract tests + the always-zero 207 count + the narrow NoUsableQuote guarantee (#1903), the session reconciler — superseding rows resolve what the runner could not know, 404 never auto-converts, mechanical credit-vertical worst-case recompute (#1906), ONE shared FakeAlpacaBroker on the pinned captures whose review proved the founding lesson against the fake itself — BUY+credit rejected, the two order ids distinct (#1915), and the typed broker seam with the fake↔Protocol conformance bridge (#1917)
- The #1917 round exposed that mypy could not resolve `sibyl` from scripts/ (every sibyl import Any; every scripts/ typecheck in the arc vacuous — proven by `x: SleeveBroker = 5` passing); fixed with mypy_path=src, the adapter's `**kw: Any` wildcard replaced by the seam's explicit signature, and a conformance anchor in the module mypy actually sees, all mypy-mutation-verified (#1917)
- RSI canary instrument rebuilt in three generations, each defect found BY the previous generation's new observability: per-slot fsynced ledger + ERROR-composition refusal floors + n_canary=0 refusal + three-point ledger integrity + throttle-aware ThrottlePolicy over a new pure claude_classify module (#1913); bare-mode isolation after attempt 1 proved the real starvation mechanism was AGENTIC SESSIONS loading the trading system's context — an A1-12 market-blindness violation — with user auto-memory leaking through --setting-sources "" (#1914); fail-closed strict envelope contract after attempt 2 burned 15/18 slots on token-arithmetic truncation the CLI never enforces — stop_reason is the only truncation truth (#1916)
- Reconciler first live run (08-20 11:01): superseded the 08-19 unknown to the campaign's first VERIFIED fill (42900c) with trade-log backfill, then the same session filled a second spread live (739/744, 43900c) — streak 3 green / 2 verified fills toward the 5-green Wave-3b registration gate (#1906)
- Producer rebuild carries: multi-leg mleg support + sign convention settled by the broker's own fill record, aggregate open-risk cap, session tri-state recovery (#1871..#1896 band, see 08-10 week tail for the 08-17 items)
- A6 C1 collection launch-reality arc (#1930/#1931/#1932: allowlist + sys.path + import-closure + index-flag scoping — three refusals, three scopings, tripwire green every time) → overnight collection 3 rounds/3,840 calls/zero errors → mid-collection monotone-crash repair under operator §4 ruling with the collection/derivation provenance-identity split (#1935) → **A6 criteria lane TERMINAL: 0 collection passes/3,840 (floor 5), ~88% duplicates — run 4 does not launch on the A6 instrument** (08-21)
- **The A7 instrument-lane amendment, designed → signed → FULLY implemented in ~30 h**: measurement-lane signed score S (min over 11 legs, bits/event) + f-referenced rank bar (α_pass 0.10) + 5-token associative channel + three streams incl. a_own (the coherent-feedback null) — 18 PRs (#1940–#1957) spanning constants/channel/runner, collector+seal/fidelity/audit, bar+partition, corpus loader, sufficiency ceilings, derive spine, replicates+criteria binding, certified sweep + leg-degeneracy artifact, prelaunch bundle (envelope equality / §2.9 decision MC / slot budget / extension independence / η), and the launch driver + frozen derive script with 27-file dependency-closed freeze tables (15 derivation + 12 instrument, now incl. claude_cli.py) pinned by a CI freeze-ratchet test
- Pre-freeze re-adjudication №1 (#1967): over-binding cap scoped by `overbinding_exempt_legs=("1.0",)` — the raw incumbent is the only leg that never recalibrates, so it binds structurally under gate-null worlds; decision anchors reduced to the bucket edges (−0.10/−0.01), 0.0 demoted to a published diagnostic; certified sweep parallelized (per-worker gate construction, order-independent aggregation by design; serial==parallel frozen-dataclass equality pinned) — 23 h serial → ~2–3 h at 12 workers. Golden comparison: the new rules applied to the old sweep's raw measurements flip the verdict to `satisfiable` on observed data alone

**decisions:**
- Run-3 canary operational amendment filed (docs/preregistration/2026-08-20-run3-canary-instrument-amendment.md): run 2 classified instrument-starved and non-adjudicative on a sufficiency/symmetry argument with post-observation disclosure; ONE re-run authorized binding in either direction; finality clause; execution attempts capped at 3 with a standing bright-line rule (zero committed slots = non-start; ≥1 = consumes); pre-registered live-telemetry/abort rule for attempt 3; attempts 1 (zero slots, non-start) and 2 (18 slots, consumed — 15 false-ERRORs from the instrument's own mis-specified truncation check, all 18 rows quarantined) ledgered
- Wave-3b amendment #2 draft complete on the code side (§2.6a matches merged reconciler semantics); filing gates on the arm's 5-green+verified-fill — streak 3 at Thu 08-20, so Monday 08-24 earliest
- A7 operator sign-off (08-21 12:12 EDT): α_pass = 0.10; yoked truth_noise_market diagnostic ON (η frozen); a_own third stream ACCEPTED at +50% collection cost (1,920 calls/round). A7 verdict-mapping decisions: criteria instability = TERMINAL at any round count (extension triggers are count/composition floors ONLY); zero-family-passes with a bar-viable corpus = structural RAISE (broken exchangeability), never a seal at crit1 threshold 0
- Panel discipline paid 5 material catches in 5 consecutive rounds (20–24): realized-cell status classes, tautological self-referenced bars (non_powerable was dead code), an inert null-injection knob passing via a patched trigger, the re-verify-re-mark verification bypass, and the non-dependency-closed freeze — each adjudicated vs source with refutations recorded on the PRs
- A7 §2.1 pre-launch gate fired on its first production sweep (ridge_regime: τ=1.0 over-binding at ~98% + no robust 0.0 witness) and was adjudicated a RULES defect, not an instrument defect — operator option A ("yes go" 08-23 13:39 EDT), implemented as #1967 with panel round 26 (all 7 legs). The 0.0 anchor was itself the round-21 over-correction: under the null E[S] < 0 strictly in the eligible region, so a robust 0.0 witness demands what the null world cannot produce — an over-correction is still a correction to null-test

**incidents:**
- Canary attempts 1-2 burned by instrument faults their own new observability caught within minutes (agentic-session starvation; token-arithmetic truncation) — the lesson class: a green check you never null-tested is theater, and each repair must not simply assume the NEXT unverified field (panel round 2 on #1916 made the strict envelope contract fail closed on anything unrecognized)
- mypy-on-scripts vacuity (see shipped): "mypy clean" claims on scripts/ throughout the arc verified nothing until mypy_path landed

**state:** A7 implementation + re-adjudication №1 merged (main `75d56b16`); gmk running the PARALLEL pre-launch artifact re-run (12 workers, launched 08-23 14:25 EDT, ~2–3 h; golden check predicts `satisfiable`); freeze-record tooling preserved at `.claude/handoff/2026-08-23/` — after artifacts land: cross-check raw measurements vs the 23 h originals → §5.3 freeze record → **collection launch = OPERATOR checkpoint, zero calibration calls before sign-off**. CI freeze-ratchet reddens any edit to the 27 frozen files until deliberately re-recorded (relax at closeout). Producer arm 3-green/2-fills; amendment #2 filing pending the 5th green (Mon 08-24 earliest).

## 2026-08-10 → 2026-08-16

**areas:** research, math/stats, ops, infra, monitoring, ci, docs

**shipped:**
- RSI A5-5.2 run-3 campaign hardened end-to-end: vacuous-suite postmortem with per-proposal nulls + vacuity guard + canary driver (#1771), the #1782 repair list (gate-stream share, shard-unique seeds, decision-level ceiling, prevalence criterion) (#1792), amendment A5 re-binding the false-promotion criterion to the decision level (#1787), and the pre-launch sweep that mirrored 'completed' to the two-leg IUT (#1796)
- Basis-harvest sleeve resurrected and honestly gated: CF Benchmarks __NEXT_DATA__ parse fix revived the producer dead since Aug 6 (#1780), skip-streak dead-man (exit 2) + per-index RTI staleness (#1789), and the #1805 BRR tracking-gate amendment — contemporaneous print-time measurement via bounded read_book_at (#1806) with per-root diagnostics riding the cycle report (#1809)
- Crypto RV-soak band-decision instrumentation: skip rows carry spread_cents + net_edge_cents on zero-legs (#1791) and spread_out_of_band skips record the would-be net edge via the same shared helper as the trade path (#1803) — day-one data leans toward a signal-side null for the ~Aug-20 band decision
- Deploy/systemd hygiene sweep: de-rooted the 6 remaining root-run system services (#1788), retired the user-scope sibyl-spot-prices double-fire twin (#1801), moved tournament variant configs off tmpfs to /var/lib/sibyl/tournament (#1804), and taught the stale-daemon sweep to skip Transient=yes units after the null-suite kill (#1808)
- Auto-fixer safety: worktree isolation for the two prod-checkout-editing auto-fixers (#1795) plus rescue of the four stranded auto-fixer edits with pin tests (#1794) and two gmk-local hotfixes — extractor fail-soft logging + econ NaN price guard (#1790)
- Monitoring: JSONL rotation for validator decisions/outcomes + RV soak events, clearing doctor CRITICALs (#1793); dx-paper-health kill-latch warning signature + repair of the never-working 6h re-page cooldown, made severity-aware (#1802)
- CI stability: outer pytest-timeout caps must exceed inner budgets (#1784), integration dune-build timeout 420→900s for Monday tournament contention (#1781); overnight LLM batch scans bounded by a wall-clock budget (#1776)
- Panel + bus fixes: Grok leg bumped to grok-4.6 with live-probed reasoning effort and the #1431 gate extended (#1813); PgEventBus reconnect stop made immediate with a conftest leak guard naming offenders (#1822); full /sync docs pass — models/README ADR-028 + MLB-revocation catch-up, basis amendment docs (#1817)

- Wait-work wave while run-3 computed: thread-leak guard widened to a prefix list with 48+2 leakers drained and a rename-drift self-test (#1830→#1840), dashboard-audit TimeoutStartSec race fixed with a derived-floor test (#1825→#1831), uv lock gate de-vacuified with mutation-tested workflow guards (#1734→#1833), PgEventBus lifecycle lock with two-phase connection publication (#1823→#1832), LessonsWritebackSubscriber finally wired + digest journal-tail inversion killed via invocation-scoped reads (CON-OP-4 + #1564→#1843) (closes TODOS CON-OP-4)
- The #1799 diagnosis: the soak was never broken — it detected real drift and exited 1 where the vocabulary says 2; the drift itself was two realization events silently dropped by a (ticker,date) idempotency key; fixed with a persisted per-book cycle_seq (key now adjustment|ticker|seq), PG seq-floor, atomic saves, cycle flock, exit vocabulary (#1844); durable-outbox endgame filed (#1845)
- Planning-surface reconciliation: 64 open TODOS items classified with evidence — 37 shipped + 15 obsolete closed with WORKLOG pointers, 12 real remain (#1835); 13 issues closed; first full exercise of the WORKLOG↔TODOS convention (#1829)
- **PRODUCER PROVEN (08-17)**: `smoke_trade` filled a real order on the Alpaca paper account — `ok=True, SPY260918C00850000, 1 contract, max_loss 1200c`. First options fill since 2026-07-17, and the first ever sized against the $10k sleeve base rather than the shared ~$97.8k account. New `trading/sleeves/producer.py`: sleeve-base sizing authority (equity may only REDUCE), max-loss assertion in the order path, and the admission test. Positions closed at operator instruction; net cost of the verification $3.01
- dx-paper deep dive: 163 fills EVER (all 07-08..07-17, two arms), 9 of 11 arms have never placed an order, `sibyl-strat@` disabled with zero instances ever started while the measurement timers ran. 7-leg panel: unanimous DESIGN failure; 6/7 say the per-arm + shared-account split IS the defect. Plan + evidence: docs/audits/2026-08-17-dx-paper-deep-dive-and-producer-plan.md
- M4 diagnosed: NOT accruing. 0/100 with ZERO settled rows — MLB's ledger stopped 08-08 on revocation, the paper book emits the starved 0.5/conf-0 stub, the quality gate correctly blocks every contract, and the promotion gate correctly HOLDS (today's candidate Δacc −0.0327 vs a +0.0100 bar). Blocked on model quality, not calendar
- v1.1 push (08-16/17): M4 unblocked — sibyl-retrain-mlb had been dying on its 2h ceiling, but the cause was PRIORITY not the ceiling (1h46m CPU across a 2h wall = 88% of ONE core, against 12 RSI shards at the SAME Nice=10; XGBoost sets no n_jobs so it never reached its parallel fits). Nice=0 + 4h seatbelt → first clean weekly run, models/mlb_20260816
- M2 preconditions: intrinsic-at-expiry settlement + producer-liveness attestation (#1858), the never-started-vs-dead correction after its first live run flagged 8 of 11 healthy dormant arms (#1861), dx risk fractions that had never bound (#1859→#1863), restart-aware dx-paper-health + rollup-deduped safe-merge (#1864/#1865→#1866); §9 Wave-3b amendment merged; settlement wiring + per-date-evaluable successor control open in #1869
- Five controls found reporting passes they could not support, four caught by running them against LIVE data rather than trusting green tests (#1844, the #1858 green-over-5-failed-reads regression, #1861, #1864, #1865); a second panel round then found three more false-pass paths in the merge gate itself
- Overnight dispatch triage 08-16: #1851 kept + panel-hardened (Ollama preflight made contention-safe — ReadTimeout no longer aborts a slow-but-alive backend), #1852 kept with corrected root-cause narrative + pinned id()-cache, #1853 closed (fabricated pandas-hang mechanism hiding a Decimal dtype regression)

**decisions:**
- First operator-approved amendment to a pre-registered spec (#1805 → #1806/#1809): basis-harvest BRR tracking gate re-based from live-mid-vs-stale-EOD-print to the book at the print's own timestamp; missing coverage fails the root closed (brr_tracking_unmeasurable), never the cycle; journaled in docs/superpowers/specs/2026-07-03-basis-harvest-design.md
- RSI amendment A5 (#1787): night-2 adjudication accepted, false-promotion criterion re-bound to the decision level; run-3 sweep pre-registered in docs/preregistration/2026-08-13-run3-sweep.md and replay-persistence in docs/preregistration/2026-08-15-run3-replay-persistence.md
- Panel model policy confirmed twice (#1813): never bump a leg to an announced-but-unserved model ID — Grok promoted to grok-4.6 only after a live probe; GLM stays on 5.2 because z.ai does not serve 5.3
- gmk headless-claude 401 class closed: year-long CLAUDE_CODE_OAUTH_TOKEN minted via claude setup-token into /etc/sibyl/env (re-mint ~2027-08)

- Run-3 replay-for-persistence protocol frozen BEFORE any attempt-3 data existed (docs/preregistration/2026-08-15-run3-replay-persistence.md): slope_deltas were never persisted; the pre-registered bit-identical-rerun property converts the gap into wall-clock
- THERE IS NO "§8 TERMINATION PATH". The plan of record (RCA:58 → ROADMAP → a 7-leg panel consult) assumed one; the frozen decision protocol contains the string `terminat` exactly zero times, §8 is fix-forward + a §9-moved LOOK DATE, and §5 enumerates exactly three branches. 2026-08-19 reads CONTINUATION / C-d, derived from the branches rather than from prose about them. Cost of the error: three days waiting for a ruling that cannot be made. Packet: docs/audits/2026-08-16-aug19-look-packet.md
- Wave-3b successor authorized by §9 amendment, forward-only, and deliberately NOT gated on the 08-19 look. Its control averages the members evaluable ON EACH DATE instead of intersecting all members, so one dead member no longer freezes the family — which is why it can launch without the #1860 producer-side sizing fix
- RSI is NOT in M1-M6 and does not gate v1.1 — it had been protected at the expense of the MLB retrain that does
- #1844 panel design ruling: the cycle_seq counter design affirmed over data-state keys (seq rollback is atomic with holdings rollback); the restore hole documented as soak-detected rather than overclaimed
**incidents:**
- Transient-unit kill (#1808): the post-merge hook's stale-daemon sweep 'restarted' the transient sibyl-rsi-run3.service on a docs deploy, destroying ~23h × 12 cores of null-suite compute — lesson: an actuator restarting a systemd-run transient re-runs it from scratch; skip Transient=yes, and an unreadable Transient property skips loudly (wrong-skip converges, wrong-restart loses compute)
- gmk hard crash 17:05 Aug 14 (power-style, 13-day uptime) killed null-run attempt 2 (9.5h lost) — but validated #1804: all five tournament instances came up from /var/lib where the pre-fix behavior was all-latched-failed; durable paths must be proven by a real reboot
- BRR tracking gate mis-specification: gate failed 65/77 healthy cycles at median 56.6 bps because it measured drift-since-print, not dislocation; the unbounded read_latest_book(now=print_time) silently returned the live book and every test passed — caught only by noticing the fixture's lone book sat an hour after the print; lesson: bound time-travel reads and make fixtures disagree with 'now'
- Basis-harvest producer dead since Aug 6 (CF Benchmarks changed the RTI page's __NEXT_DATA__ shape, #1780) — a scraping producer needs shape-drift detection, not just liveness

- The run-3 REPLAY driver aborted silently on every launch: `find` on a MISSING directory exits 1, the pre-existing-pickle scan ran BEFORE mkdir -p, `2>/dev/null` swallowed the message, pipefail propagated the status and set -e killed it with ZERO output (systemd showed status=1 with an empty journal). The script's own header documents this trap family — the ls→find switch dodged the empty-GLOB form and the missing-DIRECTORY form survived. Fixed in #1869
- Run-3 attempt 3 far outran its completion model (~42h+ vs ~21h modeled; K=8 per-replicate cost underestimated + weekend CI stole cores); collateral: weekly DL/MLB/NFL retrains hit their own runtime ceilings (result=timeout — ceilings correctly sized for an uncontended box), overnight LLM review honestly INCOMPLETE (exit 2, the #1810 fix validating live). Lesson: a 12-core research run and the weekly cadence cannot share the box; hold heavy timers during multi-day compute
**state:** Producer E2E-PROVEN (first fill since 07-17, account left flat); RSI replay ~9h into 30-35h with the binding verdict due ahead of the 08-19 look; both v1.1 gates blocked on PRODUCTION rather than calendar (M2 a producer that never traded, M4 a model that does not beat its incumbent), so neither has a defensible date until its blocker moves; producer rebuild queued as PROD-1..5.

## 2026-08-03 → 2026-08-09

**areas:** models, math/stats, research, monitoring, ops, infra, ci

**shipped:**
- ADR-028 equities cross-section rebaseline executed: SIP re-ingest + the three blockers fixed + deferred shadow diagnostics closed; v7's 0.139 Rank IC retired as a per-ticker-phase artifact, rebaselined to 0.0474/IR 1.331 with a promotion gate bar of 0.0563/IR 1.88 (#1644).
- Ledger identity repaired: one book one identity — settlement writer was tagged by the market, not the book, 276 rows repaired (#1697); drift healer preserves what it deletes and refuses to loop (#1701); numerical-identity guard on the paired comparator (#35) + loop input preservation (#1706); options kill-path crash + meta-loop outcome measurement (#1704).
- First edge-vs-market numbers: comparator on the quoted grid — the ADR-027 mandate metric (#1703); economics interim binary-strikes Brier + quantity on SettlementEvent (#1710); doctor parity probe + RV-soak accrual clock (#1707); the RV-soak depth producer that never existed, built (#1713); flywheel velocity rollup (#1719).
- Incident backlog's three root causes closed: alerts report the complete finding set (#1722), recovery events bypass the severity gate so incidents can actually close (#1723), SoR-above-notification + raw values in the projection (#1727), 'a detection is a SUCCESSFUL run' semantics (#1730), dead ipc-staleness watchdog revived with a default HOME (#1742).
- MLB promotion gate fired — the first pre-registered verdict in the system's life (#1756); YES-space normalization fixed on the settle path, killing the #1682 false-degradation engine (#1760); paper-config↔registry wiring audit automating the #1764 standing trap (#1765).
- RSI experiment program: amendment A2 — the two-arm design could never have returned p<0.5 (#1759); A3 — promotion gate re-based on the incumbent (#1763); A4 — information-confirmation gate (#1767); two-arm harness with nulls, canary, block loop (#1769); dispatch in-loop adversarial reviewer + its calibration harness showing it catches 1 of 5 (#1739, #1753); automerge allowlist calibrated DOWN (#1738).
- Expert-panel economics: OpenAI leg moved to codex CLI subscription, zero API spend (#1693); 1500s leg cap ending the aggregate timeout race (#1715); permanent low-effort ceiling for DeepSeek + Mistral (#1735); GEPA stages A/B — prompts hoisted to targetable constants + reward artifacts (#1731, #1737).
- CI/deps: security gates relaxed for a single-operator private repo (#1717); prod-extra audit made advisory (#1758); h2 4.4.1 and cryptography 50.0.0 CVE bumps unblocking pip-audit (#1733, #1694); dispatch token-HTTPS push transport preserving unpushed work (#1725); weather fail-closed tz-basis marker (#1716); DR runbook fixed — it told you to recreate the outage (#1714).

**decisions:**
- ADR-028 (2026-08-04): every pre-08-04 equities metric invalidated; v7 rebaselined to 0.0474/IR 1.331; challenger promotion bar deliberately set at 0.0563/IR 1.88 (the recipe retrained on the corrected basis), not the artifact's own number (#1644).
- mlb_20260712 REVOKED 2026-08-08 after FAILING its pre-registered ADR-025 look-1 verdict at n=100 (excess Δ+0.0139 vs +0.01 bar but Brier 0.2592 > 0.25 ceiling) — first completed pre-registered promotion verdict; MLB left with NO production model, paper-mlb pinned to the artifact path (#1756, post-mortem #1764, guard #1765).
- RSI amendments A2/A3/A4 locked: the K=1 assignment flaw acknowledged (min achievable p = 0.5), gate re-based on the incumbent, information-confirmation gate added (#1759, #1763, #1767).
- M2 decision day set to Friday 2026-08-07 with verified morning checks + clocks folded in (#1741).
- ADR-023 gate-mode reality corrected: crypto/economics/nfl/mlb/nhl run per-domain ADVISORY (the TOML is the SoT), not the previously documented mandatory binding (verified 2026-08-05).

**incidents:**
- Equities v7's headline 0.139 IC exposed as a sampling artifact — the 'cross-sections' held ~27 of 439 names — lesson: verify the cross-section a cross-sectional model actually trains on before trusting its metric (#1644, ADR-028).
- sibyl-ipc-staleness was a DEAD watchdog reporting success (missing HOME under system systemd) — lesson: a detection is a successful run (exit 2), a broken instrument is the failure (exit 1) (#1742, #1730).
- First edge-vs-market read: the crypto model LOSES to the market (coverage Δ−0.0097 / shape Δ−0.0512, low sample), and the crypto bracket ladder was found model-INDEPENDENT — zero learned parameters — making shadow-vs-production pairing vacuous (#1703, guard #1706).
- RSI two-arm design defect: K=1 randomization units meant the minimum achievable p-value was 0.5; 6 of 7 panel legs missed it — lesson: count assignments, not measurements (#1759).
- The pre-registered RV soak had been silently blocked because its depth producer never existed — lesson: a fail-closed gate needs its producer shipped in the same commit (#1713).
- Fifteen dead units traced to one unquoted character in /etc/sibyl/env; offsite backup rescued by scoping (9.79 GB → 0.81 GB) rather than capacity (session 2026-08-06).

**state:** MLB has no production model after the first completed pre-registered revocation; equities v7 stands rebaselined under ADR-028 (0.0474/IR 1.331, gate bar 0.0563/1.88); edge-vs-market measurement is live and shows the crypto model losing to the market at low sample; the RSI two-arm harness is merged with its null suite pending; all seven domains remain paper-only.

## 2026-07-27 → 2026-08-02

**areas:** ops, infra, monitoring, risk, research, security, docs

**shipped:**
- Incident→GitHub flood killed and the pipeline made honest: event-type allowlist + signature canonicalization + TTL close (#1544), Slack notice/actions (#1528), P1c.1 escalation-gated recurrences + 9am digest + next-9am snooze (#1550), supersede sweep for growing liveness sets + fail-open unknown-type surfacing (#1555).
- dx-paper liquidation class closed: flatten scoped to a strict us_option allowlist with injected classified fetch (#1559); ownership tag minted onto every order so an untagged order is unrepresentable (#1605); external account-binding oracle that asks the BROKER which account each unit authenticates to (#1582); dx-kernel joined the account isolation + manifest — the oracle's first live catch (#1623); account-isolation drop-ins tracked into the repo (#1579).
- ADR-027 satellite mandate authored + panel Amendment 1 folding the refutation in (#1585); measurement repaired from both ends: synthesized brackets write NULL not 50¢ (#1600), market_price_cents fixed to traded-side (#1606), scoring moved off the settlement bus (#1598) + per-leg ledger re-read eliminated (#1594), 2.34 GB decisions ledger no longer loaded into RAM per daemon (#1607), Aug-19 §4 kill path resurrected from dead code (#1601), test-fabricated strategy_trials rows quarantined (#1583).
- 43 GB TTLCache leak fixed — amortized sweep on write + maxsize; write-only keys were never reclaimed (#1586).
- Test-safety: ambient mutating SQL refused under pytest at both the db and ledger layers so tests can never write prod again (#1580, #1568); shell tests resolve bash from the shebang, killing 9 permanent macOS false-reds (#1573).
- Ops instrumentation: `sibyl doctor` read-only fleet interrogation with measured-vs-inferred separation (#1609), build SHA stamped into measurements with a deploy postcondition (#1593), release-clock watchdog — six ADR-026 accrual clocks in the 9am digest (#1620), alert-path hygiene closing 4 dark paths (#1576), unit-drift/ownership-sweep TOCTOU fixes (#1572), serving daemon try-restart on promotion flip (#1577).
- Backup rescue: borg prune-before-create + deferred prune failures (#1540), SIBYL_BORG_EXCLUDES for the quota-capped offsite (#1542), per-repo prune retention (#1546), OOMPolicy=continue so one arch OOM doesn't nuke the DL cohort (#1547), SSH-teardown recovery (#1476).
- CI + security: required-check workflows always run on pull_request — the paths-ignore deadlock (#1554), 6 live credential values redacted turning the secret canary green (#1570), mypy python 3.13 unblocking numpy 2.5.1 (#1571), audit scans the repo not the checkout (#1575).
- GH Projects + Milestones dev dashboard (#1622); CLAUDE.md trimmed to lazy-loading (#1560); deferred-graduations ledger (#1574); 15 undocumented monitoring modules backfilled + docs-coverage ratchet (#1567); NFL production model doc corrected to nfl_lf4_20260711 (#1535); data-layer audit — 131 findings remediated across measurement/corruption/harness/spend (#1635).

**decisions:**
- ADR-027 (satellite mandate): objective is edge-vs-market alpha, not capital preservation, on a 99%-paper satellite book; Amendment 1 adds D0 — no discovery widening until one domain carries a paired market-vs-model score (#1585, #1599).
- Pre-registration amendments filed: 01 quarantines test-fabricated strategy_trials rows (#1583); 02 pins the LIVE n_trials as governing Gate 2 (#1597).
- Standing operational order: do NOT mass-restart the eight dx-paper arms until ownership tagging (#1605) is deployed — a joint restart replays the cross-sleeve liquidation eight times over.
- dx-paper fleet moved to a second Alpaca paper account (sibyl-dx); a third account for Festina deliberately declined to preserve the ADR-020 HWM state.
- Dependabot PR #1561 closed rather than rebased — force-pushing a dependabot branch permanently breaks its own rebase; regeneration beats repair.

**incidents:**
- Incident→GitHub issue flood: 53 unique-signature issues in 3 days with zero coalescing — lesson: redaction that leaves alphabetic slugs makes every event its own signature; dedupe on canonicalized signatures and allowlist event types at ingress (#1544).
- dx engine found dead since ~07-26: all 8 strat arms zombied on a latched checkpoint-persisted kill, systemd reporting 'running'; the detector HAD fired (issue #1551, 86 occurrences) but sat unread in the flood — lesson: severity must encode consequence, and noise suppression is correctness, not hygiene.
- Cross-sleeve liquidation: the flatten placed real closing orders against Festina's holdings on the shared Alpaca account; the swallowed-error bug was the only thing preventing it — lesson: repairing an error-swallow can activate what it masked; scope actuators before surfacing errors (#1559).
- 43 GB TTLCache leak (~11 GB per long-lived trader, box at 41/48 GB swap; caused the 07-26 retrain OOM) — lesson: liveness ≠ safety; ask what triggers reclamation and whether it fires on its own (#1586).
- Offsite borg repo failed 10 consecutive days on a quota deadlock (create-before-prune) — lesson: order reclamation before accrual, and scope backup layers by threat (#1540, #1542, #1546).
- Date-rot in a fixture (_btc_between expiry) redded ALL CI on 2026-07-28 — lesson: pin test times relative to now (#1529).

**state:** Incident pipeline live and quieted to a daily digest; dx-paper arms deliberately down on a second Alpaca account pending ownership tagging; ADR-027 reframes the mandate to edge-vs-market with measurement as precondition; all domains remain paper, Festina equity book intact after the near-liquidation.

## 2026-07-20 → 2026-07-26

**areas:** research, models, infra, ops, security, ci, monitoring

**shipped:**
- R-strategy suite wave-2: Phase 0 instrument fixes — promotion gate made real, contract v2, net-of-cost booking, null baselines, parallel runner (#1448); dud amnesty retiring pca/wavelet/threshold (#1450); Phase 1 breadth — 12 new sleeves, package-risk gate, splits audit, survivor stamp, scaled-EW book (#1466); roster README generated from roster.toml (#1470). Wave-1 hardening landed first: PIT universe selection remediation (#1419), roster cap sized to the discovered suite (#1420), shared-scaffold consolidation + halt-gap guard + dcc/TE parallelization (#1423).
- Crypto v18 flag-gated Student-t density (fail-safe swap for lognormal_p_above) + v17 shadow-cohort retirement (#1422), then the RV-overlay soak shipped end-to-end: open-leg persistence + cross-cycle pickoff (#1437), soak unit env/lint fixes (#1439, #1440), scheduled scorer + STOP/GO threshold alerter (#1443), CryptoCompare rate-limit tripwire + news TTL cache (#1442).
- Crypto LLM feature chain un-darkened (WS2-A): LLM signal snapshot producer (#1425), persisted served snapshots for challenger training (#1428), CryptoCompare key wiring + writer-id provenance (#1430); WS2-B panel-of-N synthesizer ideation (#1436); flywheel actuation close — @paper_active wire + crypto LLM training consumer (#1446).
- WS1 live-gate self-proving for binary domains: paper_active confirm + demotion edges (#1415), ledger matcher + cohort mirror + pre-registration bars (#1421).
- ADR-026 execution: M5 aged-open settlement reconciler + NFL futures class-aware stale-open window (#1459); v1.1 close plan from the all-domain wiring audit (#1457).
- Incident-management pipeline built (flag-gated off): P0 PG-SoR dedup core (#1467), P1a event_type wiring + durable coalesce (#1474), P1b GitHub-issue projection (#1475), ingress-vs-sweep create race closed (#1478).
- Ops/retrain hardening: per-process DL-expert arch isolation after OOM (#1417), bounded sport walk-forwards so a slow leg can't SIGTERM the sweep (#1418), DL MAX_SAMPLES sized to the real 12G unit cap (#1477), economics weekly retrain un-frozen (#1461), MLB+NHL serve-health joins + retrain dual-writer (#1462), malformed /etc/sibyl/env surfaced before it kills set-e oneshots (#1435).
- gmk drift reconciled: canonical paper_crypto.toml (13 silent killers, 5 dead knobs) (#1456, #1451) + rescued NHL PIT hot-patch — leaked goalie/skater frames dropped from the backtester (#1452); config validate understands registry sentinels (#1454).
- Security wave post key-leak: Phase-1 secret-leak hardening — fixture lint + live-value canary (#1464), gitleaks scoped to HEAD's own history (#1472), dependency bumps clearing 14 Dependabot alerts (#1455); equities price-cache scale-seam repair tool (#1471) + snapshot timeout retries (#1453); org-migration ghcr path fix (#1458).

**decisions:**
- candidate_4 distributional forecaster: Phase-0 de-risk gate returned STOP — traded far-tail brackets are near-deterministic, shelved (#1412).
- Crypto v18 density stays default OFF until the pre-registered RV-overlay soak returns GO (≥14d); soak went LIVE on gmk this week (#1422, #1443).
- ADR-026 v1.1 readiness path adopted: all-domain wiring-audit findings + M5 reconciler sequencing (#1457, #1459).
- R-strategy wave-2 dud amnesty: pca/wavelet/threshold retired from the run set on measured non-performance (#1450).
- Repo home migration to sibyl-o org completed operationally (branch protection on, ghcr path fixed #1458).

**incidents:**
- OPS #2289/#2408: weekly DL-expert retrain repeatedly OOM-killed — lesson: isolate each arch in its own process and size sample caps to the real cgroup cap, not the machine (#1417, #1477).
- OPS #2350: one malformed line in /etc/sibyl/env silently killed multiple set-e oneshot units — lesson: validate env files at load and surface parse errors before sourcing (#1435, #1433).
- CryptoCompare key leak (#1435 issue) drove the Phase-1 secret-hardening wave — lesson: pattern rules miss real values; a live-value canary is the belt-and-suspenders (#1464).
- gmk config drift: live paper-crypto behavior diverged from the repo config (13 silent killers) and an NHL leakage hot-patch lived only on gmk — lesson: reconcile live-effective values back into git promptly (#1451, #1456, #1452).

**state:** Multi-domain system 99% paper with no live-routed domain; crypto v18 flag OFF while its pre-registered RV-overlay soak runs live on gmk; R-strategy wave-2 12-sleeve paper book measuring under the repaired promotion instrument; incident pipeline built but flag-gated off.

## 2026-07-13 → 2026-07-19

**areas:** models, risk, ops, monitoring, infra, math/stats, docs

**shipped:**
- MLB lookahead contamination closed cross-sport: record-once per contract stops the per-cycle flood (#1337), quarantine flag excludes contaminated rows from measurement (migration 052, #1338), 709 MLB rows flagged live on gmk (#1340), producer-side game-start guards for MLB (#1341), NFL kickoff lookup (#1342), NHL startTimeUTC persistence (#1345), MLB ticker-time ET-not-UTC fix (#1343)
- Crypto partition un-degenerated: coherent scalar-bracket partition Option B xgb_pava (#1346), all scanned events registered for coherent scoring (#1348), lognormal p_above for the coherent partition (#1352), P1b single-writer full-ladder recording with both identities and Σp≈1 (#1353), per-model grouping + Σp validity firewall (#1339), re-emission dedup before summing (#1333), expiry ET→UTC fix ('expired all day' evening events, #1355), single-settler ownership (#1357)
- Aug-19 look machinery built: decision-look verdict generator + dry-run (#1350), Family B informational benchmarks (#1351), Jul-20 checkpoint codified — ADR-025 MLB live-secondary + ADR-023 crypto ECE re-gate (#1329), nightly VaR/CVaR backtest watch (#1330)
- ADR-025 execution: look-1 market-baseline check operator-signed (#1362) and scheduled as a daily watch (#1364); §4 codified — forward gate + min-incumbent-window, panel 6/6 (#1374) with version-0-is-real-identity follow-up (#1375); NHL forward-gate game-start resolution wired now, not deferred (#1389); look-1 watch outage fixed (missing contract_id in the market-baseline fetcher, #1413)
- Exit-flip incident hardening + pager mesh: verify exits in position-limit bypass + dedupe resting exits (#1371), cancel-and-replace stale resting exits (#1376), both-scopes unit-liveness sweeper + 7 dark webhook types un-silenced (#1372), OnFailure instant-alert template (#1377), external Cloudflare-Worker dead-man's switch (#1378)
- Domain measurement resurrections: weather PAVA-coherent per-event ladders (W-c, #1392), IEM archive fallback settles ~296 stranded weather legs (#1390), settler city-code normalization (#1379), parsed T/B contract direction un-empties CRPS (#1336); economics KXGDP settlement + live contract list (#1380), settler carries realized scalars (#1381), scalar-bracket leg cap extended to economics strike ladders (#1387); basis futures quote path un-deadened (tick 86→588, #1383); NFL honest tournament bar + late-week injuries unit (#1382)
- Crypto v17 closeout: cohort honest-skip + flat-sweep tripwire stop the dead serving stream (#1363), era-floored signal watch (#1373), Phase-1 viability triage (#1396) with serve-context-faithful re-run — true verdict candidate_4 (#1402)
- R strategy suite wave-1: 20 new price-only R sleeves (#1411) + per-domain tournament leaderboard namespacing (#1404) and safe-path-token validation (#1407)
- WS1 variant infrastructure: registry paper_active status + live-independence guard (#1406), Thompson allocation weights consumed in variant lot sizing (#1409), unit-size ranking metrics via stamped lot multiplier (#1414), auto-promotion evidence trail stamped (recovered strand, #1395), paper-ledger divergence tripwire + settled-set foreign-id guard (#1394)
- Honesty + hygiene: dashboard capital remediation — real capital is $23.7k, not $194.8k (#1397); honest confidence on starved features + weather-CRPS observability (#1331); quarantined rows excluded from measurement_health (#1384); NFL v5 pruner sweep pre-registered (#1332) and adjudicated — all 5 HELD (#1335); ADR-026 v1.1 readiness bar + release-check --v11 (#1388); worktree-drift tripwire (#1349); DR item 8 proven, scorecard 10/10 (#1334)

**decisions:**
- ADR-025 §4 codified: sports promotion requires a checkpointed forward gate with auto-revoke plus a minimum incumbent window; version 0 is a real ledger identity (#1374, #1375)
- ADR-025 look-1 market-baseline check operator-signed 2026-07-15 and put on a daily watch (#1362, #1364); Jul-20 checkpoint runbook locked with the ECE identical-0.1911 caution and W-c deferral (#1361)
- NFL v5 pruner sweep pre-registered (#1332) then adjudicated: all 5 candidates HELD, selection NONE — nfl_lf4_20260711 stays production (#1335)
- Crypto v17 verdict corrected under serve-faithful context: candidate_4, not 'mixed' (#1402); shelving path set for the v18 density swap arc
- ADR-026: v1.1 readiness bar defined with a release-check --v11 mode (#1388)
- Lookahead-contaminated ledger rows are QUARANTINED from measurement rather than deleted (migration 052, #1338)

**incidents:**
- MLB lookahead contamination: post-game-start predictions had flooded the ledger every cycle (709 rows quarantined live); lesson: guard at the PRODUCER (game-start) and record once per contract — measurement integrity beats volume (#1337–#1343)
- Exit-flip incident 2026-07-16/17: stale resting exits and unverified position-limit bypasses flipped exits; lesson: exits need the same verification ladder as entries, plus a pager mesh so silent unit death can't hide (#1371, #1372, #1376–#1378)
- Dashboard overstated capital 8x ($194.8k shown vs $23.7k real) — honesty remediation Tiers 0+1 (#1397); lesson: money numbers on the flagship must trace to broker-confirmed sources
- Crypto v17 serving stream was dead (flat sweeps scoring as signal) until the honest-skip tripwire (#1363); ~296 weather legs stranded on rotated-out NWS observations until the IEM fallback (#1390)
- ADR-025 look-1 daily watch broke on day one — market-baseline fetcher missing contract_id (#1413); lesson: a new scheduled gate needs a same-week end-to-end run, not just merge-green

**state:** ADR-025's look-1 daily market-baseline watch runs against a quarantine-cleaned ledger, cross-sport game-start guards protect all new sports predictions, 20 R sleeves join the measured paper fleet under WS1 variant plumbing, and the pager mesh (OnFailure alerts + external dead-man) watches a still-fully-paper production surface.

## 2026-07-06 → 2026-07-12

**areas:** models, monitoring, ops, infra, math/stats, risk, docs

**shipped:**
- ADR-023 Phases 2–5: standing offline directional-Brier fail-fast gate (#1207); Phase 4 seeded 12 dormant strategies as isolated measured paper sleeves (#1223); Phase 5 honesty layer — net-of-cost NAV, global DSR, 1/N control, paired tests, kill criteria, NBBO capture (#1224) then NBBO-mid booking, put-write benchmark, PBO/BH-FDR, kill consumer (#1225)
- Crypto 4-link dead vol chain repaired: refresh_iv never called, refresh_options_summaries had no producer, OptionsFetcher never injected, perp ticker has no mark_iv (DVOL read) — SVI surface and options-implied priors had silently never run in production (#1219, #1220, #1221, #1222); plus IV percent-vs-fraction degenerate bracket probabilities (#1217) and OCaml kill-switch ignoring failed-fetch equity readings (#1216)
- dx-paper reliability tiers T1–T3: systemd watchdog + IPC self-heal (#1212), HTTP deadlines + circuit breaker + zombie guard (#1214), transport DRY + generation guard + pre-flight scoped to non-equity positions on the shared account (#1215, #1218); options-rail insufficient-BP no longer halts the book + trade-starvation tripwire (#1210)
- Look-ahead fixes: FMP fundamentals acceptedDate PIT leak closed (#1213); FeatureHealth no longer counts NaN/inf as healthy (#1209)
- Wave-3 pre-registration executed: 2026-08-19 decision protocol locked before data (#1240), sleeves un-starved via options-book NBBO fallback + weekly fill-calibration harness (#1241), MOP-vs-vanilla paired comparison (#1242), dx strat arms un-DOA'd (#1243), per-leg filled_qty schema (#1244); panel-review sweep hardened basis ledger + Kraken capture + persist-safe live-validation (#1227, #1233, #1234, #1204, #1230)
- NFL v5 rebaseline arc: opening-lines-only market features kill the v4 closing-line leak (#1248), situational_v5 + Elo-as-feature (#1251), calibration as final transform (#1252), weekly versioned retrain wiring (#1253), snap-counts extractor (#1263), historical opening-odds backfill (#1299)
- MLB/NHL serving repairs: MLB P0 serve-starvation (#1272) + P1 season-cumulative leakage removal (#1279); NHL P0 season-label bug (Oct–Dec games 100% feature-starved, #1275) + P2 leakage prune (#1286); MLB opening-line market features as ADR-025-gated candidate (#1302)
- Pulse dashboard redesign Waves 0–3 shipped (design system #1266; live/tomorrow/risk/promotion #1269–#1276; six money pages #1281–#1288; markets/prs/cicd/sports/chatops #1289–#1295) + performance arc: 19s crypto-flywheel endpoint off the render loop (#1303, #1261), /api/portal/live cache+coalesce (#1294), stale-while-revalidate (#1300), CSRF-free static caching (#1301); honest Live hero with paper framing + $0 confirmed-alpha subtitles (#1254, #1260)
- DR proven: restore-drill FALSE-PASS fixed (initdb race + swallowed errors, #1321), offsite borg leg built and verified same-day (#1325, #1326), DR scorecard + custody checklist (#1323, #1324); weekly encrypted DB backup to GitHub Release assets (#1259)
- Crypto v17 signal-viability arc: Phase-0 diagnostic (#1314), rank-IC + RECALIBRATABLE_SIGNAL verdict (#1315), isotonic recalibrator with decision-time proof (#1317), per-horizon breakdown + degenerate-member guard (#1318), weekly signal watch timer (#1320); MLB settlement zombie unfrozen (team-code map + UTC tolerance, #1305)

**decisions:**
- ADR-023 completed/codified with Phase-5 wave 2 (#1225): sleeve booking basis is NBBO-mid with per-side cost debit; kill criteria observe-only and operator-gated
- Wave-3 pre-registration LOCKED (#1240, docs/preregistration/2026-08-19-decision-protocol.md): 2026-08-19 decision-look goalposts frozen before data; no live promotion before Aug 19
- ADR-024: NFL gate rebaselined — LF-v4 production with an honest bar (#1265); v5 built on opening lines only after the closing-line leak (#1248)
- ADR-025: MLB + NHL honest rebaselines executed and documented (#1298)
- Crypto live-confirmation gate confirms on the shadow forecaster's ledger (#1205, merged 2026-07-05)
- Crypto v17 verdict reframed by measurement: 'decorrelate' → 'recalibrate' — signal is recalibratable, not dead (#1315)

**incidents:**
- Crypto's entire vol chain (IV refresh, SVI surface, options-implied priors) had NEVER run in production — four independent dead links; lesson: a feature 'shipped' is not a feature WIRED — grep the producer, not just the consumer (#1216–#1222)
- Paper phantom-flip false kill-switch trip 2026-07-11: resting-order sweep fills weren't mirrored into PnLTracker (#1267); lesson: every fill path must feed the tracker that gates the kill-switch
- DR restore drill was FALSE-PASSING (initdb race + swallowed errors) and the drill image floated off prod's container (#1321, #1354); lesson: a drill that can't fail proves nothing — pin images and fail closed
- Pulse page froze on a 19s crypto-flywheel endpoint blocking Promise.all (#1261, #1303); paper-equities daemon SIGKILL-flapped on uninterruptible sleep (#1249)
- MLB settlement had zombied on team-code/UTC-date mismatches, freezing measurement (#1305)

**state:** 12 newly-seeded strategy sleeves plus the crypto/options books run measured paper trading under the locked Aug-19 pre-registration; Pulse dashboard is the honest flagship; DR is proven with an offsite leg; no domain is live-routed.

## 2026-06-29 → 2026-07-05

**areas:** models, research, monitoring, exchanges, math/stats, infra

**shipped:**
- ADR-021 measurement fan-out completed across domains: generalized signal-settlement to all settler-resolvable domains (#1158), crypto scalar-bracket settlement from Kalshi public results (#1152), weather pre-gate recording + measurement-channel settlement (#1146), economics record-only recording (#1154) then settleable ids + record-once (#1177), NFL real settler over the games table (#1176), NHL+economics settle-enablement (#1173), per-domain recorded→settled→scored coverage funnel (#1151), backfill rescore of stale binary series (#1155)
- Equities flywheel CLOSED end-to-end and deployed to gmk: E0 leakage embargo (leaked challenger IC 0.091 → embargoed 0.012), E2 clone-guard, Δ-IC-vs-frozen-incumbent backtest gate with BH-FDR, T3 auto-retrain+register transmission (#1165), hard-validated feature_additions (#1168), A5 live-IC keyed by scorer cohort hash + deploy fixes (#1169, #1170)
- Crypto two-stage promotion parity: live-settled confirmation gate (#1178), backtest entry gate on Δ-Brier vs frozen incumbent (#1174), paired entry gate + OOS live-gate window + self-comparison guard (#1185), market-relative RPS with skill delta (migration 049, #1190), data-quality-halt taint veto on confirmation windows (#1167)
- ADR-023 Phase 0 + Phase 1: per-strategy options sleeve-NAV attribution over the shared Alpaca account (#1199, #1201) and the in-process ShadowForecaster scoring shadow models on production's own tick (#1202, #1203), plus live_validated registry stamp with safe demote (#1198)
- basis_harvest: US-legal CME cash-and-carry measurement-first paper track (#1200)
- Crypto feature un-starving: S4 LightGBM quantile-CDF distributional challenger (#1193), S5a live SVI surface fit + options-implied bracket priors (#1196), S5b CEX LOB capture pivoted Bybit→Kraken after the US geo-block (#1197, #1195), real Kalshi quotes with provenance/staleness for the paper book (#1194), 5 silently-NaN v16b features fixed (#1188), YES-prob coherence (#1189), mid-band trade filter (#1191)
- Tradier exchange adapter (equities + options, sandbox/live) (#1192); Ironbeam daemon-free CME futures execution adapter (#1160); CSP executor on real Public.com OPRA options data (#1157) after folding the OCaml dx-paper CSP loop into a Python executor (ADR-022, #1150, #1149)
- Futures Move 4: macro-regime exposure overlay + Bayesian param promote-gate (#1156); Festina 21d/63d proxy-IC series persisted (#1159); measurement sweep head-of-line starvation + futures mark honesty fixes (#1186); flywheel dashboard visibility + registry split-brain fix (#1184)

**decisions:**
- ADR-022: retire the OCaml dx-paper CSP loop in favor of a Python CSP executor with PG conviction + real greeks (#1150)
- ADR-021 Phase 2: crypto adopts the equities-style two-stage promotion (backtest entry gate + live-settled confirmation gate) (#1174, #1178)
- Challenger scoring rule fixed: gate on Δ-IC vs the FROZEN incumbent with label-horizon embargo — in-sample challenger wins were an artifact (#1165)
- S5b LOB capture venue decided: Kraken spot, venue-neutral lob_cex_* naming (Bybit 403s US traffic) (#1197)

**incidents:**
- Equities train-on-demand challengers were scored in-sample (no label-horizon embargo) — every challenger beat the incumbent by construction; lesson: gate on the DIFFERENCE vs a frozen incumbent and embargo by horizon (#1165)
- Bybit LOB capture dead on arrival — US geo-block 403; lesson: verify venue reachability from the deploy host before building a feature family on it (#1197)

**state:** All 7 domains now record→settle→score into the ADR-021 scoreboard, the equities challenger flywheel spins end-to-end on gmk, crypto has shadow-forecaster paired measurement, and every trading surface remains paper (no live-routed domain).

## 2026-06-22 → 2026-06-28

**areas:** monitoring, models, risk, ops, infra, math/stats, docs

**shipped:**
- Dashboard visual-audit remediation (75 findings): three boot-composite endpoints collapsing 13-14 cold-boot XHRs into one soft-fail response each, Waves 1-4 honesty/hygiene/polish fixes, the architect→synthesis rename completed so the hourly visual-audit stops 404ing; net-of-fees paper ledger + dashboard (#1062, #1068, #1065)
- ADR-020 live-routing gate stack completed fail-closed: §7 verdict provenance-bind, hard live-drawdown halt + KillSwitch consult, festina kill-switch auto-trip + cash_floor on AVAILABLE buying power, and festina-ISOLATED sleeve NAV so --additive account commingling can't false-trip the drawdown gates (#1063, #1064, #1069, #1072)
- NEXT-5 wiring #1/#2: earnings-event features served on the live score paths and one shared serving-features helper (gkx + earnings, tz/PIT-safe) across all 4 batch scorers — ending a NaN-serving drift footgun worth ~28% of v7 importance (#1070, #1071)
- Risk/wiring wave (06-27): observe-first risk gates made config-controllable + validated, correlation_stress wired as an observe-first position-limit multiplier, scoped control-plane-safe data-quality halt, feature-starvation upgraded to a fail-closed gate, DriftGate wired directly to auto-retrain tickets, cross-domain dormant-book watchdog, per-domain routing-health preflight (#1093, #1090, #1105, #1084, #1078, #1079, #1088, #1081)
- Honesty stubs + lint: MLB and NHL return an honest no-edge stub (not fake-confident neutral) on empty games_df; banned silent exception-swallowing in risk + research-queue paths; Alpaca quote-feed outages made loud (#1095, #1101, #1096, #1094)
- Curated-baseline playbooks close the kill_switch_no_playbook gap across crypto/MLB/NHL/NFL/equities; playbook score recompute after inject/backfill; R-strategy tournament winners auto-promote to shadow; reflective CI-fix loop + OPS_TICKET escalation for the kill-switch investigator (#1059, #1066, #1073, #1077, #1097, #1098, #1099)
- ADR-021 Phase 0 honesty batch: flywheel honestly re-labeled, Hermes procedural-memory self-improvement quarantined, alphabetical under-used sweep deactivated, promote the TRAINED challenger never the parent, DSR/overfitting gate made fail-closed + crypto brought under it, real drift→ticket firing restored without a fabricated PSI (#1106, #1107, #1109, #1110, #1111, #1113, #1117, #1116, #1112, #1108)
- ADR-021 Phase 1 measurement scoreboard: the alpha event ledger (one immutable row per prediction, provenance minted at decision time, settled back-fill idempotent), NFL production-quality series + portal flip, crypto event-level RPS over the scalar-bracket partition, idempotent series on window_anchor natural key (migrations 039-041) (#1115, #1118, #1122, #1124)
- ADR-021 Phase 2 advisory evaluation harness: equities into the unified series + lazy challenger registration, paired challenger-vs-incumbent read-path with small-sample guards, the live-settled confirmation AND-gate (advisory-first) wired into promotion_gate.decide(), operator verdict surface + override audit (migrations 042-045) (#1125, #1126, #1127, #1128)
- MLB fan-out + ledger durability: MLB onto the binary measurement spine, empty signal.domain resolved so single-domain books actually record, settlement identity recovered from the PG ledger on registry loss (#1129, #1131, #1130)
- Deploy/expert-panel: OCaml rebuilt on deploy (dx-kernel stale-binary fix); expert panel gained GLM/Kimi/Mistral legs (#1119, 996f2f9b)

**decisions:**
- ADR-021 ACCEPTED (2026-06-28): the flywheel honestly re-labeled a research-generation + challenger-evaluation system, NOT a value-producing autonomous learning loop — it earns $0 by construction; measurement-first plan supersedes ADR-005's optimistic framing (#1106, #1107)
- Hermes procedural-memory self-improvement quarantined; alphabetical under-used sweep deactivated by default (ADR-021 Phase 0) (#1109, #1110)
- DSR/overfitting gate made fail-closed and crypto brought under it (#1113, #1117)
- Live-settled confirmation gate ships ADVISORY-FIRST — logs but never binds until the operator flip (#1127)
- §7 LIVE auto-admit bound to a real PROMOTION_APPROVAL provenance row (corrected a stale override-only reading of §7) (#1063)

**incidents:**
- MLB paper book had recorded NOTHING to the ledger despite green CI — empty signal.domain on single-domain books, a runtime gate the static grounding missed (#1131). Lesson: live evidence > code reading; verify the row actually lands
- The sleeve-NAV saved-marks fallback was silently dead: an unimported json raised NameError inside a broad 'except Exception' (#1072 review). Lesson: a broad except on a FALLBACK turns a hard bug into a silent one — narrow to data-error types
- Narrow test subsets gave false-green twice during the dashboard work (an unrelated file add flipped a test; OpenAPI-drift + panes gates red outside the subset). Lesson: verify with the FULL CI mirror (just pre-push), never a directory subset

**state:** ADR-021 measurement scoreboard live end-to-end (Phase 0-2, advisory) but measurement-starved — model_performance_series holds only MLB Brier points; ADR-020's fail-closed gate stack complete for the ~$1k live equities path; all trading remains paper.

## 2026-06-15 → 2026-06-21

**areas:** models, research, infra, ops, risk, monitoring, ci, docs

**shipped:**
- v1.0.0 GA SHIPPED (2026-06-15): release-check READY (C5 soak matured incident-free), signed v1.0.0 tag + GitHub release (release commit 8e85acce); the launchd gmk-postcut-deploy job fired, deployed, and self-removed; post-release housekeeping + session closeout (#951, #952)
- README truth audit pre-cut: 6-agent audit found the model/feature section pervasively wrong (7 of 8 models cited catalog not trained feature counts) — all fixed, plus two rendered-only doc bugs and the marble doc-nav header (#948, #949, #950)
- v1.1 flywheel-finish: the ADR-005 merit-promotion loop CLOSES end-to-end — feature_additions challengers now train a real v7-faithful variant on demand (atomic staged train) instead of scoring the byte-identical parent; the synthesizer emits computable features grounded by the new equities feature_catalog oracle (351-column union, 254 under-used); the loop proven closed with a seeded challenger (#964, #965, #963)
- v1.1 integrity fixes: honest tournament DSR sample size (effective rounds not ticker-count-sum), cumulative-trials selection-bias count (DSR n_trials + Šidák bar), overlapping-label leakage purged at walk-forward seams, opt-in per-ticker sample-uniqueness weights (#959, #961, #954, #958)
- v1.2/v1.3-prep: honest ADR-005 §5 DL-cohort diversity gate; deep-hedger artifact-integrity hardening; anomaly arm emits computable challengers; flag-gated pointwise formula features (#972, #973, #968, #970)
- gmk hygiene: retired the stale equities_v8c soak/canary units in both scopes + repo; deduplicated 8 cross-scope double-fire units (tournament-rank had been promoting twice ~2 min apart, ingest-equities double-hitting FMP); skip-worktree runtime-mutated model artifacts (#966, #960)
- Festina covariance-aware sizing arc: λ·wᵀΣw name sizing shipped dark → wired to a real Σ from the cached price store → scoped to the held candidate set → ENABLED on the paper book at λ=0.25; revived the dormant paper book (percentile-rank normalization) (#991, #992, #993, #994, #995, #996)
- Crypto v17: rolling recalibration shipped default-off/shadow with persisted shadow fields, then applied on the live event-ladder path; the cohort decorrelation plan was STOPPED at Phase 0 — the cohort has no live skill to decorrelate (#987, #989, #990, #974)
- Futures paper stack made real: real-dollar price mode, paper books wired onto it, every open position marked at the client's real price, real-cents accounting, SHORT-position realized P&L/cash/cost-basis corrected (#1010, #1012, #1015, #1018, #1017)
- Dormancy/degeneracy monitoring wave: festina dormant-book monitor + order-ledger execution-gap check, generalized paper-book dormancy monitor, dx-paper degenerate-output monitor, content-degeneracy guard — catching the silent '0 orders' failure class (#999, #1003, #1014, #1016, #1013)
- Risk: VaR/CVaR backtest harness (Kupiec + Christoffersen + ES); advisory LLM self-consistency guard (#1002, #1005)
- ADR-020 path opened: the minimal defensible equities live-routing ADR + Phase-0 first-live-order pre-flight checklist + Phase-1 D+A safety interlocks; net-of-cost TCA in the execute path + 'festina tca' CLI; conviction-proportional sizing + γ-comparison backtest soaking dark (#1025, #1027, #1047, #1019, #1023, #1021, #1024)
- R-strategy flywheel: harness + contract + reference strategy, then 4 specialist strategies + tournament runner; OCaml paper-book returns tap; futures sleeve gated on measured PSR efficacy (#1036, #1037, #1035, #1020)
- Autonomous sports promotion gate closing the retrain→prod gap, with paper sports configs following registry production (@production sentinel); NHL/MLB offseason + season-context fixes, NFL plugin DB auto-init (#1049, #1050, #1052, #1048, #1053, #1055, #1054)
- CI/infra: wiring-gap ratchet catching 'built it, forgot to wire it'; uv.lock consistency enforcement + dependabot on the uv ecosystem; Ops Portal performance/data-viz overhaul; Odds API free-tier budget pacing; real MLB Statcast whiff/chase/sprint ingest (was hardcoded NA) (#1046, #1009, #1008, #1039, #1038, #1042)

**decisions:**
- v1.0.0 GA cut (2026-06-15) — tag signed and released; pyproject bumped to 1.0.1-dev; ADR-006 status → Met
- ADR-019 proposed (2026-06-15): v2.0 GA readiness — the model-trust gate, an executable finish line before the work starts
- ADR-020 proposed (2026-06-20): minimal defensible equities live-routing path — ~$1k LIVE_CAPITAL_CEILING via 'sibyl festina execute --live' on Public.com (#1025)
- v17 cohort decorrelation STOPPED at Phase 0 — measurement showed the cohort has no live skill (#974)
- Autonomous sports promotion gate established: Δacc/ΔAUC/Brier fail-closed candidate→production, paper-autonomous per ADR-005 (#1049)
- Shadow equities_v8_use_meta_features held on the autopilot canary's 4-week AGE gate (matures ~mid-July) — no action

**incidents:**
- README model stats pervasively wrong pre-cut — docs drift toward catalog counts, not trained ones. Lesson: pin to metadata.json trained counts, centralize in one table
- 8 cross-scope double-fire systemd units on gmk (user + system scope both enabled), including tournament-rank promoting twice and a double FMP rate-limit hit. Lesson: system scope is the deploy SoT; retire on the host (both scopes) before deleting from the repo
- Earnings serving feature was a no-op in production (tz-aware store vs naive as_of → raise swallowed → NaN); tests passed only on naive fixtures. Lesson: adversarial review catches what green tests miss; test with production-shaped tz data

**state:** v1.0.0 GA live and deployed to gmk; all trading paper; the autonomous merit-promotion loop closes end-to-end for equities; ADR-020's ~$1k live equities path defined with Phase-1 interlocks in place.

## 2026-06-08 → 2026-06-14

**areas:** infra, ops, models, research, risk, monitoring, ci, docs

**shipped:**
- GA release-check hardened: closed false-PASS classes found by the GA code review, authenticated gmk portal probes, reconciled the C-criteria block to 11/12 PASS with C5 (30-day soak) the sole open gate (#831, #827, #836, #834)
- Flywheel plumbing batch: canonical settlement sink + contract-grained dedup + flock on shared sinks + per-book settled sidecar; unjammed equities tournament intake with per-challenger scoring + slug dedup; retry budget in ResearchQueue; retrain→evaluation link via eval-newest mode; built the shadow→live operator exit (promote-from-shadow) (#838, #847, #849, #835, #853, #840, #839, #832)
- Dispatch loop resilience: adopt-existing-PR + reclaim orphaned claims, reclaim_stale timeout fix, OPS_TICKET→dispatch routing, merge-approval freeze knob (#842, #851, #843, #846)
- Ended the recurring gmk working-tree drift: stopped tracking runtime state + skip-worktree bootstrap that survives re-clones (#856, #857)
- Bayesian/regime arc: fixed a LIVE inverted HMM regime convention that was sign-flipping crypto Kelly in paper; shipped ADR-016 carry-forward Bayesian tournament posterior, DCC-GARCH CVaR stress floor, sector-pooled alpha tilt — all dark-flagged off by default (#884)
- 20-PR merge campaign landed collision-safely; dependabot batch consolidating 9 colliding bumps; fixed the latent deploy-local.sh hazard where 'uv sync --extra dashboard' stripped every prod extra (torch/alembic/db) on deploy (#887, #892, #888)
- gmk load remediation: made the edge-scanner on-demand (PartOf consumer) + cached predict() per contract, ~3.3→~0.8 cores; drained the OPS_TICKET backlog 186→6 (#898, #896, #895)
- Risk: capped crypto scalar-bracket legs per event (Layer 4c), extended to weather scalar-brackets, and added an aggregate per-event $-ceiling — the correlated-partition exposure fix (#866, #911, #916)
- Service-digest over-ticketing spiral killed at the root: honest cause_hints for static/timer-less/never-started units, judge oneshots by Result not age, stop ticketing cross-scope phantom units — the entire false-positive class drained post-deploy (#908, #917, #919, #920, #932, #936, #909, #913, #922, #947)
- Pre-GA pristine sweep: retrain-equities exit-128 fixed by dropping the prod→main model push (PG is SoT), MLB retrain timeout 30m→2h, seasonal val_season clamp for offseason training, all post-training bookkeeping made non-fatal (#938, #934, #941, #942, #943)
- ADR-017 (options strategy taxonomy amending ADR-002 §1) + ADR-018 (volatility strategy suite roadmap) written from the earnings-straddle salvage assessment (#939); earnings-aware overlay implementation drafted (#940)
- Dev-infra: worktree commits now prefix-free (pretool guard resolves the effective worktree; also closed a hole where '-C <main>' slipped the block), new-claude-session defaults to origin/main (#944)
- OCaml engine extension: incremental live-risk, futures term-structure, perp risk+gates, pricing invariants (#905)

**decisions:**
- ADR-016 accepted (2026-06-10): carry-forward Bayesian tournament posterior — shipped dark behind SIBYL_TOURNAMENT_POSTERIOR_GATE
- ADR-017 + ADR-018 proposed (2026-06-14): making + naked-long-into-events stay retired; overlays + defined-risk relative-value vol get a paper-soak-gated path (#939)
- v1.0.0 GA cut gated on C5 alone (30-day clean soak maturing ~2026-06-15); models/ untrack (423 tracked files, root of gmk dirty-tree) deferred post-cut
- sibyl-dx-paper-earnings-straddle disabled — not on the ADR-002 production allowlist, was crash-looping
- State-space consumer seam DECLINED after adversarial review (net-negative)

**incidents:**
- RED MAIN mid-merge-campaign: #868's test pinned the leak #861 fixed at source — a semantic (not textual) conflict the per-file collision graph could not see; hotfix #888. Lesson: collision-safe ≠ semantics-safe
- gmk load spike: an always-on edge-scanner producer (WantedBy=default.target) ran forever for a dead consumer + an unwired predict cache. Lesson: 'load high' → check swap/iowait not just CPU; stop/start-coupled producers must be PartOf=
- OPS_TICKET flood (#1734→#1787 ops tickets) traced to gmk running STALE digest code — deploy lag outran the daily oneshot. Lesson: a ticket flood with empty journal tails = deploy lag, not new bugs; deploy + close, don't re-investigate each
- LIVE inverted HMM regime convention had been sign-flipping crypto Kelly in paper trading until #884. Lesson: pin ordering conventions (0=bear ASC by mean return) with tests

**state:** Eve of v1.0.0: all trading paper, gmk fleet swept green (digest would-ticket = 0), GA cut waiting only on the C5 30-day soak maturing ~2026-06-15.

## 2026-06-01 → 2026-06-07

**areas:** infra, ops, models, risk, monitoring, research, ci, exchanges, docs

**shipped:**
- Equities gkx/sr score-time alpha bug fixed and DEPLOYED LIVE (#548, #559, #560, #561, #562): v7 was serving ~39% of its trained signal as NaN (gkx_* = 28.1% of importance computed only at train time, across 3 independent score paths); shared feature assembly wired into all three, shadow-diff Spearman 0.61→0.72
- Crypto DL cohort repaired end-to-end: 90 dead features dropped via availability filter (#580), SequenceNormalizer fixes saturation in all 5 experts — mamba was pinned at ~0.0 on raw mixed-scale inputs (#598, #600), test-deep CI shard so torch tests actually run (#599), offline outcome settler (#604), weekly retrain repointed at the cohort (#573), degeneracy guard rejecting hollow experts from auto-promote (#653), count_dl_experts 0→5
- ADR-011 registry→PG cutover EXECUTED on gmk 2026-06-02 (#546, #558, #602, #608, #609, #616, #617): PG is SoT, registry.json export-only, tags persisted, flywheel stops committing the JSON
- Positions/P&L honesty arc: mark-to-market ledger (#592), Positions page surfacing live Kalshi/Alpaca/IBKR holdings (#586), PublicReconciler (#594), unified portfolio NAV + real equity curve (#659), monitored reconcile + drift escalation (#595), CAS ledger upsert (#583), settlement realized from exact cost basis killing checkpoint drift (#661), OCaml DX position reconcile (#587)
- Autonomous-dev loop matured: rate-limit-aware worker (#626), Telegram tap-to-approve + OpenClaw approval path + poller daemon (#658, #670, #674, #676), event-driven LISTEN dispatch replacing the poll timer (#728, #729), idle-time PR reconcile (#731), rebase-before-merge (#725), then flipped to PR-only/never-auto-merge with auto-dev labels (#749)
- Dashboard truth-in-labeling campaign: Waves 1-3 stop panels faking zero/green over broken sources (#666, #671, #675, #681, #682), ground-up money-first Live page rewrite (#685), models read PG (#730), macro calendar + paper MTM (#724), deep fixes for 12 audit issues (#745), visual defects (#734)
- Tournament loop unblocked: recurring all-active round-runner + weekly per-domain timers (#662), terminal-fail unconvertible tickets (#663), round-runner consolidation (#667), horizon-backdated scoring (#669), panel-based cohort scoring (#672), NHL futures settled via Kalshi results (#673)
- R/OCaml leverage batch (#660): phantom-type-enforced risk ladder in OCaml (gated.ml — skipping a gate is a compile error), BinaryPortfolio/EventId correlated-bet structural types, uncertainty-aware sizing, t-copula→CVaR, Bayesian online updates
- Guards + deploy hygiene: worktree-self-removal Rule-0 guard + safe worktree-gc (#733, #760), native pre-push ruff hook (#737), post-merge stale-daemon restart on gmk (#736), safe-merge red-main guardrail (#754), ~524-test CI gating gap closed + CPU-pinned units (#743), pip-audit gate (#752), integration psycopg2 gate (#769)
- F11 autopilot backtesters for NHL/MLB/economics + Festina source consumer wiring (0.35 of composite weight was producer-shipped but consumer-unwired) + WalkForwardLive PG guards ending silent empty-glob zeros (#726)
- Four activation workstreams from the 'built, not deployed' audit: earnings-straddle activation + dead-code parking (#762), commodity/FX TSMOM $500k paper sleeve over 8 roots (#776 + crash-loop hotfix #789), 5 dormant weather strategies + the never-called forecast feeder fixed (#786), unified crypto+equity hedging investigated and DEFERRED to a scoping doc (#787)
- Phase-3 D0 derivatives/hedging substrate merged: canonical position book with fault-injection gate (#796), companion-opener seed (#797), byte-for-byte OCaml↔Python OptionIntent/OptionAck wire contract (#798), multi-leg net-Greeks caps (#799), OptionExecutionEngine (#800), end-to-end wiring + OCaml brain (#801), Greeks-aware stress gate (#802)
- WS-FLY continuous-PnL flywheel: PSR StrategyTournament + MtmAnomalySubscriber + MTM producer (#793), atomic calendar-roll PairedExecutor (#794), N-book orchestrator sleeves + per-sleeve PnL (#795); real settlement_stats wired into the ADR-005 §5 gate (#805) and stacker-gate reasons disambiguated (#807)
- MESM26 contamination containment (#791, #792): foreign-contract guard at both submit sites, MES→futures ledger-domain resolution, per-cohort ledger domains, repair script + runbook
- 06-06 closeout: equities dashboard $0 fixed via ledger-first read (#811), per-domain settlement poller ends the binary-tournament 0-round gap (#812), obsolete equities_alpaca reconcile target retired + escalation guard hardened (#813); 20 directory READMEs + docs sync (#803, #808, #810)

**decisions:**
- ADR-011 registry PG cutover executed on gmk 2026-06-02 — PG is the model-registry source of truth from this week on (#617)
- ADR number collisions resolved 2026-06-02: deep-hedger 006→012, canonical-paper-ledger 009→013; ADR README index + numbering convention added (#630, #739)
- v1.0.0 GitHub milestone created, due 2026-06-15; GA verdict: soak-gated not work-gated, with C4/C5 vacuous-gate machinery repaired (labels created, mtime-based check replaced)
- Autodev policy flipped to PR-only — the autonomous dev loop opens labeled PRs and never auto-merges (#749)
- Workstream D (unified crypto+equity hedging) deliberately DEFERRED after scoping showed the audit understated the work (#787) — then partially executed days later as Phase-3 D0
- ADR-005 §5 settlement precondition now passes on real 281/5 stats; stacker (insufficient_rounds) and deep-hedger (NN −9.8% CVaR vs analytical) gates evaluate and correctly HOLD — no promotion, no bypass

**incidents:**
- Equities v7 served ~39% of its trained signal as NaN in live scoring for its entire production life to date (train/serve feature skew across 3 score paths); lesson: features computed in the trainer must be computed by a shared assembly the scorer also uses
- ~20 torch DL test files silently skipped in CI via importorskip (shards installed --extra dev, not deep) — exactly how the expert-saturation bug shipped (#599); lesson: a skipped test suite looks identical to a green one
- Economics phantom daily_loss kill-switch trip: canonical-ledger fold reseeded the book to $10k while the kill-switch kept a stale $15.7k baseline (#714); lesson: rebasing equity requires rebasing every gate baseline that references it
- MESM26 CME future contaminated 8 non-futures paper books at the 50¢ unknown-contract default, and #772's reseed masked it as a legit position; lesson: a self-heal that reconciles state to a checkpoint can launder contamination — guard the class, not the instance
- Hand-rolled worktree-remove loop deleted the live session's own cwd, killing every subsequent shell (posix_spawn ENOENT); made structurally impossible via Rule-0 guard (#733)
- Commodity sleeve crash-looped on first gmk deploy — max_total_exposure_pct 2.0 vs the framework's (0,1] validator, which the tomllib-only test never exercised (#789); lesson: construct the real object in tests, don't just parse the config
- gmk config drift (paper_equities.toml still exchange=alpaca vs repo 'paper') produced a false $112/9-mismatch soak red against an idle account (#813); lesson: deployed config is state to reconcile, not a mirror of the repo

**state:** All 7 domains plus new commodity-TSMOM, weather-ensemble, and earnings-straddle sleeves paper-trading on gmk with the model registry cut over to PG, v7's live alpha repaired, the autonomous dev loop running PR-only, and every promotion gate evaluating on real settlement data and correctly holding — GA cut targeted 2026-06-15.

## 2026-05-25 → 2026-05-31

**areas:** infra, ops, math/stats, models, risk, monitoring, ci, docs

**shipped:**
- ADR-012 deep-hedger gated unfreeze (#413, filed as ADR-006): new trading/hedging package — Heston calibrator, fail-closed deploy gate (≥5 DL experts + ≥100 settlements/3 domains + NN beats analytical CVaR), atomic staging→prod promote, NumPy twin of OCaml Nn_inference; no-regression invariant = analytical fallback until promotion
- ADR-007 OCaml quant kernel transport: callable NN kernel + cross-language parity contract (#456), persistent sibyl-dx serve daemon + DxKernel client (#478), A2 shared Unix-domain-socket fleet kernel with adversarial-review hardening — accept-loop backoff, fd-leak fixes, 0600 socket (#520)
- ADR-008 R statistical service: warm Rscript JSON-RPC worker + EVT tail risk (#483), rugarch GARCH(1,1) (#499), fit_copula + cointegration methods (#515) wired into CVaR-EVT/GARCH paths (#565) and a stat-arb cointegration gate (#569); gmk activation runbook (#532)
- ADR-009 differential-testing discipline cashed in: BS runtime parity (#492), erf-accurate OCaml norm_cdf (#511), SVI vectors (#509), Heston/SABR — catching a real 5x SABR bug (#512), Bates + Rough Heston completing the exotic net (#517); ADR-010 Blocker 1 cleared via OCaml BAW American pricer matching Python to ~1e-14 (#514)
- ADR-013 canonical paper ledger built out: shadow ledger phase 2 + settlement opt-out (#503), settlement producer + shadow-soak job (#504), equities producer (#508), copy producer + 3-way assert + gated cutover (#513), copy-book dedup (#516), live-money coverage + futures MTM fold (#521), P&L display/double-count fixes (#501)
- CI/CD audit remediation — 87-agent audit, 72 findings, ~60 fixed (#458 arc + #477, #481, #482, #486): fork-gating self-hosted PR jobs, real gitleaks gate (was continue-on-error no-op), bandit SAST, alembic on the live deploy path, caches moved off the 10GB GH cap onto per-runner disk, nightly integration via reusable workflow
- Session-guard consolidation: 3 guards/4 escape vars collapsed into one PreToolUse layer making the main checkout fully git-read-only (#493, #497, #500) with hermetic 26-case CI test
- PortfolioOrchestrator book-share stack (FU2): split substrate + ES stress-headroom bias + CLI/status/runbook (#419, #420, #423, #398, #390, #392); Moskowitz-Ooi-Pedersen multi-horizon TSMOM signal (#412); IBKR ContFuture parquet source (#396)
- Bates promoted to production stress_headroom (#427) then triple-defended against outlier tail values (#432, #434); B2 drift-aware Kelly de-levering rolled to NFL/NHL/MLB/equities (#498, #506, #537); D4 real-dVol vega P&L attribution over IPC (#480, #505, #535)
- Sports flywheel Phase 1: weekly auto-retrain timers for MLB + NHL (#425); v8c canary fixed to never promote on negative-IC windows (#538) and its phantom-fill soak replaced with offline walk-forward Rank IC (#534); v8c demoted (#533); ModelEntry.tags root-cause fix unblocking the dl_expert gate count (#536)
- Learning substrate: Hermes-inspired procedural playbook memory + operator model (#445), GEPA-style reflective prompt optimizer + evolve→gate→draft-PR harness (#460), R ingest row-count telemetry closing the NULL→exit-0 gap (#487, #491), research_queue crash-claim reclaim (#495)
- Ops: APNs push notifications for sibyl-ios (#446, #449), killswitch-investigator repairs — 5-of-7 reason names silently dropped (#417), observability + backfill (#404), OpenClaw tap-to-act (#421); flywheel heartbeat watchdog + empty-book reconciler downgrade (#430, #431); gmk tmpfs persistence + unattended-upgrades blacklist + 6 failed units repaired (#406, #410, #416); VIX-driven book-share bias (#448)

**decisions:**
- ADR-012 accepted 2026-05-25 (filed as ADR-006): deep-hedger NN unfrozen cross-domain but NO production weights ship until the fail-closed gate passes — analytical baselines everywhere until then
- ADR-007 (2026-05-29) OCaml quant kernel transport ACCEPTED; ADR-008 (2026-05-29) R-as-statistical-service ACCEPTED; ADR-009 (2026-05-30) cross-language differential testing ACCEPTED; ADR-010 (2026-05-30) crypto pricing migration PROPOSED (Blocker 1 cleared 05-31); ADR-013 (2026-05-30) canonical paper ledger PROPOSED
- equities v8c demoted from shadow (#533) after its canary was shown to promote on negative-IC windows
- Main checkout made permanently git-read-only via the single PreToolUse guard layer (#493) — worktree-per-session becomes the enforced norm, not guidance

**incidents:**
- #493's reworded guard messages redded main undetected because integration ran PR-only — a live demo of the COR-9 gap, fixed by nightly reusable-workflow integration (#486); lesson: a gate that only runs on PRs cannot protect main
- SIBYL_SESSION_GUARD_DISABLE found exported process-wide, silently masking every session guard for a whole session; lesson: escape vars must be per-command and loudly warned
- MCP server leaked /etc/sibyl/env into os.environ (#422) — root cause of C11 integration-test contamination; lesson: config loaders must not mutate global env
- Differential testing caught a 5x SABR pricing bug that unit tests had passed over (#512); lesson: cross-language parity vectors find what single-language tests structurally cannot
- gitleaks CI gate discovered to be a continue-on-error no-op (#458); lesson: verify a security gate can actually fail

**state:** Paper-only multi-domain fleet on gmk soaking toward the ~06-15 GA cut; a warm OCaml UDS kernel + warm R worker service layer now live; deep hedger unfrozen behind a fail-closed gate with analytical fallback everywhere; model registry still JSON (PG cutover pending).

## 2026-05-18 → 2026-05-24

**areas:** infra, ops, ci, models, monitoring, security, docs

**shipped:**
- v1.0 GA hardening wave: ops runbooks + monitoring + CI hardening + backup drill (#188), migration-safety lint catching string-SQL DROPs (#210), CI Phase-B workflow patch — deselect trim, serial split, migration lint (#199), zero-ignore integration deselects (#230), PR-gated candidate backtest harness + freeze script (#229)
- Cohort shadow substrate fanned out across sports: NFL daemon + Kalshi auth/scanner fixes (#189, #192, #211), shared TabularCohortShadowRunner extracted (#234), MLB + NHL cohort daemons + units (#235, #236), OOM caps and samples-cache flags for cohort training (#253, #348)
- Festina source producers shipped end-to-end: accumulation A/D (#267), analyst revision-momentum (#268), fundamentals value/quality (#269), options-chain wired to festina_universe (#258), FMP throttling fixed to actually fit Starter 300/min (#277, #279, #296, #304, #332)
- Continuous-futures parquet pipeline + series_source flip (#270), TSMOM cycle-driven strategies wired into the LiveTrader poll loop (#327), futures paper book on the dashboard rollup (#379) with position-limit fixes (#378)
- Multi-week substrate cuts scoped and started: E3/FU1/FU2/O4 scoping (#355), PR-1 cuts (#380), ROOT_TO_YF 26→35 (#383), OCaml ES vol-surface fit + Bates writer (#384, #387), Bates jump-diffusion stress_headroom writer (#357), realized-variance VRP path (#336, #341)
- Kill-switch auto-investigation flywheel: PG NOTIFY → context → headless claude → draft PR (#374); settlers wired for MLB/NFL/weather/equities/futures closing the flywheel settlement gap (#375); OpenClaw learning loop closed end-to-end (#377); lessons consult-on-incident for kill switch + flash-crash (#329, #333)
- F11 autopilot dispatch: registry-lift for sports/weather/economics (#325), NFL dispatch + partial-domain stubs (#340), per-domain backtester dispatch (#321)
- Paper-trading comprehensive audit (PR #334 arc): equities 30/60/90/120/250d horizon books + 10 systemd units, unified paper-trading dashboard page, Festina realized-P&L tracker (migration 022 + mature CLI/timer), OCaml kalshi-DX/ibkr-DX paper subcommands, sibyl paper status CLI
- Dashboard/portal: /prs PR-fleet + /cicd Tier-1 audit pages (#273, #231, #233), Batch 1-3 fixes painting the dashboard green + futures page + rolling Rank IC scorecard + v17 cohort transparency (#386, #388, #389, #391, #393, #394, #400)
- Security/audit remediation: ${err} innerHTML escaping across 27 sinks + XSS linter (#302, #356, #299), reconciliation spam suppression + trace_id propagation (#300), auto_fix for missing-position discrepancies (#313), webhook dedup with TTL + CRITICAL bypass (#294), γ-2 severity routing via chat_actions (#307)
- systemd unit-scope canonicalization: Timezone= fixes across 32 timers (#303, #305, #306), 8 stale system-scope units removed (#317), festina-execute timer moved to user scope (#328), sync_system_units.sh + triage doc (#228)
- Session-guard layered defense against parallel-session collisions (#350) + 4x concurrent stress test (#365); web-orchestrated 9-PR consolidation: v8c rot diagnostic (#364), memory-pressure probe + MemoryMax drop-ins (#366), settlement→lessons writeback (#367), MU-pattern horizon alignment + LeadTimeSignal + Festina long-horizon override (#368, #369, #370), cross-domain Bayesian priors (#371)
- Production bullet-proofing phases 1-4: resilience, backups, SSH safety (#373); Tier-2 infra phases α/β/δ — env-perms invariant timer, post-boot sanity, /health/freshness, disk-hygiene sweeper (#276, #278, #297); persistent journals on gmk (#225)
- Massive dependabot floor sweep (~35 dep PRs, e.g. #193-#209, #239-#247, #265-#298) reconciling years of stale >= floors

**decisions:**
- systemd user-scope declared canonical for paper services (2026-05-21 operator decision; #312/#317/#324/#328 executed the move)
- Multi-week substrate cuts formally scoped: E3 multi-horizon equities / FU1 continuous futures / FU2 ES vol overlay / O4 Bates (#355) — the roadmap for the following two weeks
- Overlays ship off-by-default policy (2026-05-24 consolidation): MU long-horizon override behind alignment_weight=0.0 (#370), all 3 cross-domain prior bridges disabled with 4-week per-bridge soak policy (#371)
- ADR-006 v1.0 GA readiness criteria (dated 2026-05-16) governing the window: soak clock running from v0.4.0

**incidents:**
- opam churn broke CI twice in one day — 5.4.1 then 5.4.0 yanked upstream, pin bounced 5.4→5.5→5.2.1 (#250, #260, #261); lesson: a pinned toolchain version can be yanked out from under you, keep the unblock path rehearsed
- 3 v17 cohort registry entries (itransformer/kan/wavenet) lost to a parallel-train race on the JSON registry (restored 92903eba); lesson: concurrent trainers racing one JSON file lose writes — a real driver for the later PG registry cutover
- gh-runner TMPDIR sat on the 2.7GB /tmp partition and starved builds — routed to /home 576GB (#249); lesson: check df on the actual partition CI writes to
- First live borg restore drill surfaced 4 script bugs + a wrong unit scope (#237); lesson: an untested backup drill is not a backup

**state:** v0.4.0 soaking toward the v1.0 GA cut under ADR-006 criteria; all-paper multi-domain fleet on gmk gained 5 equities horizon books, Festina source producers, sports cohort shadow daemons, and the kill-switch auto-investigation flywheel — nothing live-routed.

## 2026-05-11 → 2026-05-17

**areas:** infra, ops, ci, security, monitoring, models, docs

**shipped:**
- Box-level resilience tiers on gmk: smartd + hardware watchdog + systemd-oomd (#53), unbound local DNS (#55, #56), nightly borg backups to TrueNAS (#58) hardened through a 5-fix chain (#62–#66), node_exporter + UFW docker-bridge rules (#59–#61), claude --print wrapper with Ollama fallback + circuit breaker (#51, #52)
- 2026-05-13 outage response: postmortem + integration-test backbone (#69), tier-1 silent-failure fixes (#70), KillSwitch trips + settlement trace_id wired into the event substrate (#71), event_bus/audit_trail/domain threaded into KillSwitch via RiskManager (#73), AuditTrail on LiveTrader + nightly rotation (#78)
- Worktree-based parallel Claude sessions with branch-claim guard — the fix for cross-session commit bleed (#91); worktree signing bypass + pre-push gate + SECURITY.md (#178)
- Freshness/observability cascade: .last_check sidecar decoupling ingest-verification from data freshness (#82, #84), five-state freshness classification (#100), Failed Units panel (#97), festina_run_overdue banner (#85), per-section handler-error widget (#118), IBKR probe auto-restart on RED (#106) + ibgateway Restart=always (#90) + pre-restart timer dodging the IB daily-exit storm (#136)
- Repo security tightening: gitleaks pre-commit + CI gate (#111), GitHub Actions pinned to SHAs (#109), 5 HIGH dependabot advisories closed + vulnerable floors bumped (#108, #104), StatCard XSS escape (#141)
- v0.4.0 release + release machinery (scripts/release.sh, versioning hygiene) (#134, #138, #132, #135); dispatch_tasks autonomous-dev work queue, Pattern C, migration 019 (#130)
- Audit framework Phase B: 8 new checks (#148), registry JSON↔PG consistency (#115), festina source-freshness + tournament liveness (#129), audit-pipeline CI gate (#156), timer_drift monthly/yearly cadence (#175), r_packages dep check (#177); complete ground-truth pipeline audit (#99)
- CI hardening sprint: per-runner venv/mypy/pytest/OPAMROOT cache scoping (#74, #87, #120, #124, #125), integration tests in CI (#149), nightly + operational hygiene (#152), workflow housekeeping (#139), 8-runner gmk pool persisted to deploy/ (#77), 2 CI flakes killed (#79)
- Futures Phase 1 wired: paper service (#153), FuturesDomainPlugin + boot-kick timer (#157), D.5 strategies + ib_async live integration + backtester wiring (#45→ transplanted #3348e647 in #45... cited as #45 wk2 overlap) — futures VALID_DOMAINS fix closing the restart storm landed 05-18 (#182, next week)
- Crypto v17 cohort built Phases 1–4: train_and_register driver (#163), SingleExpertPredictor (#164), CohortShadowRunner + shadow daemon + systemd unit (#166, #169, #169→#170), FeatureHistoryBuffer extraction (#168), end-to-end integration test (#173), deploy runbook (#174)
- OCaml↔Festina IPC substrate: vol_term writer (#160), festina-write CLI + vrp/stress_headroom writers (#162), IV inversion from bid/ask closing empty-scores (#171), free-Alpaca spot_prices.json feed + systemd unit + read tests (#167, #179)
- Flywheel/registry plumbing: PG dedup + per-challenger inference cohort seed (#158), per-trainer feature_schema wiring (#165), feature_schema.json substrate (#150), paper-soak dashboard panel + 3 anti-drift linters (#159), self-healing CLAUDE.md stats (#133), Mac onboarding bundle (#122)

**decisions:**
- v0.4.0 cut: 'multi-domain autonomous trading platform' release (#134/#138) with release.sh machinery
- ADR-006 accepted (2026-05-16): v1.0 GA readiness criteria defined (#137)
- v8 alpha levers registered as experimental stub after gate REJECTION — defaults stay False (#110) (the underlying metrics later invalidated by ADR-028; the conservative default survived)
- One-git-worktree-per-session rule adopted after the 2026-05-14 cross-session commit-bleed postmortem, enforced by branch-claim guard (#91)
- Autonomous-dev dispatch queue (dispatch_tasks, SKIP LOCKED, migration 019) becomes the substrate for unattended work (#130)

**incidents:**
- 2026-05-13 multi-domain outage: several domains silently failing at once; postmortem #69 + tier-1 fixes #70. Lesson: silent failures need an integration-test backbone and trace_id-level traceability, not more dashboards
- 2026-05-14 cross-session commit bleed: concurrent Claude sessions sharing one checkout mixed commits across branches. Lesson: sessions get isolated worktrees, enforced by hook, never by convention (#91)
- CI multi-runner cache cross-pollution: shared venv/mypy/opam caches between the 8 self-hosted runners caused spurious reds until every cache key was scoped per-runner (#74, #124, #125). Lesson: cache keys must include runner identity
- Borg backup unit needed 5 successive fixes (ssh URL, env sourcing, PGPASSWORD mapping, root perms, known_hosts) before the first clean nightly run (#62–#66). Lesson: a backup that has never restored/run clean is not a backup

**state:** v0.4.0 shipped: 7 domains paper-trading with futures paper service live (ADR-003 Phase 1), crypto v17 cohort shadow daemon deployed, gmk hardened with backups/watchdogs/node_exporter and an 8-runner CI pool, GA criteria on the wall via ADR-006 — still zero live routing.

## 2026-05-04 → 2026-05-10

**areas:** models, exchanges, ops, research, infra, monitoring

**shipped:**
- Unified positions ledger built in one day: migration + Python API, Alpaca/Kalshi/paper reconcilers with 10-min cron, drift policy + DriftEvaluator, /api/portal/positions/ledger (ac4fc64b–2894561d); trades table with per-trade attribution + regime tagger (5549fe67–76b72ce7); lessons Phase 3 — LessonConditioner, sticky A/B partitioner, conditioned-vs-unconditioned PnL eval, auto-deprecate cron (982d7f46–5ba400f5)
- Flywheel un-starved after 9 days dead: NHL settler wired to PgEventBus, economics settlers for KXCPI/KXPAYROLLS + KXFEDDECISION 5-way Fed partition, SettlementEvent.domain fallback via DomainRegistry (44/81 events had been dropped), daily UTC kill-switch reset (c3980a03, 4d3c2cfd, c3124752, 84786f9f, 3817e6cd)
- Ingest hardening: FRED MACRO_SERIES was missing 11 release indicators — data stuck at 2026-01-01 while mtimes looked fresh (dc8f91d7); MLB ingest timer (2438 games backfilled) (feab8a4f); ETF OHLCV ingest from scratch (297f625f); FMP /stable migration + tier-lock short-circuits (9023bf1b, 07ad5fe4)
- IBKR live substrate: headless IB Gateway 10.45 + IBC under Xvfb with systemd autostart (50b0ffc7), IbkrConnectivityMonitor 3-stage probe + state machine + dashboard widget (4e9def37) — paper account connected, ADR-003 Phase 1
- 8-stream PR campaign: IbkrReconciler G1-G7 with OPT multiplier=100 (#19), Alpaca asset_class + IPC schema v1→v2 Python/OCaml mirror (#20), KXRATECUTCOUNT settler (#17), festina composite-stats timer + 30d partial-IC backfill (#21), CI unblocks (#15, #16), festina import repair + Position.asset_class (#18)
- v7 IC revalidation pipeline: model_revalidations table + `sibyl equities revalidate` 3-tier PASS/WARN/HALT gate — M5 closed, verdict PASS IC=0.1391 (#23) (pre-ADR-028 basis, since retired)
- NFL correlated-bet gap closed at scanner level + string-level defense-in-depth pass (#22)
- Crypto trader unblocked: NaN features 138→0 (root cause: default lookback_bars=100 after the 1h migration — ret_90d needs 2160 bars), model_id threaded prediction→outcome for per-challenger tournament scoring, canonical baselines seeded for 5 starved tournaments (#25, c345b632)
- Equities DL stack Stage 3 merged: 5 DL expert trainers + shared scaffold, EquitiesDLStacker, train_all orchestrator + weekly retrain unit, v8h candidate, feature_sequence plumbing (#43 merge of 5 branches)
- Ops routines: settlement-stream-health detector (#42), daily P&L truth + zombie-trader sweep (#41), orphan-settlement domain backfill (#28, #31, #33), MLB/weather scanner fixes (#30, #27)

**decisions:**
- ADR-004 accepted (2026-05-09): lifts the equities-only production restriction — all 7 domains run per-domain paper loops with a per-domain promotion gate
- ADR-005 accepted (2026-05-10): autonomous multi-domain learning loop (settlement→anomaly→ticket→tournament→auto-promote-to-shadow) on cron; live capital allocation requires explicit /promote_from_shadow — supersedes ADR-002's operating scope
- M5 (v7 IC reproducibility) closed with verdict PASS IC=0.1391/IR=1.0559 via #23 — ADR-002 stayed in force (metric basis later invalidated by ADR-028)
- equities_v9_20260510_fmpfix registered as candidate, ratio 1.487 vs v7 (d9a763b1); FMP fundamentals pinned to period=annual (quarterly is Premium-gated) (8ab57970)

**incidents:**
- Flywheel found dead for 9 days via a starvation chain: kill switches latched since 05-01 → no fills → no settlements → no events → no tickets → no lessons. Lesson: silent starvation propagates through every downstream stage — verify the loop moves, not that its parts exist
- Zombie crypto trader from a stale /opt/sibyl venv ran 5+ days in parallel with the systemd trader, both writing paper_crypto_state.json — manual state edits silently reverted. Lesson: when state reverts mysteriously, pgrep -af for parallel processes before blaming the loader
- Economics 275-zombie-position bleed root-caused to stale FRED data + 4 missing settlers (#10). Lesson: fresh file mtimes are not fresh data

**state:** All 7 domains paper-trading under the ADR-004 fan-out with the ADR-005 autonomous learning loop live on cron; IBKR paper gateway connected and monitored; equities v7 production with v9/v8h candidates accumulating; zero live routing.

## 2026-04-27 → 2026-05-03

**areas:** monitoring, models, infra, ci, research, ops

**shipped:**
- Dashboard rebuild Phase 1: HaltContext + /api/portal/halts/active, first-class Festina page, strategies replacement, operator worklist — turned a raw status board into a decision tool with WHY/what-to-do per halt (59124b93, 4b78cada, 7de13ac4)
- Continuous-learning flywheel stages 1-3 merged: trader-side anomaly publish loop, alpha-decay watcher, HYPOTHESIS→TOURNAMENT_RUN materializer, generic Tournament + 5 per-domain tournaments with timers (d92980fd)
- Pipeline-audit framework: Phase A1/A2 MVA + Gold checks with weekly cron, Phase B dashboard-pane audit (manifest + latency/min_count/schema-drift checks) (dc0e92e8, c056fb35, d28d39b7)
- Feature-surface expansion: NHL EDGE fetcher + 40-feature extractor wired end-to-end (938f5e20–c54c9041), equities BLS/AIS/USPTO altdata wedges with PIT lookup (5af02372–f315c619, 86a41e57), crypto MEV/DEX consumer closing the last altdata Potemkin (19af6e37, 59c2f75c)
- Grafana metrics audit: 28 metrics ground-truthed against live /metrics, 6 dead panels ripped, 3 silently-empty metrics wired to real producers — 21 families all flowing after (6a5b628b, 567189b8, 97f66928)
- 6-phase flywheel stabilization: ANTHROPIC_API_KEY env-strip + Ollama fallback keystone (verified: synthesizer enqueued 5 HYPOTHESIS tickets) (e248f852), streaming-residual online learner with warmup + abs-delta kill (ce0307ae, ac1fa273, 4e1bf0cb), fresh crypto-daily ingest timer (d9bc4645)
- CI/devops hardening Phase L: per-runner caches, pytest sharding, testmon, red-main Telegram alert, Grafana/Loki installer, dashboard security fixes (CSP nonce, CSRF double-submit, /ws/live auth + backfill) (7aa1c64b, a0eccf5d, 532bf293, 4d8384d4, 4ab8c00a, eaed05df)
- Event-dispatch substrate: shared dedup+detach primitive powering CI-fail patch-proposal, festina post-run review, and killswitch Claude dispatchers (ddf73a6e, d0dae3e9, 16f3dd40)
- OpenClaw cron alerts replaced with 8 systemd user timers self-notifying Telegram — zero LLM in the alert path (8021e572, 54192995)

**decisions:**
- ADR-003 accepted (2026-05-02): centrally-cleared ES/MES futures overlay as a parallel production layer above the equity book
- Multi-metric v9 auto-promote gate codified with forensic memo (fa253b5b); auto-retrains produced candidates equities_v9_20260428 and equities_v9_20260430 (the 04-30 cron promoted on IC ratio 1.085 vs v7 — later flagged experimental, and the whole basis retired by ADR-028)
- Alert substrate decision: no LLM on the real-time alert path — systemd timers + bash Telegram notify replace OpenClaw cron after Anthropic billing rejection

**incidents:**
- 2026-04-30: root / hit 100% — ollama container wrote 40.8G into its writable layer (no volume mount); PG PANIC'd and loop-crashed until ollama was removed and Docker data-root migrated to /home/docker. Lesson: containers without volume mounts silently eat the root partition
- PgEventBus no-arg constructor passed password="" and silently fell back to in-memory — every Festina run's events went nowhere (9be338d6). Lesson: a silent fallback is a dead event bus you can't see
- Telegram UNREACHABLE alert storm (9+/day) traced to 90s systemd stop timeout on dashboard restarts; fixed with KillSignal=SIGINT + TimeoutStopSec=15 + warmup check (4652fc09)

**state:** Single gmk box, all-paper: equities v7 production under Festina with v9 auto-retrain candidates, dashboard rebuilt as a decision surface, the anomaly→ticket→tournament flywheel wired and verified end-to-end for the first time.

## 2026-04-20 → 2026-04-26

**areas:** infra, ops, ci, models, research, monitoring, security

**shipped:**
- Audit rounds 9-11 after 4-day gmk soak: halt.json auto-clear ExecStartPre, Festina After= dependency chain, --skip-gate audit logging, Alpaca fill reconciler on a 10-min timer (first run reconciled 9 stale orders), NHL standings retention (23f4621f, ab9346f2, 507c2a8f, ccd44d28, f9536c60)
- ADR-002 hardening phases A-J in one arc: Festina multi-source honesty (fail if single-source), dx-paper→Festina conviction overlay, OCaml strategy allowlist at entry point, fail-closed hardening, security + perf + silent-cron-failure fixes (487e8ed3, 7f31a48e, 0a30fe4b, c7871a7d, 2aa7c293, eaf1ddc0)
- claude_cli migration: all automated LLM calls routed through the Claude Code CLI subscription instead of per-call API billing (50cb45b1, c32063bf)
- Overnight agent waves rounds 2-4: walk-forward retraining autopilot with shadow promotion + canary, paper A/B tournament runner, LLM feature autopilot with safe formula DSL, borg backup/DR, LOB tick firehose (Bybit/Kraken/Alpaca), Prefect flows, Prometheus+Grafana bundle, SEC EDGAR scout, MLflow hook, JupyterHub, Ollama backend, service watchdog + daily operator brief (b656db93→ b656db95? cite b656db95, 33b6a75e, 77650679, bf53afea, 2c580800, b8d97f0e, cf5caaa0, 91655e45, fa3cb0a3, a925169b, fbac02c0)
- CI migrated to self-hosted gmk-nucbox runner (b8162942, 49b97e35)
- Bloomberg-density ops portal shipped (phases A-F): 9 pages + WebSocket, 4 Grafana dashboards, Slack Socket-Mode bot with severity routing, /sibyl ask Ollama NLQ, Grafana reverse proxy + Cloudflare Access, RBAC/CSP security pass, UX waves A-C (74875804, c023e881, b9785906, c78836b3, c5a282db, c93484a4, 6e43e030)
- Idle-compute research loop closed end-to-end: research_queue PG substrate (migration 008), audit/hypothesis routines, EquityTournament with DSR + real walk-forward IC, producer + Telegram digest — smoke-verified on gmk (5 arxiv tickets in 2s, IC=0.065 first round) (ed7b45ab, 63f1931a, c45faca4, a782f40c, c4b03b6d)
- OpenClaw chat-ops end-to-end: chat_actions substrate (migrations 009/010), /halt via Telegram, Festina gate --via-chat, PROMOTE flow, TradeApprovalGate, voice/photo intake, portal chatops pane with PG NOTIFY real-time fan-out, sibyl-mcp server (29 tools) (a61c54a4, 632c30a7, 8616788f, bb8ee450, 979eb34c, f4529965, e44b1210, b6101525)
- Self-improving flywheel + lessons loop: AnomalyToTicketSubscriber (settlement loss/drift/flash-crash → tickets), tournament auto-promote on strict gates, cross-side Mac↔gmk LessonsStore (migration 011) with weekly synthesizer auto-enqueuing HYPOTHESIS tickets (adef3556, e6efd20d, 268b06ca, a158e3be)
- deploy.conf single-source-of-truth: prod extra bundles all 16 runtime extras + drift detector, ending the recurring missing-dependency crash class (f1f52fa4, 6539c67b, 1c0a0c3f, 72f2e4b4)
- mypy fully green across 818 files — all 49 residual errors cleared (2e552f49)

**decisions:**
- equities_v8c promoted to shadow_production for a 4-week soak vs v7 (rounds 9-11, f9536c60 arc)
- Tournament auto-promote gates locked: DSR ≥ 0.6, win streak ≥ 4, ΔIC > 0.02 → shadow_production only, with audit trail + 24h rollback (e6efd20d)
- Chat-ops approval thresholds locked: cumulative $1k/session trade gate (fail-closed), 2h Festina / 5-min trade / 60s halt timeouts; browser and Telegram as symmetric approval channels (979eb34c, e44b1210)
- Claude CLI subscription made the default LLM backend for automated calls — zero per-invocation API cost (50cb45b1)
- CI moved to the self-hosted gmk runner; Docker-dependent Test job dropped there (b8162942, eaef3851)
- OCaml DX paper strategy switched covered_call → CSP (holdings max 43 shares, covered calls need 100) (47d20a25, c3f06276)

**incidents:**
- Alpaca paper book at $98,343 (−$1,657), the loss entirely from 3 short-put CSPs hit by IV expansion — short-vol positions dominate paper PnL variance (Apr 23 session log)
- NHL ingest crashed on missing psycopg2 — third deploy-extras drift incident in 2 weeks; durable fix: deploy.conf single source of truth + drift detector (6539c67b)
- gmk .env was world-readable 644 with exchange API keys; fixed to 600 in the box audit — host hygiene had lagged code hygiene (Apr 25 session log)
- Round-4 agent rollout broke 3 services (borg TTY prompt among them) — unattended systemd units need non-interactive defaults (0b910c0f, 53cee494)

**state:** Autonomous loop era begins: v7 production + v8c in shadow_production soak, walk-forward autopilot + anomaly→ticket→tournament→auto-promote flywheel and Mac↔gmk lessons loop live on cron, OpenClaw Telegram chat-ops + Bloomberg-density portal operational on gmk, CI on the self-hosted runner, 150 deploy units and ~17.7K unit tests green.

## 2026-04-13 → 2026-04-19

**areas:** models, math/stats, infra, ops, risk, monitoring, exchanges, docs

**shipped:**
- v8 controlled ablation program: 6 experiments one lever at a time — residualization only wins (v8c IC 0.112 / IR 1.106 / mono 0.90); rank-norm and quality-gate levers hurt; v8c deployed to soak (0767e099, 7acf1d49, 877e07b8, 3065b33f)
- Equities paper-trading pipeline rewritten (triple-reviewed, 14 bug fixes, 63 new integration tests) with LightGBM/LambdaRank support and monthly rebalance; KalshiPriceFeed added for non-crypto paper traders (824a7c08, b670e826, fc26c55c, 4d79e888)
- Hedge-fund-tier OCaml options stack: live SVI calibration, second-order Greeks, gamma scalping, Dupire/Merton, earnings/calendar/butterfly/dispersion strategies, SPAN margin, 7-strategy composite, options-chain IPC service (f2a20845, d13a0a41, f979636e, 91855616, 64c0702d, 27741450, 71f0e862)
- Portfolio Greeks coordinator wired into all 3 trading loops with active book-limit gate; canonical Black-Scholes shared test vectors + 9 OCaml property invariants; OrderLedger/FillTracker safety tests (cffcb357, bb6af081, 5b575e9a, d46165c9, bf32c887)
- ADR-002 Festina loop closed end-to-end in 5 reviewed commits: autofit backfill, composite-IC backtest, SLSQP ConvictionAllocator, pure-planner paper executor, source-stats persistence + weekly timer (~3500 LOC, ~135 tests) (8145e2fa, af25fc4f, 0fa844b4, 8a83e909, 0d99fa89)
- Festina production hardening P1-P8: idempotency-key override hash, sibyl db sub-app, E2E smoke harness, pre-execution risk gate, market-close observed_at anchor, --paper actually routes to a paper broker, --additive mode (6137d01f→ffbdb7ca, 2472ce1b full cents migration)
- Kalshi correlated-bet trap documented + dedup utility with 18 tests after the real Blues/Utah double-loss (fd8d8f4b)
- Dashboard rewrite (HTMX+Tailwind+Chart.js, SSE, 30 data sources, TradingView equity curve) + Cloudflare Rocket Loader fix (2bdfa9e9, b78984b0, 21e4c473)
- Audit rounds 1-8: two-flag LIVE gate, RiskManager into CopyTradeExecutor, OrderLedger fcntl lock, UW 8-way concurrency (75→10-12 min), 6-lane parallel ingest, NHL futures model + standings bracket wired end-to-end (531d4b35, 99b243e3, f171b9d4, 1c27ba24, 44c4d569)

**decisions:**
- ADR-001 (2026-04-16): Exception discipline — bare excepts banned via ruff BLE001 with grandfathering (fee2eb14)
- ADR-002 (2026-04-18): Festina operating discipline adopted as the equities production operating mode — weekly cadence, conviction composite, shadow portfolio, HOLD/WATCH/TRIM/EXIT gate (edc4dd4a research-registry entry)
- v8c (residualized target) validated as the production candidate off controlled ablations; other v8 levers rejected on evidence (7acf1d49)
- Pure-planner / impure-CLI split ratified as the house design pattern after code review caught bugs in every Festina commit
- VRP harvest paper trading deployed as a systemd service (Phase 2A) (c1a7089c)

**incidents:**
- 2026-04-16 real Kalshi loss: recommended both NO Blues and YES Utah — same bet doubled, $18 lost on one game; durable lesson: dedupe binary markets by event_ticker before recommending (fd8d8f4b)
- vrp_harvest bankroll typo 10_000_00 = 1,000,100¢ — money constants need pinned-value tests (bce8b249)
- dx-paper placed 0 orders for days; sequential walk-back cleared 3 wrong hypotheses before finding a stale /tmp/sibyl-dx/halt.json inherited across restarts — lesson: check kill-switch state before config/data/gates (Apr 19 session log)
- Cloudflare Rocket Loader silently broke all dashboard scripts (data-cfasync=false required) (21e4c473)

**state:** Festina (ADR-002) closed end-to-end on paper with v7 scoring + weekly systemd cadence, v8c soaking, VRP-harvest and OCaml options paper services running on gmk, NHL futures live, dx-paper stalled on a stale halt sentinel awaiting operator clear.

## 2026-04-06 → 2026-04-12

**areas:** models, risk, exchanges, security, research, math/stats

**shipped:**
- Repo-wide dual-model audit executed to completion: ~410 bugs fixed across every domain — CRITICAL waves (data leakage, buy-everything equities mapping, inverted VaR exceedance rate, dormant trading paths), then all HIGH/MEDIUM/LOW batches (b33fe704 through 88ca7bb7, 75693000, 67343b18)
- Equities rebuilt honestly on the fixed pipeline: v2 (AUC 0.516, first honest model) → v3 cross-sectional → v4a/v4e first positive Rank IC +0.025 LambdaRank (708f91d2, 665dd75e, b8ecc070, fd11392b)
- Public.com added as 6th exchange (SDK-wrapped) + its MCP server with 16 tools (88bbf3ca…, 8481943a, 85daa425)
- Unusual Whales + FMP data fully wired: 5 UW source modules, insider/GEX/vol/shorts, DCF/dividends/owner-earnings — 11 new sources, 100+ new features feeding equities v5 (5fe6c8d9, 16fa7c1e, b8700726, 528d7682)
- Enterprise readiness sprints: immutable audit trail, walk-forward backtester on production code, fail-closed RBAC + VaR/stress + HTTPS-only webhooks, circuit breakers, drift monitors, heartbeat + kill-switch alerting, operational RUNBOOK (b96d8fe6→ b96d8fe4? cite: b96d8fe4, fd4a374b, 5bd7797f, f89a9ce3, 050b9dbd, 28b06534, 64c7a533)
- Full options trading system: 5 OCaml strategies + Python CLI + IPC order proxy bridging OCaml → Public.com/Alpaca execution (075a0e9d, 968c6b40, 6e204b41, 78e6fd7a)
- Architecture cleanup rounds 1-4: CLI split 7050→1357 lines, crypto expert registry (−950 lines), ABC predict(), QualityGate wired into DirectionalStrategy (595e7476, 11e5ad26, 5f287d42, 04890833)
- Equities v6 then v7 registered as production (IC=0.139 as then measured, 252d LightGBM LambdaRank) + v8 alpha-lever push started: target residualization, rank norm, meta-features, PBO gate (a9b7229c, 261c2531, 0f9e78d3)
- Research registry grown 301→407 items across 22 categories (81444bc9, 47620203)

**decisions:**
- equities_v1 deprecated after the audit; v5b then v6/v7 promoted to production on the fixed pipeline — v7 IC=0.139 became the canonical production number (a9b7229c, 261c2531; that figure was later retired by ADR-028)
- Ruff BLE001 adopted: new bare-except banned repo-wide, existing violations grandfathered (fee2eb14 landed 04-16 but policy set in this audit arc)
- Public.com chosen as the retail equities/options execution venue (6th exchange)

**incidents:**
- VaR formula found inverted (N_total/N_exceed) — risk numbers before 04-09 were wrong; lesson: audit the formulas, not just the plumbing (75693000)
- Equities model had a buy-everything mapping — 'signal' was structurally long-biased; the first honest model (v2, AUC 0.516) confirmed prior results were fiction (67343b18, 708f91d2)

**state:** Post-audit system: ~410 bugs closed, equities v7 (IC 0.139 as then measured) production, Public.com live as 6th exchange, options stack (5 OCaml strategies + IPC proxy) built, RBAC/audit-trail/runbook enterprise layer in place, ~15.7K tests green.

## 2026-03-30 → 2026-04-05

**areas:** models, math/stats, research, risk, ops

**shipped:**
- Equities value-investing v1 built end-to-end: horizon/ranker CLI, Piotroski F-score, value preset, portfolio builder, VTI-benchmark backtest wired into CLI (c4363fa6, 49882e1f, 640b9d86 — Rank IC 0.038, L/S +4.2%)
- SOTA value research digest executed as a 20-item plan: intangible-adjusted BM, QMJ, SUE, ROIC-WACC, EDGAR filings ingest, FRED macro expansion, tax-loss harvesting, freshness monitor (a11dec96, aa166f29, a8f28424, 78296c5a, 57e71b10) — model reached Rank IC 0.061 / IR 0.96 / +8.1% excess vs VTI (9ed0d172)
- First real-money-shaped actuation: equities v1 retrained on 5.7yr data and Alpaca paper trading went live — 20 signals approved, 18 market orders at $500 each (76fba5ad, 3d416a85, 241b1046)
- Crypto domain hardening off expert-panel audit: temporal-leakage fixes in the training pipeline, v16 retrain, Kalshi microstructure features, quality gate added, stacker disabled (0282ccc1, c90a5cb2, 2b202050)
- Foundational safety batch fixes: fail-open should_trade bug, Kelly cap, probability bounds, scale-factor caps, bypass logging (c4dd940d, 7183fb5e, f5327ecf, ca9460d8)
- Wired 7 previously-disconnected crypto alpha components (options-implied, dynamic costs, regime selector, feature health, PIN filter, vol surface, MM adverse selection) (10735e56)

**decisions:**
- Crypto v16b to run in shadow mode for validation before any promotion (shadow_crypto_v16b.toml, 75739444)
- Equities audit verdict: 73 bugs (20 CRITICAL) — recommendation logged to halt equities paper trading until fixed (1cce744a)

**incidents:**
- Shared-infra audit found 48 findings (18 critical) including fail-open trading gates; lesson: audit for fail-open defaults before scaling actuation (ce9cae8c, c4dd940d)
- Critical temporal leakage discovered in the crypto training pipeline (audit C-9→C-18) — training metrics before the fix were untrustworthy (2b202050)

**state:** Equities value v1 newly in production with live Alpaca paper orders (18 positions), crypto v16b entering shadow validation, but a fresh 73-bug equities audit recommends halting paper trading pending fixes.

## 2026-03-23 → 2026-03-29

**areas:** infra, models, ops, ci

**shipped:**
- PostgreSQL backend for model/research registries, paper state, and the event bus — first step off JSON files toward PG as system of record (e775819b)
- macOS/Apple Silicon support: MPS device, cross-platform torch, portable scripts; plus 75 test failures fixed (MPS, LightGBM threading, isolation) and 7 more (sockets, fp precision) (51f075cd, 72df6cc7, f4351acf)
- Unified Docker data layer with cross-platform mac↔NucBox sync (35e0b06e)
- Production-model roster filled out: weather_v2 promoted (8e2998ed), MLB v1 + NHL v1 trained + promoted with MCP market-data servers registered (35ece466), equities v1 baseline promoted (b09b3488)
- Economics 0-win streak root-caused to an auto-discover bug and fixed (e2845628)
- Equities fundamentals rewired FMP→Finnhub after Starter-tier endpoint gating; gated endpoints removed (ed859b1a, ee46ced2)
- 10-item alpha tuning pass: regime tactics enabled, shrinkage reduced, monitoring added (bf296aab); allocation pipeline TOML/HRP-symmetry fixes (0941e9e7); 7 code-review fixes incl. kill-switch PnL and KALSHI_DEMO handling (7dea5f47)

**decisions:**
- Move registries/state/eventing onto PostgreSQL — the SoT decision that later ADR-011 completes
- Promote a production model per domain even where weak (equities v1 baseline) so every domain has a versioned production anchor
- Honest negative result recorded: Finnhub fundamentals retrain at 50.9% acc / 0.503 AUC — fundamentals alone don't help a 21-day horizon (c5602c35)

**incidents:**
- Economics domain had been winning ZERO — root cause an auto-discover bug, not the model (e2845628); fourth instance of the silent-zero class this window
- FMP Starter tier silently gated premium endpoints, starving equities fundamentals — vendor-tier limits are a data-pipeline failure mode (ed859b1a)

**state:** Quiet consolidation week closing the window: PG-backed registries, cross-platform mac+NucBox dev, all 7 domains paper trading on NucBox with a production model registered per domain (crypto v11/v14 line, economics v3, weather v2, MLB v1, NHL v1, equities v1, NFL v4).

## 2026-03-16 → 2026-03-22

**areas:** ops, exchanges, infra, ci, monitoring, models, research

**shipped:**
- CI dug out of post-blitz debt: 35 test failures + 632 ruff errors + mypy/torch-skip fixes back to green (d63f6999, eca08ecc, 2345b190)
- Polymarket copy trader shipped in 3 phases: leader scoring + 6 Kelly overlays (Bayesian beliefs, correlation discount, herding penalty) (d8468715, 7e2ee0d0), execution intelligence + feedback loops (stale-signal gate, IPC position sync, Thompson bandit leader allocation) (c6173b2d), ROI pass (exit management, dynamic slippage, scale-out) (699d20ba); pipeline latency 37s→<0.5s (fa8aeb8e); `sibyl copy run` + systemd deploy (d588d1e1)
- Twitter KOL monitoring: TwStalker scrape → dedup → sentiment → regime-shift IPC signals, 6 features wired into crypto+equities extractors (fe2bb741, d9a8e7bc)
- NucBox K11 autonomous deployment: Docker+TimescaleDB PG16, 17 API credentials, all 7 domain paper traders in tmux, health check 31/31 green (3a94011c, f383a184)
- Crypto paper 0-fills fixed by syncing paper client to the real Kalshi orderbook each cycle; scanning moved off demo API to production; synthetic weather contracts dropped for real ones (d3e926a5, 20be63fd, 70be5909)
- Production readiness audit: 12 critical/high fixes across Python+OCaml (fee ceil rounding, VPIN side mapping, fill dedup, margin rates), plus a verification re-audit catching an uncaught OCaml failwith at the sync/async boundary (a616dbd7, 95fea0b9)
- First NucBox-trained model batch registered as experimental: crypto v15, NHL v2, equities v11, MLB v3 (809de289, f2025166)

**decisions:**
- NucBox becomes the always-on autonomous host; the Mac becomes the dev box
- Re-audit fixed findings instead of trusting the first pass — the verification re-audit found a real gap the first audit's own fix introduced (95fea0b9)
- NucBox-trained models enter as `experimental`, not production — promotion stays a separate act

**incidents:**
- Crypto paper on NucBox filled ZERO orders — paper client prices had drifted from the real Kalshi book (d3e926a5); contract scanning was also silently pointed at the DEMO API (20be63fd) — lesson: verify the venue and the price feed, not just the code
- Near-expiry TTR=-1 triggered instant time_decay exits, churning positions (189dd80c)

**state:** Fully autonomous 7-domain paper fleet on NucBox (tmux, 31/31 health checks green), copy trader live on Polymarket signals, CI green, four fresh experimental models awaiting evaluation.

## 2026-03-09 → 2026-03-15

**areas:** research, models, infra, ops, math/stats, security, risk

**shipped:**
- Supervisor module: autonomous paper-trading oversight — Watcher/Retrainer/Analyst/InterventionTracker with refit triggers and Claude-powered daily diagnosis (39d6f4b4); Architect daemon layered on top as cross-domain supervisory CTO (e728064f)
- Research registry blitz to zero backlog: categories 2-15 + batches 2-11 + waves 1-9 implemented ~100 modules in a week — regime detectors, options/vol items, GKX characteristics, conformal LoBoost, Hawkes rankers, LOB replay engine, RL execution — registry 265→295 implemented, 0 proposed (1d78a6ce, ca92ef26, 72124944)
- ResearchScout shipped: ArXiv/HN/Reddit/Twitter source scanning with IDF-weighted dedup, 35 sources (ab4fe0bb, 55f6caba, 98ca9a64)
- Final-11 DL/LLM wave: TS2Vec, Diffusion, TransformerXL, FinCast, GNN, MultiTask, RAG, ChartVision, OnChainLLM + gRPC model serving (ae72fdbd)
- Whole-codebase adversarial review: ~98 findings fixed across every layer (569dd9d2…42b62bb5), then a second 108-issue / 864-file exhaustive audit + 14-agent cross-module seam audit, fixed in batches (5a11398f, 44f64a07, 97716f75)
- VRP paper trader rewritten — zero-trades bug fixed, full trade lifecycle with VIX-derived pricing; DX-Edge paper 6 zero-equity-change bugs fixed (12bba31f, 1b3b4fd7)
- KXBTCD support + crypto edge scanner for live Kalshi (1596254b); 6 Bayesian R/Stan experts trained + CLI wiring (67154506, f67107ce)
- Worktree safety protocol: 3 hooks preventing work loss from cleanup/compaction (74dd24a2)

**decisions:**
- Drain the research backlog to zero via parallel implementation waves, then immediately subject the whole codebase to multi-agent audit — build fast, then audit hard
- Introduce autonomous oversight (supervisor + architect) as the path to unattended paper trading

**incidents:**
- Git corruption mid-session on Mar 15 destroyed part of a review-fix batch; only 14 files' worth survived and work was redone (6d0a9097) — durable lesson: commit early/often and add worktree guard hooks (74dd24a2 landed the same week)
- VRP and DX-Edge paper traders were both flatlining (zero trades / zero equity change) — second and third instances of the silent-zero failure class

**state:** Research registry fully drained (295 implemented), supervisor+architect daemons overseeing 7-domain paper trading, codebase freshly double-audited, ~15K unit tests, live-Kalshi crypto edge scanning enabled.

## 2026-03-02 → 2026-03-08

**areas:** models, math/stats, research, exchanges, docs

**shipped:**
- Equities alpha campaign v5→v10: cross-sectional model + 4-pillar strategy (da2f98a9), v6 structural framework (peer fetching, multi-horizon labels, residual returns) (dca42af7), then a disciplined 10-step optimization — champion baseline + promotion rubric, liquid universe, feature allowlist, hyperparameter sweep, rolling robustness gate — landing 2yr/90d window IC −0.054→+0.053 (77b9b821, 7efa4028, ff47e77d)
- Crypto alpha overhaul: broken paper pipeline fixed, edge-residual regression target, consensus feature selector, 164→170 features (ee3353a2); crypto v14 trained on it — 84.5% acc, 0.941 AUC, PBO 0.000 (295e5dcb)
- Cross-sport leakage purge: NHL goalie data leakage eliminated + fatigue features (026a96c0); MLB v3 leakage-free rolling features + 4 new sub-extractors (31827d66)
- Strategy pivot to macro/vol: economics parser extended to Fed-decision contracts (KXFEDDECISION/KXFEDCOMBO/CPI) (4cf012b9), ForecastEx weather scanner, VRP harvest strategy with VIX circuit breaker, economics backtest 76% acc / 0.197 Brier over 183 events (ac63cfe2, 2c43f52a)
- Edge harvesting engine: OCaml Kalshi+Polymarket clients, bidirectional cross-exchange arb scan, combined 7.6¢ arb floor quantified (100dce45)
- Cross-domain signal mesh: vol spillover crypto→equities/economics, SEC filing features, per-indicator Bayesian PAYROLLS+GDP R/Stan models (979d64dc, 2dbe195c, e5241ca3)
- 6 prediction-market ROI leaks fixed (variable fees, calibration, auto-discovery) + append-only settlements.jsonl for evaluation (fe08d2f6, 0f4297d4)

**decisions:**
- Equities v10 experiment verdict: 4 variants all ~0.50 AUC → 1yr beats 2yr training (regime drift is real), and current equities alpha is NOT production-viable — a negative result treated as a finding (6561854e)
- Strategic pivot from pure ML domains toward structural edges: VRP harvesting, Fed-decision contracts, cross-exchange arb
- Adopt champion-baseline + promotion-rubric discipline for equities instead of promote-on-vibes (77b9b821)

**incidents:**
- Crypto paper trading pipeline discovered broken end-to-end during the alpha overhaul (ee3353a2) — reinforced that pipelines rot silently unless the paper loop is watched

**state:** Equities in heavy R&D (v5-v10, none production-worthy), crypto v14 best-ever offline metrics, VRP + economics event strategies newly paper-trading, arb scanner running, ~10.1K unit tests.

## 2026-02-23 → 2026-03-01

**areas:** models, math/stats, risk, exchanges, infra, monitoring, research, ops

**shipped:**
- ~514-commit mega-week. Crypto model ladder v7→v12: v8 w/ CUSUM (d4d46906), v9 trained+promoted (9b20591a, 4ee509f1), v10 118-feature decision-gate run (d4374ca4), v11 promoted to production (a84ae061), v12 all-9-expert stack incl. PatchTST+Mamba (d8c27aa7); DL expert zoo (TFT, TabPFN, ChronosLite, NeuralRegime, KAN) + PPO strategy tuner (d382f541)
- OCaml Sibyl-DX derivatives engine born and raced through 20 phases in 3 days: scaffold (f8913967) → Deribit transport, vol-arb + SVI, VPIN, Almgren-Chriss, A-S market maker, risk gates, regime router, backtester (51489ac9) → SABR/Heston/Rough Heston (290fd626) → Bühler deep hedging (ba4c5163) + Python IPC feedback loop (ff515f88)
- E/F/G/H series strategy+risk build-out: regime-Kelly, Regime-MOE + conformal, MeanReversion/SettlementRuleEngine/EventEngine, stop-loss/partial/dynamic exits, VPIN gate, CUSUM breaks, StreamingTrader WS, SVI surface features, drawdown predictor, Marchenko-Pastur denoising, propagator cost model (64fa747e…6b00c098)
- Equities as 7th domain + Alpaca exchange + Claude-in-the-loop analyst (1e89f081); PortfolioOrchestrator with HRP allocation + per-domain bankroll caps + `sibyl allocate` (b6b21ccc, b8a5f24d)
- Ops dashboard shipped: FastAPI + vanilla JS on port 8271 (6e400043); paper monitor engine + A/B paper configs (ac3fce81)
- Weather production wiring + 5-phase alpha upgrade (42 features) + 6 weather strategies (16b6214f, a916584c, 36ee9176); MLB production R ingestion + v1 (92cc0cdc); NHL v1 trained (7325fbf5); Bayesian expert framework across all 6 domains (9e97bd02…f0d19a51)
- Mar 1 platform round-out: economics Bayesian v3 trained + promoted (Rhat 1.004) (387141ae), Kraken + IBKR/ForecastEx adapters + MultiVenueRouter (698418e3), centralized LLM budget rationing (1adcdf5b), FMP cross-domain feature bridges (8638b625)
- ROCm GPU switch for Radeon + GPU support in 6 DL trainers (ae755c2d, 49d81b21); research registry 60→138 items in per-category files (0f9a24e5)

**decisions:**
- Crypto v10 decision gate: +0.0045 AUC from 118 features < 0.01 bar → approved pivot to deep learning (Phase 8) rather than more features
- Put derivatives math in OCaml with file-based IPC to Python — the two-language architecture that persists to today
- CLAUDE.md condensed 41K→10K chars, extracting KEY_CLASSES.md + SESSION_LOG.md (a51bf730) — docs become layered, not monolithic

**incidents:**
- G1 config-drift audit found Wasserstein-Kelly and ~30 other strategy knobs SILENTLY DISABLED — DirectionalStrategyConfig was missing 31 schema fields so TOML settings never reached the strategy (01637a42) — lesson: config schemas drift apart from consumers and fail silent
- Critical P&L bug: binary-contract closing fills used the wrong exit price, corrupting every paper P&L to date (6e105950)

**state:** All 7 domains exist with models; crypto v11 + economics v3 in production; OCaml DX engine at ~940 tests; ops dashboard live; ~9.1K unit tests, 20 systemd units, 24 registered models.

## 2026-02-16 → 2026-02-22

**areas:** models, math/stats, risk, research, exchanges, ops, docs

**shipped:**
- Domain fan-out to five: economics plugin (11165cd2), MLB (design→parser→schema→6 extractors→trainer, 32fdcc0e…f8689d87), NHL full pipeline +490 tests (e6a79b20); weather landed as 6th late in the week inside C8 (b3924c67)
- First production promotions: crypto v5 (80.8% acc, 0.892 AUC) (8d500572), NFL v4 trained with pruning (92 features, 62.5% acc) (242aa30c); local model registry + CLI (4bb442d3)
- B-series online-learning/risk stack: SettlementBus pub/sub (82e4e117), Bayesian calibration + ADWIN DriftGate wired into the risk chain (121ce5ce, 9b1ee929), Kelly pipeline overhaul (bounded Kelly, Baker-McHale shrinkage, microprice) (8d964d47), Dirichlet ML+BS stacking (87cd5981), data-leakage fixes (e4d5dbaa), LiquidityGate + EWMA correlation (b3ccffd8)
- C-series alpha: meta-labeling ensemble (58fa04e3), favorite-longshot bias + YES/NO asymmetry + Thompson selector (0843a9fa, 3aacd9ec), Boruta-SHAP selection (b408cec1), cross-exchange arb + DualExchangeExecutor + `sibyl arb` (8c3f1d1a, 70484df0), crash recovery/arb safety (7df26f31), EVT-CVaR tail gate (8c334816)
- D-series hardening begun: 9-component production audit (057c7065), structlog + trace IDs + DuckDB log querying (98357a24), risk hierarchy exception boundaries fail-closed L1-5 (c8f8e437), orphaned research modules wired in (249f77f3)
- ML research registry established (12 items + CLI, 685682e7), grown to 60 items with per-directory READMEs across all 20 dirs (7fb089e7)
- First-ever PR: Copilot crypto-domain audit #1 merged then pruned as redundant (83ca98f5, 2b737629)

**decisions:**
- Adopt series-letter sprint cadence (B/C/D…) — research item → implement → wire → doc-sync per session
- Fix 7 CTO-audit findings including risk-layer reordering — the risk ladder order becomes a contract (01628648)
- Registry-driven development: research items tracked with implemented/proposed status as the work queue

**incidents:**
- Crypto paper trading traded ZERO for days due to a bootstrap deadlock (aa74c77e) — the first zero-trade silent failure; lesson: absence of trades is a failure mode needing its own alarm

**state:** Five (then six) domains, crypto v5 + NFL v4 in the registry, online-learning loop (SettlementBus→calibration→drift) wired, crypto paper trading running, ~4.7K tests, CI green.

## 2026-02-09 → 2026-02-15

**areas:** infra, models, exchanges, ops, ci, docs

**shipped:**
- Repo born: trading system forked out of nfl-analytics into standalone sibyl with package skeleton (5eb011ca, 54e8a622)
- NFL domain built end-to-end in one day: DB schema + pool, 8 feature-extractor modules (~180 features), R/Python ingestion, XGBoost inference, trainer + `sibyl train`/`ingest`/`db` CLI (f140bc5f, b44643e6, d12964ab, 52c96c5d)
- NFL v3 models trained on 2020-2025 with 117K backfilled historical odds (418 features, 1621 games) (0608d18f, cb11341e)
- NFL futures model: Elo ratings + Monte Carlo season simulator, Kalshi market discovery + scanner + `sibyl markets` CLI (cbe0b9e7, 72a6d0d4, 0ed78767)
- Polymarket CLOB exchange module (auth/client/schemas/websocket) as second venue (56696b06)
- Crypto added as second domain via new DomainRegistry: data pipeline, XGBoost ML with BS-baseline fallback, multi-domain config (0883abd2, 8cd6a264, 7c00b749)
- Production plumbing: systemd units + deploy scripts + PG tuning (7e1181f1); CI workflow (ruff+mypy+pytest on push to main) (0bd0a467)
- First live paper-trading loop against real Kalshi crypto tickers with console output (d21eefa2, 658fb194)

**decisions:**
- Fork to a standalone domain-agnostic repo rather than growing nfl-analytics
- Route strategies through a DomainRegistry abstraction from day 3, making domains plugins
- Direct-to-main commit workflow with CI on push (pre-PR era)

**incidents:**
- First paper session surfaced 7 bugs at once (spot-price coherence, exit signals, expired contracts, risk layer) (61b377e8) — lesson: a paper loop is the real integration test; nothing counts until it trades

**state:** Two domains (NFL, crypto) with trained models, Kalshi + Polymarket clients, crypto paper trading loop running locally, CI green on main.

