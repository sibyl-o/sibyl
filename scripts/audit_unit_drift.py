#!/usr/bin/env python3
"""Audit user-scope vs system-scope sibyl unit installs on this host.

Companion to scripts/check_unit_drift.sh — that script catches drift
between the repo and a SINGLE scope. This script catches drift
between USER scope and SYSTEM scope of the same unit name. The
2026-05-21 audit found 30 services enabled at BOTH scopes (literally
firing twice — two copies of each paper trader, dashboard, ingest
job, etc.).

Output JSON at data/unit_scope_audit.json with five buckets:

  - double_fire:        BOTH enabled (RISKY — operator must triage)
  - canonicalize_user:  only user enabled; system disabled (move to
                        deploy/systemd-user/)
  - user_only_orphan:   user enabled, no system file (move to
                        deploy/systemd-user/)
  - safe_remove:        user disabled, system canonical (rm user)
  - both_disabled:      neither enabled (rm user)

Used by ``docs/runbooks/unit-drift-cleanup.md``. Tier-2 audit
follow-up (2026-05-21).
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

USER_DIR = Path("/home/sibyl/.config/systemd/user")
SYS_DIR = Path("/etc/systemd/system")


def _query(cmd: list[str]) -> str:
    return subprocess.run(cmd, capture_output=True, text=True).stdout.strip()


def _state(scope: str, name: str, kind: str) -> str:
    """Return systemctl is-enabled or is-active for the given scope."""
    arg = f"is-{kind}"
    args = ["systemctl", "--user", arg, name] if scope == "user" else ["systemctl", arg, name]
    return _query(args) or "n/a"


def categorize() -> dict[str, list[dict[str, str]]]:
    if not USER_DIR.is_dir():
        return {
            "_error": [{"reason": f"USER_DIR not found: {USER_DIR}"}],
            "double_fire": [],
            "canonicalize_user": [],
            "user_only_orphan": [],
            "safe_remove": [],
            "both_disabled": [],
        }

    user_units = sorted(USER_DIR.glob("sibyl-*.service"))
    user_units += sorted(USER_DIR.glob("sibyl-*.timer"))

    buckets: dict[str, list[dict[str, str]]] = {
        "double_fire": [],
        "canonicalize_user": [],
        "user_only_orphan": [],
        "safe_remove": [],
        "both_disabled": [],
    }

    for unit in user_units:
        name = unit.name
        u_en = _state("user", name, "enabled")
        u_ac = _state("user", name, "active")
        sys_path = SYS_DIR / name
        if not sys_path.exists():
            if u_en == "enabled":
                buckets["user_only_orphan"].append({"name": name, "user_en": u_en, "user_ac": u_ac})
            continue
        s_en = _state("sys", name, "enabled")
        s_ac = _state("sys", name, "active")
        entry = {
            "name": name,
            "user_en": u_en,
            "user_ac": u_ac,
            "sys_en": s_en,
            "sys_ac": s_ac,
        }
        if u_en == "enabled" and s_en == "enabled":
            buckets["double_fire"].append(entry)
        elif u_en == "enabled" and s_en != "enabled":
            buckets["canonicalize_user"].append(entry)
        elif u_en != "enabled" and s_en == "enabled":
            buckets["safe_remove"].append(entry)
        else:
            buckets["both_disabled"].append(entry)
    return buckets


def main() -> int:
    repo_root = Path("/home/sibyl/sibyl")
    if not repo_root.is_dir():
        # Mac dev path — write output next to the script's repo location.
        repo_root = Path(__file__).resolve().parent.parent
    out_dir = repo_root / "data"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "unit_scope_audit.json"

    buckets = categorize()
    summary = {k: len(v) for k, v in buckets.items() if not k.startswith("_")}
    payload = {
        "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "summary": summary,
        "buckets": buckets,
    }
    out_path.write_text(json.dumps(payload, indent=2))

    print(f"unit-scope-audit: wrote {out_path}", file=sys.stderr)
    for k, v in summary.items():
        marker = "🔴" if k == "double_fire" and v > 0 else "🟢" if v == 0 else "🟡"
        print(f"  {marker} {k}: {v}", file=sys.stderr)
    if summary.get("double_fire", 0) > 0:
        print(
            "\n🔴 double_fire is non-empty — units running TWICE. "
            "See docs/runbooks/unit-drift-cleanup.md for the triage procedure.",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
