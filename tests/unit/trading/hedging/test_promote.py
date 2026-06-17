"""Tests for gated staging→production weight promotion."""

from __future__ import annotations

import json

from sibyl.trading.hedging.promote import promote_if_gated

_GOOD_EVAL = {
    "nn_cvar_95": 800.0,
    "analytical_cvar_95": 1000.0,
    "improvement_pct": 20.0,
}


def _stage(models_root, underlying: str, *, with_eval: bool = True) -> None:
    staging = models_root / underlying / "staging"
    staging.mkdir(parents=True)
    (staging / "hedge_weights.json").write_text(json.dumps({"layers": []}))
    (staging / "hedge_normalizer.json").write_text(json.dumps({"means": [], "stds": []}))
    if with_eval:
        (staging / "eval.json").write_text(json.dumps(_GOOD_EVAL))


def test_missing_staging_is_noop(tmp_path) -> None:
    result = promote_if_gated("BTC", models_root=tmp_path)
    assert result.promoted is False
    assert result.reason == "missing_staging_artifacts"
    assert not result.prod_weights_path.exists()


def test_gate_held_does_not_write_prod(tmp_path) -> None:
    _stage(tmp_path, "BTC")
    # Real default gate: 0 DL experts in a (nonexistent) registry → holds.
    result = promote_if_gated(
        "BTC",
        models_root=tmp_path,
        dl_expert_count_fn=lambda: 0,
        settlement_stats_fn=lambda: (500, 5),
    )
    assert result.promoted is False
    assert result.reason == "insufficient_dl_experts"
    assert not result.prod_weights_path.exists()


def test_gate_passed_promotes(tmp_path) -> None:
    _stage(tmp_path, "BTC")
    result = promote_if_gated(
        "BTC",
        models_root=tmp_path,
        dl_expert_count_fn=lambda: 5,
        settlement_stats_fn=lambda: (100, 3),
        diversity_fn=lambda: (True, 0.4, 5),  # v1.2 §5 diversity precondition
    )
    assert result.promoted is True
    assert result.reason == "passed"
    assert result.prod_weights_path.exists()
    assert (tmp_path / "BTC" / "hedge_normalizer.json").exists()


def test_promote_is_idempotent(tmp_path) -> None:
    _stage(tmp_path, "BTC")
    kwargs = dict(
        models_root=tmp_path,
        dl_expert_count_fn=lambda: 5,
        settlement_stats_fn=lambda: (100, 3),
        diversity_fn=lambda: (True, 0.4, 5),  # v1.2 §5 diversity precondition
    )
    first = promote_if_gated("BTC", **kwargs)
    second = promote_if_gated("BTC", **kwargs)
    assert first.promoted and second.promoted
    assert second.prod_weights_path.exists()


def test_bypass_promotes_without_signal(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("SIBYL_DEEP_HEDGER_BYPASS_GATE", "1")
    _stage(tmp_path, "SPY", with_eval=False)
    result = promote_if_gated("SPY", models_root=tmp_path)
    assert result.promoted is True
    assert result.reason == "bypassed"
    assert result.prod_weights_path.exists()
