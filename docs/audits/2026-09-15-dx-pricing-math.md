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

The `1e-9` regression tolerances are preserved. Prices/IVs were regenerated only after adding
independent checks. The files now explicitly distinguish pins from correctness oracles. Python
consumers of these files receive the same updated expectations.

The rough-Heston fixture schema gained one additive block per vector, `independent`, carrying the
Adams@2000 value and a measured `abs_bias_band`; `expected` and `tolerances` are untouched, so
`tests/unit/trading/hedging/test_rough_heston_parity.py` reads it unchanged (7 passed).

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
`.00132` for the fixture grid — a bias that more steps cannot remove at acceptable cost: the
Volterra solve is O(n^2), so 16x the steps costs 217x the time (10ms to 2.2s), and the 30-day
`H=.05` vector (index 4) stops improving: its error is `3.3e-4` at the 200 steps the fixture pins
and still `1.8e-4` at 3200, so the last four doublings buy almost nothing. Pinning that output at `1e-9` and calling it correct is therefore the
wrong shape of assertion, whatever the step count.

So the gap is asserted rather than hidden. Every one of the five vectors — not the first three —
now carries `independent.adams_2000` and a two-sided `abs_bias_band` bracketing the MEASURED gap,
checked in `test_rough_heston_vectors.ml` beside the `1e-9` pin. The band's lower bound is the part
that does work a one-sided allowance cannot: regenerate `adams_2000` from this engine instead of the
Python oracle and the gap collapses to zero, at which point a `<= .002` allowance passes more
easily than ever while testing nothing. Measured: with every `adams_2000` set to its own pin, all
five vectors fail on the lower bound.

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

## Round 2 — what the panel found, and what was measured (2026-09-21)

Two panel legs blocked on the same shape of defect: an assertion that cannot fail for the reason it
claims to test. Three more were found while answering them. Each fix below has a control — the
mutation that the new test kills — run and observed, not asserted.

### The negative-rate CRR branch had no test that could see it

`american.ml`'s CRR tree is the only genuinely new algorithm in this change; the rest reduces to
Black-Scholes. The case checking it was spot 200, strike 100, rate -.05, asserting
`american_price = 100`. But `american_price = max european (max (s-k) tree)`, and there `s-k` is
100 against a European 94.878, so the intrinsic floor is binding and the assertion holds whatever
the tree returns.

Measured: with `crr_call` multiplied by zero, `dune test` across the whole OCaml tree exits 0 with
zero failures. The Python-side fixture could not have covered it either — Kimi's point — because
`BAWPricer` raised `ZeroDivisionError` at `r < 0`, so no `r < 0` vector could ever have been
generated from it.

The case is kept, relabelled as the floor check it is, and joined by spot 100 / strike 100 /
rate -.05, where intrinsic is 0 and European is 5.8593 so only the tree can produce the answer. It
is checked against a Jarrow-Rudd lattice written in the test — drift in u/d and p fixed at 1/2,
where CRR fixes ud=1 and solves for p — which agrees to `2.0e-4`. `Tree_not_converged` is now
reachable in a test too (vol .001, rate -.5), so the refusal path is pinned rather than assumed.

### `fourier_price` accepted arbitrage

The acceptance condition was `price >= 0.0`. A European call below `(S - K e^{-rT})+` or above `S`
is not a price, it is a free lunch, and returning it as `Some` hands a caller a tradeable lie. The
envelope is exact for non-dividend European calls and puts under any risk-neutral model, so it is a
hard accept/reject, not a quality heuristic.

Measured: with the envelope check reverted to `price >= 0.0`, a null characteristic function
returns **100.0030042508 for a call on a spot of 100** — a call worth more than the stock it is
written on. The test has two halves on purpose. The sweep over real Heston parameters passes with
the check deleted, because the model is accurate; only the rejection half, which hands
`fourier_price` an unpriceable transform directly, tests the guard.

### The Gauss-Laguerre table was replaced with nothing checking it

This change rewrote all 32 weights. Nothing asserted the new ones were right, and a transcription
check against SciPy would only prove the copy, not the table.

n-node Gauss-Laguerre integrates `x^m` against `e^{-x}` exactly for `m <= 2n-1`, and the answer is
`m!`. That identity is what makes a table correct, so it is what is checked. Measured against the
weights this change replaced: `m=0` — just the weights summing to 1 — was off by `2.1e-9` against
the present `1.1e-16`, and by `m=17` the old table was off by more than 1%, reaching 99.9% at
`m=63`. The sweep stops at `m=24`, and the first version of this paragraph gave the wrong reason for
that — see Round 3.

### `critical_price = infinity` means two different things

At `rate >= 0` it is a fact: early exercise is never optimal, so no boundary exists. In the CRR
branch it means NOT COMPUTED — a finite boundary does exist, a tree at one spot just does not find
it. `handlers.ml` maps both to JSON `null`, conflating them further. Pinned in `test_pricing.ml` so
the overload is visible rather than inferred. The honest fix is a variant rather than a sentinel;
that is a follow-up, not this change.

### The shared American fixture now means opposite things to its two readers

Of the nine `american_reference.json` vectors, six carry a `critical_price` of exactly `10x strike`
— the Python Newton iteration's clamp ceiling, where it sits when it never converges — and a
seventh carries `1.5x strike`, the untouched initial guess. Seven of nine are not roots of the
boundary equation at all, which is why this side returns no boundary instead.

`tests/unit/pricing/test_american_vectors.py` still pins those artifacts at `abs=1e-4`, and
`src/sibyl/domains/crypto/american_pricer.py` remains the reference of record for crypto v16b's
options features. The twins now disagree about one field of a shared fixture by design; the OCaml
header says so, so neither side gets "fixed" into agreement by a later reader.

Verified by reading the call site rather than inferring from the field name: `implied_probability`
consumes `american_price` only, so the divergence does not reach the live crypto feature path.

### Controls

| Mutation | Test that killed it |
|---|---|
| acceptance reverted to `price >= 0.0` | `fourier_arb_envelope` (call at 100.003 on spot 100) |
| the replaced Gauss-Laguerre weight table restored | `gauss_laguerre_moments` |
| `crr_call` result multiplied by zero | `american_negative` |
| out-of-range probability clamped instead of refused | `american_tree_refuses` |
| every `adams_2000` regenerated from this engine | all five `reference_vectors`, on the lower bound |

Full `dune test` exits 0 with zero failures; `test_rough_heston_parity.py` passes 7.

## Round 3 — the guards were pinned only where they were written (2026-09-21)

Round 2's panel returned one BLOCK and five HOLDs, and they converged on one defect with six
different demonstrations of it. Each leg named a distinct edit to the new no-arbitrage envelope
that the new tests did not catch:

| edit | named by |
|---|---|
| `Call lower -> 0.0` | Gemini, DeepSeek, Kimi |
| `Call lower -> Float.max (spot -. strike) 0.0` | Kimi |
| `Call upper -> 100.0` | Grok |
| `Call upper -> spot *. exp (-.rate *. tte)` | GLM |
| `Call upper -> spot *. 1.0001` | Mistral |
| `slack -> 0.0` | GLM, Kimi |

One root cause. An ACCEPT case fails only when a bound moves inward; a REJECT case fails only when
one moves outward. Round 2 shipped seven accept cases that all sat far from every bound, and two
reject cases that both tripped an UPPER bound. Between them they established that the bounds exist
and nothing about where they are. The round-1 verdict was about assertions that cannot fail for the
reason they claim; this was the same defect, one layer in, in the fix for it.

### What the envelope test is now

Every case is annotated with the edit it kills, and the halves bracket each bound from both sides.
The accept side gained a deep-ITM call (strike 20, tte 5) whose price `84.4340` exceeds
`spot*e^{-rT} = 77.8801`, which is the only thing that says a call's ceiling is `S` and not the
discounted strike; a deep-ITM put sitting `2.8e-4` above its own lower bound, the tightest
legitimate case in the file and the one that bounds the false-rejection risk the panel raised; a
crypto-scale case at spot `95000`, because nothing else left spot 100; a case at rate `0.20`,
because nothing else left `0.05`; and three Bates cases, because Bates reaches `fourier_price`
through the same entry point and nothing was exercising the guard on its path.

The reject side gained a dial. Scaling the Black-Scholes transform by a constant moves the price
along a straight line through the BS value, because the control variate makes the integral
proportional to `(scale - 1)`. Scale `0` overshoots the upper bound (`100.003` on a spot of 100);
scale `1.5` walks the price down through the lower bound while staying positive (call `28.66`
against a `52.44` floor, put `40.25` against `90.25`); and scale `1.0256` lands the call at `51.22`,
between `max(S-K,0) = 50` and `max(S-Ke^{-rT},0) = 52.4385`, which is the only case that separates
those two and therefore the only one that catches a forgotten discount. Every one of these is
finite and positive, so the acceptance condition this PR replaced returned all of them as prices.

Measured: all seven bound edits above now fail.

### Three edits still survive, and they are named in the test

`slack -> 0.0`, `slack -> 1e-6`, and deleting the `price >= 0.0` conjunct all leave the suite
green. All three live inside a window about `1e-7` wide around a bound, and a price placed in that
window would be measuring the difference between two libm implementations rather than the guard.
The bounds' positions are pinned; the slack's magnitude is not, and cannot portably be. Written
into the test rather than left for the next reviewer to rediscover.

Mistral's HOLD asked for absolute slack instead of spot-scaled. Not taken, and the reason is the
opposite case Gemini raised: for a deep-ITM put the bound is `K*e^{-rT}`, which can be many times
spot, so slack tied to spot alone is tighter there than the quadrature can honour. The slack now
scales with `max spot (strike*e^{-rT})` — the magnitude of the quantity actually being bounded.
At a `95000` spot that is `9.5e-5` absolute, which is `1e-9` relative and below any tick.

### Claims corrected because the panel was right

- **"`bias > hi` means the scheme drifted."** It cannot. `expected.price` is pinned at `1e-9` and
  every band upper bound is `1e-4` or wider, so real drift trips the pin first and never reaches
  the band. The upper bound fires in exactly one situation: the pin was regenerated from a changed
  scheme and the band left behind. Grok, GLM and DeepSeek each caught this. The header and the
  failure message now say so, and say plainly that the LOWER bound is the half doing new work.
- **"6.0e-6 is two orders below the narrowest band."** It is one — `6.0e-6` against `6.0e-5`.
  Kimi and GLM both caught it. Stated twice, corrected in both places.
- **"A zeroed tree misses the Jarrow-Rudd check by whole currency units."** Overstated. A zeroed
  tree returns `max(european, 0) = 5.859` and misses by the early-exercise premium, about `0.40`.
  A wrong risk-neutral probability is the case that misses by units. The measured CRR-JR gap is
  `1.94e-4`, so the `2.0e-4` tolerance is the measurement plus a little, not a round number.
- **"The moment sweep stops at m=24 because float64 cannot represent the identity further out."**
  False, and GLM said so. Recomputing the same sums in 60-digit decimal gives byte-identical
  errors, so the residual is the table's, not the arithmetic's. The real cause is that ten of the
  thirty-two NODES are wrong, up to `8.6e-6` relative: this PR corrected the weights and left the
  nodes. PR #2303 fixes them, after which the identity holds to `1.29e-14` across all sixty-four
  moments. The comment now records the correction rather than the original guess.
- **"A wrong weight cannot satisfy the identity."** True only above a magnitude threshold; a typo
  in the eighth significant figure of a mid-table weight slips through the `1e-5` band. It catches
  gross corruption, which is the kind that moves prices. Said that way now.
- **`Float.max (100. -. 100.) 0.`** is literally `0.` — dead code that four legs flagged. Written
  as `Float.max (atm.spot -. atm.strike) 0.`, which is self-documenting and not dead.
- **The `n_steps` default** was unpinned: the vectors test passes `~n_steps:200` explicitly while
  the test it replaced used the default, so a change to the default would silently stop being
  covered. Three legs raised it; there is now a test asserting the two calls agree exactly.

### Unsubstantiated-prose claims the panel could not check, now checked

Every leg correctly flagged that the diff cannot falsify the claims about `american_reference.json`
and the Python twin. Verified against the repository: six of the nine vectors carry a
`critical_price` of exactly `10x strike` and a seventh `1.5x strike`; `test_american_vectors.py`
pins them at `abs=1e-4`; `options_implied.py` constructs a `BAWPricer` per call; and
`implied_probability` reads `american_price` only, so the twin divergence does not reach the live
crypto feature path.

A follow-up worth filing separately, and it is worse than it first looked. That same function
computes `am_ratio = min(c_am / c_eu, 2.0)` and multiplies the implied probability by it. The first
draft of this paragraph asserted the ratio is identically 1 for a non-dividend call, inferred from
all nine fixture vectors carrying `early_exercise_premium = 0.0`. Measured against the pricer
instead, that is false — the fixture is simply short-dated:

| S | K | T | vol | r | premium | am_ratio |
|---|---:|---:|---:|---:|---:|---:|
| 100 | 100 | 0.25 | 0.3 | 0.05 | `0.000e+00` | 1.000000 |
| 100 | 120 | 2.0 | 0.5 | 0.05 | `1.226e-04` | 1.000005 |
| 100 | 100 | 5.0 | 0.8 | 0.10 | `2.679e-01` | **1.003739** |

For a non-dividend call at a nonnegative rate, early exercise is never optimal and the premium is
exactly zero — a theorem, which is the same basis on which the OCaml side was rewritten. So the
Python pricer is reporting a spurious premium that reaches `0.268` at five years and 80% vol, and
feeding it straight into the probability as a `1.0037` multiplier. It is zero everywhere the
fixture looks and nonzero in the regime the fixture never covers.

Separately and reproducibly, `BAWPricer(risk_free_rate=0.0).price_call(...)` raises
`ZeroDivisionError` at `american_pricer.py:179` (`4 * M / K_val` with `K_val = 1 - e^{-rT} = 0`) —
the latent bug the OCaml module's original docstring recorded before this PR removed it.
`options_implied.py` wraps the call in `except Exception`, so on that path it degrades to a missing
probability rather than a crash.
