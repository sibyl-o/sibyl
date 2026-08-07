"""Unit tests for the GEPA prompt mutation gate (offline — no LLM, no PG).

The gate is the load-bearing safety piece (panel #1731, 5/7 legs): a mutated
template is placeholder-validated BEFORE any candidate is scored. These tests
pin the rejection behaviour in both directions (dropped renders silently, added
raises KeyError in production), the traversal/spec/conversion bans, the
adversarial-brace render, and the artifact write-path round-trip.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from sibyl.learning import kill_switch_investigator as ksi
from sibyl.optim.artifact import StringConstantsArtifact
from sibyl.optim.rewards._mutation_gate import (
    TEMPLATE_CONTRACTS,
    gate_templates,
    validate_template,
)
from sibyl.optim.rewards.playbook_distill_prompt import _load_synthesis

_REPO = Path(__file__).resolve().parents[4]


def _c(name: str):
    return TEMPLATE_CONTRACTS[name]


def _distill_template() -> str:
    return _load_synthesis(_REPO).DISTILL_PROMPT_TEMPLATE


# ── single source of truth ─────────────────────────────────────────────


def _stage_a_contracts() -> dict[str, frozenset[str]]:
    """Read stage-A ``_TEMPLATE_CONTRACTS`` WITHOUT importing the test module.

    Importing ``test_gepa_prompt_goldens`` runs its module-level
    ``sys.path.insert`` + golden-fixture import; we only want the literal, so
    eval just the RHS of the ``_TEMPLATE_CONTRACTS`` assignment.
    """
    src = (_REPO / "tests" / "unit" / "learning" / "test_gepa_prompt_goldens.py").read_text()
    tree = ast.parse(src)
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "_TEMPLATE_CONTRACTS" for t in node.targets
        ):
            # RHS is a literal dict of frozenset literals (not user input); eval
            # it with only `frozenset` in scope to avoid importing the stage-A
            # test module (which runs sys.path + golden-fixture side effects).
            return eval(
                compile(ast.Expression(node.value), "<contracts>", "eval"),
                {"frozenset": frozenset},
            )
    raise AssertionError("_TEMPLATE_CONTRACTS not found in stage-A goldens test")


def test_contracts_mirror_stage_a_source_of_truth():
    # The gate's TEMPLATE_CONTRACTS must equal the stage-A contract dict — a
    # drift in either reddens here (no second source of truth).
    assert TEMPLATE_CONTRACTS == _stage_a_contracts()


# ── real templates are accepted (adversarial-brace render passes) ──────


def test_real_templates_pass_the_gate():
    assert (
        validate_template(
            "INVESTIGATION_PROMPT_TEMPLATE",
            ksi.INVESTIGATION_PROMPT_TEMPLATE,
            _c("INVESTIGATION_PROMPT_TEMPLATE"),
        )
        == []
    )
    assert (
        validate_template(
            "PLAYBOOK_SECTION_TEMPLATE",
            ksi.PLAYBOOK_SECTION_TEMPLATE,
            _c("PLAYBOOK_SECTION_TEMPLATE"),
        )
        == []
    )
    assert (
        validate_template(
            "DISTILL_PROMPT_TEMPLATE", _distill_template(), _c("DISTILL_PROMPT_TEMPLATE")
        )
        == []
    )


def test_adversarial_brace_render_survives_json_values():
    # A template whose sole placeholder is substituted with brace-laden JSON must
    # not raise (a substituted value can never re-enter .format() parsing).
    tmpl = "before {rendered} after"
    assert (
        validate_template("PLAYBOOK_SECTION_TEMPLATE", tmpl, _c("PLAYBOOK_SECTION_TEMPLATE")) == []
    )


# ── rejection in both directions + traversal/spec/conversion ───────────


def _mutate_investigation(old: str, new: str) -> list[str]:
    mutated = ksi.INVESTIGATION_PROMPT_TEMPLATE.replace(old, new)
    return validate_template(
        "INVESTIGATION_PROMPT_TEMPLATE", mutated, _c("INVESTIGATION_PROMPT_TEMPLATE")
    )


def test_dropped_placeholder_rejected_and_renders_silently():
    # Losing {packet_json} would ship an investigator prompt with NO packet, and
    # str.format() would not complain — so the gate must catch both the dropped
    # field AND the now-absent sentinel.
    violations = _mutate_investigation("{packet_json}", "PACKET_REMOVED")
    assert any("dropped placeholder" in v for v in violations)
    assert any("absent from rendered" in v for v in violations)


def test_added_placeholder_rejected():
    # An added/renamed placeholder is a KeyError in the production daemon.
    violations = _mutate_investigation("{packet_json}", "{packet_json}{surprise}")
    assert any("added/renamed" in v for v in violations)


def test_format_spec_rejected():
    violations = _mutate_investigation("{packet_json}", "{packet_json:>80}")
    assert any("format spec" in v for v in violations)


def test_conversion_rejected():
    violations = _mutate_investigation("{packet_json}", "{packet_json!r}")
    assert any("conversion" in v for v in violations)


def test_attribute_index_traversal_rejected():
    violations = _mutate_investigation("{packet_json}", "{packet_json[0]}")
    assert any("traversal" in v for v in violations)


def test_positional_field_rejected():
    violations = _mutate_investigation("{packet_json}", "{}")
    assert violations  # positional field + dropped packet_json


def test_unparseable_template_rejected():
    # A lone '{' is a ValueError inside .parse() — caught, reported, never raised.
    violations = validate_template(
        "PLAYBOOK_SECTION_TEMPLATE", "{rendered} then a lone {", _c("PLAYBOOK_SECTION_TEMPLATE")
    )
    assert any("unparseable" in v for v in violations)


def test_gate_templates_reports_composition_failure():
    def boom() -> str:
        raise RuntimeError("compose broke")

    violations = gate_templates(
        {"PLAYBOOK_SECTION_TEMPLATE": ksi.PLAYBOOK_SECTION_TEMPLATE},
        compositions=[("probe", boom)],
    )
    assert any("composition 'probe' failed" in v for v in violations)


def test_gate_templates_flags_unregistered_template():
    violations = gate_templates({"NOT_A_REAL_TEMPLATE": "hi {x}"})
    assert any("no placeholder contract" in v for v in violations)


# ── artifact write-path round-trip (non-ASCII / triple-quote safe) ─────


@pytest.mark.parametrize(
    ("file_rel", "symbols"),
    [
        (
            "src/sibyl/learning/kill_switch_investigator.py",
            ("INVESTIGATION_PROMPT_TEMPLATE", "PLAYBOOK_SECTION_TEMPLATE"),
        ),
        ("scripts/playbook_synthesis.py", ("DISTILL_PROMPT_TEMPLATE",)),
    ],
)
def test_write_path_roundtrip_byte_identical(file_rel: str, symbols: tuple[str, ...]):
    # read -> render_new_text(unchanged) -> file text is byte-for-byte unchanged.
    # These constants carry em dashes + arrows; a lossy quoter would corrupt them.
    art = StringConstantsArtifact(
        key="roundtrip", file_path=_REPO / file_rel, repo_dir=_REPO, symbols=symbols
    )
    values = art.read()
    assert art.render_new_text(values) == (_REPO / file_rel).read_text()


def test_write_path_preserves_non_ascii_and_triple_quotes(tmp_path):
    # A MUTATED value with em dash / arrow / an embedded triple quote must survive
    # render -> re-parse (this is the real risk a mutation introduces).
    src = (_REPO / "src" / "sibyl" / "learning" / "kill_switch_investigator.py").read_text()
    target = tmp_path / "ksi.py"
    target.write_text(src)
    art = StringConstantsArtifact(
        key="rt", file_path=target, repo_dir=tmp_path, symbols=("PLAYBOOK_SECTION_TEMPLATE",)
    )
    tricky = 'A — dash, arrow →\nand a triple quote """ near {rendered}\n'
    new_text = art.render_new_text({"PLAYBOOK_SECTION_TEMPLATE": tricky})
    target.write_text(new_text)

    reread = StringConstantsArtifact(
        key="rt", file_path=target, repo_dir=tmp_path, symbols=("PLAYBOOK_SECTION_TEMPLATE",)
    )
    assert reread.read()["PLAYBOOK_SECTION_TEMPLATE"] == tricky
