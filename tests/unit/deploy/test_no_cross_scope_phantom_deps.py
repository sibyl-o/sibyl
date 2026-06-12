"""Regression guard for OPS_TICKET #1736: no *strong* cross-scope dependency.

The system-scope service-failure digest (``deploy/systemd/
sibyl-service-failure-digest.service``) walks ``systemctl list-units`` and files
an ``OPS_TICKET`` for every Sibyl unit stuck inactive. #1736 was such a ticket
for ``sibyl-dx-paper.service`` reported with ``LoadState=not-found`` — a phantom
unit, not a real one.

Root cause: ``sibyl-dx-paper.service`` is a *user-scope* unit
(``deploy/systemd-user/``), but the system-scope crypto paper units declared
``Wants=sibyl-dx-paper.service``. systemd's system manager and each per-user
manager are separate namespaces; a cross-manager ``Wants=``/``Requires=`` never
resolves, yet it still *loads a placeholder* for the named unit — a
``not-found`` / ``inactive`` / ``dead`` stub that shows up in ``list-units`` and
trips the digest's ``is_failure()`` (empty ``UnitFileState`` ⇒ not skipped,
non-oneshot inactive ⇒ failure). The symmetric trap fired in reverse on
``sibyl-dx-paper.service`` itself, which ``Wants=``'d the system-scope
``sibyl-options-{chain,data}.service``.

Ordering-only ``After=`` / ``Before=`` directives are a *silent no-op*
cross-scope and do NOT materialize a placeholder, so they don't trip the digest;
``scripts/check_systemd_scope_crossing.py`` lints those (plus the strong ones)
separately. This test enforces the narrow, digest-relevant invariant: no unit
pulls a unit from the *other* manager scope into existence via a strong
dependency directive.

An ``# allow-cross-scope:`` comment cannot make a *strong* crossing safe — the
exemption only silences the lint, while systemd still materializes the phantom —
so this guard ignores the exemption flag for the strong directives below.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]

# Directives that pull the named unit into the start transaction, so a
# cross-scope reference materializes a ``LoadState=not-found`` placeholder in the
# referencing manager. Ordering-only ``After=``/``Before=`` do not, and are
# linted by scripts/check_systemd_scope_crossing.py rather than enforced here.
_STRONG_DEPENDENCY_DIRECTIVES = frozenset(
    {"Requires", "Requisite", "Wants", "BindsTo", "PartOf", "Upholds"}
)


def _load_checker():
    """Reuse the parser primitives from the scope-crossing lint script."""
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))
    import check_systemd_scope_crossing as mod

    return importlib.reload(mod)


def _strong_cross_scope_violations() -> list[str]:
    mod = _load_checker()
    deploy = _REPO_ROOT / "deploy"
    system_dir = deploy / "systemd"
    user_dir = deploy / "systemd-user"
    system_names = mod.collect_unit_names(system_dir)
    user_names = mod.collect_unit_names(user_dir)

    violations: list[str] = []
    for unit_dir, own_names, other_names, label, other_label in (
        (system_dir, system_names, user_names, "system", "user"),
        (user_dir, user_names, system_names, "user", "system"),
    ):
        if not unit_dir.is_dir():
            continue
        for path in sorted(unit_dir.iterdir()):
            if not (path.is_file() and path.suffix in mod.UNIT_SUFFIXES):
                continue
            text = path.read_text(encoding="utf-8")
            # Exemption flag is intentionally ignored for strong directives — see
            # the module docstring (an exemption can't stop systemd from
            # materializing the phantom).
            for lineno, directive, name, _exempt in mod.parse_unit_references(text):
                if directive not in _STRONG_DEPENDENCY_DIRECTIVES:
                    continue
                if name in own_names or name not in other_names:
                    continue
                violations.append(
                    f"{path.name}:{lineno}: {label}-scope unit pulls {other_label}-scope "
                    f"{name} into existence via {directive}= — a cross-manager strong "
                    f"dependency never resolves but materializes a not-found phantom the "
                    f"service-failure digest tickets (OPS #1736). Remove the directive or "
                    f"co-scope the units."
                )
    return violations


def test_no_strong_cross_scope_dependencies():
    violations = _strong_cross_scope_violations()
    assert not violations, "Strong cross-scope systemd dependencies found:\n" + "\n".join(
        violations
    )


def test_crypto_paper_units_do_not_strong_depend_on_user_scope_dx_paper():
    """Pinned OPS #1736 regression: the system-scope crypto paper books must not
    ``Wants=``/``Requires=`` the user-scope ``sibyl-dx-paper.service``."""
    mod = _load_checker()
    crypto_units = (
        "sibyl-paper-crypto.service",
        "sibyl-paper-crypto-v7.service",
        "sibyl-paper-crypto-v9.service",
    )
    offenders: list[str] = []
    for name in crypto_units:
        text = (_REPO_ROOT / "deploy" / "systemd" / name).read_text(encoding="utf-8")
        for lineno, directive, ref, _exempt in mod.parse_unit_references(text):
            if ref == "sibyl-dx-paper.service" and directive in _STRONG_DEPENDENCY_DIRECTIVES:
                offenders.append(f"{name}:{lineno} {directive}={ref}")
    assert not offenders, (
        "Crypto paper units must not strong-depend on the user-scope "
        f"sibyl-dx-paper.service (OPS #1736): {offenders}"
    )


def test_dx_paper_does_not_strong_depend_on_system_scope_options():
    """The reverse OPS #1736 crossing: the user-scope ``sibyl-dx-paper.service``
    must not ``Wants=``/``Requires=`` the system-scope options producers."""
    mod = _load_checker()
    text = (_REPO_ROOT / "deploy" / "systemd-user" / "sibyl-dx-paper.service").read_text(
        encoding="utf-8"
    )
    system_names = mod.collect_unit_names(_REPO_ROOT / "deploy" / "systemd")
    offenders: list[str] = []
    for lineno, directive, ref, _exempt in mod.parse_unit_references(text):
        if directive in _STRONG_DEPENDENCY_DIRECTIVES and ref in system_names:
            offenders.append(f"sibyl-dx-paper.service:{lineno} {directive}={ref}")
    assert not offenders, (
        "sibyl-dx-paper.service must not strong-depend on system-scope units "
        f"(OPS #1736): {offenders}"
    )
