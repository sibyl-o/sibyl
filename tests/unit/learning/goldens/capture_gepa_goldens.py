"""One-shot golden capture for the GEPA stage-A prompt-hoist refactor.

PROVENANCE: captured 2026-08-06 against pre-refactor sources at
main @ 0767b939 (the gepa-hoist worktree base, before any source edit).
The goldens are the byte-identity proof that the hoist changed nothing.

Recapture policy (panel #1731): only when a prompt change is DELIBERATE
(e.g. an accepted stage-B GEPA mutation) — re-run this script on the
mutated tree and review the golden diff like any code change. Running it
casually against a modified tree turns the pins into a tautology.
Inputs MUST come from gepa_golden_fixtures (shared with the pin tests).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[3]
sys.path.insert(0, str(REPO / "src"))

from gepa_golden_fixtures import (  # noqa: E402
    DISTILL_MEMBERS,
    KSI_PACKET,
    KSI_PLAYBOOK,
    make_subscriber,
)


def main() -> None:
    sub, _tmp = make_subscriber()
    (HERE / "ksi_prompt_no_playbooks.golden.txt").write_text(
        sub._build_prompt(KSI_PACKET), encoding="utf-8"
    )
    (HERE / "ksi_prompt_with_playbook.golden.txt").write_text(
        sub._build_prompt(KSI_PACKET, [KSI_PLAYBOOK]), encoding="utf-8"
    )

    spec = importlib.util.spec_from_file_location(
        "playbook_synthesis", REPO / "scripts" / "playbook_synthesis.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    (HERE / "distill_prompt.golden.txt").write_text(
        module._build_prompt("kill_switch", "sig:test", DISTILL_MEMBERS), encoding="utf-8"
    )
    print("goldens captured")


if __name__ == "__main__":
    main()
