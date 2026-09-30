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
import logging
import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

import sibyl.autopilot.retrain_loop as retrain_loop
from sibyl.autopilot.retrain_loop import AutopilotConfig, canary_check
from sibyl.models.registry import ModelRegistry

_CHECKOUT = Path(__file__).resolve().parents[3]
_ENV = "SIBYL_AUTOPILOT_AUDIT_PATH"
#: Captured when this module is IMPORTED, at collection time, before any fixture
#: runs. tests/conftest.py must export the redirect at ITS import (round 1, DeepSeek).
_AT_IMPORT = (os.environ.get(_ENV), AutopilotConfig().audit_path)


def _state(path: Path) -> tuple:
    if not path.exists():
        return (False, None, None)
    st = path.stat()
    return (True, st.st_size, st.st_mtime_ns)


def _outside_checkout(path: str | Path) -> bool:
    p = Path(path).resolve()
    return p != _CHECKOUT and _CHECKOUT not in p.parents


@pytest.fixture
def real_trail(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """The checkout's real trail, with cwd AT the checkout, so a relative spelling
    names that file from any launch directory (round 2: OpenAI, GLM).

    On a regression a test creates it, and a leftover trail would poison every later
    run, so teardown removes it: this exact path, and only if it did not exist before
    the test (round 2, OpenAI)."""
    monkeypatch.chdir(_CHECKOUT)
    path = _CHECKOUT / retrain_loop._DEFAULT_AUDIT_PATH
    existed = path.exists()
    yield path
    if not existed and path.exists():
        path.unlink()


def test_the_session_redirect_is_armed() -> None:
    assert os.environ.get(_ENV), "tests/conftest.py must export the audit-path redirect"
    assert _outside_checkout(os.environ[_ENV])


def test_the_redirect_is_exported_at_import_not_by_a_fixture() -> None:
    env, audit_path = _AT_IMPORT
    assert env, "no redirect at collection time: conftest must export it when imported"
    assert _outside_checkout(env)
    assert audit_path == env


def test_an_active_override_is_logged_by_name_and_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Honoured, but never silently (round 1: OpenAI, DeepSeek, GLM, Kimi).
    AutopilotConfig() consults it once; load() consults it twice (the default, then
    the TOML), and each time says so."""
    path = str(tmp_path / "redirected.jsonl")
    monkeypatch.setenv(_ENV, path)

    def warnings() -> list[str]:
        return [
            r.getMessage()
            for r in caplog.records
            if r.levelno == logging.WARNING and r.name == retrain_loop.__name__
        ]

    with caplog.at_level(logging.WARNING, logger=retrain_loop.__name__):
        AutopilotConfig()
        assert warnings() == [
            f"autopilot audit trail redirected: {_ENV}={path} (test isolation, #2328)"
        ]
        caplog.clear()
        AutopilotConfig.load(_CHECKOUT / "configs" / "autopilot.toml")
        assert len(warnings()) == 2 and all(_ENV in m and path in m for m in warnings())


def test_control_no_override_no_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv(_ENV, raising=False)
    with caplog.at_level(logging.WARNING, logger=retrain_loop.__name__):
        AutopilotConfig()
        AutopilotConfig.load(_CHECKOUT / "configs" / "autopilot.toml")
    assert not [r for r in caplog.records if "redirected" in r.getMessage()]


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


def test_a_real_cli_child_writes_the_redirect_not_the_checkout(
    tmp_path: Path, real_trail: Path
) -> None:
    """The class the in-process wrap cannot see: a REAL `sibyl autopilot canary`
    child, the entry test_equities_v8c_canary_decision spawns. It is not `python -c`
    and not pytest (round 1, OpenAI): an override gated on "running under a test"
    would pass a `-c` probe and still let this child write the checkout. The child
    loads configs/autopilot.toml, whose audit_path is the checkout's, so it also
    proves the override beats the TOML in a real process."""
    target = tmp_path / f"cli-{uuid.uuid4().hex}.jsonl"
    before = _state(real_trail)
    proc = subprocess.run(
        [
            str(Path(sys.executable).with_name("sibyl")),
            "autopilot",
            "canary",
            "--domain",
            "weather",
            "--dry-run",
        ],
        cwd=_CHECKOUT,
        env={**os.environ, _ENV: str(target), "SIBYL_REGISTRY_BACKEND": "json"},
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert proc.returncode == 0, proc.stderr
    records = [json.loads(line) for line in target.read_text().splitlines()]
    # One event per lane of weather's single-look canary (RSI S3a-2a): P, then S.
    assert [(r["event"], r["domain"], r["decision"]) for r in records] == [
        ("autopilot_canary", "weather", "no_paper_active"),
        ("autopilot_canary", "weather", "no_shadow"),
    ]
    assert _state(real_trail) == before
    assert not real_trail.exists(), "the checkout's data/audit_trail.jsonl was created"


_RESOLVE_BOTH = (
    "from sibyl.autopilot.retrain_loop import AutopilotConfig\n"
    "print(AutopilotConfig().audit_path)\n"
    "print(AutopilotConfig.load('configs/autopilot.toml').audit_path)\n"
)


def _plain_child(env: dict[str, str]) -> list[str]:
    proc = subprocess.run(
        [sys.executable, "-c", _RESOLVE_BOTH],
        cwd=_CHECKOUT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.splitlines()


def test_a_plain_python_child_sees_the_redirect_too(tmp_path: Path) -> None:
    """The other half of the subprocess class (round 2, OpenAI M2). The real-CLI child
    above cannot tell the override from one gated on "running as the sibyl script,
    or under pytest". A plain `python -c` child is neither, and it must resolve the
    redirect, for the default and for the TOML alike."""
    target = str(tmp_path / f"plain-{uuid.uuid4().hex}.jsonl")
    assert _plain_child({**os.environ, _ENV: target}) == [target, target]


def test_control_a_plain_child_without_the_env_resolves_the_checkout_paths() -> None:
    """The probe above is not vacuous: without the override, the same child resolves
    production's paths."""
    env = {k: v for k, v in os.environ.items() if k != _ENV}
    assert _plain_child(env) == ["data/audit_trail.jsonl", "data/audit_trail.jsonl"]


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


@pytest.mark.parametrize("spelling", ["absolute", "dot-relative"])
def test_other_spellings_of_the_checkout_trail_are_redirected_too(
    spelling: str,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    real_trail: Path,
) -> None:
    """The resolve() half of the guard (round 1, Grok). The checkout's trail named
    absolutely, or as ./data/… from the checkout (real_trail sets cwd there), is the
    same file and must land in tmp as well."""
    path = str(real_trail) if spelling == "absolute" else "./" + retrain_loop._DEFAULT_AUDIT_PATH
    before = _state(real_trail)
    base = tmp_path_factory.getbasetemp()
    dirs_before = {d.resolve() for d in base.glob("audit_trail*")}
    cfg = AutopilotConfig(audit_path=path)
    registry = ModelRegistry(path=tmp_path / "registry.json", backend="json")
    now = datetime(2003, 4, 5, 6, 7, 8, tzinfo=UTC)
    canary_check("equities", cfg, registry, now=now)
    assert _state(real_trail) == before
    (landed,) = {d.resolve() for d in base.glob("audit_trail*")} - dirs_before
    records = [json.loads(line) for line in (landed / "audit_trail.jsonl").read_text().splitlines()]
    assert [r["ts"] for r in records] == [now.isoformat()]


def test_a_non_default_toml_audit_path_is_honoured_when_the_env_is_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Behaviour from before this PR, now pinned (round 1, Kimi). The control below
    loads configs/autopilot.toml, whose value EQUALS the default, so it could not tell
    the TOML's audit_path being read from being ignored."""
    monkeypatch.delenv(_ENV, raising=False)
    toml = tmp_path / "autopilot.toml"
    toml.write_text('[defaults]\naudit_path = "/elsewhere/autopilot/trail.jsonl"\n')
    assert AutopilotConfig.load(toml).audit_path == "/elsewhere/autopilot/trail.jsonl"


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
