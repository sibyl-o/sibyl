"""Model registry consistency checks.

Two surfaces:

* ``models/registry_consistency`` — every production/shadow_production
  entry in ``models/registry.json`` has its artifact dir + metadata.json
  on disk (catches deleted models that still claim production).

* ``models/registry_json_pg_consistency`` — when the PG backend is
  available, JSON and PG registries agree on every model's status
  (catches the 2026-05-15 audit's T1 case: ``economics_bayesian_v3``
  deprecated in JSON while paper-economics is running, signalling PG
  likely has it as production and JSON is stale).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from sibyl.auditing.framework import Finding, Severity, register_check
from sibyl.models.registry_diff import compare_backends


@register_check(
    surface="models/registry_consistency",
    check_id="registry_artifacts_match",
    description=(
        "every entry in models/registry.json with status='production' has "
        "an existing artifact directory + metadata.json on disk"
    ),
)
def check_registry_consistency() -> Finding:
    registry_path = Path("models/registry.json")
    if not registry_path.is_file():
        return Finding(
            surface="models/registry_consistency",
            check_id="registry_artifacts_match",
            severity="info",
            ok=True,
            summary="models/registry.json absent (probably off-host)",
        )

    try:
        registry = json.loads(registry_path.read_text())
    except Exception as exc:
        return Finding(
            surface="models/registry_consistency",
            check_id="registry_artifacts_match",
            severity="warn",
            ok=False,
            summary=f"registry.json unreadable: {type(exc).__name__}",
            actual=str(exc)[:200],
        )

    if not isinstance(registry, dict):
        return Finding(
            surface="models/registry_consistency",
            check_id="registry_artifacts_match",
            severity="warn",
            ok=False,
            summary="registry.json is not a dict (unexpected shape)",
            actual=f"type={type(registry).__name__}",
        )

    missing: list[str] = []
    # Accept any of these as proof the artifact exists. Different
    # trainers across the 7 domains use different conventions:
    #   - LightGBM/XGBoost (NFL, equities, MLB, NHL, weather): metadata.json
    #   - Older crypto trainers (v16b): metrics.json + model.json
    #   - Bayesian (Stan): posterior_summary.json
    artifact_signals = ("metadata.json", "metrics.json", "posterior_summary.json")
    # Serving tiers whose entries must have on-disk artifacts (incl. paper_active, WS1).
    serving_statuses = ("production", "shadow_production", "paper_active")

    for model_id, entry in registry.items():
        if not isinstance(entry, dict):
            continue
        status = entry.get("status", "")
        if status not in serving_statuses:
            continue
        path_str = entry.get("path") or f"models/{model_id}"
        path = Path(path_str)
        if not path.is_dir():
            missing.append(f"{model_id} (path={path_str} missing)")
            continue
        if not any((path / s).is_file() for s in artifact_signals):
            missing.append(f"{model_id} (no {' / '.join(artifact_signals)} in {path_str})")

    if missing:
        return Finding(
            surface="models/registry_consistency",
            check_id="registry_artifacts_match",
            severity="warn",
            ok=False,
            summary=f"{len(missing)} production model(s) missing on-disk artifacts",
            expected="every serving-tier entry has its artifact dir + metadata.json",
            actual="\n".join(missing[:5]),
            detail={"missing": missing},
            remediation=(
                "either restore the model artifact, or update registry.json to "
                "demote the entry to 'deprecated'"
            ),
        )

    n_prod = sum(
        1 for v in registry.values() if isinstance(v, dict) and v.get("status") in serving_statuses
    )
    return Finding(
        surface="models/registry_consistency",
        check_id="registry_artifacts_match",
        severity="info",
        ok=True,
        summary=f"all {n_prod} production/shadow models have artifacts on disk",
    )


@register_check(
    surface="models/registry_json_pg_consistency",
    check_id="json_pg_status_match",
    description=(
        "JSON registry and PG model_registry agree on per-model status — "
        "catches stale JSON after operator PG-side promote/demote/deprecate"
    ),
)
def check_registry_json_pg_consistency() -> Finding:
    diff = compare_backends()

    if not diff.pg_available:
        return Finding(
            surface="models/registry_json_pg_consistency",
            check_id="json_pg_status_match",
            severity="info",
            ok=True,
            summary=(f"PG backend unavailable; JSON has {diff.json_count} models (skipping diff)"),
            actual=diff.pg_error,
        )

    if not diff.drifts:
        return Finding(
            surface="models/registry_json_pg_consistency",
            check_id="json_pg_status_match",
            severity="info",
            ok=True,
            summary=(
                f"JSON ({diff.json_count}) and PG ({diff.pg_count}) registries "
                "in sync on per-model status"
            ),
        )

    live_drifts = diff.live_drifts()
    severity: Severity = "block_deploy" if live_drifts else "warn"
    headline = live_drifts or diff.drifts
    actual_lines = [
        f"{d.model_id} [{d.domain}]: json={d.json_status!r} pg={d.pg_status!r}"
        for d in headline[:5]
    ]
    remediation = (
        "decide which backend is authoritative (typically PG on gmk), then "
        "run `scripts/migrate_json_to_pg.py --reverse` to refresh JSON from "
        "PG, or correct the divergent row with `sibyl model promote/deprecate`."
    )
    return Finding(
        surface="models/registry_json_pg_consistency",
        check_id="json_pg_status_match",
        severity=severity,
        ok=False,
        summary=(
            f"{len(diff.drifts)} model(s) disagree across JSON/PG"
            + (f" — {len(live_drifts)} touch production/shadow" if live_drifts else "")
        ),
        expected="every model_id has the same status in JSON and PG",
        actual="\n".join(actual_lines),
        detail={
            "drift_count": len(diff.drifts),
            "live_drift_count": len(live_drifts),
            "drifts": [
                {
                    "model_id": d.model_id,
                    "domain": d.domain,
                    "json_status": d.json_status,
                    "pg_status": d.pg_status,
                    "kind": d.kind,
                }
                for d in diff.drifts
            ],
        },
        remediation=remediation,
    )


# ---------------------------------------------------------------------------
# paper config ↔ registry wiring (#1764 — the standing trap left by the
# ADR-025 look-1 revocation)
# ---------------------------------------------------------------------------

# KEEP IN SYNC with cli/factory._REGISTRY_MODEL_DIR_SENTINELS — enforced by
# test_sentinel_set_matches_factory, not by this comment. Duplicated rather
# than imported because auditing checks must stay import-light (factory drags
# the full trading stack).
_MODEL_DIR_SENTINELS = frozenset(
    {"@production", "registry", "registry:production", "@paper_active"}
)

# mlb and nhl are absent: their paper books were RETIRED 2026-11-28 (operator decision;
# monitoring.books.RETIRED_BOOKS), and a retired book's config wiring serves nothing.
_SPORTS_PAPER_UNITS = {
    "nfl": "sibyl-paper-nfl.service",
}


def evaluate_paper_registry_wiring(
    model_dir: str | None,
    has_production: bool,
    has_paper_active: bool = False,
    pin_exists: bool | None = None,
) -> tuple[bool, str]:
    """The four-quadrant truth table for a paper config's registry wiring.

    Pure by design (planner pattern) so every quadrant is unit-testable
    without systemd or PG. Both failure quadrants are states this repo has
    actually been in:

    * pin + production        -> the #1050 registry-follows wiring is severed:
      a `sports_promotion` gate flip never reaches the daemon, and nobody
      notices until someone asks why the new model isn't serving (#1764's
      standing trap — the deliberate post-revocation pin MUST be restored to
      a sentinel when a successor promotes).
    * sentinel + no production -> `_resolve_model_dir` raises on an
      unresolvable sentinel, so the NEXT restart (deploy hooks restart stale
      daemons daily) crash-loops the book and strands its open positions —
      the exact near-miss of the 2026-08-08 mlb_20260712 revocation.
    """
    if model_dir is None:
        return False, "config has no [domains.*] model_dir"
    if model_dir is _PARSE_ERROR:
        return False, "config failed to parse — model_dir unknowable"
    is_sentinel = model_dir in _MODEL_DIR_SENTINELS
    # "@paper_active" resolves get_paper_active(domain) OR get_production — a
    # FALLBACK chain (factory docstring), so it is resolvable whenever EITHER
    # exists. Treating it like "@production" would cry crash-loop at a daemon
    # that would start fine (panel round, self-caught).
    if model_dir == "@paper_active" and has_paper_active:
        return True, "sentinel + paper_active model — wiring intact"
    if is_sentinel and has_production:
        return True, "sentinel + production model — wiring intact"
    if is_sentinel and not has_production:
        return False, (
            f"model_dir={model_dir!r} is unresolvable (no production model) — "
            "next daemon restart crash-loops the book; pin an explicit "
            "artifact path until a successor promotes"
        )
    if not is_sentinel and has_production:
        return False, (
            f"model_dir={model_dir!r} is PINNED while the registry has a "
            "production model — promotion gate flips are NOT reaching this "
            'daemon; restore model_dir = "@production" (see #1764)'
        )
    # FIFTH state (panel: Grok + Kimi, independently): a pin whose path is
    # GONE — artifact GC'd, renamed, or typo'd — crash-loops on restart just
    # like an unresolvable sentinel, and the four-quadrant table green-lit it.
    # `pin_exists is None` = the caller could not check (off-host): stay
    # conservative and do not fail on unknowable state.
    if pin_exists is False:
        return False, (
            f"model_dir={model_dir!r} is pinned to a path that does not exist — "
            "next daemon restart crash-loops the book exactly like an "
            "unresolvable sentinel"
        )
    if has_production:
        # unreachable in the current flow (pin+production returned above), but
        # keep the guard explicit for future reorderings.
        return True, "pinned + production — severed wire (handled above)"
    return True, "pinned + no production model — the deliberate post-revocation state"


def _live_config_path(unit: str) -> Path | None:
    """The ``--config <path>`` the LIVE unit actually uses, via systemctl.

    Resolving from ExecStart rather than a filename convention is the point:
    /etc/sibyl carries hyphen/underscore twin files with OPPOSITE model_dir
    semantics (paper-mlb.toml vs paper_mlb.toml), and reading the wrong twin
    nearly produced a false "revocation is serving-safe" conclusion on
    2026-08-08. Only ExecStart knows which twin is real.
    """
    import re
    import subprocess

    try:
        result = subprocess.run(
            ["systemctl", "--user", "cat", unit],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    # Drop comment lines first: `systemctl cat` interleaves file-path headers
    # and drop-in comments, and a commented-out `--config /old/path.toml` in a
    # drop-in would otherwise win the search (panel finding).
    live_lines = "\n".join(
        ln for ln in result.stdout.splitlines() if not ln.lstrip().startswith("#")
    )
    m = re.search(r"--config[= ]+(\S+)", live_lines)
    return Path(m.group(1).rstrip("\\")) if m else None


# Distinct from None (= key genuinely absent): a config that fails to PARSE
# must not report as "no model_dir" — the daemon reading it would crash too,
# and the two states need different remediations.
_PARSE_ERROR = "\x00PARSE_ERROR"


def _config_model_dir(path: Path, domain: str) -> str | None:
    import tomllib

    try:
        data = tomllib.loads(path.read_text())
    except Exception:
        return _PARSE_ERROR
    dom = data.get("domains", {}).get(domain, {})
    val = dom.get("model_dir")
    return str(val) if val is not None else None


@register_check(
    surface="models/paper_registry_wiring",
    check_id="paper_config_follows_registry",
    description=(
        "each sports paper daemon's LIVE config (resolved from ExecStart, not "
        "filename convention) either follows the registry via a sentinel when "
        "a production model exists, or is explicitly pinned when none does — "
        "the two failure quadrants are a silently-severed promotion wire "
        "(#1764) and a crash-loop-on-restart sentinel"
    ),
)
def check_paper_configs_follow_registry() -> Finding:
    import os

    check_id = "paper_config_follows_registry"
    surface = "models/paper_registry_wiring"

    # Production existence comes from the registry the DAEMONS read. On a box
    # without PG (CI, dev mac) this raises or returns json-backend results that
    # do not describe gmk — self-skip rather than report host-state noise.
    if os.environ.get("SIBYL_REGISTRY_BACKEND") != "pg":
        return Finding(
            surface=surface,
            check_id=check_id,
            severity="info",
            ok=True,
            summary="registry backend is not pg (off-host) — skipped",
        )

    enforce_prod = os.environ.get("SIBYL_AUDIT_ENFORCE_PROD") == "1"
    try:
        from sibyl.models.registry import ModelRegistry

        registry = ModelRegistry()
    except Exception as exc:
        return Finding(
            surface=surface,
            check_id=check_id,
            # On gmk a dead registry means this check saw NOTHING — letting
            # that pass --fail-on-block-deploy is false comfort on exactly
            # the host where the gate matters (panel: OpenAI, CRITICAL).
            severity="block_deploy" if enforce_prod else "warn",
            ok=False,
            summary=f"registry unreachable: {type(exc).__name__}",
            actual=str(exc)[:200],
        )
    failures: list[dict[str, Any]] = []
    skipped: list[str] = []
    checked = 0
    for domain, unit in _SPORTS_PAPER_UNITS.items():
        cfg = _live_config_path(unit)
        if cfg is None or not cfg.is_file():
            continue  # unit absent on this host — not this check's business
        checked += 1
        model_dir = _config_model_dir(cfg, domain)
        try:
            has_production = registry.get_production(domain) is not None
            get_pa = getattr(registry, "get_paper_active", None)
            has_paper_active = bool(get_pa and get_pa(domain) is not None)
        except Exception:
            skipped.append(domain)  # registry hiccup: say so, don't fabricate
            continue
        pin_exists: bool | None = None
        if model_dir and model_dir not in _MODEL_DIR_SENTINELS and model_dir != _PARSE_ERROR:
            # Daemons resolve relative pins against their WorkingDirectory,
            # which is the repo root — the same cwd the audit runs from.
            pin_exists = Path(model_dir).is_dir()
        ok, why = evaluate_paper_registry_wiring(
            model_dir, has_production, has_paper_active, pin_exists
        )
        if not ok:
            failures.append(
                {"domain": domain, "config": str(cfg), "model_dir": model_dir, "why": why}
            )

    if checked == 0:
        return Finding(
            surface=surface,
            check_id=check_id,
            severity="info",
            ok=True,
            summary="no sports paper units resolvable on this host — skipped",
        )
    if failures:
        return Finding(
            surface=surface,
            check_id=check_id,
            severity="block_deploy" if enforce_prod else "warn",
            ok=False,
            summary=f"{len(failures)} paper config(s) mis-wired vs registry",
            expected="sentinel iff a production model exists (per domain)",
            actual="; ".join(f"{f['domain']}: {f['why']}" for f in failures),
            detail={"failures": failures},
            remediation=(
                'pin + production: restore model_dir = "@production" in the '
                "listed config, then restart the daemon. sentinel + no "
                "production: pin the artifact path explicitly. Context: #1764."
            ),
        )
    if skipped:
        # A clean bill of health must not cover domains that were never
        # evaluated — a PG hiccup mid-loop otherwise reports "correctly
        # wired" for a domain it silently skipped.
        return Finding(
            surface=surface,
            check_id=check_id,
            severity="block_deploy" if enforce_prod else "warn",
            ok=False,
            summary=(
                f"{checked - len(skipped)} config(s) wired ok but "
                f"{len(skipped)} domain(s) unevaluated (registry errors): " + ", ".join(skipped)
            ),
        )
    return Finding(
        surface=surface,
        check_id=check_id,
        severity="info",
        ok=True,
        summary=f"{checked} sports paper config(s) correctly wired vs registry",
    )
