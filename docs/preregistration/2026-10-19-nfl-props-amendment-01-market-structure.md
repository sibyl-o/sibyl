# Amendment 01 to the NFL player-prop observer pre-registration

**Date drafted:** 2026-10-19. **Filed:** 2026-10-23, by a dated pointer in the observer
document's §5 and by dropping the `DRAFT-` prefix.
**Amends:** `docs/preregistration/2026-09-nfl-props-observer.md` (LOCKED 2026-08-30). This is a
§5 forward-only append that adds one narrow exception beside §4. It does not rewrite §1-§4.
**Status:** the proposal it implements (PLAN §10.1, quoted in §1) was accepted by the operator
on 2026-10-19, verbatim: "yes to NFL props ammendment". This text is re-confirmed by the operator
before it is filed. The operator re-confirmed it on 2026-10-23 at about 07:10 EDT
(AskUserQuestion via the PM session, answer verbatim "Re-confirm (Recommended)"), conditional on
the tertiary STOP check passing. That check passes (below).
**Drafted before the first Kalshi paired read; filed after it.** The text of §1-§6 is unchanged
since it was drafted, except for this header. At filing, the §3 conditions stand as follows:
- Condition 1 has a committed verdict: the observer's 2026-10-20 "first look recorded" §5 entry
  (PR #2646, `bd93d042e`). §2 FAILS at n = 19; §4's primary STOP does not fire, and per the
  13:05 ruling quoted in §3 a primary STOP would not withhold this amendment either.
- That entry also records: "The tertiary STOP is not computed by this read." Per §3.1 a
  tertiary STOP withholds this amendment outright, so it was computed before filing, once:
  - **The STOP (observer §4, verbatim):** "if <50% of week-1/2 ladders are market-eligible at
    T-2h, props are unmeasurable at this liquidity and Phase 1 does not proceed on eligible
    volume that thin."
  - **Eligibility (observer §2, verbatim):** "resolved gsis_id; result ∈ {yes,no} on every
    rung; ≥4 rungs two-sided with spread ≤20¢; scalar-settled ladders excluded and counted
    separately (the scalar-void investigation, spec P0-8); `rotated_out` ladders (the market
    404'd out of the Kalshi API before a result could be read) likewise excluded and counted
    under their own census key."
  - **Result: 927 of 1,707 week-1/2 ladders (54.31%) are market-eligible at T-2h, across all
    seven Kalshi prop series. The tertiary STOP does not fire.**
  - **How it was read:** on gmk at 2026-10-23T11:07Z, read-only
    (`default_transaction_read_only=on`, asserted before any read; `statement_timeout` 3 min),
    no Kalshi calls. The frozen scorer's own path ran (`load_snapshots` → `score_all` at
    `anchor_hours=2.0`) from a `git archive` of `3b2b71d20`. The scorer's sha256 is
    `78602f3e3203700aab83cb148f819bba441e411171f5eb80bb0caa43288da1fe`, the bytes step 0 ran.
  - **Which games:** a ladder is week 1/2 by its nflverse `game_id`. All 32 week-1/2 games
    have kicked off (the last at 2026-09-22T00:15Z) and have a box score. Only counts were
    emitted; no market or model metric.
  - **Robustness:** the scorer drops week-1/2 ladders before grouping in two cases: 53
    scalar-settled ladders (excluded by the eligibility clause) and 78 with an unresolved
    gsis_id. None is dropped for a missing result row.
    - Counting the 78 as ineligible gives 927 of 1,785 (51.93%).
    - Also counting the 53 gives 927 of 1,838 (50.44%).
    - The STOP does not fire on any of these denominators.
  - **Per series:**

    | series | eligible ladders |
    |---|---|
    | KXNFLPASSYDS | 62 of 66 |
    | KXNFLPASSTDS | 50 of 66 |
    | KXNFLREC | 313 of 373 |
    | KXNFLRECYDS | 339 of 374 |
    | KXNFLRSHYDS | 162 of 174 |
    | KXNFLTD | 1 of 654 (638 fail on quotes) |
    | KXNFLANYTD | 0 of 0 |

    The STOP is pooled by its letter. The per-series counts are recorded, not ruled on.
  - **Drivers:** the two read-only drivers (sha256 `7e27661d…`, `4661c4b1…`) and their outputs
    (sha256 `71c5bb9e…`, `26ef4ab2…`) are attached to PR #2616.
- Condition 2: ADR-032 (PR #2610) merged 2026-10-20T13:11Z (`9cd671fb9`).
- Conditions 3-7 are per-spec and are checked at each H4 spec's freeze.
**Merged before this document:** PR #2615 (`c4b044f60`) and PR #2623 (`565c52415`), whose
2026-10-19 §5 entries it cites (§5 below).
**Subject:** a forward-only, market-structure hunt on NFL props that uses no forecasting
model.

---

## 1. What §4 forbids, and why this amendment is needed

§4's primary STOP ends: "Do not spend the season searching other stats, anchors, or families for
a passing backtest." That sentence was written about **forecasting models**: the Phase 1-2
challengers (player history, sportsbook-anchored baselines) that §2 scores against the market.

The hunt plan (PLAN §7) proposed two rules that predict nothing about players and read only the
venue's own prices:

- **H3, thin rung vs liquid-rung curve.** Within one player-stat ladder at one timestamp, a curve
  fitted to the ladder's liquid rungs is compared with its thin rungs.
- **H4, cheap-tail YES.** YES is bought on 3-7¢ rungs. The plan expects this to FAIL: its
  apparent in-sample edge runs against the usual favourite-longshot direction, so it is most
  likely an artifact of snapshot choice or weighting. It is kept as a control on the scorer.

Whether a rule like that is "searching other families for a passing backtest" is ambiguous. The
plan proposed (PLAN §10.1, verbatim): "Proposed: outside, but only through this budget, filed as
a §5 forward-only amendment **after** step 0's verdict." The operator accepted that proposal on
2026-10-19, verbatim: "yes to NFL props ammendment". The terms below spell it out.

## 2. What is permitted

**H4 only**, as frozen hunt specs, with no forecasting model of any kind:

- no player, stat, team or sportsbook model;
- no input that is not a Kalshi quote, a Kalshi contract term, or the venue's settlement.

**H3 is refused at freeze this season (`UNDECIDABLE_AT_FREEZE`)** and may not be frozen under
this amendment:

- The frozen rule's trade supply (hunt-h3-supply-v1, run 2026-10-19T16:58Z) is **0 of 92** seen
  REG games at the T-2h anchor and **0 of 92** at T-1h, with all 92 of 92 games joined.
- The power table's H3 row with ≥3 ladders needs 173 of the at most 179 forward games, and its
  one-ladder row needs 494.
- Its graveyard row in `research_verdicts` is not yet written, because the ledger and its writer
  do not exist yet.

No other prop hypothesis is permitted by this amendment. A further one needs its own amendment.

## 3. Conditions (all must hold)

1. **Step 0 has a committed verdict.** The §2 read has been run on gmk exactly as §2 specifies,
   and its payload and verdict are committed.
   - **Step 0 is the first Kalshi paired read that §4's primary STOP names: the first 19
     settled game clusters in kickoff order.** The operator chose, on 2026-10-19, verbatim:
     "First 19, then week 6 (Recommended)". A separate week-6 look follows it. Neither the
     week-6 look nor any later checkpoint gates this amendment.
     - The read is `scripts/score_nfl_prop_history.py --first-n-clusters 19`, recorded in the
       observer document's 2026-10-19 "how the first look is cut" §5 entry, added by PR #2623.
       The T-2h anchor is before kickoff, so the cut cannot look ahead.
   - **A primary STOP does not withhold this amendment.** The operator ruled on 2026-10-19 at 13:05 EDT,
     verbatim: "yes to the 11-09 checkpoint, no on the STOP question". The question was whether
     a §4 STOP at step 0 also withholds this amendment, and the answer is no, because H3 and H4
     are not the Phase 1-2 models that a STOP withholds. So the verdict's direction does not
     matter; only its existence does.
   - **That ruling covers §4's primary STOP only.** Asked whether it also covers the secondary
     and tertiary STOPs, the operator chose, on 2026-10-19, verbatim: "No, primary only
     (Recommended)". So:
     - a **secondary** STOP ("nothing trades on that stat family") withholds H4 on that stat
       family;
     - a **tertiary** STOP (under 50% of week-1/2 ladders market-eligible at T-2h) withholds
       this amendment outright.
   - The read is never re-run under changed terms to suit this amendment.
2. **ADR-032 (the hunt's error budget, PR #2610) is merged.** Every H4 spec spends its validate
   α from that budget, and the charge is written **before** the read.
3. **Frozen before forward data.** Each spec carries a content digest and a `decided_at` written
   before the first contract it is scored on settles. Any edit is a new spec, and it is charged
   again.
4. **Forward-only evidence.** Only contracts that settle after the spec's `decided_at` count.
   - The captured history before that, 2026-08-02 onward, has been seen (the plan's Q6 table
     read the whole window).
   - It may be used for SQL kill screens and for sizing. It is never quoted as evidence of edge.
5. **The game is the cluster.** One observation per game, the §2 unit.
   - Rungs of one ladder are one exposure unit, never independent bets.
   - n is fixed at freeze from the spec's detectable-effect table, and is at least 50 games.
6. **Costs inside the statistic.** The trade is taken at the next snapshot's ask after the
   signal. It pays the Kalshi taker fee at the spec's declared size, plus the 1¢ slippage
   buffer. A rung with no next-snapshot ask before kickoff is a counted no-trade.
7. **The scorer is calibrated first** (PLAN §5, controls (a)-(d)):
   - a venue-identity spec makes 0 trades and FAILS;
   - an oracle spec PASSES;
   - boundary nulls hold P(≥1 pass) ≤ 0.05 per window;
   - a planted +3¢ edge is recovered in ≥ 80% of replications at the declared n.

   A spec whose n cannot meet the planted-edge check is refused at freeze, not weakened.

## 4. What stays forbidden

- §4's ban on searching stats, anchors or families for a passing **forecasting-model** backtest,
  unchanged.
- Any change to the §2 read: its anchors, eligibility, metric, bar or checkpoints.
- **H4 never enters the shadow book under this amendment**, whatever its forward result. H4 is a
  control. If it PASSES forward, no trade follows; the scorer and the snapshot choice are audited
  first, because a pass there is more likely a scorer artifact than an edge. A tradeable
  cheap-tail rule would need its own amendment.
- Paper or live routing of anything this amendment permits.
  - The operator's shadow-book approval (PLAN §10.5, verbatim: "approved to do anything you
    want with the shadow book, nothing works currently so nothing to lose") applies to
    `nfl_props` only through a **separate §3 Mode amendment**. That amendment registers
    `nfl_props` and wires a paper book, and it must be filed before any PASS is acted on.
  - Live stays sign-off-only.

## 5. What this does not change

- §1-§4 of the observer document, including §3 Mode: the observer stays record-only, and
  `nfl_props` stays unregistered as a trading domain.
- Its §5 entries:
  - the 2026-08-30 entry;
  - the 2026-10-19 instrument-fix entry added by PR #2615 (the kickoff join's Washington
    spelling, recorded before step 0);
  - the 2026-10-19 "how the first look is cut" entry added by PR #2623 (`--first-n-clusters`,
    `--through-week`, recorded before step 0).

## 6. Power, recorded before any forward data

The sizes the frozen H4 specs are held to, quoted from the hunt's power table
(`power/POWER.md` rows 9-10, 2026-10-19):

- **H4, one cell per game (3-7¢ YES):** "DECIDABLE at α_1 (125 ≤ 179 forward-usable). Not at α_2:
  it needs 180 against a forward cap of 179 (1 game kicks off before PR0). Not at α_3 (212)."
  - σ measured: 20.50¢.
- **H4, every qualifying cell:** "DECIDABLE. The normal-approximation n is 6–10 games for 5¢ and
  34 for 2¢, but the PLAN §5 floor of ≥50 clusters binds: 50 games ≈ 3.3 wk forward."
  - σ measured: 4.24¢, the SD of game means.
  - With a variable trade count per game, the estimand is the contract-weighted ratio ΣT_g/Σm_g.
    Its σ is re-measured at freeze.

## Provenance

The plan, the power table and the H3 census live under `.claude/handoff/2026-10-19/` in the
operator's working tree. That directory is gitignored and not versioned, so it is non-durable
provenance:

- `rsi_hunt/PLAN.md` §7, §10.1, §10.5, §12, §15;
- `power/POWER.md` rows 7-10;
- `h3_prep/H3_RESULT.md`.

Everything this document relies on is quoted above, so nothing here depends on those files
surviving.
