"""Mutation gate — structurally validate a GEPA-mutated prompt template before it is scored.

Panel #1731 consensus (5/7 legs, the load-bearing safety piece): a mutated
template must pass a placeholder-integrity gate **before any candidate is
scored**, because both failure directions are silent-until-production:

* A **dropped** placeholder renders SILENTLY — ``str.format`` ignores unused
  kwargs, so losing ``{packet_json}`` ships an investigator prompt with *no
  packet* and the reward would happily score the mutilated prompt.
* An **added/renamed** placeholder raises ``KeyError`` the first time the real
  daemon calls ``.format(**fixed_kwargs)`` — a crash in production, not in the
  optimizer.

So the gate enforces, per template, against the field-set contract:

1. Placeholder field-set **equality in both directions** (no dropped, no added).
2. No conversion (``!r``/``!s``), no format spec (``:...``), and no
   attribute/index traversal (``.attr`` / ``[idx]``) in any placeholder — the
   substituted values are attacker-shaped JSON, so a traversal or spec is either
   a silent semantic change or a runtime error.
3. A **sentinel render** must succeed *and* surface every placeholder (proves
   each field is actually reachable in the rendered text, not doubled-out).
4. An **adversarial render** with brace-containing JSON values must not raise
   (proves substituted values can't re-trigger ``.format`` parsing).

Callers additionally pass **composition callbacks** that exercise the REAL
compose path (e.g. the KSI ``_build_prompt`` with both the empty- and
non-empty-playbook branches) so nesting one mutated template inside another is
validated end-to-end, not just per-template.

The canonical field-set contracts live in :data:`TEMPLATE_CONTRACTS`, a mirror
of ``tests/unit/learning/test_gepa_prompt_goldens.py::_TEMPLATE_CONTRACTS`` (the
stage-A source of truth); a consistency test pins the two equal so they cannot
drift.
"""

from __future__ import annotations

import string
from collections.abc import Callable, Mapping, Sequence

#: Per-template required placeholder field-sets. Mirror of the stage-A contract
#: in ``tests/unit/learning/test_gepa_prompt_goldens.py::_TEMPLATE_CONTRACTS`` —
#: NOT a second source of truth: ``test_mutation_gate`` asserts equality with the
#: stage-A dict so a drift in either reddens CI.
TEMPLATE_CONTRACTS: dict[str, frozenset[str]] = {
    "INVESTIGATION_PROMPT_TEMPLATE": frozenset(
        {"risk_rules", "kalshi_rules", "playbook_section", "packet_json"}
    ),
    "PLAYBOOK_SECTION_TEMPLATE": frozenset({"rendered"}),
    "DISTILL_PROMPT_TEMPLATE": frozenset(
        {"n_members", "trigger_kind", "signature", "trajectories_json"}
    ),
}

#: A value carrying literal braces (both a bare ``{}`` pair and JSON) so the
#: adversarial render proves a substituted value can never re-enter ``.format``
#: parsing and blow up on a stray brace.
_ADVERSARIAL_VALUE = '{"k": ["v", {"nested": 1}], "brace_pair": "}{", "empty": {}}'


def _parse_fields(template: str) -> tuple[set[str], list[str]]:
    """Return ``(base field-name set, violations)`` for ``template``.

    Violations flag conversion/format-spec/traversal/positional placeholders and
    an unparseable template. The field set is the *base* names (``a.b`` → ``a``)
    so it can be compared against the contract even when a rejected traversal is
    present.
    """
    fields: set[str] = set()
    violations: list[str] = []
    try:
        parsed = list(string.Formatter().parse(template))
    except ValueError as exc:
        return set(), [f"unparseable template ({exc})"]
    for _literal, field_name, format_spec, conversion in parsed:
        if field_name is None:
            continue  # pure literal text (including doubled ``{{``/``}}``)
        if field_name == "" or field_name.isdigit():
            violations.append(
                f"positional/auto field {field_name!r} — the compose path uses "
                f"keyword-only .format(), so positional fields are unreachable"
            )
            continue
        if conversion is not None:
            violations.append(f"conversion !{conversion} on {{{field_name}}} not allowed")
        if format_spec:
            violations.append(f"format spec :{format_spec} on {{{field_name}}} not allowed")
        if "." in field_name or "[" in field_name:
            violations.append(
                f"attribute/index traversal in {{{field_name}}} not allowed "
                f"(substituted values are untrusted JSON)"
            )
        base = field_name.split(".")[0].split("[")[0]
        if base:
            fields.add(base)
    return fields, violations


def validate_template(name: str, template: str, required: frozenset[str]) -> list[str]:
    """Return the list of contract violations for one mutated ``template`` (empty ⇒ valid)."""
    violations: list[str] = []
    fields, field_violations = _parse_fields(template)
    violations.extend(f"{name}: {v}" for v in field_violations)

    dropped = required - fields
    added = fields - required
    if dropped:
        violations.append(
            f"{name}: dropped placeholder(s) {sorted(dropped)} — would render SILENTLY"
        )
    if added:
        violations.append(
            f"{name}: added/renamed placeholder(s) {sorted(added)} — KeyError in production"
        )

    # Sentinel render: every field must be reachable and surface in the output.
    sentinels = {k: f"<<{k}>>" for k in required}
    try:
        rendered = template.format(**sentinels)
    except Exception as exc:  # noqa: BLE001 — any failure here is a rejected candidate
        violations.append(f"{name}: sentinel render failed ({exc!r})")
    else:
        for key, token in sentinels.items():
            if token not in rendered:
                violations.append(f"{name}: sentinel {token} absent from rendered prompt")

    # Adversarial render: brace-laden values must not break substitution.
    try:
        template.format(**{k: _ADVERSARIAL_VALUE for k in required})
    except Exception as exc:  # noqa: BLE001
        violations.append(f"{name}: adversarial brace render failed ({exc!r})")

    return violations


def gate_templates(
    templates: Mapping[str, str],
    *,
    contracts: Mapping[str, frozenset[str]] = TEMPLATE_CONTRACTS,
    compositions: Sequence[tuple[str, Callable[[], object]]] = (),
) -> list[str]:
    """Validate every mutated template + run each real-compose callback.

    ``templates`` maps constant name → mutated text; each name must have a
    contract in ``contracts``. ``compositions`` is a sequence of
    ``(label, callable)`` where the callable runs the REAL compose path over the
    mutated templates and raises on failure (e.g. both KSI playbook branches).
    Returns the flat list of violations; empty ⇒ the candidate is safe to score.
    """
    violations: list[str] = []
    for name, text in templates.items():
        required = contracts.get(name)
        if required is None:
            violations.append(f"{name}: no placeholder contract registered")
            continue
        violations.extend(validate_template(name, text, required))
    for label, fn in compositions:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 — a broken compose is a rejected candidate
            violations.append(f"composition {label!r} failed ({exc!r})")
    return violations


__all__ = [
    "TEMPLATE_CONTRACTS",
    "gate_templates",
    "validate_template",
]
