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

pytestmark = pytest.mark.usefixtures("registry_metric_policy_evidence")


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


# NOTE: fixture `registered_at` values must post-date the ADR-025 rebaseline
# epoch for mlb/nhl (2026-07-11). `gate_floor_metrics` refuses to build a floor
# from models registered before it — their metrics were fitted on leaked
# features — so a pre-epoch fixture makes every promotion here fail closed with
# "no comparable gate floor" rather than exercising the gate under test.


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
    """Create a temp model dir with the serving bundle's files + a registry entry."""
    mdir = tmp_path / "models" / model_id
    mdir.mkdir(parents=True, exist_ok=True)
    for name in ("win_prob_model.json", "spread_model.json", "total_model.json"):
        (mdir / name).write_text(json.dumps({"dummy": True}))
    (mdir / "feature_names.json").write_text(json.dumps(list(features or {"f0": 1.0})))
    return ModelEntry(
        model_id=model_id,
        domain=domain,
        version=1,
        path=str(mdir),
        status=status,
        trained_at="2026-08-01T00:00:00Z",
        registered_at="2026-08-01T00:00:00Z",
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


@pytest.mark.parametrize("domain", ["nfl", "nhl", "mlb"])
@pytest.mark.parametrize(
    "missing",
    ["win_prob_model.json", "spread_model.json", "total_model.json", "feature_names.json"],
)
def test_incomplete_serve_bundle_cannot_promote(tmp_path, registry, domain, missing):
    """A metric winner must not displace production with an unloadable bundle."""
    from pathlib import Path

    prod = _make_entry(tmp_path, f"{domain}_prod", domain, "production", PROD)
    cand = _make_entry(
        tmp_path,
        f"{domain}_partial",
        domain,
        "experimental",
        {"win_accuracy": 0.60, "win_auc": 0.61, "win_brier": 0.23},
    )
    bundle = Path(cand.path)
    for name in (
        "win_prob_model.json",
        "spread_model.json",
        "total_model.json",
        "feature_names.json",
    ):
        (bundle / name).write_text("[]" if name == "feature_names.json" else "{}")
    (bundle / missing).unlink()
    # Metadata and an experimental multi-target file cannot substitute for the
    # three independent heads required by each sports PredictionModel.load.
    (bundle / "metadata.json").write_text("{}")
    (bundle / "multi_target_model.json").write_text("{}")
    registry.register(prod)
    registry.register(cand)

    result = auto_promote_domain(
        domain,
        candidate_id=cand.model_id,
        registry=registry,
        incumbent_live_counter=_counter(999),
    )
    assert result.promote is False
    assert "artifacts" in result.reason
    assert registry.get_production(domain).model_id == prod.model_id


def test_empty_head_cannot_promote(tmp_path, registry):
    from pathlib import Path

    cand = _make_entry(tmp_path, "nfl_partial", "nfl", "experimental", PROD)
    bundle = Path(cand.path)
    (bundle / "spread_model.json").write_text("")
    (bundle / "total_model.json").write_text("{}")
    (bundle / "feature_names.json").write_text('["f0"]')
    registry.register(cand)
    result = auto_promote_domain("nfl", candidate_id=cand.model_id, registry=registry)
    assert result.promote is False
    assert "artifacts" in result.reason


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
    old.registered_at = "2026-07-21T00:00:00Z"
    new = _make_entry(
        tmp_path,
        "mlb_20260621",
        "mlb",
        "experimental",
        {"win_accuracy": 0.60, "win_auc": 0.60, "win_brier": 0.243},
    )
    new.registered_at = "2026-08-01T00:00:00Z"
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
    # An unresolvable version cannot address a ledger identity — must hold
    # without querying anything.
    prod = _make_entry(tmp_path, "mlb_v2", "mlb", "production", PROD)
    prod.version = None  # type: ignore[assignment]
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


def test_version_zero_is_a_real_identity(tmp_path, registry) -> None:
    # gmk reality (verified live 2026-07-16): mlb_20260712 is version 0 in the
    # PG registry AND its ledger rows carry model_version=0. Version 0 must be
    # queried, not fail-closed — else MLB promotions would wedge forever.
    seen: list[int] = []

    def counter(domain, model_id, version):
        seen.append(version)
        return 60  # window complete

    prod = _make_entry(tmp_path, "mlb_v2", "mlb", "production", PROD)
    prod.version = 0
    registry.register(prod)
    registry.register(_make_entry(tmp_path, "mlb_20260621", "mlb", "experimental", CAND_WINS))
    d = auto_promote_domain(
        "mlb", candidate_id="mlb_20260621", registry=registry, incumbent_live_counter=counter
    )
    assert d.promote is True
    assert seen == [0]


class _FakeLedgerDb:
    """Minimal stand-in for SibylDatabase covering the counter's three queries."""

    def __init__(self, version_rows, distinct_n, has_other_versions):
        self._version_rows = version_rows  # mlb path: rows under the pinned version
        self._distinct_n = distinct_n  # non-mlb path: COUNT(DISTINCT event_ticker)
        self._has_other = has_other_versions  # OTHER-version existence probe

    def fetch_all_dicts(self, sql, params):
        return self._version_rows

    def fetch_one_dict(self, sql, params):
        if "COUNT(DISTINCT" in sql:
            return {"n": self._distinct_n}
        if "model_version != %s" in sql:
            return {"one": 1} if self._has_other else None
        raise AssertionError(f"unexpected query: {sql}")


def _patch_db(monkeypatch, fake) -> None:
    import sibyl.db as sibyl_db

    monkeypatch.setattr(sibyl_db.SibylDatabase, "from_env", classmethod(lambda cls: fake))


class TestZeroVsMismatchProbe:
    """A clean count of 0 under the pinned (model_id, version) is only a
    genuine zero-exempt when NO OTHER version of the model_id has settled rows
    — otherwise the pinned identity is suspect and the count is unverifiable."""

    def test_nonmlb_zero_with_no_rows_anywhere_is_zero(self, monkeypatch):
        from sibyl.autopilot.sports_promotion import _count_incumbent_live_games

        _patch_db(monkeypatch, _FakeLedgerDb([], distinct_n=0, has_other_versions=False))
        assert _count_incumbent_live_games("nhl", "nhl_honest_20260711", 1) == 0

    def test_nonmlb_zero_with_rows_under_other_version_is_mismatch(self, monkeypatch):
        from sibyl.autopilot.sports_promotion import _count_incumbent_live_games

        _patch_db(monkeypatch, _FakeLedgerDb([], distinct_n=0, has_other_versions=True))
        assert _count_incumbent_live_games("nhl", "nhl_honest_20260711", 2) is None

    def test_nonmlb_positive_count_skips_probe(self, monkeypatch):
        from sibyl.autopilot.sports_promotion import _count_incumbent_live_games

        _patch_db(monkeypatch, _FakeLedgerDb([], distinct_n=42, has_other_versions=False))
        assert _count_incumbent_live_games("nhl", "nhl_honest_20260711", 1) == 42

    def test_mlb_no_rows_under_pinned_but_rows_elsewhere_is_mismatch(self, monkeypatch):
        from sibyl.autopilot.sports_promotion import _count_incumbent_live_games

        _patch_db(monkeypatch, _FakeLedgerDb([], distinct_n=0, has_other_versions=True))
        assert _count_incumbent_live_games("mlb", "mlb_20260712", 3) is None

    def test_mlb_no_rows_at_all_is_zero(self, monkeypatch):
        from sibyl.autopilot.sports_promotion import _count_incumbent_live_games

        _patch_db(monkeypatch, _FakeLedgerDb([], distinct_n=0, has_other_versions=False))
        assert _count_incumbent_live_games("mlb", "mlb_20260712", 0) == 0

    def test_mlb_all_lookahead_single_version_is_genuine_zero(self, monkeypatch):
        # The mlb_honest2 class: the pinned (only) version's rows all reduce
        # away as lookahead and no other version exists — a clean count of 0
        # is honest (nothing valid to protect), NOT a version mismatch.
        from datetime import UTC, datetime

        from sibyl.autopilot.sports_promotion import _count_incumbent_live_games

        lookahead = [
            {
                "event_ticker": "KXMLBGAME-26JUL121410LAAMIN",  # starts 18:10 UTC
                "p": 0.6,
                "y": True,
                "predicted_at": datetime(2026, 7, 12, 19, 0, tzinfo=UTC),  # in-play
            }
        ]
        _patch_db(monkeypatch, _FakeLedgerDb(lookahead, distinct_n=0, has_other_versions=False))
        assert _count_incumbent_live_games("mlb", "mlb_honest2_20260711", 0) == 0

    def test_mlb_all_lookahead_with_other_version_rows_is_mismatch(self, monkeypatch):
        # Panel catch (#1375 review): a STALE pinned version whose rows are all
        # lookahead must not zero-exempt when the real clean rows live under a
        # different version — that is the phantom-identity bypass, closed by
        # keying the probe on OTHER versions rather than raw-row presence.
        from datetime import UTC, datetime

        from sibyl.autopilot.sports_promotion import _count_incumbent_live_games

        lookahead = [
            {
                "event_ticker": "KXMLBGAME-26JUL121410LAAMIN",
                "p": 0.6,
                "y": True,
                "predicted_at": datetime(2026, 7, 12, 19, 0, tzinfo=UTC),  # in-play
            }
        ]
        _patch_db(monkeypatch, _FakeLedgerDb(lookahead, distinct_n=0, has_other_versions=True))
        assert _count_incumbent_live_games("mlb", "mlb_20260712", 3) is None

    def test_mlb_clean_rows_counted(self, monkeypatch):
        from datetime import UTC, datetime

        from sibyl.autopilot.sports_promotion import _count_incumbent_live_games

        clean = [
            {
                "event_ticker": "KXMLBGAME-26JUL121410LAAMIN",
                "p": 0.6,
                "y": True,
                "predicted_at": datetime(2026, 7, 12, 12, 0, tzinfo=UTC),  # pre-game
            }
        ]
        _patch_db(monkeypatch, _FakeLedgerDb(clean, distinct_n=0, has_other_versions=True))
        assert _count_incumbent_live_games("mlb", "mlb_20260712", 0) == 1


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
