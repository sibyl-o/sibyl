# The producer rebuild — and the first E2E-proven fill (2026-08-17)

## Why the rebuild exists

`dx-paper` never worked. Measured, not recalled:

- **Complete trading history of the system:** 163 fills, ALL between 2026-07-08
  and 2026-07-17, from exactly TWO arms (`gamma_scalp` 111, `butterfly` 52).
  Every other arm has **never placed an order**. Nothing traded for a month.
- Those two arms reached NAVs of **−$23,107** and **−$28,409** against a
  $10,000 base in 8 days, then were kill-executed.
- 8 arms show 29 rows each with a **lifetime NAV range of exactly 0**, pinned
  at the seeded base.
- `sibyl-strat@.service` — the per-arm mechanism ADR-023 Phase-4 specifies — is
  **disabled with ZERO instances ever started**, while `sibyl-strat-returns`
  and `sibyl-options-sleeves` are both enabled and running.

**One sentence: the measurement half was enabled and the production half never
was.** Full post-mortem + plan:
`docs/audits/2026-08-17-dx-paper-deep-dive-and-producer-plan.md`.

Panel (7 legs, high effort): unanimous that this is a DESIGN failure, not an
engine or language failure — no point in the system compares reality to intent.
6/7 say the per-arm-instance + shared-broker-account split IS the defect (one
equity number cannot host N independently-sizing processes). 5/7 say replace the
producer; Kimi dissents usefully — build the verification spine FIRST or a
rewrite yields a new, differently-unverified system.

## What now exists and is PROVEN

`src/sibyl/trading/sleeves/producer.py`:

- `max_order_notional_cents` — the sleeve base is the sizing authority.
  `min(sleeve_base, broker_equity) * cap`. Equity ABOVE the base is ignored (a
  sleeve cannot borrow the account's size); equity BELOW it does reduce. A
  non-positive base RAISES rather than returning 0.
- `assert_max_loss_within_sleeve` — runs IN THE ORDER PATH before submit,
  deliberately redundant with config validation because config was the only
  guard in July and config was wrong.
- `smoke_trade` — the admission test. Submits ONE minimal order, polls to a
  terminal state, returns evidence. A fill is the ONLY success; unresolved
  TIMES OUT; a broker exception is CAPTURED as a failed admission, never
  raised. Nothing resolves to success by default.

**E2E VERIFIED 2026-08-17 against the live Alpaca paper account:**
`ok=True, reason=filled, SPY260918C00850000, 1 contract, max_loss 1200c`.
First options fill since 2026-07-17, and the first ever sized against the
sleeve base rather than the shared account.

## THE LESSON worth carrying

The live run found a bug **19 green unit tests could not**. An Alpaca order has
TWO ids — the CLIENT id and the BROKER's — and `/v2/orders/{id}` accepts only
the broker's. The code polled the client id, so the order **FILLED while the
function reported `poll failed: Not found`**. Every test passed because the fake
broker returned ONE id for both fields.

*A fake that does not model the real API's shape cannot catch a bug about that
shape.* The fake now mints distinct ids and REFUSES the client id on poll.

## Operational notes discovered live

- The paper account holds 13 pre-existing positions including EQUITIES (ADBE,
  AMT, BAC, CNC) — this is the source of dx-paper's "2 unaccounted startup
  positions" kill-latch, which is **unresolvable by design** on a shared
  account.
- **Alpaca paper does not fill a marketable sell limit as expected**: a sell at
  9c against a 10c bid RESTED and never filled; it only filled resubmitted at
  1c. Buys filled instantly. The producer must handle this on exits.
- Smoke positions were closed at the operator's instruction — nothing untracked
  is left on the account. Net cost of the whole verification: **$3.01**.

## The remaining sequence (session tasks 8-12)

1. Wire `smoke_trade` as an admission GATE (no smoke pass ⇒ no accrual)
2. Attested NAV rows (no heartbeat ⇒ no row) + roster-vs-liveness join
3. One arm, five green sessions
4. Panel review the assembled system
5. Register Wave-3b with §9 amendment #2

**Standing operator instruction: nothing registers until the entire system is
built and verified E2E with panel review.**


## 2026-08-20 addendum — the arc CLOSED
P1–P5 all merged (P1 #1901, P2 #1903, P3 #1906 reconciler, P4 #1915 FakeAlpacaBroker, P5 #1917 typed `broker_seam` + conformance bridge + mypy_path fix). The reconciler's first live run recovered the 08-19 fill as the campaign's first VERIFIED fill; streak 3-green/2-fills, 5-green gate completes Mon 08-24 earliest. The two-ID bug class is now pinned at three layers (real client, shared fake, typed seam). Deferred follow-ups: issue #1919. (Same day, separately: the RSI canary returned its binding HALT — `mem:systems/rsi_canary_binding_halt_2026-08-20`.)
