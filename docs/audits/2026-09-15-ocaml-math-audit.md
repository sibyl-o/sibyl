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
| P1, calibration acceptance | `ocaml/lib/pricing/vol_surface.ml:fit` | Six same-strike quotes alternating total variance `.005` and `.125` cannot fit within 15%: even the optimum has RMSE `.06` and mean `.065`, or 92.3% relative error. `MSE/mean=.0554` incorrectly passes the old `.15` bar. Use `sqrt(MSE)/mean` and check the same relative inconsistency at three variance scales. The bar is pinned from both sides by a paired-quote chain whose best attainable relative RMSE is exactly computable (14% must fit, 16% must not). Invalid observations (`iv = 0`, NaN strike or maturity) are DROPPED and six valid ones are required; the 2026-09-15 draft refused the whole surface on one such row, which the round-1 panel correctly flagged as a live outage mode. `fit_with_diagnostics` scores the same filtered set. (The pre-audit docstring said the bar was `0.1` while the code said `0.15`; the code's value stands.) |
| P1, mispricing selection | `ocaml/lib/trading/live_surface.ml:calibrate_underlying` | The numerator used an IV difference; the denominator is the RMSE of total variance. Normalize the total-variance residual with that RMSE. A noisy seven-strike same-expiry chain now has mean squared normalized residual exactly one; the prior mixed-unit scores fail that identity. That identity is sign-blind and blind to a constant maturity, so two further tests pin direction (every score carries `sign(market_iv - fitted_iv)`; the max-IV contract is rich, the min-IV contract cheap) and a two-expiry chain makes `tte` vary per contract. These are normalized fit residuals, not calibrated Gaussian tail probabilities. |
| P1, calibration time inputs | `ocaml/lib/trading/live_surface.ml:effective_iv` | A published IV bypasses maturity validation. An expired/unparseable contract can subsequently receive a fictional 30-day maturity in calibration. Validate positive known maturity before accepting published IV. Yesterday and an invalid date both reproduce the prior acceptance and now return `None`. |

The local-volatility denominator follows Gatheral and Jacquier's density
factor, equation (2.1), and agrees algebraically with QuantLib's expanded
Dupire denominator. Sources: [Gatheral and Jacquier](https://arxiv.org/pdf/1204.0646),
[QuantLib LocalVolSurface](https://github.com/lballabio/QuantLib/blob/master/ql/termstructures/volatility/equityfx/localvolsurface.cpp).

## Verification

- Eight new surface regression cases: the first seven failed on the original
  implementation, and the published-expiry case failed before its correction.
- Round-1 panel remediation (2026-09-21) added five cases, so the suite
  `test_surface_math_audit` has thirteen. Every case has a control: the
  mutation it exists to catch was applied, the suite observed red, and the
  tree restored. Measured on this branch, `dune exec test/test_surface_math_audit.exe`:

  | Mutation applied | Killed by | Observed failure |
  |---|---|---|
  | z-score numerator negated (`fitted_iv² - iv²`) | mispricing score direction; across expiries | `AUDIT0: sign(zscore) = sign(market_iv - fitted_iv)` Expected true, Received false (mean-square test stayed green) |
  | z-score `tte` replaced by `30.0 /. 365.0` | mispricing scores across expiries | `dimensionless residual normalization` Expected 1, Received 0.545065 (both single-expiry tests stayed green) |
  | `max_relative_rmse` 0.15 → 0.50 | fit bar pinned from both sides | `best attainable 16% relative RMSE is rejected` Expected true, Received false |
  | `max_relative_rmse` 0.15 → 0.80 | same | same |
  | `max_relative_rmse` 0.15 → 0.10 | same | `achieved 0.1400 below the bar` Expected true, Received false |
  | validity filter reverted to all-or-nothing `for_all` | one junk row does not veto | `one junk row refused the whole surface` |
  | `min_fit_points` 6 → 5 | same | `five valid rows plus one junk row do not fit` Expected true, Received false |
  | `fit_with_diagnostics` filter removed | same | `diagnostics ignore the junk row` Expected 3.16751e-08, Received 0.000249374 |
  | relative RMSE reverted to MSE/mean_w | relative fit error; fit bar pinned | `inconsistent quotes rejected at every scale` Expected true, Received false |
  | `interpolate_vol` `w < 0` → `w <= 0` | zero SVI variance is valid | `zero variance was rejected` |

- All thirteen pass on the restored tree; the full OCaml suite on this
  branch: **118 suites, 1,617 tests, no failures** (`dune test`, macOS,
  2026-09-21). The counts below are from the 2026-09-15 combined run and
  are retained as history:
- **Later rounds (2026-09-22/23).** The non-finite-gate case made fourteen.
  The 2026-09-23 panel round and the author's own sweep added three, so the
  suite now has **seventeen**, each killing a mutation that survived before:

  | Mutation applied | Killed by |
  |---|---|
  | `interpolate_vol` final `is_finite iv` deleted (w / subnormal tte = +inf) | overflowed IV is absent |
  | `is_valid_point` `w > 0.0` → `w >= 0.0`, or deleted (iv = 1e-200 underflows w to 0) | underflowed variance is not an observation |
  | `usable_contracts` bid filter deleted, or `<=` → `<` | unquoted contract neither fitted nor scored |

  Five finiteness checks are REDUNDANT and survive by construction, not by
  omission; each names the reason in its comment: `is_finite relative_rmse`
  and `is_finite p.rho` (`accepts_candidate`), `is_finite log_moneyness`
  (`interpolate_vol`), `is_finite p.iv` and `is_finite p.tte_years`
  (`is_valid_point`). One survivor is a decision: the z-score denominator
  guard `std > 1e-8` → `1e-9` (the outward move is caught). Full suite at
  that point: **120 suites, 1,671 tests, no failures** (`dune test --force`,
  macOS, 2026-09-23).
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

## Fit-gate production impact (measured 2026-09-21)

Changing the acceptance metric from `MSE / mean_w` to `RMSE / mean_w` at the
same constant tightens a live gate: at mean total variance `0.0225` the old
form accepted relative RMSE up to ~258%, the new form 15%. The round-1 panel
asked how many production calibrations newly return no surface.

**Basis.** Real option chains, not the production feed and not synthetic:
gmk was unreachable (both SSH aliases timed out) and Alpaca refused the
local key (`401 unauthorized` on every ticker), so 294 of the 304
`configs/festina_universe.txt` names were fetched from Public.com (real-time
OPRA quotes with inline IV, via the repo's `PublicClient`) at
2026-09-21 18:21-18:26 UTC, market open, and converted to the IPC
`options_chain.json` schema with the producer's own rules mirrored
(`scripts/options_chain_service.py`: expiries in today+21..45 days, puts
and calls, rows without a bid dropped): 53,692 contracts. Ten tickers
failed at the expirations call. Each chain was replayed through the real
`Live_surface.calibrate_underlying` and scored with `Vol_surface.fit_candidate`
by `ocaml/tools/svi_gate_replay.ml` (replica-vs-code mismatches: 0). Two
IV paths were run: the published IV as production uses it when the feed
carries one, and `iv = 0` so that `effective_iv` inverts from the mid, the
path a greeks-less feed takes. Two known differences from production
remain: the Alpaca producer additionally keeps only the first 50 puts and
50 calls per ticker (order unspecified), and `src/sibyl/execution/csp_executor/public_ports.py`
records (2026-06-30) that the Alpaca paper feed returned `bid = 0 / iv = 0`
for every contract, in which case the production file holds no fittable
chain and this gate never fires for equities at all. Neither could be
verified from here.

**Result** (accepted / fittable underlyings; the old predicate accepted every
row in every variant, including relative RMSE of 113%):

| Input | published IV | inverted IV | median rel. RMSE |
|---|---|---|---|
| Production-shaped: 21-45d window, puts+calls, all strikes | 65 / 294 (22%) | 40 / 294 (14%) | 0.238 |
| nearest expiry only | 87 / 294 | — | 0.216 |
| \|ln K/S\| ≤ 0.15, all window expiries | 50 / 290 | — | 0.245 |
| nearest expiry, OTM side only | 182 / 281 (65%) | — | 0.112 |
| Deribit BTC/ETH, all 11 expiries pooled (the `vol_arb` shape) | 0 / 2 (rel 0.91, 1.00) | 0 / 2 (0.80, 0.86) | — |
| Deribit BTC/ETH, single 21-45d expiry | 2 / 2 (0.049, 0.014) | 2 / 2 (0.029, 0.057) | — |

Bar-versus-acceptance on the production-shaped input (published IV):
0.10 → 21/294, 0.15 → 65, 0.20 → 103, 0.30 → 209, 0.50 → 285.

**The bar stays at 0.15, and this is the defence.** Round 1 asked for the
measurement; round 2 correctly pointed out that publishing a sweep is not the
same as defending a number, and that the PR's own data can be read against 0.15
— median relative RMSE on the production shape is 0.238, so the bar rejects the
*median* chain. The panel split three ways on it. The decision, stated so it can
be argued with rather than inferred:

1. **The old predicate was not a gate.** `MSE / mean_w <= 0.15` accepted
   **294 of 294**, including a chain at 113% relative RMSE. At mean total
   variance 0.0225 it admitted relative RMSE up to ~258%. There is no reading
   under which that number was doing work, so "22% is a big drop" is a
   comparison against nothing.
2. **No constant restores coverage, because the rejection is not marginal.**
   The median chain misses a single-slice SVI by ~24% of mean total variance.
   0.30 accepts 209/294 while admitting fits off by a third of mean w; 0.50
   accepts 285 and is the old non-gate in dimensionless costume. The choice is
   not "where to put the line" but "what the gate means": either it says *this
   surface explains its quotes*, or it says *the universe stays populated*.
3. **The rejection is model misspecification, not data junk, and the data says
   which.** The same universe accepts at 65% when restricted to the nearest
   expiry, OTM side (median 0.112), and Deribit BTC/ETH goes 0/2 pooled across
   11 expiries (0.91, 1.00) but 2/2 on a single 21-45d expiry (0.049, 0.014).
   That contrast is the tell: one SVI slice cannot describe a chain pooled
   across a month of expiries, which is what `calibrate_underlying` hands it.
   Raising the bar would buy coverage by accepting fits we have measured to be
   wrong; the fix is a per-expiry fit or eSSVI, which is a separate change.
4. **The blast radius of rejecting is bounded and the blast radius of accepting
   is not.** No surface means no vol-arb signal for that name. A bad surface
   means every downstream mispricing z-score for that name is divided by an
   RMSE that does not describe the quotes. The system is 99% paper and no domain
   is live-routed, so the cost of the first is research coverage and the cost of
   the second is silently wrong research.

**The constant will not be raised to chase coverage.** If it moves, it should
move because a per-expiry decomposition shows single-slice fits clustering
somewhere else — which is the measurement this audit does NOT have, and is named
here as the follow-up rather than implied to be done.

**One limit on all of the above.** The basis is Public.com chains reshaped to
the producer's rules, not the production feed, because gmk was unreachable and
Alpaca returned 401. `csp_executor/public_ports.py` records (2026-06-30) that
the Alpaca paper feed returned `bid = 0 / iv = 0` for every contract; if that is
still true, the production `options_chain.json` holds no fittable chain and this
gate never fires for equities at all. That was not verifiable from here, and it
is the one fact that would change the reading of every number above.

**What the residual is.** An independent scipy least-squares SVI fit
(five starts) on the same points reaches relative RMSE within 1.0-1.2x of
the OCaml Nelder-Mead result on 25 of 28 checked chain/subset pairs (14
tickers, full window and nearest-expiry ATM band; the three outliers are
1.32, 1.37 and 2.35 on chains of 48, 24 and 46 points), so the residual is
the data, not the optimizer. On the nearest expiry the put and call IV at the same strike
disagree by a median 5-24% (p90 15-47%) and in-the-money IVs run 1.5-2x
the out-of-the-money ones (e.g. NVDA ITM median 0.82 vs OTM 0.39), which no
single `w(k)` can fit; pooling three expiries adds the term-structure
error the P1 finding below describes. The surfaces the new gate rejects
mis-state total variance by 20-40% RMSE; the old gate accepted them.

**Decision left to the operator.** Keeping `0.15` fails closed: roughly
four in five equity names and every pooled crypto chain stop producing a
surface until the input is conditioned (OTM side only, one slice per
expiry — the P1 finding). Raising the bar to `0.50` restores ~97%
acceptance of surfaces carrying that error. This change keeps `0.15` and
records the measurement; it does not choose. Re-run on the live file with
`cd ocaml && dune exec tools/svi_gate_replay.exe -- /tmp/sibyl-dx`.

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
