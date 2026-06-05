# Compatibility Helpers

Small library-compatibility shims kept out of the domain packages. Currently just
pandas 3.0 Copy-on-Write (CoW) helpers.

## Components

| Module | Purpose |
|--------|---------|
| `cow_guard.py` | CoW-safe DataFrame mutators that replace chained-indexing / `inplace=` patterns that silently fail under pandas 3.0: `safe_assign`, `safe_fillna`, `safe_clip`, `safe_replace`, `safe_rename_columns`, `safe_drop_columns`, `ensure_copy`, plus `cow_info()` / `CoWInfo` for status introspection. |

## Notes

- Under pandas ≥ 3.0 CoW is always on; under 2.x it is opt-in via
  `pd.options.mode.copy_on_write`. The helpers behave correctly under both.
- Use `safe_assign(df, col, mask, val)` instead of `df[col][mask] = val`, and
  `safe_fillna(df, col, val)` instead of `df[col].fillna(val, inplace=True)`.
