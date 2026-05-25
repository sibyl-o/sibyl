"""Tests for the deep-hedger dashboard status helper."""

from __future__ import annotations

import json

from sibyl.trading.hedging.status import deep_hedger_status


def _write_log(path, records) -> None:
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n")


def test_empty_when_nothing_present(tmp_path) -> None:
    s = deep_hedger_status(cycle_log_path=tmp_path / "none.jsonl", models_root=tmp_path / "models")
    assert s["log_present"] is False
    assert s["any_promoted"] is False
    assert s["underlyings"] == {}


def test_fallback_when_no_prod_weights(tmp_path) -> None:
    log = tmp_path / "cycle.jsonl"
    _write_log(
        log,
        [
            {
                "ts": "2026-05-25T00:00:00+00:00",
                "underlying": "BTC",
                "gate": {"passed": False, "reason": "insufficient_dl_experts"},
                "promoted": False,
                "eval": {"nn_cvar_95": 800, "analytical_cvar_95": 1000, "improvement_pct": 20},
                "calibration": {"source": "realized_and_term", "calibrated": True},
            }
        ],
    )
    s = deep_hedger_status(cycle_log_path=log, models_root=tmp_path / "models")
    btc = s["underlyings"]["BTC"]
    assert btc["active_path"] == "analytical_fallback"
    assert btc["prod_weights_present"] is False
    assert btc["gate_reason"] == "insufficient_dl_experts"
    assert btc["improvement_pct"] == 20
    assert s["any_promoted"] is False


def test_nn_path_when_prod_weights_present(tmp_path) -> None:
    models = tmp_path / "models"
    (models / "SPY").mkdir(parents=True)
    (models / "SPY" / "hedge_weights.json").write_text("{}")
    log = tmp_path / "cycle.jsonl"
    _write_log(
        log,
        [
            {
                "ts": "t",
                "underlying": "SPY",
                "gate": {"passed": True, "reason": "bypassed"},
                "promoted": True,
            }
        ],
    )
    s = deep_hedger_status(cycle_log_path=log, models_root=models)
    assert s["underlyings"]["SPY"]["active_path"] == "nn"
    assert s["any_promoted"] is True


def test_latest_record_wins(tmp_path) -> None:
    log = tmp_path / "cycle.jsonl"
    _write_log(
        log,
        [
            {"underlying": "BTC", "gate": {"reason": "no_eval"}},
            {"underlying": "BTC", "gate": {"reason": "insufficient_dl_experts"}},
        ],
    )
    s = deep_hedger_status(cycle_log_path=log, models_root=tmp_path / "m")
    assert s["underlyings"]["BTC"]["gate_reason"] == "insufficient_dl_experts"
