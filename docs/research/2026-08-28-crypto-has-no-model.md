# The crypto bracket forecast has no model in it

> # ⚠ RETRACTED 2026-08-28 — THE FROZEN-VOL CLAIM IS FALSE
>
> **Production does NOT price the ladder at 0.65.** `model.py:1901` and `:2021`:
>
> ```python
> realized_vol = self._realized_vol_from_context(context)
> if realized_vol is not None:
>     vol = realized_vol                            # live 30d realised vol
> else:
>     vol = self._vols.get(asset, DEFAULT_BTC_VOL)  # 0.65 is only a FALLBACK
> ```
>
> Verified empirically rather than by reading: inverting production's OWN emitted
> probabilities gives **sigma median 0.3704** over 930 full-ladder fits and 973
> ATM single-leg inversions (fits are essentially exact lognormals, rmse 1.5e-5).
> It TRACKS realised vol — corr 0.82, jumping 0.348 -> 0.437 at the Aug-19/21
> break. Only 16 of 930 fits sit above 0.60. Production is within ~2% of the
> correct volatility.
>
> **How I got it wrong:** I grepped for callers of `set_volatility`, found none,
> and concluded the vol was frozen — one paragraph after establishing that SPOT
> is live through a context sync despite `set_spot_price` ALSO having zero
> callers. I applied the check to one input and not the other. A zero-caller
> grep proves a setter is unused; it does not prove the value is constant.
>
> **WITHDRAWN:** "frozen 0.65", "76% overstatement", "stale constant", "lottery
> ticket bought with a stale constant", and the entire vol-bias explanation of
> the P&L.
>
> **STANDS:** realised vol over the window really is ~0.36 (three estimators:
> 0.3692 close-to-close, 0.3643 Parkinson, 0.3581 from 5-minute bars, spread
> 3.1%) — production simply already uses it. And the parity CRITICAL is still
> real: two model identities DO emit identical forecasts, because the ladder is
> model-independent, not because it is parameter-free.
>
> **STILL UNEXPLAINED:** on the 16,151 YES-side rows the model says 38.5% where
> the market says 4.1% and 2.6% realises. With the vol correct, that gap needs a
> different cause — most likely selection, since the model takes YES precisely
> when its own estimate is anomalously high, so the trades it picks are its own
> errors. That is a hypothesis, not a finding, and it is not tested here.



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

---

# THE REALIZED-VOL CHECK — the frozen constant is 76% too high

**Measured 2026-08-28. Read-only. Zero model calls.**

## Realized vol is 37%, not 65%

BTC daily closes from `data/crypto/BTC_1d.parquet`, 2026-06-29 to 2026-08-28:

    n = 60 daily log returns    mean +0.004666    sd 0.019361
    annualised sqrt(365):  0.3699
    annualised sqrt(252):  0.3073
    FROZEN PRODUCTION VOL:  0.6500
    ratio realised / frozen: 0.569

**The ladder assumes 76% more volatility than actually occurred.** A too-wide
lognormal pushes probability mass out of the middle and into the tails, so every
far-from-money bracket is assigned far too high a probability.

## The consequence, measured directly

YES-side rows only (99.1% of rows are NO-side, so mixing them makes this
unreadable — the recorded price is the TRADED side, a NO entry costing
`100 - bid`, while `outcome` is relative to the contract):

    price      n     market   model  realised   model-market   market-realised
    0-10c   7,073      4.1     38.5      2.6         +34.5           +1.4
    10-20c  3,097     13.4     23.1     10.9          +9.7           +2.5
    20-30c    948     23.9     49.0     20.8         +25.2           +3.1
    30-40c    587     34.4     57.6     24.9         +23.2           +9.6

**In the largest bucket the model says 38.5% for events that occur 2.6% of the
time.** The market says 4.1% — calibrated to within 1.4 points where the model
is off by 36. The market is not the thing that is wrong here.

## This reconciles the two findings that looked contradictory

Earlier the same corpus showed the model BEATING the market on Brier (0.1996 vs
0.2558) while LOSING to a constant base-rate predictor (skill −0.0577). Both are
true, and the vol error explains why:

* 99.1% of brackets are NO-side and do not hit. Being confidently NO on those is
  easy, and it is where the entire Brier advantage comes from — which is exactly
  why a constant does it better.
* The model's only distinctive behaviour is TAIL OVERCONFIDENCE, and that
  behaviour is wrong by an order of magnitude.

## And it explains the P&L signature

44 days, mean +1,941c, median **−598c**, 13/44 profitable, one day = 43.7% of all
profit. That is the signature of a standing mispriced-tail exposure: most days
the tail does not hit and the position bleeds; occasionally it does and the
day is enormous.

**That is not an edge. It is a lottery ticket bought with a stale constant**, and
its positive 44-day sum is one draw, not a demonstrated expectation.

## What to do about it

`set_volatility` exists at `model.py:880` and has zero production callers.
Wiring realized or implied vol into it is a small change with a large effect —
but it changes what the system forecasts, so it must be measured, not assumed
to help. The honest sequence is: wire the vol, re-run this comparison, and only
then ask whether an order path is worth building.

**Do not wire capital to the current ladder.** It is not underpowered — it is
miscalibrated in a known direction by a known amount.
