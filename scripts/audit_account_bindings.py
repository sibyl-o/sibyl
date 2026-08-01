#!/usr/bin/env python3
"""Ask the BROKER which account each engine is authenticated to.

The external oracle. Every other check in this system reads the system's own
state — its ledger, its checkpoints, its config — so when they are all wrong
together, they agree. On 2026-07-29 a shutdown flatten placed real sell orders
against a different strategy's equity book and nothing objected. On 2026-07-30
``sibyl-dx-paper-covered-call`` was found running on the wrong broker account
for over a day: the isolating drop-in had been installed on a dormant twin of
the unit while the live copy had none. Config inspection said the drop-in
existed; only asking the broker "whose account is this?" disagreed.

WHAT IT DOES

  1. Reads each unit's resolved ``EnvironmentFiles`` from systemd (both scopes).
  2. Determines which env file actually wins — systemd applies them in order and
     a later assignment overwrites, so the LAST file declaring credentials is
     the one that decides. That rule is why the drop-in works on the live unit
     and is a silent no-op on a dormant one.
  3. Asks the broker, once per distinct env file, which account those
     credentials belong to.
  4. Compares against the declared manifest and reports divergence.

Credential VALUES are never printed. Account ids are, because they are
identifiers rather than secrets and the finding is unreadable without them.

TRUST BOUNDARY: needs the live env files, so it runs on the box only — never in
a PR-authored job. Read-only against the broker: it fetches account identity and
places no orders.

Exit codes:
  0  every audited unit is on its declared account
  1  at least one divergence (including "could not verify" — see below)
  2  the manifest is missing or unreadable

"Could not verify" counts as FAILURE, deliberately. This whole codebase has a
recurring defect where an unchecked thing renders as a checked-and-fine thing;
an oracle that reported success for a binding it never confirmed would be the
same bug in the one place built to catch it.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

from sibyl.monitoring.account_binding import (
    UnitBinding,
    audit,
    effective_env_file,
    parse_environment_files_value,
)
from sibyl.security.secret_canary import load_env_file

_REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MANIFEST = _REPO_ROOT / "configs" / "broker_account_manifest.json"
ACCOUNT_KEY = "ALPACA_API_KEY"
SECRET_KEY = "ALPACA_API_SECRET"
DEFAULT_BASE_URL = "https://paper-api.alpaca.markets"


def _systemctl(scope: str, *args: str) -> str:
    cmd = ["systemctl"] + (["--user"] if scope == "user" else []) + list(args)
    try:
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=30, check=False
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


# The dx-engine unit family this oracle owns. Deliberately NARROWER than
# `sibyl-*`: Festina-family units legitimately read /etc/sibyl/env, which
# carries Alpaca credentials for equities paper, so a repo-wide sweep would
# flood UNDECLARED_UNIT with units that are out of scope by design (see the
# manifest note). A new ENGINE family must be added here as well as to the
# manifest — the glob is the discovery surface, the manifest is the expectation.
_FLEET_GLOBS = ("sibyl-strat@*", "sibyl-dx-*", "sibyl-options-proxy*")


def discover_fleet_units(scope: str) -> list[str]:
    """dx-family units systemd has LOADED in this scope, regardless of manifest.

    Discovery must not be manifest-keyed alone: a new engine nobody manifested
    would otherwise be invisible to the oracle, and UNDECLARED_UNIT — the
    finding that exists precisely for that case — could never fire (panel
    round, 2026-08-01: the covered-call class of drift is only caught for
    units the auditor already knows about unless discovery is independent).
    """
    raw = _systemctl(scope, "list-units", "--all", *_FLEET_GLOBS, "--no-legend", "--plain")
    units: list[str] = []
    for line in raw.splitlines():
        cols = line.split()
        if cols and cols[0].endswith(".service"):
            units.append(cols[0])
    return units


def collect_bindings(units: list[str], scope: str) -> list[UnitBinding]:
    """Resolve each unit's EnvironmentFiles, active and enabled state."""
    out: list[UnitBinding] = []
    for unit in units:
        raw = _systemctl(scope, "show", unit, "-p", "EnvironmentFiles", "--value")
        files = parse_environment_files_value(raw)
        out.append(
            UnitBinding(
                unit=unit,
                scope=scope,
                env_files=files,
                active=_systemctl(scope, "is-active", unit) == "active",
                enabled=_systemctl(scope, "is-enabled", unit) == "enabled",
            )
        )
    return out


def broker_account_id(env_path: str, *, base_url: str) -> str | None:
    """Ask the broker whose account these credentials are. None if it cannot say.

    Returns the account_number, which is the human-meaningful identifier used in
    the manifest. Never logs or returns a credential.
    """
    env = load_env_file(Path(env_path))
    key, secret = env.get(ACCOUNT_KEY), env.get(SECRET_KEY)
    if not key or not secret:
        return None
    req = urllib.request.Request(  # noqa: S310 - fixed https broker endpoint
        f"{base_url}/v2/account",
        headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
            return json.loads(resp.read()).get("account_number")
    except (urllib.error.URLError, OSError, ValueError, KeyError):
        # Deliberately NOT distinguished from "no credentials": both mean the
        # oracle could not establish identity, and audit() renders that as
        # UNRESOLVED_ACCOUNT — a failure, not a pass.
        return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    ap.add_argument(
        "--base-url",
        default=os.environ.get("SIBYL_BROKER_BASE_URL", DEFAULT_BASE_URL),
        help="broker API root (paper by default; never defaults to live)",
    )
    ap.add_argument(
        "--all-units",
        action="store_true",
        help="audit dormant units too (default: only active or enabled)",
    )
    ap.add_argument("--json", action="store_true", help="machine-readable findings")
    args = ap.parse_args(argv)

    if not args.manifest.is_file():
        print(f"account-binding: FAIL — manifest not found: {args.manifest}", file=sys.stderr)
        return 2
    try:
        manifest: dict[str, str] = json.loads(args.manifest.read_text())["expected_account_by_unit"]
    except (ValueError, KeyError) as exc:
        print(f"account-binding: FAIL — unreadable manifest: {exc}", file=sys.stderr)
        return 2

    bindings: list[UnitBinding] = []
    for scope in ("system", "user"):
        # UNION of the manifest's expectations and systemd's own loaded fleet:
        # manifest-only keys that resolve in this scope (a typo'd key simply
        # does not resolve and is skipped — but its real unit is still swept by
        # the glob), plus every loaded dx-family unit whether manifested or not
        # (so UNDECLARED_UNIT is reachable, not dead code).
        manifested = [u for u in manifest if _systemctl(scope, "cat", u)]
        units = sorted(set(manifested) | set(discover_fleet_units(scope)))
        bindings += collect_bindings(units, scope)

    declares: dict[str, bool] = {}
    for b in bindings:
        for path in b.env_files:
            if path not in declares:
                declares[path] = bool(load_env_file(Path(path)).get(ACCOUNT_KEY))

    # Query the broker ONCE per env file that actually decides an account.
    deciding = {w for b in bindings if (w := effective_env_file(b.env_files, declares)) is not None}
    accounts = {
        p: a for p in sorted(deciding) if (a := broker_account_id(p, base_url=args.base_url))
    }

    findings = audit(
        bindings,
        expected_account_by_unit=manifest,
        account_by_env_file=accounts,
        declares_credentials=declares,
        running_only=not args.all_units,
    )

    if args.json:
        print(json.dumps([f.__dict__ for f in findings], indent=2))
    elif not findings:
        print(
            f"account-binding: OK — {len(bindings)} unit(s) across "
            f"{len(accounts)} broker account(s), all on their declared account"
        )
    else:
        print(f"account-binding: FAIL — {len(findings)} divergence(s):")
        for f in findings:
            print(f"  {f}")
        print("\n  A unit on the wrong account can place orders against another strategy's book.")

    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
