# Task Completion Checklist

When a coding task is completed, run these steps in order:

1. **Run tests**:
   ```bash
   uv run pytest tests/ -q
   ```
   Unit tests only (integration excluded by default via addopts). Current count: 1434 unit + 58 integration (all passing).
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

5. **Commit**:
   ```bash
   git add <specific files>
   git commit -m "Description of change"
   ```
   Never use Co-Authored-By. Never use git add -A.
