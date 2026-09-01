#!/usr/bin/env python
"""RSI launch preflight — the verdict-annotation touchpoint (design §7).

Run BEFORE any research launch command (the A7/A8 collection driver, a
future canary, or any successor launch tooling): prints
:func:`sibyl.monitoring.verdict_shepherd.pending_summary`'s one-line
projection of unadjudicated RSI verdicts, so an operator never launches
past one blind.

**Read-only, fail-open, and unconditional.** On ANY error — a corrupt
ledger (`pending_summary`'s own docstring: "It MAY raise... being
fail-open is the CALLER's contract", and this script is that caller), a
missing store, or even a failure importing
``sibyl.monitoring.verdict_shepherd`` itself — this prints the literal
"verdict annotation unavailable" and returns 0. Nothing here may ever
become a reason a launch cannot run, so the import lives INSIDE
:func:`main`'s ``try`` rather than at module top level.

``scripts/rsi_a7_collect.py`` — the sha-frozen A7/A8 collection driver
whose own ``driver_sha256`` feeds a supersession refusal — is untouched
by this file and does not import it; this is a separate, standalone
precondition an operator runs by hand (or wires into a launch wrapper)
ahead of it, never a dependency of the driver's own launch gate.

Usage::

    python scripts/rsi_launch_preflight.py
"""

from __future__ import annotations

import sys
from pathlib import Path

#: `data/verdict_ledger`, matching `sibyl.cli.monitor_cli.verdict_shepherd`'s
#: own `--store-dir` default — resolved from THIS file's location (not the
#: caller's cwd) so the preflight gives the same answer regardless of where
#: an operator happens to invoke it from.
DEFAULT_STORE = Path(__file__).resolve().parents[1] / "data" / "verdict_ledger"


def main() -> int:
    try:
        from sibyl.monitoring.verdict_shepherd import pending_summary

        line = pending_summary(store_dir=DEFAULT_STORE)
        print(line or "no unadjudicated verdicts")
    except Exception:  # noqa: BLE001 — fail-open by design (§7): a launch
        # preflight must never itself become a reason a launch cannot run.
        print("verdict annotation unavailable")
    return 0


if __name__ == "__main__":
    sys.exit(main())
