# Pre-registration — NFL player-prop observer (nfl_props, Phase 0)

**Filed:** 2026-08-29, in the PR that creates the observer (`nfl_props`
package, migrations 064/065, capture + backfill timers) — provably before any
2026 prop settlement (first: Sep 10, 2026 kickoff games). No paired
challenger-vs-market read exists for this domain before this document.

**Status:** DRAFT — LOCKED at the merge of the follow-up commit that fills §1
(the gmk preseason run, before the first Sep 10, 2026 settlement). §1 is the
only section that changes at that commit; §2-§5 are locked now. Amendments
after LOCK are forward-only, appended in §5.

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
| preseason-2026 | KXNFLPASSYDS | T-2h | PENDING (gmk preseason run) | PENDING (gmk preseason run) | PENDING (gmk preseason run) | PENDING (gmk preseason run) | PENDING (gmk preseason run) | PENDING (gmk preseason run) |
| preseason-2026 | KXNFLPASSYDS | T-24h | PENDING (gmk preseason run) | PENDING (gmk preseason run) | PENDING (gmk preseason run) | PENDING (gmk preseason run) | PENDING (gmk preseason run) | PENDING (gmk preseason run) |
| sportsbook-2025 | player_pass_yds_alternate | T-2h | PENDING (gmk preseason run) | PENDING (gmk preseason run) | PENDING (gmk preseason run) | PENDING (gmk preseason run) | PENDING (gmk preseason run) | n/a (no bid/ask) |

(one row per source × anchor; numbers land verbatim — never rounded beyond 4
dp — from `scripts/score_nfl_prop_history.py` run on gmk against both the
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

*(none — filling the §1 table at LOCK is the transition this document
anticipates, not an amendment; amendments are changes to §2-§4 discovered
after LOCK)*
