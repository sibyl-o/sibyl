# The crypto bracket ladder is model-independent BY CONSTRUCTION (settled 2026-08-05)

**Status:** root cause SETTLED; false-signal FIXED by PR #1706 (`84958ea6`); the
underlying vacuity is still OPEN.

## The finding

`crypto/model.py::_coherent_partition_for_event` builds the ENTIRE scalar-bracket ladder as:

```python
p_above = density_source_for(asset, spot=spot, vol=vol, tte=tte, v18=self._v18_density)
ladder  = band_probabilities(markets, p_above)
```

and `density_v18.density_source_for` with `v18=None` returns:

```python
lognormal_p_above(spot, vol, tte, rate)
```

A pure analytic function of `(spot, vol, tte, rate)` with **zero learned parameters**.
`SIBYL_CRYPTO_V18_DENSITY` is UNSET on gmk, so `_v18_density is None`.

**Therefore the crypto bracket ladder cannot depend on which model artifact is loaded.**
`ShadowForecaster` runs the shadow on production's OWN context by design (ADR-023 Phase
1), so spot/tte/markets are shared verbatim and the two identities emit the same ladder.

This was deliberate and is documented in `_coherent_partition_for_event`'s own docstring:
the 2026-07-14 revision BENCHED the XGB sweep (`_raw_p_above` / `_p_above_provider`)
because it was "FLAT in the boundary (~0.17-0.18 across a 46%-of-spot range)" and PAVA
telescoped that flat CDF into a degenerate partition (see
`mem:audit/crypto_p1a_degenerate_partition_2026-07-14`). Replacing it with a monotone
`lognormal_p_above` was the RIGHT fix for that problem. What nobody noticed is that it
also severed the model from the bracket forecast entirely.

## The measurement that surfaced it

`crypto_v16b` (production) vs `crypto_20260704_1900` (shadow_production) — different
artifacts, different `model.json` md5s — over 88,768 paired brackets on live prod:

| paired brackets | count | share |
|---|---|---|
| identical AND exactly 0.0 | 82,461 | 92.89% |
| identical AND non-zero | 934 | 1.05% |
| differing (ALL ≤ 1.5e-06) | 5,373 | 6.05% |

Largest disagreements sit AT THE MONEY (p≈0.33-0.44) and differ in the **7th decimal**.
Residual mechanism: `_vol` is `context.get("implied_vol")` else the per-artifact
`self._vols` fallback — a tiny vol delta, invisible on the 93% of brackets that are
exactly zero, visible only near the money.

## Why it mattered

`live_confirmation` non-inferiority branch is `passed = ci_low > -epsilon_degradation`.
With Δ≡0 and a CI of ~[0,0] that is TRUE for any positive epsilon, so
`PASS_NON_INFERIORITY` fired automatically and permanently.

`SELF_COMPARISON_REASON`'s own comment already names this exact failure — "a challenger
paired against itself is Δ≡0 by construction — a guaranteed, meaningless non-inferiority
pass" — but its guard tests the `(model_id, model_version)` **tuple**, which DIFFERS
here. The guard checked the label, not the thing.

## ⚠️ Blast-radius correction — `live_gate_mode` is PER-DOMAIN

`configs/autopilot.toml`: **equities = `mandatory`**; crypto / economics / nfl / mlb /
nhl / weather = **`advisory`**. CLAUDE.md previously said "`live_gate_mode` is BOUND
`mandatory`" without qualification and that line was WRONG (corrected by #1706). The
vacuous PASS **annotated** crypto promotions; it did not gate them.

**Lesson:** the config file is the system of record for a config claim. CLAUDE.md is a
description of it, and descriptions drift. Open the TOML.

## The fix that shipped (#1706, not authored in this investigation)

```python
NUMERICAL_IDENTITY_REASON  = "numerically_identical"
NUMERICAL_IDENTITY_EPSILON = 1e-4
def _numerically_identical(deltas, eps=...) -> bool:   # max|Δ| < eps
```

Wired into BOTH `crypto_paired_comparison_ledger` and `binary_paired_comparison_ledger`
(so the other domains are covered too), refusing with the INSUFFICIENT shape instead of
PASS, stamping `max_abs_delta` into `verdict_inputs`, and WARNING at 10× the threshold so
the bar is visible before it crosses back into auto-pass. Doubles as a minimum-effect
floor, not merely an identity test.

## STILL OPEN — the guard stops the lie, not the cause

While v18 is off there is **no such thing as a "better crypto model" in the ladder
sense**: retraining crypto cannot move a single bracket probability, so every crypto
challenger evaluation on brackets measures the lognormal, not the challenger. Restoring
real signal needs the model re-coupled to the ladder — enable the v18 Student-t path
(`mem:systems/flywheel_honesty_layer_adr023`), or retrain a boundary-sensitive `p_above`
sweep. Research task, not a patch.
