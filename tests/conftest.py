"""Root conftest — sets test-mode defaults before any test imports.

SIBYL_TEST_MODE=1 reduces XGBoost hyperparameters (n_estimators=10, max_depth=3)
so trainer tests verify code paths in seconds instead of minutes.

Override with: SIBYL_TEST_MODE=0 uv run pytest ... -n0
"""

import os

os.environ.setdefault("SIBYL_TEST_MODE", "1")
