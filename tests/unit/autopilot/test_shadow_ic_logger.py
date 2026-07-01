"""A5 shadow live-IC logger — pins the OOS/settle window logic + the paired dual-model
persist that feeds the shadow→production gate (ADR-021).

The slow scorer/persist are injected seams; the real-data path is an integration test.
"""

from __future__ import annotations

from types import SimpleNamespace

from sibyl.autopilot import shadow_ic_logger as sil

# ── settleable_oos_rebalances (pure) ──────────────────────────────────


def test_window_is_settleable_and_oos():
    # trained 2024-01-01; horizon 63d; today 2026-07-01. Every returned as_of must be
    # (a) settle-able: as_of + 63d + buffer <= today, and (b) OOS: as_of > 2024-01-01.
    folds = sil.settleable_oos_rebalances(
        as_of_end="2026-07-01", trained_at="2024-01-01T00:00:00+00:00", horizon_days=63
    )
    assert folds, "expected a non-empty OOS-settle-able window"
    import pandas as pd

    for f in folds:
        assert pd.Timestamp(f) > pd.Timestamp("2024-01-01")  # OOS
        assert pd.Timestamp(f) + pd.Timedelta(days=63 + 5) <= pd.Timestamp("2026-07-01")  # settled
    # most-recent first, stepping back a week
    assert folds[0] > folds[1]
    assert (pd.Timestamp(folds[0]) - pd.Timestamp(folds[1])).days == 7


def test_model_younger_than_horizon_has_no_settleable_points():
    # trained 2026-04-13, 252d horizon, today 2026-07-01 → no as_of can be both
    # > 2026-04-13 AND settle-able (needs as_of + 252d <= today). Empty, not error.
    folds = sil.settleable_oos_rebalances(
        as_of_end="2026-07-01", trained_at="2026-04-13T00:00:00+00:00", horizon_days=252
    )
    assert folds == []


def test_short_horizon_accrues_for_a_recent_model():
    # Same recent model, 63d horizon → a handful of settle-able OOS weeks DO exist.
    folds = sil.settleable_oos_rebalances(
        as_of_end="2026-07-01", trained_at="2026-04-13T00:00:00+00:00", horizon_days=63
    )
    assert len(folds) >= 1
    import pandas as pd

    assert pd.Timestamp(folds[0]) > pd.Timestamp("2026-04-13")


def test_max_points_caps_the_window():
    folds = sil.settleable_oos_rebalances(
        as_of_end="2026-07-01", trained_at="2020-01-01", horizon_days=63, max_points=3
    )
    assert len(folds) == 3


# ── record_shadow_ic_series (seams injected) ──────────────────────────


def _registry(*, production, shadow):
    return SimpleNamespace(
        get_production=lambda d: production,
        get_shadow_production=lambda d: shadow,
    )


def _model(model_id, *, version=1, trained_at="2024-01-01T00:00:00+00:00", path=None):
    return SimpleNamespace(
        model_id=model_id, version=version, trained_at=trained_at, path=path or f"models/{model_id}"
    )


def test_no_shadow_is_a_clean_noop():
    reg = _registry(production=_model("equities_v7"), shadow=None)
    calls: list = []
    summary = sil.record_shadow_ic_series(
        db=object(),
        registry=reg,
        as_of_end="2026-07-01",
        _score_fn=lambda **k: calls.append(k),
        _persist_fn=lambda *a, **k: calls.append(k),
        _universe_hash_fn=lambda: "uhash",
    )
    assert summary.reason == "no_shadow_model"
    assert summary.total_written == 0
    assert calls == []  # never scored anything


def test_both_models_scored_and_persisted_with_shared_universe_hash():
    reg = _registry(
        production=_model("equities_v7", version=7),
        shadow=_model("equities_v8", version=8),
    )
    persisted: list = []

    def _score(*, challenger_name, model_dir, as_of, horizon_days, data_dir):
        return SimpleNamespace(
            ic=0.10 if challenger_name == "equities_v8" else 0.08, n_observations=430
        )

    def _persist(
        db,
        *,
        model_id,
        model_version,
        rank_ic,
        n_observations,
        window_anchor,
        horizon_bucket,
        window_days,
        universe_hash,
        **k,
    ):
        persisted.append((model_id, model_version, horizon_bucket, rank_ic, universe_hash))

    summary = sil.record_shadow_ic_series(
        db=object(),
        registry=reg,
        as_of_end="2026-07-01",
        horizons=(63,),  # one horizon for a compact assertion
        max_points_per_horizon=2,
        _score_fn=_score,
        _persist_fn=_persist,
        _universe_hash_fn=lambda: "UHASH",
    )
    # BOTH models persisted, 2 points each (max_points), all with the SAME universe_hash
    prod_rows = [p for p in persisted if p[0] == "equities_v7"]
    shadow_rows = [p for p in persisted if p[0] == "equities_v8"]
    assert len(prod_rows) == 2
    assert len(shadow_rows) == 2
    assert all(p[4] == "UHASH" for p in persisted)  # shared hash → gate-pairable
    assert summary.points_written == {"equities_v7": {"63d": 2}, "equities_v8": {"63d": 2}}
    assert summary.total_written == 4


def test_none_ic_rebalances_skipped_not_persisted():
    reg = _registry(production=_model("equities_v7"), shadow=_model("equities_v8"))
    persisted: list = []
    summary = sil.record_shadow_ic_series(
        db=object(),
        registry=reg,
        as_of_end="2026-07-01",
        horizons=(63,),
        max_points_per_horizon=2,
        _score_fn=lambda **k: SimpleNamespace(ic=None, n_observations=1),  # degenerate cohort
        _persist_fn=lambda *a, **k: persisted.append(k),
        _universe_hash_fn=lambda: "u",
    )
    assert persisted == []
    assert summary.total_written == 0
    assert summary.skipped_no_ic == 4  # 2 models × 2 rebalances, all None


def test_model_without_trained_at_is_skipped_failclosed():
    # A model with no trained_at can't be proven OOS → refuse to score it (no leak).
    reg = _registry(
        production=_model("equities_v7", trained_at="2024-01-01"),
        shadow=_model("equities_v8h", trained_at=""),  # missing cutoff
    )
    scored: list = []
    summary = sil.record_shadow_ic_series(
        db=object(),
        registry=reg,
        as_of_end="2026-07-01",
        horizons=(63,),
        max_points_per_horizon=1,
        _score_fn=lambda **k: (
            scored.append(k["challenger_name"]) or SimpleNamespace(ic=0.1, n_observations=5)
        ),
        _persist_fn=lambda *a, **k: None,
        _universe_hash_fn=lambda: "u",
    )
    assert "equities_v8h" not in scored  # never scored the cutoff-less model
    assert summary.skipped_no_cutoff == 1


def test_score_error_is_failsoft_per_point():
    reg = _registry(production=_model("equities_v7"), shadow=_model("equities_v8"))

    def _boom(**k):
        raise RuntimeError("scorer exploded")

    summary = sil.record_shadow_ic_series(
        db=object(),
        registry=reg,
        as_of_end="2026-07-01",
        horizons=(63,),
        max_points_per_horizon=1,
        _score_fn=_boom,
        _persist_fn=lambda *a, **k: None,
        _universe_hash_fn=lambda: "u",
    )
    # a scoring error drops the point, never raises
    assert summary.total_written == 0
    assert summary.reason == "ok"


def test_non_equities_domain_is_noop():
    summary = sil.record_shadow_ic_series(
        db=object(), registry=_registry(production=None, shadow=None), domain="crypto"
    )
    assert summary.reason == "non_equities_domain"
