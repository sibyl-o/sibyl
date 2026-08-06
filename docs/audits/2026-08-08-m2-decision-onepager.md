# M2 / §8-terminate decision — one-pager for 2026-08-08

> Prepared 2026-08-06. The 2026-08-01 panel voided the pre-evidence Path-M default;
> **Path R (§8-terminate the options campaign + fix dx properly, reseal
> prospectively) is the standing DEFAULT.** This conversation decides HOW, not
> whether. Full RCA: `docs/audits/2026-08-01-control1n-rca-and-m2-ruling.md`.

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

## Pre-meeting verifications (10 minutes, morning of 08-08)

1. Broker: PA3XOZNPY2Y4 zero option positions (orphan-put closes settled).
2. `systemctl --user list-units 'sibyl-strat@*'` — all 8 arms inactive/disabled.
3. The 08-08 09:00 digest's options-writer clock (g) and arms-down assertion lines.
4. `data/dx_manual_closes.jsonl` — both operator_flatten:2026-08-01 entries marked filled.
