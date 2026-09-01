"""Generate the A7 freeze-record addendum from the MERGED driver tables +
the gmk artifact JSONs — single-source, never hand-transcribed.

**Tracked 2026-08-23 (B-1).** This script produced the A7 freeze record — a
signed pre-registration artifact — while living untracked in a local handoff
directory, hardcoded to one developer worktree, and absent from the machine that
runs the experiment. The record it wrote asserts it was "machine-generated …
never hand-transcribed", which no reader could verify because the generator was
not in the tree. Three things changed on tracking:

1. ``ROOT`` is discovered from this file's location, so the record is
   reproducible in any checkout and on gmk.
2. The launch command is rendered by
   :func:`sibyl.monitoring.exit_contract.render_launch_block` instead of being a
   list of string literals. The literals had no ``SuccessExitStatus``, so the
   recorded command would have rendered an exit-2 *terminal verdict* as a crash
   — the third occurrence of that defect in this programme. It was patched by
   hand at the 2026-08-23 checkpoint; see LAUNCH DEVIATION №1.
3. The output is linted before it is written, and the script REFUSES on a
   finding. The producer and its gate now cannot disagree.

Usage::

    python scripts/rsi_gen_freeze_record.py <artifact-dir>
"""

import hashlib
import importlib.util
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from sibyl.monitoring.exit_contract import lint_launch_text, render_launch_block

#: Repo root, derived from this file (``scripts/`` is always one level down).
#: Previously a hardcoded path to one developer's worktree, which made the
#: artifact unreproducible anywhere else — including on gmk, where it runs.
ROOT = Path(__file__).resolve().parents[1]
ART = Path(sys.argv[1])  # dir holding fetched sweep_artifact.json + prelaunch_bundle.json


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


spec = importlib.util.spec_from_file_location("drv", ROOT / "scripts" / "rsi_a7_collect.py")
drv = importlib.util.module_from_spec(spec)
saved = list(sys.path)
spec.loader.exec_module(drv)
sys.path[:] = saved

# re-verify every table hash against the tree before recording
for rel, want in {**drv.FROZEN_HASHES, **drv.INSTRUMENT_HASHES}.items():
    got = sha(ROOT / rel)
    assert got == want, f"table drift: {rel}"

sweep = json.loads((ART / "sweep_artifact.json").read_text())
bundle = json.loads((ART / "prelaunch_bundle.json").read_text())

lines = [
    "",
    "---",
    "",
    "## FREEZE RECORD (P-A7-7c, generated "
    + datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    + ")",
    "",
    "Machine-generated from the merged driver tables (PRs #1957 + #1967, "
    "main `dc3448de`) and the gmk pre-launch artifact run — never hand-"
    "transcribed. The launch driver re-verifies every hash below at every "
    "launch (freeze tripwire) and CI re-verifies them on every build "
    "(`TestDriverFreezeTables`). The CI ratchet deliberately reddens any "
    "edit to a frozen file until this record is re-issued; relax at "
    "amendment closeout after seal.",
    "",
    "Pre-freeze re-adjudication №1 (#1967, operator-authorized 08-23 "
    "13:39 EDT) is APPLIED in these tables. Golden equality verified "
    "before this record was generated: the 12-worker parallel re-run's "
    "raw measurements (all per-leg stats, witness shares, S max/UB/slack, "
    "quantiles) are IDENTICAL to the 23 h serial artifact's "
    "(sha `9956f4b4aabbb690…`) — only rule-derived fields moved "
    "(verdict `ridge_regime`→`satisfiable`; over-binding `['1.0']`→`[]` "
    "via the τ=1.0 exemption, share 0.9801 still published; the "
    "`abs_+0.00` anchor demoted from the decision family to a published "
    "diagnostic). The prelaunch bundle's five gate artifacts are "
    "byte-identical across the two runs (only the emitting script's "
    "provenance hash changed with `--workers`).",
    "",
    f"- driver `scripts/rsi_a7_collect.py`: `{sha(ROOT / 'scripts' / 'rsi_a7_collect.py')}`",
    f"- model: `{drv.MODEL}` · master seed: `{drv.MASTER_SEED}`"
    f" · K={drv.CANARY_K} H={drv.CANARY_H}",
    f"- geometry (run-3, carried): `{drv.FROZEN_GEOMETRY_SHA256}`",
    "- prompt template: `PROMPT_V3_SKELETON_SHA256 = "
    "075b9028e3f1af4fd53e63a6b15f64eef74206d71870dd81c3f2c124b8224e21`",
    "- supersession ruling ref: BLANK (fresh lineage — derivation-surface "
    "drift across launches REFUSES until a ruling is recorded here)",
    "- out-dir: `data/research/rsi_run4_a7/` (gitignored)",
    "",
    "### Frozen derivation surface",
    "",
]
for rel, h in sorted(drv.FROZEN_HASHES.items()):
    lines.append(f"- `{rel}`: `{h}`")
lines += ["", "### Frozen collection instrument", ""]
for rel, h in sorted(drv.INSTRUMENT_HASHES.items()):
    lines.append(f"- `{rel}`: `{h}`")
lines += [
    "",
    "### Pre-launch artifacts (§5.4, run on gmk against the pinned geometry)",
    "",
    f"- `sweep_artifact.json`: `{sha(ART / 'sweep_artifact.json')}`",
    f"  - verdict: **{sweep['verdict']}** · blocked: {sweep['launch_blocked_by']}"
    f" · eligible {sweep['n_eligible']}/{sweep['n_evaluations']}",
    f"  - S max {sweep['s_max_observed']:.4f} · UB {sweep['s_upper_bound']:.4f}"
    f" (slack {sweep['slack_bits']:.4f}) · degenerate legs {sweep['degenerate_legs']}"
    f" · over-binding {sweep['over_binding_legs']}",
    f"- `prelaunch_bundle.json`: `{sha(ART / 'prelaunch_bundle.json')}`",
    f"  - bundle ok: **{bundle['ok']}** · envelope ok {bundle['envelope']['ok']}"
    f" · MC rate {bundle['decision_null_mc']['rate']:.5f}"
    f" (implied {bundle['decision_null_mc']['implied_promotions_in_band']:.2f}"
    f" promotions in band, ceiling {bundle['decision_null_mc']['a5_ceiling_k']};"
    f" within_ceiling {bundle['decision_null_mc']['within_ceiling']},"
    f" non_inert {bundle['decision_null_mc']['non_inert']})",
    f"  - extension independence ok {bundle['extension_independence']['ok']}"
    f" (corr {bundle['extension_independence']['correlation']:.4f})"
    f" · eta {bundle['eta_freeze']['eta']}",
    "",
    "### Launch (OPERATOR CHECKPOINT — zero calibration calls before sign-off)",
    "",
    # Rendered, not literal. The previous hand-written block omitted
    # SuccessExitStatus, so an exit-2 TERMINAL verdict would have been recorded
    # as a launch that systemd calls a crash. legacy_detected_code=2 is the A7
    # exemption: this lineage pins driver_sha256 and refuses on drift, so its
    # detectors could not move to DETECTED_EXIT_CODE while the experiment ran.
    #
    # A7 SEALED 2026-08-26 (TERMINAL, terminal_non_powerable, seal=0b342b41…),
    # so the original "until it seals" condition is now met — and this stays 2
    # ANYWAY, permanently. This function regenerates the freeze record of a
    # launch that actually happened, and that launch really did carry
    # SuccessExitStatus=2. Rewriting it to 42 would make the record misdescribe
    # what ran and would break golden-equality against the sealed artifact. Do
    # not "finish the remap" here: a historical record is not a live detector.
    render_launch_block(
        unit="sibyl-a7-collect",
        command=["/home/sibyl/sibyl/.venv/bin/python", "scripts/rsi_a7_collect.py"],
        extra_args=[
            "--working-directory=/home/sibyl/sibyl",
            "--property=EnvironmentFile=/etc/sibyl/env",
            "--setenv=SIBYL_CLAUDE_CLI_BIN=/home/sibyl/.local/bin/claude",
            "--setenv=PATH=/home/sibyl/.local/bin:/usr/local/bin:/usr/bin:/bin",
        ],
        legacy_detected_code=2,
    ),
]

addendum = "\n".join(lines)

# Round-trip gate: the producer must satisfy its own lint BEFORE the record is
# written and signed. Bite #3 was a launch command inside a signed artifact that
# was then executed as signed — a CI-on-commit check would have been too late,
# so the check belongs here, at the signing point (panel F2, Kimi amendment 3).
findings = lint_launch_text(addendum, source="<generated freeze record>")
if findings:
    for f in findings:
        print(f"REFUSING TO WRITE — line {f.line}: {f.message}", file=sys.stderr)
    raise SystemExit(1)

out = ROOT / "docs" / "preregistration" / "DRAFT-2026-08-21-instrument-lane-amendment-a7.md"
out.write_text(out.read_text() + addendum)
print(f"appended {len(lines)} lines; gates: sweep={sweep['verdict']} bundle_ok={bundle['ok']}")
