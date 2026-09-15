# DX pricing mathematical audit — 2026-09-15

Audit baseline: `233af9fd9ba87e28c12ded84d783bde53f34a8e5`.
Implementation branch starts at `4213fe4cd`; there is no OCaml difference between these commits.
Prices below are dollars per underlying unit. The audit used the actual compiled OCaml libraries,
independent analytic limits, finite differences, and independent numerical integrations.
No live processes, allocations, or deployment configuration were changed.

## Corrected findings

Source locations in this section refer to the **audit baseline**, so they remain useful after refactoring.

| Priority | Location | Defect and observed counterexample | Correction |
|---|---|---|---|
| P1 | `ocaml/lib/pricing/rough_heston.ml:151` | Initial variance multiplies `D(T)` instead of `I^(1-alpha)D(T)`. With H=.1, v0=theta=.04, kappa=2, sigma=0, T=.01, u=1, actual CF was `.998704585525-.001293737823i`; exact deterministic variance gives `.999800000003-.000199960003i`. | Use `I^(1-alpha)D = integral F(D) ds`, while retaining `kappa*theta*integral D`. This follows directly from `D=I^alpha F(D)`. |
| P1 | `heston.ml:47`, `bates.ml:122`, `rough_heston.ml:171` | Ten GL weights rounded to zero before multiplication by `exp(u)`. Raw Lewis quadrature also has a short-expiry floor. ATM S=K=100, v0=theta=.04, kappa=2, sigma=.001, rho=r=0, T=.001: `.867052239721` versus BS limit `.252312831681`; T=.00001: `.842722295101` versus `.025231324800`. Full weights alone still give `.261345` at the latter tenor. | Full-precision weights and a shared BS control variate: integrate `phi_model-phi_BS`, add exact BS price. Heston/Bates/Rough share the integrator. Zero control variance retains its deterministic payoff limit. |
| P1 | `rough_heston.ml:105` | Explicit last-point correction becomes unstable at restored high-frequency nodes: normal parameters v0=theta=.04,kappa=2,sigma=.3,rho=-.7,H=.1,T=1,u=111 give NaN CF. | Solve the last-point Riccati quadratic implicitly using the cancellation-resistant root. Preserve exact zero solution at u=0 and u=-i. This remains a first-order endpoint product-integration scheme, not a full Adams method. |
| P2 | `american.ml:86`, `american.ml:100` | Rate cases are backwards for a non-dividend call. S=200,K=100,T=1,sigma=.2,r=-.05 returns `94.877935239`, below immediately exercisable intrinsic `100`. At S=K=100,sigma=2,r=.05,T=1 the artificial finite boundary adds `.483162207` to European `69.057469796`. | Nonnegative rates return exact European price and infinite boundary. Negative rates use CRR, 512→4096 steps, with convergence checking and explicit `Tree_not_converged`. Zero-volatility premium is made consistent with American minus European. |
| P2 | `black_scholes.ml:134` | Color has the sign of remaining maturity, inconsistent with elapsed-time Greeks, and an extra `2*r*T` term. At S=K=100,T=1,sigma=.2,r=.05 actual was `-3.141995371e-5`; elapsed-time finite difference is positive `2.883006088e-5` per 365.25-day year. | Differentiate gamma with respect to elapsed time; remove the erroneous term. Use the same 365.25-day basis as first-order theta. |
| P2 | `merton_jump.ml:81` | A `.001` variance floor manufactures volatility. Identity jumps (lambda=1, mean=vol_jump=0) with diffusion vol=.01 give `1.26151369772` versus exact BS `.398940618148`. | Remove the variance floor. Positive diffusion volatility is already validated. |
| P2 | `exotic.ml:208`, `exotic.ml:226` | Early cashflows are discounted backwards and then discounted again by the MC caller. A $1 payment at .5y, simulation horizon 1y, r=.1 gives `.860707976425` versus `.951229424501`. | Accrue cash from payment time to the simulation horizon, then apply the caller's single horizon discount. Apply the same cashflow convention in Anytime. |

The American RPC emits `critical_price: null` when the library has no finite boundary;
its direct result retains the infinity sentinel. A one-spot CRR evaluation does not
estimate an exercise boundary, so it also reports unavailable. Strict JSON serialization
is regression-tested. This is an intentional nullable transport-field change.

The Heston `price_kj` rotation multiplier was `exp(i*2*pi*integer)`, identically one.
The compatibility entry point now delegates to the same little-Heston-trap CF and corrected
integrator; no new speculative branch-tracking algorithm was introduced.

### Reachability

- Rough Heston prices and calibration feed `trading/vol_arb.ml:150,399`; Heston/Bates/Rough/American
  are exposed by `kernel/handlers.ml`. These are operational library/RPC surfaces, not a claim that
  the corresponding strategy is enabled or deployed.
- No production caller of `Exotic`, `Merton_jump`, or `second_order_greeks` was found in OCaml `lib/`
  or `bin/`. Their findings are library correctness issues with lower immediate deployment exposure.
- The Python `BAWPricer` still implements the legacy American approximation. OCaml intentionally
  no longer promises bug-for-bug American premium/boundary parity with it. The shared American fixture
  remains unchanged; the OCaml test uses its valid European BS value plus the exact non-dividend
  American equality. Python migration is follow-up work.

## Independent checks and regression pins

The three original Heston/Bates/Rough fixture `_comment` fields explicitly described their values
as frozen outputs of the OCaml engine. Those were regression pins, not independent oracles;
particularly, H→.5 makes the missing fractional-integral error disappear.

The shared JSON schema and `1e-9` regression tolerances are preserved. Prices/IVs were regenerated
only after adding independent checks. The files now explicitly distinguish pins from correctness
oracles. Python consumers of these files receive the same updated expectations.

### Heston/Bates independent quadrature

`ocaml/test/reference_fourier_prices.py` independently implements the analytic CF and integrates
Lewis's formula over `[0,infinity]` with SciPy adaptive quadrature, `epsabs=epsrel=1e-12`.
It does not call OCaml or reuse its 32-node quadrature. All eleven new Heston/Bates prices agree
within `8.4e-7`; selected values are enforced by new `test_pricing.ml` assertions at `1e-6`.

| Model / fixture row | Old pin | New pin | Independent adaptive reference |
|---|---:|---:|---:|
| Heston 0 | 4.538979373584 | 4.543239520022 | 4.543239790538 |
| Heston 1 | .879990623857 | .881227910804 | .881227913509 |
| Heston 2 | .728372560127 | .733348003305 | .733347790766 |
| Heston 3 | 2.495630294185 | 2.482495071362 | 2.482495643467 |
| Heston 4 | 12.791394538241 | 12.795421885682 | 12.795421885320 |
| Heston 5 | 23.192827112201 | 23.197156235348 | 23.197156314095 |
| Bates 0 | 5.065929042091 | 5.070686001699 | 5.070686139049 |
| Bates 1 | 1.523576570474 | 1.524140652324 | 1.524140695464 |
| Bates 2 | 1.476592010649 | 1.481199420797 | 1.481199421741 |
| Bates 3 | 14.316617300442 | 14.320630048231 | 14.320630048533 |
| Bates 4 | 2.920266781868 | 2.913236885890 | 2.913237721609 |

### Rough Heston independent solver

`ocaml/test/reference_rough_prices.py` uses a distinct fractional Adams predictor/corrector,
1000/2000 time steps and 64-node quadrature. It does not reuse the OCaml implicit endpoint scheme.
The independently converged prices differ from OCaml's default 200-step approximation by at most
`.00132` for the fixture grid. A new test checks the first three distinct strike/H cases at `.002`;
this is an explicit discretization allowance, not a relaxed existing regression tolerance.

| Rough fixture row | Old pin | New implicit200 pin | Adams1000 | Adams2000 |
|---|---:|---:|---:|---:|
| 0 | 5.357027858981 | 4.399455680658 | 4.399374420277 | 4.399377716025 |
| 1 | 1.327776697603 | .650575805241 | .651901565406 | .651895602174 |
| 2 | 1.327477162730 | .836275389778 | .835645259333 | .835646250061 |
| 3 | 9.450836153732 | 8.674565769314 | 8.674960637912 | 8.674961921517 |
| 4 | 3.766348296283 | 2.344240786817 | 2.343906185286 | 2.343910319096 |

A separate exact deterministic varying-variance check avoids the theta=v0 cancellation:
sigma=0,v0=.09,theta=.04,kappa=2,H=.1,T=.5 gives integrated variance
`theta*T+(v0-theta)*T*E_(.6,2)(-kappa*T^.6) = .03239652817162533`.
At r=.05,u=1 the CF is `.9838941096512591 + .00866019975865742i`.
The 200→800-step error decreases by more than half and the latter is below `5e-6`.
The Mittag-Leffler reference used a 140-term double-precision series.

## Confirmed findings left for follow-up

These are **not fixed by this branch**. Deterministic payoff counterexamples use the actual OCaml evaluator.

1. **P2 — Exotic path dependence discarded** (`exotic.ml:205`; `contract/combinator.ml:130,145,166`).
   `When` invokes the terminal-only payoff evaluator. On path `[100;130;110]`, dt=.5,r=0:
   up-and-out call K=100,H=120 pays **10 instead of 0**; Asian call averaging dates .5/1 pays
   **10 instead of 20**; lookback pays **0 instead of 20**. Observation dates are also discarded
   by the constructor, so merely switching the recursive evaluator is insufficient. Represent
   dated observations/barrier state explicitly and test hand-built crossing/receding paths.
2. **P2 — Anytime prices perfect foresight** (`exotic.ml:216`): it maximizes realized path payoff
   instead of an adapted stopping rule. Seed42, 2000 antithetic paths,252 steps,S=K=100,vol=.2,r=0:
   American MC **16.2006** versus European MC **8.10257**, although exact prices are equal.
   Use an optimal-stopping method (e.g. Longstaff–Schwartz) or explicitly reject unsupported Anytime.
3. **P2 — Exotic Greeks units/time** (`exotic.ml:502,513,521`): theta shortens the grid without
   moving contract expiry, making the contract never fire; the same vanilla experiment gives
   theta **-8.10257** (entire option price) rather than about **-.0109/day**. Vega/rho omit division
   by their .01 bumps and are about **100 times too small** relative to `Black_scholes.greeks`.
4. **P2 — Antithetic standard error** (`exotic.ml:428,477`): correlated mirror payoffs are treated
   as independent observations. Compute the sample variance of pair averages and divide by
   the number of independent pairs. Current tests only demand that the displayed error declines.
5. **P2 — Heston control-variate blend in Exotic** (`exotic.ml:395,405`): the advertised control
   variate is a 50/50 blend with a BS value at sqrt(v0). For Heston that targets the wrong expectation.
   Use a coupled control process with known mean; do not blend two different model values.
6. **P2 — Merton truncation honesty** (`merton_jump.ml:74,103`): fixed `n_terms` does not certify
   omitted Poisson mass. Large intensity*T can return nearly zero or violate price bounds.
   Bound omitted contribution or reject insufficient truncation; do not renormalize silently.

## Areas checked without a new defect

- BS first-order price/Greeks and put-call parity at regular positive finite inputs.
- SABR beta=1 Hagan z and correction terms; earlier F-scaling defect is already corrected.
- Heston little-trap CF algebra and Bates martingale jump compensator.
- Merton adjusted-intensity/rate series algebra, apart from the variance floor/truncation concerns.
- Normal CDF and gamma implementations at the tested ordinary parameter ranges.

This is not an exhaustive certification of invalid-input handling, extreme moment domains,
all calibration optima, or live configuration. Fixed-node quadrature and first-order rough time
integration remain approximations. Negative-rate CRR can explicitly fail convergence.

## Primary references

- [El Euch and Rosenbaum, characteristic function of rough Heston models](https://arxiv.org/pdf/1609.02108),
  p.4: `g2=I^(1-alpha)h`; p.2 model definition supplies the deterministic-variance limit.
- [QuantLib analytic Heston implementation](https://github.com/lballabio/QuantLib/blob/master/ql/pricingengines/vanilla/analytichestonengine.cpp),
  independent implementation of the little-trap CF and Fourier control-variate pricing.
- [NIST DLMF §3.5, Gaussian quadrature](https://dlmf.nist.gov/3.5), Gauss–Laguerre weights and weight function.
- [Barone-Adesi and Whaley (1987)](https://onlinelibrary.wiley.com/doi/10.1111/j.1540-6261.1987.tb02569.x).
- [Longstaff and Schwartz (2001)](https://escholarship.org/uc/item/43n1k4jb), conditional continuation
  values for American exercise, rather than hindsight maximization.

## Validation result

- Seven original targeted mathematical regressions failed against baseline compiled modules
  before corrections. The high-frequency CF, zero-v0 control-baseline, and strict-JSON transport
  failures were also reproduced before their fixes.
- Ten targeted OCaml suites pass **155 tests**: pricing34, Heston25, Bates22, Rough20, Exotic13,
  Heston vectors6, Bates vectors5, Rough vectors5, American vectors9, kernel handlers16.
- The pricing/American-vector/kernel suites were rerun after the final nullable-boundary change.
- Oracle scripts pass Ruff checks/formatting; `git diff --check` passes.
- Python runtime parity and full combined-branch tests are delegated to the parent integration run.
