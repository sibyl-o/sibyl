"""Config-drift checks — openclaw.json model.primary, etc.

These catch the failure mode where a deployed JSON config silently
reverts to a value that breaks routing (the 2026-04-29 anthropic-billing
incident). Code review can't catch this; only a runtime probe can.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from sibyl.auditing.framework import Finding, register_check

# Default thresholds when configs/audit.yml isn't accessible — match the
# values in audit.yml so the dev path matches production.
_DEFAULT_OPENCLAW_PATH = "/home/sibyl/.openclaw/openclaw.json"
_DEFAULT_MODEL_REGEX = r"^claude-cli/"


def _load_audit_config() -> dict[str, Any]:
    """Read configs/audit.yml from CWD if present; else return {}."""
    try:
        import yaml
    except ImportError:
        return {}
    p = Path("configs/audit.yml")
    if not p.is_file():
        return {}
    try:
        return yaml.safe_load(p.read_text()) or {}
    except Exception:
        return {}


@register_check(
    surface="config/openclaw.json",
    check_id="openclaw_model_primary",
    description=(
        "agents.defaults.model.primary in ~/.openclaw/openclaw.json must use "
        "the claude-cli/ provider. Drift to anthropic/ caused the 2026-04-29 "
        "billing-rejection incident; ALL cron-driven sessions started "
        "failing with 'Provider anthropic has billing issue'."
    ),
)
def check_openclaw_model_primary() -> Finding:
    cfg = _load_audit_config()
    cfg_section = cfg.get("config", {}) if isinstance(cfg, dict) else {}
    json_path_str = cfg_section.get("openclaw_json_path") or _DEFAULT_OPENCLAW_PATH
    expected_regex = cfg_section.get("openclaw_model_primary_regex") or _DEFAULT_MODEL_REGEX

    # Allow override for testing on Mac where this file doesn't exist.
    json_path_str = os.environ.get("SIBYL_AUDIT_OPENCLAW_PATH", json_path_str)
    json_path = Path(json_path_str)

    if not json_path.is_file():
        return Finding(
            surface="config/openclaw.json",
            check_id="openclaw_model_primary",
            severity="info",
            ok=True,  # not-applicable-here = ok (running on Mac, not gmk)
            summary="openclaw.json not present (likely running off-host)",
            expected=f"file at {json_path}",
            actual="missing",
            remediation="run audit on gmk where OpenClaw is installed",
        )

    try:
        data = json.loads(json_path.read_text())
    except Exception as exc:
        return Finding(
            surface="config/openclaw.json",
            check_id="openclaw_model_primary",
            severity="block_deploy",
            ok=False,
            summary=f"openclaw.json unreadable: {type(exc).__name__}",
            expected="valid JSON",
            actual=str(exc)[:200],
            remediation=(
                f"inspect {json_path}; restore from backup or run "
                "`openclaw config reset` (CAREFUL — backs up first)"
            ),
        )

    primary = data.get("agents", {}).get("defaults", {}).get("model", {}).get("primary", "")
    pattern = re.compile(expected_regex)

    if not primary:
        return Finding(
            surface="config/openclaw.json",
            check_id="openclaw_model_primary",
            severity="block_deploy",
            ok=False,
            summary="agents.defaults.model.primary is empty",
            expected=f"non-empty string matching {expected_regex}",
            actual=repr(primary),
            remediation=(
                "set agents.defaults.model.primary to claude-cli/claude-opus-4-7 "
                "in /home/sibyl/.openclaw/openclaw.json + restart gateway"
            ),
        )

    if not pattern.match(primary):
        return Finding(
            surface="config/openclaw.json",
            check_id="openclaw_model_primary",
            severity="block_deploy",
            ok=False,
            summary=f"model.primary drifted from claude-cli to {primary!r}",
            expected=f"value matching {expected_regex}",
            actual=primary,
            detail={"json_path": str(json_path)},
            remediation=(
                "edit openclaw.json: agents.defaults.model.primary to "
                "claude-cli/claude-opus-4-7. Then `systemctl --user restart "
                "openclaw-gateway`. Caused the 2026-04-29 billing-spam incident."
            ),
        )

    return Finding(
        surface="config/openclaw.json",
        check_id="openclaw_model_primary",
        severity="info",
        ok=True,
        summary=f"model.primary={primary} matches expected pattern",
        expected=expected_regex,
        actual=primary,
    )


@register_check(
    surface="config/openclaw.json",
    check_id="openclaw_auth_state_not_disabled",
    description=(
        "Per-profile auth-state should not have a recent billing-disable. "
        "OpenClaw auto-disables a profile after a single billing error and "
        "won't re-enable until disabledUntil expires; that locked the user "
        "out of claude-cli routing for 5 hours on 2026-04-29."
    ),
)
def check_openclaw_auth_state() -> Finding:
    """Read agents/main/agent/auth-state.json + check no profile is disabled."""
    cfg = _load_audit_config()
    json_path_str = (cfg.get("config", {}) or {}).get("openclaw_json_path", _DEFAULT_OPENCLAW_PATH)
    base = Path(json_path_str).parent
    auth_state = base / "agents" / "main" / "agent" / "auth-state.json"
    auth_state_str = os.environ.get("SIBYL_AUDIT_AUTH_STATE_PATH", str(auth_state))
    auth_state = Path(auth_state_str)

    if not auth_state.is_file():
        return Finding(
            surface="config/openclaw.json",
            check_id="openclaw_auth_state_not_disabled",
            severity="info",
            ok=True,
            summary="auth-state.json not present (off-host or fresh OpenClaw)",
            expected=f"file at {auth_state}",
            actual="missing",
        )

    try:
        data = json.loads(auth_state.read_text())
    except Exception as exc:
        return Finding(
            surface="config/openclaw.json",
            check_id="openclaw_auth_state_not_disabled",
            severity="warn",
            ok=False,
            summary=f"auth-state.json unreadable: {type(exc).__name__}",
            expected="valid JSON",
            actual=str(exc)[:200],
            remediation="check file permissions + JSON validity",
        )

    disabled = []
    for profile_name, stats in (data.get("usageStats") or {}).items():
        if not isinstance(stats, dict):
            continue
        until = stats.get("disabledUntil")
        reason = stats.get("disabledReason")
        if until or reason:
            disabled.append({"profile": profile_name, "until": until, "reason": reason})

    if disabled:
        # gmk-nucbox CI runners share /home/sibyl/ with the production
        # OpenClaw daemon, so the prod auth-state.json is visible from
        # within `_work/sibyl/sibyl`. Without SIBYL_AUDIT_ENFORCE_PROD=1
        # this would block every PR on whatever the production state
        # happens to be, which is host-state leakage into CI. gmk's
        # /etc/sibyl/env sets ENFORCE_PROD=1 so the pre-flight audit on
        # the production box still gates on it.
        enforce_prod = os.environ.get("SIBYL_AUDIT_ENFORCE_PROD") == "1"
        return Finding(
            surface="config/openclaw.json",
            check_id="openclaw_auth_state_not_disabled",
            severity="block_deploy" if enforce_prod else "warn",
            ok=False,
            summary=f"{len(disabled)} auth profile(s) auto-disabled",
            expected="no profiles with disabledUntil set",
            actual=", ".join(f"{d['profile']} (reason={d['reason']})" for d in disabled),
            detail={"disabled": disabled, "auth_state_path": str(auth_state)},
            remediation=(
                "clear stats for disabled profile(s) by zeroing the "
                "usageStats[<profile>] entry, then restart openclaw-gateway"
            ),
        )

    return Finding(
        surface="config/openclaw.json",
        check_id="openclaw_auth_state_not_disabled",
        severity="info",
        ok=True,
        summary="no auth profiles in disabled state",
        actual="all profiles healthy",
    )


# ---------------------------------------------------------------------------
# Config twin collisions
# ---------------------------------------------------------------------------

#: Units whose live config this check resolves. Enumerated rather than globbed
#: so a unit that stops existing is a visible edit, not a silent shrink in
#: coverage.
_LIVE_UNITS = (
    "sibyl-paper-mlb.service",
    "sibyl-paper-nfl.service",
    "sibyl-paper-nhl.service",
    "sibyl-paper-weather.service",
    "sibyl-paper-weather-ensemble.service",
    "sibyl-paper-economics.service",
    "sibyl-paper-equities.service",
    "sibyl-paper-mlb-cohort.service",
    "sibyl-paper-nfl-cohort.service",
    "sibyl-paper-nhl-cohort.service",
    "sibyl-paper-copy-trader.service",
)


def _twin_key(path: Path) -> str:
    """Collapse the separators a reader cannot see the difference between.

    `paper-mlb` and `paper_mlb` are one name to a human skimming a directory and
    two names to the filesystem. Only ExecStart distinguishes them, and it is not
    what anyone reads first.
    """
    return path.stem.replace("-", "_").lower()


def twin_collisions(paths: Iterable[Path]) -> list[tuple[Path, Path]]:
    """Pairs of distinct files whose names differ only by separator or directory.

    Two shapes, both observed on the live host:

    * **Same directory, different separators** — `/etc/sibyl/paper-mlb.toml` and
      `/etc/sibyl/paper_mlb.toml`, whose `bayesian_blend` values are 0.0 and 0.4.
      The live one carries `# ADR-025: leak-era posterior; re-enable only via
      honest re-fit`; its twin silently undoes exactly that.
    * **Same name, different roots** — `/etc/sibyl/paper_equities.toml` and
      `configs/paper_equities.toml`, where only the repo copy is live and the
      stale one flips `exchange` from "paper" to "alpaca". Eight such pairs
      exist; six differ in content.

    Both are the same hazard — a name that resolves to more than one file — so
    both are reported. Output is sorted for a stable failure message.
    """
    seen: dict[str, list[Path]] = {}
    for p in dict.fromkeys(paths):  # de-duplicate, preserve order
        seen.setdefault(_twin_key(p), []).append(p)
    out: list[tuple[Path, Path]] = []
    for group in seen.values():
        ordered = sorted(group, key=str)
        for i, a in enumerate(ordered):
            out.extend((a, b) for b in ordered[i + 1 :])
    return sorted(out, key=lambda pair: (str(pair[0]), str(pair[1])))


#: Every root a live config has been observed to live in. Scanned SYMMETRICALLY:
#: the first version of this check only looked in a live config's OWN directory
#: plus the repo, so it found /etc twins of /etc-live files but missed /etc twins
#: of REPO-live files — which is the larger class (six equities books, economics,
#: futures). Running it against the real host is what exposed that; the unit tests
#: could not, because they supply the candidate list directly.
_CONFIG_ROOTS = (Path("/etc/sibyl"), Path("configs"))


def _candidate_paths() -> list[Path]:
    """Live config paths, plus every twin-named file in ANY known root.

    Resolving the LIVE path from ExecStart and scanning outward from it is the
    point: a twin is only dangerous relative to a file something actually reads.
    A bare glob of /etc/sibyl would also flag retired experiments that happen to
    be near-namesakes, which is noise.
    """
    from sibyl.auditing.checks.models import _live_config_path

    live = [p for u in _LIVE_UNITS if (p := _live_config_path(u)) is not None]
    candidates: list[Path] = []
    for path in live:
        candidates.append(path)
        key = _twin_key(path)
        for root in (*_CONFIG_ROOTS, path.parent):
            if not root.is_dir():
                continue
            for sibling in sorted(root.glob("*.toml")):
                if _twin_key(sibling) == key and sibling.resolve() != path.resolve():
                    candidates.append(sibling)
    return candidates


@register_check(
    surface="config/live-config-twins",
    check_id="config_twin_collision",
    description=(
        "No live config may have a twin — a file whose name differs only by "
        "hyphen/underscore, or the same name under a second root. Only ExecStart "
        "distinguishes them, and reading the wrong one produced a false "
        "fleet-wide claim on 2026-09-01 and nearly a false revocation-safety "
        "conclusion on 2026-08-08."
    ),
)
def check_config_twin_collision() -> Finding:
    candidates = _candidate_paths()
    if not candidates:
        return Finding(
            surface="config/live-config-twins",
            check_id="config_twin_collision",
            severity="info",
            ok=True,
            summary="no live config paths resolved (expected off gmk)",
            expected="each audited unit resolves a --config path",
            actual="none resolved",
        )

    collisions = twin_collisions(candidates)
    if not collisions:
        return Finding(
            surface="config/live-config-twins",
            check_id="config_twin_collision",
            severity="info",
            ok=True,
            summary=f"{len(candidates)} live config path(s), no twins",
            expected="every config name resolves to exactly one file",
            actual="it does",
        )

    pairs = [
        {
            "a": str(a),
            "b": str(b),
            "identical": _same_bytes(a, b),
        }
        for a, b in collisions
    ]
    differing = sum(1 for pair in pairs if not pair["identical"])
    return Finding(
        surface="config/live-config-twins",
        check_id="config_twin_collision",
        # block_deploy only when the twins DIFFER: identical twins are untidy,
        # but a differing twin silently changes behaviour if the wrong one is
        # read or copied — which is exactly what happened.
        severity="block_deploy" if differing else "warn",
        ok=False,
        summary=(
            f"{len(collisions)} twin collision(s), {differing} with DIFFERENT "
            "content — a config name that resolves to more than one file"
        ),
        expected="every live config name resolves to exactly one file",
        actual="; ".join(
            f"{pair['a']} vs {pair['b']} "
            f"({'identical' if pair['identical'] else 'DIFFERENT CONTENT'})"
            for pair in pairs
        ),
        detail={"pairs": pairs},
        remediation=(
            "Delete or rename the twin that no ExecStart names. Diff it first — "
            "the orphan may hold an intended-but-never-deployed change."
        ),
    )


def _same_bytes(a: Path, b: Path) -> bool:
    try:
        return a.read_bytes() == b.read_bytes()
    except OSError:
        return False
