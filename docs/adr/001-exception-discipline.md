# ADR-001: Exception Discipline

**Date:** 2026-04-16
**Status:** Accepted

## Context

As of this ADR, the Sibyl codebase has 693 `except Exception:` occurrences
across 192 files. The 2026-04-10 audit flagged "silent exception swallowing"
as systemic pattern #6. Every bare `except Exception:` that only logs and
continues is a place where a real bug can hide in production.

Examples of hidden bugs this pattern has caused in Sibyl's history:
- `options_proxy._scratch_orders` swallowing "cancel failed — already filled"
  → filled short positions left exposed with no hedge
- `db.py.execute()` swallowing exceptions without rolling back → dirty
  transactions leaked into the connection pool (audit TS-3/TS-4)
- `pnl_tracker` relying on broad except around price-feed errors → MTM went
  stale silently instead of triggering a health alert

Mass refactoring 693 sites in one pass is unrealistic and risky. But
allowing the count to keep growing defeats the point.

## Decision

Enable `ruff` rule `BLE001` (blind-except) as a project-wide check, with
a grandfather list covering today's violators in `pyproject.toml`'s
`[tool.ruff.lint.per-file-ignores]`.

Rules going forward:

1. **New files** must not use bare `except Exception:`. Catch the specific
   exception type (e.g. `httpx.HTTPError`, `KeyError`, `pg8000.Error`).

2. **Existing files on the grandfather list** should be trimmed opportunistically
   — when touching an `except Exception:` block for other reasons, either
   narrow the exception type or add a targeted `# noqa: BLE001` with a comment
   explaining WHY broad catching is correct here.

3. **Removing a file from the grandfather list** is the long-term goal. When
   a file has zero remaining bare-excepts, delete its entry. The list should
   only shrink, never grow.

4. **Exceptions to the rule** (where broad catch IS correct):
   - Subprocess boundaries where any failure should be logged and retried
   - Top-level loop handlers (like the supervisor analyst) where we never
     want an uncaught exception to kill a long-running service
   - Cleanup code in `__del__` or `finally` blocks where exception chaining
     would mask the original error

   In these cases, use `# noqa: BLE001 — <one-line reason>`.

## Consequences

**Positive:**
- No new bare-excepts can enter the codebase without passing explicit review
- The grandfather list becomes a visible debt queue — easier to plan
  systematic cleanup
- New engineers learn the discipline from CI feedback

**Negative:**
- Existing code can't be "improved" without also fixing BLE001 (small friction)
- The grandfather list is broad initially; doesn't catch every case

**Neutral:**
- We accept that 693 existing violations will take months to trim; this
  ADR prevents the count from growing while cleanup happens organically.

## Verification

```bash
# Should pass (grandfather list exhaustive):
uv run ruff check src/ --select BLE

# Should fail on any new file not in grandfather paths:
echo 'def f():
    try: pass
    except Exception: pass' > /tmp/newfile.py
uv run ruff check /tmp/newfile.py --config pyproject.toml --select BLE
# → BLE001 Do not catch blind exception
```
