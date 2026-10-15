#!/usr/bin/env python3
"""Pre-registered K-seed re-measure of the equities gate bar at val_years=3 (step S3).

Pre-registration: declared 2026-10-14 ~19:50Z, before any run, in the operator handoff
``.claude/handoff/2026-10-14/gatebar_remeasure/PREREG.md``. Fixed there, pinned here:

    recipe    sibyl train equities --val-season 2026 --ranker lambdarank --horizon 252
              --boruta --val-years 3            (the weekly retrain's flags after #2539)
    seeds     42, 1, 2, 3, 4, 5, 6, 7           (K = 8, sequential, in this order)
    data      ONE frozen byte-level copy with a sha256 manifest; data_end_date derived
              ONCE from it (the VS-10 rule: the newest date on which >= 90% of the price
              files carry a bar) and passed to every draw
    LightGBM  deterministic; seed 42 trained twice and byte-equal GATES the 8 seeds
    bar       max over the draws of metrics.rank_ic and, SEPARATELY, of
              metrics.rank_ic_ir (the two may come from different seeds), recorded with
              the split geometry the draws share: every field the promotion gate's
              fingerprint compares (equities_gate.SPLIT_GEOMETRY_FIELDS) as
              gate_bar_<field>, read from each draw's metadata.json (#2565). A draw that
              lacks one, or draws that disagree on one, set no bar. The recipe runs
              split_algorithm val_cal_purge_v1 (no --window-purge): a draw recording
              window_purge_v1 is refused, and a window-purge bar is measured separately
    failures  a FAILED draw (a train error, an empty train set) is reported, never
              re-rolled; more than 1 failure stops the run with no bar
    PG input  the recipe injects no PG-adopted features (vy3 recorded
              ``injected_adopted_features: []``): their VALUES are computed from PG at
              train time, not frozen. A draw that injects any stops the run with no bar;
              one that does not record the list is INVALID

One subcommand per operator step:

    freeze  (S2) copy the live store to <dir>/store, write <dir>/store.sha256 in
            sha256sum format (``cd <dir>/store && sha256sum -c ../store.sha256``
            checks it independently), make the copied files, the manifest and
            freeze.json read-only
    repeat  (S4) seed 42 twice; byte-compare the determinism artifacts;
            <out-root>/repeatability.json
    run     (S5) the 8 seeds; <out-root>/draws.jsonl, summary.json, the per-seed table
            and the max-of-K. Refuses without a passing repeatability record bound to
            the same manifest, data_end_date and code identity.

Each draw is a FRESH ``sibyl train equities`` process (the recipe flags plus --seed,
--equities-data-dir, --data-end-date, --lgbm-deterministic, --no-register), so a crash
is one FAILED draw rather than a dead driver, and no state crosses draws. Before every
draw and after the last, the store is re-verified against the manifest, the manifest
must be the one the run opened with (its sha256), and the code identity must be the one
recorded at the start; any of them moving stops the run with no bar. The code identity is
git HEAD, any local change under IDENTITY_PATHS (src/, configs/, the lock, the two
drivers), the library versions, and VS-10's ENV_PINS (the price feed and the registry
backend), which every draw's environment is pinned to.

THE CWD SANDBOX. The trainer reads FRED macro from the CWD-relative ``data/equities``
(``equity_feature_assembly``: ``MacroDataProvider(data_dir="data/equities")``), not from
``--equities-data-dir``, and writes ``data/equities/training_panel.parquet`` relative to
the CWD (``EquitiesModelTrainer._dump_training_panel``). Run from the repo root, a draw
would read live macro and overwrite the live panel the DL retrain consumes. Each draw
runs in ``<out-root>/_cwd``: every top-level entry of the repo and of ``data/`` is a
symlink to the real one, except ``models`` (not linked, so a draw sees no live models/:
the recipe needs none, and a CWD-relative read of one fails loudly) and
``data/equities``, whose entries link into the frozen store, minus the file the trainer
writes, which lands in the sandbox.

NEVER: write under ``<repo>/models`` or the live ``<repo>/data/equities`` (an out-root
under either is refused, so neither ``models/equities_v7/metadata.json`` nor the draw
series nor the live store is reachable; the trainer's live draw-series hook only fires
under ``<repo>/models``), register a model, retry a draw, or train a seed outside the
list. Setting the bar in metadata is a later, reviewed PR.

EXIT CODES
    0  freeze: copied and verified; repeat: byte-identical; run: a bar was computed
    1  refused or broken: manifest mismatch, out-root exists or is under models/ or the
       live data/equities, no passing repeatability record, the store, its manifest or
       the code moved mid-run, an artifact contradicts the flags it was trained with or
       does not record its injected features or a split-geometry field, or the draws
       disagree on a split-geometry field
    2  repeat: not identical or a draw failed; run: finished without a bar
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent

PREREG = ".claude/handoff/2026-10-14/gatebar_remeasure/PREREG.md (declared 2026-10-14 ~19:50Z)"
PREREG_SEEDS: tuple[int, ...] = (42, 1, 2, 3, 4, 5, 6, 7)
REPEAT_SEED = 42
MAX_FAILED_DRAWS = 1
RECIPE_ARGV: tuple[str, ...] = (
    "train",
    "equities",
    "--val-season",
    "2026",
    "--ranker",
    "lambdarank",
    "--horizon",
    "252",
    "--boruta",
    "--val-years",
    "3",
)
RECIPE_VAL_YEARS = 3
EXPECTED_BASIS = "shared_calendar_cross_section"
# The walk-forward split the recipe runs: the trainer's OFF algorithm
# (`SPLIT_ALGORITHM_VAL_CAL_PURGE`; a literal, pinned to it by a test). The gate's
# split-geometry fingerprint tells a window_purge (#2564) bar from this one, and the
# PREREG recipe passes no --window-purge, so a draw that records `window_purge_v1`
# contradicts its flags. A window-purge bar is a separate, separately pre-registered
# measurement, never mixed into this one.
RECIPE_SPLIT_ALGORITHM = "val_cal_purge_v1"
GEOMETRY_ABSENT = "the gate's split-geometry fingerprint compares it"
MANIFEST_NAME = "store.sha256"
STORE_NAME = "store"
# Files the trainer writes relative to its CWD's data/equities: never linked into the
# sandbox, so the write lands in the sandbox instead of the frozen store.
TRAINER_CWD_WRITES: tuple[str, ...] = ("training_panel.parquet",)
# The code a draw runs: the trainer's tree, the configs it can read, the lock, and the
# two drivers. Deliberately not the whole repo (VS-10's environment_manifest scope): an
# untracked file any session or daemon drops elsewhere would break an overnight run.
IDENTITY_PATHS: tuple[str, ...] = (
    "src",
    "configs",
    "pyproject.toml",
    "uv.lock",
    "scripts/remeasure_equities_gate_bar.py",
    "scripts/run_equities_paired_retrain.py",
)
# The top-level repo entries the sandbox does not link (build_sandbox).
SANDBOX_UNLINKED: tuple[str, ...] = ("data", "models")
LIBRARIES: tuple[str, ...] = (
    "lightgbm",
    "xgboost",
    "numpy",
    "pandas",
    "scipy",
    "scikit-learn",
    "shap",
    "pyarrow",
)
EXIT_OK, EXIT_REFUSED, EXIT_NO_RESULT = 0, 1, 2

# runner(argv, cwd, env, log_path) -> return code of `sibyl <argv>`
Runner = Callable[[list[str], Path, dict[str, str], Path], int]


class Refusal(Exception):
    """A precondition failed; nothing (more) is trained."""


class IntegrityError(Refusal):
    """The store, the code, or an artifact's own record contradicts the run's premise."""


def _paired() -> Any:
    """The VS-10 driver: ONE data_end_date rule and one artifact list, not two copies."""
    name = "run_equities_paired_retrain"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            name, Path(__file__).resolve().parent / f"{name}.py"
        )
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[name]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _write_json(path: Path, payload: Any, *, exclusive: bool = False) -> None:
    text = json.dumps(payload, indent=2, default=str) + "\n"
    if exclusive:
        with open(path, "x") as f:
            f.write(text)
        return
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text)
    tmp.replace(path)


# ── the frozen store and its manifest ────────────────────────────────────────────────

_MANIFEST_LINE = re.compile(r"([0-9a-f]{64}) [ *](.+)")


def store_files(store: Path) -> dict[str, Path]:
    """Every regular file under the store by relative path. A symlink is refused: it
    can point at live data, which would make the copy frozen by name only."""
    if not store.is_dir():
        raise Refusal(f"{store} is not a directory")
    out: dict[str, Path] = {}
    for p in sorted(store.rglob("*")):
        if p.is_symlink():
            raise Refusal(f"{p}: a symlink in the frozen store can point at live data")
        if p.is_file():
            out[p.relative_to(store).as_posix()] = p
    return out


def read_manifest(path: Path) -> dict[str, str]:
    """Parse a sha256sum manifest (``<hex>  ./<relpath>``)."""
    if not path.is_file():
        raise Refusal(f"{path}: no manifest")
    entries: dict[str, str] = {}
    for n, line in enumerate(path.read_text().splitlines(), 1):
        if not line:
            continue
        m = _MANIFEST_LINE.fullmatch(line)
        if not m:
            raise Refusal(f"{path}:{n}: not a sha256sum line: {line[:80]!r}")
        rel = m.group(2).removeprefix("./")
        if rel in entries:
            raise Refusal(f"{path}:{n}: {rel} is listed twice")
        entries[rel] = m.group(1)
    if not entries:
        raise Refusal(f"{path}: the manifest lists no files")
    return entries


def write_manifest(store: Path, path: Path) -> str:
    """Write the store's sha256sum manifest (exclusively); return the manifest's sha256."""
    lines = [f"{sha256_file(p)}  ./{rel}" for rel, p in store_files(store).items()]
    with open(path, "x") as f:
        f.write("\n".join(lines) + "\n")
    return sha256_file(path)


def verify_store(store: Path, manifest: Path) -> str:
    """Refuse unless the store holds exactly the manifest's files and bytes; return the
    manifest's own sha256 (the identity every record carries)."""
    expected = read_manifest(manifest)
    actual = store_files(store)
    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected))
    common = set(expected) & set(actual)
    changed = sorted(r for r in common if sha256_file(actual[r]) != expected[r])
    if missing or extra or changed:
        first = [f"missing {r}" for r in missing[:3]]
        first += [f"extra {r}" for r in extra[:3]] + [f"changed {r}" for r in changed[:3]]
        raise Refusal(
            f"{store} does not match {manifest}: {len(missing)} missing, {len(extra)} "
            f"extra, {len(changed)} changed of {len(expected)} listed ({'; '.join(first)})"
        )
    return sha256_file(manifest)


def _hash_tree(root: Path) -> dict[str, str]:
    """relpath -> sha256 for every file under root, following links (the copy's view)."""
    out: dict[str, str] = {}
    for dirpath, _dirs, names in os.walk(root, followlinks=True):
        for name in names:
            p = Path(dirpath) / name
            if p.is_file():
                out[p.relative_to(root).as_posix()] = sha256_file(p)
    return out


def freeze(src: Path, dest: Path) -> dict[str, Any]:
    """S2: copy ``src`` to ``dest/store`` (bytes, never links), write the manifest, and
    refuse a torn copy (the live store changed while it was being copied)."""
    if dest.exists():
        raise Refusal(f"{dest} exists — a freeze directory is written once")
    if not src.is_dir():
        raise Refusal(f"{src} is not a directory")
    dest.mkdir(parents=True)
    store = dest / STORE_NAME
    try:
        shutil.copytree(src, store, symlinks=False)
    except (OSError, shutil.Error) as exc:
        raise Refusal(f"copying {src} -> {store} failed ({exc}); {dest} is partial") from exc
    manifest = dest / MANIFEST_NAME
    manifest_sha = write_manifest(store, manifest)
    frozen = read_manifest(manifest)
    live = _hash_tree(src)
    torn = sorted(r for r in set(frozen) | set(live) if frozen.get(r) != live.get(r))
    if torn:
        raise Refusal(
            f"{src} changed during the copy ({len(torn)} files differ, e.g. {torn[:3]}); "
            f"{dest} is torn — remove it and freeze again after the ingest"
        )
    for p in store_files(store).values():
        p.chmod(0o444)
    manifest.chmod(0o444)
    end = derive_data_end_date(store)
    record = {
        "prereg": PREREG,
        "src": str(src.resolve()),
        "store": str(store.resolve()),
        "manifest": str(manifest.resolve()),
        "manifest_sha256": manifest_sha,
        "n_files": len(frozen),
        **end,
        "frozen_at": _now(),
    }
    _write_json(dest / "freeze.json", record, exclusive=True)
    (dest / "freeze.json").chmod(0o444)
    return record


def derive_data_end_date(store: Path) -> dict[str, Any]:
    """The VS-10 rule, by the VS-10 code (``snapshot_store``)."""
    snap = _paired().snapshot_store(store)
    end = snap.get("derived_data_end_date")
    if not end:
        raise Refusal(f"{store}: no date reaches the coverage fraction {snap.get('coverage_frac')}")
    return {
        "data_end_date": str(end),
        "coverage_frac": snap["coverage_frac"],
        "coverage_at_end_date": snap["coverage_at_end_date"],
        "n_price_files": snap["n_price_files"],
        "store_content_sha256": snap["content_sha256"],
    }


# ── the code a draw runs ─────────────────────────────────────────────────────────────


def code_identity(repo_root: Path) -> dict[str, Any]:
    """git HEAD, any local change to IDENTITY_PATHS (bytes included), library versions,
    and VS-10's ENV_PINS (an unset pin is recorded as None)."""

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-c", "core.fsmonitor=false", *args],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=True,
            timeout=120,
        ).stdout

    try:
        sha = git("rev-parse", "HEAD").strip()
        status = git("status", "--porcelain", "--untracked-files=all", "--", *IDENTITY_PATHS)
        diff = git("diff", "HEAD", "--", *IDENTITY_PATHS)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Refusal(f"{repo_root}: no code identity ({type(exc).__name__}: {exc})") from exc
    untracked = sorted(line[3:] for line in status.splitlines() if line.startswith("?? "))
    untracked_bytes = [
        f"{r}:{sha256_file(repo_root / r)}" for r in untracked if (repo_root / r).is_file()
    ]
    from importlib import metadata

    libs: dict[str, str | None] = {}
    for dist in LIBRARIES:
        try:
            libs[dist] = metadata.version(dist)
        except metadata.PackageNotFoundError:
            libs[dist] = None
    dirty = bool(status.strip())
    return {
        "git_sha": sha,
        "dirty": dirty,
        "dirty_sha256": (
            hashlib.sha256("\n".join([diff, status, *untracked_bytes]).encode()).hexdigest()
            if dirty
            else None
        ),
        "python": platform.python_version(),
        "python_executable": sys.executable,
        "libraries": libs,
        "env": {k: os.environ.get(k) for k in _paired().ENV_PINS},
    }


def child_env(repo_root: Path, identity: dict[str, Any]) -> dict[str, str]:
    """The draw imports THIS tree's src, is exec-pinned to its sha when clean, and gets
    exactly the ENV_PINS the identity recorded (an unset pin is removed)."""
    env = dict(os.environ)
    for key, value in identity["env"].items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    src = str(repo_root / "src")
    env["PYTHONPATH"] = src + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    if identity["dirty"]:
        # A dirty tree has no sha; the trainer then records build_sha None, honestly.
        env.pop("SIBYL_BUILD_SHA", None)
    else:
        env["SIBYL_BUILD_SHA"] = identity["git_sha"]
    return env


def subprocess_runner(argv: list[str], cwd: Path, env: dict[str, str], log_path: Path) -> int:
    cmd = [sys.executable, "-c", "from sibyl.cli import app; app()", *argv]
    with open(log_path, "x") as log:
        log.write(f"$ {shlex.join(cmd)}\n# cwd={cwd}\n# started {_now()}\n")
        log.flush()
        proc = subprocess.run(
            cmd, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT, check=False
        )
    return proc.returncode


# ── one run root ─────────────────────────────────────────────────────────────────────


def build_sandbox(repo_root: Path, store: Path, dest: Path) -> Path:
    """A CWD that resolves every relative path the way ``repo_root`` does, except
    ``data/equities``, which resolves into the frozen store, and ``models``, which does
    not resolve at all (module docstring)."""
    dest.mkdir()
    for entry in sorted(repo_root.iterdir()):
        if entry.name not in SANDBOX_UNLINKED:
            (dest / entry.name).symlink_to(entry)
    data = dest / "data"
    data.mkdir()
    if (repo_root / "data").is_dir():
        for entry in sorted((repo_root / "data").iterdir()):
            if entry.name != "equities":
                (data / entry.name).symlink_to(entry)
    equities = data / "equities"
    equities.mkdir()
    for entry in sorted(store.iterdir()):
        if entry.name not in TRAINER_CWD_WRITES:
            (equities / entry.name).symlink_to(entry)
    return dest


def check_out_root(out_root: Path, repo_root: Path, store: Path) -> Path:
    root = out_root.resolve()
    models = (repo_root / "models").resolve()
    if root == models or models in root.parents:
        raise Refusal(
            f"{root} is under {models}: research draws never go there (models/equities_v7 "
            "and the draw series' live hook both live under it)"
        )
    live = (repo_root / "data" / "equities").resolve()
    if root == live or live in root.parents:
        raise Refusal(
            f"{root} is under the live data/equities {live}: the store the fleet trains on "
            "never holds research draws"
        )
    frozen = store.resolve()
    if root == frozen or frozen in root.parents:
        raise Refusal(f"{root} is inside the frozen store {frozen}")
    if root.exists():
        raise Refusal(f"{root} exists — a run root is single-use, so no draw can be re-rolled")
    return root


def resolve_freeze_dir(freeze_dir: Path, repo_root: Path) -> tuple[Path, Path]:
    store, manifest = (freeze_dir / STORE_NAME).resolve(), freeze_dir / MANIFEST_NAME
    if store == (repo_root / "data" / "equities").resolve():
        raise Refusal(f"{store} is the live store, not a frozen copy")
    return store, manifest


def draw_argv(seed: int, out_dir: Path, store: Path, data_end_date: str) -> list[str]:
    return [
        *RECIPE_ARGV,
        "--output",
        str(out_dir),
        "--seed",
        str(seed),
        "--equities-data-dir",
        str(store),
        "--data-end-date",
        data_end_date,
        "--lgbm-deterministic",
        "--no-register",
    ]


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if math.isfinite(value) else None


def geometry_fields() -> tuple[str, ...]:
    """The split-geometry fields the promotion gate compares a bar on, from the gate itself
    (`equities_gate.SPLIT_GEOMETRY_FIELDS`), so a field the gate adds is one the bar
    records. Imported lazily: as a script, src/ is on sys.path only once main runs."""
    from sibyl.autopilot.equities_gate import SPLIT_GEOMETRY_FIELDS

    return tuple(SPLIT_GEOMETRY_FIELDS)


def geometry_defect(field: str, value: Any) -> str | None:
    """Why a recorded (non-None) geometry value cannot be this recipe's bar, or None.

    First the GATE'S OWN validator (`equities_gate.invalid_split_geometry_reason`, the
    one `decide()` applies to a bar), never a copy: a value it refuses would be a bar
    the gate rejects forever, so it is refused here, before anything is written (#2570
    review, findings A and B — the validators also refuse an unhashable value before
    any comparison sees it). Then the recipe: it runs OFF, so a gate-valid
    `window_purge_v1` is a separate measurement, not this bar."""
    from sibyl.autopilot.equities_gate import invalid_split_geometry_reason

    reason = invalid_split_geometry_reason(field, value)
    if reason:
        return f"{field}={value!r} is not a split geometry the gate accepts: {reason}"
    if field == "split_algorithm" and value != RECIPE_SPLIT_ALGORITHM:
        return (
            f"split_algorithm={value!r} (the recipe runs {RECIPE_SPLIT_ALGORITHM!r}; a "
            "window-purge bar is a separate measurement)"
        )
    return None


def read_draw(out_dir: Path, seed: int, build_sha: str | None) -> dict[str, Any]:
    """Status + measurements of a draw whose process exited 0."""
    meta_path = out_dir / "metadata.json"
    if not meta_path.is_file():
        return {"status": "FAILED", "reason": "exited 0 but wrote no metadata.json"}
    try:
        meta = json.loads(meta_path.read_text())
        metrics = meta["metrics"]
        if not isinstance(metrics, dict):
            raise TypeError(f"metrics is {type(metrics).__name__}")
    except (ValueError, KeyError, TypeError) as exc:
        return {"status": "FAILED", "reason": f"unreadable metadata.json ({exc!r})"}
    # The artifact must say it was trained the way it was asked to be. A contradiction is
    # a defect in the apparatus (a flag that did not land), not an outcome of the draw.
    wrong = []
    if meta.get("build_sha") != build_sha:
        wrong.append(f"build_sha={meta.get('build_sha')!r} (exec-pinned {build_sha!r})")
    if meta.get("random_state") != seed:
        wrong.append(f"random_state={meta.get('random_state')!r} (asked {seed})")
    if meta.get("val_years") != RECIPE_VAL_YEARS:
        wrong.append(f"val_years={meta.get('val_years')!r} (asked {RECIPE_VAL_YEARS})")
    if meta.get("lgbm_deterministic") is not True:
        wrong.append(f"lgbm_deterministic={meta.get('lgbm_deterministic')!r}")
    if metrics.get("basis") != EXPECTED_BASIS:
        wrong.append(f"metrics.basis={metrics.get('basis')!r} (pre-registered {EXPECTED_BASIS})")
    # Never read as a vacuous (): a draw that does not say what it injected from PG cannot
    # show it injected nothing (summarize refuses a bar on any injected feature).
    injected = meta.get("injected_adopted_features")
    if not isinstance(injected, list) or not all(isinstance(n, str) for n in injected):
        wrong.append(f"injected_adopted_features={injected!r} (not a list of names)")
    # The split geometry, top-level as the trainer stamps it: every field the gate's
    # fingerprint compares must be recorded, or the bar cannot carry it (#2565).
    geometry = {f: meta.get(f) for f in geometry_fields()}
    for f, v in geometry.items():
        defect = f"{f} absent ({GEOMETRY_ABSENT})" if v is None else geometry_defect(f, v)
        if defect:
            wrong.append(defect)
    if wrong:
        return {"status": "INVALID", "reason": "; ".join(wrong)}
    ic, ir = _finite(metrics.get("rank_ic")), _finite(metrics.get("rank_ic_ir"))
    if ic is None or ir is None:
        return {
            "status": "FAILED",
            "reason": f"no finite metrics (rank_ic={metrics.get('rank_ic')!r}, "
            f"rank_ic_ir={metrics.get('rank_ic_ir')!r})",
        }
    return {
        "status": "OK",
        "reason": None,
        "rank_ic": ic,
        "rank_ic_ir": ir,
        "best_iteration": meta.get("best_iteration"),
        "n_features": meta.get("n_features"),
        "build_sha": meta.get("build_sha"),
        "injected_adopted_features": injected,
        "geometry": geometry,
    }


def _artifact_hashes(out_dir: Path) -> dict[str, str | None]:
    return {
        n: (sha256_file(out_dir / n) if (out_dir / n).is_file() else None)
        for n in _paired().DETERMINISM_ARTIFACTS
    }


class Session:
    """One run root: a frozen store, one data_end_date, one code identity."""

    cwd: Path
    env: dict[str, str]

    def __init__(
        self,
        *,
        mode: str,
        freeze_dir: Path,
        out_root: Path,
        data_end_date: str | None,
        runner: Runner,
        repo_root: Path,
    ) -> None:
        self.mode = mode
        self.repo_root = repo_root
        self.store, self.manifest = resolve_freeze_dir(freeze_dir, repo_root)
        self.out_root = check_out_root(out_root, repo_root, self.store)
        self.manifest_sha256 = verify_store(self.store, self.manifest)
        end = derive_data_end_date(self.store)
        if data_end_date is not None and data_end_date != end["data_end_date"]:
            raise Refusal(
                f"--data-end-date {data_end_date} != {end['data_end_date']} derived from "
                f"{self.store}; the date is derived once, from the frozen bytes"
            )
        self.end = end
        self.data_end_date: str = end["data_end_date"]
        self.identity = code_identity(repo_root)
        self.build_sha: str | None = None if self.identity["dirty"] else self.identity["git_sha"]
        self.runner = runner
        self.failed = 0

    def open(self, extra: dict[str, Any]) -> None:
        self.out_root.mkdir(parents=True)
        (self.out_root / "logs").mkdir()
        self.cwd = build_sandbox(self.repo_root, self.store, self.out_root / "_cwd")
        self.env = child_env(self.repo_root, self.identity)
        _write_json(
            self.out_root / "run_manifest.json",
            {
                "mode": self.mode,
                "prereg": PREREG,
                "recipe_argv": list(RECIPE_ARGV),
                "store": str(self.store),
                "manifest": str(self.manifest.resolve()),
                "manifest_sha256": self.manifest_sha256,
                **self.end,
                "code_identity": self.identity,
                "sandbox_cwd": str(self.cwd),
                "max_failed_draws": MAX_FAILED_DRAWS,
                **extra,
                "opened_at": _now(),
            },
            exclusive=True,
        )

    def check_unmoved(self) -> None:
        try:
            manifest_sha = verify_store(self.store, self.manifest)
        except Refusal as exc:
            raise IntegrityError(f"the frozen store moved mid-run: {exc}") from exc
        # A store rewritten together with its manifest still verifies against itself; the
        # run is bound to the manifest it opened with.
        if manifest_sha != self.manifest_sha256:
            raise IntegrityError(
                f"the frozen store moved mid-run: {self.manifest} is not the manifest the run "
                f"opened with (sha256 {self.manifest_sha256} -> {manifest_sha})"
            )
        now = code_identity(self.repo_root)
        if now != self.identity:
            raise IntegrityError(
                f"the code moved mid-run: {self.identity['git_sha']} -> {now['git_sha']} "
                f"(dirty {self.identity['dirty']} -> {now['dirty']}); every draw must run "
                "the same code"
            )

    def draw(self, label: str, seed: int) -> dict[str, Any]:
        self.check_unmoved()
        out_dir = self.out_root / label
        argv = draw_argv(seed, out_dir, self.store, self.data_end_date)
        log = self.out_root / "logs" / f"{label}.log"
        started, t0 = _now(), time.monotonic()
        rc = self.runner(argv, self.cwd, self.env, log)
        wall = round(time.monotonic() - t0, 1)
        result = read_draw(out_dir, seed, self.build_sha) if rc == 0 else {
            "status": "FAILED",
            "reason": f"train exited rc={rc} (see {log})",
        }  # fmt: skip
        record = {
            "label": label,
            "seed": seed,
            **result,
            "rc": rc,
            "val_years": RECIPE_VAL_YEARS,
            "data_dir": str(self.store),
            "manifest_sha256": self.manifest_sha256,
            "data_end_date": self.data_end_date,
            "code_sha": self.identity["git_sha"],
            "code_dirty": self.identity["dirty"],
            "output_dir": str(out_dir),
            "artifacts_sha256": _artifact_hashes(out_dir) if out_dir.is_dir() else None,
            "argv": argv,
            "log": str(log),
            "started_at": started,
            "wall_seconds": wall,
        }
        out_dir.mkdir(parents=True, exist_ok=True)
        _write_json(out_dir / "remeasure_draw.json", record, exclusive=True)
        with open(self.out_root / "draws.jsonl", "a") as f:
            f.write(json.dumps(record, default=str) + "\n")
        if record["status"] == "INVALID":
            raise IntegrityError(f"{label}: the artifact contradicts its flags: {record['reason']}")
        if record["status"] == "FAILED":
            self.failed += 1
        return record

    def not_run(self, label: str, seed: int, reason: str) -> dict[str, Any]:
        record = {"label": label, "seed": seed, "status": "NOT_RUN", "reason": reason}
        with open(self.out_root / "draws.jsonl", "a") as f:
            f.write(json.dumps(record) + "\n")
        return record


# ── the statistic ────────────────────────────────────────────────────────────────────


def agreed_geometry(ok: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """The one split geometry every completed draw recorded, or refuse.

    A bar is ONE measurement under ONE geometry; the gate compares a candidate against
    it field by field (`equities_gate.decide`), so draws that disagree on a field have no
    geometry to record, and a field no draw recorded is not agreement. Compared by type
    AND value, the gate's own rule (``True == 1``, ``12.0 == 12``) — pairwise, never
    hashed, so an unhashable value is a refusal, not a TypeError.

    Then the agreed value itself (`geometry_defect`: the gate's validator, then the
    recipe's split algorithm). `read_draw` already refuses such a draw on the `cmd_run`
    path; this is the same check again over whatever records reach `summarize()`, so
    agreement on a value the gate refuses — or on `window_purge_v1` — is never a bar."""
    fields = geometry_fields()
    for d in ok:
        if not isinstance(d.get("geometry"), dict):
            raise IntegrityError(f"seed {d['seed']} records no geometry")
    agreed: dict[str, Any] = {}
    for field in fields:
        for d in ok:
            if d["geometry"].get(field) is None:
                raise IntegrityError(f"seed {d['seed']} records no {field} ({GEOMETRY_ABSENT})")
        values = [(d["seed"], d["geometry"][field]) for d in ok]
        if not values:
            continue
        first = values[0][1]
        if any(type(v) is not type(first) or v != first for _, v in values):
            seen = ", ".join(f"seed {s}={v!r}" for s, v in values)
            raise IntegrityError(
                f"the draws disagree on {field} ({seen}): a bar is one geometry, and the "
                "gate compares a candidate against it field by field"
            )
        defect = geometry_defect(field, first)
        if defect:
            raise IntegrityError(f"the draws agree on {defect}")
        agreed[field] = first
    return agreed


def summarize(draws: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """The pre-registered bar: max of rank_ic and, separately, max of rank_ic_ir, with
    the split geometry the draws agree on (`agreed_geometry`, which refuses otherwise)
    as the ``gate_bar_<field>`` keys the promotion gate reads."""
    ok = [d for d in draws if d["status"] == "OK"]
    geometry = agreed_geometry(ok)
    n_failed = sum(d["status"] == "FAILED" for d in draws)
    n_not_run = sum(d["status"] == "NOT_RUN" for d in draws)
    summary: dict[str, Any] = {
        "prereg": PREREG,
        "k_planned": len(draws),
        "n_ok": len(ok),
        "n_failed": n_failed,
        "n_not_run": n_not_run,
        "max_failed_draws": MAX_FAILED_DRAWS,
        "bar": None,
        "no_bar_reason": None,
    }
    injecting = [d for d in ok if d["injected_adopted_features"]]
    if injecting:
        names = sorted({n for d in injecting for n in d["injected_adopted_features"]})
        summary["no_bar_reason"] = (
            f"{len(injecting)} of {len(draws)} draws injected PG-adopted features (seeds "
            f"{[d['seed'] for d in injecting]}: {names}); the pre-registration requires "
            "none, because their values are computed from PG at train time, not frozen"
        )
    elif n_failed > MAX_FAILED_DRAWS:
        summary["no_bar_reason"] = (
            f"{n_failed} of {len(draws)} draws failed (> {MAX_FAILED_DRAWS}): stop and "
            "report before setting any bar"
        )
    elif n_not_run or not ok:
        summary["no_bar_reason"] = f"{n_not_run} draws not run, {len(ok)} completed"
    else:
        best_ic = max(ok, key=lambda d: d["rank_ic"])
        best_ir = max(ok, key=lambda d: d["rank_ic_ir"])
        summary["bar"] = {
            "gate_bar_rank_ic": best_ic["rank_ic"],
            "gate_bar_rank_ic_seed": best_ic["seed"],
            "gate_bar_rank_ic_ir": best_ir["rank_ic_ir"],
            "gate_bar_rank_ic_ir_seed": best_ir["seed"],
            "gate_bar_val_years": RECIPE_VAL_YEARS,
            "gate_bar_basis": EXPECTED_BASIS,
            **{f"gate_bar_{field}": value for field, value in geometry.items()},
            "statistic": "max over the completed draws, per metric separately",
            "n_draws": len(ok),
        }
    return summary


def format_table(draws: Sequence[dict[str, Any]], summary: dict[str, Any]) -> str:
    def num(v: Any, fmt: str) -> str:
        try:
            return format(v, fmt) if v is not None else "-"
        except (TypeError, ValueError):
            return str(v)

    rows = [f"{'seed':>4}  {'status':<7} {'rank_ic':>9} {'rank_ic_ir':>10} {'iter':>5} "
            f"{'n_feat':>6} {'wall_s':>8}  reason"]  # fmt: skip
    for d in draws:
        rows.append(
            f"{d['seed']:>4}  {d['status']:<7} {num(d.get('rank_ic'), '.5f'):>9} "
            f"{num(d.get('rank_ic_ir'), '.4f'):>10} {num(d.get('best_iteration'), 'd'):>5} "
            f"{num(d.get('n_features'), 'd'):>6} {num(d.get('wall_seconds'), '.1f'):>8}  "
            f"{d.get('reason') or ''}"
        )
    bar = summary["bar"]
    if bar:
        rows.append(
            f"GATE_BAR rank_ic={bar['gate_bar_rank_ic']:.6f} (seed {bar['gate_bar_rank_ic_seed']}) "
            f"rank_ic_ir={bar['gate_bar_rank_ic_ir']:.4f} (seed {bar['gate_bar_rank_ic_ir_seed']}) "
            f"over {bar['n_draws']} of {summary['k_planned']} draws; val_years="
            f"{bar['gate_bar_val_years']} basis={bar['gate_bar_basis']}"
            + "".join(f" {f}={bar[f'gate_bar_{f}']}" for f in geometry_fields())
        )
    else:
        rows.append(f"NO BAR: {summary['no_bar_reason']}")
    return "\n".join(rows)


# ── subcommands ──────────────────────────────────────────────────────────────────────


def cmd_repeat(s: Session) -> int:
    s.open({"seeds": [REPEAT_SEED, REPEAT_SEED]})
    draws = [s.draw(f"repeat_{tag}_seed{REPEAT_SEED}", REPEAT_SEED) for tag in ("a", "b")]
    s.check_unmoved()
    a, b = (d["artifacts_sha256"] or {} for d in draws)
    complete = all(d["status"] == "OK" for d in draws) and all(
        v is not None for v in (*a.values(), *b.values())
    )
    identical = complete and a == b
    record = {
        "identical": identical,
        "seed": REPEAT_SEED,
        "compared": list(_paired().DETERMINISM_ARTIFACTS),
        "hashes": {"a": a, "b": b},
        "metrics": [{k: d.get(k) for k in ("status", "rank_ic", "rank_ic_ir")} for d in draws],
        "manifest_sha256": s.manifest_sha256,
        "data_end_date": s.data_end_date,
        "code_identity": s.identity,
        "checked_at": _now(),
    }
    _write_json(s.out_root / "repeatability.json", record, exclusive=True)
    print(json.dumps(record, indent=2, default=str))
    if not identical:
        why = "a draw failed or an artifact is missing" if not complete else "the bytes differ"
        print(f"NOT REPEATABLE: {why} — S5 must not run on this host/code/store")
        return EXIT_NO_RESULT
    print("REPEATABLE: seed 42 trained twice, determinism artifacts byte-identical")
    return EXIT_OK


def check_repeatability(path: Path, s: Session) -> str:
    """S4 gates S5: identical, and bound to this manifest, date and code identity."""
    try:
        rec = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise Refusal(f"{path}: no readable repeatability record ({exc})") from exc
    problems = []
    if rec.get("identical") is not True:
        problems.append("identical is not true")
    if rec.get("manifest_sha256") != s.manifest_sha256:
        problems.append("checked on a different store manifest")
    if rec.get("data_end_date") != s.data_end_date:
        problems.append(f"checked at data_end_date {rec.get('data_end_date')}")
    if rec.get("code_identity") != s.identity:
        problems.append(
            "checked on a different code identity (sha, local changes, libraries or env pins)"
        )
    if problems:
        raise Refusal(f"{path} does not license this run: {'; '.join(problems)}")
    return sha256_file(path)


def cmd_run(s: Session, repeatability: Path) -> int:
    rec_sha = check_repeatability(repeatability, s)
    s.open(
        {
            "seeds": list(PREREG_SEEDS),
            "repeatability": str(repeatability.resolve()),
            "repeatability_sha256": rec_sha,
        }
    )
    draws: list[dict[str, Any]] = []
    for seed in PREREG_SEEDS:
        label = f"seed_{seed}"
        injected = [d["label"] for d in draws if d.get("injected_adopted_features")]
        if s.failed > MAX_FAILED_DRAWS:
            draws.append(s.not_run(label, seed, f"stopped after {s.failed} failed draws"))
            continue
        if injected:
            why = f"stopped: {injected[0]} injected PG-adopted features, so no bar is possible"
            draws.append(s.not_run(label, seed, why))
            continue
        draws.append(s.draw(label, seed))
    s.check_unmoved()
    summary = summarize(draws)
    _write_json(s.out_root / "summary.json", {**summary, "draws": draws}, exclusive=True)
    print(format_table(draws, summary))
    return EXIT_OK if summary["bar"] else EXIT_NO_RESULT


def main(argv: Sequence[str] | None = None, *, runner: Runner | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    sub = p.add_subparsers(dest="cmd", required=True)
    fz = sub.add_parser("freeze", help="S2: copy the live store and write its manifest")
    fz.add_argument("--src", type=Path, default=PROJECT_ROOT / "data" / "equities")
    fz.add_argument("--dest", type=Path, required=True)
    for name, help_ in (("repeat", "S4: seed 42 twice"), ("run", "S5: the 8 seeds")):
        sp = sub.add_parser(name, help=help_)
        sp.add_argument("--freeze-dir", type=Path, required=True, help="the freeze --dest")
        sp.add_argument("--out-root", type=Path, required=True, help="single-use")
        sp.add_argument("--data-end-date", default=None, help="assert the derived date")
        if name == "run":
            sp.add_argument("--repeatability", type=Path, required=True)
    args = p.parse_args(argv)
    try:
        if args.cmd == "freeze":
            print(json.dumps(freeze(args.src, args.dest), indent=2, default=str))
            return EXIT_OK
        s = Session(
            mode=args.cmd,
            freeze_dir=args.freeze_dir,
            out_root=args.out_root,
            data_end_date=args.data_end_date,
            runner=runner or subprocess_runner,
            repo_root=PROJECT_ROOT,
        )
        if args.cmd == "repeat":
            return cmd_repeat(s)
        return cmd_run(s, args.repeatability)
    except Refusal as exc:
        kind = "BROKEN" if isinstance(exc, IntegrityError) else "REFUSED"
        print(f"{kind}: {exc}", file=sys.stderr)
        return EXIT_REFUSED


if __name__ == "__main__":
    sys.path.insert(0, str(PROJECT_ROOT / "src"))
    sys.exit(main())
