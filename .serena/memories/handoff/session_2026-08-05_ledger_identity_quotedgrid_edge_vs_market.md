# Session 2026-08-05 — ledger identity, reseed quarantine, the first edge-vs-market number, and #35

Long session, four merged PRs plus one open draft. Theme throughout: **the guard checks
the label, not the thing** — the same category error surfaced four separate ways.

## Merged

| PR | SHA | What |
|---|---|---|
| #1644 | `5c8cbc23` | equities SIP re-ingest + the promotion gate reads `gate_bar_rank_ic` (recipe) not `rank_ic` (artifact); `SAMPLING_BASIS` producer added after the panel caught a gate with no producer |
| #1697 | `18af5a22` | **one book, one ledger identity** — the settlement writer was tagged by the plugin/market domain while the fill writer used `_process_ledger_domain()`, so fills and settlements landed under different domains. `_ledger_domain_for()` now serves both. Deployed to gmk; 276 mis-tagged rows repaired with a backup table |
| #1701 | `000c0dfe` | **the drift healer preserves what it deletes** — migration 062 `paper_ledger_reseed_quarantine`. `reseed_events` copies rows into quarantine in the SAME transaction before DELETE, with a rowcount-equality RuntimeError, plus a recurrence breaker so a live defect can't heal itself in a loop. Deployed; quarantine WRITE and the refusal branch both OBSERVED on live PG |
| #1706 | `84958ea6` | (parallel session) numerical-identity gate guard for #35 — see below |

## Open

**PR #1703 (draft)** — `feat(measurement): edge-vs-market on the quoted grid`. Branch
`claude/quotedgrid-2026-08-05`. The ADR-027 mandate number: model vs THE MARKET, not vs
another model. Buildable only since 2026-08-02, when real Kalshi quotes started landing on
the same ledger row at the same tick.

Panel review (7/7) found the first design **improper and biased**, both fixed:
- **Propriety** — minimizing `E[(CDF_pred(k)−CDF_obs(k))²]` gives `CDF_pred(k)=P(Y≤k|Y∈W)`,
  which reaches 1 at the window top. So the raw un-normalized score is minimized by the
  CONDITIONAL distribution, not the truthful unconditional subvector.
- **Selection** — dropping outcome-outside-window ladders deleted the model's wins whenever
  it correctly moved mass to an unquoted tail, while keeping every case where it was
  penalised for lower window mass. Biased TOWARD the market — the same direction as the
  conclusion being drawn.

Fixed by DECOMPOSING: **coverage** (proper binary Brier on "outcome lands in the window",
over EVERY ladder incl. outside-window ones — where the market is finally charged for
failing to quote the winner) + **shape** (normalized RPS, in-window only, where
conditioning makes normalizing REQUIRED). This LOCATES the no-renormalization rule rather
than contradicting it.

Live result, correctly flagged LOW SAMPLE (4 days):
```
coverage  model Brier 0.0275  market 0.0178   Δ -0.0097  CI [-0.0150, -0.0032]
shape     model RPS   0.1515  market 0.1004   Δ -0.0512  CI [-0.0636, -0.0388]
363 ladders / 150 events / 4 days | in-window rate 0.9835
```
**The crypto model loses to the market, mostly on shape.** Pre-registered read 2026-08-19.

## The cohort audit that unblocked it

A bounded read-only audit dissolved the alarm that had blocked #26: the "70% of ladders
have no winner" statistic was **24,534 single-contract predictions averaging 1.0 brackets
each** from a recording regime that stopped 2026-07-23 — not a completeness gap. Real
ladders average 128 brackets with exactly one winner.

**A LADDER is `(event_ticker, model_id, model_version, predicted_at)`** — the table's own
natural key with contract_id generalised. Grouping by `event_ticker` ALONE conflates models
and snapshots and produced a winners-per-event mode of FIVE on a partition where exactly
one bracket can settle. That artifact nearly killed the whole comparator.

Also cleared: no eligibility skew by asset/horizon/hour; winner-in-grid FLAT across
quoted-count bands (not rising) so eligibility isn't entangled with the outcome; all quotes
PRECEDE their prediction (p50 −17.5s) so there is no look-ahead. Market mid on the eventual
winner is 47.2¢ mean — genuinely ~50/50, so there is real edge to measure.

**Effective N is EVENTS, not ladders**: 363 ladders span 150 events (~2.4 snapshots each,
all sharing one outcome). Both CIs cluster on `event_ticker`. Sufficiency is now CONJUNCTIVE
(events AND ≥14 days) — 148 events inside 4 days is one regime.

## #35 — settled, see `mem:systems/crypto_ladder_model_independent_2026-08-05`

Crypto's bracket ladder is `lognormal_p_above(spot, vol, tte)` — zero learned parameters
with v18 off — so shadow and production emit identical ladders and the paired gate
auto-passed non-inferiority. Fixed by #1706's numerical-identity guard. **Correction: I
wrongly said crypto's `live_gate_mode` is `mandatory`; it is `advisory` (equities is the
mandatory one).**

## Process notes worth keeping

- **Mutation testing earned its keep again.** 12 mutations; two survived the first pass and
  both were real: a bare `raw_leaky > raw_full` inequality was satisfied by **1e-17 of
  floating-point dust** under the renormalizing mutation (now pins 0.1876 vs 0.0100), and a
  comment called the contiguity backstop "unreachable" when it is in fact the second layer.
  A bare inequality between two float computations is a weak assertion whenever the mutation
  makes the operands NEARLY equal rather than exactly equal.
- **Assert-it-applied is what made the harness trustworthy.** After the decomposition
  refactor moved the code, four mutations reported "DID NOT APPLY" instead of a false "ok".
- **The panel reasoned from a broken statistic of mine and still helped** — OpenAI's leg
  independently ranked "winner counting at the wrong grain" first, matching the diagnosis I
  had reached while it ran.
- **Check prior art before naming a module.** `tests/unit/monitoring/test_scoreboard_market_polarity.py`
  already existed and pinned that `market_price_cents` is TRADED-SIDE (NO rows store
  `100−bid`; ~99% of crypto rows are NO-side). `quote_bid_cents`/`quote_ask_cents` are the
  RAW two-sided YES touch, so `(bid+ask)/200` IS P(YES) and must NOT be complemented —
  corroborated arithmetically by market mass 0.990 (a P(NO) orientation would give ~3.0).
