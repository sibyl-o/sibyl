"""Tests for the external account-binding oracle.

Regression cover for 2026-07-30: ``sibyl-dx-paper-covered-call`` existed in both
systemd scopes, the isolating drop-in was installed on the dormant USER copy,
and the live SYSTEM copy had none — so the engine ran authenticated to Festina's
account for over a day while every config-level check said the drop-in existed.
"""

from __future__ import annotations

from sibyl.monitoring.account_binding import (
    NO_CREDENTIALS,
    UNDECLARED_UNIT,
    UNRESOLVED_ACCOUNT,
    WRONG_ACCOUNT,
    UnitBinding,
    audit,
    effective_env_file,
)

FESTINA = "/etc/sibyl/env"
DX = "/etc/sibyl/alpaca-dx.env"
NOCRED = "/etc/sibyl/tuning.env"

DECLARES = {FESTINA: True, DX: True, NOCRED: False}
ACCOUNTS = {FESTINA: "PA1FESTINA", DX: "PA3XOZNPY2Y4"}


def _unit(name="e.service", scope="system", env_files=(), active=True, enabled=True):
    return UnitBinding(
        unit=name, scope=scope, env_files=tuple(env_files), active=active, enabled=enabled
    )


# --- effective_env_file: the ordering rule the whole audit rests on ----------


def test_last_credential_file_wins_not_the_first():
    """systemd applies EnvironmentFile in order; a later assignment overwrites.

    This is precisely why the drop-in works: it is parsed AFTER the unit's own
    /etc/sibyl/env, so it rebinds the account. Get this backwards and the audit
    would have declared the broken covered-call unit correct.
    """
    assert effective_env_file([FESTINA, DX], DECLARES) == DX
    assert effective_env_file([DX, FESTINA], DECLARES) == FESTINA


def test_files_without_credentials_do_not_rebind():
    """A drop-in that sets unrelated vars must not be mistaken for a rebind."""
    assert effective_env_file([DX, NOCRED], DECLARES) == DX


def test_no_credential_file_at_all():
    assert effective_env_file([NOCRED], DECLARES) is None
    assert effective_env_file([], DECLARES) is None


# --- audit ------------------------------------------------------------------


def test_the_covered_call_incident_is_detected():
    """The live unit has no drop-in, so it silently binds Festina."""
    findings = audit(
        [_unit("sibyl-dx-paper-covered-call.service", env_files=[FESTINA])],
        expected_account_by_unit={"sibyl-dx-paper-covered-call.service": "PA3XOZNPY2Y4"},
        account_by_env_file=ACCOUNTS,
        declares_credentials=DECLARES,
    )
    assert len(findings) == 1
    assert findings[0].kind == WRONG_ACCOUNT
    assert findings[0].actual == "PA1FESTINA"
    assert findings[0].expected == "PA3XOZNPY2Y4"


def test_the_same_unit_passes_once_the_dropin_is_on_the_live_copy():
    findings = audit(
        [_unit("sibyl-dx-paper-covered-call.service", env_files=[FESTINA, DX])],
        expected_account_by_unit={"sibyl-dx-paper-covered-call.service": "PA3XOZNPY2Y4"},
        account_by_env_file=ACCOUNTS,
        declares_credentials=DECLARES,
    )
    assert findings == []


def test_unqueried_account_is_UNVERIFIED_not_passing():
    """The failure mode this whole codebase keeps producing.

    If the broker was never asked about the winning env file, that is "we do not
    know", and it must never render as agreement. Returning no finding here
    would make the oracle certify a binding it never checked.
    """
    findings = audit(
        [_unit(env_files=[DX])],
        expected_account_by_unit={"e.service": "PA3XOZNPY2Y4"},
        account_by_env_file={},  # broker not queried
        declares_credentials=DECLARES,
    )
    assert [f.kind for f in findings] == [UNRESOLVED_ACCOUNT]


def test_expected_to_trade_but_no_credentials_declared():
    findings = audit(
        [_unit(env_files=[NOCRED])],
        expected_account_by_unit={"e.service": "PA3XOZNPY2Y4"},
        account_by_env_file=ACCOUNTS,
        declares_credentials=DECLARES,
    )
    assert [f.kind for f in findings] == [NO_CREDENTIALS]


def test_unit_binding_an_account_with_no_declared_expectation():
    """A new engine that trades without anyone writing down which account."""
    findings = audit(
        [_unit("surprise.service", env_files=[DX])],
        expected_account_by_unit={},
        account_by_env_file=ACCOUNTS,
        declares_credentials=DECLARES,
    )
    assert [f.kind for f in findings] == [UNDECLARED_UNIT]


def test_unit_with_no_broker_credentials_is_simply_not_our_business():
    findings = audit(
        [_unit("dashboard.service", env_files=[NOCRED])],
        expected_account_by_unit={},
        account_by_env_file=ACCOUNTS,
        declares_credentials=DECLARES,
    )
    assert findings == []


def test_dormant_units_are_skipped_to_avoid_double_alarming():
    """A dormant twin binding the wrong account is real, but it belongs to
    ``dropin_on_dormant_scope`` in audit_unit_drift. Reporting it here too would
    make one condition look like two."""
    dormant = _unit(env_files=[FESTINA], active=False, enabled=False)
    expected = {"e.service": "PA3XOZNPY2Y4"}
    assert (
        audit(
            [dormant],
            expected_account_by_unit=expected,
            account_by_env_file=ACCOUNTS,
            declares_credentials=DECLARES,
        )
        == []
    )
    # ...but with running_only off it IS reported, so the information is not lost.
    assert (
        audit(
            [dormant],
            expected_account_by_unit=expected,
            account_by_env_file=ACCOUNTS,
            declares_credentials=DECLARES,
            running_only=False,
        )[0].kind
        == WRONG_ACCOUNT
    )


def test_enabled_but_stopped_units_are_still_audited():
    """Parked-but-enabled comes back on boot, so its binding still matters."""
    findings = audit(
        [_unit(env_files=[FESTINA], active=False, enabled=True)],
        expected_account_by_unit={"e.service": "PA3XOZNPY2Y4"},
        account_by_env_file=ACCOUNTS,
        declares_credentials=DECLARES,
    )
    assert [f.kind for f in findings] == [WRONG_ACCOUNT]


# --- parse_environment_files_value: the CLI's one systemd-format dependency ---


def test_parse_strips_systemd_annotations():
    from sibyl.monitoring.account_binding import parse_environment_files_value

    raw = "/etc/sibyl/env (ignore_errors=no)\n/etc/sibyl/alpaca-dx.env (ignore_errors=yes)"
    assert parse_environment_files_value(raw) == ("/etc/sibyl/env", "/etc/sibyl/alpaca-dx.env")


def test_parse_preserves_order_and_skips_blank_lines():
    """Order is the load-bearing property — effective_env_file scans it reversed."""
    from sibyl.monitoring.account_binding import parse_environment_files_value

    raw = "/a.env (ignore_errors=no)\n\n   \n/b.env (ignore_errors=no)\n"
    assert parse_environment_files_value(raw) == ("/a.env", "/b.env")


def test_parse_empty_output_is_no_files():
    from sibyl.monitoring.account_binding import parse_environment_files_value

    assert parse_environment_files_value("") == ()
    assert parse_environment_files_value("\n") == ()


def test_parse_bare_path_without_annotation():
    """Some systemd versions emit the bare path; both forms must parse."""
    from sibyl.monitoring.account_binding import parse_environment_files_value

    assert parse_environment_files_value("/etc/sibyl/env") == ("/etc/sibyl/env",)
