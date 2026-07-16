"""Tests for the autonomous sports promotion gate.

Covers the pure decision (``evaluate_sports_promotion``) across the win / hold /
bootstrap / fail-closed cases, and the impure ``auto_promote_domain`` end-to-end
against a real json-backed registry (promote flips production; dry-run doesn't;
a regression is held; a missing candidate fails closed).
"""

from __future__ import annotations

import json

import pytest

from sibyl.autopilot.sports_promotion import (
    _resolve_min_incumbent_live_n,
    auto_promote_domain,
    evaluate_sports_promotion,
)
from sibyl.models.registry import ModelEntry, ModelRegistry


def _counter(n: int | None):
    """Stub incumbent-live-game counter (the real one queries the ledger)."""
    return lambda domain, model_id, version: n


def _counter_never_called(*_a):
    raise AssertionError("incumbent live counter must not be invoked on this path")


# --- pure gate: evaluate_sports_promotion ------------------------------------

# A healthy incumbent (mirrors a real sports win_prob model).
PROD = {"win_accuracy": 0.561, "win_auc": 0.564, "win_brier": 0.246}


def test_promote_when_candidate_clears_all_thresholds() -> None:
    # +0.030 acc, +0.030 auc, better brier — the real mlb_v1-vs-v2 case.
    cand = {"win_accuracy": 0.591, "win_auc": 0.594, "win_brier": 0.244}
    d = evaluate_sports_promotion(PROD, cand, n_val_cand=1128)
    assert d.promote is True
    assert d.deltas["auc"] == pytest.approx(0.030, abs=1e-9)


def test_reject_when_acc_gain_insufficient() -> None:
    # AUC clears (+0.030) but acc only +0.005 (< +0.01).
    cand = {"win_accuracy": 0.566, "win_auc": 0.594, "win_brier": 0.244}
    d = evaluate_sports_promotion(PROD, cand, n_val_cand=500)
    assert d.promote is False
    assert "acc" in d.reason


def test_reject_when_auc_gain_insufficient() -> None:
    # acc clears (+0.030) but AUC only +0.005 (< +0.015).
    cand = {"win_accuracy": 0.591, "win_auc": 0.569, "win_brier": 0.244}
    d = evaluate_sports_promotion(PROD, cand, n_val_cand=500)
    assert d.promote is False
    assert "AUC" in d.reason


def test_reject_when_brier_regresses() -> None:
    # acc + auc clear, but brier worsens by +0.02 (> +0.005 tolerance).
    cand = {"win_accuracy": 0.591, "win_auc": 0.594, "win_brier": 0.266}
    d = evaluate_sports_promotion(PROD, cand, n_val_cand=500)
    assert d.promote is False
    assert "Brier" in d.reason


def test_bootstrap_promotes_when_no_incumbent() -> None:
    cand = {"win_accuracy": 0.58, "win_auc": 0.60, "win_brier": 0.24}
    d = evaluate_sports_promotion(None, cand, n_val_cand=500)
    assert d.promote is True
    assert "bootstrap" in d.reason.lower()


def test_bootstrap_rejects_coinflip_candidate() -> None:
    # No incumbent, but the candidate is ~random — must not be enthroned.
    cand = {"win_accuracy": 0.50, "win_auc": 0.51, "win_brier": 0.25}
    d = evaluate_sports_promotion(None, cand, n_val_cand=500)
    assert d.promote is False
    assert "coin flip" in d.reason


def test_failclosed_on_missing_candidate_metric() -> None:
    cand = {"win_accuracy": 0.591, "win_brier": 0.244}  # no auc
    d = evaluate_sports_promotion(PROD, cand, n_val_cand=500)
    assert d.promote is False
    assert "auc" in d.reason


def test_failclosed_on_nan_candidate_metric() -> None:
    cand = {"win_accuracy": 0.591, "win_auc": float("nan"), "win_brier": 0.244}
    d = evaluate_sports_promotion(PROD, cand, n_val_cand=500)
    assert d.promote is False


def test_failclosed_on_tiny_validation_set() -> None:
    cand = {"win_accuracy": 0.591, "win_auc": 0.594, "win_brier": 0.244}
    d = evaluate_sports_promotion(PROD, cand, n_val_cand=10, min_val_samples=100)
    assert d.promote is False
    assert "too few samples" in d.reason


def test_failclosed_when_incumbent_metrics_unreadable() -> None:
    # Incumbent dict has unreadable values → cannot gate → keep incumbent.
    bad_prod = {"win_accuracy": "n/a", "win_auc": None, "win_brier": "x"}
    cand = {"win_accuracy": 0.591, "win_auc": 0.594, "win_brier": 0.244}
    d = evaluate_sports_promotion(bad_prod, cand, n_val_cand=500)
    assert d.promote is False


def test_metric_key_fallbacks() -> None:
    # Non-sports key spelling (accuracy/auc/brier) is honoured too.
    prod = {"accuracy": 0.55, "auc": 0.56, "brier": 0.25}
    cand = {"accuracy": 0.58, "auc": 0.59, "brier": 0.24}
    d = evaluate_sports_promotion(prod, cand, n_val_cand=500)
    assert d.promote is True


# --- impure: auto_promote_domain end-to-end ----------------------------------


def _make_entry(
    tmp_path,
    model_id: str,
    domain: str,
    status: str,
    metrics: dict,
    *,
    n_val: int = 500,
    features: dict[str, float] | None = None,
) -> ModelEntry:
    """Create a temp model dir with a dummy artifact + a registry entry."""
    mdir = tmp_path / "models" / model_id
    mdir.mkdir(parents=True, exist_ok=True)
    (mdir / "win_prob_model.json").write_text(json.dumps({"dummy": True}))
    return ModelEntry(
        model_id=model_id,
        domain=domain,
        version=1,
        path=str(mdir),
        status=status,
        trained_at="2026-06-21T00:00:00Z",
        registered_at="2026-06-21T00:00:00Z",
        n_features=len(features or {}),
        n_val=n_val,
        metrics=metrics,
        feature_importance=features,
    )


@pytest.fixture
def registry(tmp_path, monkeypatch) -> ModelRegistry:
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    # isolate the ADR-025 min-incumbent-window threshold from the ambient env
    monkeypatch.delenv("SIBYL_SPORTS_MIN_INCUMBENT_LIVE_N", raising=False)
    return ModelRegistry(path=tmp_path / "models" / "registry.json")


def test_auto_promote_flips_production(tmp_path, registry) -> None:
    prod = _make_entry(tmp_path, "mlb_v2", "mlb", "production", PROD, features={"x": 1.0})
    cand = _make_entry(
        tmp_path,
        "mlb_20260621",
        "mlb",
        "experimental",
        {"win_accuracy": 0.591, "win_auc": 0.594, "win_brier": 0.244},
        features={"x": 1.0, "home_starter_whiff_pct": 0.5},
    )
    registry.register(prod)
    registry.register(cand)

    d = auto_promote_domain(
        "mlb",
        candidate_id="mlb_20260621",
        registry=registry,
        incumbent_live_counter=_counter(999),  # incumbent window complete
    )

    assert d.promote is True
    assert registry.get("mlb_20260621").status == "production"
    assert registry.get("mlb_v2").status == "deprecated"
    # The newly-fixed feature is surfaced for the audit log.
    assert "home_starter_whiff_pct" in d.new_features


def test_auto_promote_dry_run_does_not_flip(tmp_path, registry) -> None:
    registry.register(_make_entry(tmp_path, "mlb_v2", "mlb", "production", PROD))
    registry.register(
        _make_entry(
            tmp_path,
            "mlb_20260621",
            "mlb",
            "experimental",
            {"win_accuracy": 0.591, "win_auc": 0.594, "win_brier": 0.244},
        )
    )
    d = auto_promote_domain(
        "mlb",
        candidate_id="mlb_20260621",
        registry=registry,
        dry_run=True,
        incumbent_live_counter=_counter(999),
    )
    assert d.promote is True  # decision says yes...
    assert registry.get("mlb_20260621").status == "experimental"  # ...but nothing flipped
    assert registry.get("mlb_v2").status == "production"


def test_auto_promote_holds_when_candidate_worse(tmp_path, registry) -> None:
    registry.register(_make_entry(tmp_path, "mlb_v2", "mlb", "production", PROD))
    registry.register(
        _make_entry(
            tmp_path,
            "mlb_20260621",
            "mlb",
            "experimental",
            {"win_accuracy": 0.55, "win_auc": 0.55, "win_brier": 0.25},  # worse
        )
    )
    d = auto_promote_domain("mlb", candidate_id="mlb_20260621", registry=registry)
    assert d.promote is False
    assert registry.get("mlb_v2").status == "production"


def test_auto_promote_no_candidate_failclosed(tmp_path, registry) -> None:
    registry.register(_make_entry(tmp_path, "mlb_v2", "mlb", "production", PROD))
    d = auto_promote_domain("mlb", candidate_id="does_not_exist", registry=registry)
    assert d.promote is False
    assert "no candidate" in d.reason


def test_auto_promote_resolves_newest_candidate(tmp_path, registry) -> None:
    """Without an explicit id, the newest non-prod model is gated."""
    registry.register(_make_entry(tmp_path, "mlb_v2", "mlb", "production", PROD))
    old = _make_entry(
        tmp_path,
        "mlb_20260601",
        "mlb",
        "experimental",
        {"win_accuracy": 0.591, "win_auc": 0.594, "win_brier": 0.244},
    )
    old.registered_at = "2026-06-01T00:00:00Z"
    new = _make_entry(
        tmp_path,
        "mlb_20260621",
        "mlb",
        "experimental",
        {"win_accuracy": 0.60, "win_auc": 0.60, "win_brier": 0.243},
    )
    new.registered_at = "2026-06-21T00:00:00Z"
    registry.register(old)
    registry.register(new)

    d = auto_promote_domain("mlb", registry=registry, incumbent_live_counter=_counter(999))
    assert d.promote is True
    assert registry.get("mlb_20260621").status == "production"


# --- ADR-025 §4 min-incumbent-window precondition -----------------------------

CAND_WINS = {"win_accuracy": 0.591, "win_auc": 0.594, "win_brier": 0.244}


def _register_pair(tmp_path, registry) -> None:
    registry.register(_make_entry(tmp_path, "mlb_v2", "mlb", "production", PROD))
    registry.register(_make_entry(tmp_path, "mlb_20260621", "mlb", "experimental", CAND_WINS))


def test_hold_while_incumbent_window_accruing(tmp_path, registry) -> None:
    _register_pair(tmp_path, registry)
    d = auto_promote_domain(
        "mlb", candidate_id="mlb_20260621", registry=registry, incumbent_live_counter=_counter(10)
    )
    assert d.promote is False
    assert "still accruing" in d.reason and "metric gate passed" in d.reason
    assert registry.get("mlb_v2").status == "production"  # incumbent untouched
    # the metric gate's evidence is preserved in the held decision
    assert d.deltas["auc"] == pytest.approx(0.030, abs=1e-9)


def test_zero_live_games_does_not_bind(tmp_path, registry) -> None:
    # Off-season / pre-first-settle: no in-flight window to protect.
    _register_pair(tmp_path, registry)
    d = auto_promote_domain(
        "mlb", candidate_id="mlb_20260621", registry=registry, incumbent_live_counter=_counter(0)
    )
    assert d.promote is True
    assert registry.get("mlb_20260621").status == "production"


def test_unknown_count_fails_closed(tmp_path, registry) -> None:
    _register_pair(tmp_path, registry)
    d = auto_promote_domain(
        "mlb",
        candidate_id="mlb_20260621",
        registry=registry,
        incumbent_live_counter=_counter(None),
    )
    assert d.promote is False
    assert "UNKNOWN" in d.reason and "fail-closed" in d.reason
    assert registry.get("mlb_v2").status == "production"


def test_threshold_zero_disables_precondition(tmp_path, registry) -> None:
    _register_pair(tmp_path, registry)
    d = auto_promote_domain(
        "mlb",
        candidate_id="mlb_20260621",
        registry=registry,
        min_incumbent_live_n=0,
        incumbent_live_counter=_counter_never_called,  # short-circuits before counting
    )
    assert d.promote is True


def test_explicit_threshold_satisfied(tmp_path, registry) -> None:
    _register_pair(tmp_path, registry)
    d = auto_promote_domain(
        "mlb",
        candidate_id="mlb_20260621",
        registry=registry,
        min_incumbent_live_n=5,
        incumbent_live_counter=_counter(10),
    )
    assert d.promote is True


def test_counter_not_invoked_when_metric_gate_holds(tmp_path, registry) -> None:
    registry.register(_make_entry(tmp_path, "mlb_v2", "mlb", "production", PROD))
    registry.register(
        _make_entry(
            tmp_path,
            "mlb_20260621",
            "mlb",
            "experimental",
            {"win_accuracy": 0.55, "win_auc": 0.55, "win_brier": 0.25},  # worse
        )
    )
    d = auto_promote_domain(
        "mlb",
        candidate_id="mlb_20260621",
        registry=registry,
        incumbent_live_counter=_counter_never_called,
    )
    assert d.promote is False and "held" in d.reason


def test_counter_not_invoked_on_bootstrap(tmp_path, registry) -> None:
    # No incumbent → nothing to protect; precondition must not fire.
    registry.register(_make_entry(tmp_path, "mlb_20260621", "mlb", "experimental", CAND_WINS))
    d = auto_promote_domain(
        "mlb",
        candidate_id="mlb_20260621",
        registry=registry,
        incumbent_live_counter=_counter_never_called,
    )
    assert d.promote is True


def test_unusable_incumbent_version_fails_closed(tmp_path, registry) -> None:
    # A non-positive/unresolvable version would query a phantom ledger
    # identity, count 0, and silently zero-exempt — must hold instead.
    prod = _make_entry(tmp_path, "mlb_v2", "mlb", "production", PROD)
    prod.version = 0
    registry.register(prod)
    registry.register(_make_entry(tmp_path, "mlb_20260621", "mlb", "experimental", CAND_WINS))
    d = auto_promote_domain(
        "mlb",
        candidate_id="mlb_20260621",
        registry=registry,
        incumbent_live_counter=_counter_never_called,  # must not query a phantom identity
    )
    assert d.promote is False
    assert "identity unverifiable" in d.reason and "fail-closed" in d.reason
    assert registry.get("mlb_v2").status == "production"


def test_resolve_min_incumbent_live_n(monkeypatch) -> None:
    monkeypatch.delenv("SIBYL_SPORTS_MIN_INCUMBENT_LIVE_N", raising=False)
    assert _resolve_min_incumbent_live_n(None) == 50  # default
    assert _resolve_min_incumbent_live_n(7) == 7  # param wins
    assert _resolve_min_incumbent_live_n(-3) == 0  # clamped
    monkeypatch.setenv("SIBYL_SPORTS_MIN_INCUMBENT_LIVE_N", "25")
    assert _resolve_min_incumbent_live_n(None) == 25  # env
    assert _resolve_min_incumbent_live_n(7) == 7  # param still wins
    monkeypatch.setenv("SIBYL_SPORTS_MIN_INCUMBENT_LIVE_N", "garbage")
    assert _resolve_min_incumbent_live_n(None) == 50  # bad env → default
