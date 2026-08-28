# The crypto bracket forecast has no model in it

**2026-08-28. Traced from the parity probe's CRITICAL to the code and back to
the ledger. Zero model calls.**

The newly-scheduled doctor digest raised, unprompted:

    CRITICAL parity — crypto: two identities emit numerically identical forecasts
      crypto_20260704_1900 v0  vs  crypto_v16b v0
      n_pairs = 5000   max_abs_delta_prob = 3.108e-06   p50_abs_delta_prob = 0.0

Two different model identities produce the same numbers. This traces why.

## The evidence chain

1. **The bracket probability is closed-form.**
   `domains/crypto/event_ladder.py::lognormal_p_above(spot, vol, tte, rate)` is
   Black-Scholes `N(d2)`. Its inputs are four scalars. **No model is a
   parameter of it.**

2. **Volatility is a hardcoded constant.** `model.py:278` —
   `DEFAULT_BTC_VOL = 0.65`, `DEFAULT_ETH_VOL = 0.75`, `DEFAULT_RISK_FREE = 0.045`.
   A `set_volatility` method exists at `model.py:880`, and **it has ZERO callers
   in `src/` or `scripts/`.** Nothing in production ever moves it.

3. **Spot IS live** — synced from `context["spot_price"]` at predict time
   (`model.py:1203-1212`). It is the one genuinely varying input.

4. **The only learned density is off.** `density_v18.py` (`V18Density`) is
   flag-gated on `SIBYL_CRYPTO_V18_DENSITY`, default OFF, fail-closed to
   "EXACTLY `lognormal_p_above`, byte-identical to today" (`model.py:345`).

5. **No features are recorded.** `feature_snapshot` is NULL on **all 1,850,697**
   settled crypto ledger rows. A model-driven prediction would have them; there
   is nothing to snapshot.

## What the crypto forecast therefore is

    P(bracket) = N(d2)  from  (live spot, CONSTANT 0.65 vol, tte, constant rate)

A deterministic closed-form function of the spot price and the clock. The
registry serves `crypto_v16b`; the bracket path never consults it.

This is the **#35 vacuity caveat** already recorded in CLAUDE.md, now confirmed
end-to-end with its mechanism rather than carried as a note.

## Four consequences

1. **The 1,590 "healthy" crypto scoreboard rows measure a formula, not a model.**
   Their RPS is the RPS of Black-Scholes with a frozen vol.

2. **Shadow-vs-production is structurally vacuous.** Any two identities agree to
   3e-06 because neither is consulted. A paired comparator on this path can only
   measure floating-point noise.

3. **There is nothing to promote.** An order-path consumer for
   `shadow_production` — the change a 7/7 panel called the highest-value month
   of work — would wire a label that selects between identical formulas. That is
   not an actuation gap; it is an actuation gap with nothing behind it.

4. **The fee-floor residue is the FORMULA's, not a model's.** Whatever edge sits
   in the 44-day P&L comes from a frozen 65% vol meeting the market's implied
   vol, not from forecast skill. `crypto_v16b`'s quoted 84.49% holdout accuracy
   describes a different prediction task (directional), not these brackets.

## The next check, not yet done

**What was BTC's realized annualised vol over the window, against the frozen
0.65?** If realized vol was materially below 65%, the ladder systematically
overprices the tails — and a negative median day with one enormous winner is
exactly what a standing short-tail bias looks like when vol finally spikes. That
would be a structural exposure taken by accident rather than an edge, and it is
worth knowing before any capital is wired.

## What this does NOT say

It does not say the crypto pipeline is worthless. Spot ingestion, bracket
geometry, settlement and the ledger all work at scale — 1,848,745 settled rows
is real plumbing. It says the *forecast* has no learned component, so every
measurement layered on top of it is measuring Black-Scholes.
