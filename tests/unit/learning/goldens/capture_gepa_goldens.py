"""One-shot golden capture for the GEPA stage-A prompt-hoist refactor.

Run BEFORE the refactor to freeze the current rendered prompts, and never
again: the goldens are the byte-identity proof that the hoist changed
nothing. Inputs here MUST match tests/unit/learning/test_gepa_prompt_goldens.py.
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
    (HERE / "ksi_prompt_no_playbooks.golden.txt").write_text(sub._build_prompt(KSI_PACKET))
    (HERE / "ksi_prompt_with_playbook.golden.txt").write_text(
        sub._build_prompt(KSI_PACKET, [KSI_PLAYBOOK])
    )

    spec = importlib.util.spec_from_file_location(
        "playbook_synthesis", REPO / "scripts" / "playbook_synthesis.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    (HERE / "distill_prompt.golden.txt").write_text(
        module._build_prompt("kill_switch", "sig:test", DISTILL_MEMBERS)
    )
    print("goldens captured")


if __name__ == "__main__":
    main()
