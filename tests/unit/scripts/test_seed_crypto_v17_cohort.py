"""Tests for scripts/seed_crypto_v17_cohort.py — plan item #2.

Registers 5 v17-cohort challengers (TFT/Mamba/iTransformer/KAN/WaveNet)
into the crypto tournament with the model_id_filter wired up. The seed
script is the substrate layer; actual training is a separate effort.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from sibyl.research.tournament import CryptoTournament
from sibyl.research.tournament_registry import reset_registry, set_tournament


def _load_module():
    """Import scripts/seed_crypto_v17_cohort.py without packaging it."""
    repo_root = Path(__file__).resolve().parents[3]
    spec = importlib.util.spec_from_file_location(
        "seed_crypto_v17_cohort",
        repo_root / "scripts" / "seed_crypto_v17_cohort.py",
    )
    assert spec and spec.loader, "could not locate seed_crypto_v17_cohort.py"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def crypto_tournament(tmp_path: Path):
    """Fresh CryptoTournament under tmp_path, swapped into the registry."""
    state_path = tmp_path / "tournament_state_crypto.json"
    t = CryptoTournament(state_path=state_path)
    reset_registry()
    set_tournament("crypto", t)
    yield t
    reset_registry()


class TestSeed:
    def test_seeds_five_challengers(self, crypto_tournament):
        module = _load_module()
        results = module.seed_all(
            ["tft", "mamba", "itransformer", "kan", "wavenet"], include_baseline=False
        )
        assert all(r.startswith("seeded:") for r in results), results
        assert len(crypto_tournament.state.challengers) == 5
        # Each spec carries model_id_filter == its name (the convention)
        for name, spec in crypto_tournament.state.challengers.items():
            assert spec["model_id_filter"] == name, (name, spec)

    def test_idempotent(self, crypto_tournament):
        module = _load_module()
        first = module.seed_all(["tft"], include_baseline=False)
        second = module.seed_all(["tft"], include_baseline=False)
        assert first[0].startswith("seeded:")
        assert second[0].startswith("already-seeded:")

    def test_dry_run_makes_no_writes(self, crypto_tournament):
        module = _load_module()
        results = module.seed_all(["tft", "mamba"], dry_run=True, include_baseline=False)
        assert all(r.startswith("would-seed:") for r in results)
        assert len(crypto_tournament.state.challengers) == 0

    def test_unknown_architecture_skipped(self, crypto_tournament):
        module = _load_module()
        # Calling seed_all directly with an unrecognized name (arg-parser
        # blocks this at the CLI but the lower-level seam should still
        # report rather than raise).
        results = module.seed_all(["tft", "not_a_real_model"], include_baseline=False)
        assert results[0].startswith("seeded:tft")
        assert results[1].startswith("skip:not_a_real_model")
        assert len(crypto_tournament.state.challengers) == 1

    def test_spec_carries_parent_baseline(self, crypto_tournament):
        module = _load_module()
        module.seed_all(["tft"], include_baseline=False)
        spec = crypto_tournament.state.challengers["crypto_tft_v17"]
        assert spec["parent_model_id"] == "crypto_v16b"
        # Notes mention the architecture so operators can read the
        # leaderboard without grepping the seed script.
        assert "Temporal Fusion Transformer" in spec["notes"]

    def test_v17_specs_tagged_dl_expert(self, crypto_tournament):
        # Every cohort member is a deep net → must carry the dl_expert tag
        # so auto_promote_eligible applies the ADR-005 §5 gate.
        module = _load_module()
        module.seed_all(["tft", "mamba", "itransformer", "kan", "wavenet"], include_baseline=False)
        for name, spec in crypto_tournament.state.challengers.items():
            assert spec["tags"] == ["dl_expert"], (name, spec.get("tags"))

    def test_reseed_retags_legacy_untagged_challenger(self, crypto_tournament):
        # Simulate state seeded BEFORE the tag was added (tags=[]), then
        # re-seed: it must reconcile the tag in place, not skip.
        from sibyl.research.tournament import ChallengerSpec

        legacy = ChallengerSpec(
            name="crypto_tft_v17",
            parent_model_id="crypto_v16b",
            model_id_filter="crypto_tft_v17",
            tags=[],  # the pre-fix state
        )
        crypto_tournament.register_challenger(legacy)
        assert crypto_tournament.state.challengers["crypto_tft_v17"]["tags"] == []

        module = _load_module()
        result = module.seed_all(["tft"], include_baseline=False)
        assert result[0].startswith("retagged:tft="), result
        assert crypto_tournament.state.challengers["crypto_tft_v17"]["tags"] == ["dl_expert"]

    def test_reseed_already_tagged_is_noop(self, crypto_tournament):
        module = _load_module()
        module.seed_all(["tft"], include_baseline=False)  # seeds WITH the tag
        again = module.seed_all(["tft"], include_baseline=False)
        assert again[0].startswith("already-seeded:tft="), again


class TestBaseline:
    """E11: production-baseline challenger for cross-comparison."""

    def test_baseline_seeded_by_default(self, crypto_tournament):
        module = _load_module()
        results = module.seed_all(["tft"])  # default include_baseline=True
        # Baseline result comes first per the seed_all ordering.
        assert results[0].startswith("seeded:baseline=crypto_v16b_baseline")
        # Both the baseline + the 1 architecture landed.
        assert len(crypto_tournament.state.challengers) == 2
        assert "crypto_v16b_baseline" in crypto_tournament.state.challengers
        assert "crypto_tft_v17" in crypto_tournament.state.challengers

    def test_baseline_filters_on_production_model_id(self, crypto_tournament):
        module = _load_module()
        module.seed_all([], include_baseline=True)
        spec = crypto_tournament.state.challengers["crypto_v16b_baseline"]
        # The whole point: filter on the model_id the production paper
        # trader already tags signals with — auto-populating the line.
        assert spec["model_id_filter"] == "crypto_v16b"
        assert spec["parent_model_id"] == "crypto_v16b"

    def test_baseline_idempotent(self, crypto_tournament):
        module = _load_module()
        first = module.seed_all([], include_baseline=True)
        second = module.seed_all([], include_baseline=True)
        assert first[0].startswith("seeded:baseline=")
        assert second[0].startswith("already-seeded:baseline=")

    def test_baseline_skipped_when_flag_off(self, crypto_tournament):
        module = _load_module()
        results = module.seed_all(["tft"], include_baseline=False)
        # The substring "baseline" can appear in pytest's tmp_path
        # (which embeds the test method name) so we check the
        # registered challenger set, which is unambiguous.
        assert "crypto_v16b_baseline" not in crypto_tournament.state.challengers
        # And no result line should start with "seeded:baseline" /
        # "already-seeded:baseline" / "would-seed:baseline" prefixes.
        assert all(not r.split("@", 1)[0].endswith("crypto_v16b_baseline") for r in results)
        assert len(results) == 1
        assert results[0].startswith("seeded:tft=")

    def test_baseline_dry_run(self, crypto_tournament):
        module = _load_module()
        results = module.seed_all([], include_baseline=True, dry_run=True)
        assert results[0].startswith("would-seed:baseline=")
        assert len(crypto_tournament.state.challengers) == 0
