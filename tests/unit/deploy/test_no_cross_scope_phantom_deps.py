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

*Strong* dependency directives (the set below) always materialize a placeholder
cross-scope, so the broad sweep enforces them for every unit. Ordering-only
``After=`` / ``Before=`` directives were once assumed to be a silent no-op
cross-scope — but OPS_TICKET #1741 and #1755 disproved that: systemd loads every
unit named in *any* dependency directive (ordering included), so a cross-scope
name still becomes a ``LoadState=not-found`` stub the service-failure digest
tickets. #1741: the system-scope ``sibyl-retrain-mlb.service`` declared
``After=sibyl-ingest-mlb.service`` (a user-scope unit that never existed at system
scope, so the ordering directive was the only possible source). #1755: after #1736
dropped the strong ``Wants=`` refs, three system units still ordered
``Before=sibyl-dx-paper.service`` and the user-scope phantom kept getting ticketed.
The broad sweep below is deliberately *not* widened to ordering directives:
several pre-existing cross-scope ``After=``/``Before=`` crossings exist
(``scripts/check_systemd_scope_crossing.py`` lints all of them) and a blanket
ordering ban would also flag intended same-host user→system orderings, so each
ordering crossing gets its own pinned per-unit regression test
(``test_no_system_unit_references_user_scope_ingest_mlb`` for #1741,
``test_no_system_unit_orders_or_depends_on_user_scope_dx_paper`` for #1755); the
broad guard here stays focused on the strong directives, which phantom
unconditionally.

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
# cross-scope reference *unconditionally* materializes a ``LoadState=not-found``
# placeholder in the referencing manager. Ordering-only ``After=``/``Before=``
# can also phantom (OPS #1741), but only when the referencing unit is loaded;
# they are linted by scripts/check_systemd_scope_crossing.py and pinned per-unit
# rather than swept here (see the module docstring).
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


def test_no_system_unit_references_user_scope_ingest_mlb():
    """Pinned OPS #1741 regression: no *system*-scope unit may name the
    *user*-scope ``sibyl-ingest-mlb.service`` in any directive.

    ``sibyl-ingest-mlb.service`` lives only in ``deploy/systemd-user/`` and never
    existed at system scope. The system-scope ``sibyl-retrain-mlb.service`` had
    ``After=sibyl-ingest-mlb.service`` to order itself after the daily MLB ingest
    — but cross-scope ordering is silently lost *and* (the ordering directive
    being the only possible source) materialized a ``LoadState=not-found``
    phantom in the system manager that the service-failure digest ticketed.
    Unlike #1736 this was an *ordering*, not a *strong*, crossing, so the broad
    sweep above does not catch it; this pins it directly. The correct shape is
    the NHL sibling — ``sibyl-ingest-nhl.service`` is itself system-scope, so
    ``sibyl-retrain-nhl.service``'s ``After=`` resolves in-scope.
    """
    mod = _load_checker()
    system_dir = _REPO_ROOT / "deploy" / "systemd"
    offenders: list[str] = []
    for path in sorted(system_dir.iterdir()):
        if not (path.is_file() and path.suffix in mod.UNIT_SUFFIXES):
            continue
        for lineno, directive, ref, _exempt in mod.parse_unit_references(
            path.read_text(encoding="utf-8")
        ):
            if ref == "sibyl-ingest-mlb.service":
                offenders.append(f"{path.name}:{lineno} {directive}={ref}")
    assert not offenders, (
        "No system-scope unit may reference the user-scope sibyl-ingest-mlb.service "
        f"(OPS #1741) — cross-scope refs materialize a not-found phantom the "
        f"service-failure digest tickets: {offenders}"
    )


def test_no_system_unit_orders_or_depends_on_user_scope_dx_paper():
    """Pinned OPS #1755 regression: no system-scope unit may name the user-scope
    ``sibyl-dx-paper.service`` in *any* directive — strong **or** ordering.

    #1736 removed the strong ``Wants=`` crossings but left three
    ``Before=sibyl-dx-live.service sibyl-dx-paper.service`` ordering lines, on the
    (wrong) belief that cross-scope ordering is inert. #1755 proved otherwise: with
    the strong deps gone, those ``Before=`` refs were the *only* remaining
    system→user reference, yet ``sibyl-dx-paper.service`` kept materializing as a
    ``not-found`` phantom the system-scope service-failure digest ticketed. systemd
    loads every unit named in any dependency directive (ordering included), so a
    cross-manager name always becomes a stub. ``sibyl-dx-live.service`` (same,
    system scope) may stay; only the user-scope token must go. Comment mentions are
    ignored — ``parse_unit_references`` only matches real directives.
    """
    mod = _load_checker()
    system_dir = _REPO_ROOT / "deploy" / "systemd"
    offenders: list[str] = []
    for path in sorted(system_dir.iterdir()):
        if not (path.is_file() and path.suffix in mod.UNIT_SUFFIXES):
            continue
        text = path.read_text(encoding="utf-8")
        for lineno, directive, ref, _exempt in mod.parse_unit_references(text):
            if ref == "sibyl-dx-paper.service":
                offenders.append(f"{path.name}:{lineno} {directive}={ref}")
    assert not offenders, (
        "No system-scope unit may reference the user-scope sibyl-dx-paper.service "
        "via any directive — cross-manager refs (ordering included) materialize a "
        f"not-found phantom the service-failure digest tickets (OPS #1755): {offenders}"
    )
