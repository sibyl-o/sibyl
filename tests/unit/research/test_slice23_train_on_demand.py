"""Slice 2/3: feature_additions train-on-demand wiring.

These tests cover the path that lets a ``feature_additions`` challenger score a
*trained variant* (that can beat v7) instead of the byte-identical parent:

- ``process_ticket`` lifts ``feature_additions`` from the registered spec into
  the scorer payload (mirrors the existing ``feature_subset``/``model_id_filter``
  lifts).
- ``_equities_scorer`` trains a cheap variant on first encounter, points
  ``model_dir`` at it, and is *fail-soft* + guarded against an un-materializable
  addition (which would otherwise score a silent parent-clone).

The trainer + scorer are mocked here — real training is data-dependent and
exercised operationally on gmk.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace


def _load_tournament_round():
    """Load scripts/tournament_round.py via importlib.

    The ``scripts/`` directory is not on sys.path under the full pytest suite, so
    a direct ``from scripts.tournament_round import ...`` fails there (it only
    works under ``python -m pytest`` from the repo root). Mirrors the convention
    in ``tests/unit/scripts/test_seed_equities_challenger.py``. The module is
    registered in ``sys.modules`` before exec because it defines a module-level
    ``@dataclass`` (``RoundOutcome``) whose annotation resolution looks itself up
    in ``sys.modules`` during decoration.
    """
    repo_root = Path(__file__).resolve().parents[3]
    spec = importlib.util.spec_from_file_location(
        "tournament_round", repo_root / "scripts" / "tournament_round.py"
    )
    assert spec and spec.loader, "could not locate tournament_round.py"
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_process_ticket_lifts_feature_additions(tmp_path):
    process_ticket = _load_tournament_round().process_ticket
    from sibyl.research.tournament import ChallengerSpec, EquityTournament, RoundResult

    t = EquityTournament(state_path=tmp_path / "s.json")
    t.register_challenger(
        ChallengerSpec(
            name="add-cand",
            parent_model_id="equities_v7",
            feature_additions=["short_interest_zscore"],
        )
    )
    captured: dict = {}

    def _fake_scorer(payload, as_of):
        captured.update(payload)
        return RoundResult(
            challenger_name="add-cand",
            round_at=as_of,
            ic=0.1,
            n_observations=10,
            n_tickers=10,
        )

    class _Q:
        def complete(self, *a, **k):  # noqa: D401 — test stub
            pass

    ticket = SimpleNamespace(
        ticket_id=1, payload={"domain": "equities", "challenger_name": "add-cand"}
    )
    process_ticket(
        ticket,
        target_domain="equities",
        tournament=t,
        scorer=_fake_scorer,
        queue=_Q(),
        as_of="2026-01-01",
        dry_run=False,
    )
    assert captured.get("feature_additions") == ["short_interest_zscore"]


def _write_features(d: Path, names) -> None:
    d.mkdir(parents=True, exist_ok=True)
    (d / "feature_names.json").write_text(json.dumps(list(names)))


def test_additions_trains_variant_and_points_model_dir(tmp_path, monkeypatch):
    import sibyl.research.tournament_registry as treg

    parent = tmp_path / "models" / "equities_v7"
    _write_features(parent, ["a", "b", "c"])
    monkeypatch.chdir(tmp_path)

    trained: dict = {}

    def _fake_train(*, spec, parent_model_dir, output_dir, **k):
        trained["called"] = True
        # simulate the variant the trainer writes: parent + the addition
        _write_features(Path(output_dir), ["a", "b", "c", "short_interest_zscore"])
        return {"rank_ic": 0.16}

    monkeypatch.setattr(treg, "train_challenger_model", _fake_train, raising=True)

    seen: dict = {}

    def _fake_score(**k):
        seen.update(k)
        from sibyl.research.tournament import RoundResult

        return RoundResult(
            challenger_name=k["challenger_name"],
            round_at=k["as_of"],
            ic=0.16,
            n_observations=10,
            n_tickers=10,
        )

    monkeypatch.setattr(treg, "score_round_for_challenger", _fake_score, raising=True)

    payload = {
        "challenger_name": "add-cand",
        "parent_model_id": "equities_v7",
        "feature_additions": ["short_interest_zscore"],
        "horizon_days": 252,
    }
    treg._equities_scorer(payload, as_of="2026-06-16")
    assert trained.get("called") is True  # trained on-demand
    assert seen["model_dir"].endswith("models/add-cand")  # scored the VARIANT
    assert seen["feature_subset"] is None  # variant already has the features


def test_additions_skip_train_when_variant_exists(tmp_path, monkeypatch):
    import sibyl.research.tournament_registry as treg

    _write_features(tmp_path / "models" / "equities_v7", ["a", "b"])
    _write_features(tmp_path / "models" / "add-cand", ["a", "b", "short_interest_zscore"])
    monkeypatch.chdir(tmp_path)
    called = {"train": False}

    def _boom_train(**k):
        called["train"] = True
        raise AssertionError("should not retrain a cached variant")

    monkeypatch.setattr(treg, "train_challenger_model", _boom_train, raising=True)
    seen: dict = {}

    def _fake_score(**k):
        seen.update(k)
        from sibyl.research.tournament import RoundResult

        return RoundResult(
            challenger_name=k["challenger_name"],
            round_at=k["as_of"],
            ic=0.1,
            n_observations=5,
            n_tickers=5,
        )

    monkeypatch.setattr(treg, "score_round_for_challenger", _fake_score, raising=True)
    treg._equities_scorer(
        {
            "challenger_name": "add-cand",
            "parent_model_id": "equities_v7",
            "feature_additions": ["short_interest_zscore"],
        },
        as_of="2026-06-16",
    )
    assert called["train"] is False  # cached, no retrain
    assert seen["model_dir"].endswith("models/add-cand")  # still scores the variant


def test_unmaterializable_additions_fall_back_to_parent(tmp_path, monkeypatch):
    import sibyl.research.tournament_registry as treg

    _write_features(tmp_path / "models" / "equities_v7", ["a", "b", "c"])
    monkeypatch.chdir(tmp_path)

    def _fake_train(*, spec, parent_model_dir, output_dir, **k):
        # trainer drops the un-computable addition → variant == parent features
        _write_features(Path(output_dir), ["a", "b", "c"])
        return {}

    monkeypatch.setattr(treg, "train_challenger_model", _fake_train, raising=True)
    seen: dict = {}

    def _fake_score(**k):
        seen.update(k)
        from sibyl.research.tournament import RoundResult

        return RoundResult(
            challenger_name=k["challenger_name"],
            round_at=k["as_of"],
            ic=0.1,
            n_observations=5,
            n_tickers=5,
        )

    monkeypatch.setattr(treg, "score_round_for_challenger", _fake_score, raising=True)
    result = treg._equities_scorer(
        {
            "challenger_name": "add-cand",
            "parent_model_id": "equities_v7",
            "feature_additions": ["bogus_uncomputable"],
        },
        as_of="2026-06-16",
    )
    # E2 clone-guard: an addition that doesn't materialize + no feature_subset is a
    # byte-identical clone — KILLED (ic=None), NEVER scored as the parent baseline (the
    # scorer is not reached, so `seen` stays empty).
    assert result.ic is None
    assert result.n_observations == 0
    assert "non_distinct_clone" in result.notes
    assert seen == {}


def test_train_failure_is_failsoft(tmp_path, monkeypatch):
    import sibyl.research.tournament_registry as treg

    _write_features(tmp_path / "models" / "equities_v7", ["a", "b"])
    monkeypatch.chdir(tmp_path)

    def _boom(**k):
        raise RuntimeError("trainer exploded")

    monkeypatch.setattr(treg, "train_challenger_model", _boom, raising=True)
    seen: dict = {}

    def _fake_score(**k):
        seen.update(k)
        from sibyl.research.tournament import RoundResult

        return RoundResult(
            challenger_name=k["challenger_name"],
            round_at=k["as_of"],
            ic=0.1,
            n_observations=5,
            n_tickers=5,
        )

    monkeypatch.setattr(treg, "score_round_for_challenger", _fake_score, raising=True)
    # must NOT raise (fail-soft). E2: a train FAILURE yields no distinct variant, so
    # with no feature_subset it is a clone → KILLED (ic=None), not the parent baseline.
    result = treg._equities_scorer(
        {
            "challenger_name": "add-cand",
            "parent_model_id": "equities_v7",
            "feature_additions": ["x"],
        },
        as_of="2026-06-16",
    )
    assert result.ic is None  # killed, fail-soft (no raise)
    assert "non_distinct_clone" in result.notes
    assert seen == {}  # scorer never reached


def test_crashed_training_does_not_poison_cache(tmp_path, monkeypatch):
    """A training crash AFTER a partial write must not leave a cached variant dir.

    Without atomic-promote, the trainer writes feature_names.json then crashes,
    leaving models/<challenger>/feature_names.json — which the existence check
    would trust forever (the variant never self-heals). With staging+rename, a
    crash leaves only the staging dir; the final cache dir is never created, so
    the next round retrains.
    """
    import sibyl.research.tournament_registry as treg

    _write_features(tmp_path / "models" / "equities_v7", ["a", "b"])
    monkeypatch.chdir(tmp_path)

    def _crash_after_partial(*, spec, parent_model_dir, output_dir, **k):
        # simulate the trainer writing an early artifact, then dying mid-way
        _write_features(Path(output_dir), ["a", "b", "x"])
        raise RuntimeError("crash after partial write")

    monkeypatch.setattr(treg, "train_challenger_model", _crash_after_partial, raising=True)

    def _fake_score(**k):
        from sibyl.research.tournament import RoundResult

        return RoundResult(
            challenger_name=k["challenger_name"],
            round_at=k["as_of"],
            ic=0.1,
            n_observations=5,
            n_tickers=5,
        )

    monkeypatch.setattr(treg, "score_round_for_challenger", _fake_score, raising=True)
    treg._equities_scorer(
        {
            "challenger_name": "add-cand",
            "parent_model_id": "equities_v7",
            "feature_additions": ["x"],
        },
        as_of="2026-06-16",
    )
    # the final cache dir must NOT have been created from the crashed run, so the
    # next round will retrain instead of trusting a half-written variant.
    assert not (Path("models") / "add-cand" / "feature_names.json").exists()


def test_formula_features_train_and_score_variant(tmp_path, monkeypatch):
    """Approach C-A: a formula challenger trains a variant carrying the formula
    column and scores THAT variant computing the SAME formula (train==score)."""
    import sibyl.research.tournament_registry as treg

    _write_features(tmp_path / "models" / "equities_v7", ["a", "b", "c"])
    monkeypatch.chdir(tmp_path)

    trained_spec = {}

    def _fake_train(*, spec, parent_model_dir, output_dir, **k):
        trained_spec["formula_features"] = spec.formula_features
        # variant trained WITH the formula → its feature_names includes the name
        _write_features(Path(output_dir), ["a", "b", "c", "vol_interaction"])
        return {}

    monkeypatch.setattr(treg, "train_challenger_model", _fake_train, raising=True)
    seen: dict = {}

    def _fake_score(**k):
        seen.update(k)
        from sibyl.research.tournament import RoundResult

        return RoundResult(
            challenger_name=k["challenger_name"],
            round_at=k["as_of"],
            ic=0.16,
            n_observations=10,
            n_tickers=10,
        )

    monkeypatch.setattr(treg, "score_round_for_challenger", _fake_score, raising=True)
    formula = {"name": "vol_interaction", "formula": "ratio(a, b)"}
    treg._equities_scorer(
        {
            "challenger_name": "fcand",
            "parent_model_id": "equities_v7",
            "formula_features": [formula],
            "horizon_days": 252,
        },
        as_of="2026-06-17",
    )
    assert trained_spec["formula_features"] == [formula]  # spec carried the formula to the trainer
    assert seen["model_dir"].endswith("models/fcand")  # scored the trained variant
    assert seen["formula_features"] == [formula]  # SAME formula computed at score (train==score)


def test_nonmaterializable_addition_is_killed_not_scored_as_parent(tmp_path, monkeypatch):
    """E2 clone-guard (flywheel closure): a challenger whose feature_additions DO NOT
    materialize and which has NO feature_subset is byte-identical to the parent. It
    must return ic=None (KILLED) — never the parent's IC — else the tournament cannot
    tell it from the baseline (the degeneracy where every challenger scored -0.1369)."""
    import sibyl.research.tournament_registry as treg

    _write_features(tmp_path / "models" / "equities_v7", ["a", "b", "c"])
    monkeypatch.chdir(tmp_path)

    def _fake_train(*, spec, parent_model_dir, output_dir, **k):
        # trainer could NOT compute the fictional addition → variant == parent features
        _write_features(Path(output_dir), ["a", "b", "c"])
        return {"rank_ic": 0.16}

    monkeypatch.setattr(treg, "train_challenger_model", _fake_train, raising=True)

    scored = {"called": False}

    def _boom_score(**k):
        scored["called"] = True
        raise AssertionError("must NOT score the parent baseline as a challenger")

    monkeypatch.setattr(treg, "score_round_for_challenger", _boom_score, raising=True)

    res = treg._equities_scorer(
        {
            "challenger_name": "fiction-cand",
            "parent_model_id": "equities_v7",
            "feature_additions": ["earnings_drift_5d"],  # not in the extractor catalog
            "horizon_days": 252,
        },
        as_of="2026-06-16",
    )
    assert res.ic is None  # KILLED, not the parent baseline
    assert res.n_observations == 0
    assert "non_distinct_clone" in res.notes
    assert scored["called"] is False  # never reached the scorer


def test_nonmaterializable_addition_with_subset_is_still_scored(tmp_path, monkeypatch):
    """A challenger carrying a feature_subset IS a distinct (restricted) model even if
    its additions don't materialize — the clone-guard must NOT kill it."""
    import sibyl.research.tournament_registry as treg

    _write_features(tmp_path / "models" / "equities_v7", ["a", "b", "c"])
    monkeypatch.chdir(tmp_path)

    def _fake_train(*, spec, parent_model_dir, output_dir, **k):
        _write_features(Path(output_dir), ["a", "b", "c"])  # addition not materialized
        return {"rank_ic": 0.1}

    monkeypatch.setattr(treg, "train_challenger_model", _fake_train, raising=True)
    seen: dict = {}

    def _fake_score(**k):
        seen.update(k)
        from sibyl.research.tournament import RoundResult

        return RoundResult(
            challenger_name=k["challenger_name"],
            round_at=k["as_of"],
            ic=0.05,
            n_observations=8,
            n_tickers=8,
        )

    monkeypatch.setattr(treg, "score_round_for_challenger", _fake_score, raising=True)

    res = treg._equities_scorer(
        {
            "challenger_name": "subset-cand",
            "parent_model_id": "equities_v7",
            "feature_additions": ["earnings_drift_5d"],
            "feature_subset": ["a", "b"],
            "horizon_days": 252,
        },
        as_of="2026-06-16",
    )
    assert res.ic == 0.05  # scored (distinct via subset), NOT killed
    assert seen["feature_subset"] == ["a", "b"]
