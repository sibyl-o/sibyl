# Pre-registration — NFL player-prop observer (nfl_props, Phase 0)

**Filed:** 2026-08-29, in the PR that creates the observer (`nfl_props`
package, migrations 064/065, capture + backfill timers) — provably before any
2026 prop settlement (first: Sep 10, 2026 kickoff games). No paired
challenger-vs-market read exists for this domain before this document.

**Status:** LOCKED at the merge of THIS commit (2026-08-30, the §1 fill from
the gmk runs — before the first Sep 10, 2026 settlement). §2-§5 were locked at
the 2026-08-29 filing and are unchanged here. Amendments after LOCK are
forward-only, appended in §5.

## §1 Frozen baseline evidence

**There is no Kalshi 2025 prop history.** Kalshi rotates settled markets out
of its public API ~2-3 months after settlement (verified 2026-08-29: settled
Oct-2025→Jan-2026 prop *events* still list, but `/events/{t}` (nested),
`/markets?event_ticker=`, and direct `/markets/{ticker}` all return nothing
for their markets; a May-24-2026 crypto ticker 404s while a Jun-28 ticker is
fine — see design spec Appendix A.1). The `nfl_props` observer — this
package's hourly capture plus the resumable window backfill
(`scripts/backfill_nfl_prop_history.py`) — **is** the archive going forward;
nothing analogous can be reconstructed for 2025 on Kalshi.

What is frozen here, at this document's LOCK (run on gmk, which holds Kalshi
credentials and play data this Mac checkout does not):

(a) the Aug-2026 preseason paired read
(`reports/nfl_props/paired_read_2026_preseason.json`) — a pipeline proof over
the retrievable PASSYDS preseason events, explicitly **not** a prior on
regular-season edge (backups play, thin liquidity, non-representative usage);

(b) the sportsbook 2025 read
(`reports/nfl_props/paired_read_2025_sportsbook.json`) — **funded by the
operator, hard-capped at 3,000 The Odds API credits**
(`domains/nfl/ingestion/odds_props.py::CreditBudget`, constructed with
`hard_cap=3000` — a CONSTRUCTOR ARGUMENT the caller passes, not a pinned
constant, and no runner script constructs it yet, so the 3,000 is an operator
commitment until that script exists), one
region, one T-2h-anchor historical snapshot per 2025 PASSYDS event
(`player_pass_yds_alternate`, ~285 QB-games × 10 credits ≈ 2,850 credits).
This is a prior about **the sportsbooks**, not about Kalshi — informative for
model selection and the §7.1 manual sportsbook lane, but it says nothing
about whether the Kalshi ladder itself is beatable (see §4).

| source | series | anchor | n_ladders | n_games | market mtB | best baseline | mtB excess (95% game-cluster CI) | exec EV ¢ |
|---|---|---|---|---|---|---|---|---|
| preseason-2026 | KXNFLPASSYDS | T-2h | 0 (79 read, all skipped) | 0 | unmeasurable | unmeasurable | unmeasurable | unmeasurable |
| preseason-2026 | KXNFLPASSYDS | T-24h | 0 | 0 | unmeasurable | unmeasurable | unmeasurable | unmeasurable |
| sportsbook-2025 | player_pass_yds(+_alternate, anchored) | T-2h | 275 | 142 | 0.14794 | empirical_player | **−0.01471** [−0.02088, −0.00857] | n/a (no bid/ask) |
| sportsbook-2025 | player_pass_yds(+_alternate, anchored) | T-24h | 0 | 0 | unmeasurable (pull snapshots T-2h only) | — | — | n/a |

**§1 fill notes (2026-08-30, the LOCK commit):**

1. **Preseason (a) is STRUCTURALLY unmeasurable, and that emptiness is the
   recorded result.** The pipeline itself ran end-to-end on gmk: first live
   capture 325/325 markets written (0 unparsed, 1 unresolved player,
   fail-closed); backfill archived 8,306 candlestick rows and 394 results
   (133 yes / 234 no / 27 scalar) across five series (KXNFLREC's 161 listed
   events were all already rotated out — the detection fired as designed, exit
   2). The scorer read 79 PASSYDS ladders and skipped every one as
   `no_kickoff`: nflverse carries **no preseason schedule or play-by-play**
   (`games` holds 272 REG rows for 2026; completed seasons hold 285 = REG+POST;
   `plays` likewise REG+POST only), so no preseason kickoff or box score can
   ever exist on this data platform. Payload with full censuses:
   `paired_read_2026_preseason.json` (verdict `unmeasurable`, exit 2 — the
   empty read is on the record, distinguishable from a scorer that wrote
   nothing). The first measurable Kalshi read is therefore the n=19
   game-cluster look (≈Sep 22), exactly as §4 already gates.
2. **Sportsbook (b) method adaptation (venue reality, probed 2026-08-30 —
   fixed after the raw-payload probe and BEFORE any pull or scoring; §5
   carries the dated pointer):**
   `player_pass_yds_alternate` is **Over-only** at every book — no per-line
   Over/Under pair exists, so the planned line-level devig is impossible. As
   run: the MAIN `player_pass_yds` market (two-sided) was fetched in the same
   historical call (20 credits/event), each book's main pair was devigged per
   player, and the alternate Over ladder was scaled by
   `p_main_true / q_alt(point nearest the main line)` (multiplicative
   overround anchor; median factor 0.939, p10 0.829, p90 1.054, n=1,831
   ladders). The vig-free p(t) is stored as an exact synthetic american pair
   under `bookmaker='<book>:anchored'` so the scorer's read-time `devig_over`
   recovers it to within integer-american rounding (≤ ~0.13 pp absolute near
   even odds, shrinking toward the tails; the 0.005/0.995 clip bounds are
   exact) with no second devig — the pair is complementary by construction.
   A median factor < 1 means raw alternate Over quotes imply ~6% HIGHER
   probability than the devigged main at the same point (Over-shading); the
   scaling shrinks them. At 20 credits/event the funded cap buys a
   **stride-2 sample: 143 of 285 games** (evenly spread across the season),
   not ~285. Actual spend, itemized: 22 (ALT-only probe run: 2 events × 10 +
   2 listings — wrote 0 lines, which is what exposed Over-only) + 10 (one
   raw-payload shape probe) + 42 (anchored dry run: 2 events × 20 + 2
   listings) + 2,820 (141 events × 20) + 47 (event-listing calls × 1) + 2
   (venue-header reconcile ratchet) = **2,943 of the 3,000 cap**. The two
   dry-run events were re-pulled by the SAME anchored driver, so all stored
   rows are method-homogeneous.
   Driver preserved at `scripts/oneoff/pull_2025_passyds_anchored.py`; raw
   census: 21,955 lines read back, 468 unresolved-player rows counted, 0
   unknown game keys; CRPS excess −3.611 yds (same direction as mtB).
3. **Reading:** the parameter-free `empirical_player` baseline is **decisively
   worse** than the anchored T-2h book ladders — excess −0.01471 with the
   whole 95% game-cluster CI below zero, on 275 ladders / 142 game clusters.
   Per this document's own terms (a prior about the books, §4), this **can
   only counsel STOP, never GO**, and it sets the difficulty bar the Kalshi
   n=19 look should be read against: a cheap baseline does not beat closing
   pass-yards ladders. (CI = the §2 game-cluster bootstrap over 142
   clusters; 143 games were pulled — one game's rows all fell into the
   468-row unresolved-player census, so it contributes no cluster.)

(numbers landed verbatim — never rounded beyond 5 dp — from `scripts/score_nfl_prop_history.py` run on gmk against both the
Kalshi preseason ladders and the funded sportsbook pull. The commit that
fills this table is the LOCK event for this document, and must merge before
the Sep 10, 2026 settlement per spec P0-9.)

## §2 What is pre-registered (Phase 1-2, if GO)

* Unit: player-game-stat ladder; **cluster = game**; each game contributes
  ONE observation (mean over its eligible ladders).
* Anchor: last completed hourly snapshot ≤ T-2h (primary); T-24h secondary,
  diagnostic only — cannot replace the primary after results appear.
* Eligibility: resolved gsis_id; result ∈ {yes,no} on every rung; ≥4 rungs
  two-sided with spread ≤20¢; scalar-settled ladders excluded and counted
  separately (the scalar-void investigation, spec P0-8); `rotated_out` ladders
  (the market 404'd out of the Kalshi API before a result could be read)
  likewise excluded and counted under their own census key.
* Zero-involvement games are SCORED, not dropped: when the game has a box
  score but the player has no `player_game_stats` row (0 targets/carries/
  dropbacks) the realized stat is 0 and every rung settles NO. They are
  excluded only from the empirical BASELINE HISTORY — `baselines.py`
  `empirical_player` filters `h = h[h > 0]` before shrinking — so the model
  is fitted on games the player played and scored on games he did not.
  A ladder whose GAME has no box score at all is skipped as `no_box_score`
  and counted (it is a missing measurement, not a zero).
* Primary metric: mean-threshold Brier excess = market − model (Brier
  units). Bar: excess ≥ +0.01 AND model mean-threshold Brier ≤ 0.25.
* Checkpoints: n = 19 / 50 / 100 game clusters; at n=100 additionally the 95%
  game-block-bootstrap lower bound > 0 and no degradation vs the
  sportsbook-anchored baseline where available.
* Diagnostics (never gating): ladder CRPS, per-rung Brier/log-loss/ECE by
  price band, executable taker-EV in the 20-80¢/≤5¢ band (net of the Kalshi
  taker fee and a pre-registered 1¢ slippage buffer,
  `SLIPPAGE_BUFFER_CENTS`, applied to whichever side is bought).
* FAIL at any checkpoint → model family stays record-only for the season.
  A model/version change or an anchor change resets prospective n.
* Look dates: after weeks 3, 6, and when n=100 is reached (settled-game
  count controls, not the calendar — expected n=19 ≈ Sep 22, n=50 ≈ Oct 6,
  n=100 ≈ late Oct).

## §3 Mode

Record-only (observer). No paper routing exists in Phase 0 — orders are the
bug (spec §7). `nfl_props` is deliberately NOT registered as a trading
domain: `NFLPropsContractParser` has no `cli/factory.py` registration, and no
paper book, ledger wiring, or settler consumes its tables in Phase 0.

## §4 What would falsify / STOP

**Primary (spec §8, corrected):** at the FIRST Kalshi paired read (n = 19
game clusters, ≈Sep 22) the strongest cheap baseline (sportsbook-anchored
where available, else `empirical_player`) shows a game-cluster-bootstrap CI
lower bound ≤ 0 AND executable taker-EV in the 20-80¢ band ≤ 0 net of fees →
the observer stays running as pure measurement (it remains the D0
instrument) and Phases 1-2 are not built this season. Do not spend the
season searching other stats, anchors, or families for a passing backtest.

The executable-EV conjunct reads the **unfloored** per-ladder best net EV
(`scripts/score_nfl_prop_history.py::executable_ev`, Ruling 26): a negative
value means the best in-band rung still LOSES net of the Kalshi taker fee and
the 1¢ slippage buffer, and `None` — no ladder in the read had a tradeable
in-band rung at all — counts as "≤ 0" for this STOP, because an instrument
that never offered an executable trade has not shown executable edge.

The funded sportsbook 2025 read (§1(b), operator-funded, 3,000-credit cap)
may STOP early on the same rule applied to its own numbers — it can **never
GO early**, because a sportsbook-only pass says nothing about whether the
Kalshi ladder is beatable, and neither read satisfies the prospective soak
that Phase 1 requires.

**Secondary (also spec §8, non-gating on the primary metric but equally
falsifying):** the scalar-void investigation (spec P0-8, every
`result="scalar"` market vs `player_game_stats`) showing settlement behavior
that cannot be reconstructed from data → nothing trades on that stat family.
**Tertiary:** if <50% of week-1/2 ladders are market-eligible at T-2h, props
are unmeasurable at this liquidity and Phase 1 does not proceed on eligible
volume that thin.

## §5 Amendments (forward-only)

**2026-08-30 (the LOCK commit itself):** §1(b)'s sportsbook prior was
constructed with the anchored-devig adaptation described in §1 fill note 2
(alternate markets are Over-only at every book, discovered by a raw-payload
probe BEFORE any spend or scoring; main-pair devig + multiplicative anchor).
Recorded here so the forward-only amendment trail names it; the §2-§4 gate
mechanics (PAVA, mean-threshold Brier, game clusters, n=19/50/100, +0.01/0.25)
are untouched by it.

*(none — filling the §1 table at LOCK is the transition this document
anticipates, not an amendment; amendments are changes to §2-§4 discovered
after LOCK)*

**2026-10-19 (instrument fix BEFORE the first Kalshi paired read, PR0 of the hunt plan):**
the scorer's kickoff join (`scripts/score_nfl_prop_history.py::kickoff_index`) spelled
Washington `WSH`, the odds writer's code (`teams.FULL_NAME_TO_CODE`). Kalshi's own tickers
spell it `WAS` (e.g. `KXNFLPASSYDS-26OCT19WASSF-SFBPURDY13-175`; 0 of 120 distinct prop
`game_key`s use `WSH`). So every Kalshi ladder of a Washington game was skipped as
`no_kickoff`: **6 of 94** regular-season `game_key`s on gmk (2026-10-19, read-only SQL over
`nfl_prop_ladder_snapshots` and `games`), all of them Washington games. A Washington game is
now indexed under both spellings. Re-measured on the same rows: **94 of 94** regular-season
Kalshi keys join, the sportsbook read's keys still join **142 of 142**, and **0** keys collide
across games. Preseason stays **0 of 26** `game_key`s joinable, the structural gap §1 fill
note 1 records (nflverse carries no preseason schedule); that is not changed here.

This corrects a measurement defect in the instrument. It changes none of the §2-§4 mechanics
(unit, cluster, anchors, eligibility, metric, bar, checkpoints, STOP rules). It is recorded
**before** any n=19/50/100 read: on gmk, `reports/nfl_props/` held only the two 2026-08-30
reads when it was written (listed 2026-10-19T16:37Z). No regular-season paired read had been
run there, so no read had yet been made with the defect.

**2026-10-19 (how the first look is cut, decided BEFORE the first Kalshi paired read):** §2's
checkpoints are "n = 19 / 50 / 100 game clusters", with looks "after weeks 3, 6". By
2026-10-19 the season had passed week 6, and neither look had run; the scorer could only
read every settled cluster at once. The operator chose, on 2026-10-19, verbatim:
"First 19, then week 6 (Recommended)". So:

- **The first look** (§4's primary STOP, "the FIRST Kalshi paired read (n = 19 game
  clusters)") reads the **first 19 game clusters in kickoff order**:
  `scripts/score_nfl_prop_history.py --first-n-clusters 19`.
- **The week-6 look follows it as a separate read**: `--through-week 6`. It reads every
  cluster of weeks ≤ 6, with its n as recorded in `cutoff.n_clusters`. That is a calendar
  cut, where §2 says "settled-game count controls, not the calendar".
  - **OPEN, for the operator, to be ruled before the week-6 read runs:** does the week-6
    read stand as §2's n = 50 checkpoint, or does n = 50 stay a separate
    `--first-n-clusters 50` read?
- The two options are mutually exclusive, and each takes a positive integer. Anything else
  exits 2 before any read.

How the cut works:
- A game is a cluster when it has an eligible ladder in the primary T-2h read. Eligibility
  needs a settled result to exist, never its value, so the cut reads no outcome.
- Clusters are taken in kickoff order; ties are broken by game_id.
- The T-24h secondary read is cut to the primary read's clusters, plus its own census rows
  inside the span.
- A game inside the cut with no eligible ladder keeps its skip rows in the census. The
  rule for a game outside the cut differs by option:
  - Under `--first-n-clusters`, a game that kicks off after the N-th cluster (ties broken
    by game_id) is excluded and counted.
  - Under `--through-week`, every game of weeks ≤ W keeps its census rows, including a
    census-only game that kicks off after week W's last cluster. A game of a later week is
    excluded and counted.
- An unplaceable (`no_kickoff`) row is kept and counted under either option.
- The cut is recorded in the payload (`cutoff`): the games, the last kickoff, and the count
  of rows outside the cut in each read.
- The cut applies to the scored rows only. Every runner census and extras key stays
  season-wide, and `cutoff.census_scope` says so. For Kalshi these are `snapshot_census`,
  `anchor_census`, `crossed_rungs`, `scalar_void`, `n_unresolved_rows` and
  `n_nonbinary_rows`; for sportsbook they are `sportsbook_census`, `crossed_rungs` and
  `scalar_void`.
- The T-2h anchor is before kickoff, so no read inside the cut can see a later game.

The first look's cut changes which clusters it reads and nothing else in §2-§4. The week-6
look also changes how its checkpoint is reached (by calendar), which is the open question
above. This entry is recorded before any paired read: on gmk, `reports/nfl_props/` held only
the two 2026-08-30 reads (listed again 2026-10-19T18:09Z).

**2026-10-20 (the week-6 look is the n = 50 checkpoint, ruled BEFORE the week-6 read):** the
2026-10-19 "how the first look is cut" entry left one question open for the operator: does
the week-6 read stand as §2's n = 50 checkpoint, or does n = 50 stay a separate
`--first-n-clusters 50` read? The operator ruled on 2026-10-20 at 08:25 EDT, verbatim:
"go on nfl yes week 6 counts". So:

- The week-6 read, `scripts/score_nfl_prop_history.py --through-week 6`, **is** §2's n = 50
  checkpoint. Its n is the count of clusters in weeks ≤ 6, as recorded in
  `cutoff.n_clusters`, whether or not that count is exactly 50.
- There is no separate `--first-n-clusters 50` read.
- The first look stays `--first-n-clusters 19`, and the n = 100 checkpoint is not changed by
  this ruling.

This resolves a checkpoint's cut and nothing else in §2-§4. The ruling was given before
any 2026 regular-season paired read: on gmk, `reports/nfl_props/` held only the two
2026-08-30 reads (listed 2026-10-20T12:29Z). The first-19 read then ran at
2026-10-20T16:26Z, before this entry was filed. Its rules are unchanged by this ruling. The
week-6 read has not run.

**2026-10-20 (first look recorded: the n = 19 Kalshi paired read):** step 0 ran once, as §2
specifies and as the 2026-10-19 "how the first look is cut" entry cuts it. It has not been
re-run.

- **Command:** `scripts/score_nfl_prop_history.py --season 2026 --series KXNFLPASSYDS
  --market-source kalshi --first-n-clusters 19 --label first19`
- **Source:** commit `565c5241553e8d6212bb650263622bfba5b618ce` (the #2623 merge). Its
  committed bytes were exported with `git archive` and run on gmk with gmk's venv and
  environment, because gmk's checkout had not yet pulled that commit. The scorer's sha256 is
  `78602f3e3203700aab83cb148f819bba441e411171f5eb80bb0caa43288da1fe`, the same as
  `git show 565c52415:scripts/score_nfl_prop_history.py`.
- **Database:** read-only. The session ran with `default_transaction_read_only=on`, and the
  scorer issues no writes.
- **Run:** 2026-10-20T16:26:04Z to 16:26:10Z, exit code 0.
- **Payload:** `paired_read_2026_first19.json`, sha256
  `f758e2e90219d5b36b321a8727735371d261edcac7590a8b615d31210ada26a4`.

Results, verbatim from the payload:

| read | n_ladders | n_eligible | n_games | market mtB | empirical_player mtB excess (95% game-cluster CI) | exec EV ¢ |
|---|---|---|---|---|---|---|
| T-2h (primary) | 122 | 37 | 19 | 0.17787855721793222 | **−0.014223046944721563** [−0.027932973114266485, −0.002291570945451353] | 9.097609622491003 |
| T-24h (secondary, diagnostic) | 122 | 37 | 19 | 0.17622523621836125 | −0.015991247654830162 [−0.03032883352280651, −0.003390623409167335] | 9.280407951175679 |

- **Skips:** `no_kickoff` 83, `no_market` 1, `no_anchor` 1. All 83 `no_kickoff` rows are August
  preseason `game_key`s, the structural gap recorded in §1 fill note 1.
- **Scalar-settled markets:** 32.
- **Cutoff:** `n_clusters` 19, `last_kickoff` 2026-09-20T17:00:00+00:00,
  `rows_outside_cutoff` 149, `unplaceable_rows` 83. The games run from `2026_01_NE_SEA`
  through `2026_02_CIN_HOU`, in kickoff order.

**Reading, on the letter of §2 and §4:**

- **§2 FAILS at the n = 19 checkpoint.** The excess is −0.01422 against a bar of ≥ +0.01, and
  the whole CI lies below 0. Per §2, "FAIL at any checkpoint → model family stays
  record-only for the season". The `empirical_player` family is record-only for 2026, and no
  later checkpoint can revive it.
- **§4's primary STOP does not fire, by its letter.** The STOP needs "CI lower bound ≤ 0 AND
  executable taker-EV in the 20-80¢ band ≤ 0". The CI conjunct holds (lower bound −0.02793).
  The EV conjunct does not: +9.10¢, positive on 36 of 37 ladders.
  - That EV is model-implied. `executable_ev` prices each rung with the model's own
    probability, net of fee and buffer, and takes the best in-band rung per ladder. So a
    confidently wrong model can never trip the conjunct.
  - This is recorded as a design weakness of the STOP. It is moot this season because §2
    binds, and it is not amended here.
- **The tertiary STOP is not computed by this read.** The cut ends partway through week 2.
- **What still runs:** the observer stays running as the D0 instrument. The week-6 read (the
  n = 50 checkpoint, 2026-10-20 entry above) still runs, as measurement only, and cannot
  change the §2 FAIL. The market-structure amendment (DRAFT amendment 01, H4 only) is not
  withheld by this result, per the operator's 2026-10-19 ruling.

**2026-10-23 (amendment 01 filed: a forward-only, no-model market-structure hunt):** filed as
`docs/preregistration/2026-10-19-nfl-props-amendment-01-market-structure.md`, drafted
2026-10-19 before the first Kalshi paired read. It permits H4 (cheap-tail YES, a control on the
scorer) as frozen, forward-only hunt specs that read only Kalshi quotes, terms and settlements.
It refuses H3 at freeze this season. Its §3 lists the conditions; its header records which hold
at filing.

It changes nothing in §1-§4. `empirical_player` stays record-only for 2026, §3 Mode stays
record-only, and no H4 result enters the shadow book or is routed under it.
