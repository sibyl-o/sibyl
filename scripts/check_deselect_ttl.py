#!/usr/bin/env python3
"""Lint: every CI integration-test --ignore= entry has a non-expired TTL.

Background: the 2026-05-16 CI hardening sprint landed integration tests
in CI with a 10-file deselect list. Each was supposed to be a "fix
later" follow-up, but the open-ended format made re-audit tedious —
operators couldn't remember which entries were still load-bearing vs.
which had silently been forgotten.

This script reads `.github/deselect-ttls.yaml` and refuses to pass if:
  - any entry lacks `ttl:` (YYYY-MM-DD)
  - any entry lacks `reason:`
  - any TTL is in the past

CI workflow (`.github/workflows/ci.yml` integration step) uses
`scripts/render_deselect_ignores.sh` to read the SAME file and
generate the `--ignore=` args, so source-of-truth stays singular.

Tier-2 audit follow-up (2026-05-21).
"""

from __future__ import annotations

import sys
from datetime import date, datetime
from pathlib import Path

try:
    import yaml
except ImportError:
    print(
        "check-deselect-ttl: PyYAML not installed; skipping (degrade gracefully)",
        file=sys.stderr,
    )
    sys.exit(0)


def main(argv: list[str]) -> int:
    repo_root = Path(__file__).resolve().parent.parent
    config_path = repo_root / ".github" / "deselect-ttls.yaml"
    if not config_path.is_file():
        print(f"check-deselect-ttl: {config_path} not found — nothing to enforce")
        return 0

    try:
        data = yaml.safe_load(config_path.read_text())
    except yaml.YAMLError as exc:
        print(f"check-deselect-ttl: YAML parse error in {config_path}: {exc}", file=sys.stderr)
        return 2

    ignores = (data or {}).get("ignores", [])
    if not isinstance(ignores, list):
        print(f"check-deselect-ttl: {config_path}.ignores must be a list", file=sys.stderr)
        return 2

    if not ignores:
        print("check-deselect-ttl: no deferred ignores — clean ✓")
        return 0

    today = date.today()
    violations: list[str] = []
    for i, entry in enumerate(ignores):
        if not isinstance(entry, dict):
            violations.append(f"ignores[{i}]: must be a mapping, got {type(entry).__name__}")
            continue
        path = entry.get("path")
        ttl_raw = entry.get("ttl")
        reason = entry.get("reason")
        if not path:
            violations.append(f"ignores[{i}]: missing `path`")
            continue
        if not reason or not str(reason).strip():
            violations.append(f"ignores[{i}] ({path}): missing or empty `reason`")
        if not ttl_raw:
            violations.append(f"ignores[{i}] ({path}): missing `ttl` (YYYY-MM-DD)")
            continue
        # Accept both `YYYY-MM-DD` strings and YAML-native date objects.
        if isinstance(ttl_raw, date):
            ttl_date = ttl_raw
        else:
            try:
                ttl_date = datetime.strptime(str(ttl_raw).strip(), "%Y-%m-%d").date()
            except ValueError:
                violations.append(
                    f"ignores[{i}] ({path}): ttl `{ttl_raw}` not parseable as YYYY-MM-DD"
                )
                continue
        if ttl_date < today:
            days_past = (today - ttl_date).days
            violations.append(
                f"ignores[{i}] ({path}): TTL {ttl_date.isoformat()} is "
                f"{days_past}d past today ({today.isoformat()}). "
                "Either fix the underlying issue + delete the entry, or "
                "bump TTL with a fresh reason."
            )

    if violations:
        print("check-deselect-ttl: violations:", file=sys.stderr)
        for v in violations:
            print(f"  {v}", file=sys.stderr)
        return 1

    upcoming = sorted(
        (
            (
                e.get("ttl")
                if isinstance(e.get("ttl"), date)
                else datetime.strptime(str(e["ttl"]), "%Y-%m-%d").date(),
                e["path"],
            )
            for e in ignores
        ),
        key=lambda t: t[0],
    )
    print(f"check-deselect-ttl: {len(ignores)} deferred ignore(s) — all TTLs valid ✓")
    for ttl, path in upcoming[:5]:
        days_left = (ttl - today).days
        marker = "🟢" if days_left > 30 else "🟡" if days_left > 7 else "🔴"
        print(f"  {marker} {ttl.isoformat()} ({days_left}d left): {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
