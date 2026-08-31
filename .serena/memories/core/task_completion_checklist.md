# Task Completion Checklist

When a coding task is completed, run these steps in order:

1. **Run tests**:
   ```bash
   uv run pytest tests/ -q
   ```
   Unit tests only (integration excluded by default via addopts). Current count: ~31.2K unit + 819 integration tests (counts drift — snapshot 2026-08-31).
   For all tests: `uv run pytest tests/ -o "addopts=" -q`
   **Full local CI mirror before any push: `just pre-push`** (ruff+mypy+pytest-on-diff+config/OpenAPI/guard drift, ~2 min). NOTE: its pytest leg is DIFF-scoped — run a full non-domains sweep (`uv run pytest tests/unit --ignore=tests/unit/domains -o "addopts=" -q`) before opening a PR (stale guards in untouched files escape the diff scope).
   **Standing rule: `panel_review` the PR diff before ANY merge** (after pre-push green, before `just safe-merge`); adjudicate panel findings against source + e2e tests before dispatching fixes.

2. **Check imports**:
   ```bash
   python -c "from sibyl.<module> import <Class>; print('OK')"
   ```
   Verify new code can be imported without errors.

3. **No stale imports**:
   ```bash
   rg "from py\." src/ tests/
   ```
   Should return 0 results (old nfl-analytics import paths).

4. **Lint** (optional but recommended):
   ```bash
   uv run ruff check src/ tests/
   ```
   **Important**: Always lint both `src/` and `tests/` — tests have the same rules (line-length=100, E/F/I/W/UP).

5. **Type check** (in CI — must pass):
   ```bash
   uv run mypy src/sibyl/ --ignore-missing-imports
   ```

6. **Commit**:
   ```bash
   git add <specific files>
   git commit -m "Description of change"
   ```
   Never use Co-Authored-By. Never use git add -A.