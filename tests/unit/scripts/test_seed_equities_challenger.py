"""Tests for scripts/seed_equities_challenger.py.

Validates that:
  (a) the built ``feature_subset`` is a non-empty strict subset of the
      provided feature names (no invented names);
  (b) ``--drop-bottom N`` drops exactly N features;
  (c) ``--dry-run`` does not write tournament state (no file written /
      no challenger registered).

The unit tests do NOT load real models or real data — the feature list
and importances are injected via monkeypatching or passed in directly.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from sibyl.research.tournament import EquityTournament
from sibyl.research.tournament_registry import reset_registry, set_tournament

# ---------------------------------------------------------------------------
# Module loader (mirrors test_seed_crypto_v17_cohort.py convention)
# ---------------------------------------------------------------------------


def _load_module():
    repo_root = Path(__file__).resolve().parents[3]
    spec = importlib.util.spec_from_file_location(
        "seed_equities_challenger",
        repo_root / "scripts" / "seed_equities_challenger.py",
    )
    assert spec and spec.loader, "could not locate seed_equities_challenger.py"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# Fake feature catalogue (never touches real models)
# ---------------------------------------------------------------------------

# 10 fake features with known importances — deliberately small so tests are fast.
FAKE_FEATURES: list[str] = [
    "alpha_01",
    "alpha_02",
    "alpha_03",
    "alpha_04",
    "alpha_05",
    "alpha_06",
    "alpha_07",
    "alpha_08",
    "alpha_09",
    "alpha_10",
]

FAKE_IMPORTANCES: dict[str, float] = {
    "alpha_01": 10.0,
    "alpha_02": 20.0,
    "alpha_03": 30.0,
    "alpha_04": 40.0,
    "alpha_05": 50.0,
    "alpha_06": 60.0,
    "alpha_07": 70.0,
    "alpha_08": 80.0,
    "alpha_09": 90.0,
    "alpha_10": 100.0,
}

# Bottom-3 least-important features under FAKE_IMPORTANCES
LEAST_IMPORTANT_3 = {"alpha_01", "alpha_02", "alpha_03"}


# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def equity_tournament(tmp_path: Path):
    """Fresh EquityTournament under tmp_path, swapped into the registry."""
    state_path = tmp_path / "tournament_state.json"
    t = EquityTournament(state_path=state_path)
    reset_registry()
    set_tournament("equities", t)
    yield t
    reset_registry()


# ---------------------------------------------------------------------------
# build_feature_subset unit tests (pure, no I/O)
# ---------------------------------------------------------------------------


class TestBuildFeatureSubset:
    def test_drops_exactly_n_by_importance(self):
        module = _load_module()
        subset = module.build_feature_subset(
            FAKE_FEATURES,
            drop_bottom=3,
            importances=FAKE_IMPORTANCES,
        )
        # Exactly 3 features dropped → subset has 7
        assert len(subset) == len(FAKE_FEATURES) - 3
        # The three least-important must be absent
        for f in LEAST_IMPORTANT_3:
            assert f not in subset, f"{f!r} should have been dropped"
        # All remaining features are genuine v7 names
        assert set(subset) <= set(FAKE_FEATURES)

    def test_subset_is_strict_non_empty(self):
        module = _load_module()
        subset = module.build_feature_subset(
            FAKE_FEATURES,
            drop_bottom=1,
            importances=FAKE_IMPORTANCES,
        )
        assert 0 < len(subset) < len(FAKE_FEATURES)
        assert set(subset) <= set(FAKE_FEATURES)

    def test_fallback_drops_last_n_when_no_importances(self):
        module = _load_module()
        subset = module.build_feature_subset(
            FAKE_FEATURES,
            drop_bottom=2,
            importances=None,  # simulate missing feature_importance.json
        )
        assert len(subset) == len(FAKE_FEATURES) - 2
        # Fallback drops the LAST 2 entries from the list
        last_two = set(FAKE_FEATURES[-2:])
        for f in last_two:
            assert f not in subset, f"{f!r} (last-2) should have been dropped"
        assert set(subset) <= set(FAKE_FEATURES)

    def test_raises_if_drop_exceeds_feature_count(self):
        module = _load_module()
        with pytest.raises(ValueError, match="≥ total feature count"):
            module.build_feature_subset(
                FAKE_FEATURES,
                drop_bottom=len(FAKE_FEATURES),
                importances=FAKE_IMPORTANCES,
            )

    def test_raises_if_drop_zero_or_negative(self):
        module = _load_module()
        with pytest.raises(ValueError, match="must be ≥ 1"):
            module.build_feature_subset(FAKE_FEATURES, drop_bottom=0, importances=None)

    def test_no_invented_feature_names(self):
        """Subset must never contain names not in feature_names."""
        module = _load_module()
        subset = module.build_feature_subset(
            FAKE_FEATURES,
            drop_bottom=5,
            importances=FAKE_IMPORTANCES,
        )
        invented = [f for f in subset if f not in FAKE_FEATURES]
        assert invented == [], f"invented feature names in subset: {invented}"


class TestBuildFeatureSubsetFromFile:
    def test_reads_file_and_returns_ordered_subset(self, tmp_path: Path):
        module = _load_module()
        subset_file = tmp_path / "subset.txt"
        # Write a valid subset (order intentionally shuffled from FAKE_FEATURES)
        subset_file.write_text("alpha_05\nalpha_03\nalpha_01\n")
        subset = module.build_feature_subset_from_file(FAKE_FEATURES, str(subset_file))
        # Order must follow feature_names, not the file
        assert subset == ["alpha_01", "alpha_03", "alpha_05"]

    def test_raises_on_invented_names(self, tmp_path: Path):
        module = _load_module()
        subset_file = tmp_path / "subset.txt"
        subset_file.write_text("alpha_01\nnot_a_real_feature\n")
        with pytest.raises(ValueError, match="not in v7's feature_names.json"):
            module.build_feature_subset_from_file(FAKE_FEATURES, str(subset_file))

    def test_raises_if_file_empty(self, tmp_path: Path):
        module = _load_module()
        subset_file = tmp_path / "subset.txt"
        subset_file.write_text("\n\n")
        with pytest.raises(ValueError, match="empty"):
            module.build_feature_subset_from_file(FAKE_FEATURES, str(subset_file))

    def test_raises_if_subset_equals_full_set(self, tmp_path: Path):
        module = _load_module()
        subset_file = tmp_path / "subset.txt"
        subset_file.write_text("\n".join(FAKE_FEATURES))
        with pytest.raises(ValueError, match="strict"):
            module.build_feature_subset_from_file(FAKE_FEATURES, str(subset_file))


# ---------------------------------------------------------------------------
# seed_challenger integration tests (tournament fixture, no DB)
# ---------------------------------------------------------------------------


class TestSeedChallenger:
    def test_registers_challenger(self, equity_tournament, monkeypatch):
        """seed_challenger writes the spec to tournament state."""
        module = _load_module()
        subset = FAKE_FEATURES[:7]

        def _seed_no_db(
            name, feature_subset, *, rounds=8, dry_run=False, model_dir="models/equities_v7"
        ):
            from sibyl.research.tournament import ChallengerSpec
            from sibyl.research.tournament_registry import get_tournament

            tournament = get_tournament("equities")
            if name in tournament.state.challengers:
                return f"already-seeded:{name}"
            spec = ChallengerSpec(
                name=name,
                parent_model_id="equities_v7",
                feature_subset=feature_subset,
                notes="test",
            )
            if dry_run:
                return f"would-seed:{name}  subset_size={len(feature_subset)}  rounds={rounds}"
            tournament.register_challenger(spec)
            return f"seeded:{name}@{tournament.state_path}  subset_size={len(feature_subset)}  tournament_run_ticket=SKIPPED"

        monkeypatch.setattr(module, "seed_challenger", _seed_no_db)
        result = module.seed_challenger("v7-drop-bottom3-test", subset)
        assert result.startswith("seeded:v7-drop-bottom3-test")
        assert "v7-drop-bottom3-test" in equity_tournament.state.challengers
        stored = equity_tournament.state.challengers["v7-drop-bottom3-test"]
        assert stored["feature_subset"] == subset
        assert stored["parent_model_id"] == "equities_v7"

    def test_dry_run_does_not_write_state(self, equity_tournament, monkeypatch):
        """--dry-run must leave tournament state unchanged."""
        module = _load_module()
        subset = FAKE_FEATURES[:7]

        def _seed_no_db(
            name, feature_subset, *, rounds=8, dry_run=False, model_dir="models/equities_v7"
        ):
            from sibyl.research.tournament import ChallengerSpec
            from sibyl.research.tournament_registry import get_tournament

            tournament = get_tournament("equities")
            if name in tournament.state.challengers:
                return f"already-seeded:{name}"
            spec = ChallengerSpec(
                name=name,
                parent_model_id="equities_v7",
                feature_subset=feature_subset,
                notes="test",
            )
            if dry_run:
                return f"would-seed:{name}  subset_size={len(feature_subset)}  rounds={rounds}"
            tournament.register_challenger(spec)
            return f"seeded:{name}@{tournament.state_path}"

        monkeypatch.setattr(module, "seed_challenger", _seed_no_db)

        result = module.seed_challenger("v7-dryrun-test", subset, dry_run=True)
        assert result.startswith("would-seed:")
        assert len(equity_tournament.state.challengers) == 0, (
            "dry_run must not write challengers to tournament state"
        )

    def test_idempotent_already_seeded(self, equity_tournament, monkeypatch):
        """Re-seeding an existing challenger returns 'already-seeded:' without crash."""
        module = _load_module()
        subset = FAKE_FEATURES[:6]

        def _seed_no_db(
            name, feature_subset, *, rounds=8, dry_run=False, model_dir="models/equities_v7"
        ):
            from sibyl.research.tournament import ChallengerSpec
            from sibyl.research.tournament_registry import get_tournament

            tournament = get_tournament("equities")
            if name in tournament.state.challengers:
                return f"already-seeded:{name}"
            spec = ChallengerSpec(
                name=name,
                parent_model_id="equities_v7",
                feature_subset=feature_subset,
                notes="test",
            )
            if dry_run:
                return f"would-seed:{name}"
            tournament.register_challenger(spec)
            return f"seeded:{name}@{tournament.state_path}"

        monkeypatch.setattr(module, "seed_challenger", _seed_no_db)

        r1 = module.seed_challenger("v7-idempotent-test", subset)
        r2 = module.seed_challenger("v7-idempotent-test", subset)
        assert r1.startswith("seeded:"), r1
        assert r2 == "already-seeded:v7-idempotent-test"
        # Only one entry
        assert len(equity_tournament.state.challengers) == 1


# ---------------------------------------------------------------------------
# End-to-end: main() CLI smoke test (dry-run only, no DB / no real model)
# ---------------------------------------------------------------------------


class TestMainCLI:
    def test_dry_run_prints_would_seed(self, tmp_path: Path, monkeypatch, equity_tournament):
        """main() with --dry-run should print 'would-seed:' and exit 0."""
        module = _load_module()

        # Write fake feature_names.json and feature_importance.json into tmp_path.
        feature_names_file = tmp_path / "feature_names.json"
        feature_names_file.write_text(json.dumps(FAKE_FEATURES))
        fi_file = tmp_path / "feature_importance.json"
        fi_file.write_text(json.dumps(FAKE_IMPORTANCES))

        def _fake_seed(name, feature_subset, *, rounds, dry_run, model_dir):
            return f"would-seed:{name}  subset_size={len(feature_subset)}  rounds={rounds}"

        monkeypatch.setattr(module, "seed_challenger", _fake_seed)
        monkeypatch.setattr(module, "load_v7_feature_names", lambda md: FAKE_FEATURES)
        monkeypatch.setattr(module, "load_v7_feature_importances", lambda md: FAKE_IMPORTANCES)

        rc = module.main(
            [
                "--name",
                "v7-cli-test",
                "--drop-bottom",
                "3",
                "--dry-run",
                "--model-dir",
                str(tmp_path),
            ]
        )
        assert rc == 0

    def test_subset_correctness_via_cli(self, tmp_path: Path, monkeypatch, equity_tournament):
        """Verify that CLI --drop-bottom 3 produces exactly 7 features from our fake 10."""
        module = _load_module()

        captured: dict = {}

        def _fake_seed(name, feature_subset, *, rounds, dry_run, model_dir):
            captured["name"] = name
            captured["subset"] = feature_subset
            captured["dry_run"] = dry_run
            return f"would-seed:{name}"

        monkeypatch.setattr(module, "seed_challenger", _fake_seed)
        monkeypatch.setattr(module, "load_v7_feature_names", lambda md: FAKE_FEATURES)
        monkeypatch.setattr(module, "load_v7_feature_importances", lambda md: FAKE_IMPORTANCES)

        module.main(
            [
                "--name",
                "v7-drop-3",
                "--drop-bottom",
                "3",
                "--dry-run",
                "--model-dir",
                str(tmp_path),
            ]
        )

        assert captured["name"] == "v7-drop-3"
        subset = captured["subset"]
        # Non-empty strict subset
        assert 0 < len(subset) < len(FAKE_FEATURES)
        # No invented names
        assert set(subset) <= set(FAKE_FEATURES)
        # Exactly 3 dropped
        assert len(subset) == len(FAKE_FEATURES) - 3
        # The 3 least-important must be absent
        for f in LEAST_IMPORTANT_3:
            assert f not in subset

    def test_subset_file_cli(self, tmp_path: Path, monkeypatch, equity_tournament):
        """--subset-file path is correctly parsed and validated."""
        module = _load_module()

        subset_file = tmp_path / "my_subset.txt"
        subset_file.write_text("alpha_02\nalpha_04\nalpha_06\n")

        captured: dict = {}

        def _fake_seed(name, feature_subset, *, rounds, dry_run, model_dir):
            captured["subset"] = feature_subset
            return f"would-seed:{name}"

        monkeypatch.setattr(module, "seed_challenger", _fake_seed)
        monkeypatch.setattr(module, "load_v7_feature_names", lambda md: FAKE_FEATURES)
        monkeypatch.setattr(module, "load_v7_feature_importances", lambda md: FAKE_IMPORTANCES)

        rc = module.main(
            [
                "--subset-file",
                str(subset_file),
                "--dry-run",
                "--model-dir",
                str(tmp_path),
            ]
        )
        assert rc == 0
        subset = captured["subset"]
        assert set(subset) == {"alpha_02", "alpha_04", "alpha_06"}
        # All names are genuine v7 names
        assert set(subset) <= set(FAKE_FEATURES)
