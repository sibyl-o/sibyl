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
    """Goldens were captured from PRE-refactor code (main @ 0767b939) by
    goldens/capture_gepa_goldens.py. An ACCEPTED GEPA mutation is SUPPOSED
    to redden these pins: recapture deliberately (re-run the capture script
    on the mutated tree) and review the golden diff — never regenerate
    automatically (panel #1731, Kimi M3 / OpenAI)."""

    def test_ksi_prompt_no_playbooks_matches_golden(self, sub) -> None:
        golden = (_GOLDENS / "ksi_prompt_no_playbooks.golden.txt").read_text(encoding="utf-8")
        # Right-branch proof: this golden must be the WITHOUT-playbooks
        # rendering, or the pin pins the wrong bytes forever (Kimi M1).
        assert "# Prior playbooks" not in golden
        assert sub._build_prompt(KSI_PACKET) == golden

    def test_ksi_prompt_with_playbook_matches_golden(self, sub) -> None:
        golden = (_GOLDENS / "ksi_prompt_with_playbook.golden.txt").read_text(encoding="utf-8")
        assert "# Prior playbooks" in golden
        assert KSI_PLAYBOOK["title"] in golden
        assert sub._build_prompt(KSI_PACKET, [KSI_PLAYBOOK]) == golden

    def test_distill_prompt_matches_golden(self, syn) -> None:
        golden = (_GOLDENS / "distill_prompt.golden.txt").read_text(encoding="utf-8")
        assert "sig:test" in golden
        assert f"Below are {len(DISTILL_MEMBERS)} past trajectories" in golden
        assert syn._build_prompt("kill_switch", "sig:test", DISTILL_MEMBERS) == golden


# The exact placeholder multiset each template must carry. The stage-B
# mutation gate enforces this same contract before scoring a candidate —
# a DROPPED placeholder renders silently (.format() ignores unused kwargs,
# so e.g. losing {packet_json} ships an investigator prompt with no packet),
# while an ADDED/renamed one raises KeyError in a production daemon
# (panel #1731 consensus finding, 5/7 legs).
_TEMPLATE_CONTRACTS = {
    "INVESTIGATION_PROMPT_TEMPLATE": frozenset(
        {"risk_rules", "kalshi_rules", "playbook_section", "packet_json"}
    ),
    "PLAYBOOK_SECTION_TEMPLATE": frozenset({"rendered"}),
    "DISTILL_PROMPT_TEMPLATE": frozenset(
        {"n_members", "trigger_kind", "signature", "trajectories_json"}
    ),
}


class TestTemplateContracts:
    """Field-set equality BOTH directions + sentinel render per template."""

    def _check(self, template: str, required: frozenset[str]) -> None:
        import string

        fields = {
            name.split(".")[0].split("[")[0]
            for _, name, _, _ in string.Formatter().parse(template)
            if name
        }
        assert fields == required, (sorted(required - fields), sorted(fields - required))
        sentinels = {k: f"<<{k}>>" for k in required}
        rendered = template.format(**sentinels)
        for s in sentinels.values():
            assert s in rendered

    def test_ksi_templates(self) -> None:
        from sibyl.learning import kill_switch_investigator as ksi

        self._check(
            ksi.INVESTIGATION_PROMPT_TEMPLATE,
            _TEMPLATE_CONTRACTS["INVESTIGATION_PROMPT_TEMPLATE"],
        )
        self._check(ksi.PLAYBOOK_SECTION_TEMPLATE, _TEMPLATE_CONTRACTS["PLAYBOOK_SECTION_TEMPLATE"])

    def test_distill_template(self, syn) -> None:
        self._check(syn.DISTILL_PROMPT_TEMPLATE, _TEMPLATE_CONTRACTS["DISTILL_PROMPT_TEMPLATE"])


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
