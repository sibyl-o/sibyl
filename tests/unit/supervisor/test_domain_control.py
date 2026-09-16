"""Supervisory control requests are domain-scoped and separate from risk latches."""

import json

import pytest

from sibyl.architect.actions import ActionCatalog


def test_pause_writes_only_the_requested_domain(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    catalog = ActionCatalog(dry_run=False)
    assert catalog.execute({"type": "pause", "domain": "nfl"})
    path = tmp_path / "data/domain_controls/nfl.json"
    assert path.exists()
    request = json.loads(path.read_text())
    assert request["domain"] == "nfl"
    assert request["paused"] is True
    assert request["revision"]
    assert not (tmp_path / "data/monitor_overrides.json").exists()


def test_resume_cannot_change_another_domain_or_global_risk_override(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    catalog = ActionCatalog(dry_run=False)
    catalog.execute({"type": "pause", "domain": "nfl"})
    catalog.execute({"type": "pause", "domain": "mlb"})
    catalog.execute({"type": "resume", "domain": "nfl"})
    root = tmp_path / "data/domain_controls"
    assert json.loads((root / "nfl.json").read_text())["paused"] is False
    assert json.loads((root / "mlb.json").read_text())["paused"] is True
    assert not (tmp_path / "data/monitor_overrides.json").exists()


@pytest.mark.parametrize("domain", ["", "../nfl", "all", None])
def test_control_rejects_ambiguous_domain(tmp_path, monkeypatch, domain):
    monkeypatch.chdir(tmp_path)
    assert ActionCatalog(dry_run=False).execute({"type": "pause", "domain": domain}) is False
    assert not (tmp_path / "data/domain_controls").exists()


def test_acknowledgment_uses_the_shared_control_directory(tmp_path, monkeypatch):
    from sibyl.supervisor.domain_control import acknowledge, request_pause

    monkeypatch.chdir(tmp_path)
    directory = tmp_path / "shared-controls"
    monkeypatch.setenv("SIBYL_SUPERVISOR_CONTROL_DIR", str(directory))
    request = request_pause("nfl", True, reason="audit")
    acknowledge(request, cancelled=True)
    ack = next((directory / "acks").glob("nfl-*.json"))
    assert json.loads(ack.read_text())["revision"] == request["revision"]
