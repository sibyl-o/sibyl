"""scripts/hunt/run_cycle.py: the DRY cycle CLI, driven through ``main()``.

The packet, batch and fake legs are the library test's (``tests/unit/research/
test_hunt_cycle.py``); here the same cycle runs through the CLI with the Fake and Recorded
backends, and the Live backends are swapped for stand-ins to pin the wiring.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from sibyl.research import hunt_cycle as hc

REPO = Path(__file__).resolve().parents[3]


def _load_by_path(name: str, rel: str) -> Any:
    """Import ``REPO/rel`` as module ``name``. By PATH, never ``from tests.unit...``:
    ``tests`` has no ``__init__.py``, so a dotted import resolves against whichever
    checkout's ``tests/unit`` is first on sys.path (run from the primary checkout's cwd,
    it found the primary's, which has no test_hunt_cycle)."""
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_lib = _load_by_path("hunt_cycle_lib_tests", "tests/unit/research/test_hunt_cycle.py")
WEEK = _lib.WEEK
adjudicate_text = _lib.adjudicate_text
build_packet = _lib.build_packet
generator_text = _lib.generator_text
graveyard_extra = _lib.graveyard_extra
make_legs = _lib.make_legs
record_fake_run = _lib.record_fake_run
run = _lib.run
rc_mod = _load_by_path("hunt_run_cycle", "scripts/hunt/run_cycle.py")


@pytest.fixture(autouse=True)
def _no_repo_graveyard_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The CLI's default root is the checkout's reports/hunt: never read it from a test."""
    monkeypatch.setattr(hc, "DEFAULT_GRAVEYARD_ROOT", tmp_path / "default-root")


def _packet(tmp: Path) -> Path:
    d = tmp / "packets" / WEEK / "weather"
    if not d.exists():
        build_packet(tmp / "packets")
    return d


def test_fake_backend_smoke_runs_the_whole_pipeline_to_a_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "runs" / "smoke"
    rc = rc_mod.main(
        ["--packets", str(_packet(tmp_path)), "--run-dir", str(out), "--backend", "fake"]
    )
    assert rc == 0
    report = (out / "report.md").read_text(encoding="utf-8")
    assert "Generated: 0 specs" in report and "(DRY)" in report
    assert (out / "graveyard.jsonl").read_text(encoding="utf-8") == ""
    stdout = capsys.readouterr().out
    assert str(out / "report.md") in stdout
    assert f"survivors: {out / 'survivors.jsonl'}" in stdout
    assert (out / "survivors.jsonl").read_text(encoding="utf-8") == ""


def test_the_cli_loads_prior_run_dirs_from_the_default_root(tmp_path: Path) -> None:
    root = hc.DEFAULT_GRAVEYARD_ROOT
    run(tmp_path, parent="default-root", run_name="c1")
    out = root / "c2"
    rc = rc_mod.main(
        ["--packets", str(_packet(tmp_path)), "--run-dir", str(out), "--backend", "fake"]
    )
    assert rc == 0
    info = json.loads((out / "run.json").read_text(encoding="utf-8"))
    assert (info["graveyard_root"], info["graveyard_root_files"]) == (
        str(root), ["c1/graveyard.jsonl"],
    )  # fmt: skip


def test_the_cli_takes_an_explicit_graveyard_root(tmp_path: Path) -> None:
    root = tmp_path / "elsewhere"
    run(tmp_path, parent="elsewhere", run_name="c1")
    out = tmp_path / "runs" / "c2"
    rc = rc_mod.main(
        ["--packets", str(_packet(tmp_path)), "--run-dir", str(out), "--backend", "fake",
         "--graveyard-root", str(root)]
    )  # fmt: skip
    assert rc == 0
    info = json.loads((out / "run.json").read_text(encoding="utf-8"))
    assert (info["graveyard_root"], info["graveyard_root_files"]) == (
        str(root), ["c1/graveyard.jsonl"],
    )  # fmt: skip


def test_an_explicit_graveyard_root_that_is_not_a_dir_is_refused(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as e:
        rc_mod.main(
            ["--packets", str(_packet(tmp_path)), "--run-dir", str(tmp_path / "r"),
             "--backend", "fake", "--graveyard-root", str(tmp_path / "missing")]
        )  # fmt: skip
    assert e.value.code == 2
    assert not (tmp_path / "r").exists()


def test_recorded_backend_replays_a_cycle_byte_identically(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    res, llm, rt = run(tmp_path)  # the library run with Fakes
    fixtures = tmp_path / "fixtures"
    record_fake_run(fixtures, llm, rt)
    out = tmp_path / "cli" / res.run_dir.name
    rc = rc_mod.main(
        [
            "--packets", str(_packet(tmp_path)), "--run-dir", str(out), "--backend", "recorded",
            "--fixtures", str(fixtures), "--generator-model", "fixture-gen",
            "--adjudicator-model", "fixture-adj", "--graveyard-extra",
            str(tmp_path / "prior_graveyard.jsonl"), "--dry",
        ]
    )  # fmt: skip
    assert rc == 0
    for rel in ("report.md", "graveyard.jsonl", "adjudicate/verdicts.json"):
        assert (out / rel).read_bytes() == (res.run_dir / rel).read_bytes()
    stdout = capsys.readouterr().out
    assert "2 confirmed, 1 refuted, 1 other of 4" in stdout


def test_recorded_miss_is_a_refusal(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = rc_mod.main(
        [
            "--packets", str(_packet(tmp_path)), "--run-dir", str(tmp_path / "r"),
            "--backend", "recorded", "--fixtures", str(tmp_path / "empty"),
        ]
    )  # fmt: skip
    assert rc == 2
    assert "FIXTURE_MISS" in capsys.readouterr().err


def test_recorded_needs_fixtures(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as e:
        rc_mod.main(
            ["--packets", str(_packet(tmp_path)), "--run-dir", str(tmp_path / "r"),
             "--backend", "recorded"]
        )  # fmt: skip
    assert e.value.code == 2


def test_a_tampered_leg_is_refused_by_the_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(req: hc.LlmRequest) -> str:
        raise RuntimeError("crash")

    with pytest.raises(RuntimeError):
        run(tmp_path, llm=hc.FakeHuntLLM(generate=generator_text(), adjudicate=boom))
    run_dir = tmp_path / "runs" / "2026-W42-c1"
    leg = run_dir / "redteam" / "legs" / "Gemini.txt"
    leg.chmod(0o644)
    leg.write_text("edited", encoding="utf-8")
    rc = rc_mod.main(
        [
            "--packets", str(_packet(tmp_path)), "--run-dir", str(run_dir),
            "--backend", "recorded", "--fixtures", str(tmp_path / "none"),
            "--generator-model", "fixture-gen", "--adjudicator-model", "fixture-adj",
            "--graveyard-extra", str(graveyard_extra(tmp_path)),
        ]
    )  # fmt: skip
    assert rc == 2
    assert "RAW_TAMPERED" in capsys.readouterr().err


def test_live_needs_pinned_models(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as e:
        rc_mod.main(
            ["--packets", str(_packet(tmp_path)), "--run-dir", str(tmp_path / "r"),
             "--backend", "live"]
        )  # fmt: skip
    assert e.value.code == 2


def test_live_backend_is_wired_to_the_live_classes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made: dict[str, Any] = {}

    class LLM(hc.FakeHuntLLM):
        def __init__(self, **kw: Any) -> None:
            made["llm"] = kw
            super().__init__(generate=generator_text(), adjudicate=adjudicate_text)

    class Panel(hc.FakeRedTeam):
        def __init__(self, **kw: Any) -> None:
            made["panel"] = kw
            super().__init__(make_legs)

    monkeypatch.setattr(hc, "LiveHuntLLM", LLM)
    monkeypatch.setattr(hc, "LivePanelRedTeam", Panel)
    brief = tmp_path / "brief.txt"
    brief.write_text("LIVE STATE host=x", encoding="utf-8")
    out = tmp_path / "live"
    rc = rc_mod.main(
        [
            "--packets", str(_packet(tmp_path)), "--run-dir", str(out), "--backend", "live",
            "--generator-model", "claude-x", "--adjudicator-model", "claude-y",
            "--state-brief", str(brief), "--reasoning-effort", "max",
        ]
    )  # fmt: skip
    assert rc == 0 and set(made) == {"llm", "panel"}
    info = json.loads((out / "run.json").read_text(encoding="utf-8"))
    assert info["generator_model"] == "claude-x" and info["adjudicator_model"] == "claude-y"
    assert info["reasoning_effort"] == "max"
    req = json.loads((out / "redteam" / "request.json").read_text(encoding="utf-8"))
    assert req["request"]["state_brief"] == "LIVE STATE host=x"


def test_there_is_no_non_dry_mode(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as e:
        rc_mod.main(
            ["--packets", str(_packet(tmp_path)), "--run-dir", str(tmp_path / "r"),
             "--backend", "fake", "--no-dry"]
        )  # fmt: skip
    assert e.value.code == 2


def test_a_non_packet_dir_is_a_refusal(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _packet(tmp_path)
    rc = rc_mod.main(
        ["--packets", str(tmp_path / "packets" / WEEK), "--run-dir", str(tmp_path / "r"),
         "--backend", "fake"]
    )  # fmt: skip
    assert rc == 2
    assert "NOT_A_PACKET_DIR" in capsys.readouterr().err


def test_a_locked_run_dir_is_refused_by_the_cli_before_any_call(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import fcntl
    import os

    out = tmp_path / "runs" / "locked"
    out.mkdir(parents=True)
    fd = os.open(out / "run.lock", os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # another cycle holds the run dir
        rc = rc_mod.main(
            ["--packets", str(_packet(tmp_path)), "--run-dir", str(out), "--backend", "fake"]
        )  # fmt: skip
    finally:
        os.close(fd)
    assert rc == 2
    assert "RUN_DIR_LOCKED" in capsys.readouterr().err
    assert not (out / "manifest.jsonl").exists()
