"""GEPA stage-A byte-identity pins + artifact discoverability.

The prompt-hoist refactor (module-level template constants for the KSI
investigation prompt and the playbook distillation prompt) must be a PURE
refactor: rendered prompts stay byte-identical to the pre-hoist goldens
captured by goldens/capture_gepa_goldens.py. The discoverability tests
prove StringConstantsArtifact can actually target the new constants —
the whole point of the hoist (stage B builds the reward bundles on top).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_GOLDENS = Path(__file__).resolve().parent / "goldens"
_REPO = Path(__file__).resolve().parents[3]

sys.path.insert(0, str(_GOLDENS))
from gepa_golden_fixtures import (  # noqa: E402
    DISTILL_MEMBERS,
    KSI_PACKET,
    KSI_PLAYBOOK,
    make_subscriber,
)


@pytest.fixture(scope="module")
def sub():
    subscriber, tmp = make_subscriber()
    yield subscriber
    tmp.cleanup()


@pytest.fixture(scope="module")
def syn():
    spec = importlib.util.spec_from_file_location(
        "playbook_synthesis_goldens", _REPO / "scripts" / "playbook_synthesis.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestByteIdentityPins:
    def test_ksi_prompt_no_playbooks_matches_golden(self, sub) -> None:
        golden = (_GOLDENS / "ksi_prompt_no_playbooks.golden.txt").read_text()
        assert sub._build_prompt(KSI_PACKET) == golden

    def test_ksi_prompt_with_playbook_matches_golden(self, sub) -> None:
        golden = (_GOLDENS / "ksi_prompt_with_playbook.golden.txt").read_text()
        assert sub._build_prompt(KSI_PACKET, [KSI_PLAYBOOK]) == golden

    def test_distill_prompt_matches_golden(self, syn) -> None:
        golden = (_GOLDENS / "distill_prompt.golden.txt").read_text()
        assert syn._build_prompt("kill_switch", "sig:test", DISTILL_MEMBERS) == golden


class TestArtifactDiscoverability:
    """StringConstantsArtifact must locate each hoisted template constant."""

    def _located(self, module_path: Path, names: list[str]) -> None:
        from sibyl.optim.artifact import StringConstantsArtifact

        artifact = StringConstantsArtifact(
            key="gepa-stage-a-test",
            file_path=module_path,
            repo_dir=_REPO,
            symbols=tuple(names),
        )
        values = artifact.read()
        for name in names:
            assert name in values, f"{name} not located in {module_path.name}"
            assert isinstance(values[name], str) and values[name].strip()

    def test_ksi_constants_discoverable(self) -> None:
        self._located(
            _REPO / "src" / "sibyl" / "learning" / "kill_switch_investigator.py",
            ["INVESTIGATION_PROMPT_TEMPLATE", "PLAYBOOK_SECTION_TEMPLATE"],
        )

    def test_distill_constant_discoverable(self) -> None:
        self._located(
            _REPO / "scripts" / "playbook_synthesis.py",
            ["DISTILL_PROMPT_TEMPLATE"],
        )
