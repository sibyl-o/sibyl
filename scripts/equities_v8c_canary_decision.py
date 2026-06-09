"""Final canary-decision runner for the Equities v8c shadow soak.

Runs ONCE on 2026-05-21 via
``deploy/systemd/sibyl-equities-v8c-canary.timer``.

Purpose
-------
After ``scripts/equities_v8c_soak_monitor.py`` has spent four weeks
writing daily rolling metrics to ``data/validation/equities_v8c_soak.parquet``,
this script makes the single go/no-go call.

Decision rule
-------------
The soak monitor writes walk-forward Rank IC rows for v7 (baseline) and
v8c (shadow) — see ``equities_v8c_soak_monitor.py``. We take the mean v8c
``rank_ic`` and mean v7 ``rank_ic`` over the scored as_of dates and gate
on the **IC ratio** ``ic_v8c / ic_v7`` — the same ratio the equities
tournament uses for IC-ratio promotion.

  * v8c **promotes** iff ``ic_ratio >= 1.05`` (v8c beats v7 by ≥5%).
  * Otherwise v8c is **rejected** (held in shadow / demoted).
  * If soak data is missing or RECOMMENDED_DEMOTE was already filed by
    the monitor, the decision is **insufficient_data** or
    **early_demoted** respectively.

(With current models v8c IC≈0.112 < v7 IC≈0.139 ⇒ ratio≈0.81 ⇒ reject —
the first decision-grade verdict the soak has produced; the old pipeline
read phantom directional fills that were always 0.)

Actions
-------
1. Writes a rationale doc to
   ``docs/decisions/equities_v8c_canary_<date>.md``.
2. On ``promote``: invokes
   ``sibyl autopilot canary --domain equities`` to let the round-2
   machinery execute the registry promotion.  This keeps this script
   side-effect-free wrt the registry — all mutations go through the
   canonical autopilot path.
3. On ``reject``: invokes
   ``sibyl model deprecate <shadow_id>`` (best effort).
4. Always appends a line to
   ``data/validation/equities_v8c_decisions.jsonl`` so the operator
   has a single append-only audit trail for the whole soak.

Date guard
----------
The script **refuses to run** before 2026-05-21 UTC unless
``--force`` is passed (tests use ``--force`` exclusively).
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import typer

if TYPE_CHECKING:
    import pandas as pd  # pragma: no cover — typing only

logger = logging.getLogger("equities_v8c_canary_decision")

app = typer.Typer(help="Final canary decision for v8c shadow → production.")


# --------------------------------------------------------------------- paths

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SOAK_PARQUET = REPO_ROOT / "data" / "validation" / "equities_v8c_soak.parquet"
DEFAULT_DECISIONS_JSONL = REPO_ROOT / "data" / "validation" / "equities_v8c_decisions.jsonl"
DEFAULT_DECISION_DOC_DIR = REPO_ROOT / "docs" / "decisions"

SOAK_END_DATE = date(2026, 5, 21)
V7_VARIANT = "equities_baseline"
V8C_VARIANT = "equities_v8c_shadow"

# v8c promotes iff its mean Rank IC is at least this ratio of v7's.
PROMOTE_IC_RATIO = 1.05
# A model with walk-forward IC below this floor has no usable skill and is
# never promotable, regardless of the ratio. Guards the degenerate case where
# the v7 baseline IC is itself non-positive (the ratio is then meaningless).
MIN_PROMOTE_IC = 0.02


# ----------------------------------------------------------- metric helpers


def _mean_ic(df: pd.DataFrame, *, variant: str) -> float | None:
    """Mean walk-forward Rank IC across adjusted-metric rows for ``variant``.

    Adjusted-only (E1-OP-5b): the soak parquet holds two IC scales —
    legacy raw-return Spearman rows (pre-#567, v7 ≈ 0.02, no ``metric``
    value) and adjusted rank_ic rows (v7 ≈ 0.139). Averaging across both
    depresses ic_v7 and distorts the promote ratio, so legacy rows are
    excluded. No adjusted rows yet → None → the decision degrades to
    ``insufficient_data`` (fail-safe; promote is the dangerous direction).
    The thresholds (MIN_PROMOTE_IC, PROMOTE_IC_RATIO) are NOT re-baselined
    here — re-pin MIN_PROMOTE_IC (~0.05 adjusted) once ≥8 adjusted rounds
    exist (1.1 follow-up).
    """
    sub = df[df["variant"] == variant]
    if sub.empty or "rank_ic" not in sub.columns or "metric" not in sub.columns:
        return None
    sub = sub[sub["metric"] == "adjusted"]
    if sub.empty:
        return None
    return float(sub["rank_ic"].mean())


def evaluate_soak(
    df: pd.DataFrame,
) -> dict[str, Any]:
    """Compute the promote/reject decision from a soak DataFrame.

    Gates on the IC ratio ``mean(ic_v8c) / mean(ic_v7)``. Returns a dict:
      * ``decision``: "promote" | "reject" | "insufficient_data"
      * ``reason``: human-readable rationale
      * ``ic_v7`` / ``ic_v8c`` / ``ic_ratio``: the scalar metrics
    """
    v7 = _mean_ic(df, variant=V7_VARIANT)
    v8c = _mean_ic(df, variant=V8C_VARIANT)
    if v7 is None or v8c is None:
        missing = [name for name, v in ((V7_VARIANT, v7), (V8C_VARIANT, v8c)) if v is None]
        return {
            "decision": "insufficient_data",
            "reason": f"Missing soak IC rows for: {', '.join(missing)}",
            "ic_v7": v7,
            "ic_v8c": v8c,
            "ic_ratio": None,
        }

    # The ratio is reported for context but is NOT trusted as the gate: when
    # both ICs are negative, v8c/v7 is spuriously positive (a worse, more-
    # negative v8c gives ratio > 1), which would mis-promote a model with no
    # skill. Three sequential absolute-skill gates instead, conservative by
    # design (promote is the dangerous direction; ADR-005 still requires
    # operator sign-off downstream).
    ratio = (v8c / v7) if v7 not in (0.0, -0.0) else None
    ratio_str = f"{ratio:.3f}" if ratio is not None else "n/a"
    margin_pct = f"≥{(PROMOTE_IC_RATIO - 1) * 100:.0f}%"

    # Three sequential absolute-skill gates, evaluated cheapest-first; the
    # first that matches decides. Conservative by design — promote is the
    # dangerous direction, and ADR-005 still requires operator sign-off.
    if v7 <= 0.0:
        # Gate 1 — trustworthy baseline. v7 is the proven production model
        # (historical IC≈0.139). A non-positive walk-forward IC over the soak
        # window means the WINDOW is anomalous (replay/feature-availability
        # gap, unusual regime), not that v7 is bad — and a ratio against a
        # non-positive denominator is meaningless. Never promote off it.
        decision, verb, tail = (
            "reject",
            "REJECT",
            f"v7 baseline IC {v7:.4f} is non-positive — soak window not trustworthy "
            "for a promote decision (likely a replay/data-availability gap)",
        )
    elif v8c < MIN_PROMOTE_IC:
        # Gate 2 — v8c must show real positive skill, not merely beat a weak v7.
        decision, verb, tail = (
            "reject",
            "REJECT",
            f"v8c IC below the {MIN_PROMOTE_IC} skill floor (no usable edge)",
        )
    elif v8c >= v7 * PROMOTE_IC_RATIO:
        # Gate 3 — v8c clears the floor AND beats v7 by the required margin.
        decision, verb, tail = (
            "promote",
            "PROMOTE",
            f"clears IC floor {MIN_PROMOTE_IC} and beats v7 by {margin_pct}",
        )
    else:
        decision, verb, tail = (
            "reject",
            "REJECT",
            f"does not beat v7 by the required {margin_pct} margin",
        )

    return {
        "decision": decision,
        "reason": f"{verb}: v8c Rank IC {v8c:.4f} vs v7 {v7:.4f} (ratio {ratio_str}) — {tail}",
        "ic_v7": v7,
        "ic_v8c": v8c,
        "ic_ratio": ratio,
    }


# ---------------------------------------------------------- early-demote check


def _early_demoted(decisions_path: Path) -> tuple[bool, str]:
    """True if the daily monitor already filed RECOMMENDED_DEMOTE."""
    if not decisions_path.exists():
        return False, ""
    try:
        with decisions_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("decision") == "RECOMMENDED_DEMOTE":
                    return True, rec.get("reason", "early demote already filed")
    except OSError:
        pass
    return False, ""


# ------------------------------------------------------- decision persistence


def _render_markdown(
    *,
    today: date,
    result: dict[str, Any],
) -> str:
    lines = [
        f"# Equities v8c Canary Decision — {today.isoformat()}",
        "",
        f"**Decision:** `{result['decision']}`",
        "",
        f"**Rationale:** {result['reason']}",
        "",
        "## Soak metric (mean walk-forward Rank IC over scored as_of dates)",
        "",
        "| Metric | v7 (prod) | v8c (shadow) | ratio |",
        "| --- | ---: | ---: | ---: |",
    ]
    ic_v7 = result.get("ic_v7")
    ic_v8c = result.get("ic_v8c")
    ratio = result.get("ic_ratio")
    lines.append(
        f"| rank_ic | "
        f"{'n/a' if ic_v7 is None else f'{ic_v7:.4f}'} | "
        f"{'n/a' if ic_v8c is None else f'{ic_v8c:.4f}'} | "
        f"{'n/a' if ratio is None else f'{ratio:.3f}'} |"
    )
    lines += [
        "",
        "## Gate rule",
        "",
        f"- Promote iff mean(ic_v8c) / mean(ic_v7) >= {PROMOTE_IC_RATIO:.2f} "
        "(walk-forward Rank IC, the metric EquityTournament uses).",
        "",
        "## Execution",
        "",
        "- On `promote`: invokes `sibyl autopilot canary --domain equities`"
        " to run the shared promotion machinery.",
        "- On `reject`: invokes `sibyl model deprecate <shadow_id>` (best effort).",
        "",
        "Generated by `scripts/equities_v8c_canary_decision.py`.",
    ]
    return "\n".join(lines) + "\n"


def _write_decision_doc(
    dest_dir: Path,
    *,
    today: date,
    content: str,
) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    path = dest_dir / f"equities_v8c_canary_{today.isoformat()}.md"
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)
    return path


def _append_decision_jsonl(
    decisions_path: Path,
    *,
    today: date,
    result: dict[str, Any],
) -> None:
    decisions_path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "as_of": today.isoformat(),
        "ts": datetime.now(UTC).isoformat(),
        "variant": V8C_VARIANT,
        "decision": result["decision"].upper(),
        "reason": result["reason"],
        "ic_v7": result.get("ic_v7"),
        "ic_v8c": result.get("ic_v8c"),
        "ic_ratio": result.get("ic_ratio"),
        "source": "equities_v8c_canary_decision",
    }
    line = json.dumps(record, sort_keys=True) + "\n"
    with decisions_path.open("a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())


# ------------------------------------------------------------- subprocess ops


def _run_autopilot_canary(
    *,
    runner: Any | None = None,
    dry_run: bool = False,
) -> subprocess.CompletedProcess | None:
    """Trigger the shared canary machinery.  Runner is injectable for tests."""
    runner = runner or subprocess.run
    cmd = ["uv", "run", "sibyl", "autopilot", "canary", "--domain", "equities"]
    if dry_run:
        cmd.append("--dry-run")
    try:
        return runner(cmd, capture_output=True, text=True, check=False, timeout=900)
    except (subprocess.TimeoutExpired, OSError) as exc:
        logger.warning("autopilot canary invocation failed: %s", exc)
        return None


def _run_deprecate_shadow(
    shadow_id: str,
    *,
    runner: Any | None = None,
) -> subprocess.CompletedProcess | None:
    runner = runner or subprocess.run
    cmd = ["uv", "run", "sibyl", "model", "deprecate", shadow_id]
    try:
        return runner(cmd, capture_output=True, text=True, check=False, timeout=120)
    except (subprocess.TimeoutExpired, OSError) as exc:
        logger.warning("model deprecate invocation failed: %s", exc)
        return None


# --------------------------------------------------------------- main routine


def run(
    *,
    today: date | None = None,
    parquet_path: Path = DEFAULT_SOAK_PARQUET,
    decisions_path: Path = DEFAULT_DECISIONS_JSONL,
    doc_dir: Path = DEFAULT_DECISION_DOC_DIR,
    force: bool = False,
    dry_run: bool = False,
    subprocess_runner: Any | None = None,
) -> dict[str, Any]:
    """One-shot canary decision.

    Returns a dict with ``decision``, ``reason``, and the path of the
    rationale doc.  Raises ``RuntimeError`` if called before the soak
    end date and ``--force`` isn't set.
    """
    import pandas as pd

    today = today or datetime.now(UTC).date()
    if today < SOAK_END_DATE and not force:
        raise RuntimeError(
            f"Canary decision refused: today={today.isoformat()} is before "
            f"soak end {SOAK_END_DATE.isoformat()}.  Pass --force to override."
        )

    # If the daily monitor tripped the early-stop gate, honour it.
    early, early_reason = _early_demoted(decisions_path)
    if early:
        result: dict[str, Any] = {
            "decision": "reject",
            "reason": f"Early-stop gate tripped during soak: {early_reason}",
            "ic_v7": None,
            "ic_v8c": None,
            "ic_ratio": None,
            "early_demoted": True,
        }
    elif not parquet_path.exists():
        result = {
            "decision": "insufficient_data",
            "reason": f"Soak parquet not found at {parquet_path}",
            "ic_v7": None,
            "ic_v8c": None,
            "ic_ratio": None,
        }
    else:
        df = pd.read_parquet(parquet_path)
        result = evaluate_soak(df)

    # Persist artefacts
    doc = _render_markdown(today=today, result=result)
    doc_path = _write_decision_doc(doc_dir, today=today, content=doc)
    _append_decision_jsonl(decisions_path, today=today, result=result)

    # Side-effects: promote or deprecate
    action_logs: dict[str, Any] = {}
    if result["decision"] == "promote":
        proc = _run_autopilot_canary(runner=subprocess_runner, dry_run=dry_run)
        action_logs["autopilot_canary"] = _proc_summary(proc)
    elif result["decision"] == "reject":
        shadow_id = _resolve_shadow_id()
        if shadow_id is not None and not dry_run:
            proc = _run_deprecate_shadow(shadow_id, runner=subprocess_runner)
            action_logs["deprecate"] = _proc_summary(proc)
        else:
            action_logs["deprecate"] = {"skipped": True, "shadow_id": shadow_id}

    return {
        **result,
        "doc_path": str(doc_path),
        "actions": action_logs,
        "as_of": today.isoformat(),
    }


def _proc_summary(proc: subprocess.CompletedProcess | None) -> dict[str, Any]:
    if proc is None:
        return {"ran": False}
    return {
        "ran": True,
        "returncode": proc.returncode,
        "stdout_tail": (proc.stdout or "")[-400:],
        "stderr_tail": (proc.stderr or "")[-400:],
    }


def _resolve_shadow_id() -> str | None:
    try:
        from sibyl.models.registry import ModelRegistry

        entry = ModelRegistry().get_shadow_production("equities")
        return entry.model_id if entry else None
    except Exception as exc:  # noqa: BLE001 — best-effort
        logger.warning("Could not resolve shadow model id: %s", exc)
        return None


# --------------------------------------------------------------------- CLI


@app.command("run")
def cli_run(
    parquet: Path = typer.Option(DEFAULT_SOAK_PARQUET, "--parquet"),
    decisions: Path = typer.Option(DEFAULT_DECISIONS_JSONL, "--decisions"),
    doc_dir: Path = typer.Option(DEFAULT_DECISION_DOC_DIR, "--doc-dir"),
    force: bool = typer.Option(False, "--force", help="Bypass the 2026-05-21 date guard."),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Skip real autopilot/model registry mutations."
    ),
) -> None:
    """Run the canary decision (intended to fire once on 2026-05-21)."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        summary = run(
            parquet_path=parquet,
            decisions_path=decisions,
            doc_dir=doc_dir,
            force=force,
            dry_run=dry_run,
        )
    except RuntimeError as exc:
        typer.echo(f"[canary] {exc}", err=True)
        sys.exit(2)
    typer.echo(json.dumps(summary, indent=2, sort_keys=True, default=str))


if __name__ == "__main__":  # pragma: no cover
    app()
