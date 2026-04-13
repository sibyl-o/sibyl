"""Root conftest — sets test-mode defaults before any test imports.

SIBYL_TEST_MODE=1 reduces XGBoost hyperparameters (n_estimators=10, max_depth=3)
so trainer tests verify code paths in seconds instead of minutes.

OMP_NUM_THREADS=1 prevents XGBoost/OpenMP segfaults when pytest-xdist
spawns multiple workers that train concurrently.

Override with: SIBYL_TEST_MODE=0 uv run pytest ... -n0
"""

import os

os.environ.setdefault("SIBYL_TEST_MODE", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("SIBYL_AUTH_DISABLED", "1")
