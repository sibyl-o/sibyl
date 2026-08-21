#!/usr/bin/env python
"""A6 C1 calibration-corpus collection driver (amendment §2.1, §3 step 3).

Drives the frozen collection machinery with the REAL bare single-turn
instrument, in rounds of one full geometry per stream, under the §2.1
adaptive rule. This driver holds NO criteria logic — the FROZEN
derivation script judges every round boundary via its exit code (0 =
sealed, stop; 3 = extend; 2 = terminal, stop).

Hard preconditions before ANY calibration call (all fail-closed):
1. FREEZE TRIPWIRE — every §4-frozen file AND every collection-instrument
   module hashes to the value embedded below (transcribed from the
   amendment's freeze record + addendum).
2. CLEAN TREE — `git status --porcelain` must be empty: an uncommitted
   instrument edit across the multi-day resumable window would be
   invisible to both the tripwire and the per-row `instrument_sha`.
3. IMPORT-PATH ASSERT — the verified tree must be the executing tree
   (a divergent site-packages install cannot impersonate it).
4. PROVENANCE CONTINUITY — relaunches append to the provenance log and
   REFUSE on COLLECTION-identity drift (model, seed, geometry, prompt
   template, instrument-module hashes, python/numpy). Drift confined to
   the DERIVATION surface (frozen derivation hashes, this driver, repo
   sha) is a recorded supersession, not a refusal: the rows never passed
   through that code, and the tripwire ensures only §4-recorded versions
   run.

Round discipline (findings of the 5-lens adversarial workflow, PR-recorded):
- A PARTIAL round is completed before any boundary derivation (§2.1:
  checks run only at round boundaries).
- Round completion means VERIFIED: a durable fidelity marker is written
  only after the frozen §2.2 replay assertion passes; unmarked complete
  rounds are re-verified (and the refusal floor re-evaluated) on every
  launch.
- The frozen derive script consumes a SEALED snapshot (complete rounds,
  healed, clean rows) — never the live self-healing ledger.

Exit codes: 0 = criteria SEALED; 2 = terminal finding (derive exit 2);
3 = paused (rounds remain; relaunch to continue); 4 = instrument
refusal (distinct from a criteria verdict — instrument-lane forward
path); 1 = structural error. The outcome is also written
machine-readably to <out>/outcome.json.

The §4 base seed 20260820 is HARDCODED — there is no seed flag; a
different seed would be a §2.7 deviation, not a CLI option.
"""

from __future__ import annotations

import sys
from pathlib import Path

# FIRST, before ANY further import: drop the auto-prepended script dir from
# sys.path — an untracked scripts/json.py (or hashlib.py, …) would otherwise
# shadow stdlib for everything below (PR #1930 panel, 7/7). The one module
# this driver needs from scripts/ (rsi_build_geometry) is added back
# explicitly later and is covered by the import-closure audit.
_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
sys.path[:] = [p for p in sys.path if p not in ("", _SCRIPTS_DIR)]

import argparse  # noqa: E402
import hashlib  # noqa: E402
import json  # noqa: E402
import subprocess  # noqa: E402
from datetime import UTC, datetime  # noqa: E402

#: §4 freeze record, transcribed — the frozen derivation surface
FROZEN_HASHES = {
    "scripts/rsi_derive_criteria_v2.py": (
        "204a26bdecaa0e1c70e28de56297b8a606ce4149f39a195083bb4af86cec289b"
    ),
    "src/sibyl/research/rsi_experiment/a6_constants.py": (
        "b4416a596f815eaef97060e6d27af7237bf07dd0048f37406ade1ae517df9336"
    ),
    "src/sibyl/research/rsi_experiment/corpus.py": (
        "b8582f0c81fed0afd140e1e50df2e31b836daaf5c4bbe24d1277a0c500e5a39a"
    ),
    "src/sibyl/research/rsi_experiment/llm_nulls.py": (
        "d0ac9ee47a1c8cdbf2c9b94947a544bb1c5a8a2ce2153278c885564af31b05cc"
    ),
    "src/sibyl/research/rsi_experiment/corpus_sufficiency.py": (
        "850316e9183691b4caa78b0a78a36217cf0c6f9a5b41ef390dcf8259399817bd"
    ),
    "src/sibyl/research/rsi_experiment/derivation.py": (
        "aafff0a0274e4978ebea19ea97b4bb0618d334752521c02fcf61b1d3aa157d65"
    ),
}

#: collection-instrument modules (§2.7 "instrument frozen") — hashes
#: recorded in the §4 addendum alongside this driver's own hash
INSTRUMENT_HASHES = {
    "src/sibyl/research/rsi_experiment/collector.py": (
        "38669d0c4256ce02760d13a388401193b2680e9477115a693fc9ea7b155d6c8b"
    ),
    "src/sibyl/research/rsi_experiment/generators.py": (
        "4c8ccf1aafebc1130d79fd2420e8c9730089ed60d8ade48bddecd560758bc8e2"
    ),
    "src/sibyl/research/rsi_experiment/runner.py": (
        "95b3e3267019edd94da1b8b8dc510ad894d621a936fa803a25b96dc7f52336af"
    ),
    "src/sibyl/research/rsi_experiment/gate.py": (
        "8ae5eb29596b798ae4daba2444c7e6bf6f9d5247f0d06b22ac7eac6c9c9d362a"
    ),
    "src/sibyl/research/rsi_experiment/state.py": (
        "2cdf3f2b006f54e2ac18af79d0a0f797849c350daa9c669520fe7dbd9b282794"
    ),
    "src/sibyl/research/rsi_experiment/canary.py": (
        "84572e12fca3cf529b22540cac7ae9fda6ba695230046d633b1820e3692c2b3c"
    ),
    "src/sibyl/research/rsi_experiment/worlds.py": (
        "204d77041575f9095aafea2dbf49b0c7a65055c6a8f779fbc5eb132572959de6"
    ),
}

#: identity fields the collected ROWS are a function of — drift here means
#: the corpus is no longer one lineage, so continuity REFUSES. The
#: remaining fields (frozen derivation hashes, this driver's own hash, the
#: repo sha) are code the rows never passed through: drift there is a
#: recorded SUPERSESSION — legitimate only because the freeze tripwire
#: verifies the CURRENT §4 tables on every launch, so only
#: amendment-recorded versions can ever execute.
#:
#: LOAD-BEARING INVARIANT (panel round 8): this driver is
#: orchestration-only — every row-AFFECTING parameter (model, seed,
#: geometry, prompt template, the collection modules themselves,
#: python/numpy) MUST be represented by a collection-identity key, never
#: only by driver_sha256. instrument_git_sha's membership here is
#: content-redundancy only (mixed drift refuses, so it can supersede only
#: while instrument_hashes is unchanged). A driver change that touches
#: row-affecting behavior must move the corresponding value into the
#: collection identity FIRST; the membership matrix test pins every key.
_DERIVATION_IDENTITY_KEYS = ("frozen_hashes", "driver_sha256", "instrument_git_sha")

#: §4 ruling reference REQUIRED for any supersession launch — carried into
#: the durable provenance record so every supersession is linked to the
#: amendment note that authorizes it. Blank ⇒ supersession REFUSES (a
#: supersession without a recorded ruling is just drift). Update this
#: alongside each §4 supersession note.
SUPERSESSION_RULING_REF = (
    "A6 §4 addendum 2026-08-21 — mid-collection instrument repair "
    "(corpus_sufficiency 6c233e83…→850316e9…; operator-signed RULING line)"
)


def evaluate_identity_drift(prior: dict, current: dict) -> tuple[str, list[str]]:
    """Classify provenance drift across launches: 'ok' | 'supersession' |
    'refuse'. Key-set ASYMMETRY (a key missing from either side) refuses
    regardless of the key's class, as does any collection-key value drift
    — fail-closed by construction (panel round 8: without the set guard, a
    missing DERIVATION key sailed through as supersession)."""
    if set(prior) != set(current):
        return "refuse", sorted(set(prior) ^ set(current))
    drifted = sorted(k for k in prior if prior[k] != current[k])
    if any(k not in _DERIVATION_IDENTITY_KEYS for k in drifted):
        return "refuse", drifted
    if drifted:
        return "supersession", drifted
    return "ok", []


def supersession_record(drifted: list[str]) -> dict:
    """Durable launch-record entry for a derivation-surface supersession.
    Raises if no §4 ruling reference is embedded — a supersession without
    an authorizing ruling must not launch."""
    if not SUPERSESSION_RULING_REF.strip():
        raise RuntimeError("supersession without a §4 ruling reference — refuse")
    return {"drifted": drifted, "ruling_ref": SUPERSESSION_RULING_REF}


MODEL = "claude-sonnet-5"  # the run-3 instrument's model, unchanged
CANARY_K = 8
CANARY_H = 2
MASTER_SEED = 20260820  # §4 base seed — HARDCODED, not a flag

#: the run-3 frozen geometry artifact's sha256 (recorded in the run-3
#: verdict provenance) — the whole lineage calibrates on THESE bytes
FROZEN_GEOMETRY_SHA256 = "73e15603f4c38ed219fe14c80e65f7303763a49e0bb49d219cdd5f790bced83f"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _outcome(out: Path, kind: str, detail: str) -> None:
    (out / "outcome.json").write_text(
        json.dumps(
            {"outcome": kind, "detail": detail, "at": datetime.now(UTC).isoformat()}, indent=2
        )
        + "\n"
    )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out-dir", default="data/research/rsi_run4")
    ap.add_argument("--geometry", default="data/research/rsi_run3/rsi_geometry.npz")
    ap.add_argument(
        "--max-rounds-this-run",
        type=int,
        default=None,
        help="pause after N newly collected rounds (resume later); the §2.1 "
        "cap itself is enforced by the frozen derive script",
    )
    args = ap.parse_args()

    root = _repo_root()
    out = Path(args.out_dir).resolve()
    geometry = Path(args.geometry).resolve()

    # ---- precondition 1: FREEZE TRIPWIRE
    for rel, want in {**FROZEN_HASHES, **INSTRUMENT_HASHES}.items():
        got = _sha256(root / rel)
        if got != want:
            print(f"FREEZE MISMATCH: {rel}\n  want {want}\n  got  {got}", file=sys.stderr)
            return 1
    print("freeze tripwire: §4 + instrument hashes verified ✓")

    # ---- precondition 2: CLEAN TREE with a narrow untracked ALLOWLIST
    # (PR #1930 panel, 7/7): tracked modifications ALWAYS refuse; untracked
    # files refuse UNLESS they sit under data/ — the non-importable runtime-
    # artifact tree (gmk daemon checkpoints etc.). Everything the instrument
    # READS from data/ is sha-pinned (the geometry) or lives in the gitignored
    # out-dir, so an allowed untracked file cannot reach execution; any
    # untracked file anywhere else (scripts/, src/, root — the import-
    # shadowing surface) stays a loud launch blocker. The import-closure
    # audit below is the backstop for anything that slips through.
    status = subprocess.run(
        ["git", "-c", "core.quotepath=false", "status", "--porcelain", "--untracked-files=all"],
        capture_output=True,
        text=True,
        cwd=root,
        check=True,
    ).stdout.splitlines()
    # allowlisted non-importable trees: runtime/model artifacts (gmk holds
    # daemon checkpoints under data/ and PG-registry model artifacts under
    # models/ — neither is on sys.path; everything the instrument reads
    # from them is sha-pinned; the import-closure audit is the backstop).
    # The same tuple scopes BOTH the untracked allowlist and the index-flag
    # carve-out below — one criterion, one list, tighten both in one edit.
    nonimportable_trees = ("data/", "models/")
    violations = [
        ln for ln in status if not (ln.startswith("??") and ln[3:].startswith(nonimportable_trees))
    ]
    if violations:
        print("DIRTY TREE — refuse to collect:\n" + "\n".join(violations), file=sys.stderr)
        return 1
    # skip-worktree/assume-unchanged would make a tracked edit invisible to
    # porcelain — refuse any non-normal index flag OUTSIDE the allowlisted
    # non-importable trees (panel, Kimi). gmk's runtime-state architecture
    # deliberately skip-worktrees tracked seed files under data/ and
    # models/ — the same criterion applies: off sys.path, outside the
    # instrument's read-closure, so a masked edit there cannot reach
    # execution. The carve-out admits ONLY the two tags that architecture
    # produces (S skip-worktree, h assume-unchanged); any other non-normal
    # tag (unmerged, removed, …) refuses EVERYWHERE, and a flag on ANY
    # source/instrument path still refuses (panel round 7, GLM).
    flagged = subprocess.run(
        ["git", "-c", "core.quotepath=false", "ls-files", "-v"],
        capture_output=True,
        text=True,
        cwd=root,
        check=True,
    ).stdout
    lowered = [
        ln
        for ln in flagged.splitlines()
        if ln
        and ln[0] != "H"
        and not (ln[0] in ("S", "h") and ln[2:].startswith(nonimportable_trees))
    ]
    if lowered:
        print(
            "INDEX FLAGS — skip-worktree/assume-unchanged set on tracked files:\n"
            + "\n".join(lowered[:5]),
            file=sys.stderr,
        )
        return 1

    import numpy as _np

    import sibyl.claude_cli as _cli_mod
    import sibyl.research.rsi_experiment.canary as _canary_mod
    import sibyl.research.rsi_experiment.collector as _collector_mod
    import sibyl.research.rsi_experiment.corpus as _corpus_mod
    import sibyl.research.rsi_experiment.gate as _gate_mod
    import sibyl.research.rsi_experiment.generators as _generators_mod
    import sibyl.research.rsi_experiment.runner as _runner_mod
    from sibyl.claude_cli import ThrottlePolicy
    from sibyl.research.rsi_experiment.a6_constants import A6_CONSTANTS
    from sibyl.research.rsi_experiment.canary import InstrumentRefusal
    from sibyl.research.rsi_experiment.collector import (
        CollectionConfig,
        CorpusLedger,
        collect_round,
        complete_round_count,
        evaluate_collection_refusal,
        load_fidelity_markers,
        mark_fidelity_verified,
        round_digest,
        seal_corpus,
        verify_round_fidelity,
    )
    from sibyl.research.rsi_experiment.generators import LlmDensityGenerator
    from sibyl.research.rsi_experiment.state import ExperimentConfig

    # ---- precondition 3: verified tree == executing tree, for EVERY
    # instrument module actually imported (PR #1929 panel, OpenAI/Grok)
    for mod in (
        _corpus_mod,
        _collector_mod,
        _generators_mod,
        _runner_mod,
        _gate_mod,
        _canary_mod,
        _cli_mod,
    ):
        mod_file = mod.__file__
        if mod_file is None:
            print(f"IMPORT-PATH MISMATCH: {mod.__name__} has no __file__", file=sys.stderr)
            return 1
        mod_path = Path(mod_file).resolve()
        if root not in mod_path.parents:
            print(f"IMPORT-PATH MISMATCH: executing {mod_path}, verified {root}", file=sys.stderr)
            return 1

    sys.path.insert(0, _SCRIPTS_DIR)
    from rsi_build_geometry import load_geometry

    # ---- precondition 3b: IMPORT-CLOSURE AUDIT (PR #1930 panel, Kimi):
    # every module executing from inside the repo must be a git-TRACKED
    # file — an untracked shadow module, in-repo sitecustomize, or injected
    # submodule anywhere in the closure refuses the launch.
    tracked = set(
        subprocess.run(
            ["git", "ls-files"], capture_output=True, text=True, cwd=root, check=True
        ).stdout.splitlines()
    )
    for name, mod in list(sys.modules.items()):
        f = getattr(mod, "__file__", None)
        if f is None:
            continue  # builtins / frozen
        p = Path(f).resolve()
        try:
            rel_path = p.relative_to(root)
        except ValueError:
            continue  # stdlib / venv — outside the tree
        if ".venv" in rel_path.parts:
            continue  # in-repo virtualenv site-packages (gitignored)
        if str(rel_path) not in tracked:
            print(
                f"UNVERIFIED MODULE EXECUTED FROM THE TREE: {name} -> {rel_path}",
                file=sys.stderr,
            )
            return 1

    if not geometry.exists():
        print(f"geometry artifact missing: {geometry}", file=sys.stderr)
        return 1
    # the geometry is PINNED: the run-3 frozen artifact the whole lineage
    # calibrates on (sha recorded in the run-3 verdict provenance)
    geo_sha = _sha256(geometry)
    if geo_sha != FROZEN_GEOMETRY_SHA256:
        print(
            f"GEOMETRY MISMATCH: {geometry}\n  want {FROZEN_GEOMETRY_SHA256}\n  got  {geo_sha}",
            file=sys.stderr,
        )
        return 1
    batch, geom = load_geometry(str(geometry))
    config = ExperimentConfig()
    out.mkdir(parents=True, exist_ok=True)
    ledger_path = out / "corpus.jsonl"
    seal_path = out / "corpus_sealed.jsonl"
    report_path = out / "derivation_report.json"
    markers_path = out / "fidelity_verified.json"
    prov_path = out / "collection_provenance.json"

    git_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], capture_output=True, text=True, cwd=root, check=True
    ).stdout.strip()

    cc = CollectionConfig(
        master_seed=MASTER_SEED,
        k_pairs=CANARY_K,
        h_blocks=CANARY_H,
        slots_per_block=config.slots_per_block,
        model_id=MODEL,
        instrument_sha=git_sha[:16],
        ledger_path=ledger_path,
    )
    gen = LlmDensityGenerator(geom, model=MODEL, throttle_policy=ThrottlePolicy(max_attempts=5))

    # canonical prompt-template hash (§2.7): render with fixed placeholders
    template_hash = hashlib.blake2b(
        gen._prompt(["ineligible"], 0, 24).encode(), digest_size=16
    ).hexdigest()

    # ---- precondition 4: SINGLE COLLECTOR (O_EXCL lock — two concurrent
    # writers would interleave a mixed corpus; PR #1929 panel, OpenAI/Kimi)
    import atexit
    import os as _os
    import platform as _platform

    lock_path = out / "collector.lock"
    try:
        fd = _os.open(str(lock_path), _os.O_CREAT | _os.O_EXCL | _os.O_WRONLY)
        _os.write(fd, f"{_os.getpid()}@{_platform.node()}\n".encode())
        _os.close(fd)
    except FileExistsError:
        print(
            f"LOCKED: {lock_path} exists ({lock_path.read_text().strip()}) — "
            "another collector owns this out-dir (remove the lock ONLY if that "
            "process is confirmed dead)",
            file=sys.stderr,
        )
        return 1
    atexit.register(lambda: lock_path.unlink(missing_ok=True))

    # ---- precondition 5: PROVENANCE CONTINUITY (append-only, drift refuses;
    # a ledger without provenance is a foreign artifact — refuse)
    identity = {
        "model": MODEL,
        "instrument_git_sha": git_sha,
        "master_seed": MASTER_SEED,
        "geometry_sha256": geo_sha,
        "prompt_template_hash": template_hash,
        "driver_sha256": _sha256(Path(__file__)),
        "python_version": _platform.python_version(),
        "numpy_version": _np.__version__,
        "frozen_hashes": FROZEN_HASHES,
        "instrument_hashes": INSTRUMENT_HASHES,
    }
    launches: list[dict] = []
    supersession: dict | None = None
    if prov_path.exists():
        launches = json.loads(prov_path.read_text())
        prior = launches[0]["identity"]
        kind, drift = evaluate_identity_drift(prior, identity)
        if kind == "refuse":
            print(f"PROVENANCE DRIFT across launches: {drift} — refuse", file=sys.stderr)
            return 1
        if kind == "supersession":
            try:
                supersession = supersession_record(drift)
            except RuntimeError as exc:
                print(f"PROVENANCE: {exc}", file=sys.stderr)
                return 1
            print(
                f"DERIVATION SUPERSESSION across launches: {drift} — collection "
                "identity intact (rows are a function of model/seed/geometry/"
                "prompt/instrument only); the freeze tripwire verified the "
                "CURRENT §4 tables above; committed rows are never re-drawn. "
                f"Authorizing ruling: {supersession['ruling_ref']}. "
                "Proceeding under the superseding derivation surface."
            )
    elif ledger_path.exists():
        print(
            f"LEDGER WITHOUT PROVENANCE: {ledger_path} exists but "
            f"{prov_path} does not — refusing to adopt a foreign ledger",
            file=sys.stderr,
        )
        return 1
    launch_entry: dict = {"at": datetime.now(UTC).isoformat(), "identity": identity}
    if supersession is not None:
        launch_entry["supersession"] = supersession
    launches.append(launch_entry)
    prov_path.write_text(json.dumps(launches, indent=2) + "\n")

    ledger = CorpusLedger(ledger_path)
    min_rounds = int(A6_CONSTANTS["min_rounds"])
    max_rounds = int(A6_CONSTANTS["max_rounds"])
    newly = 0
    while True:
        rows = ledger.load()
        done = complete_round_count(rows, cc)

        # ---- complete a PARTIAL round before ANY boundary work (§2.1)
        if any(d["round"] == done for d in rows.values()):
            print(f"resuming partial round {done} …")
            try:
                collect_round(done, gen, batch, geom, config, cc)
                mark_fidelity_verified(markers_path, done, round_digest(ledger.load(), done, cc))
            except InstrumentRefusal as exc:
                print(f"INSTRUMENT REFUSAL: {exc}", file=sys.stderr)
                print(_WEDGE_NOTE, file=sys.stderr)
                _outcome(out, "instrument_refusal", str(exc))
                return 4
            newly += 1
            continue

        # ---- round completion means VERIFIED: refusal floor + fidelity are
        # re-established for every complete round on every launch (a round
        # that finished over-floor just before a crash can never seal —
        # PR #1929 panel, OpenAI)
        verified = load_fidelity_markers(markers_path)
        per_stream = CANARY_K * 2 * CANARY_H * config.slots_per_block
        for rnd in range(done):
            round_rows = {k: v for k, v in rows.items() if v["round"] == rnd}
            if starved := evaluate_collection_refusal(
                round_rows, total_slots=2 * per_stream, per_stream_slots=per_stream
            ):
                print(f"INSTRUMENT REFUSAL (round {rnd}): {starved}", file=sys.stderr)
                print(_WEDGE_NOTE, file=sys.stderr)
                _outcome(out, "instrument_refusal", starved)
                return 4
            ineligible_identity = sum(
                1 for v in round_rows.values() if v["status"] == "ineligible_identity"
            )
            if ineligible_identity:
                # measure-zero in theory (a 1e-9-nat incumbent clone); if it
                # ever fires, say so LOUDLY — identity eligibility reads the
                # realized cells and derive-time fresh worlds could re-judge
                # it (fail-closed there, but the operator must know)
                print(
                    f"NOTE: round {rnd} carries {ineligible_identity} "
                    "INELIGIBLE_IDENTITY slot(s) — see the §4 addendum note",
                    file=sys.stderr,
                )
            if rnd not in verified or verified[rnd] != round_digest(rows, rnd, cc):
                print(f"re-verifying round {rnd} (missing/stale fidelity marker) …")
                try:
                    verify_round_fidelity(rnd, batch, geom, config, cc)
                    mark_fidelity_verified(markers_path, rnd, round_digest(rows, rnd, cc))
                except InstrumentRefusal as exc:
                    print(f"INSTRUMENT REFUSAL: {exc}", file=sys.stderr)
                    print(_WEDGE_NOTE, file=sys.stderr)
                    _outcome(out, "instrument_refusal", str(exc))
                    return 4

        if done >= min_rounds:
            # ---- SEAL (marker-gated + donor-audited), then let the frozen
            # script judge (checks only at round boundaries; the live ledger
            # never reaches the strict loader)
            try:
                sealed_rounds, seal_sha = seal_corpus(
                    cc, seal_path, verified=load_fidelity_markers(markers_path)
                )
            except InstrumentRefusal as exc:
                print(f"INSTRUMENT REFUSAL at seal: {exc}", file=sys.stderr)
                print(_WEDGE_NOTE, file=sys.stderr)
                _outcome(out, "instrument_refusal", str(exc))
                return 4
            print(
                f"boundary after round {done - 1}: sealed {sealed_rounds} round(s) "
                f"({seal_sha[:12]}…) — running the frozen derivation …"
            )
            rc = subprocess.run(
                [
                    sys.executable,
                    str(root / "scripts" / "rsi_derive_criteria_v2.py"),
                    "--corpus",
                    str(seal_path),
                    "--out",
                    str(report_path),
                    "--geometry",
                    str(geometry),
                    "--base-seed",
                    str(MASTER_SEED),
                ],
                cwd=root,
            ).returncode
            if rc == 0:
                print("criteria SEALED — collection complete; certificate issued")
                _outcome(out, "sealed", f"seal={seal_sha}")
                return 0
            if rc == 2:
                print("TERMINAL finding from the frozen derivation — stopping", file=sys.stderr)
                _outcome(out, "terminal", f"seal={seal_sha}")
                return 2
            if rc != 3:
                print(f"derivation structural error (exit {rc})", file=sys.stderr)
                _outcome(out, "structural_error", f"derive exit {rc}")
                return 1
            print("sufficiency: extend by one round (derive exit 3)")
        if done >= max_rounds:
            # unreachable in practice (derive returns terminal at the cap)
            print("round cap reached without a derive verdict", file=sys.stderr)
            _outcome(out, "terminal", "cap reached")
            return 2
        if args.max_rounds_this_run is not None and newly >= args.max_rounds_this_run:
            print(f"paused after {newly} new round(s) — relaunch to continue")
            _outcome(out, "paused", f"{done} complete rounds")
            return 3
        slots_per_round = 2 * CANARY_K * 2 * CANARY_H * config.slots_per_block
        print(
            f"collecting round {done} "
            f"({slots_per_round} calls ≈ {slots_per_round / 8.9 / 60:.1f} h at run-3 pace) …"
        )
        try:
            collect_round(done, gen, batch, geom, config, cc)
            mark_fidelity_verified(markers_path, done, round_digest(ledger.load(), done, cc))
        except InstrumentRefusal as exc:
            print(f"INSTRUMENT REFUSAL: {exc}", file=sys.stderr)
            print(_WEDGE_NOTE, file=sys.stderr)
            _outcome(out, "instrument_refusal", str(exc))
            return 4
        newly += 1
        print(f"round {done} complete + fidelity-verified")


#: printed on every refusal exit — the sanctioned forward path, so nobody
#: hand-edits a ledger under time pressure (PR #1929 panel, Kimi)
_WEDGE_NOTE = (
    "A refusal is DURABLE for this lineage: committed rows are never re-drawn, "
    "so relaunching will refuse again. The sanctioned forward paths are the "
    "amendment's — instrument-lane investigation, or a NEW out-dir for a fresh "
    "lineage. Never hand-edit the ledger. (Note: the bare LLM call is not "
    "seed-deterministic; the corpus guarantee is committed-never-redrawn, not "
    "cross-interruption reproducibility.)"
)


if __name__ == "__main__":
    sys.exit(main())
