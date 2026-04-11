# Code Style & Conventions

## Python Version
- Target: Python >= 3.11 (running on 3.13)
- Always use `from __future__ import annotations`

## Formatting
- **Line length**: 100 (ruff)
- **Ruff rules**: E, F, I, W, UP (pyupgrade)
- **Import order**: stdlib → third-party → local (enforced by ruff isort)

## Naming
- **Classes**: PascalCase (`TradingStrategy`, `KillSwitch`)
- **Functions/methods**: snake_case (`extract_offensive`, `check_signal`)
- **Constants**: UPPER_SNAKE_CASE (`DECAY_HALFLIFE`, `CACHE_TTL`)
- **Private**: Leading underscore (`_pool`, `_extract_all`)

## Type Hints
- Used throughout but mypy not strict mode
- Use `dict[str, float]` not `Dict[str, float]`
- Use `X | None` not `Optional[X]`
- `Any` for external/injected dependencies (e.g., database mocks)

## Docstrings
- Module-level docstrings on every file (multi-line, describes purpose)
- Class docstrings describing purpose and key methods
- Method docstrings with Args/Returns sections for public API
- Use `"""triple quotes"""`

## Testing
- pytest with `tests/unit/` mirroring `src/sibyl/` structure
- Heavy use of `unittest.mock.MagicMock` and `patch`
- Fixtures via `@pytest.fixture`
- Test classes grouped by functionality (`TestInit`, `TestExtract`, etc.)
- Tests written BEFORE implementation (TDD)

## Architecture Patterns
- **ABC pattern**: Abstract base classes in `base.py`, implementations in separate files
- **Constructor injection**: Dependencies passed via `__init__`, not imported directly
- **Graceful degradation**: Return defaults on failure, don't crash
- **No scipy**: Use `math.erfc` for normal CDF calculations

## Git
- Simple commit messages, no Co-Authored-By headers
- One logical change per commit
