"""Tests for scripts/refit_rolling_calibrators.py (importlib-loaded — not on path)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path


def _load():
    p = Path(__file__).resolve().parents[4] / "scripts" / "refit_rolling_calibrators.py"
    spec = importlib.util.spec_from_file_location("refit_rolling_calibrators", p)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["refit_rolling_calibrators"] = mod
    spec.loader.exec_module(mod)
    return mod


def _ledger(path, model_id, n=400, pos_rate=0.3, prob=0.65):
    lines = [
        json.dumps(
            {
                "model_id": model_id,
                "signal_predicted_prob": prob,
                "actual_outcome_yes": i < int(n * pos_rate),
                "settled_at": "2026-06-10T00:00:00+00:00",
            }
        )
        for i in range(n)
    ]
    path.write_text("\n".join(lines))


def test_model_dir_resolves_arch_subdir(tmp_path):
    m = _load()
    md = m.model_dir_for(tmp_path, "crypto_tft_v17")
    assert md == tmp_path / "crypto_tft_v17" / "tft"
    # Unparseable id → falls back to the bare model dir.
    assert m.model_dir_for(tmp_path, "weird") == tmp_path / "weird"


def test_refit_one_writes_sidecar(tmp_path):
    m = _load()
    led = tmp_path / "vo.jsonl"
    _ledger(led, "crypto_tft_v17", n=400)
    rec = m.refit_one(
        "crypto_tft_v17", outcomes_path=str(led), window_days=365, models_root=str(tmp_path)
    )
    assert rec["status"] == "written"
    assert rec["n_updates"] == 400
    assert (tmp_path / "crypto_tft_v17" / "tft" / "rolling_calibrator.json").exists()


def test_refit_one_skips_when_insufficient(tmp_path):
    m = _load()
    led = tmp_path / "vo.jsonl"
    _ledger(led, "crypto_tft_v17", n=50)  # < MIN_ROWS
    rec = m.refit_one(
        "crypto_tft_v17", outcomes_path=str(led), window_days=365, models_root=str(tmp_path)
    )
    assert rec["status"] == "skipped"


def test_main_runs_over_model_list(tmp_path, capsys):
    m = _load()
    led = tmp_path / "vo.jsonl"
    _ledger(led, "crypto_tft_v17", n=400)
    rc = m.main(
        [
            "--models",
            "crypto_tft_v17,crypto_mamba_v17",
            "--outcomes-path",
            str(led),
            "--models-root",
            str(tmp_path),
            "--window-days",
            "365",
        ]
    )
    assert rc == 0
    out = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
    by_id = {r["model_id"]: r for r in out}
    assert by_id["crypto_tft_v17"]["status"] == "written"  # has ledger rows
    assert by_id["crypto_mamba_v17"]["status"] == "skipped"  # no rows
