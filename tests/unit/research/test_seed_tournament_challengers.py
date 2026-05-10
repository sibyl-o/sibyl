"""Tests for scripts/seed_tournament_challengers.py."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from sibyl.research.tournament import ChallengerSpec, Tournament
from sibyl.research.tournament_registry import reset_registry, set_tournament

# Import the script as a module. Lives in scripts/ so isn't on sys.path by default.
_SCRIPT_PATH = Path(__file__).resolve().parents[3] / "scripts" / "seed_tournament_challengers.py"
_spec = importlib.util.spec_from_file_location("seed_tournament_challengers", _SCRIPT_PATH)
assert _spec is not None and _spec.loader is not None
seed_module = importlib.util.module_from_spec(_spec)
sys.modules["seed_tournament_challengers"] = seed_module
_spec.loader.exec_module(seed_module)


@pytest.fixture(autouse=True)
def _isolate_registry():
    """Each test gets a clean tournament registry."""
    reset_registry()
    yield
    reset_registry()


@pytest.fixture
def tmp_tournaments(tmp_path: Path):
    """Wire each domain's tournament instance to a tmp_path state file."""
    instances: dict[str, Tournament] = {}
    for domain in seed_module.DOMAIN_PARENT_MODEL:
        state_path = tmp_path / f"tournament_state_{domain}.json"
        t = Tournament(domain=domain, state_path=state_path)
        set_tournament(domain, t)
        instances[domain] = t
    return instances


def test_seed_domain_writes_canonical_baseline(tmp_tournaments):
    result = seed_module.seed_domain("crypto")
    assert result.startswith("seeded:crypto=")
    t = tmp_tournaments["crypto"]
    assert "crypto_v16b_baseline" in t.state.challengers
    spec_raw = t.state.challengers["crypto_v16b_baseline"]
    assert spec_raw["parent_model_id"] == "crypto_v16b"
    assert spec_raw["active"] is True
    assert "Canonical baseline" in spec_raw["notes"]


def test_seed_domain_is_idempotent(tmp_tournaments):
    first = seed_module.seed_domain("mlb")
    second = seed_module.seed_domain("mlb")
    third = seed_module.seed_domain("mlb")
    assert first.startswith("seeded:mlb=")
    assert second.startswith("already-seeded:mlb=")
    assert third.startswith("already-seeded:mlb=")
    # State file still has exactly one challenger.
    assert len(tmp_tournaments["mlb"].state.challengers) == 1


def test_seed_domain_dry_run_does_not_write(tmp_tournaments):
    result = seed_module.seed_domain("nhl", dry_run=True)
    assert result.startswith("would-seed:nhl=")
    assert tmp_tournaments["nhl"].state.challengers == {}


def test_seed_domain_unsupported_returns_skip(tmp_tournaments):
    # The function path treats unknown domains as a soft skip rather than raising,
    # so callers passing a stale config still get a structured response.
    result = seed_module.seed_domain("politics")
    assert result == "skip:politics=unsupported"


def test_seed_all_seeds_all_seven(tmp_tournaments):
    domains = sorted(seed_module.DOMAIN_PARENT_MODEL.keys())
    results = seed_module.seed_all(domains)
    assert len(results) == 7
    assert all(r.startswith("seeded:") for r in results)
    # Each tournament now has its canonical baseline.
    for domain, parent in seed_module.DOMAIN_PARENT_MODEL.items():
        baseline_name = f"{parent}_baseline"
        assert baseline_name in tmp_tournaments[domain].state.challengers


def test_seed_all_is_idempotent_after_first_run(tmp_tournaments):
    domains = sorted(seed_module.DOMAIN_PARENT_MODEL.keys())
    seed_module.seed_all(domains)
    second = seed_module.seed_all(domains)
    assert all(r.startswith("already-seeded:") for r in second)


def test_cli_main_with_single_domain_prints_status(tmp_tournaments, capsys):
    rc = seed_module.main(["--domain", "weather"])
    assert rc == 0
    out = capsys.readouterr().out.strip().splitlines()
    assert len(out) == 1
    assert out[0].startswith("seeded:weather=")


def test_cli_main_json_emits_summary_line(tmp_tournaments, capsys):
    rc = seed_module.main(["--json"])
    assert rc == 0
    lines = capsys.readouterr().out.strip().splitlines()
    # Last line is the structured JSON summary.
    summary = json.loads(lines[-1])
    assert summary["n_seeded"] == 7
    assert summary["n_already"] == 0
    assert summary["n_skipped"] == 0
    assert summary["dry_run"] is False
    assert sorted(summary["domains"]) == sorted(seed_module.DOMAIN_PARENT_MODEL.keys())


def test_baseline_name_convention():
    assert seed_module._baseline_name("equities_v7") == "equities_v7_baseline"
    assert seed_module._baseline_name("nhl_v1") == "nhl_v1_baseline"


def test_seeded_spec_round_trips_through_challenger_spec(tmp_tournaments):
    """The seeded state must deserialize into a valid ChallengerSpec."""
    seed_module.seed_domain("nfl")
    t = tmp_tournaments["nfl"]
    specs = t.list_challengers(active_only=True)
    assert len(specs) == 1
    assert isinstance(specs[0], ChallengerSpec)
    assert specs[0].name == "nfl_v3_baseline"
    assert specs[0].parent_model_id == "nfl_v3"
