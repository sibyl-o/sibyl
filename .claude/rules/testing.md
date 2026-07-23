---
paths:
  - "tests/**"
  - "**/conftest.py"
---

# Testing Rules

## Commands
- Unit tests only: `uv run pytest tests/ -q`
- All tests (needs devdb01): `uv run pytest tests/ -o "addopts=" -q`
- Integration only: `uv run pytest -m integration -v`
- Specific module: `uv run pytest tests/unit/<module>/ -o "addopts=" -q`

## Patterns
- Domain test suites are independent and can run in parallel
- Integration tests require PostgreSQL devdb01 at localhost:5544
- Use `conftest.py` fixtures, don't create ad-hoc mocking
- Test files mirror src layout: `src/sibyl/risk/foo.py` -> `tests/unit/risk/test_foo.py`
- Prices always in cents (1-99) in test assertions
- No scipy in tests — use `math.erfc` for normal CDF

## Suite Sizes
- crypto: ~1136 tests
- trading: ~884 tests
- learning: ~580 tests
- mlb: ~543 tests
- nhl: ~489 tests
- nfl: ~474 tests
- risk, execution, monitoring: ~200-400 each
