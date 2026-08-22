#!/usr/bin/env python
"""A7 calibration-collection launch driver (P-A7-7) — the A6 driver's
preconditions carried VERBATIM (freeze tripwire, clean-tree allowlist,
import-path + import-closure audits, pinned geometry, O_EXCL single
collector, provenance continuity with the signed-supersession mechanism,
durable outcome.json), bound to the A7 three-stream instrument.

Collection loop per §2.6: three streams × 16 trajectory-units × 2 blocks
× 20 slots = 1,920 calls/round; per-(unit, block) incumbent-PMF worlds
shared across streams; rounds min 3 / cap 6; at each boundary from the
minimum the sealed corpus is handed to the FROZEN A7 derive script,
whose exit code decides: 0 sealed / 2 terminal / 3 extend.

Exit codes: 0 sealed / 1 structural or precondition refusal / 2 terminal
/ 3 paused (extend or --max-rounds-this-run) / 4 instrument refusal
(durable for the lineage).

Launch env (gmk, the 08-20 lesson): systemd-run --user
--property=EnvironmentFile=/etc/sibyl/env
--setenv=SIBYL_CLAUDE_CLI_BIN=/home/sibyl/.local/bin/claude
--setenv=PATH=/home/sibyl/.local/bin:… --working-directory=/home/sibyl/sibyl
"""

from __future__ import annotations

import sys
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
sys.path[:] = [p for p in sys.path if p not in ("", _SCRIPTS_DIR)]

import argparse  # noqa: E402
import hashlib  # noqa: E402
import json  # noqa: E402
import subprocess  # noqa: E402
from datetime import UTC, datetime  # noqa: E402

#: the A7 freeze record's frozen DERIVATION surface (hashes recorded in
#: the amendment's freeze addendum before any calibration call)
FROZEN_HASHES = {
    "scripts/rsi_derive_criteria_a7.py": (
        "99016f5338c87c2f5552064d594c1f6d09dc1248e5d5a0930e3a20b7053c53f1"
    ),
    "src/sibyl/research/rsi_experiment/a7_constants.py": (
        "57b52610dcadd0713292ac09d2e9fc4335732465584c55f6fc8d9197c9ec44c8"
    ),
    "src/sibyl/research/rsi_experiment/a7_corpus.py": (
        "1ac6d65d8cb95bfebb83b084ed80abf6e5ac8ce8c037ccfdefe22b0f1cc7ae72"
    ),
    "src/sibyl/research/rsi_experiment/a7_bar.py": (
        "5f37a22626a3ae526834cde664826dd945bf9f6dbaba62608b01d2872fe2de16"
    ),
    "src/sibyl/research/rsi_experiment/a7_sufficiency.py": (
        "6fab5049bd552d5fa3fa2b51134b01db1b6649d2f2175707e5a85e1eb9aca1fe"
    ),
    "src/sibyl/research/rsi_experiment/a7_derive.py": (
        "29d0ca9a09fcf3196c87a52199dd8ee234fc48547b7b56cf67e0b45ef7921283"
    ),
    "src/sibyl/research/rsi_experiment/a7_criteria.py": (
        "c1116f13ebba68741bfc96f8e896e2fee8b3fe4b2ac9c14d376e71f99f621f66"
    ),
    "src/sibyl/research/rsi_experiment/a7_replicates.py": (
        "590d9f81e649416057f302d764aa57a21f468d46977e3a5acb25b03174895ac6"
    ),
    "src/sibyl/research/rsi_experiment/corpus_sufficiency.py": (
        "850316e9183691b4caa78b0a78a36217cf0c6f9a5b41ef390dcf8259399817bd"
    ),
    "src/sibyl/research/rsi_experiment/derivation.py": (
        "aafff0a0274e4978ebea19ea97b4bb0618d334752521c02fcf61b1d3aa157d65"
    ),
    "src/sibyl/research/rsi_experiment/llm_nulls.py": (
        "d0ac9ee47a1c8cdbf2c9b94947a544bb1c5a8a2ce2153278c885564af31b05cc"
    ),
}

#: collection-instrument modules ("instrument frozen") — every module the
#: ROWS are a function of
INSTRUMENT_HASHES = {
    "src/sibyl/research/rsi_experiment/a7_collector.py": (
        "4b910647369c6307550e171a13ccdddd225adaf79402927dfb792c6b19c10fb7"
    ),
    "src/sibyl/research/rsi_experiment/a7_channel.py": (
        "f337969c3820ac74aed2ff4dd2c2045a9c5da077ab692f6d52ead4683c49b0fa"
    ),
    "src/sibyl/research/rsi_experiment/collector.py": (
        "38669d0c4256ce02760d13a388401193b2680e9477115a693fc9ea7b155d6c8b"
    ),
    "src/sibyl/research/rsi_experiment/generators.py": (
        "b340a0128f04b60b879e03a353661c8d73ef921c9da45b804cf2477a2b521cc4"
    ),
    "src/sibyl/research/rsi_experiment/runner.py": (
        "3a6cbc0a0bd7abbb0ab4c2faf3074eab71df59d7fe0072f95e8e95e3486eb36a"
    ),
    "src/sibyl/research/rsi_experiment/gate.py": (
        "1e144b00b4d295c435daa03cc6834db15ac6c3df02546feba9b6584e7ce1b054"
    ),
    "src/sibyl/research/rsi_experiment/state.py": (
        "4668bef05031f832bacaf3881813bf60a1f4bce876cc9a7f7724151c9752cf7f"
    ),
    "src/sibyl/research/rsi_experiment/canary.py": (
        "84572e12fca3cf529b22540cac7ae9fda6ba695230046d633b1820e3692c2b3c"
    ),
    "src/sibyl/research/rsi_experiment/worlds.py": (
        "204d77041575f9095aafea2dbf49b0c7a65055c6a8f779fbc5eb132572959de6"
    ),
    "src/sibyl/research/rsi_experiment/nulls.py": (
        "575da16cda436e4bef6b2a4beb4e81817259a580c23a3e3ad9119845efa85612"
    ),
}

#: identity fields the collected ROWS are a function of — drift refuses;
#: the remaining fields (frozen derivation hashes, this driver's own hash,
#: the repo sha) may supersede ONLY under a recorded amendment ruling.
#: LOAD-BEARING INVARIANT (A6 panel round 8, carried): this driver is
#: orchestration-only — every row-AFFECTING parameter must be represented
#: by a collection-identity key, never only by driver_sha256.
_DERIVATION_IDENTITY_KEYS = ("frozen_hashes", "driver_sha256", "instrument_git_sha")

#: freeze-record ruling reference REQUIRED for any supersession launch.
#: BLANK for a fresh lineage — any derivation-surface drift across
#: launches therefore REFUSES until an amendment ruling is recorded here.
SUPERSESSION_RULING_REF = ""


def evaluate_identity_drift(prior: dict, current: dict) -> tuple[str, list[str]]:
    """Classify provenance drift across launches: 'ok' | 'supersession' |
    'refuse'. Key-set ASYMMETRY refuses regardless of class, as does any
    collection-key value drift — fail-closed by construction."""
    if set(prior) != set(current):
        return "refuse", sorted(set(prior) ^ set(current))
    drifted = sorted(k for k in prior if prior[k] != current[k])
    if any(k not in _DERIVATION_IDENTITY_KEYS for k in drifted):
        return "refuse", drifted
    if drifted:
        return "supersession", drifted
    return "ok", []


def supersession_record(drifted: list[str]) -> dict:
    """Durable launch-record entry for a derivation-surface supersession —
    raises without an authorizing ruling reference."""
    if not SUPERSESSION_RULING_REF.strip():
        raise RuntimeError("supersession without a freeze-record ruling reference — refuse")
    return {"drifted": drifted, "ruling_ref": SUPERSESSION_RULING_REF}


MODEL = "claude-sonnet-5"  # the run-3 instrument's model, unchanged
CANARY_K = 8
CANARY_H = 2
MASTER_SEED = 20260828  # the A7 signed master seed — HARDCODED, not a flag

#: the run-3 frozen geometry artifact's sha256 — the whole lineage
#: calibrates on THESE bytes (unchanged from A6)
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
    ap.add_argument("--out-dir", default="data/research/rsi_run4_a7")
    ap.add_argument("--geometry", default="data/research/rsi_run3/rsi_geometry.npz")
    ap.add_argument(
        "--max-rounds-this-run",
        type=int,
        default=None,
        help="pause after N newly collected rounds (resume later); the cap "
        "itself is enforced by the frozen derive script",
    )
    args = ap.parse_args()

    root = _repo_root()
    out = Path(args.out_dir).resolve()
    geometry = Path(args.geometry).resolve()

    # ---- precondition 0: the PRE-LAUNCH artifacts must exist and be green
    # (§5 step 4-5 — the freeze record embeds them; a missing or red gate
    # bundle means the freeze was never completed)
    prelaunch = out / "prelaunch"
    bundle_path = prelaunch / "prelaunch_bundle.json"
    sweep_path = prelaunch / "sweep_artifact.json"
    if not bundle_path.exists() or not sweep_path.exists():
        print(
            f"PRE-LAUNCH ARTIFACTS MISSING under {prelaunch} — run "
            "scripts/rsi_a7_prelaunch_artifacts.py and complete the freeze "
            "record before any calibration call",
            file=sys.stderr,
        )
        return 1
    bundle = json.loads(bundle_path.read_text())
    sweep = json.loads(sweep_path.read_text())
    if (
        not bundle.get("ok")
        or sweep.get("verdict") != "satisfiable"
        or sweep.get("launch_blocked_by")
    ):
        print(
            f"PRE-LAUNCH GATES NOT GREEN (bundle ok {bundle.get('ok')}, sweep "
            f"{sweep.get('verdict')!r} blocked {sweep.get('launch_blocked_by')}) "
            "— refuse to collect",
            file=sys.stderr,
        )
        return 1

    # ---- precondition 1: FREEZE TRIPWIRE
    for rel, want in {**FROZEN_HASHES, **INSTRUMENT_HASHES}.items():
        got = _sha256(root / rel)
        if got != want:
            print(f"FREEZE MISMATCH: {rel}\n  want {want}\n  got  {got}", file=sys.stderr)
            return 1
    print("freeze tripwire: derivation + instrument hashes verified ✓")

    # ---- precondition 2: CLEAN TREE with the narrow untracked allowlist
    status = subprocess.run(
        ["git", "-c", "core.quotepath=false", "status", "--porcelain", "--untracked-files=all"],
        capture_output=True,
        text=True,
        cwd=root,
        check=True,
    ).stdout.splitlines()
    nonimportable_trees = ("data/", "models/")
    violations = [
        ln for ln in status if not (ln.startswith("??") and ln[3:].startswith(nonimportable_trees))
    ]
    if violations:
        print("DIRTY TREE — refuse to collect:\n" + "\n".join(violations), file=sys.stderr)
        return 1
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
    import sibyl.research.rsi_experiment.a7_channel as _a7_channel_mod
    import sibyl.research.rsi_experiment.a7_collector as _a7_collector_mod
    import sibyl.research.rsi_experiment.canary as _canary_mod
    import sibyl.research.rsi_experiment.collector as _collector_mod
    import sibyl.research.rsi_experiment.gate as _gate_mod
    import sibyl.research.rsi_experiment.generators as _generators_mod
    import sibyl.research.rsi_experiment.runner as _runner_mod
    from sibyl.claude_cli import ThrottlePolicy
    from sibyl.research.rsi_experiment.a7_channel import PROMPT_V3_SKELETON_SHA256
    from sibyl.research.rsi_experiment.a7_collector import (
        A7CollectionConfig,
        A7CorpusLedger,
        a7_round_digest,
        collect_a7_round,
        complete_a7_round_count,
        has_partial_a7_round,
        seal_a7_corpus,
        verify_a7_round_fidelity,
    )
    from sibyl.research.rsi_experiment.a7_constants import A7_CONSTANTS
    from sibyl.research.rsi_experiment.canary import InstrumentRefusal
    from sibyl.research.rsi_experiment.collector import (
        evaluate_collection_refusal,
        load_fidelity_markers,
        mark_fidelity_verified,
    )
    from sibyl.research.rsi_experiment.generators import A7LlmDensityGenerator
    from sibyl.research.rsi_experiment.worlds import incumbent_generated

    # ---- precondition 3: verified tree == executing tree
    for mod in (
        _a7_channel_mod,
        _a7_collector_mod,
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

    # ---- precondition 3b: IMPORT-CLOSURE AUDIT — every module executing
    # from inside the repo must be a git-TRACKED file
    tracked = set(
        subprocess.run(
            ["git", "ls-files"], capture_output=True, text=True, cwd=root, check=True
        ).stdout.splitlines()
    )
    for name, mod in list(sys.modules.items()):
        f = getattr(mod, "__file__", None)
        if f is None:
            continue
        p = Path(f).resolve()
        try:
            rel_path = p.relative_to(root)
        except ValueError:
            continue
        if ".venv" in rel_path.parts:
            continue
        if str(rel_path) not in tracked:
            print(
                f"UNVERIFIED MODULE EXECUTED FROM THE TREE: {name} -> {rel_path}",
                file=sys.stderr,
            )
            return 1

    if not geometry.exists():
        print(f"geometry artifact missing: {geometry}", file=sys.stderr)
        return 1
    geo_sha = _sha256(geometry)
    if geo_sha != FROZEN_GEOMETRY_SHA256:
        print(
            f"GEOMETRY MISMATCH: {geometry}\n  want {FROZEN_GEOMETRY_SHA256}\n  got  {geo_sha}",
            file=sys.stderr,
        )
        return 1
    base_batch, geom = load_geometry(str(geometry))
    out.mkdir(parents=True, exist_ok=True)
    ledger_path = out / "corpus.jsonl"
    seal_path = out / "corpus_sealed.jsonl"
    report_path = out / "derivation_report.json"
    markers_path = out / "fidelity_verified.json"
    prov_path = out / "collection_provenance.json"

    git_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], capture_output=True, text=True, cwd=root, check=True
    ).stdout.strip()

    spb = int(A7_CONSTANTS["block_slots"])
    cc = A7CollectionConfig(
        master_seed=MASTER_SEED,
        k_pairs=CANARY_K,
        h_blocks=CANARY_H,
        slots_per_block=spb,
        model_id=MODEL,
        instrument_sha=git_sha[:16],
        ledger_path=ledger_path,
    )
    gen = A7LlmDensityGenerator(geom, model=MODEL, throttle_policy=ThrottlePolicy(max_attempts=5))

    def batch_builder(seed: int):
        return incumbent_generated(base_batch, seed=seed)

    def generator_factory(stream: str, cidx: int, batches):  # noqa: ARG001
        return gen

    # ---- precondition 4: SINGLE COLLECTOR (O_EXCL lock)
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

    # ---- precondition 5: PROVENANCE CONTINUITY
    identity = {
        "model": MODEL,
        "instrument_git_sha": git_sha,
        "master_seed": MASTER_SEED,
        "geometry_sha256": geo_sha,
        "prompt_template_hash": PROMPT_V3_SKELETON_SHA256,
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
                f"DERIVATION SUPERSESSION across launches: {drift} — "
                f"authorizing ruling: {supersession['ruling_ref']}. Proceeding."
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

    ledger = A7CorpusLedger(ledger_path)
    min_rounds = int(A7_CONSTANTS["min_rounds"])
    max_rounds = int(A7_CONSTANTS["max_rounds"])
    per_stream = CANARY_K * 2 * CANARY_H * spb
    newly = 0
    while True:
        rows = ledger.load()
        done = complete_a7_round_count(rows, cc)

        # ---- complete a PARTIAL round before ANY boundary work
        if has_partial_a7_round(rows, done):
            print(f"resuming partial round {done} …")
            try:
                collect_a7_round(
                    done, cc, batch_builder=batch_builder, generator_factory=generator_factory
                )
                # verification returns the digest of the exact snapshot it
                # verified — the marker records THAT value, never a
                # separately loaded view (round 23, OpenAI)
                digest = verify_a7_round_fidelity(done, geom, cc, batch_builder=batch_builder)
                mark_fidelity_verified(markers_path, done, digest)
            except InstrumentRefusal as exc:
                print(f"INSTRUMENT REFUSAL: {exc}", file=sys.stderr)
                print(_WEDGE_NOTE, file=sys.stderr)
                _outcome(out, "instrument_refusal", str(exc))
                return 4
            newly += 1
            continue

        # ---- every complete round must hold a VALID marker on every launch:
        # a MISSING marker is crash recovery (verify, then mark); a marker
        # that MISMATCHES current content is post-verification tampering and
        # REFUSES outright — never re-verify-and-re-mark (round 23,
        # OpenAI/DeepSeek/Grok: the re-mark path was a verification bypass
        # for rows the fidelity oracle cannot replay)
        verified = load_fidelity_markers(markers_path)
        for rnd in range(done):
            round_rows = {k: v for k, v in rows.items() if v["round"] == rnd}
            if starved := evaluate_collection_refusal(
                round_rows, total_slots=3 * per_stream, per_stream_slots=per_stream
            ):
                print(f"INSTRUMENT REFUSAL (round {rnd}): {starved}", file=sys.stderr)
                print(_WEDGE_NOTE, file=sys.stderr)
                _outcome(out, "instrument_refusal", starved)
                return 4
            if rnd in verified and verified[rnd] != a7_round_digest(rows, rnd, cc):
                msg = (
                    f"round {rnd}: content changed since fidelity verification — "
                    "post-verification tampering; refusing"
                )
                print(f"INSTRUMENT REFUSAL: {msg}", file=sys.stderr)
                print(_WEDGE_NOTE, file=sys.stderr)
                _outcome(out, "instrument_refusal", msg)
                return 4
            if rnd not in verified:
                print(f"verifying round {rnd} (missing fidelity marker — crash recovery) …")
                try:
                    digest = verify_a7_round_fidelity(rnd, geom, cc, batch_builder=batch_builder)
                    mark_fidelity_verified(markers_path, rnd, digest)
                except InstrumentRefusal as exc:
                    print(f"INSTRUMENT REFUSAL: {exc}", file=sys.stderr)
                    print(_WEDGE_NOTE, file=sys.stderr)
                    _outcome(out, "instrument_refusal", str(exc))
                    return 4

        if done >= min_rounds:
            try:
                sealed_rounds, seal_sha = seal_a7_corpus(
                    cc, seal_path, verified=load_fidelity_markers(markers_path)
                )
            except InstrumentRefusal as exc:
                print(f"INSTRUMENT REFUSAL at seal: {exc}", file=sys.stderr)
                print(_WEDGE_NOTE, file=sys.stderr)
                _outcome(out, "instrument_refusal", str(exc))
                return 4
            print(
                f"boundary after round {done - 1}: sealed {sealed_rounds} round(s) "
                f"({seal_sha[:12]}…) — running the frozen A7 derivation …"
            )
            rc = subprocess.run(
                [
                    sys.executable,
                    str(root / "scripts" / "rsi_derive_criteria_a7.py"),
                    "--corpus",
                    str(seal_path),
                    "--out",
                    str(report_path),
                    "--expected-rounds",
                    str(sealed_rounds),
                    "--geometry",
                    str(geometry),
                    "--base-seed",
                    str(MASTER_SEED),
                ],
                cwd=root,
            ).returncode
            if rc == 0:
                print("criteria SEALED — collection complete; BarCertificate issued")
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
            print("round cap reached without a derive verdict", file=sys.stderr)
            _outcome(out, "terminal", "cap reached")
            return 2
        if args.max_rounds_this_run is not None and newly >= args.max_rounds_this_run:
            print(f"paused after {newly} new round(s) — relaunch to continue")
            _outcome(out, "paused", f"{done} complete rounds")
            return 3
        calls_per_round = 3 * per_stream
        print(
            f"collecting round {done} "
            f"({calls_per_round} calls ≈ {calls_per_round / 8.9 / 60:.1f} h at run-3 pace) …"
        )
        try:
            collect_a7_round(
                done, cc, batch_builder=batch_builder, generator_factory=generator_factory
            )
            digest = verify_a7_round_fidelity(done, geom, cc, batch_builder=batch_builder)
            mark_fidelity_verified(markers_path, done, digest)
        except InstrumentRefusal as exc:
            print(f"INSTRUMENT REFUSAL: {exc}", file=sys.stderr)
            print(_WEDGE_NOTE, file=sys.stderr)
            _outcome(out, "instrument_refusal", str(exc))
            return 4
        newly += 1
        print(f"round {done} complete + fidelity-verified")


#: printed on every refusal exit — the sanctioned forward path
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
