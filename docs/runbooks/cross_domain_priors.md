# Cross-domain Bayesian prior sharing — runbook

Each Sibyl domain runs its own Bayesian expert (R/Stan posteriors). Today
those posteriors live inside the domain that produced them. Sometimes a
domain's posterior shift is information for a *different* domain too —
e.g. a hawkish FOMC posterior should sharpen the equities sector-regime
prior toward "rate-sensitive sectors weak". This runbook explains how
operators turn that on and how to soak each bridge safely.

## What ships

- `src/sibyl/learning/cross_domain_priors.py` — registry + read API
- `configs/cross_domain_priors.toml` — declarative `[[bridge]]` table list
- All shipped bridges default to `enabled = false` — read-only registry,
  no behavior change until an operator opts in

## The bridge contract

```toml
[[bridge]]
source_domain   = "economics"
source_artifact = "models/economics_bayesian_v3/posterior.json"
source_field    = "regime_posterior_hawkish_prob"  # dotted path OK
target_domain   = "equities"
target_field    = "sector_regime_rate_sensitive_loading"
transform       = "negate_half"
enabled         = false
description     = "FOMC hawkish posterior → down-weight rate-sensitive sectors"
```

| Key | Required | Meaning |
|---|---|---|
| `source_domain` | yes | Domain producing the posterior. Logging only. |
| `source_artifact` | yes | Path relative to repo root |
| `source_field` | yes | Dotted JSON key (`a.b.c`) |
| `target_domain` | yes | Domain consuming the prior |
| `target_field` | yes | Name of the prior in the target's namespace |
| `transform` | no | One of `NAMED_TRANSFORMS` keys, default `identity` |
| `enabled` | no | Default `false` (must opt in explicitly) |
| `description` | no | Single-line explanation for ops dashboard |

## Named transforms

All transforms are pure-Python `Callable[[float], float]` registered in
`NAMED_TRANSFORMS`. The TOML field references them by name — **no eval,
no arbitrary expressions in config**.

Current options:

| Name | Function | When to use |
|---|---|---|
| `identity` | `x → x` | Direct pass-through |
| `negate` | `x → -x` | Inverted relationship |
| `negate_half` | `x → -0.5 * x` | Inverse + damped |
| `half` | `x → 0.5 * x` | Damped direct |
| `third` | `x → x/3` | Stronger damping |
| `tenth` | `x → x/10` | Very damped — small nudge prior |
| `clip_0_1` | `max(0, min(1, x))` | Bound to probability |
| `clip_neg1_1` | `max(-1, min(1, x))` | Bound to signed |
| `signed_square` | `x · |x|` | Amplify magnitude, preserve sign |

Add new transforms by appending to the `NAMED_TRANSFORMS` dict in code, never
by writing arbitrary expressions in TOML.

## Soak policy

Every shipped bridge starts `enabled = false`. To activate:

1. **Pre-flip baseline (T-0)**: Snapshot the target domain's prediction
   metrics (Rank IC, Brier score, hit rate) over the prior 4 weeks.
2. **Flip + soak (T-0 → T+28d)**: Set `enabled = true` for that one
   bridge in `configs/cross_domain_priors.toml`, commit + deploy. Don't
   flip multiple bridges in the same window — you lose attribution.
3. **Compare metrics (T+28d)**: Roll up the same prediction metrics over
   the soak window. If neutral or better, leave on. If worse, flip back
   to `false` and file an issue.

## Read-side API

Consumers call one of two helpers:

```python
from sibyl.learning.cross_domain_priors import read_bridged_prior, all_bridged_priors

# Single field:
rate_loading = read_bridged_prior("equities", "sector_regime_rate_sensitive_loading")
# Returns None when:
#   - no bridge registered for that (target_domain, target_field)
#   - bridge is disabled
#   - source artifact missing or unparseable
#   - source field absent

# All enabled bridges for a target domain in one call:
priors = all_bridged_priors("equities")
# {field_name: value} for each enabled bridge whose source resolves
```

The API is **defensive** — every failure mode returns `None` (single) or
omits the key (all). A target domain's prediction path that uses these
should treat absence as "no information" and fall back to its native
prior.

## Verification

```bash
# Confirm the TOML parses and every bridge has a valid transform:
uv run python -c "
from sibyl.learning.cross_domain_priors import default_registry
reg = default_registry()
for b in reg.bridges:
    print(f'{b.source_domain}.{b.source_field} -> {b.target_domain}.{b.target_field} '
          f'[{b.transform}, enabled={b.enabled}]')
"

# Read a bridged prior end-to-end (exercise the read path):
uv run python -c "
from sibyl.learning.cross_domain_priors import read_bridged_prior
print(read_bridged_prior('equities', 'sector_regime_rate_sensitive_loading'))
"
# Returns None when disabled (default) or the source artifact is absent.
```

## Adding a new bridge

1. Add a `[[bridge]]` block to `configs/cross_domain_priors.toml` with
   `enabled = false`.
2. If a new transform shape is needed, add a named entry to
   `NAMED_TRANSFORMS` in `cross_domain_priors.py` (NOT in config).
3. Document the bridge in the table at the top of this runbook.
4. Run `pytest tests/unit/learning/test_cross_domain_priors.py` —
   `test_load_bridges_real_config_file_is_valid` verifies the new
   entry parses + default-disabled.
5. Soak per the policy above before flipping `enabled = true`.

## Don't repeat

- **Don't put arbitrary lambdas in TOML.** Transforms are a named
  registry, not free expressions. Anyone reading the TOML can audit
  what's running; an eval-style config can't be audited.
- **Don't flip multiple bridges in the same soak window.** Attribution
  goes to zero.
- **Don't make the bridge schema-aware of inner field shapes.** The
  source artifact format is owned by the source domain. The bridge only
  knows the dotted path + transform. Coupling tighter than that would
  block per-domain Bayesian model upgrades.
