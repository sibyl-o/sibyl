# Task Completion Checklist

When a coding task is completed, run these steps in order:

1. **Run tests**:
   ```bash
   uv run pytest tests/ -q
   ```
   Unit tests only (integration excluded by default via addopts). Current count: 14645 unit + 205 integration tests (all passing, 205 deselected).
   For all tests: `uv run pytest tests/ -o "addopts=" -q`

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