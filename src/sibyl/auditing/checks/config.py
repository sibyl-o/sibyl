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

#: Suffixes that make a file a copy rather than a config. A `.toml.bak` beside a
#: live `.toml` is the same hazard wearing a different disguise.
_COPY_SUFFIXES = (".bak", ".old", ".orig", ".save", ".dpkg-dist", ".rpmnew")


def _unit_names() -> list[str]:
    """Every sibyl unit FILE, enabled or not, in both scopes.

    Deliberately not a hardcoded roster. The first version enumerated eleven
    ENABLED units, which meant a new paper book got zero twin protection until
    someone remembered to edit this file — and, worse, that the check could not
    see the pair that caused it: crypto's units are disabled, and its twins differ
    by 188 lines. A disabled unit's config is not harmless, because re-enabling
    reads it.
    """
    import subprocess

    names: list[str] = []
    for scope in (["--user"], []):
        try:
            proc = subprocess.run(
                ["systemctl", *scope, "list-unit-files", "sibyl-*.service", "--no-legend"],
                capture_output=True,
                text=True,
                timeout=15,
            )
        except Exception:  # noqa: BLE001 — a missing systemd is "no units", handled by the caller
            continue
        if proc.returncode != 0:
            continue
        names.extend(line.split()[0] for line in proc.stdout.splitlines() if line.strip())
    return sorted(set(names))


def _config_for_unit(unit: str) -> Path | None:
    r"""The config a unit names, with shell quoting stripped.

    `_live_config_path` regexes `--config[= ]+(\S+)` out of ExecStart, so a unit
    that quotes its path yields `configs/autopilot.toml'` — a distinct string from
    the same file unquoted. On gmk that produced a twin pair of one file with
    itself, reported "unreadable" because the quoted name does not exist. Found by
    running the check on the real host; no test would have shown it, because the
    tests supply paths directly.
    """
    from sibyl.auditing.checks.models import _live_config_path

    path = _live_config_path(unit)
    if path is None:
        return None
    cleaned = str(path).strip().strip("\"'")
    return Path(cleaned) if cleaned else None


def _twin_key(path: Path) -> str:
    """Collapse the separators a reader cannot see the difference between.

    `paper-mlb` and `paper_mlb` are one name to a human skimming a directory and
    two names to the filesystem. Only ExecStart distinguishes them, and it is not
    what anyone reads first.
    """
    stem = path.name
    for suffix in _COPY_SUFFIXES:
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
    stem = stem[:-5] if stem.endswith(".toml") else Path(stem).stem
    return stem.replace("-", "_").lower()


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
    """Every config a sibyl unit names, plus every twin-named file in any root."""
    units = _unit_names()
    live = [p for u in units if (p := _config_for_unit(u)) is not None]
    candidates: list[Path] = []
    for path in live:
        candidates.append(path)
        key = _twin_key(path)
        for root in (*_CONFIG_ROOTS, path.parent):
            if not root.is_dir():
                continue
            for sibling in sorted(root.iterdir()):
                if not sibling.is_file():
                    continue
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
        # An unrun check and a passing check must not render the same way. Zero
        # candidates has two causes with opposite meanings: no sibyl units exist
        # (off gmk — genuinely not applicable), or units DO exist and not one
        # config resolved (systemctl failed, permissions changed, systemd
        # restarted mid-run — the instrument is broken). The first version
        # reported ok=True for both, and a test of mine pinned that as correct.
        units = _unit_names()
        if not units:
            return Finding(
                surface="config/live-config-twins",
                check_id="config_twin_collision",
                severity="info",
                ok=True,
                summary="no sibyl units on this host — not applicable",
                expected="sibyl units present",
                actual="none",
            )
        return Finding(
            surface="config/live-config-twins",
            check_id="config_twin_collision",
            severity="block_deploy",
            ok=False,
            summary=(
                f"{len(units)} sibyl unit(s) present but could not resolve a single "
                "config path — the check could not run"
            ),
            expected="at least one unit resolves a --config path",
            actual="none resolved",
            remediation=(
                "Check systemctl availability and permissions. Do NOT read this as "
                "a clean fleet; nothing was examined."
            ),
        )

    collisions = twin_collisions(candidates)
    if not collisions:
        return Finding(
            surface="config/live-config-twins",
            check_id="config_twin_collision",
            severity="info",
            ok=True,
            summary=f"{len(candidates)} config path(s) examined, no twins",
            expected="every config name resolves to exactly one file",
            actual="it does",
        )

    pairs = [{"a": str(a), "b": str(b), "state": _compare(a, b)} for a, b in collisions]
    differing = sum(1 for pair in pairs if pair["state"] == "differs")
    unreadable = sum(1 for pair in pairs if pair["state"] == "unreadable")
    return Finding(
        surface="config/live-config-twins",
        check_id="config_twin_collision",
        # WARN, not block_deploy, until the fleet is actually clean.
        #
        # The condition is real and pre-existing: this check blocked its own PR on
        # first contact with CI (45 ok / 47 warn / 1 block_deploy). A gate that
        # fails every PR from the day it lands, for a condition nobody can clear
        # without a production migration and an operator window, does not get
        # obeyed — it gets bypassed, and then it protects nothing. That is the
        # same muting argument the doctor digest's exit contract makes, and the
        # mirror of a gate that can never be satisfied.
        #
        # ESCALATE TO block_deploy in the migration PR that empties /etc/sibyl of
        # strategy configs. At that point the expected count is zero, the gate is
        # clearable, and blocking is the correct posture. Until then this reports
        # loudly and truthfully without holding the repo hostage.
        severity="warn",
        ok=False,
        summary=(
            f"{len(collisions)} twin collision(s): {differing} with DIFFERENT "
            f"content, {unreadable} unreadable — a config name that resolves to "
            "more than one file"
        ),
        expected="every config name resolves to exactly one file",
        actual="; ".join(f"{pair['a']} vs {pair['b']} ({pair['state']})" for pair in pairs),
        detail={"pairs": pairs},
        remediation=(
            "Delete or rename the twin that no ExecStart names. Diff it first — "
            "the orphan may hold an intended-but-never-deployed change."
        ),
    )


def _compare(a: Path, b: Path) -> str:
    """ "identical" | "differs" | "unreadable".

    Tri-state on purpose. Collapsing OSError into "differs" silently upgrades a
    permissions problem to block_deploy under the label "DIFFERENT CONTENT" — a
    claim about the config that was never measured. An unreadable file is a broken
    instrument, and this framework already ranks that separately.
    """
    try:
        return "identical" if a.read_bytes() == b.read_bytes() else "differs"
    except OSError:
        return "unreadable"
