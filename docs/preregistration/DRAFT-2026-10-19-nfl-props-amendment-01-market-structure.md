# DRAFT Amendment 01 to the NFL player-prop observer pre-registration

**Date drafted:** 2026-10-19
**Amends:** `docs/preregistration/2026-09-nfl-props-observer.md` (LOCKED 2026-08-30), §4 only.
**Status:** ACCEPTED by the operator on 2026-10-19, verbatim: "yes to NFL props ammendment".
**NOT YET IN EFFECT.** It takes effect only when both conditions in §3 hold. It is then filed
by appending a dated pointer to the observer document's §5 and dropping the `DRAFT-` prefix.
**Filed BEFORE the first Kalshi paired read.** Step 0 (the locked §2 read, at its own
checkpoints) has not been run; no outcome is observed.
**Subject:** a forward-only, market-structure hunt on NFL props that uses no forecasting
model.

This amendment is forward-only. It does not alter §1-§3, the §2 read, or the §4 STOP rules
for forecasting models. It adds one narrow permission next to §4's ban.

---

## 1. What §4 forbids, and why this amendment is needed

§4 ends: "Do not spend the season searching other stats, anchors, or families for a passing
backtest." That sentence was written about **forecasting models**: the Phase 1-2 challengers
(player history, sportsbook-anchored baselines) that §2 scores against the market.

The hunt plan (`.claude/handoff/2026-10-19/rsi_hunt/PLAN.md` §7, H3 and H4) proposes two
rules that predict nothing about players. They read only the venue's own prices:

- **H3, thin rung vs liquid-rung curve.** Within one player-stat ladder at one timestamp, a
  curve fitted to the ladder's liquid rungs is compared with its thin rungs. A thin rung is
  traded only where it deviates from the curve by more than its spread + the Kalshi taker
  fee + the 1¢ slippage buffer.
- **H4, cheap-tail YES.** YES is bought on 3-7¢ rungs. The plan expects this to FAIL: its
  apparent in-sample edge runs against the usual favourite-longshot direction, so it is
  most likely an artifact of snapshot choice or weighting. It is kept as a control on the
  scorer.

Whether a rule like that is "searching other families for a passing backtest" is ambiguous.
The plan proposed that it falls **outside** the ban, "but only through this budget, filed as
a §5 forward-only amendment **after** step 0's verdict" (PLAN §10.1). The operator accepted
that proposal on 2026-10-19 (PLAN §12). The terms below spell it out.

## 2. What is permitted

H3 and H4, as frozen hunt specs, with no forecasting model of any kind:

- no player, stat, team or sportsbook model;
- no input that is not a Kalshi quote, a Kalshi contract term, or the venue's settlement.

No other prop hypothesis is permitted by this amendment. A further one needs its own
amendment.

## 3. Conditions (all must hold)

1. **Step 0 has a committed verdict.** The §2 read has been run on gmk exactly as §2
   specifies, at its own checkpoints, and its payload and verdict are committed.
   - The read is never re-run under changed terms to suit this amendment.
   - **A STOP does not withhold this amendment.** The operator ruled on 2026-10-19 at
     13:05 EDT, verbatim: "yes to the 11-09 checkpoint, no on the STOP question". The
     question was whether a §4 STOP at step 0 also withholds this amendment, and the answer
     is no: H3 and H4 are not the Phase 1-2 models that a STOP withholds. So the verdict's
     direction does not matter; only its existence does.
2. **ADR-032 (the hunt's error budget, PR #2610) is merged.** Every H3/H4 spec spends its
   validate α from that budget, and the charge is written **before** the read.
3. **Frozen before forward data.** Each spec carries a content digest and a `decided_at`
   written before the first contract it is scored on settles. Any edit is a new spec, and it
   is charged again.
4. **Forward-only evidence.** Only contracts that settle after the spec's `decided_at` count.
   - The captured history before that, 2026-08-02 onward, has been seen (the plan's Q6
     table read the whole window).
   - It may be used for SQL kill screens and for sizing. It is never quoted as evidence of
     edge.
5. **The game is the cluster.** One observation per game, the §2 unit.
   - Rungs of one ladder are one exposure unit, never independent bets
     (`.claude/rules/kalshi-betting.md`).
   - n is fixed at freeze from the spec's detectable-effect table, and is at least 50 games
     (PLAN §5).
6. **Costs inside the statistic.** The trade is taken at the next snapshot's ask after the
   signal. It pays the Kalshi taker fee at the spec's declared size
   (`alpha_event_ledger.kalshi_fee_cents`), plus the 1¢ `SLIPPAGE_BUFFER_CENTS`.
7. **The scorer is calibrated first** (PLAN §5, controls (a)-(d)):
   - a venue-identity spec makes 0 trades and FAILS;
   - an oracle spec PASSES;
   - boundary nulls hold P(≥1 pass) ≤ 0.05 per window;
   - a planted +3¢ edge is recovered in ≥ 80% of replications at the declared n.

   A spec whose n cannot meet the planted-edge check is refused at freeze, not weakened.

## 4. What stays forbidden

- §4's ban on searching stats, anchors or families for a passing **forecasting-model**
  backtest, unchanged.
- Any change to the §2 read: its anchors, eligibility, metric, bar or checkpoints.
- **H4 is a control.** If it PASSES forward, no trade follows: the scorer and the snapshot
  choice are audited first, because a pass there is more likely a scorer artifact than an
  edge.
- Live routing. A forward PASS may enter only the paper shadow book (operator, 2026-10-19,
  PLAN §12 §10.5). Live stays sign-off-only.

## 5. What this does not change

- §1-§4 of the observer document, and its 2026-08-30 and 2026-10-19 §5 entries. The
  2026-10-19 entry is the kickoff-join instrument fix, made before step 0.
- §3 Mode. The observer stays record-only, and `nfl_props` stays unregistered as a trading
  domain.

## 6. Power, recorded before any forward data

From the hunt's power table (`.claude/handoff/2026-10-19/power/POWER.md`, rows 7-10, and its
verdicts at lines 247-250). These are the sizes the frozen specs are held to, not targets:

- **H3, one ladder per game:** refused (494 games needed at 5¢; at most 180 remain).
- **H3, ≥3 ladders per game:** 173 games against at most 179 forward-usable ones. It is
  admissible only if its clock starts by about 2026-10-21; with ≥5 ladders, 109.
- **H4, one cell per game:** 125 games at the first α only.
- **H4, every qualifying cell:** the 50-game floor (about 3.3 weeks).
