"""The 2026-11-28 domain-mislabel fix: 27 of the 50 ``sibyl_autopilot_*`` rows filed under
nfl on gmk were mlb (9) and nhl (18). The scanner matched a domain PREFIX and defaulted to
nfl, and an autopilot id starts with no domain; the mlb/nhl trainers wrote none into
metadata.json; and ``_detect_new_model_id`` then could not see the nhl candidate."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.autopilot.retrain_loop import _detect_new_model_id
from sibyl.models.registry import (
    ModelEntry,
    ModelRegistry,
    _scan_model_dir,
    infer_artifact_domain,
)


@pytest.mark.parametrize(
    ("model_id", "path", "want"),
    [
        ("sibyl_autopilot_mlb_1788063809", None, "mlb"),
        ("sibyl_autopilot_nhl_1795321047", "/tmp/sibyl_autopilot_nhl_1795321047", "nhl"),
        ("sibyl_autopilot_nfl_1795313355", None, "nfl"),
        ("crypto_tft_v17", None, "crypto"),
        ("mlb_20260712", None, "mlb"),
        ("economics_bayesian_20261101_0300", None, "economics"),
        ("game_outcome_v2", "src/sibyl/domains/nfl/models/game_outcome_v2", "nfl"),
        ("game_outcome_v2", "/home/sibyl/sibyl/models/game_outcome_v2", None),
        ("nflx_momentum_v1", None, None),  # a token, not a substring
        ("mlb_vs_nhl_v1", None, None),  # two domains named: ambiguous
        ("sector_etf_v1", "models/_archive/sector_etf_v1", None),
    ],
)
def test_infer_artifact_domain(model_id: str, path: str | None, want: str | None) -> None:
    assert infer_artifact_domain(model_id, path) == want


def _sports_dir(root: Path, name: str, metadata: dict) -> Path:
    d = root / name
    d.mkdir(parents=True)
    (d / "metadata.json").write_text(json.dumps(metadata))
    (d / "win_prob_model.json").write_text("{}")
    return d


@pytest.mark.parametrize(
    ("name", "metadata", "want"),
    [
        ("sibyl_autopilot_mlb_1788063809", {"metrics": {}}, "mlb"),
        ("sibyl_autopilot_nhl_1795321047", {"metrics": {}}, "nhl"),
        ("sibyl_autopilot_nhl_1", {"domain": "nhl", "metrics": {}}, "nhl"),
        # The trainer's own record wins over the id.
        ("sibyl_autopilot_mlb_2", {"domain": "nhl", "metrics": {}}, "nhl"),
        # NFL's own artifact family keeps its legacy filing.
        ("game_outcome_v2", {"metrics": {}}, "nfl"),
        # Nothing names a domain: never a guess.
        ("candidate_7", {"metrics": {}}, "unknown"),
    ],
)
def test_the_scanner_files_by_the_record_then_the_name(
    tmp_path: Path, name: str, metadata: dict, want: str
) -> None:
    entry = _scan_model_dir(_sports_dir(tmp_path, name, metadata))
    assert entry is not None and entry.domain == want


def _entry(model_id: str, domain: str) -> ModelEntry:
    return ModelEntry(
        model_id=model_id,
        domain=domain,
        version=0,
        path=f"/tmp/{model_id}",
        status="experimental",
        trained_at="2026-11-22T04:21:46+00:00",
        registered_at="2026-11-22T04:21:46+00:00",
        n_features=1,
        features=["f"],
    )


def test_detect_finds_the_dir_the_trainer_was_told_to_write(tmp_path: Path) -> None:
    reg = ModelRegistry(path=tmp_path / "registry.json", backend="json")
    reg.register(_entry("sibyl_autopilot_nhl_1795321047", "nhl"))
    got = _detect_new_model_id(
        "nhl", "", reg, set(), expected_model_id="sibyl_autopilot_nhl_1795321047"
    )
    assert got == "sibyl_autopilot_nhl_1795321047"


def test_detect_never_takes_the_expected_row_under_another_domain(tmp_path: Path) -> None:
    """The pre-fix row (nhl filed under nfl) is not an nhl candidate."""
    reg = ModelRegistry(path=tmp_path / "registry.json", backend="json")
    reg.register(_entry("sibyl_autopilot_nhl_1795321047", "nfl"))
    got = _detect_new_model_id(
        "nhl", "", reg, set(), expected_model_id="sibyl_autopilot_nhl_1795321047"
    )
    assert got is None
