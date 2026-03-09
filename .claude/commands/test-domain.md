Run tests for a specific Sibyl domain or module.

Usage: /test-domain <path>

Examples:
- `/test-domain crypto` -> `uv run pytest tests/unit/domains/crypto/ -o "addopts=" -q`
- `/test-domain risk` -> `uv run pytest tests/unit/risk/ -o "addopts=" -q`
- `/test-domain trading` -> `uv run pytest tests/unit/trading/ -o "addopts=" -q`
- `/test-domain learning` -> `uv run pytest tests/unit/learning/ -o "addopts=" -q`

Run the tests:
```bash
uv run pytest tests/unit/$ARGUMENTS/ -o "addopts=" -q
```

After running, report:
1. Pass/fail/skip counts
2. Any failures with test name and error summary
3. If >5 failures, group by error type
