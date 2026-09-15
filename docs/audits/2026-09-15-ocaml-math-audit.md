# Sibyl-DX mathematical audit — 2026-09-15

## Scope and method

Reviewed OCaml pricing, volatility surfaces, portfolio/accounting, hedging,
risk statistics, and execution mathematics. The initial source snapshot was
`233af9fd9ba87e28c12ded84d783bde53f34a8e5`; the fix branches start at refreshed
`origin/main`, `4213fe4cde18738060cc66292bddfc8ff9658751`. Those commits have
identical `ocaml/` content. This is a source and numerical audit, not an
inspection of deployed binaries or a certification of trading profitability.

Independent reviewers covered pricing, strategy/accounting, and risk/execution;
the controller reviewed surfaces and cross-module units. Confirmed corrections
have regressions run against the real OCaml libraries before and after the
change. Tests use analytic limits, finite differences, accounting identities,
and hand-computed examples. Agreement with a second implementation alone is
insufficient when the two implementations share a formula or reference vector.

Four independent draft changes cover:

1. Pricing: Heston/Bates quadrature, rough-Heston characteristic function,
   American call limits, higher-order Greek, jump-variance and cashflow math.
2. Accounting: multipliers, reversal basis, marked NAV, signed Greeks and hedge
   quantities, including simulator and ordinary trader paths.
3. Risk/execution: GPD/POT algebra, execution-slice conservation, BVC normal CDF,
   fixed-volume buckets and stress time direction.
4. Surfaces: this change, detailed below.

Companion evidence is recorded in `2026-09-15-dx-pricing-math.md`,
`2026-09-15-dx-accounting-math.md`, and `2026-09-15-dx-risk-math.md` in this
directory on their respective draft branches. The drafts are independent;
none changes deployment state or merges into main.

## Corrected surface findings

| Priority | Location | Reproduction and correction |
|---|---|---|
| P2, library path | `ocaml/lib/pricing/local_vol.ml:local_vol` | The squared term already includes `k²w'²/(4w²)`, but the next term adds it again. For SVI `(a,b,rho,m,sigma)=(.04,.2,-.5,0,.1)`, `k=-.3,T=.5`, old local vol is `.787876`; analytic density gives `.908435`. Remove the duplicate term. A separate fixture has positive variance but density `g=-.178681`; the old function returns a volatility rather than rejecting it. |
| P2, kernel and strategy paths | `ocaml/lib/pricing/vol_surface.ml:interpolate_vol` | Negative variance is clipped to zero and returned as `Some 0`; NaN can be returned as `Some NaN`. Respect the documented absence result for negative/nonfinite variance, maturity and output. Zero finite variance remains valid. The RPC error now describes these input conditions. |
| P1, calibration acceptance | `ocaml/lib/pricing/vol_surface.ml:fit` | Six same-strike quotes alternating total variance `.005` and `.125` cannot fit within 15%: even the optimum has RMSE `.06` and mean `.065`, or 92.3% relative error. `MSE/mean=.0554` incorrectly passes the old `.15` bar. Use `sqrt(MSE)/mean`, reject invalid observations, and check the same relative inconsistency at three variance scales. |
| P1, mispricing selection | `ocaml/lib/trading/live_surface.ml:calibrate_underlying` | The numerator used an IV difference; the denominator is the RMSE of total variance. Normalize the total-variance residual with that RMSE. A noisy seven-strike same-expiry chain now has mean squared normalized residual exactly one; the prior mixed-unit scores fail that identity. Positive still means rich and negative cheap. These are normalized fit residuals, not calibrated Gaussian tail probabilities. |
| P1, calibration time inputs | `ocaml/lib/trading/live_surface.ml:effective_iv` | A published IV bypasses maturity validation. An expired/unparseable contract can subsequently receive a fictional 30-day maturity in calibration. Validate positive known maturity before accepting published IV. Yesterday and an invalid date both reproduce the prior acceptance and now return `None`. |

The local-volatility denominator follows Gatheral and Jacquier's density
factor, equation (2.1), and agrees algebraically with QuantLib's expanded
Dupire denominator. Sources: [Gatheral and Jacquier](https://arxiv.org/pdf/1204.0646),
[QuantLib LocalVolSurface](https://github.com/lballabio/QuantLib/blob/master/ql/termstructures/volatility/equityfx/localvolsurface.cpp).

## Verification

- Eight new surface regression cases: the first seven failed on the original
  implementation, and the published-expiry case failed before its correction.
- All eight now pass; the affected SVI fit/vector, live-surface, ES-surface,
  Festina writer, vol-arb and kernel-handler suites also pass: **105 tests**.
- Combined verification of all four fix branches: **1,583 OCaml tests across
  120 suites passed**, and the kernel binary built successfully. **67 Python
  pricing/RPC tests passed** against that binary, covering Heston, Bates,
  rough Heston, SVI, ordinary pricing and Unix-socket transport. Socket tests
  required execution outside the sandbox's bind restriction.
- `just pre-push` passed lint, formatting and the preceding configuration and
  consistency checks, then failed documentation coverage for the unrelated
  `src/sibyl/domains/nfl/season_week.py`. The same check fails on the untouched
  main checkout; it is not a regression introduced by these branches.
- Untouched baseline: 116 suites / 1,535 tests passed inside the sandbox. The
  remaining three notification tests passed outside the sandbox; their first
  run failed because the sandbox prohibited binding a local Unix socket.
- The local toolchain needs the Command Line Tools developer directory and
  current Homebrew library paths. These are per-command environment settings;
  no machine configuration was changed.

```sh
cd ocaml
DEVELOPER_DIR=/Library/Developer/CommandLineTools \
LIBRARY_PATH=/opt/homebrew/opt/openssl@3/lib:/opt/homebrew/opt/libffi/lib \
dune exec -j 2 test/test_surface_math_audit.exe
```

## Important remaining findings

These issues are recorded separately from the corrected formulas. They need
changes to state, interfaces, or model semantics before the affected outputs
can be relied on.

- **P1 — a single SVI slice is used as a maturity surface.**
  `Live_surface.calibrate_underlying` pools every expiry into one `w(k)`.
  `Es_surface.atm_vol_at_term` and Festina readers then reuse that same total
  variance at arbitrary maturities. For fixed parameters this forces
  `IV(30d)/IV(90d)=sqrt(3)`, even if the market's volatility term structure is
  flat. Correct relative-fit rejection can make more such pooled fits return
  no surface; it does not create the missing per-expiry calibration. Consumers
  need an explicit maturity-indexed surface and variance interpolation.
- **P1 — portfolio coordinator mixes raw and dollar Greeks.** Its aggregate,
  incoming-signal risk and auto-hedge calculations use different units. The
  accounting companion records a 600-share exposure hedged with six shares.
  A per-underlying risk representation is needed to normalize this correctly.
- **P1 — fractional-strike keys collide.** The instrument string drops strike
  cents. `$100` and `$100.50` options can merge into one portfolio entry.
  Stable identity and legacy persisted/display strings need separate treatment.
- **CVaR check is wired but its return producer is absent.** There are no
  runtime `Cvar_gate.update` calls. Formula corrections do not populate its
  history or establish statistical adequacy; the risk companion records the
  cold-start, tail-sample and sampling-policy limitations.
- **Advanced exotic and learned-hedger semantics remain incomplete.** The
  pricing/accounting companions distinguish dormant path-dependent payoff and
  American exercise defects from corrected formulas. The learned hedge
  target's units require a separate training-to-execution review.
- **Unavailable Greeks still become zero.** The accounting fix prevents
  clipping valid high gamma, but the existing missing-pricing fallback needs
  an explicit unavailable state to prevent unknown exposure being read as zero.
- **Local-volatility time slope is still an approximation.** `dw/dT=w/T`
  assumes a locally flat implied-volatility term structure. The signature
  contains only one maturity slice, so it cannot estimate the actual time
  derivative. It also follows the repository's spot-log-moneyness convention;
  forward-moneyness/rate handling needs a consistent surface contract.

Other coverage limits include malformed-input conditioning across every
public helper, model calibration identifiability, historical performance,
market-data completeness, live accounting reconciliation and deployment state.

## Documentation drift noticed

`AGENTS.md` describes PR #1205 as merged in its strategic summary and still
in flight in the monitoring module row. Its generated size/test statistics
and `ocaml/README.md` test count also predate this snapshot. These unrelated
claims were flagged rather than manually rewriting generated statistics in
a numerical-fix branch.
