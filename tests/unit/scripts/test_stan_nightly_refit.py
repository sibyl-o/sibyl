"""Unit test: scripts/stan_nightly_refit.py."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest


SCRIPT_PATH = Path(__file__).resolve().parents[3] / "scripts" / "stan_nightly_refit.py"
FIXTURE_STAN = Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "stan" / "tiny_normal.stan"


def _load_module():
    import sys

    if "stan_nightly_refit" in sys.modules:
        return sys.modules["stan_nightly_refit"]
    spec = importlib.util.spec_from_file_location("stan_nightly_refit", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["stan_nightly_refit"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_module_imports_without_cmdstanpy() -> None:
    """Module-level import must NOT require cmdstanpy (deferred import)."""
    mod = _load_module()
    assert hasattr(mod, "run_nightly")
    # 5 Stan models registered.
    assert len(mod.STAN_MODELS) == 5
    expected = {
        "economics_regime_switching",
        "economics_regime_switching_distributional",
        "economics_single_regime_distributional",
        "equities_sector_regime",
        "mlb_hierarchical",
    }
    assert set(mod.STAN_MODELS.keys()) == expected
    for path in mod.STAN_MODELS.values():
        assert path.exists(), f"Stan source missing: {path}"


def test_recompile_cache_check(tmp_path: Path) -> None:
    """_is_recompile_needed: True when no binary, False when binary newer."""
    mod = _load_module()
    stan = tmp_path / "model.stan"
    stan.write_text("// stub")

    # No binary yet → must recompile
    assert mod._is_recompile_needed(stan) is True

    # Create a binary that's newer than the .stan source
    binary = tmp_path / "model"
    binary.write_text("")
    import os
    import time

    # Force the binary mtime ahead of the source.
    new_mtime = stan.stat().st_mtime + 100
    os.utime(binary, (new_mtime, new_mtime))
    assert mod._is_recompile_needed(stan) is False


def test_run_nightly_with_tiny_fixture(tmp_path: Path) -> None:
    """End-to-end: compile + sample the tiny fixture model.

    Skipped when cmdstanpy isn't installed (e.g. CI without the
    optional Bayesian extras).  Runs in ~5–15s when cmdstanpy +
    cmdstan are present.
    """
    cmdstanpy = pytest.importorskip("cmdstanpy")

    # Ensure cmdstan toolchain is available; otherwise the test is moot.
    try:
        cmdstanpy.cmdstan_path()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"cmdstan toolchain not installed: {exc}")

    mod = _load_module()

    # Add a one-off data builder for the fixture model.
    import numpy as np

    def _tiny_data(rng):
        return {"N": 50, "y": rng.normal(0.0, 1.0, size=50).tolist()}

    mod._DATA_BUILDERS["tiny_normal"] = _tiny_data

    summaries = mod.run_nightly(
        n_chains=2,
        n_iter=200,
        seed=42,
        data_dir=tmp_path,
        models={"tiny_normal": FIXTURE_STAN},
    )

    assert len(summaries) == 1
    s = summaries[0]
    assert s.model_name == "tiny_normal"
    assert s.rhat_max <= 1.10  # very loose — 200 iters
    assert s.ess_min > 50.0
    # Posterior summary written
    out = tmp_path / "stan_posteriors"
    files = list(out.glob("tiny_normal_*.json"))
    assert len(files) == 1
    payload = json.loads(files[0].read_text())
    assert "parameter_summary" in payload
    assert "mu" in payload["parameter_summary"]
    assert "sigma" in payload["parameter_summary"]


def test_run_nightly_records_missing_stan(tmp_path: Path) -> None:
    """Missing .stan files surface as a non-converged ModelSummary, not a crash."""
    pytest.importorskip("cmdstanpy")  # mod imports fine without it but builder runs cmdstanpy
    mod = _load_module()

    summaries = mod.run_nightly(
        n_chains=1,
        n_iter=10,
        seed=1,
        data_dir=tmp_path,
        models={"missing_model": tmp_path / "does_not_exist.stan"},
    )
    assert len(summaries) == 1
    s = summaries[0]
    assert s.converged is False
    assert s.error == "stan_file_missing"
