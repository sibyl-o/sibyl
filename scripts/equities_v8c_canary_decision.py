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
Let :math:`M_{v8c}` and :math:`M_{v7}` be the *last* 14d-window rows for
each variant (or the mean of the last 7 daily readings, whichever is
less noisy — we default to mean).  Consider the triple
``(rank_ic, sharpe, hit_rate)``.

  * v8c **promotes** if it beat v7 on ≥ 2 of those three metrics AND
    did not lose by more than 10% on any of the three.
  * Otherwise v8c is **rejected** (demoted to ``deprecated``).
  * If soak data is missing or RECOMMENDED_DEMOTE was already filed by
    the daily monitor, the decision is **insufficient_data** or
    **early_demoted** respectively.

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

METRIC_KEYS: tuple[str, ...] = ("rank_ic", "sharpe", "hit_rate")
LOSS_CEILING_PCT = 0.10  # v8c may not lose by >10% on any metric
WINS_REQUIRED = 2


# ----------------------------------------------------------- metric helpers


def _latest_mean(
    df: pd.DataFrame,
    *,
    variant: str,
    window_days: int,
    n_tail: int = 7,
) -> dict[str, float] | None:
    """Average the last ``n_tail`` daily rows for ``variant`` at window_days."""
    sub = df[(df["variant"] == variant) & (df["window_days"] == window_days)]
    if sub.empty:
        return None
    sub = sub.sort_values("as_of").tail(n_tail)
    if sub.empty:
        return None
    return {k: float(sub[k].mean()) for k in METRIC_KEYS}


def _relative_delta(prod: float, cand: float) -> float:
    """Relative change (cand - prod) / |prod|.  Sign-preserving."""
    if prod == 0.0:
        if cand > 0:
            return 1.0
        if cand < 0:
            return -1.0
        return 0.0
    return (cand - prod) / abs(prod)


def evaluate_soak(
    df: pd.DataFrame,
) -> dict[str, Any]:
    """Compute the promote/reject decision from a soak DataFrame.

    Returns a dict with keys:
      * ``decision``: "promote" | "reject" | "insufficient_data"
      * ``reason``: human-readable rationale
      * ``v7_metrics`` / ``v8c_metrics``: dicts of the 3 metrics
      * ``deltas``: per-metric relative delta (v8c vs v7)
      * ``wins`` / ``losses``: lists of metric names
    """
    v7 = _latest_mean(df, variant=V7_VARIANT, window_days=14)
    v8c = _latest_mean(df, variant=V8C_VARIANT, window_days=14)
    if v7 is None or v8c is None:
        missing = []
        if v7 is None:
            missing.append(V7_VARIANT)
        if v8c is None:
            missing.append(V8C_VARIANT)
        return {
            "decision": "insufficient_data",
            "reason": f"Missing 14d soak rows for: {', '.join(missing)}",
            "v7_metrics": v7 or {},
            "v8c_metrics": v8c or {},
            "deltas": {},
            "wins": [],
            "losses": [],
        }

    deltas: dict[str, float] = {}
    wins: list[str] = []
    losses: list[tuple[str, float]] = []
    for metric in METRIC_KEYS:
        p = v7[metric]
        c = v8c[metric]
        d = _relative_delta(p, c)
        deltas[metric] = d
        if c > p:  # any positive improvement counts as a "beat"
            wins.append(metric)
        if d <= -LOSS_CEILING_PCT:
            losses.append((metric, d))

    if losses:
        worst = min(losses, key=lambda t: t[1])
        reason = (
            f"REJECT: v8c regressed on {worst[0]} by {worst[1] * 100:+.1f}% "
            f"(> {LOSS_CEILING_PCT * 100:.0f}% ceiling)"
        )
        return {
            "decision": "reject",
            "reason": reason,
            "v7_metrics": v7,
            "v8c_metrics": v8c,
            "deltas": deltas,
            "wins": wins,
            "losses": [name for name, _ in losses],
        }

    if len(wins) >= WINS_REQUIRED:
        reason = (
            f"PROMOTE: v8c beat v7 on {len(wins)}/{len(METRIC_KEYS)} metrics "
            f"({', '.join(wins)}) without any >{LOSS_CEILING_PCT * 100:.0f}% regression"
        )
        return {
            "decision": "promote",
            "reason": reason,
            "v7_metrics": v7,
            "v8c_metrics": v8c,
            "deltas": deltas,
            "wins": wins,
            "losses": [],
        }

    reason = (
        f"REJECT: v8c beat v7 on only {len(wins)}/{len(METRIC_KEYS)} metrics "
        f"(need >= {WINS_REQUIRED})"
    )
    return {
        "decision": "reject",
        "reason": reason,
        "v7_metrics": v7,
        "v8c_metrics": v8c,
        "deltas": deltas,
        "wins": wins,
        "losses": [],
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
        "## Soak metrics (mean of last 7 daily 14d-window rows)",
        "",
        "| Metric | v7 (prod) | v8c (shadow) | Δ rel. |",
        "| --- | ---: | ---: | ---: |",
    ]
    v7 = result.get("v7_metrics") or {}
    v8c = result.get("v8c_metrics") or {}
    deltas = result.get("deltas") or {}
    for k in METRIC_KEYS:
        p = v7.get(k)
        c = v8c.get(k)
        d = deltas.get(k)
        lines.append(
            f"| {k} | "
            f"{'n/a' if p is None else f'{p:.4f}'} | "
            f"{'n/a' if c is None else f'{c:.4f}'} | "
            f"{'n/a' if d is None else f'{d * 100:+.1f}%'} |"
        )
    wins = result.get("wins") or []
    losses = result.get("losses") or []
    lines += [
        "",
        f"**Wins:** {', '.join(wins) if wins else '—'}",
        "",
        f"**Losses (>10% regression):** {', '.join(losses) if losses else '—'}",
        "",
        "## Gate rule",
        "",
        f"- Promote iff v8c beats v7 on ≥ {WINS_REQUIRED} of "
        f"{len(METRIC_KEYS)} metrics ({', '.join(METRIC_KEYS)})",
        f"- AND v8c does not regress by >{LOSS_CEILING_PCT * 100:.0f}% on any metric.",
        "",
        "## Execution",
        "",
        "- On `promote`: invokes `sibyl autopilot canary --domain equities`"
        " to run the shared promotion machinery.",
        "- On `reject`: invokes `sibyl model deprecate <shadow_id>` "
        "(best effort).",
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
        "v7_metrics": result.get("v7_metrics") or {},
        "v8c_metrics": result.get("v8c_metrics") or {},
        "deltas": result.get("deltas") or {},
        "wins": result.get("wins") or [],
        "losses": result.get("losses") or [],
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
            "v7_metrics": {},
            "v8c_metrics": {},
            "deltas": {},
            "wins": [],
            "losses": [],
            "early_demoted": True,
        }
    elif not parquet_path.exists():
        result = {
            "decision": "insufficient_data",
            "reason": f"Soak parquet not found at {parquet_path}",
            "v7_metrics": {},
            "v8c_metrics": {},
            "deltas": {},
            "wins": [],
            "losses": [],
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
