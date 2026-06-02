# ADR-009: Cross-Language Differential Testing Discipline

**Date:** 2026-05-30
**Status:** Accepted (NN + BS parity shipped; SABR/Heston/SVI planned)
**Builds on:** ADR-007 (OCaml quant kernel transport — gives Python a way to *call*
OCaml for a result) and the pre-existing shared-vector pattern
(`tests/shared_test_vectors/bs_reference.json`, validated by both
`src/sibyl/pricing/bs.py` and `ocaml/lib/pricing/black_scholes.ml`).

## Context

Sibyl computes the same math in two languages on purpose. OCaml owns the
production pricing/hedging kernel; Python keeps lighter re-implementations
(`src/sibyl/pricing/bs.py`, the NumPy NN twin `policy_inference.py`) for offline
work, feature generation, and fallback when the kernel is down. Two
implementations of one formula can drift, and a silent drift in a pricer feeds a
wrong number straight into a hedge size or an XGBoost feature.

We already had **two different, undocumented testing regimes** for this and no
stated rule for which to use:

1. **Static golden vectors** — `bs_reference.json`: a frozen table of inputs →
   expected outputs with a per-field `tolerances` block, checked by *both* sides
   independently. Catches drift in either implementation against a pinned oracle,
   needs no runtime coupling, runs on every shard.
2. **Runtime parity** — ADR-007's `test_nn_ocaml_parity.py`: spawn the live OCaml
   kernel and assert its output equals the Python twin's *for the same inputs*,
   skip-if-binary-absent. Catches drift the static table can't — anything the
   golden vectors don't enumerate, and the wire protocol itself (serialization,
   units, the daemon dispatch path).

The roadmap A1 step ("validate `price.bs` over a grid before migrating crypto
pricers") forced the question that this ADR answers: **what tolerance is honest
for a cross-language numerical equality, and which regime do we reach for?**

### The empirical finding that motivates the tolerance rule

When A1 first asserted OCaml `price.bs` `== pytest.approx(bs.py, rel=1e-9)` over a
6-point grid, **all six failed**. Example: OCaml `3.6320723768...` vs Python
`3.6320671844...` — agreement to ~**1e-6 relative**, not 1e-9.

At the time that was not a bug: Black-Scholes routes through `norm_cdf`, i.e.
`erf`, and the two languages used **different `erf` implementations** (OCaml's
Abramowitz-Stegun 26.2.17, ~7.5e-8, vs Python's libm `math.erfc`). So:

- **NN parity holds at `rel=1e-12`** — the forward pass is pure multiply-add, no
  transcendentals; the only gap is BLAS-vs-sequential summation order on a tiny
  net.
- **BS parity held only at ~`1e-4`/`1e-5`** — the tolerances `bs_reference.json`
  encoded.

A too-tight tolerance is worse than no test: it reds the build for a
non-difference and trains everyone to loosen tolerances reflexively — the exact
habit that lets a *real* drift slip through next time.

**Update (gap closed).** OCaml's `Math_utils.norm_cdf` is now a faithful port of
CPython's own `math.erf`/`math.erfc` (Taylor series for `|x|<1.5`, continued
fraction beyond) — the same algorithm `bs.py` relies on. BS parity is therefore
now **bit-identical up to float op-order (≤1e-12)**, the same bar as the NN:
`test_pricing_parity.py` asserts `abs=1e-12, rel=0.0` and `bs_reference.json` is
regenerated at full precision with `1e-9` tolerances. The lesson stands — the
tolerance was right *for the algorithm in use*; the principled fix was to make
the algorithms match, **never** to loosen further.

## Decision

Adopt one written discipline for every quantity Sibyl computes in both languages.

1. **Two regimes, both required, distinct jobs.**
   - *Static golden vectors* (`tests/shared_test_vectors/<model>_reference.json`)
     are the **contract**. Both sides validate against them with no runtime
     coupling, so they run on opam-less / R-less shards and pin each
     implementation to a fixed oracle. This is the first line of defense and the
     one that gates merges everywhere.
   - *Runtime parity* (`tests/unit/.../*_parity.py`) is the **coupling check**.
     It spawns the live kernel (ADR-007 `DxKernel`) and asserts the two
     implementations agree on the same inputs, **skipping when the binary is
     absent** so it never reds an opam-less shard. It catches drift the static
     table doesn't enumerate and exercises the wire protocol (units,
     serialization, dispatch).

2. **Tolerance is set by the math, justified in a comment, and never loosened to
   make a failure go away.**
   - Pure arithmetic (NN forward, dot products, linear combinations): `rel=1e-12`,
     `abs=1e-15`. Only summation order separates the implementations.
   - Anything through a transcendental (`erf`/`norm_cdf`, `exp`/`log` chains,
     quadrature): `abs ~1e-4` on price, `~1e-5` on first-order Greeks — matched
     to the static golden file, justified inline as "different `erf`
     implementations, not bit-portable."
   - Convention gaps are asserted *as* gaps, not hidden: e.g. OCaml theta `/365`
     vs `bs.py` `/365.25` is a ~0.07% day-count difference, asserted at `abs=1e-3`
     with a comment, not silently absorbed into a wider price tolerance.
   - **Units are normalized at the assertion, in the open.** The kernel returns
     raw per-unit-vol vega/rho; `bs.py` returns per-1%. The parity test divides by
     100 at the comparison with a comment — it does not pick a tolerance loose
     enough to swallow a 100× unit error. A unit mismatch must red the test.

3. **Perturb-one-side-goes-red is the acceptance criterion.** A parity/golden
   test only counts if changing one implementation (a weight, a sign, a
   day-count) reds *exactly one side*. A test that stays green under an
   introduced drift is not a parity test.

4. **A new bilingual quantity ships its vectors with its first call site.** When
   a formula gains a second-language implementation (or a kernel method is added
   in ADR-007/008), it lands together with (a) a `<model>_reference.json` entry
   with an explicit `tolerances` block and (b) a skip-if-absent runtime parity
   test. No "add tests later."

## Consequences

**Positive**
- The OCaml↔Python BS boundary is now validated at runtime over a grid, not just
  against a static table — this is the concrete gate ADR-010 (crypto-pricer
  migration) depends on.
- The honest cross-language precision (~1e-6 for BS, 1e-12 for the NN) is written
  down, so the next person doesn't rediscover it by reddening the build and then
  over-loosening.
- "Tolerance set by the math + justified in a comment + perturb-one-side-red" is a
  rule a reviewer can apply mechanically.

**Negative / watch-items**
- Runtime parity tests need the OCaml binary built; they skip otherwise, so a
  shard that *should* run them but silently skips (binary build failed earlier)
  gives false comfort. The OCaml build job is the backstop — it must stay
  required.
- Tolerances are a judgment call at the transcendental boundary. The rule is to
  match the static golden file and justify in-comment, never to widen reactively;
  a widened tolerance in a PR diff is a review red flag.
- Two regimes is more surface than one. Justified because they fail for different
  reasons (oracle drift vs live coupling/protocol drift) and run in different
  environments (always vs binary-present).

## Verification

```bash
cd ocaml && dune build && dune test          # static golden vectors, both models
uv run pytest tests/unit/trading/hedging/test_pricing_parity.py \
              tests/unit/trading/hedging/test_nn_ocaml_parity.py \
              tests/unit/trading/hedging/test_nn_vectors.py -o "addopts=" -q
# Acceptance: perturb a weight in nn_inference.ml OR a sign in bs.py → exactly one side reds.
```

## Rollout

- **NN** — `nn_reference.json` + `test_nn_ocaml_parity.py` at `rel=1e-12` (pure
  multiply-add; no transcendentals).
- **Black-Scholes** — `bs_reference.json` (full-precision, `1e-9`) +
  `test_pricing_parity.py` (`abs=1e-12`). Now bit-identical to Python: OCaml's
  `norm_cdf` is a CPython-`erf` port (`Math_utils.erf`/`erfc`, directly tested in
  `test_math_utils.ml` against `math.erf`/`erfc` at `1e-15`). The old ~1e-4 gap is
  closed (see the *Update* above).
- **SVI (Gatheral)** — `svi_reference.json` + `test_svi_vectors.{ml,py}` +
  `test_svi_parity.py`, kernel methods `svi.total_variance` / `svi.iv`. **The one
  exotic with a genuine two-sided twin**: `crypto/vol_surface.py` and
  `ocaml/lib/pricing/vol_surface.ml` implement the *identical* closed form, which
  is pure arithmetic, so parity is `1e-12` — the strongest possible signal.
- **Heston** — `heston_reference.json` (frozen-from-engine regression pin, 1e-9)
  + `test_heston_vectors.ml` + `test_heston_parity.py`, kernel `price.heston` /
  `iv.heston`. No Python twin, so correctness is anchored by closed-form limits:
  vol-of-vol σ→0 ≡ BS (to ~3e-3, the Gauss-Laguerre quadrature floor) and
  put-call parity (exact, 1e-9).
- **SABR (Hagan β=1)** — `sabr_reference.json` + `test_sabr_vectors.ml` +
  `test_sabr_parity.py`, kernel `price.sabr` / `iv.sabr`; anchored by ν→0 ≡ flat
  α (exact) and ATM ≈ α. **This increment caught a real production bug**: `z`
  carried a spurious `√(FK)` factor (the general-β `(FK)^((1-β)/2)`, which is 1
  at β=1), scaling `z` by ~F and exploding the OTM smile ~5× (a 10%-OTM IV read
  0.99 instead of 0.20). The pre-existing SABR tests all passed because every one
  was *qualitative* (skew direction, positivity, self-consistent calibration) —
  none checked an absolute IV. This is the differential-testing thesis in one
  bug: a magnitude error invisible to relational tests, caught the instant an
  absolute golden + a closed-form limit were added.
- **American (BAW)** — `american_reference.json` + `test_american_vectors.{ml,py}`,
  kernel `price.american`. OCaml `American.price_call` ports the Python
  `BAWPricer` (the reference of record), matching to **~1e-14**. Like SABR,
  building it **caught a Python bug**: the European leg ignored a per-call `r`
  override (used `self._r`), so a per-call rate disagreed with the BAW
  parameters by ~1% — fixed by threading `r` through `_bs_call`/`_bs_delta`. (Also
  `r=0` raises `ZeroDivisionError` in Python — out of the BAW domain, guarded in
  the OCaml port.) Unblocks ADR-010 Blocker 1.
- **Bates** — `bates_reference.json` + `test_bates_vectors.ml` +
  `test_bates_parity.py`, kernel `price.bates`. Frozen-from-engine golden +
  closed-form limits: jump intensity λ→0 ≡ Heston (**exact** — the jump CF
  becomes 1) and put-call parity (exact). Both pricers came out clean here (no
  bug, unlike SABR/American) — the limits confirm correctness.
- **Rough Heston** — `rough_heston_reference.json` + `test_rough_heston_vectors.ml`
  + `test_rough_heston_parity.py`, kernel `price.rough_heston`. Frozen golden (at
  n_steps=200) + limits: Hurst h→0.5 approaches classical Heston (≈2.4e-2 at
  h=0.49, the Adams fractional-ODE discretization gap — asserted at 5e-2) and
  put-call parity (exact).

## Revisit triggers

- When a kernel pricing method (SABR/Heston/Bates) is exposed to Python per
  ADR-007, add its golden vectors + runtime parity test under this discipline
  before any Python call site consumes it.
- When a parity tolerance is proposed for *loosening* in a PR, treat it as a
  potential real drift until proven a convention/units artifact — re-derive the
  expected gap from the math first.
