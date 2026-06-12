#!/usr/bin/env python3
"""CLI driver for the backtest sweep farm.

Subcommands
-----------
``from-yaml CONFIG_YAML``
    Load a YAML grid spec, enumerate the Cartesian product, dispatch
    each cell to a worker in a :class:`ProcessPoolExecutor`, and persist
    per-run JSON + ``summary.jsonl`` + ``summary.md`` under
    ``--output-dir``.

``list-results DIR``
    Re-render ``summary.md`` / ``summary.jsonl`` from existing per-run
    JSONs. Useful after a partial/crashed run or after moving files.

YAML schema
-----------

.. code-block:: yaml

    name: pw_entry_delta_dte
    backtester: put_write         # required
    output_dir: sweeps/pw_entry   # optional
    # Base params applied to every cell:
    base_params:
      bankroll_usd: 100000
      vix_max: 30
    # Cartesian-product grid:
    grid:
      target_delta: [0.08, 0.10, 0.15]
      dte_target_days: [21, 30]

Every combination of ``grid`` is merged into ``base_params`` and passed
to the backtester. The cell ``name`` is derived from ``<name>__<key>=<val>__...``
with non-filesystem-safe characters stripped.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any

from sibyl.backtesting.sweep_runner import (
    SweepConfig,
    SweepResult,
    enumerate_grid,
    render_summary,
    run_sweep,
)

logger = logging.getLogger("sibyl.sweep")


def _load_yaml(path: Path) -> dict[str, Any]:
    import yaml  # lazy; optional dep

    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"{path}: root must be a YAML mapping, got {type(data).__name__}")
    return data


def _slug(value: Any) -> str:
    s = str(value)
    s = re.sub(r"[^A-Za-z0-9_.+-]+", "_", s)
    return s[:32]


def _build_configs(spec: dict[str, Any], *, default_output_dir: Path | None) -> list[SweepConfig]:
    name = spec.get("name") or "sweep"
    backtester = spec.get("backtester")
    if not backtester:
        raise ValueError("YAML spec must set 'backtester'")
    output_dir = Path(spec.get("output_dir") or default_output_dir or f"sweeps/{name}")
    base_params: dict[str, Any] = dict(spec.get("base_params") or {})
    grid: dict[str, list[Any]] = dict(spec.get("grid") or {})
    cells = enumerate_grid(grid)
    if not cells:
        raise ValueError("YAML grid produced zero cells — check empty lists")
    configs: list[SweepConfig] = []
    for cell in cells:
        merged: dict[str, Any] = {**base_params, **cell}
        suffix = "__".join(f"{k}={_slug(v)}" for k, v in sorted(cell.items()))
        cell_name = f"{name}__{suffix}" if suffix else name
        configs.append(
            SweepConfig(
                name=cell_name,
                backtester=backtester,
                params=merged,
                output_dir=output_dir,
            )
        )
    return configs


def _cmd_from_yaml(args: argparse.Namespace) -> int:
    # Config resolution order: positional CONFIG_YAML → --config → $SIBYL_SWEEP_CONFIG.
    # The env fallback lets the systemd unit hand the operator-set config to the CLI
    # directly, with no inline /bin/bash wrapper (and none of systemd's own ${VAR}
    # expansion landmines). Empty strings are falsy, so an EnvironmentFile that sets
    # `SIBYL_SWEEP_CONFIG=` is treated the same as unset.
    raw = (
        getattr(args, "config_yaml", None)
        or getattr(args, "config_flag", None)
        or os.environ.get("SIBYL_SWEEP_CONFIG")
    )
    if not raw:
        # An opt-in nightly sweep with nothing configured is a clean no-op, not a
        # failure. The timer fires unconditionally, but operators enable a sweep by
        # setting $SIBYL_SWEEP_CONFIG in /etc/sibyl/env. --skip-if-unset (passed by
        # the timer) turns "nothing to do" into exit 0 so an enabled-but-unconfigured
        # timer does not fail nightly. Manual/Prefect callers omit the flag and still
        # get a usage error.
        if getattr(args, "skip_if_unset", False):
            print("[sweep] no sweep configured (SIBYL_SWEEP_CONFIG unset); skipping")
            return 0
        print(
            "[sweep] config YAML required "
            "(positional CONFIG_YAML, --config PATH, or $SIBYL_SWEEP_CONFIG)",
            file=sys.stderr,
        )
        return 2
    yaml_path = Path(raw)
    if not yaml_path.is_file():
        # A *set* config pointing at a missing file is a real misconfiguration the
        # operator opted into — surface it (exit 2) even under --skip-if-unset, which
        # only forgives an *unset* config, never a broken one.
        print(f"[sweep] config file not found: {yaml_path}", file=sys.stderr)
        return 2

    spec = _load_yaml(yaml_path)
    # Output-dir override: --output-dir flag → $SIBYL_SWEEP_OUTPUT_DIR → YAML's own.
    out_override = args.output_dir or os.environ.get("SIBYL_SWEEP_OUTPUT_DIR") or None
    default_out = Path(out_override) if out_override else None
    configs = _build_configs(spec, default_output_dir=default_out)
    output_dir = Path(out_override) if out_override else configs[0].output_dir

    print(f"[sweep] loaded {len(configs)} cells from {yaml_path}")
    print(
        f"[sweep] backtester={configs[0].backtester}  workers={args.workers}  "
        f"output_dir={output_dir}  timeout_s={args.timeout_s}"
    )

    results = run_sweep(
        configs,
        workers=args.workers,
        output_dir=output_dir,
        timeout_s=args.timeout_s,
    )

    ok = sum(1 for r in results if r.status == "ok")
    failed = sum(1 for r in results if r.status != "ok")
    print(f"[sweep] done: {ok} ok, {failed} failed → {output_dir}/summary.md")
    return 0 if failed == 0 else 1


def _cmd_list_results(args: argparse.Namespace) -> int:
    directory = Path(args.directory)
    if not directory.is_dir():
        print(f"[sweep] directory not found: {directory}", file=sys.stderr)
        return 2

    results: list[SweepResult] = []
    for path in sorted(directory.glob("*.json")):
        if path.name in {"summary.json", "summary.jsonl"}:
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            print(f"[sweep] skipping {path.name}: {exc}", file=sys.stderr)
            continue
        cfg_data = raw.get("config") or {}
        try:
            cfg = SweepConfig(
                name=cfg_data.get("name") or path.stem,
                backtester=cfg_data.get("backtester") or "put_write",
                params=cfg_data.get("params") or {},
                output_dir=Path(cfg_data.get("output_dir") or directory),
            )
        except ValueError as exc:
            print(f"[sweep] skipping {path.name}: invalid config: {exc}", file=sys.stderr)
            continue
        results.append(
            SweepResult(
                config=cfg,
                metrics=raw.get("metrics") or {},
                elapsed_s=float(raw.get("elapsed_s") or 0.0),
                status=raw.get("status") or "ok",
                error=raw.get("error"),
            )
        )

    md = render_summary(results)
    md_path = directory / "summary.md"
    md_path.write_text(md, encoding="utf-8")
    print(md)
    print(f"[sweep] rewrote {md_path}")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="backtest_sweep",
        description="Run Sibyl backtest parameter sweeps in parallel.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_yaml = sub.add_parser("from-yaml", help="Run a sweep defined by a YAML grid.")
    # Positional + --config alias: callers (incl. systemd wrappers) can use
    # whichever fits. Exactly one must be supplied; they collide on _cmd_from_yaml.
    p_yaml.add_argument("config_yaml", nargs="?", default=None, help="Path to sweep YAML spec.")
    p_yaml.add_argument(
        "--config",
        "-c",
        dest="config_flag",
        default=None,
        help="Path to sweep YAML spec (alias for the positional argument).",
    )
    p_yaml.add_argument("--workers", type=int, default=4, help="Max parallel worker processes.")
    p_yaml.add_argument(
        "--output-dir",
        default=None,
        help="Override output directory (falls back to $SIBYL_SWEEP_OUTPUT_DIR, then the YAML).",
    )
    p_yaml.add_argument(
        "--timeout-s",
        type=float,
        default=3600.0,
        help="Per-cell wall-clock timeout in seconds (default: 3600 = 1h).",
    )
    p_yaml.add_argument(
        "--skip-if-unset",
        action="store_true",
        help=(
            "Exit 0 (clean no-op) instead of erroring when no config resolves from "
            "the positional arg, --config, or $SIBYL_SWEEP_CONFIG. The nightly systemd "
            "timer passes this so an enabled-but-unconfigured sweep does not fail every "
            "night; a config that is set but points at a missing file still errors."
        ),
    )
    p_yaml.set_defaults(func=_cmd_from_yaml)

    p_list = sub.add_parser(
        "list-results", help="Re-render summary.md from existing per-run JSONs."
    )
    p_list.add_argument("directory", help="Sweep output directory to re-summarize.")
    p_list.set_defaults(func=_cmd_list_results)

    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    parser = _build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
