"""#2328: no test — and no subprocess a test spawns — may write the real
autopilot audit trail.

``retrain_loop._DEFAULT_AUDIT_PATH`` is relative ("data/audit_trail.jsonl"), and
``configs/autopilot.toml`` names the same path, so a canary_check / run_once that
does not pass its own audit_path appends to the trail of whatever checkout it runs
in — which put 15 fake crypto_v2 promotions into gmk's real trail. Two layers,
both in ``tests/conftest.py``:

* the ENVIRONMENT: ``SIBYL_AUTOPILOT_AUDIT_PATH`` points at a session tmp dir, and
  retrain_loop reads it ahead of both the default and the TOML — so a subprocess
  (``test_equities_v8c_canary_decision.py`` spawns the real ``sibyl autopilot
  canary``) inherits the redirect;
* in-process: ``_append_audit`` is wrapped so an explicit relative default lands
  in tmp and any write that resolves inside the checkout fails loudly.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

import sibyl.autopilot.retrain_loop as retrain_loop
from sibyl.autopilot.retrain_loop import AutopilotConfig, canary_check
from sibyl.models.registry import ModelRegistry

_CHECKOUT = Path(__file__).resolve().parents[3]
_ENV = "SIBYL_AUTOPILOT_AUDIT_PATH"


def _state(path: Path) -> tuple:
    if not path.exists():
        return (False, None, None)
    st = path.stat()
    return (True, st.st_size, st.st_mtime_ns)


def _outside_checkout(path: str | Path) -> bool:
    p = Path(path).resolve()
    return p != _CHECKOUT and _CHECKOUT not in p.parents


@pytest.fixture
def real_trail() -> Path:
    return Path.cwd() / retrain_loop._DEFAULT_AUDIT_PATH


def test_the_session_redirect_is_armed() -> None:
    assert os.environ.get(_ENV), "tests/conftest.py must export the audit-path redirect"
    assert _outside_checkout(os.environ[_ENV])


def test_a_default_config_writes_the_redirect_not_the_checkout(
    tmp_path: Path, real_trail: Path
) -> None:
    before = _state(real_trail)
    cfg = AutopilotConfig()
    assert cfg.audit_path == os.environ[_ENV]
    now = datetime(2001, 2, 3, 4, 5, 6, tzinfo=UTC)
    registry = ModelRegistry(path=tmp_path / "registry.json", backend="json")
    assert canary_check("equities", cfg, registry, now=now)["decision"] == "no_shadow"
    assert _state(real_trail) == before, "the checkout's real audit trail was written"
    records = [json.loads(line) for line in Path(cfg.audit_path).read_text().splitlines()]
    assert now.isoformat() in [r["ts"] for r in records]


def test_the_toml_audit_path_is_overridden_too() -> None:
    """configs/autopilot.toml sets audit_path = "data/audit_trail.jsonl"; the CLI
    loads it, so the redirect must win over the file as well."""
    cfg = AutopilotConfig.load(_CHECKOUT / "configs" / "autopilot.toml")
    assert cfg.audit_path == os.environ[_ENV]


def test_a_subprocess_inherits_the_redirect() -> None:
    """The class the in-process wrap cannot see: a child process."""
    code = (
        "from sibyl.autopilot.retrain_loop import AutopilotConfig\n"
        "print(AutopilotConfig().audit_path)\n"
        "print(AutopilotConfig.load('configs/autopilot.toml').audit_path)\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], cwd=_CHECKOUT, capture_output=True, text=True, check=True
    ).stdout.split()
    assert out == [os.environ[_ENV]] * 2


def test_an_explicit_relative_default_is_redirected_in_process(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, real_trail: Path
) -> None:
    before = _state(real_trail)
    base = tmp_path_factory.getbasetemp()
    dirs_before = {d.resolve() for d in base.glob("audit_trail*")}  # pytest adds a *current link
    cfg = AutopilotConfig(audit_path=retrain_loop._DEFAULT_AUDIT_PATH)
    registry = ModelRegistry(path=tmp_path / "registry.json", backend="json")
    now = datetime(2002, 3, 4, 5, 6, 7, tzinfo=UTC)
    canary_check("equities", cfg, registry, now=now)
    assert _state(real_trail) == before
    new_dirs = {d.resolve() for d in base.glob("audit_trail*")} - dirs_before
    assert len(new_dirs) == 1, new_dirs
    (landed,) = new_dirs
    records = [json.loads(line) for line in (landed / "audit_trail.jsonl").read_text().splitlines()]
    assert [r["ts"] for r in records] == [now.isoformat()]


def test_a_write_inside_the_checkout_fails_loudly() -> None:
    target = _CHECKOUT / "data" / f"never_written_by_tests_{uuid.uuid4().hex}.jsonl"
    with pytest.raises(AssertionError, match="#2328"):
        retrain_loop._append_audit(target, {"event": "must_not_land"})
    assert not target.exists()


def test_control_production_keeps_its_paths_when_the_env_is_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Must pass before and after: with no override, the default and the TOML
    value are exactly what production uses."""
    monkeypatch.delenv(_ENV, raising=False)
    assert AutopilotConfig().audit_path == "data/audit_trail.jsonl"
    cfg = AutopilotConfig.load(_CHECKOUT / "configs" / "autopilot.toml")
    assert cfg.audit_path == "data/audit_trail.jsonl"


def test_control_a_tmp_audit_path_is_written_as_given(tmp_path: Path) -> None:
    """Must pass before and after: explicit tmp paths are untouched by the guard."""
    target = tmp_path / "trail.jsonl"
    retrain_loop._append_audit(target, {"event": "ok"})
    assert json.loads(target.read_text().splitlines()[0])["event"] == "ok"
