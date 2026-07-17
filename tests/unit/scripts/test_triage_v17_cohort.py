"""Tests for scripts/triage_v17_cohort.py (v17 cohort viability triage, Phase 1).

``scripts/`` is deliberately NOT on ``sys.path`` under the full pytest suite
(see tests/unit/scripts/test_seed_equities_challenger.py), so the module is
loaded by path via importlib. The loader re-exports the module's public names
into this test module's namespace, so test bodies reference them directly and
the header does not need editing as later tasks add names.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path


def _load_scripts_module(name: str):
    spec = importlib.util.spec_from_file_location(
        name, Path(__file__).resolve().parents[3] / "scripts" / f"{name}.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    # Register before exec so @dataclass (with `from __future__ import
    # annotations`) can resolve its own module via sys.modules.
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_triage = _load_scripts_module("triage_v17_cohort")
globals().update({k: v for k, v in vars(_triage).items() if not k.startswith("_")})


def test_enumerate_cohort(tmp_path: Path):
    t = tmp_path / "c.toml"
    t.write_text(
        '[[member]]\nmodel_id="crypto_tft_v17"\narchitecture="tft"\n'
        '[[member]]\nmodel_id="crypto_mamba_v17"\narchitecture="mamba"\n'
    )
    assert enumerate_cohort(t) == [  # noqa: F821 — exposed via _load_scripts_module
        CohortMember("crypto_tft_v17", "tft"),  # noqa: F821
        CohortMember("crypto_mamba_v17", "mamba"),  # noqa: F821
    ]
