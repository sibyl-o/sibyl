"""Materialize per-variant TOML configs from ``configs/tournament.toml``.

For each ``[[variants.<domain>]]`` row in the source config, this writes
a fully-resolved TOML to ``--output-dir`` (default ``/var/lib/sibyl/tournament``
— DURABLE, deliberately not /tmp: gmk's /tmp is tmpfs, and a reboot used to
wipe the materialized configs while the @ units raced the boot-time
re-materialize timer). That output TOML is what each
``sibyl-tournament@<variant>.service`` unit points at via
``sibyl run --paper --config /var/lib/sibyl/tournament/<variant>.toml``.

We do NOT mutate the canonical ``configs/paper_<domain>.toml`` files —
the materialized variant TOML overlays the base by re-emitting the merged
result, so the upstream config remains the single source of truth for
domain-level defaults.

Validation
----------
* Variant ``name`` must match ``[A-Za-z0-9_-]+`` so it is shell-safe and
  systemd-template-safe (no `/`, `..`, spaces, etc.).
* Variant names must be unique across all domains in the config (else
  the leaderboard / paper-state isolation breaks).
* Missing base config (``configs/paper_<domain>.toml``) is allowed —
  we fall back to a minimal default skeleton so equities/crypto-only
  installations still work.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

import typer

try:
    import tomllib
except ImportError:  # pragma: no cover — Py<3.11 fallback
    import tomli as tomllib  # type: ignore[no-redef]

app = typer.Typer(help="Paper-trading A/B tournament runner.")


REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TOURNAMENT_TOML = REPO_ROOT / "configs" / "tournament.toml"
DEFAULT_OUTPUT_DIR = Path("/var/lib/sibyl/tournament")
NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")


# ----------------------------------------------------------------- IO helpers


def _load_tournament_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"Tournament config not found: {path}")
    with open(path, "rb") as f:
        return tomllib.load(f)


def _load_base_config(domain: str) -> dict[str, Any]:
    """Load ``configs/paper_<domain>.toml`` if it exists, else minimal default."""
    base_path = REPO_ROOT / "configs" / f"paper_{domain}.toml"
    if not base_path.exists():
        return {
            "paper_mode": True,
            "trader": {"mode": "paper"},
            "domains": {domain: {"enabled": True}},
        }
    with open(base_path, "rb") as f:
        return tomllib.load(f)


def _flatten(config: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Yield ``(domain, variant_dict)`` pairs from a parsed tournament TOML."""
    out: list[tuple[str, dict[str, Any]]] = []
    variants = config.get("variants", {})
    if not isinstance(variants, dict):
        return out
    for domain, rows in variants.items():
        if not isinstance(rows, list):
            continue
        for row in rows:
            if isinstance(row, dict):
                out.append((domain, row))
    return out


def _validate_variants(pairs: list[tuple[str, dict[str, Any]]]) -> None:
    seen: set[str] = set()
    for domain, v in pairs:
        name = v.get("name", "")
        if not name:
            raise ValueError(f"Variant in domain={domain!r} is missing 'name'")
        if not NAME_RE.match(name):
            raise ValueError(f"Variant name {name!r} not shell-safe — must match [A-Za-z0-9_-]+")
        if "/" in name or ".." in name:
            raise ValueError(f"Variant name {name!r} contains forbidden path chars")
        if name in seen:
            raise ValueError(f"Duplicate variant name {name!r} across domains")
        seen.add(name)
        if not v.get("model_id"):
            raise ValueError(f"Variant {name!r} is missing required 'model_id'")


def _build_variant_config(
    domain: str,
    variant: dict[str, Any],
    *,
    state_root: Path = Path("data/tournament"),
) -> dict[str, Any]:
    """Merge the base domain config with the variant's overrides."""
    cfg = _load_base_config(domain)

    # Trader overrides — model_id and domain are always set.
    trader = cfg.setdefault("trader", {})
    trader["model_id"] = variant["model_id"]
    trader["domain"] = domain
    if "poll_interval_s" in variant:
        trader["poll_interval_seconds"] = float(variant["poll_interval_s"])
    trader["checkpoint_path"] = str(state_root / variant["name"] / "paper_state.json")

    # Strategy overrides — apply to directional (the universal ranker hook).
    strategy = cfg.setdefault("strategy", {})
    directional = strategy.setdefault("directional", {})
    if "kelly_cap" in variant:
        directional["kelly_fraction_cap"] = float(variant["kelly_cap"])
    if "edge_gate_bps" in variant:
        # 1 bps == 1 cent on a 100-cent binary contract; for equities
        # min_edge_cents=0 is the typical setting and edge_gate_bps=0
        # therefore degrades cleanly.
        directional["min_edge_cents"] = int(variant["edge_gate_bps"])

    # Tag the strategy name so the rec queue + leaderboard can attribute
    # filled recs back to this variant unambiguously.
    cfg["tournament"] = {
        "variant_name": variant["name"],
        "domain": domain,
        "model_id": variant["model_id"],
    }
    return cfg


def _emit_toml(cfg: dict[str, Any]) -> str:
    """Hand-rolled TOML emitter — no third-party deps allowed."""
    lines: list[str] = []

    def emit_value(v: Any) -> str:
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, (int, float)):
            return str(v)
        if isinstance(v, str):
            escaped = v.replace("\\", "\\\\").replace('"', '\\"')
            return f'"{escaped}"'
        if isinstance(v, list):
            return "[" + ", ".join(emit_value(x) for x in v) + "]"
        # Fallback: stringify unknown types so we never crash mid-emit.
        return f'"{v!s}"'

    def emit_table(prefix: str, table: dict[str, Any]) -> None:
        scalar_keys = [(k, v) for k, v in table.items() if not isinstance(v, dict)]
        nested_keys = [(k, v) for k, v in table.items() if isinstance(v, dict)]
        if prefix and (scalar_keys or not nested_keys):
            lines.append(f"[{prefix}]")
        for k, v in scalar_keys:
            lines.append(f"{k} = {emit_value(v)}")
        if scalar_keys:
            lines.append("")
        for k, v in nested_keys:
            child_prefix = f"{prefix}.{k}" if prefix else k
            emit_table(child_prefix, v)

    emit_table("", cfg)
    return "\n".join(lines).rstrip() + "\n"


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content)
    tmp.replace(path)


# ---------------------------------------------------------------- CLI commands


@app.command()
def materialize(
    output_dir: Path = typer.Option(
        DEFAULT_OUTPUT_DIR,
        "--output-dir",
        "-o",
        help="Where to write per-variant TOML files.",
    ),
    config_path: Path = typer.Option(
        DEFAULT_TOURNAMENT_TOML,
        "--config",
        "-c",
        help="Path to tournament.toml.",
    ),
) -> None:
    """Materialize each [[variants.<domain>]] entry into its own TOML file."""
    cfg = _load_tournament_config(config_path)
    pairs = _flatten(cfg)
    _validate_variants(pairs)

    output_dir.mkdir(parents=True, exist_ok=True)
    for domain, variant in pairs:
        merged = _build_variant_config(domain, variant)
        out_path = output_dir / f"{variant['name']}.toml"
        _atomic_write(out_path, _emit_toml(merged))
        typer.echo(f"  -> {out_path}")

    # Prune *.toml not in the current spec. On tmpfs, reboot was the de facto
    # pruner (a deleted variant never re-materialized, so its @ unit failed
    # ExecStartPre and stopped); on the durable path a stale TOML would keep an
    # enabled-but-retired variant trading across reboots. Materialize owns this
    # directory — only .toml files are ours to remove.
    current = {f"{variant['name']}.toml" for _, variant in pairs}
    for stale in sorted(output_dir.glob("*.toml")):
        if stale.name not in current:
            stale.unlink()
            typer.echo(f"  pruned stale {stale}")
    typer.echo(f"materialized {len(pairs)} variant(s) to {output_dir}")


@app.command("list")
def list_variants(
    config_path: Path = typer.Option(
        DEFAULT_TOURNAMENT_TOML,
        "--config",
        "-c",
        help="Path to tournament.toml.",
    ),
) -> None:
    """List variants configured in tournament.toml."""
    cfg = _load_tournament_config(config_path)
    pairs = _flatten(cfg)
    _validate_variants(pairs)
    for domain, v in pairs:
        kelly = v.get("kelly_cap", "default")
        edge = v.get("edge_gate_bps", "default")
        typer.echo(
            f"  {v['name']:30s}  domain={domain:8s}  model={v['model_id']:20s}"
            f"  kelly={kelly}  edge_bps={edge}"
        )
    typer.echo(f"{len(pairs)} variant(s) configured")


def main() -> None:  # pragma: no cover — typer entrypoint
    try:
        app()
    except (FileNotFoundError, ValueError) as exc:
        typer.echo(f"error: {exc}", err=True)
        sys.exit(1)


if __name__ == "__main__":  # pragma: no cover
    main()
