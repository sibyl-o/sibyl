"""Tests for ``scripts/equities_v8c_soak_monitor.py`` (offline walk-forward IC).

The monitor scores the v7 + v8c model dirs via
``score_round_for_challenger``. Tests inject a stub ``score_fn`` so no
real equities price data / model artifacts are needed.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
MODULE_PATH = REPO_ROOT / "scripts" / "equities_v8c_soak_monitor.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("equities_v8c_soak_monitor", MODULE_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def soak_module():
    return _load_module()


# ------------------------------------------------------------- stub scorer


class _StubRound:
    """Mimics tournament.RoundResult — only the fields the monitor reads."""

    def __init__(self, ic: float | None, n_observations: int = 400):
        self.ic = ic
        self.n_observations = n_observations


def _make_score_fn(ic_by_variant: dict[str, float | None]):
    """Return a score_fn that yields a fixed IC per challenger_name."""

    def _fn(
        *,
        challenger_name: str,
        model_dir: str,
        as_of: str,
        horizon_days: int,
        data_dir: str,
        target_metric: str,
    ):
        # E1-OP-5b: the monitor must pin the metric explicitly, never
        # rely on score_round_for_challenger's default (which already
        # changed once underneath this pipeline, in #567).
        assert target_metric == "adjusted"
        return _StubRound(ic_by_variant.get(challenger_name))

    return _fn


def _registry(tmp_path: Path) -> Path:
    """Write a minimal registry.json with v7 + v8c entries."""
    reg = tmp_path / "registry.json"
    reg.write_text(
        json.dumps(
            {
                "equities_v7": {"domain": "equities", "status": "production", "path": "models/v7"},
                "equities_v8c": {
                    "domain": "equities",
                    "status": "shadow_production",
                    "path": "models/v8c",
                },
            }
        )
    )
    return reg


# --------------------------------------------------------------- date helper


def test_trailing_month_end_dates_are_past_and_ordered(soak_module):
    now = datetime(2026, 5, 31, tzinfo=UTC)
    dates = soak_module.trailing_month_end_dates(now=now, n=3)
    assert len(dates) == 3
    # Oldest-first (chronological) for clean parquet appends.
    assert dates == sorted(dates)
    # Each is ≥ the 252d horizon in the past (no truncated forward window).
    for d in dates:
        assert (now.date() - d).days >= soak_module.DEFAULT_HORIZON_DAYS


# --------------------------------------------------------------- run() / IC


def test_run_writes_ic_rows_for_both_variants(tmp_path, soak_module):
    now = datetime(2026, 5, 31, tzinfo=UTC)
    score_fn = _make_score_fn({"equities_baseline": 0.139, "equities_v8c_shadow": 0.112})
    out_parquet = tmp_path / "soak.parquet"

    summary = soak_module.run(
        now=now,
        parquet_path=out_parquet,
        decisions_path=tmp_path / "decisions.jsonl",
        registry_path=_registry(tmp_path),
        n_dates=3,
        score_fn=score_fn,
        fire_webhook=False,
    )

    assert out_parquet.exists()
    # 2 variants × 3 dates
    assert summary["rows_written"] == 6
    assert summary["n_dates"] == 3

    import pandas as pd

    df = pd.read_parquet(out_parquet)
    assert set(df["variant"]) == {"equities_baseline", "equities_v8c_shadow"}
    # No phantom-fill columns remain.
    assert "n_fills" not in df.columns
    assert "rank_ic" in df.columns

    v8c = df[df["variant"] == "equities_v8c_shadow"]
    assert v8c["rank_ic"].iloc[0] == pytest.approx(0.112)
    # ic_ratio = 0.112 / 0.139 ≈ 0.806 → decision-grade, not zero.
    assert v8c["rank_ic_ratio"].iloc[0] == pytest.approx(0.112 / 0.139, abs=1e-6)
    assert v8c["ic_delta"].iloc[0] == pytest.approx(0.112 - 0.139, abs=1e-9)
    # E1-OP-5b: every written row carries metric provenance.
    assert (df["metric"] == "adjusted").all()


def test_run_is_idempotent_same_dates(tmp_path, soak_module):
    now = datetime(2026, 5, 31, tzinfo=UTC)
    score_fn = _make_score_fn({"equities_baseline": 0.139, "equities_v8c_shadow": 0.112})
    out_parquet = tmp_path / "soak.parquet"
    kwargs = dict(
        now=now,
        parquet_path=out_parquet,
        decisions_path=tmp_path / "decisions.jsonl",
        registry_path=_registry(tmp_path),
        n_dates=3,
        score_fn=score_fn,
        fire_webhook=False,
    )
    for _ in range(3):
        soak_module.run(**kwargs)

    import pandas as pd

    df = pd.read_parquet(out_parquet)
    # 3 reruns over the same 3 dates → still 6 rows (idempotent overwrite).
    assert len(df) == 6


def test_run_resolves_model_dirs_from_registry(tmp_path, soak_module):
    """A missing model id raises a clear KeyError, not a silent zero."""
    now = datetime(2026, 5, 31, tzinfo=UTC)
    reg = tmp_path / "registry.json"
    reg.write_text(json.dumps({"equities_v7": {"path": "models/v7"}}))  # no v8c
    with pytest.raises(KeyError, match="equities_v8c"):
        soak_module.run(
            now=now,
            parquet_path=tmp_path / "soak.parquet",
            decisions_path=tmp_path / "decisions.jsonl",
            registry_path=reg,
            n_dates=1,
            score_fn=_make_score_fn({"equities_baseline": 0.13}),
            fire_webhook=False,
        )


def test_none_ic_maps_to_zero(tmp_path, soak_module):
    """score_round_for_challenger returns ic=None when <2 names; we store 0.0."""
    now = datetime(2026, 5, 31, tzinfo=UTC)
    score_fn = _make_score_fn({"equities_baseline": None, "equities_v8c_shadow": None})
    out_parquet = tmp_path / "soak.parquet"
    soak_module.run(
        now=now,
        parquet_path=out_parquet,
        decisions_path=tmp_path / "decisions.jsonl",
        registry_path=_registry(tmp_path),
        n_dates=1,
        score_fn=score_fn,
        fire_webhook=False,
    )
    import pandas as pd

    df = pd.read_parquet(out_parquet)
    assert (df["rank_ic"] == 0.0).all()


# --------------------------------------------------------------- early-stop


def test_check_early_stop_trips_after_two_bad_dates(tmp_path, soak_module):
    import pandas as pd

    rows = [
        {
            "as_of": d,
            "variant": "equities_v8c_shadow",
            "n_names": 400,
            "rank_ic": 0.05,  # below the 0.08 floor
            "metric": "adjusted",
            "ic_v7": 0.14,
            "ic_delta": -0.09,
            "rank_ic_ratio": 0.36,
        }
        for d in ("2026-03-31", "2026-04-30")
    ]
    pd.DataFrame(rows).to_parquet(tmp_path / "soak.parquet")
    tripped, reason = soak_module.check_early_stop(tmp_path / "soak.parquet")
    assert tripped
    assert "below" in reason.lower()


def test_check_early_stop_not_tripped_when_healthy(tmp_path, soak_module):
    import pandas as pd

    rows = [
        {
            "as_of": d,
            "variant": "equities_v8c_shadow",
            "n_names": 400,
            "rank_ic": 0.15,
            "metric": "adjusted",
            "ic_v7": 0.14,
            "ic_delta": 0.01,
            "rank_ic_ratio": 1.07,
        }
        for d in ("2026-03-31", "2026-04-30")
    ]
    pd.DataFrame(rows).to_parquet(tmp_path / "soak.parquet")
    tripped, _ = soak_module.check_early_stop(tmp_path / "soak.parquet")
    assert not tripped


def test_check_early_stop_ignores_legacy_raw_rows(tmp_path, soak_module):
    """Pre-#567 rows (raw-return Spearman, no metric column) sit ~7x lower
    than adjusted rank_ic and would trip the floor spuriously — they must
    be excluded, degrading to 'insufficient history' (fail-safe)."""
    import pandas as pd

    rows = [
        {
            "as_of": d,
            "variant": "equities_v8c_shadow",
            "n_names": 400,
            "rank_ic": 0.02,  # raw-scale: looks below the 0.08 floor
            "ic_v7": 0.025,
            "ic_delta": -0.005,
            "rank_ic_ratio": 0.8,
        }
        for d in ("2026-03-31", "2026-04-30")
    ]
    pd.DataFrame(rows).to_parquet(tmp_path / "soak.parquet")  # no metric column
    tripped, reason = soak_module.check_early_stop(tmp_path / "soak.parquet")
    assert not tripped
    assert "insufficient" in reason.lower()


def test_check_early_stop_insufficient_history(tmp_path, soak_module):
    tripped, reason = soak_module.check_early_stop(tmp_path / "missing.parquet")
    assert not tripped
    assert "insufficient" in reason.lower()


def test_run_writes_demote_when_ic_below_floor(tmp_path, soak_module):
    """End-to-end: a sub-floor v8c IC over the scored dates files a DEMOTE."""
    now = datetime(2026, 5, 31, tzinfo=UTC)
    score_fn = _make_score_fn({"equities_baseline": 0.14, "equities_v8c_shadow": 0.04})
    out_parquet = tmp_path / "soak.parquet"
    decisions = tmp_path / "decisions.jsonl"
    summary = soak_module.run(
        now=now,
        parquet_path=out_parquet,
        decisions_path=decisions,
        registry_path=_registry(tmp_path),
        n_dates=2,
        score_fn=score_fn,
        fire_webhook=False,
    )
    assert summary["demote_recommended"] is True
    assert decisions.exists()
    assert "RECOMMENDED_DEMOTE" in decisions.read_text()
