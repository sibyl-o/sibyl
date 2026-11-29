"""scripts/fix_registry_domain_mislabel.py and scripts/deprecate_registry_junk.py: dry run by
default, X of N with the evidence per row, and an --apply that changes only what the
evidence names (never a delete, never a serving row).

``scripts/`` is not on ``sys.path`` under the full suite, so each module is loaded by path.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from sibyl.models.registry import ModelEntry, ModelRegistry

_SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, _SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


fix = _load("fix_registry_domain_mislabel")
junk = _load("deprecate_registry_junk")


def _entry(model_id: str, domain: str, path: str, status: str = "experimental") -> ModelEntry:
    return ModelEntry(
        model_id=model_id,
        domain=domain,
        version=0,
        path=path,
        status=status,
        trained_at="2026-11-22T04:21:46+00:00",
        registered_at="2026-11-22T04:21:46+00:00",
        n_features=1,
        features=["f"],
        live_validated=True,
        live_validation_note="kept",
    )


@pytest.fixture
def registry(tmp_path: Path) -> ModelRegistry:
    return ModelRegistry(path=tmp_path / "registry.json", backend="json")


def _model_dir(root: Path, name: str, metadata: dict | None) -> str:
    d = root / name
    d.mkdir(parents=True)
    if metadata is not None:
        (d / "metadata.json").write_text(json.dumps(metadata))
    return str(d)


# ── the domain mislabel ───────────────────────────────────────────────────────


def test_mislabel_dry_run_reports_x_of_n_with_evidence(registry, tmp_path, capsys, monkeypatch):
    registry.register(
        _entry("sibyl_autopilot_mlb_1", "nfl", _model_dir(tmp_path, "a", {"metrics": {}}))
    )
    registry.register(_entry("sibyl_autopilot_nhl_2", "nfl", str(tmp_path / "gone")))
    registry.register(_entry("sibyl_autopilot_nfl_3", "nfl", str(tmp_path / "gone3")))
    registry.register(_entry("hedger_v1", "hedging", "models/hedger_v1"))
    monkeypatch.setattr(fix, "ModelRegistry", lambda: registry)
    assert fix.main([]) == 0
    out = capsys.readouterr().out
    assert "2 of 4 rows mislabeled" in out
    assert "of the 3 sibyl_autopilot_* rows: 2 mislabeled" in out
    assert "sibyl_autopilot_mlb_1: nfl -> mlb | metadata.domain=absent | id token=mlb" in out
    assert "sibyl_autopilot_nhl_2: nfl -> nhl | metadata.domain=no file | id token=nhl" in out
    assert "DRY RUN" in out
    assert registry.get("sibyl_autopilot_mlb_1").domain == "nfl"  # nothing written


def test_metadata_naming_another_domain_than_the_id_is_a_conflict_never_written(registry, tmp_path):
    registry.register(
        _entry("sibyl_autopilot_mlb_1", "nfl", _model_dir(tmp_path, "a", {"domain": "nhl"}))
    )
    evidence, n = fix.scan(registry)
    (ev,) = evidence
    assert ev.conflict and not ev.mislabeled and n == 1
    assert fix.apply(registry, evidence) == ([], [])
    assert registry.get("sibyl_autopilot_mlb_1").domain == "nfl"


def test_mislabel_apply_changes_only_the_domain(registry, tmp_path):
    registry.register(_entry("sibyl_autopilot_nhl_2", "nfl", str(tmp_path / "gone")))
    registry.register(_entry("nfl_v9", "nfl", str(tmp_path / "gone9")))
    evidence, _ = fix.scan(registry)
    written, skipped = fix.apply(registry, evidence)
    assert (written, skipped) == (["sibyl_autopilot_nhl_2"], [])
    row = registry.get("sibyl_autopilot_nhl_2")
    assert (row.domain, row.status, row.live_validated, row.live_validation_note) == (
        "nhl",
        "experimental",
        True,
        "kept",
    )
    assert registry.get("nfl_v9").domain == "nfl"


@pytest.mark.parametrize("status", ["production", "shadow_production", "paper_active"])
def test_mislabel_holds_a_serving_row(registry, tmp_path, capsys, monkeypatch, status):
    """A serving row is reported HELD and never re-filed: moving it would move a
    domain's serving row."""
    registry.register(_entry("sibyl_autopilot_nhl_3", "nfl", str(tmp_path / "gone"), status=status))
    registry.register(_entry("sibyl_autopilot_nhl_4", "nfl", str(tmp_path / "gone4")))
    evidence, _ = fix.scan(registry)
    assert fix.apply(registry, evidence) == (["sibyl_autopilot_nhl_4"], [])
    assert registry.get("sibyl_autopilot_nhl_3").domain == "nfl"
    assert registry.get("sibyl_autopilot_nhl_4").domain == "nhl"
    registry.register(_entry("sibyl_autopilot_nhl_5", "nfl", str(tmp_path / "g5"), status=status))
    monkeypatch.setattr(fix, "ModelRegistry", lambda: registry)
    assert fix.main([]) == 0
    out = capsys.readouterr().out
    assert f"sibyl_autopilot_nhl_5: nfl -> nhl HELD ({status}" in out
    assert "of which 2 HELD in a serving tier" in out


def test_mislabel_apply_skips_a_row_that_changed_since_it_was_read(registry, tmp_path):
    registry.register(_entry("sibyl_autopilot_nhl_2", "nfl", str(tmp_path / "gone")))
    evidence, _ = fix.scan(registry)
    registry.promote("sibyl_autopilot_nhl_2", to_status="deprecated")
    written, skipped = fix.apply(registry, evidence)
    assert written == [] and skipped == ["sibyl_autopilot_nhl_2: changed since it was read"]


def test_mislabel_apply_refuses_the_json_backend(registry, monkeypatch, capsys):
    monkeypatch.setattr(fix, "ModelRegistry", lambda: registry)
    assert fix.main(["--apply"]) == 2
    assert "refusing --apply on the json backend" in capsys.readouterr().out


# ── the junk rows ─────────────────────────────────────────────────────────────


def test_junk_dry_run_names_each_class_and_moves_nothing(registry, tmp_path, monkeypatch, capsys):
    registry.register(_entry("ancient_fail", "crypto", "models/ancient_fail", status="failed"))
    registry.register(_entry("sibyl_autopilot_nhl_9", "nhl", "/tmp/sibyl_autopilot_nhl_9_gone"))
    registry.register(
        _entry("sibyl_autopilot_nfl_8", "nfl", "/tmp/sibyl_autopilot_nfl_8", status="deprecated")
    )
    registry.register(_entry("crypto_v5", "crypto", "models/crypto_v5", status="production"))
    monkeypatch.setattr(junk, "ModelRegistry", lambda: registry)
    assert junk.main([]) == 0
    out = capsys.readouterr().out
    assert "fixture: 1 of 4 rows; 1 to deprecate" in out
    assert "tmp_path: 2 of 4 rows; 1 to deprecate" in out
    assert "sibyl_autopilot_nfl_8: already deprecated" in out
    assert registry.get("ancient_fail").status == "failed"


def test_junk_apply_deprecates_with_a_reason_and_holds_serving_rows(registry, tmp_path):
    live = tmp_path / "still_here"
    live.mkdir()
    registry.register(_entry("recent_fail", "crypto", "models/recent_fail", status="failed"))
    registry.register(_entry("sibyl_autopilot_eq_1", "equities", "/tmp/sibyl_autopilot_gone_1"))
    registry.register(_entry("tmp_prod", "nfl", "/tmp/sibyl_autopilot_gone_2", status="production"))
    rows, n = junk.find_junk(registry)
    assert n == 3
    held = next(j for j in rows if j.model_id == "tmp_prod")
    assert held.action.startswith("HELD")
    moved, refused = junk.apply(registry, rows)
    assert sorted(moved) == ["recent_fail", "sibyl_autopilot_eq_1"] and refused == []
    assert registry.get("recent_fail").status == "deprecated"
    assert registry.get("tmp_prod").status == "production"
    (rec,) = registry.transitions("recent_fail", 0)
    assert (rec.from_status, rec.to_status, rec.written_by) == (
        "failed",
        "deprecated",
        "scripts/deprecate_registry_junk.py",
    )
    assert "test fixture" in (rec.reason or "")
    assert registry.get("sibyl_autopilot_eq_1") is not None  # deprecated, never deleted


def test_an_existing_tmp_path_is_left(registry, tmp_path, monkeypatch):
    monkeypatch.setattr(junk, "_exists", lambda p: True)
    registry.register(_entry("sibyl_autopilot_nhl_9", "nhl", "/tmp/sibyl_autopilot_nhl_9"))
    (row,), _ = junk.find_junk(registry)
    assert row.action == "left (the /tmp path still exists)"
    assert junk.apply(registry, [row]) == ([], [])
