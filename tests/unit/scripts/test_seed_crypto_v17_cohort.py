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
        results = module.seed_all(["tft", "mamba", "itransformer", "kan", "wavenet"])
        assert all(r.startswith("seeded:") for r in results), results
        assert len(crypto_tournament.state.challengers) == 5
        # Each spec carries model_id_filter == its name (the convention)
        for name, spec in crypto_tournament.state.challengers.items():
            assert spec["model_id_filter"] == name, (name, spec)

    def test_idempotent(self, crypto_tournament):
        module = _load_module()
        first = module.seed_all(["tft"])
        second = module.seed_all(["tft"])
        assert first[0].startswith("seeded:")
        assert second[0].startswith("already-seeded:")

    def test_dry_run_makes_no_writes(self, crypto_tournament):
        module = _load_module()
        results = module.seed_all(["tft", "mamba"], dry_run=True)
        assert all(r.startswith("would-seed:") for r in results)
        assert len(crypto_tournament.state.challengers) == 0

    def test_unknown_architecture_skipped(self, crypto_tournament):
        module = _load_module()
        # Calling seed_all directly with an unrecognized name (arg-parser
        # blocks this at the CLI but the lower-level seam should still
        # report rather than raise).
        results = module.seed_all(["tft", "not_a_real_model"])
        assert results[0].startswith("seeded:tft")
        assert results[1].startswith("skip:not_a_real_model")
        assert len(crypto_tournament.state.challengers) == 1

    def test_spec_carries_parent_baseline(self, crypto_tournament):
        module = _load_module()
        module.seed_all(["tft"])
        spec = crypto_tournament.state.challengers["crypto_tft_v17"]
        assert spec["parent_model_id"] == "crypto_v16b"
        # Notes mention the architecture so operators can read the
        # leaderboard without grepping the seed script.
        assert "Temporal Fusion Transformer" in spec["notes"]
