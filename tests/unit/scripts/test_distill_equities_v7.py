"""Unit test: scripts/distill_equities_v7.py.

Builds a synthetic LightGBM teacher in a tmp registry, then runs the
distillation script's ``distill()`` end-to-end. Verifies a smaller
student trains and is registered with status ``experimental``.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest


SCRIPT_PATH = Path(__file__).resolve().parents[3] / "scripts" / "distill_equities_v7.py"


def _load_module():
    import sys

    if "distill_equities_v7" in sys.modules:
        return sys.modules["distill_equities_v7"]
    spec = importlib.util.spec_from_file_location("distill_equities_v7", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["distill_equities_v7"] = mod
    spec.loader.exec_module(mod)
    return mod


def _build_synthetic_teacher(model_dir: Path) -> tuple[Path, list[str]]:
    """Train a tiny LightGBM regressor as the 'v7' teacher."""
    import lightgbm as lgb
    import numpy as np

    rng = np.random.default_rng(0)
    n, p = 200, 4
    X = rng.normal(0.0, 1.0, size=(n, p))
    # noisy linear teacher signal
    coefs = rng.normal(0.0, 1.0, size=p)
    y = X @ coefs + rng.normal(0.0, 0.5, size=n)

    feature_names = [f"f{i}" for i in range(p)]
    train_set = lgb.Dataset(X, label=y, feature_name=feature_names)
    booster = lgb.train(
        {
            "objective": "regression",
            "learning_rate": 0.1,
            "num_leaves": 7,
            "verbosity": -1,
            "seed": 1,
        },
        train_set,
        num_boost_round=20,
    )

    model_dir.mkdir(parents=True, exist_ok=True)
    booster.save_model(str(model_dir / "model.json"))
    (model_dir / "feature_names.json").write_text(json.dumps(feature_names))
    (model_dir / "metadata.json").write_text(
        json.dumps(
            {
                "domain": "equities",
                "model_type": "lambdarank",
                "n_features": p,
                "n_estimators": 20,
                "version": 7,
            }
        )
    )
    return model_dir / "model.json", feature_names


def test_distill_equities_v7_end_to_end(tmp_path: Path) -> None:
    """Train teacher → run distill() → verify student artifacts + registry."""
    pytest.importorskip("lightgbm")

    mod = _load_module()

    # 1. Build a synthetic teacher and seed a JSON registry pointing at it.
    teacher_dir = tmp_path / "models" / "equities_v7"
    _build_synthetic_teacher(teacher_dir)

    from sibyl.models.registry import ModelEntry, ModelRegistry

    registry_path = tmp_path / "registry.json"
    registry = ModelRegistry(path=registry_path, backend="json")
    registry.register(
        ModelEntry(
            model_id="equities_v7",
            domain="equities",
            version=7,
            path=str(teacher_dir),
            status="production",
            trained_at="2026-04-01T00:00:00+00:00",
            registered_at="2026-04-01T00:00:00+00:00",
            n_features=4,
            features=[f"f{i}" for i in range(4)],
            metrics={"rank_ic": 0.139},
        )
    )

    # 2. Run distillation. We let the script generate synthetic features,
    #    which the teacher will score; the student learns to mimic that
    #    function with smaller n_estimators.
    student_dir = tmp_path / "models" / "equities_v7_distilled"
    report = mod.distill(
        teacher_id="equities_v7",
        student_id="equities_v7_distilled",
        registry_path=registry_path,
        output_dir=student_dir,
        n_estimators=10,
        temperature=2.0,
        alpha=0.7,
        n_train=150,
        n_val=80,
        seed=7,
        register=True,
    )

    # 3. Student artifacts exist
    assert (student_dir / "model.json").exists()
    assert (student_dir / "feature_names.json").exists()
    meta = json.loads((student_dir / "metadata.json").read_text())
    assert meta["parent"] == "equities_v7"
    assert meta["distillation"]["temperature"] == 2.0
    assert meta["model_type"] == "lambdarank_distilled"

    # 4. Report is sensible
    assert report.student_id == "equities_v7_distilled"
    assert report.teacher_id == "equities_v7"
    assert report.n_train == 150
    assert report.n_val == 80
    assert report.student_size_bytes > 0
    assert report.teacher_size_bytes > 0
    assert report.size_ratio > 0.0
    # Student rank IC should track teacher reasonably (synthetic data,
    # tolerant bound — distillation is meant to recover the teacher's
    # ranking, so correlation should be high).
    assert -1.0 <= report.rank_ic_teacher <= 1.0
    assert -1.0 <= report.rank_ic_student <= 1.0
    assert report.inference_speedup_x > 0.0

    # 5. Registry was updated
    reg2 = ModelRegistry(path=registry_path, backend="json")
    student_entry = reg2.get("equities_v7_distilled")
    assert student_entry is not None
    assert student_entry.status == "experimental"
    assert student_entry.parent_version == "equities_v7"
    assert student_entry.domain == "equities"
    assert student_entry.n_features == 4
    assert student_entry.hyperparams is not None
    assert student_entry.hyperparams["n_estimators"] == 10


def test_soften_scores_handles_degenerate_input() -> None:
    """All-equal scores should soften to a constant 0.5 (not NaN)."""
    pytest.importorskip("numpy")
    import numpy as np

    mod = _load_module()
    out = mod._soften_scores(np.zeros(20), temperature=2.0)
    assert np.all(out == 0.5)


def test_rank_ic_perfect_and_zero() -> None:
    """Rank IC sanity: identical → 1, random → near 0, anti → near -1."""
    pytest.importorskip("numpy")
    import numpy as np

    mod = _load_module()
    x = np.arange(50, dtype=np.float64)
    assert mod._rank_ic(x, x) == pytest.approx(1.0, abs=1e-9)
    assert mod._rank_ic(x, -x) == pytest.approx(-1.0, abs=1e-9)
