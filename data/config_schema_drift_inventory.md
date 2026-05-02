# Config Schema Drift Inventory (2026-05-02 P1-7 sweep)

## Summary

The P1-7 strict-schema validation test (`tests/unit/config/test_config_schema_validation.py`)
caught **10 production TOML configs** with field-name drift vs the
`SibylConfig` dataclass at `src/sibyl/config/schema.py`. In non-strict
mode (the runtime default) these unknown keys are silently dropped —
**operator overrides intended via these keys never apply at runtime**.

CI stays green because the test marks these files as `xfail(strict=True)`.
A future fix that aligns the TOML with the schema will flip xfail to
XPASS and force CI to update the inventory.

## Per-file drift catalog

### RiskConfig drift

The dataclass fields are `bankroll_cents`, `max_total_exposure_pct`,
`max_position_pct`. Greeks limits (`max_abs_delta`, `max_abs_gamma`,
`max_abs_vega`) are not RiskConfig fields — they may belong to a
separate `GreeksRiskConfig` that's not yet wired.

| File | Drifting keys | Suggested fix |
|---|---|---|
| `configs/paper_alpaca_delta_hedge.toml` | `initial_balance_cents`, `max_abs_delta`, `max_abs_gamma`, `max_abs_vega`, `max_concentration`, `max_exposure_pct` | rename or move Greeks limits to a new dataclass |
| `configs/paper_alpaca_dx_full.toml` | same as above | same |

### TraderConfig drift

The dataclass uses `auto_generate_contracts: bool`. There is no `exchange`
field — exchange selection is implicit via `--exchange` CLI flag or
config_sources discovery. TOMLs declaring `exchange = "..."` are silently
dropping that key.

| File | Drifting keys | Suggested fix |
|---|---|---|
| `configs/paper_harvester.toml` | `auto_discover_contracts` | rename → `auto_generate_contracts` (semantic match) |
| `configs/paper_copy_trader.toml` | `exchange` | move to CLI flag, or add `exchange: str = ""` to TraderConfig |
| `configs/paper_deribit.toml` | `exchange` | same |
| `configs/paper_kraken.toml` | `exchange` | same |
| `configs/paper_public.toml` | `exchange` | same |

### Mixed drift (RiskConfig + TraderConfig + sub-configs)

Need per-file inspection. Likely a mix of the above + some strategy
config drift.

| File |
|---|
| `configs/paper_economics.toml` |
| `configs/paper_equities.toml` |
| `configs/paper_all_venues.toml` |

## Recommended action order

1. **Rename `auto_discover_contracts` → `auto_generate_contracts`** in
   `paper_harvester.toml` (single key, single file). Quick win.
2. **Audit `exchange` key usage** — decide whether to add as a
   first-class TraderConfig field or remove from TOMLs in favor of CLI.
   Affects 4 files; if added to dataclass, all four xfails flip to pass.
3. **Decide on Greeks limits architecture** — either fold into RiskConfig
   or split into GreeksRiskConfig referenced from RiskConfig. Affects
   2 files.
4. **Run the test after each fix** — `uv run pytest tests/unit/config/`.
   Each XPASS forces CI to alert; remove the entry from
   `_KNOWN_SCHEMA_DRIFT` in lockstep.

## Why this matters

Pre-fix workflow when the operator changes a TOML key:
1. Operator edits TOML.
2. Service starts, loader silently drops the unknown key.
3. Service runs with default value for the field that was meant to be
   overridden.
4. Operator only finds out via observed bad behavior or by reading
   logs at WARNING level.

Post-fix workflow:
1. Operator edits TOML.
2. CI runs `pytest tests/unit/config/` and either:
   (a) Validates cleanly → safe to merge.
   (b) Reports `unknown keys` with the typo'd field name → operator fixes
       the TOML or aligns the dataclass.

This catches schema drift at PR time instead of post-deploy.
