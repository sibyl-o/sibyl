"""Tests for ``scripts/equities_v8c_canary_decision.py`` (IC-ratio gate)."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import date
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
MODULE_PATH = REPO_ROOT / "scripts" / "equities_v8c_canary_decision.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("equities_v8c_canary_decision", MODULE_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def canary_module():
    return _load_module()


def _soak_df(canary_module, *, ic_v7: float, ic_v8c: float, n_dates: int = 3):
    """Build a soak DataFrame in the new IC schema (one row per variant×date)."""
    import pandas as pd

    rows = []
    base = pd.Timestamp("2026-03-31")
    for d in range(n_dates):
        as_of = (base + pd.Timedelta(days=30 * d)).date().isoformat()
        ratio = ic_v8c / ic_v7 if ic_v7 else 0.0
        rows.append(
            {
                "as_of": as_of,
                "variant": canary_module.V7_VARIANT,
                "n_names": 400,
                "rank_ic": ic_v7,
                "metric": "adjusted",
                "ic_v7": ic_v7,
                "ic_delta": 0.0,
                "rank_ic_ratio": 1.0,
            }
        )
        rows.append(
            {
                "as_of": as_of,
                "variant": canary_module.V8C_VARIANT,
                "n_names": 400,
                "rank_ic": ic_v8c,
                "metric": "adjusted",
                "ic_v7": ic_v7,
                "ic_delta": ic_v8c - ic_v7,
                "rank_ic_ratio": ratio,
            }
        )
    return pd.DataFrame(rows)


def test_evaluate_soak_promotes_when_ratio_above_threshold(canary_module):
    # ic_ratio = 0.15 / 0.13 ≈ 1.15 >= 1.05 → promote
    df = _soak_df(canary_module, ic_v7=0.13, ic_v8c=0.15)
    result = canary_module.evaluate_soak(df)
    assert result["decision"] == "promote"
    assert result["ic_ratio"] == pytest.approx(0.15 / 0.13, abs=1e-6)


def test_evaluate_soak_rejects_real_world_v8c_underperforms(canary_module):
    # The real situation: v8c 0.112 < v7 0.139 → ratio 0.81 → reject.
    df = _soak_df(canary_module, ic_v7=0.139, ic_v8c=0.112)
    result = canary_module.evaluate_soak(df)
    assert result["decision"] == "reject"
    assert result["ic_ratio"] == pytest.approx(0.112 / 0.139, abs=1e-6)


def test_evaluate_soak_rejects_just_below_threshold(canary_module):
    # ratio exactly 1.04 < 1.05 → reject (boundary).
    df = _soak_df(canary_module, ic_v7=0.10, ic_v8c=0.104)
    result = canary_module.evaluate_soak(df)
    assert result["decision"] == "reject"


def test_evaluate_soak_insufficient_data(canary_module):
    import pandas as pd

    df = pd.DataFrame(columns=["as_of", "variant", "rank_ic", "ic_v7", "ic_delta", "rank_ic_ratio"])
    result = canary_module.evaluate_soak(df)
    assert result["decision"] == "insufficient_data"


def test_evaluate_soak_excludes_legacy_raw_rows_from_means(canary_module):
    """E1-OP-5b: pre-#567 raw-scale rows (metric=NaN) must not depress the
    adjusted means. Mixing a 0.02-scale raw row into v7's mean would distort
    the promote ratio."""
    import numpy as np
    import pandas as pd

    df = _soak_df(canary_module, ic_v7=0.139, ic_v8c=0.112)
    legacy = pd.DataFrame(
        [
            {
                "as_of": "2025-12-31",
                "variant": canary_module.V7_VARIANT,
                "n_names": 400,
                "rank_ic": 0.02,  # raw-era scale
                "metric": np.nan,
                "ic_v7": 0.02,
                "ic_delta": 0.0,
                "rank_ic_ratio": 1.0,
            }
        ]
    )
    mixed = pd.concat([legacy, df], ignore_index=True)
    result = canary_module.evaluate_soak(mixed)
    # Means computed over adjusted rows only → identical to the clean frame.
    assert result["ic_v7"] == pytest.approx(0.139)
    assert result["ic_v8c"] == pytest.approx(0.112)
    assert result["decision"] == "reject"


def test_evaluate_soak_legacy_only_rows_are_insufficient(canary_module):
    """A parquet holding only pre-#567 rows (no metric column) must degrade
    to insufficient_data, never decide on the raw scale."""
    import pandas as pd

    rows = []
    for variant in (canary_module.V7_VARIANT, canary_module.V8C_VARIANT):
        rows.append(
            {
                "as_of": "2025-12-31",
                "variant": variant,
                "n_names": 400,
                "rank_ic": 0.02,
                "ic_v7": 0.02,
                "ic_delta": 0.0,
                "rank_ic_ratio": 1.0,
            }
        )
    result = canary_module.evaluate_soak(pd.DataFrame(rows))
    assert result["decision"] == "insufficient_data"


def test_evaluate_soak_both_negative_does_not_misfire_promote(canary_module):
    """Regression: two negative ICs give a spuriously positive ratio. v8c is
    WORSE (more negative) than v7, so the gate must REJECT — not promote on the
    >1 ratio. This is the real gmk case (v7≈-0.002, v8c≈-0.005)."""
    df = _soak_df(canary_module, ic_v7=-0.002, ic_v8c=-0.0046)
    result = canary_module.evaluate_soak(df)
    assert result["decision"] == "reject"
    # ratio is reported but must NOT drive the decision.
    assert result["ic_ratio"] > 1.0  # the spurious-positive ratio
    assert "non-positive" in result["reason"]


def test_evaluate_soak_negative_baseline_is_untrustworthy_window(canary_module):
    """v7 is the proven production model; a non-positive v7 IC means the soak
    window is anomalous, so even a skilled v8c must NOT promote off it."""
    df = _soak_df(canary_module, ic_v7=-0.01, ic_v8c=0.05)
    result = canary_module.evaluate_soak(df)
    assert result["decision"] == "reject"
    assert "non-positive" in result["reason"]


def test_evaluate_soak_skill_floor(canary_module):
    """v8c beats a weak positive v7 by ratio but has no real skill (below the
    floor) → reject."""
    df = _soak_df(canary_module, ic_v7=0.005, ic_v8c=0.015)  # ratio 3.0 but <0.02
    result = canary_module.evaluate_soak(df)
    assert result["decision"] == "reject"
    assert "skill floor" in result["reason"]


def test_run_force_writes_doc_and_jsonl(tmp_path, canary_module):
    df = _soak_df(canary_module, ic_v7=0.13, ic_v8c=0.15)
    parquet = tmp_path / "soak.parquet"
    df.to_parquet(parquet)
    decisions = tmp_path / "decisions.jsonl"
    doc_dir = tmp_path / "docs"

    summary = canary_module.run(
        today=date(2026, 5, 21),
        parquet_path=parquet,
        decisions_path=decisions,
        doc_dir=doc_dir,
        force=True,
        dry_run=True,
    )
    assert summary["decision"] == "promote"
    assert Path(summary["doc_path"]).exists()
    assert decisions.exists()
    # JSONL carries the IC scalars, not the old metric dicts.
    rec = json.loads(decisions.read_text().splitlines()[-1])
    assert "ic_ratio" in rec
    assert "v7_metrics" not in rec


def test_run_refuses_before_soak_end_without_force(tmp_path, canary_module):
    with pytest.raises(RuntimeError, match="before"):
        canary_module.run(
            today=date(2026, 5, 1),
            parquet_path=tmp_path / "missing.parquet",
            decisions_path=tmp_path / "decisions.jsonl",
            doc_dir=tmp_path / "docs",
            force=False,
        )


def test_early_demote_short_circuits(tmp_path, canary_module):
    decisions = tmp_path / "decisions.jsonl"
    decisions.write_text(
        json.dumps(
            {"as_of": "2026-05-18", "decision": "RECOMMENDED_DEMOTE", "reason": "IC floor breach"}
        )
        + "\n"
    )
    parquet = tmp_path / "soak.parquet"
    # Even with a promote-looking parquet, the early-demote line wins.
    df = _soak_df(canary_module, ic_v7=0.10, ic_v8c=0.30)
    df.to_parquet(parquet)
    summary = canary_module.run(
        today=date(2026, 5, 21),
        parquet_path=parquet,
        decisions_path=decisions,
        doc_dir=tmp_path / "docs",
        force=True,
        dry_run=True,
    )
    assert summary["decision"] == "reject"
    assert summary.get("early_demoted") is True
