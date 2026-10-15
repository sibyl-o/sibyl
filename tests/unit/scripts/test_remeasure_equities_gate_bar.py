"""The gate-bar re-measure driver (PREREG 2026-10-14, step S3).

What it must do, each driven through `main()` with a fake runner standing in for the
`sibyl train equities` process (no real training here):
  * train exactly the pre-registered seeds, in order, through the real CLI's flags;
  * refuse a store that does not match its manifest, before any compute;
  * record a FAILED draw and never re-roll it; stop with no bar past one failure;
  * take the max of rank_ic and of rank_ic_ir SEPARATELY;
  * never write under <repo>/models (models/equities_v7/metadata.json included);
  * refuse to run S5 without a passing S4 bound to the same store, date, code and env pins;
  * stop when the store or the code moves mid-run, or an artifact contradicts its flags;
  * set no bar when any draw injected PG-adopted features (their values are not frozen);
  * record every split-geometry field the promotion gate compares as gate_bar_<field>,
    so the REAL `equities_gate.decide` accepts the bar against a candidate of the same
    geometry and refuses one that differs in any field; refuse a draw that lacks a
    field or records window_purge_v1, and draws that disagree on one (#2565).
"""

from __future__ import annotations

import dataclasses
import functools
import hashlib
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pandas as pd
import pytest
from typer.testing import CliRunner

_REPO = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO / "scripts" / "remeasure_equities_gate_bar.py"


def _load():
    spec = importlib.util.spec_from_file_location("remeasure_equities_gate_bar", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["remeasure_equities_gate_bar"] = mod
    spec.loader.exec_module(mod)
    return mod


m = _load()
_REAL_CODE_IDENTITY = m.code_identity  # captured before the env fixture replaces it
SHA = "a" * 40
END = "2025-01-08"  # see _live_store: C's prices stop on 01-08, so 01-09/01-10 cover 2 of 3
# Read from gmk's real equities_v7_vy3 metadata.json (tests/fixtures/equities_remeasure/
# PROVENANCE.md), so read_draw is pinned to the trainer's schema, not to fake_runner's.
_VY3 = _REPO / "tests" / "fixtures" / "equities_remeasure" / "vy3_metadata_20261014.json"
_VY3_SHA256 = "078f01b1fe74fdd926dde255606eb1d138253bb3b55e3421a8a083b5dbc877c9"
_DROP = object()  # a meta_overrides value that removes the key from the metadata


def _git_commit_all(root: Path) -> None:
    """Make ``root`` a real git repo with everything committed (the real code_identity)."""

    def git(*args: str) -> None:
        subprocess.run(
            ["git", *args], cwd=root, check=True, capture_output=True, stdin=subprocess.DEVNULL
        )

    git("init", "-q")
    for key, value in (
        ("user.email", "t@t"),
        ("user.name", "t"),
        ("commit.gpgsign", "false"),  # a signing agent would hang a TTY-less test
        ("core.fsmonitor", "false"),
    ):
        git("config", key, value)
    git("add", "-A")
    git("commit", "-qm", "init")


def _identity(sha: str = SHA) -> dict:
    return {
        "git_sha": sha,
        "dirty": False,
        "dirty_sha256": None,
        "python": "3.13",
        "python_executable": "/venv/bin/python",
        "libraries": {"lightgbm": "4.6.0"},
        "env": {"SIBYL_EQUITY_PRICE_FEED": None, "SIBYL_REGISTRY_BACKEND": None},
    }


def _live_store(root: Path) -> Path:
    prices = root / "prices"
    prices.mkdir(parents=True)
    for ticker, last in (("A", "2025-01-10"), ("B", "2025-01-10"), ("C", "2025-01-08")):
        dates = pd.date_range("2025-01-01", last, freq="D")
        pd.DataFrame({"date": dates, "close": range(len(dates))}).to_parquet(
            prices / f"{ticker}.parquet"
        )
    (root / "macro").mkdir()
    (root / "macro" / "FEDFUNDS.parquet").write_bytes(b"macro")
    (root / "training_panel.parquet").write_bytes(b"old panel")
    return root


@pytest.fixture
def env(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / "models" / "equities_v7").mkdir(parents=True)
    v7 = repo / "models" / "equities_v7" / "metadata.json"
    v7.write_text('{"metrics": {"gate_bar_rank_ic": 0.0563}}\n')
    (repo / "data" / "equities").mkdir(parents=True)
    (repo / "data" / "crypto").mkdir()
    (repo / "src").mkdir()
    monkeypatch.setattr(m, "PROJECT_ROOT", repo)
    monkeypatch.setattr(m, "code_identity", lambda root: _identity())
    freeze_dir = tmp_path / "gatebar"
    m.freeze(_live_store(tmp_path / "live"), freeze_dir)
    return SimpleNamespace(
        repo=repo, v7=v7, freeze=freeze_dir, store=freeze_dir / "store", tmp=tmp_path
    )


def _arg(argv: list[str], flag: str) -> str:
    return argv[argv.index(flag) + 1]


class _StubBooster:
    """Enough of a model for the trainer's real `_save_artifacts` to serialize."""

    def save_model(self, path: str) -> None:
        Path(path).write_text("{}")


def _writer_metadata(out: Path, *, extra_argv: tuple[str, ...] = (), seed: int = 42) -> dict:
    """The REAL metadata.json a draw would write: the config the real CLI builds from a
    draw's argv (training stubbed out), handed to the trainer's real artifact writer.

    Not a hand-typed dict: the geometry keys, their values and their JSON types are the
    ones `EquitiesModelTrainer._save_artifacts` writes for exactly this recipe."""
    import sibyl.cli.training as training
    import sibyl.domains.equities.trainer as tr
    from sibyl.cli import app

    seen: list = []

    class _Capture:
        def __init__(self, config) -> None:
            seen.append(config)

        def train(self, progress_cb=None) -> dict:
            return {"rank_ic": 0.0}

    real = tr.EquitiesModelTrainer
    argv = [*m.draw_argv(seed, out, Path("/frozen/store"), END), *extra_argv]
    with (
        mock.patch.object(tr, "EquitiesModelTrainer", _Capture),
        mock.patch.object(training, "_auto_register_model", lambda *a: None),
    ):
        res = CliRunner().invoke(app, argv)
    assert res.exit_code == 0, res.output
    (config,) = seen
    real(config)._save_artifacts(
        classifier=_StubBooster(),
        feature_names=["a"],
        feature_importance={"a": 1.0},
        venn_abers=None,
        beta_cal=None,
        metrics={"rank_ic": 0.05, "rank_ic_ir": 1.0},
        boruta_result=None,
        n_features_original=1,
        training_time=1.0,
    )
    return dict(json.loads((out / "metadata.json").read_text()))


def _gate_fields() -> tuple[str, ...]:
    from sibyl.autopilot.equities_gate import SPLIT_GEOMETRY_FIELDS

    return SPLIT_GEOMETRY_FIELDS


@functools.cache
def _recipe_geometry(window_purge: bool = False) -> dict:
    """The split-geometry fields the real writer stamps for the recipe (OFF, or ON)."""
    with tempfile.TemporaryDirectory() as d:
        extra = ("--window-purge",) if window_purge else ()
        meta = _writer_metadata(Path(d) / "draw", extra_argv=extra)
    return {f: meta[f] for f in _gate_fields()}


def fake_runner(metrics=None, fail=(), on_call=None, meta_overrides=None, salt=False):
    calls: list[int] = []

    def run(argv, cwd, env, log):
        log.write_text("fake train\n")
        seed = int(_arg(argv, "--seed"))
        calls.append(seed)
        if on_call:
            on_call(argv, Path(cwd), env, len(calls))
        if seed in fail:
            return 1
        out = Path(_arg(argv, "--output"))
        out.mkdir(parents=True)
        ic, ir = (metrics or {}).get(seed, (0.001 * seed, 0.01 * seed))
        meta = {
            "random_state": seed,
            "val_years": 3,
            "lgbm_deterministic": True,
            "build_sha": env.get("SIBYL_BUILD_SHA"),
            "best_iteration": 1,
            "n_features": 60,
            "injected_adopted_features": [],
            **_recipe_geometry(),
            "metrics": {"rank_ic": ic, "rank_ic_ir": ir, "basis": "shared_calendar_cross_section"},
            **(meta_overrides(seed) if meta_overrides else {}),
        }
        meta = {k: v for k, v in meta.items() if v is not _DROP}
        (out / "metadata.json").write_text(json.dumps(meta))
        for name in ("test_predictions.parquet", "rank_ic_per_period.json", "feature_names.json"):
            (out / name).write_text(f"{seed}:{len(calls) if salt else 0}")
        return 0

    run.calls = calls  # type: ignore[attr-defined]
    return run


def _repeat(e, runner=None, out="s4") -> int:
    return int(
        m.main(
            ["repeat", "--freeze-dir", str(e.freeze), "--out-root", str(e.tmp / out)],
            runner=runner or fake_runner(),
        )
    )


def _run(e, runner, out="s5", rec="s4") -> int:
    argv = ["run", "--freeze-dir", str(e.freeze), "--out-root", str(e.tmp / out)]
    argv += ["--repeatability", str(e.tmp / rec / "repeatability.json")]
    return int(m.main(argv, runner=runner))


def _summary(e, out="s5") -> dict:
    return dict(json.loads((e.tmp / out / "summary.json").read_text()))


# ── the pre-registration, pinned ─────────────────────────────────────────────────────


def test_the_preregistered_constants() -> None:
    assert m.PREREG_SEEDS == (42, 1, 2, 3, 4, 5, 6, 7)
    assert m.REPEAT_SEED == 42
    assert m.MAX_FAILED_DRAWS == 1
    assert m.RECIPE_VAL_YEARS == 3
    assert m.EXPECTED_BASIS == "shared_calendar_cross_section"
    assert m.RECIPE_ARGV[:2] == ("train", "equities")


def test_the_recipe_is_the_weekly_retrains_train_flags() -> None:
    """The PREREG fixes the recipe as the weekly runs it after #2539. If the weekly moves,
    this fails: a bar measured at one geometry must not silently gate another."""
    text = (_REPO / "scripts" / "retrain_equities_weekly.sh").read_text()
    block = re.search(r'"\$SIBYL_BIN" train equities(.*?)2>&1', text, re.S)
    assert block, "the weekly's train invocation moved"
    tokens = [t for t in block.group(1).split() if t != "\\"]
    i = tokens.index("--output")
    del tokens[i : i + 2]
    assert tuple(tokens) == m.RECIPE_ARGV[2:]


def test_a_draws_argv_through_the_real_cli_is_the_weekly_config_plus_the_pins(
    monkeypatch, tmp_path
) -> None:
    import sibyl.cli.training as training
    import sibyl.domains.equities.trainer as tr
    from sibyl.cli import app

    seen: list[dict] = []
    registered: list[tuple] = []

    class _FakeTrainer:
        def __init__(self, config) -> None:
            seen.append(dataclasses.asdict(config))

        def train(self, progress_cb=None) -> dict:
            return {"rank_ic": 0.0}

    monkeypatch.setattr(tr, "EquitiesModelTrainer", _FakeTrainer)
    monkeypatch.setattr(training, "_auto_register_model", lambda *a: registered.append(a))
    out = tmp_path / "seed_5"
    weekly = CliRunner().invoke(app, [*m.RECIPE_ARGV, "--output", str(out)])
    assert weekly.exit_code == 0, weekly.output
    draw = CliRunner().invoke(app, m.draw_argv(5, out, Path("/frozen/store"), END))
    assert draw.exit_code == 0, draw.output

    base, pinned = seen
    assert {k for k in base if base[k] != pinned[k]} == {
        "random_state",
        "data_dir",
        "data_end_date",
        "lgbm_deterministic",
    }
    assert (pinned["random_state"], pinned["data_dir"]) == (5, "/frozen/store")
    assert (pinned["data_end_date"], pinned["lgbm_deterministic"]) == (END, True)
    assert pinned["val_years"] == 3 and pinned["output_dir"] == str(out)
    assert len(registered) == 1  # the weekly-shaped call registered; the draw did not


# ── S2: freeze ───────────────────────────────────────────────────────────────────────


def test_freeze_writes_a_checkable_manifest_a_read_only_copy_and_the_end_date(env) -> None:
    manifest = env.freeze / "store.sha256"
    listed = m.read_manifest(manifest)
    assert set(listed) == {
        "prices/A.parquet",
        "prices/B.parquet",
        "prices/C.parquet",
        "macro/FEDFUNDS.parquet",
        "training_panel.parquet",
    }
    assert m.verify_store(env.store, manifest) == m.sha256_file(manifest)
    assert all(not os.access(p, os.W_OK) for p in m.store_files(env.store).values())
    record = json.loads((env.freeze / "freeze.json").read_text())
    assert record["data_end_date"] == END
    assert record["manifest_sha256"] == m.sha256_file(manifest)
    checker = shutil.which("sha256sum") or shutil.which("shasum")
    if checker:
        cmd = [checker, "-c", str(manifest)] if checker.endswith("sha256sum") else [
            checker, "-a", "256", "-c", str(manifest)
        ]  # fmt: skip
        assert subprocess.run(cmd, cwd=env.store, capture_output=True).returncode == 0


def test_freeze_never_overwrites(env) -> None:
    with pytest.raises(m.Refusal, match="written once"):
        m.freeze(env.tmp / "live", env.freeze)


@pytest.mark.parametrize("name", ["store.sha256", "freeze.json"])
def test_freeze_makes_the_manifest_and_its_record_read_only(env, name) -> None:
    """The manifest is the run's identity; it is frozen with the bytes it describes."""
    mode = stat.S_IMODE((env.freeze / name).stat().st_mode)
    assert mode & 0o222 == 0, oct(mode)


# ── preconditions ────────────────────────────────────────────────────────────────────


def _mutate(store: Path, rel: str, data: bytes | None) -> None:
    p = store / rel
    if data is None:
        p.chmod(0o644)
        p.unlink()
        return
    if p.exists():
        p.chmod(0o644)
    p.write_bytes(data)


@pytest.mark.parametrize(
    ("rel", "data"),
    [
        ("macro/FEDFUNDS.parquet", b"macro, revised"),  # one byte-level change
        ("macro/DGS10.parquet", b"new"),  # an extra file
        ("prices/C.parquet", None),  # a missing file
    ],
)
def test_a_store_that_does_not_match_its_manifest_is_refused_before_any_compute(
    env, rel, data, capsys
) -> None:
    _mutate(env.store, rel, data)
    runner = fake_runner()
    assert _repeat(env, runner) == m.EXIT_REFUSED
    assert runner.calls == []
    assert not (env.tmp / "s4").exists()
    assert "does not match" in capsys.readouterr().err


def test_a_symlink_in_the_frozen_store_is_refused(env) -> None:
    (env.store / "live_link").symlink_to(env.tmp / "live" / "macro")
    with pytest.raises(m.Refusal, match="symlink"):
        m.verify_store(env.store, env.freeze / "store.sha256")


def test_the_live_store_is_not_a_frozen_copy(env) -> None:
    fake = env.tmp / "pointing_at_live"
    fake.mkdir()
    (fake / "store").symlink_to(env.repo / "data" / "equities")
    with pytest.raises(m.Refusal, match="live store"):
        m.resolve_freeze_dir(fake, env.repo)


@pytest.mark.parametrize("live_exists", [True, False])
def test_an_out_root_under_the_live_data_equities_is_refused(env, live_exists, capsys) -> None:
    """The trainer's CWD-relative writes and the live panel live there; a run root under
    it would put research artifacts into the store the fleet trains on."""
    live = env.repo / "data" / "equities"
    if live_exists:
        target = live / "gatebar_s4"
    else:
        live.rmdir()  # an absent live store must not make its path a free run root
        target = live
    runner = fake_runner()
    argv = ["repeat", "--freeze-dir", str(env.freeze), "--out-root", str(target)]
    assert m.main(argv, runner=runner) == m.EXIT_REFUSED
    assert runner.calls == [] and not target.exists()
    assert "live data/equities" in capsys.readouterr().err


def test_a_supplied_data_end_date_must_be_the_derived_one(env) -> None:
    runner = fake_runner()
    argv = ["repeat", "--freeze-dir", str(env.freeze), "--out-root", str(env.tmp / "s4")]
    assert m.main([*argv, "--data-end-date", "2025-01-10"], runner=runner) == m.EXIT_REFUSED
    assert runner.calls == []
    assert m.main([*argv, "--data-end-date", END], runner=runner) == m.EXIT_OK


# ── S4 gates S5 ──────────────────────────────────────────────────────────────────────


def test_repeat_trains_seed_42_twice_and_records_byte_identity(env) -> None:
    runner = fake_runner()
    assert _repeat(env, runner) == m.EXIT_OK
    assert runner.calls == [42, 42]
    rec = json.loads((env.tmp / "s4" / "repeatability.json").read_text())
    assert rec["identical"] is True
    assert rec["data_end_date"] == END
    assert rec["manifest_sha256"] == m.sha256_file(env.freeze / "store.sha256")


def test_repeat_reports_bytes_that_differ(env) -> None:
    assert _repeat(env, fake_runner(salt=True)) == m.EXIT_NO_RESULT
    rec = json.loads((env.tmp / "s4" / "repeatability.json").read_text())
    assert rec["identical"] is False


@pytest.mark.parametrize("defect", ["missing", "not_identical", "other_code", "other_store"])
def test_run_refuses_without_a_passing_repeatability_record_for_this_store_and_code(
    env, defect, monkeypatch
) -> None:
    if defect != "missing":
        assert _repeat(env, fake_runner(salt=defect == "not_identical")) in (0, 2)
    if defect == "other_code":
        monkeypatch.setattr(m, "code_identity", lambda root: _identity("b" * 40))
    if defect == "other_store":
        _mutate(env.store, "macro/FEDFUNDS.parquet", b"revised")
        path = env.freeze / "store.sha256"
        path.chmod(0o644)
        path.unlink()
        m.write_manifest(env.store, path)
    runner = fake_runner()
    assert _run(env, runner) == m.EXIT_REFUSED
    assert runner.calls == []
    assert not (env.tmp / "s5").exists()


def test_the_code_identity_binds_configs_and_the_env_pins_not_the_whole_repo(
    tmp_path, monkeypatch
) -> None:
    """The real code_identity on a real git repo: configs/ and VS-10's ENV_PINS
    (the price feed, the registry backend) move it; a file outside the identity does not."""
    repo = tmp_path / "repo"
    for rel, text in (
        ("src/pkg.py", "x = 1\n"),
        ("configs/equities_universe.txt", "AAPL\n"),
        ("uv.lock", "lock\n"),
        ("notes.md", "notes\n"),
    ):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    _git_commit_all(repo)
    monkeypatch.setenv("SIBYL_EQUITY_PRICE_FEED", "alpaca")
    monkeypatch.delenv("SIBYL_REGISTRY_BACKEND", raising=False)
    base = _REAL_CODE_IDENTITY(repo)
    assert base["dirty"] is False
    assert base["env"] == {"SIBYL_EQUITY_PRICE_FEED": "alpaca", "SIBYL_REGISTRY_BACKEND": None}
    (repo / "notes.md").write_text("edited\n")  # outside the identity: it must not move
    assert _REAL_CODE_IDENTITY(repo) == base
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "pg")
    assert _REAL_CODE_IDENTITY(repo)["env"]["SIBYL_REGISTRY_BACKEND"] == "pg"
    monkeypatch.delenv("SIBYL_REGISTRY_BACKEND")
    assert _REAL_CODE_IDENTITY(repo) == base
    (repo / "configs" / "equities_universe.txt").write_text("AAPL\nMSFT\n")
    moved = _REAL_CODE_IDENTITY(repo)
    assert moved["dirty"] is True and moved["dirty_sha256"] != base["dirty_sha256"]


def test_s4_does_not_license_s5_under_other_env_pins(env, monkeypatch, capsys) -> None:
    (env.repo / "src" / "pkg.py").write_text("x = 1\n")
    _git_commit_all(env.repo)
    monkeypatch.setattr(m, "code_identity", _REAL_CODE_IDENTITY)
    monkeypatch.setenv("SIBYL_EQUITY_PRICE_FEED", "alpaca")
    assert _repeat(env) == m.EXIT_OK
    monkeypatch.setenv("SIBYL_EQUITY_PRICE_FEED", "polygon")
    refused = fake_runner()
    assert _run(env, refused) == m.EXIT_REFUSED
    assert refused.calls == [] and not (env.tmp / "s5").exists()
    assert "different code identity" in capsys.readouterr().err
    # Control: under the pins S4 recorded, the same record licenses the run.
    monkeypatch.setenv("SIBYL_EQUITY_PRICE_FEED", "alpaca")
    feeds: list[str | None] = []
    licensed = fake_runner(on_call=lambda a, c, e, n: feeds.append(e["SIBYL_EQUITY_PRICE_FEED"]))
    assert _run(env, licensed, out="s5_same_pins") == m.EXIT_OK
    assert feeds == ["alpaca"] * len(m.PREREG_SEEDS)


def test_a_draws_env_carries_the_recorded_pins_not_the_drivers(env, monkeypatch) -> None:
    """The child's ENV_PINS are the ones the identity recorded: a pin recorded unset is
    removed, a pin recorded set is set, whatever the driver's environment says now."""
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "pg")
    monkeypatch.setenv("SIBYL_EQUITY_PRICE_FEED", "polygon")
    recorded = {"SIBYL_EQUITY_PRICE_FEED": "alpaca", "SIBYL_REGISTRY_BACKEND": None}
    child = m.child_env(env.repo, {**_identity(), "env": recorded})
    assert child["SIBYL_EQUITY_PRICE_FEED"] == "alpaca"
    assert "SIBYL_REGISTRY_BACKEND" not in child


# ── S5 ───────────────────────────────────────────────────────────────────────────────


def test_the_eight_seeds_run_in_order_and_each_draw_records_its_provenance(env) -> None:
    assert _repeat(env) == m.EXIT_OK
    runner = fake_runner()
    assert _run(env, runner) == m.EXIT_OK
    assert runner.calls == list(m.PREREG_SEEDS)
    lines = (env.tmp / "s5" / "draws.jsonl").read_text().splitlines()
    draws = [json.loads(line) for line in lines]
    assert [d["seed"] for d in draws] == list(m.PREREG_SEEDS)
    msha = m.sha256_file(env.freeze / "store.sha256")
    for d in draws:
        on_disk = json.loads(
            (env.tmp / "s5" / f"seed_{d['seed']}" / "remeasure_draw.json").read_text()
        )
        assert on_disk == d
        assert d["status"] == "OK"
        assert d["val_years"] == 3
        assert d["data_dir"] == str(env.store.resolve())
        assert d["manifest_sha256"] == msha
        assert d["data_end_date"] == END
        assert d["code_sha"] == SHA
        assert "--no-register" in d["argv"] and "--lgbm-deterministic" in d["argv"]


def test_the_max_is_taken_per_metric_separately(env, capsys) -> None:
    assert _repeat(env) == m.EXIT_OK
    metrics = {s: (0.01, 0.5) for s in m.PREREG_SEEDS}
    metrics[5] = (0.07, 0.9)  # the IC max
    metrics[2] = (0.03, 1.9)  # the IR max
    assert _run(env, fake_runner(metrics=metrics)) == m.EXIT_OK
    bar = _summary(env)["bar"]
    assert (bar["gate_bar_rank_ic"], bar["gate_bar_rank_ic_seed"]) == (0.07, 5)
    assert (bar["gate_bar_rank_ic_ir"], bar["gate_bar_rank_ic_ir_seed"]) == (1.9, 2)
    assert (bar["gate_bar_val_years"], bar["n_draws"]) == (3, 8)
    out = capsys.readouterr().out
    assert "GATE_BAR rank_ic=0.070000 (seed 5) rank_ic_ir=1.9000 (seed 2) over 8 of 8" in out


def test_a_failed_draw_is_recorded_and_never_rerolled(env) -> None:
    assert _repeat(env) == m.EXIT_OK
    metrics = {s: (0.01, 0.5) for s in m.PREREG_SEEDS}
    metrics[3] = (0.09, 2.5)  # would have been the max, had it not failed
    runner = fake_runner(metrics=metrics, fail={3})
    assert _run(env, runner) == m.EXIT_OK
    assert runner.calls == list(m.PREREG_SEEDS)  # each seed once; no seed 8, no retry of 3
    summary = _summary(env)
    failed = [d for d in summary["draws"] if d["status"] == "FAILED"]
    assert [(d["seed"], d["rc"]) for d in failed] == [(3, 1)]
    assert summary["bar"]["n_draws"] == 7
    assert summary["bar"]["gate_bar_rank_ic"] == 0.01
    # The run root is single-use, so a second invocation cannot re-roll seed 3 either.
    again = fake_runner()
    assert _run(env, again) == m.EXIT_REFUSED
    assert again.calls == []


def test_more_than_one_failure_stops_the_run_with_no_bar(env, capsys) -> None:
    assert _repeat(env) == m.EXIT_OK
    runner = fake_runner(fail={1, 2})
    assert _run(env, runner) == m.EXIT_NO_RESULT
    assert runner.calls == [42, 1, 2]
    summary = _summary(env)
    assert summary["bar"] is None
    assert [d["status"] for d in summary["draws"]] == ["OK", "FAILED", "FAILED"] + ["NOT_RUN"] * 5
    assert "NO BAR: 2 of 8 draws failed" in capsys.readouterr().out


@pytest.mark.parametrize("injecting", [{6}, set(m.PREREG_SEEDS)], ids=["one", "every"])
def test_a_draw_that_injected_pg_adopted_features_sets_no_bar(env, injecting, capsys) -> None:
    """The PREREG requires the recipe to inject none: a PG-adopted feature's VALUES are
    computed from PG at train time, not frozen, so agreeing NAMES do not make the draws
    share their inputs. The first such draw stops the run; no bar is possible after it."""
    assert _repeat(env) == m.EXIT_OK
    runner = fake_runner(
        meta_overrides=lambda s: {"injected_adopted_features": ["fs_x"] if s in injecting else []}
    )
    assert _run(env, runner) == m.EXIT_NO_RESULT
    first = next(s for s in m.PREREG_SEEDS if s in injecting)
    ran = list(m.PREREG_SEEDS[: m.PREREG_SEEDS.index(first) + 1])
    assert runner.calls == ran
    summary = _summary(env)
    assert summary["bar"] is None
    assert [d["status"] for d in summary["draws"]] == ["OK"] * len(ran) + ["NOT_RUN"] * (
        len(m.PREREG_SEEDS) - len(ran)
    )
    assert f"seeds [{first}]" in summary["no_bar_reason"]
    assert "injected PG-adopted features" in summary["no_bar_reason"]
    assert "NO BAR: 1 of 8 draws injected PG-adopted features" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (_DROP, "injected_adopted_features=None"),
        (None, "injected_adopted_features=None"),
        ("fs_x", "injected_adopted_features='fs_x'"),
        ([1], "injected_adopted_features=[1]"),
    ],
    ids=["missing", "null", "a_string", "not_names"],
)
def test_a_draw_that_does_not_record_its_injected_features_is_invalid(
    env, capsys, value, message
) -> None:
    """Never a vacuous (): an artifact that does not say what it injected cannot show it
    injected nothing."""
    assert _repeat(env) == m.EXIT_OK
    runner = fake_runner(
        meta_overrides=lambda s: {"injected_adopted_features": value} if s == 1 else {}
    )
    assert _run(env, runner) == m.EXIT_REFUSED
    assert runner.calls == [42, 1]
    assert message in capsys.readouterr().err


def test_the_driver_never_writes_under_models(env) -> None:
    before = {p: p.read_bytes() for p in (env.repo / "models").rglob("*") if p.is_file()}
    mtime = env.v7.stat().st_mtime_ns
    assert _repeat(env) == m.EXIT_OK
    assert _run(env, fake_runner()) == m.EXIT_OK
    after = {p: p.read_bytes() for p in (env.repo / "models").rglob("*") if p.is_file()}
    assert after == before
    assert env.v7.stat().st_mtime_ns == mtime
    # An out-root under models/ is refused outright.
    runner = fake_runner()
    target = env.repo / "models" / "equities_v7" / "remeasure"
    argv = ["repeat", "--freeze-dir", str(env.freeze), "--out-root", str(target)]
    assert m.main(argv, runner=runner) == m.EXIT_REFUSED
    assert runner.calls == [] and not target.exists()


# ── integrity mid-run ────────────────────────────────────────────────────────────────


def test_the_store_moving_mid_run_stops_it(env, capsys) -> None:
    assert _repeat(env) == m.EXIT_OK

    def touch_store(argv, cwd, child_env, n):
        if n == 2:
            _mutate(env.store, "macro/FEDFUNDS.parquet", b"ingest landed")

    runner = fake_runner(on_call=touch_store)
    assert _run(env, runner) == m.EXIT_REFUSED
    assert runner.calls == [42, 1]
    assert not (env.tmp / "s5" / "summary.json").exists()
    assert "BROKEN: the frozen store moved mid-run" in capsys.readouterr().err


def test_the_store_and_its_manifest_rewritten_together_mid_run_stops_it(env, capsys) -> None:
    """A store rewritten WITH a matching new manifest verifies against itself; the run is
    bound to the manifest it opened with, so the pair moving together is still a move."""
    assert _repeat(env) == m.EXIT_OK
    manifest = env.freeze / "store.sha256"
    opened_with = m.sha256_file(manifest)

    def rewrite_both(argv, cwd, child_env, n):
        if n == 2:
            _mutate(env.store, "macro/FEDFUNDS.parquet", b"ingest landed")
            manifest.unlink()
            m.write_manifest(env.store, manifest)
            assert m.verify_store(env.store, manifest) != opened_with  # consistent, but new

    runner = fake_runner(on_call=rewrite_both)
    assert _run(env, runner) == m.EXIT_REFUSED
    assert runner.calls == [42, 1]
    assert not (env.tmp / "s5" / "summary.json").exists()
    err = capsys.readouterr().err
    assert "BROKEN: the frozen store moved mid-run" in err
    assert opened_with in err


def test_the_code_moving_mid_run_stops_it(env, monkeypatch) -> None:
    assert _repeat(env) == m.EXIT_OK
    seen = {"n": 0}

    def identity(root):
        seen["n"] += 1
        return _identity(SHA if seen["n"] <= 3 else "c" * 40)

    monkeypatch.setattr(m, "code_identity", identity)
    runner = fake_runner()
    assert _run(env, runner) == m.EXIT_REFUSED
    assert 0 < len(runner.calls) < len(m.PREREG_SEEDS)


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"random_state": 42}, "random_state=42 (asked 1)"),
        ({"val_years": 1}, "val_years=1 (asked 3)"),
        ({"lgbm_deterministic": False}, "lgbm_deterministic=False"),
        ({"build_sha": None}, "build_sha=None"),
        (
            {"metrics": {"rank_ic": 0.1, "rank_ic_ir": 1.0, "basis": "per_ticker"}},
            "metrics.basis='per_ticker'",
        ),
    ],
)
def test_an_artifact_that_contradicts_its_flags_stops_the_run(
    env, capsys, override, message
) -> None:
    assert _repeat(env) == m.EXIT_OK
    runner = fake_runner(meta_overrides=lambda s: override if s == 1 else {})
    assert _run(env, runner) == m.EXIT_REFUSED
    assert runner.calls == [42, 1]
    assert message in capsys.readouterr().err


@pytest.mark.parametrize("bad", [float("nan"), None, True, "0.05"])
def test_a_draw_without_a_finite_metric_is_a_failed_draw(env, bad) -> None:
    assert _repeat(env) == m.EXIT_OK
    runner = fake_runner(
        meta_overrides=lambda s: (
            {"metrics": {"rank_ic": bad, "rank_ic_ir": 1.0, "basis": m.EXPECTED_BASIS}}
            if s == 4
            else {}
        )
    )
    assert _run(env, runner) == m.EXIT_OK
    summary = _summary(env)
    assert [d["seed"] for d in summary["draws"] if d["status"] == "FAILED"] == [4]
    assert summary["bar"]["n_draws"] == 7


def test_freeze_refuses_a_copy_torn_by_a_concurrent_write(env, monkeypatch) -> None:
    real_copytree = shutil.copytree
    live = env.tmp / "live"

    def copy_then_ingest(src, dst, *args, **kw):
        out = real_copytree(src, dst, *args, **kw)  # recursion re-enters this wrapper
        if Path(src) == live:
            (live / "macro" / "FEDFUNDS.parquet").write_bytes(b"ingest landed mid-copy")
        return out

    monkeypatch.setattr(m.shutil, "copytree", copy_then_ingest)
    with pytest.raises(m.Refusal, match="changed during the copy"):
        m.freeze(live, env.tmp / "torn")


# ── the sandbox ──────────────────────────────────────────────────────────────────────


def test_each_draw_runs_in_a_cwd_whose_data_equities_is_the_frozen_store(env) -> None:
    store = env.store.resolve()
    checked: list[int] = []

    def check(argv, cwd, child_env, n):
        eq = cwd / "data" / "equities"
        assert (eq / "macro" / "FEDFUNDS.parquet").resolve() == store / "macro" / "FEDFUNDS.parquet"
        assert (eq / "prices").resolve() == store / "prices"
        if n == 1:  # the store's copy is never linked in; draw 2 finds draw 1's write
            assert not (eq / "training_panel.parquet").exists()
        # No draw reads the live models/, so the sandbox has none to write through.
        assert not (cwd / "models").exists() and not (cwd / "models").is_symlink()
        assert (cwd / "src").resolve() == (env.repo / "src").resolve()
        assert (cwd / "data" / "crypto").resolve() == (env.repo / "data" / "crypto").resolve()
        # The trainer's CWD-relative panel write lands in the sandbox, not the store.
        (eq / "training_panel.parquet").write_bytes(f"panel {n}".encode())
        assert child_env["PYTHONPATH"].split(os.pathsep)[0] == str(env.repo / "src")
        assert child_env["SIBYL_BUILD_SHA"] == SHA
        assert _arg(argv, "--equities-data-dir") == str(store)
        checked.append(n)

    assert _repeat(env, fake_runner(on_call=check)) == m.EXIT_OK
    assert checked == [1, 2]
    assert (store / "training_panel.parquet").read_bytes() == b"old panel"
    assert (env.tmp / "s4" / "_cwd" / "data" / "equities" / "training_panel.parquet").is_file()


# ── read_draw against the trainer's real schema ──────────────────────────────────────


def _vy3(tmp_path: Path, name: str, **changes) -> Path:
    meta = {**json.loads(_VY3.read_text()), **changes}
    meta = {k: v for k, v in meta.items() if v is not _DROP}
    out = tmp_path / name
    out.mkdir()
    (out / "metadata.json").write_text(json.dumps(meta))
    return out


def test_the_vy3_fixture_is_the_captured_subset() -> None:
    assert hashlib.sha256(_VY3.read_bytes()).hexdigest() == _VY3_SHA256


def test_read_draw_reads_the_real_vy3_metadata(tmp_path) -> None:
    """vy3 itself was trained without the determinism pin and before #2564 stamped
    split_algorithm / expanding_window / purge_embargo_days_effective (and the fixture's
    key-subset dropped sample_frequency_days), so as a draw it is INVALID for exactly
    those and nothing else (every other key read_draw reads matched). With the two run
    pins a draw sets and the four stamps the current writer adds for the recipe, the same
    bytes read as OK with vy3's own numbers and geometry."""
    geometry = _recipe_geometry()
    missing = [f for f in _gate_fields() if f not in json.loads(_VY3.read_text())]
    assert missing == [
        "split_algorithm",
        "sample_frequency_days",
        "expanding_window",
        "purge_embargo_days_effective",
    ]
    assert m.read_draw(_vy3(tmp_path, "vy3"), 42, None) == {
        "status": "INVALID",
        "reason": "; ".join(
            ["lgbm_deterministic=False"] + [f"{f} absent ({m.GEOMETRY_ABSENT})" for f in missing]
        ),
    }
    stamps = {f: geometry[f] for f in missing}
    pinned = _vy3(tmp_path, "pinned", lgbm_deterministic=True, build_sha=SHA, **stamps)
    got = m.read_draw(pinned, 42, SHA)
    assert got == {
        "status": "OK",
        "reason": None,
        "rank_ic": 0.05557,
        "rank_ic_ir": 0.9353,
        "best_iteration": 1,
        "n_features": 60,
        "build_sha": SHA,
        "injected_adopted_features": [],
        "geometry": geometry,  # vy3's own test_months/train_years/horizon are the writer's
    }
    assert m.read_draw(pinned, 1, SHA)["reason"] == "random_state=42 (asked 1)"


def test_the_real_vy3_metadata_without_its_injected_features_list_is_invalid(tmp_path) -> None:
    out = _vy3(
        tmp_path, "no_iaf", lgbm_deterministic=True, build_sha=SHA, injected_adopted_features=_DROP
    )
    got = m.read_draw(out, 42, SHA)
    assert got["status"] == "INVALID"
    assert "injected_adopted_features=None" in got["reason"]


# ── the bar's split geometry, against the REAL gate (#2565) ───────────────────────────


def _bar_as_recorded(bar: dict) -> dict:
    """The incumbent metadata a later PR would record from this bar: every
    `gate_bar_*` measurement or label the summary carries (the two `_seed` provenance
    keys are not ones the gate reads, and the gate ignores them on a recipe bar)."""
    labels = {k: v for k, v in bar.items() if k.startswith("gate_bar_")}
    return {"metrics": {"basis": m.EXPECTED_BASIS, **labels}}


def _candidate(tmp_path: Path, name: str, **geometry) -> dict:
    """A candidate from the trainer's REAL writer for the recipe, clearing the bar on
    both ratios, with ``geometry`` overriding the stamped split geometry."""
    meta = _writer_metadata(tmp_path / name)
    meta["metrics"].update({"rank_ic": 1.0, "rank_ic_ir": 100.0})
    meta.update(geometry)
    return meta


def _summarized_bar(env) -> dict:
    assert _repeat(env) == m.EXIT_OK
    assert _run(env, fake_runner()) == m.EXIT_OK
    return dict(_summary(env)["bar"])


def test_the_bar_records_every_geometry_field_the_gate_reads(env) -> None:
    bar = _summarized_bar(env)
    geometry = _recipe_geometry()
    for field in _gate_fields():
        value = bar[f"gate_bar_{field}"]
        assert value == geometry[field] and type(value) is type(geometry[field]), field
    assert bar["gate_bar_split_algorithm"] == "val_cal_purge_v1"


def test_a_summarized_bar_passes_the_real_gates_geometry_check(env, tmp_path) -> None:
    from sibyl.autopilot.equities_gate import decide

    prod = _bar_as_recorded(_summarized_bar(env))
    d = decide(_candidate(tmp_path, "same"), prod)
    assert d.promote is True, d.reason
    assert d.split_geometry == tuple(_recipe_geometry().items())


def _other_values(field: str, value):
    """Each different value the gate must refuse: the other algorithm, the other
    window mode, or a whole number one above and one below (a bound, both ways)."""
    if isinstance(value, bool):
        return [not value]
    if isinstance(value, str):
        from sibyl.autopilot.equities_gate import SPLIT_ALGORITHMS

        return sorted(SPLIT_ALGORITHMS - {value})
    return [value + 1, value - 1]


def _mismatch_cases() -> list:
    return [
        pytest.param(field, other, id=f"{field}={other!r}")
        for field, value in _recipe_geometry().items()
        for other in _other_values(field, value)
    ]


@pytest.mark.parametrize(("field", "other"), _mismatch_cases())
def test_a_summarized_bar_refuses_a_candidate_with_another_geometry(
    env, tmp_path, field, other
) -> None:
    from sibyl.autopilot.equities_gate import decide

    prod = _bar_as_recorded(_summarized_bar(env))
    d = decide(_candidate(tmp_path, "other", **{field: other}), prod)
    assert d.promote is False
    assert f"SPLIT GEOMETRY MISMATCH bar metrics.gate_bar_{field}=" in d.reason
    assert f"candidate {field}={other!r}" in d.reason


def test_the_mismatch_cases_cover_every_gate_field_and_both_sides_of_each_bound() -> None:
    cases = [tuple(p.values) for p in _mismatch_cases()]
    assert {f for f, _ in cases} == set(_gate_fields())
    ints = [f for f, v in _recipe_geometry().items() if type(v) is int]
    assert len(ints) == 5
    for f in ints:
        v = _recipe_geometry()[f]
        assert (f, v + 1) in cases and (f, v - 1) in cases and v - 1 >= 1


@pytest.mark.parametrize("field", _gate_fields())
def test_draws_that_disagree_on_a_geometry_field_set_no_bar(env, capsys, field) -> None:
    value = _recipe_geometry()[field]
    other = _other_values(field, value)[0]
    assert _repeat(env) == m.EXIT_OK
    runner = fake_runner(meta_overrides=lambda s: {field: other} if s == 3 else {})
    assert _run(env, runner) == m.EXIT_REFUSED
    assert not (env.tmp / "s5" / "summary.json").exists()
    err = capsys.readouterr().err
    if field == "split_algorithm":  # the only other algorithm is refused at its draw
        assert runner.calls == [42, 1, 2, 3]
        assert "split_algorithm='window_purge_v1' (the recipe runs" in err
        return
    assert f"the draws disagree on {field}" in err
    assert f"seed 42={value!r}" in err and f"seed 3={other!r}" in err


@pytest.mark.parametrize("field", _gate_fields())
def test_summarize_refuses_draw_records_that_disagree_on_a_field(field) -> None:
    geometry = _recipe_geometry()
    other = {**geometry, field: _other_values(field, geometry[field])[0]}
    draws = [
        {"seed": s, "status": "OK", "rank_ic": 0.05, "rank_ic_ir": 1.0}
        | {"injected_adopted_features": [], "geometry": geo}
        for s, geo in ((1, geometry), (2, geometry), (3, other))
    ]
    with pytest.raises(m.IntegrityError, match=f"the draws disagree on {field} "):
        m.summarize(draws)


@pytest.mark.parametrize("field", _gate_fields())
def test_a_draw_without_a_geometry_field_stops_the_run(env, capsys, field) -> None:
    assert _repeat(env) == m.EXIT_OK
    runner = fake_runner(meta_overrides=lambda s: {field: _DROP} if s == 1 else {})
    assert _run(env, runner) == m.EXIT_REFUSED
    assert runner.calls == [42, 1]
    assert f"{field} absent ({m.GEOMETRY_ABSENT})" in capsys.readouterr().err


@pytest.mark.parametrize("field", _gate_fields())
def test_a_draw_whose_geometry_field_is_null_stops_the_run(env, capsys, field) -> None:
    assert _repeat(env) == m.EXIT_OK
    runner = fake_runner(meta_overrides=lambda s: {field: None} if s == 1 else {})
    assert _run(env, runner) == m.EXIT_REFUSED
    assert f"{field} absent ({m.GEOMETRY_ABSENT})" in capsys.readouterr().err


def test_summarize_refuses_draw_records_that_disagree_or_lack_geometry() -> None:
    """summarize() is the authority over whatever records reach it, not only read_draw's."""
    geometry = _recipe_geometry()

    def ok(seed: int, geo) -> dict:
        d = {"seed": seed, "status": "OK", "rank_ic": 0.05, "rank_ic_ir": 1.0}
        return {**d, "injected_adopted_features": [], "geometry": geo}

    assert m.summarize([ok(1, geometry), ok(2, dict(geometry))])["bar"]
    # 1 and True are equal in Python; a geometry that differs only in TYPE disagrees.
    as_int = {**geometry, "expanding_window": int(geometry["expanding_window"])}
    with pytest.raises(m.IntegrityError, match="disagree on expanding_window"):
        m.summarize([ok(1, geometry), ok(2, as_int)])
    with pytest.raises(m.IntegrityError, match="seed 2 records no geometry"):
        m.summarize([ok(1, geometry), {**ok(2, None)}])
    lacking = {k: v for k, v in geometry.items() if k != "test_months"}
    with pytest.raises(m.IntegrityError, match="seed 2 records no test_months"):
        m.summarize([ok(1, geometry), ok(2, lacking)])
    # Agreement on an absence is not a geometry: every draw lacking it is refused too.
    with pytest.raises(m.IntegrityError, match="seed 1 records no test_months"):
        m.summarize([ok(1, lacking), ok(2, dict(lacking))])


def test_a_window_purge_draw_is_refused(env, capsys) -> None:
    """The gate's fingerprint tells an ON bar from an OFF one (split_algorithm
    window_purge_v1, and its 370-day embargo floor), and the pre-registered recipe runs
    OFF, so a draw that records ON contradicts its flags: refused, not measured."""
    on = _recipe_geometry(window_purge=True)
    off = _recipe_geometry()
    assert (on["split_algorithm"], off["split_algorithm"]) == (
        "window_purge_v1",
        "val_cal_purge_v1",
    )
    assert m.RECIPE_SPLIT_ALGORITHM == off["split_algorithm"]
    assert _repeat(env) == m.EXIT_OK
    runner = fake_runner(meta_overrides=lambda s: on if s == 1 else {})
    assert _run(env, runner) == m.EXIT_REFUSED
    assert runner.calls == [42, 1]
    assert "split_algorithm='window_purge_v1' (the recipe runs 'val_cal_purge_v1'" in (
        capsys.readouterr().err
    )


def test_the_recipe_split_algorithm_is_the_trainers_off_constant() -> None:
    from sibyl.domains.equities.trainer import SPLIT_ALGORITHM_VAL_CAL_PURGE

    assert m.RECIPE_SPLIT_ALGORITHM == SPLIT_ALGORITHM_VAL_CAL_PURGE


def test_the_table_prints_the_bars_geometry(env, capsys) -> None:
    _summarized_bar(env)
    out = capsys.readouterr().out
    for field, value in _recipe_geometry().items():
        assert f"{field}={value}" in out.splitlines()[-1]


# ── a geometry the gate would refuse is refused at the draw, not recorded as a bar ──
#: Per gate field, values EVERY draw could agree on that the gate's own validator
#: refuses (#2570 review, finding A; the unhashable list is finding B). Each is one a
#: draw could carry through JSON, and each would agree with itself across all draws.
_INVALID_GEOMETRY: dict[str, tuple] = {
    "test_months": (6.0, [12], 0, True),
    "train_years": (True, 2.0, "2"),
    "target_horizon_days": ("252", -252),
    "split_algorithm": ("VAL_CAL_PURGE_V1", " val_cal_purge_v1", "none", ["val_cal_purge_v1"]),
    "sample_frequency_days": (-5, 5.0),
    "expanding_window": (0, 1, "false"),
    "purge_embargo_days_effective": (0, 353.0, {"days": 353}),
}


def _invalid_geometry_cases() -> list:
    return [
        pytest.param(field, bad, id=f"{field}={bad!r}")
        for field, values in _INVALID_GEOMETRY.items()
        for bad in values
    ]


def test_the_invalid_geometry_cases_cover_every_gate_field_and_the_gate_refuses_each() -> None:
    from sibyl.autopilot.equities_gate import invalid_split_geometry_reason

    assert tuple(_INVALID_GEOMETRY) == _gate_fields()
    for field, values in _INVALID_GEOMETRY.items():
        assert invalid_split_geometry_reason(field, _recipe_geometry()[field]) is None, field
        for bad in values:
            assert invalid_split_geometry_reason(field, bad), (field, bad)


def test_invalid_split_geometry_reason_refuses_a_field_the_gate_does_not_compare() -> None:
    from sibyl.autopilot.equities_gate import invalid_split_geometry_reason

    with pytest.raises(KeyError, match="val_years"):
        invalid_split_geometry_reason("val_years", 3)


@pytest.mark.parametrize(("field", "bad"), _invalid_geometry_cases())
def test_draws_that_all_agree_on_an_invalid_geometry_value_set_no_bar(
    env, capsys, field, bad
) -> None:
    assert _repeat(env) == m.EXIT_OK
    runner = fake_runner(meta_overrides=lambda s: {field: bad})
    assert _run(env, runner) == m.EXIT_REFUSED
    assert runner.calls == [42]  # refused at the first draw, before any other compute
    assert not (env.tmp / "s5" / "summary.json").exists()
    err = capsys.readouterr().err
    from sibyl.autopilot.equities_gate import invalid_split_geometry_reason

    reason = invalid_split_geometry_reason(field, bad)
    assert reason
    assert f"{field}={bad!r} is not a split geometry the gate accepts: {reason}" in err
    assert "GATE_BAR" not in err


def _ok_record(seed: int, geo) -> dict:
    d = {"seed": seed, "status": "OK", "rank_ic": 0.05, "rank_ic_ir": 1.0}
    return {**d, "injected_adopted_features": [], "geometry": geo}


@pytest.mark.parametrize(("field", "bad"), _invalid_geometry_cases())
def test_summarize_refuses_records_that_all_agree_on_an_invalid_geometry_value(field, bad) -> None:
    """Defence in depth (finding C): summarize() validates what reaches it, not only
    what read_draw passed — and an unhashable value is a refusal, never a TypeError."""
    geo = {**_recipe_geometry(), field: bad}
    with pytest.raises(m.IntegrityError, match=f"the draws agree on {field}="):
        m.summarize([_ok_record(1, geo), _ok_record(2, dict(geo))])


def test_summarize_refuses_records_that_all_agree_on_window_purge() -> None:
    on = _recipe_geometry(window_purge=True)
    assert on["split_algorithm"] == "window_purge_v1"
    with pytest.raises(m.IntegrityError, match="split_algorithm='window_purge_v1'"):
        m.summarize([_ok_record(1, on), _ok_record(2, dict(on))])


def test_summarize_still_sets_a_bar_from_records_that_agree_on_the_recipe() -> None:
    """The must-SURVIVE control for the two refusals above."""
    geo = _recipe_geometry()
    bar = m.summarize([_ok_record(1, geo), _ok_record(2, dict(geo))])["bar"]
    assert bar is not None
    assert {k: bar[f"gate_bar_{k}"] for k in geo} == geo


_TWO_FAILED_REASON = "2 of 8 draws failed (> 1): stop and report before setting any bar"


def test_summarize_with_zero_completed_draws_reports_the_failures_not_an_index_error() -> None:
    """The first two draws failing leaves NO OK record: `agreed_geometry` must agree on
    nothing (never index ``values[0]``), and the bar is withheld for the failures."""
    failed = [{"seed": s, "status": "FAILED", "reason": "train error"} for s in (42, 1)]
    not_run = [{"seed": s, "status": "NOT_RUN", "reason": "stopped"} for s in range(2, 8)]
    summary = m.summarize([*failed, *not_run])
    assert summary["bar"] is None
    assert summary["no_bar_reason"] == _TWO_FAILED_REASON
    assert (summary["n_ok"], summary["n_failed"], summary["n_not_run"]) == (0, 2, 6)
    assert m.agreed_geometry([]) == {}


def test_the_first_two_draws_failing_stops_the_run_with_no_bar(env, capsys) -> None:
    """End to end: the zero-completed-draws summary is EXIT_NO_RESULT, never a crash."""
    assert _repeat(env) == m.EXIT_OK
    first_two = set(m.PREREG_SEEDS[:2])
    runner = fake_runner(fail=first_two)
    assert _run(env, runner) == m.EXIT_NO_RESULT
    assert runner.calls == list(m.PREREG_SEEDS[:2])
    summary = _summary(env)
    assert summary["bar"] is None
    assert summary["no_bar_reason"] == _TWO_FAILED_REASON
    assert [d["status"] for d in summary["draws"]] == ["FAILED"] * 2 + ["NOT_RUN"] * 6
    out = capsys.readouterr().out
    assert f"NO BAR: {_TWO_FAILED_REASON}" in out
    assert "GATE_BAR" not in out


def test_summarize_validates_the_geometry_of_a_single_completed_draw() -> None:
    """One OK record is still a geometry to agree on: the empty-records guard skips only
    ZERO records, so a lone draw's geometry is recorded and its defects refused."""
    geo = _recipe_geometry()
    bar = m.summarize([_ok_record(1, geo)])["bar"]
    assert bar is not None
    assert {k: bar[f"gate_bar_{k}"] for k in geo} == geo
    with pytest.raises(m.IntegrityError, match="split_algorithm='window_purge_v1'"):
        m.summarize([_ok_record(1, _recipe_geometry(window_purge=True))])
