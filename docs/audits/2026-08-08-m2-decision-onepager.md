# M2 / §8-terminate decision — one-pager for 2026-08-07

> **⚠️ DATE CORRECTED (2026-08-07): the decision day is FRIDAY 2026-08-07.**
> The original title said "Friday 08-08" — 2026-08-08 is a **Saturday**. The
> filename is left unchanged so existing links keep resolving. (Caught by the
> OpenAI leg while reviewing PR #1725; verified against the calendar.)
>
> Prepared 2026-08-06. The 2026-08-01 panel voided the pre-evidence Path-M default;
> **Path R (§8-terminate the options campaign + fix dx properly, reseal
> prospectively) is the standing DEFAULT.** This conversation decides HOW, not
> whether. Full RCA: `docs/audits/2026-08-01-control1n-rca-and-m2-ruling.md`.

## Decision-morning verification — RUN AND PASSED 2026-08-07 04:5x ET

Every item on the pre-meeting list below was executed against live state this
morning. Results (the "what must be true before you decide" set):

| Check | Result |
|---|---|
| Broker: dx account (`/etc/sibyl/alpaca-dx.env`) option positions | **zero** ✓ |
| 8 strat@ arms inactive/disabled | `sibyl-strat@.service` **disabled**; clock `arms_down.active = []` ✓ |
| Options-writer clock (g) | **11/11 sleeves dead**, `trades_recent: false` ✓ |
| `data/dx_manual_closes.jsonl` both operator_flatten entries | ⚠️ still `fill_pending: true` — see below |

**The one gap is bookkeeping, not position risk.** Both 2026-08-01 orphan-put
close orders still carry `fill_pending: true` in the JSONL, but the broker
reports zero positions, so they filled and the record was never updated. The
ledger under-claims reality; nothing is unflattened. Fix the record, don't
re-flatten. (Same lesson as the deploy-postcondition work: verify the
TRANSACTION, not just the intent.)

## The M2 clock, as of this morning — the argument in one row

`load_release_clocks()` (ADR-026) reports for the M2 control:

```
m2: rows=6  last_date=2026-07-16  frozen_bdays=16
    max_member_rows=21  max_member_stem=ocaml_calendar_spread
```

**6 control rows vs 21 in the largest member, frozen 16 business days.** The
control stopped accruing while members kept going — that is the structural
unreachability of §8's M2 criterion stated as a measurement, not an argument.

## Panel input (2026-08-06, 7 legs, all returned)

Asked to choose R1 (full dx rebuild, ~2–4 solo weeks) vs R2 (retire the OCaml
execution arms, keep the Greeks library):

**R2: 7. R1: 0. Unanimous.** Representative reasoning —
- Grok: *"It is not a trader with bugs; it is a non-trader with a kill latch"*
  (the checkpoint's `total_orders` is 0 across its lifetime).
- GLM: *"The debt list is not implementation debt — it's design debt… These
  aren't bugs to patch; they're missing foundations."*
- Kimi: R1 *"re-buys that same failure surface with the same author and no new
  reviewer"*, and lands mid/after the 2026-08-19 pre-registered look, whereas R2
  is compatible by construction.

Every leg that priced R1 honestly landed **above** the memo's 2–4 weeks
(13–20 solo-days of gated work, plus a multi-week soak spanning an expiry
Friday). Unanimous keep-list: the pricing/Greeks library (BS/SVI/SABR/Heston)
and analytical hedger, retained as a **stateless math oracle** — and, per Kimi,
as a **test oracle** for a Python executor (port the small wheel-needed surface
and diff-test against the OCaml).

## Unrelated but time-critical: the M4 clock is nearly ripe

```
m4: n_used=97 / n_target=100  delta=0.0114  bound=0.01  verdict=INSUFFICIENT_N
```

MLB live-secondary look-1 is **three settlements** from its first verdict. Not
part of this decision — but it is the campaign's first real measurement verdict
and it lands in days, so do not let an options-termination sweep disturb the
MLB settlement path.

## Why M2 is structurally unreachable (unchanged since 08-01)

- `control_1n` froze 07-16 because `ocaml_butterfly`'s NAV went **negative**
  (−$6.6k → −$9.1k) and `returns_writer.py` correctly refuses returns on a ≤0 base.
  No honest reconstruction exists; family membership is prereg-frozen ⇒ M2 cannot
  be met on this campaign, ever.
- Root-root cause: **$10k sleeve base vs $100k-account engine sizing** (the
  "357.9% drawdown" is arithmetically honest against a fictional denominator).
- Both traded sleeves unmarkable since 08-01 (contracts expired 07-31; intrinsic
  settlement not implemented in dx).

## What changed since 08-01 (this week's evidence)

- **The kill-path works now** (#1704, live-verified 08-05 18:16): family-sized
  board, per-arm isolation, `KILL RECOMMENDED` fired for exactly the two damaged
  arms — butterfly (357.9% of base) and gamma_scalp (670.7%) — observe-only,
  operator-gated, with the other 8 sleeves processed. The #1617 board-cap abort is
  gone. A future campaign's kill criteria are enforceable from day one.
- **Options measurement is honestly zero, loudly**: `model_performance_series`
  domain=options has 0 rows because 8 dormant sleeves have flat NAV (PSR gate
  correctly refuses zero-signal series) and the 2 sleeves with signal are
  kill-withheld. The ADR-026 clock (g) keeps it visible daily.
- **8 dx arms remain stopped + DISABLED** (SIGKILL drop-in; flatten bug can't run).
  The 2 orphan AAPL puts were closed via resting GTC limits (08-03 fills —
  broker-verify PA3XOZNPY2Y4 shows zero positions before Friday).

## The decision menu (from the 08-01 panel, updated)

**R1 — terminate + full dx rebuild** (board #6→#7→#47→#49): ~2–4 solo OCaml weeks.
Cleanest reseal; costs the most calendar. v1.1/M1 slide mechanical-not-calendar;
Aug-19 becomes a non-event for options.

**R2 — terminate + subtract dx** (retire the OCaml execution arms; keep the Greeks
library + analytical hedger): fastest to a clean board; loses the dx-paper
strategies as challengers until rebuilt.

**R3 — Path M revival** (only if re-ratified): requires a mechanical revive-or-§8
date, intrinsic settlement implemented, and re-based sleeve denominators
($100k-consistent). The 08-01 panel considered this dominated; nothing this week
strengthens it — the kill artifacts formalize how damaged the two live arms were.

## Recommendation

R1 vs R2 is a calendar-vs-capability call that is yours; the evidence-side inputs
are all green for either terminate variant. Whichever is chosen: (1) §8-terminate
entries in the campaign ledger with the kill-board artifact attached, (2) keep the
arms DISABLED until the chosen chain ships, (3) new campaign preregisters
denominators that match the engine's sizing account, (4) intrinsic settlement is a
D0 requirement for any future options campaign (unmarkable sleeves were the second
wall, independent of the NAV bug).

## Pre-meeting verifications (ALREADY RUN — see the results table at the top)

1. Broker: PA3XOZNPY2Y4 zero option positions (orphan-put closes settled).
2. `systemctl --user list-units 'sibyl-strat@*'` — all 8 arms inactive/disabled.
3. The 08-08 09:00 digest's options-writer clock (g) and arms-down assertion lines.
4. `data/dx_manual_closes.jsonl` — both operator_flatten:2026-08-01 entries marked filled.
