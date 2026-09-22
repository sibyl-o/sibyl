# OCaml risk and execution math audit — 2026-09-15

Audited `233af9fd9ba87e28c12ded84d783bde53f34a8e5`; implementation branch starts
at `4213fe4cd` (no intervening OCaml diff). Scope: risk math, execution
schedulers/impact models, volatility regimes, and backtest result math.
No deploy, trading, merge, or runtime CVaR wiring is part of this change.

## Corrected defects

All numbers below were reproduced by compiling exact source copies with OCaml,
and the regression tests were run against the worktree's actual libraries.

| Priority | Location | Before | Correction and reachability |
|---|---|---|---|
| P1 | `ocaml/lib/trading/almgren_chriss.ml:schedule` | TWAP limit, Q=16,N=10 produces `[2,2,2,2,2,2,2,2,2,-2]`: 18 executed before a negative final slice. | Round cumulative execution and difference successive totals. Slices stay nonnegative and conserve Q. `Trader.schedule_slices` selects AC by default and queues the quantities. Q16 exceeds the default slicing threshold 10. |
| P1 | `ocaml/lib/risk/vpin.ml:update` | A 250-buy trade with bucket size 100 completes only one bucket; 50 subsequent sells remain pending. Latest-two-bucket VPIN stays1. | Split classified volume at every boundary and preserve the remainder. Correct last two buckets are all-buy and balanced: VPIN 0.5. `Trader.run_strategy_cycle` feeds own fills into this estimator when enabled. |
| P2 | `ocaml/lib/risk/vpin.ml:Bvc.erfc` | With sigma 1 and V100, dp 0 gives buys 0.00000005/sells 99.99999995; dp 3 gives buys 50.1349967. | The polynomial already yields erfc; remove the erroneous subtraction from 1. Expected buy fractions are Phi(0)=0.5 and Phi(3)=0.998650101968. BVC is an exposed library mode; main currently constructs default Tick mode. |
| P2 | `ocaml/lib/risk/cvar_gate.ml:fit_gpd` | Exceedances `[1,1,1,1,11]` have mean 3 and variance 16, but xi=-0.21875. | xi=(1-mean²/variance)/2=+0.21875. Scale 2.34375 then recovers mean 3. Comments now identify method-of-moments accurately; no MLE or Newton iteration existed. |
| P2 | `ocaml/lib/risk/cvar_gate.ml:var_gpd` | xi 0, scale 0.01, u 0.02, n 100, k 10, confidence 0.95 gives VaR 0.072983174. | Tail survival conditional on crossing u is `(1-confidence)/(k/n)`, so VaR=0.02+0.01log2=0.026931472. Regression checks unconditional survival and VaR at u for xi 0,+0.2,-0.2. CVaR gate has a reachable check path but no runtime return producer; see below. |
| P2 | `ocaml/lib/risk/stress_scenarios.ml:price_under_scenario` | The configured `1-Day Theta` shift=-1 adds a day. ATM S=K 100, vol 0.2, rate 0, 30-day long call gains 4 cents (228→232, per-share cents). | Add the signed shift to remaining time: reprice at 29 days, and verify opposite short/long P&L. No runtime caller found for this helper. |

## Tests and reproduction

`ocaml/test/test_risk_math_invariants.ml` adds eight tests. The seven mathematical regressions failed on
unmodified source and passed after the fixes. An eighth regression rejects a nonpositive bucket size to
prevent a non-progressing split loop; it also failed against the old source
and passed with the guard. The schedule test checks 120
quantity/risk-aversion combinations. VPIN checks both overflow and invariance
to splitting a same-side trade into smaller messages. The time-shift reference
is an independently constructed 29-day Black-Scholes input.

Existing affected suites also pass: `test_cvar_gate` 15, `test_almgren_chriss` 10,
`test_vpin` 12, `test_algo_execution` 15, `test_gated` 15,
`test_trader_strategy` 34. Including the eight new cases: 109 passing tests.

On this Mac, use per-command environment settings (no global configuration
changes):

```sh
DEVELOPER_DIR=/Library/Developer/CommandLineTools \
LIBRARY_PATH=/opt/homebrew/opt/openssl@3/lib:/opt/homebrew/opt/libffi/lib \
PATH="$HOME/.opam/default/bin:$PATH" \
dune exec -j 2 --root ocaml test/test_risk_math_invariants.exe
```

Linker warnings mention retired Homebrew Cellar versions; current `opt` paths
resolve linking. The untouched full-suite baseline belongs to the parent audit.

## Remaining concerns and limits

These are deliberately not represented as fixed by this PR.

- **CVaR never receives runtime returns.** `main.ml` constructs the gate and
  `gated.ml:cvar` calls `check`, but the only `Cvar_gate.update` calls in the tree
  are tests and plans. Runtime state therefore remains `cold_start`. A separate
  change needs a defined daily portfolio-return source, sampling boundary,
  persistence, and restart semantics.
- **CVaR estimation support/cold-start policy.** Default 60-day window and 0.9
  threshold over negative days often yield fewer than five exceedances, causing
  `not_fitted` approval even after minimum observations. Positive days are
  dropped when choosing the threshold. MoM shape clamping can break its moment
  identity; degenerate scale, non-finite inputs, and requested confidence below
  the fitted threshold need a separate estimator/validation policy. Correcting
  the two algebra errors is not a statistical certification of this gate.
- **Portfolio Greeks clipping.** `Portfolio.position_greeks_of` requests
  validator clamping before aggregation. Valid ATM S=K 1, vol 0.2,30-day gamma is
  about 6.95/share; a 100-multiplier contract becomes gamma 10 after the 0.1 cap,
  instead of about 695, falsely passing a 50 gamma limit. Handed to the companion
  portfolio/accounting change; this PR does not edit that caller.
- **Reg-T naked-option floors** (`margin_estimation.ml`, no callers found).
  Actual OCaml: naked call S100,K120,premium1,q1 gives $1000 vs Cboe $1100;
  put S100,K80,premium1 gives $1000 vs $900. The floor omits premium and uses spot
  instead of strike for puts. The older `margin.ml` heuristic also omits the
  instrument multiplier; it is not a SPAN/TIMS implementation.
- **Stress contract units/expiry.** The stress helper accepts no multiplier:
  its `price*100*quantity` is cents for unit-sized contracts, and cannot value
  equity-option contracts with multiplier 100 without caller scaling. Its
  positive TTE floor still prevents actual expiry settlement. No caller found.
- **AC cost/variance helpers** (no callers found) use `eta*Q²/N` and
  `sigma²*Q²/N`, although holdings normalize horizon T=1 with tau=1/N. Under the
  documented continuous-impact convention, TWAP temporary cost is eta*Q²/T,
  and variance approaches sigma²*Q²*T/3 as N increases, rather than zero.
  These helpers need an explicit discrete/continuous impact and time contract.
- **Backtest Sharpe sampling.** `backtesting/result.ml:compute_sharpe` uses
  sqrt 252 regardless of timestamps, while `engine.ml` accepts arbitrary
  snapshot timelines. Same equity sequence yields identical reported annual
  Sharpe whether observations are seconds or days apart. Resampling or a
  declared observation frequency is required before using it for comparison.
- **Nonpositive equity kill-switch handling** intentionally ignores <=0 as a
  failed-fetch sentinel; actual insolvency cannot be distinguished. Any fix
  needs an explicit missing-balance representation in callers.
- **VPIN input meaning.** Own execution side/volume is not the market-wide
  aggressor stream required for a market toxicity estimate. Bucket arithmetic
  is now correct; feeding only own fills remains a separate measurement issue.
- **PIN helper** explicitly computes absolute *aggregate* buy-sell imbalance,
  not the mean absolute per-bucket imbalance defining VPIN. Opposite toxic
  buckets cancel. It should not be interpreted as a calibrated Easley PIN
  estimate without an explicit model decision.

## Reviewed without a confirmed formula defect

For finite, meaningful inputs: margin-gate interpolation and thresholds;
position-limit contract multipliers and integer headroom; CVaR-from-GPD
expected-shortfall identity; Kyle 2×2 ridge normal equations; propagator 3×3
Gaussian elimination and log-linear parameter mapping; tick-mode buy/sell
signs; TWAP integer conservation and positive-profile VWAP largest-remainder
allocation; flash-crash rolling-median ordering; slippage signed buy/sell
cents; vol-regime sample variance and ring ordering. This is formula review,
not exhaustive numeric-conditioning, malformed-input, or live-deployment QA.
Slippage BPS intentionally uses absolute magnitude per its API documentation.

## Primary references

- [NIST GPD CDF](https://itl.nist.gov/div898/software/dataplot/refman1/auxillar/cme.htm):
  `G(y)=1-(1+xi*y/sigma)^(-1/xi)`. Multiplying survival by observed k/n yields
  the POT quantile identity used by the regression. Integrating this density
  gives mean=sigma/(1-xi), variance=mean²/(1-2xi), hence the corrected MoM sign.
- [NIST DLMF 7.2.2](https://dlmf.nist.gov/7.2#E2): erfc(z)=1-erf(z), which
  distinguishes the polynomial's complement from the accidentally used erf.
- [Easley, López de Prado and O’Hara, From PIN to VPIN](https://www.quantresearch.org/From%20PIN%20to%20VPIN.pdf):
  volume-time sampling and normalized per-bucket absolute imbalance.
- [Cboe strategy-based margin](https://www.cboe.com/us/options/strategy_based_margin):
  uncovered-option premium and call-underlying/put-strike minimum requirements.
