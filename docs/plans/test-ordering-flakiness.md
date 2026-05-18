# Plan: Eliminate test-ordering flakiness in CI

> **Status (2026-05-18):** H1 + H2 + H3 implemented as A11 in
> `here-is-a-draft-zesty-sparrow.md`. Specifics:
> - **H1**: `pytest-randomly>=3.15` was already in dev deps (`pyproject.toml:107`);
>   it prints the seed on every run so failures stay reproducible.
> - **H2**: Both `test:` (unit, sharded) and `integration:` jobs in `ci.yml`
>   now run two passes — `-m 'not serial'` under `-n 2` xdist, then
>   `-m 'serial' -n 0` single-worker. Exit-code 5 (no serial tests in a
>   shard) is tolerated.
> - **H3**: `serial` marker registered in `pyproject.toml:156`. NHL/MLB
>   `TestConstruction` classes (the two called out in this plan) carry
>   `@pytest.mark.serial`. Add the marker to any future test that reads
>   process-level state baked at import.
>
> Acceptance gate (5 consecutive clean CI runs across random seeds) is
> validated post-merge.

## Problem statement

Two tests reproducibly pass when run in isolation but fail when run as
part of the full suite under pytest-xdist's `worksteal` scheduler:

- `tests/unit/domains/nhl/test_db.py::TestConstruction::test_default_config`
- `tests/unit/domains/mlb/test_db.py::TestConstruction::test_default_config`

Repro of the failure:

```bash
# Always passes
uv run pytest tests/unit/domains/nhl/test_db.py::TestConstruction::test_default_config -p no:randomly

# Fails ~10% of CI runs (depends on which tests share each xdist worker)
uv run pytest tests/ -q -n 4 --dist worksteal
```

This is global shared-state contamination: some earlier test mutates
process-level state (env var, module-level singleton, monkey-patched
function) that the DB construction tests assume is pristine.

## Why fix this

1. **CI noise erodes signal**: when "2 tests fail" alerts fire ~10% of
   the time without a real bug, operators stop reading them. The next
   real failure gets missed.
2. **Flaky tests block deploys**: if CI is gating, every false alarm
   re-runs the full 17.6k-test suite (~3min on gmk).
3. **Hidden coupling is a deploy hazard**: state contamination in
   tests usually mirrors state contamination in production (a module
   mutates a global that affects unrelated callers downstream).

## Diagnostic phase (1-2 hours of work)

### Step D1: confirm the contaminating state
Bisect the test order until we identify which preceding test triggers
the failure. Use `pytest-deterministic-ordering` or manual binary
search:

```bash
# Pin a known good seed (xdist's --tx-id seeds work distribution)
uv run pytest tests/unit/domains/nhl/test_db.py tests/unit/<suspect>/ -p no:randomly --tb=short

# Once the contaminating suite is identified, narrow further to
# which specific test in that suite triggers it.
```

### Step D2: instrument the DB constructor
Add a temporary `print(os.environ.get('DB_HOST'), 'env_keys=', sorted(os.environ.keys()))`
at the top of the failing test setup. Compare what the env looks like
in isolation vs after the contamination. Most likely culprit: an env
var that gets mutated by another test (e.g. `DB_HOST`, `DB_PASSWORD`,
or a Sibyl-specific `SIBYL_*` flag).

### Step D3: identify the contamination class
Three common patterns to check:
- **Env var mutation**: a fixture sets `os.environ[X]` without using
  `monkeypatch.setenv` (which auto-restores). Grep:
  `grep -rn "os.environ\[" tests/ --include='*.py' | grep -v 'monkeypatch'`
- **Module-level singleton**: `set_subscriber()`, `_GLOBAL_REGISTRY = ...`,
  cached connection pools that aren't reset.
- **Working directory**: `os.chdir()` in a test without restoring.

## Fix phase (sized by what diagnostic finds)

### Pattern A — env var leak (most likely)
Convert the offending test from `os.environ[KEY] = value` to
`monkeypatch.setenv(KEY, value)`. The monkeypatch fixture
auto-restores at teardown.

### Pattern B — module singleton leak
Add a module-level `reset_X()` function in the source, call it from
a `conftest.py` fixture with `autouse=True, scope='function'`:

```python
# In tests/unit/domains/<dom>/conftest.py
import pytest
from sibyl.<module> import reset_X

@pytest.fixture(autouse=True)
def _reset_singleton():
    yield
    reset_X()
```

### Pattern C — cwd contamination
Replace `os.chdir(x)` calls in tests with `monkeypatch.chdir(x)`.

## Hardening phase (defense in depth)

After the immediate fix:

### H1: Add `pytest-randomly` to dev deps
Forces random test ordering on every CI run. Catches the next
contamination immediately rather than weeks later via flake-watch.
Add to `pyproject.toml` `[dependency-groups].dev`:

```toml
"pytest-randomly>=3.15",
```

Configure to print the seed on each run so failures are reproducible:
```toml
addopts = "... -p randomly --randomly-seed=last"
```

### H2: Add a "fresh-process" CI step
Add a separate CI job that runs the suite with `-n 0` (single process,
no xdist) AND `pytest-randomly` so the test-order space gets sampled
both ways. Catches contamination that xdist's worksteal masks.

### H3: Mark known-isolated tests
Tests that legitimately depend on global state (e.g. integration
smoke tests) should be marked with a custom `serial` marker and run
in a separate xdist group:

```python
@pytest.mark.serial
def test_thing_with_module_state():
    ...
```

```toml
addopts = "... --dist=loadgroup"
markers = [..., "serial: must run in a single worker"]
```

## Acceptance criteria

The fix is shipped when ALL of these hold for 5 consecutive CI runs:

1. `uv run pytest tests/ -q -n 4 --dist worksteal` shows 0 failures
   for 5 distinct random seeds
2. Both `nhl/test_db::test_default_config` and `mlb/test_db::test_default_config`
   pass on the standard CI invocation
3. `pytest-randomly` (if added) doesn't surface a NEW flake in the next
   week of nightly CI

## Estimated effort

- Diagnostic: 1-2 hours (bisection + env diff)
- Fix (Pattern A): ~30 min once root cause known
- Fix (Pattern B): 1-2 hours (add reset_X + autouse fixture + tests)
- Fix (Pattern C): 15 min
- Hardening (H1-H3): 1 hour total

**Total: half-day to ship the fix + hardening.** Worth doing because
the alternative (tolerating CI noise) compounds: every flaky test we
accept makes the next one easier to ignore.

## What we are NOT doing

- **Not adding retries** to the failing tests. Retries hide the
  contamination — they don't fix it. The next deploy that exercises
  the same global-state mutation in production will fail silently.
- **Not switching off xdist worksteal globally.** worksteal is a
  legitimate optimization for the 17.6k-test suite; the fix is at the
  test side, not the scheduler.
- **Not splitting the test suite into 'fast' and 'slow' tiers.** The
  flakiness is independent of test runtime; tier separation doesn't
  address it.

## Risks

- **Diagnostic may take longer than 2h** if the contamination chain
  is multi-step (test A pollutes env, test B reads polluted env and
  caches, test C reads the cache). Mitigate by starting from the
  failing test's setup and working backward.
- **Adding pytest-randomly may surface DOZENS of latent flakes** —
  the existing suite has never been ordered randomly. Budget for
  follow-up work if H1 enabled CI starts failing for new reasons.
