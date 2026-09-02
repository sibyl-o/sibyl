"""CLI: ``sibyl equities revalidate`` — Stream 7c.

ADR-002 §5.1 mandates a quarterly equities-v7 revalidation gate that
either confirms the model still earns its keep (PASS), warns about
emerging drift (WARN), or auto-halts the production trader (HALT). This
CLI implements that gate.

Two execution modes:

* **default (retrain)** — wraps ``scripts/retrain_equities_taskflow.sh``
  for a fresh fit, then reads the resulting model's ``metadata.json``.
  Slower but produces a defensible verdict against current data.
* **``--use-existing``** — reads ``models/<model>/metadata.json``
  directly. Used to seed the first verdict on gmk and for ad-hoc
  re-grades against an already-trained model.

Verdict bands (from ADR-002 §5.1):

    new_ic  >= 0.111   PASS  (exit 0; persist row)
    new_ic in [0.08, 0.111)  WARN  (exit 1; persist row + alert webhook)
    new_ic  <  0.08    HALT band (persist row; while HALT_AUTHORITY is False
                       — suspended 2026-09-02, panel F20 — this pages as WARN,
                       exit 1, NO sentinel; with authority restored: exit 2 +
                       write_halt sentinel)

Operator runbook: a HALT writes ``/tmp/sibyl-dx/halt.json`` (via
``DXBridge.write_halt``) which the Festina executor honors. After
triaging, the operator must clear the halt file
(``rm /tmp/sibyl-dx/halt.json`` or
``deploy/scripts/clear_shutdown_halt.sh``) — the CLI does not
auto-clear.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.table import Table

console = Console()
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Verdict thresholds (ADR-002 §5.1). Module-scope so tests + dashboards can
# import them and keep the bands in lock-step with the gate logic.
# ---------------------------------------------------------------------------
PASS_THRESHOLD: float = 0.111
HALT_THRESHOLD: float = 0.08

# ---------------------------------------------------------------------------
# HALT AUTHORITY — SUSPENDED 2026-09-02 (operator decision, 7/7 panel F20;
# raw legs .claude/handoff/2026-09-02/vs10s8_vs15_panel_consult_F20.md).
#
# The 0.111/0.08 bands derive from the RETIRED per-ticker-phase basis (v7's
# old 0.139; the alert sibling's own comment records the construction: "2σ
# below v7's 0.139"). ADR-028 rebaselined v7 to 0.0474, and the VS-10 trial
# measured a single corrected-basis retrain draw at sd ≈ 0.03 — so a HEALTHY
# retrain lands below 0.08 with p ≈ 0.85, and the 2026-10-01 quarterly fire
# would have been a SCHEDULED false halt of the Festina executor. While False,
# the < HALT_THRESHOLD band still classifies, persists and pages (as WARN,
# exit 1) but writes NO halt sentinel. Authority returns ONLY behind a
# pre-registered noise-aware floor (K-seed mean vs a floor derived from
# measured seed dispersion; graded drift needs a two-consecutive-draws rule —
# the quarterly window refresh may dominate seed scatter, so √K shrinkage
# cannot be assumed). Dated deliverable: TODOS VS-20, due before the
# 2027-01-02 quarterly fire. Flipping this to True without that floor filed
# is the exact theater class that produced the false gate.
# ---------------------------------------------------------------------------
HALT_AUTHORITY: bool = False

# Exit codes — chosen so a systemd timer wrapper can branch on them
# without re-parsing JSON output.
EXIT_PASS: int = 0
EXIT_WARN: int = 1
EXIT_HALT: int = 2


def classify_verdict(new_ic: float) -> tuple[str, int]:
    """Map an IC score to (verdict, exit_code).

    Pure function — no I/O, no DB, no IPC. Tests parametrize this
    directly to verify all three bands without setting up the rest of
    the CLI stack.
    """
    if new_ic >= PASS_THRESHOLD:
        return "PASS", EXIT_PASS
    if new_ic >= HALT_THRESHOLD:
        return "WARN", EXIT_WARN
    return "HALT", EXIT_HALT


def _config_hash_from_metadata(metadata: dict[str, Any]) -> str:
    """Hash the config-relevant subset of metadata for traceability.

    Captures the knobs that affect IC — model_type, target horizon,
    sample frequency, hyperparams, n_features. Hashing lets the
    dashboard show ``cfg=abc12345`` and operators eyeball whether two
    verdicts came from the same training recipe.
    """
    keyset = (
        "model_type",
        "target_horizon_days",
        "sample_frequency_days",
        "n_features",
        "xgb_params",
        "n_estimators",
        "regime_weight_alpha",
    )
    payload = {k: metadata.get(k) for k in keyset if k in metadata}
    blob = json.dumps(payload, sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:12]


def _load_metadata(model_dir: Path) -> dict[str, Any]:
    """Load and return ``metadata.json`` from ``model_dir``.

    Raises typer.Exit(2) (HALT-equivalent) on missing/malformed metadata
    — a missing file is itself a "we can't tell whether IC is OK" signal
    and should not silently exit 0.
    """
    metadata_path = model_dir / "metadata.json"
    if not metadata_path.exists():
        console.print(f"[red]metadata.json not found at {metadata_path}[/]")
        raise typer.Exit(EXIT_HALT)
    try:
        loaded: dict[str, Any] = json.loads(metadata_path.read_text())
        return loaded
    except json.JSONDecodeError as exc:
        console.print(f"[red]metadata.json is malformed: {exc}[/]")
        raise typer.Exit(EXIT_HALT) from exc


def _extract_ic(metadata: dict[str, Any]) -> tuple[float, float | None, float | None]:
    """Pull (new_ic, new_ic_ir, new_hit_rate) from a metadata dict.

    Equities v7+ metadata nests metrics under a ``metrics`` key (per
    Stream 7a's ground-truth check of models/equities_v7/metadata.json).
    Earlier formats stored them flat at the top level — this helper
    handles both shapes so the CLI works against any equities model.
    """
    metrics = metadata.get("metrics") or metadata
    # rank_ic is the canonical equities ranking metric (LightGBM
    # LambdaRank). Fallback "ic" supports the legacy XGBoost flat shape.
    ic_value = metrics.get("rank_ic", metrics.get("ic"))
    if ic_value is None:
        raise ValueError("metadata.metrics has neither 'rank_ic' nor 'ic'")
    new_ic = float(ic_value)
    ir_value = metrics.get("rank_ic_ir", metrics.get("ic_ir"))
    new_ic_ir = float(ir_value) if ir_value is not None else None
    hit = metrics.get("hit_rate")
    new_hit_rate = float(hit) if hit is not None else None
    return new_ic, new_ic_ir, new_hit_rate


def _retrain(tag: str, project_root: Path) -> Path:
    """Run scripts/retrain_equities_taskflow.sh and return the trained
    model directory.

    The taskflow script names the new model ``equities_v9_<tag>`` (per
    its ``NEW_MODEL_DIR`` env var). We pass ``RETRAIN_TAG=<tag>`` so
    the operator can collide-test e.g. ``20260510_v7revalidation``.
    """
    script = project_root / "scripts" / "retrain_equities_taskflow.sh"
    if not script.exists():
        raise typer.Exit(EXIT_HALT)
    env = os.environ.copy()
    env["RETRAIN_TAG"] = tag
    console.print(f"[bold]Running retrain pipeline (tag={tag})[/]")
    proc = subprocess.run(  # noqa: S603 — controlled script path
        ["bash", str(script)],
        env=env,
        cwd=str(project_root),
    )
    if proc.returncode != 0:
        console.print(
            f"[red]Retrain pipeline exited {proc.returncode}; skipping verdict (treat as HALT).[/]"
        )
        raise typer.Exit(EXIT_HALT)
    new_model_dir = project_root / "models" / f"equities_v9_{tag}"
    if not new_model_dir.exists():
        console.print(f"[red]Retrain finished but {new_model_dir} not found[/]")
        raise typer.Exit(EXIT_HALT)
    return new_model_dir


def _persist_verdict(
    model_id: str,
    verdict: str,
    *,
    new_ic: float,
    new_ic_ir: float | None,
    new_hit_rate: float | None,
    config_hash: str,
    notes: str,
) -> None:
    """Write the verdict to ``model_revalidations``.

    Failure to persist is logged but does not change the exit code —
    the IPC halt sentinel is the load-bearing side-effect for HALT,
    not the DB row. (The dashboard widget will show "no rows" in that
    case, which is itself an obvious signal something went wrong.)
    """
    try:
        from sibyl.models.revalidations import ModelRevalidationsRepository

        repo = ModelRevalidationsRepository()
        repo.insert_verdict(
            model_id,
            verdict,
            new_ic=new_ic,
            new_ic_ir=new_ic_ir,
            new_hit_rate=new_hit_rate,
            config_hash=config_hash,
            notes=notes,
        )
    except Exception as exc:  # noqa: BLE001 — DB failure must not crash the gate
        logger.warning("revalidation row insert failed: %s", exc)
        console.print(f"[yellow]warn: could not persist verdict to PG: {exc}[/]")


def _render_summary(
    *,
    model_id: str,
    verdict: str,
    new_ic: float,
    new_ic_ir: float | None,
    new_hit_rate: float | None,
    config_hash: str,
    exit_code: int,
) -> None:
    """Print a one-line, scriptable summary plus a rich table.

    The single line at the top is what wrapping shell scripts grep on
    (``new_ic=… ir=… hit=… verdict=…``); the table is for human
    operators eyeballing the output.
    """
    color = {"PASS": "green", "WARN": "yellow", "HALT": "red"}[verdict]
    ir_str = f"{new_ic_ir:.4f}" if new_ic_ir is not None else "NA"
    hit_str = f"{new_hit_rate:.4f}" if new_hit_rate is not None else "NA"
    # Plain machine-grep line (no ANSI), then the rich table.
    print(f"new_ic={new_ic:.6f} ir={ir_str} hit={hit_str} verdict={verdict} exit_code={exit_code}")

    t = Table(title=f"Revalidation — {model_id}", show_header=True)
    t.add_column("metric")
    t.add_column("value", justify="right")
    t.add_column("threshold", justify="right")
    t.add_row(
        "new_ic",
        f"{new_ic:.6f}",
        f"PASS≥{PASS_THRESHOLD} HALT<{HALT_THRESHOLD}",
    )
    t.add_row("new_ic_ir", ir_str, "")
    t.add_row("new_hit_rate", hit_str, "")
    t.add_row("verdict", f"[{color}]{verdict}[/]", "")
    t.add_row("config_hash", config_hash, "")
    t.add_row("exit_code", str(exit_code), "")
    console.print(t)


def revalidate_impl(
    *,
    tag: str,
    use_existing: bool,
    model_dir: str,
    project_root: Path | None = None,
) -> int:
    """Implementation. Returns the exit code (0/1/2).

    Split from the Typer wrapper so tests can drive it without
    spinning up the CLI.
    """
    project_root = project_root or Path(__file__).resolve().parents[3]

    # Resolve the model dir to grade.
    if use_existing:
        target_dir = Path(model_dir)
        if not target_dir.is_absolute():
            target_dir = project_root / target_dir
    else:
        target_dir = _retrain(tag, project_root)

    metadata = _load_metadata(target_dir)
    try:
        new_ic, new_ic_ir, new_hit_rate = _extract_ic(metadata)
    except ValueError as exc:
        console.print(f"[red]Cannot extract IC: {exc}[/]")
        return EXIT_HALT

    verdict, exit_code = classify_verdict(new_ic)
    demoted = verdict == "HALT" and not HALT_AUTHORITY
    if demoted:
        # F20 suspension: the band is recorded honestly (the row says HALT)
        # but the sentinel does not write and the exit is the WARN path. The
        # row must SAY so (panel F21, five legs): a future reader of
        # model_revalidations cannot be left to infer a sentinel that was
        # never written.
        exit_code = EXIT_WARN
    config_hash = _config_hash_from_metadata(metadata)
    model_id = target_dir.name
    ran_at = datetime.now(UTC).isoformat()
    notes = f"tag={tag} use_existing={use_existing} ran_at={ran_at}"
    if demoted:
        # The row must SAY the suspension happened (panel F21, five legs).
        notes += " halt_authority=suspended(F20-2026-09-02); no_sentinel; exit=warn"

    # Side-effects per band — all of these are best-effort except the
    # HALT sentinel, which is the load-bearing trigger for the Festina
    # executor.
    _persist_verdict(
        model_id,
        verdict,
        new_ic=new_ic,
        new_ic_ir=new_ic_ir,
        new_hit_rate=new_hit_rate,
        config_hash=config_hash,
        notes=notes,
    )

    if verdict == "HALT" and demoted:
        try:
            from sibyl.monitoring.webhooks import WebhookNotifier

            WebhookNotifier().notify_sync(
                event_type="revalidation.halt_demoted",
                message=(
                    f"{model_id} new_ic={new_ic:.4f} is in the HALT band "
                    f"(<{HALT_THRESHOLD}) but halt authority is SUSPENDED per "
                    "panel F20 2026-09-02 (retired-basis threshold; healthy "
                    "corrected-basis draws land here p≈0.85). NO sentinel "
                    "written. Operator: see TODOS VS-20 for the calibrated "
                    "replacement gate."
                ),
            )
            console.print(
                "[yellow]HALT band reached but authority SUSPENDED (F20) — "
                "paged as WARN, no sentinel written. See TODOS VS-20.[/]"
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("halt-demoted webhook failed: %s", exc)
            console.print(
                "[red]CRITICAL: the halt-demoted page FAILED — during the F20 "
                "suspension the page IS the halt; fix webhooks before the next "
                f"quarterly fire ({exc}).[/]"
            )
    elif verdict == "HALT":
        try:
            from sibyl.ipc.bridge import DXBridge

            bridge = DXBridge()
            bridge.write_halt(
                f"equities_v7 revalidation IC<{HALT_THRESHOLD} "
                f"(new_ic={new_ic:.6f}, model={model_id})"
            )
            console.print(
                "[red]HALT sentinel written to /tmp/sibyl-dx/halt.json — "
                "Festina executor will refuse to trade until cleared. "
                "Operator runbook: triage, then `rm /tmp/sibyl-dx/halt.json` "
                "(or `sibyl ipc clear-halt`).[/]"
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("write_halt failed: %s", exc)
            console.print(f"[red]CRITICAL: write_halt failed — {exc}[/]")
    elif verdict == "WARN":
        try:
            from sibyl.monitoring.webhooks import WebhookNotifier

            WebhookNotifier().notify_sync(
                event_type="revalidation.warn",
                message=(
                    f"{model_id} new_ic={new_ic:.4f} below PASS≥{PASS_THRESHOLD} "
                    f"but above HALT<{HALT_THRESHOLD}"
                ),
                details={
                    "model_id": model_id,
                    "new_ic": new_ic,
                    "halt_threshold": HALT_THRESHOLD,
                    "pass_threshold": PASS_THRESHOLD,
                },
            )
        except Exception as exc:  # noqa: BLE001 — webhook is best-effort
            logger.debug("webhook notify failed: %s", exc)

    _render_summary(
        model_id=model_id,
        verdict=verdict,
        new_ic=new_ic,
        new_ic_ir=new_ic_ir,
        new_hit_rate=new_hit_rate,
        config_hash=config_hash,
        exit_code=exit_code,
    )
    return exit_code


# ---------------------------------------------------------------------------
# Typer wiring — ``sibyl equities revalidate`` lives under the equities
# sub-app declared in cli/__init__.py.
# ---------------------------------------------------------------------------
equities_app = typer.Typer(
    help=(
        "Equities-specific operations. Currently exposes the ADR-002 "
        "revalidation gate; future sub-commands (rank/report) may migrate "
        "here from the top-level."
    )
)


@equities_app.command("revalidate")
def revalidate_cmd(
    tag: str = typer.Option(
        ...,
        "--tag",
        help="Identifier for this revalidation (used as RETRAIN_TAG and in notes).",
    ),
    use_existing: bool = typer.Option(
        False,
        "--use-existing",
        help=(
            "Skip retraining; read metadata.json from --model-dir. "
            "Used to seed the first verdict on gmk and for ad-hoc re-grades."
        ),
    ),
    model_dir: str = typer.Option(
        "models/equities_v7",
        "--model-dir",
        help="Model directory (used in --use-existing mode).",
    ),
) -> None:
    """Run the equities-v7 revalidation gate (ADR-002 §5.1).

    Verdict bands:

    \b
        new_ic >= 0.111   PASS  exit 0
        0.08-0.111        WARN  exit 1 + webhook
        new_ic <  0.08    HALT  exit 2 + /tmp/sibyl-dx/halt.json sentinel

    A HALT pauses the Festina executor. After triaging the operator MUST
    clear the halt file (rm /tmp/sibyl-dx/halt.json or
    sibyl ipc clear-halt) before trading resumes.
    """
    exit_code = revalidate_impl(
        tag=tag,
        use_existing=use_existing,
        model_dir=model_dir,
    )
    sys.exit(exit_code)
