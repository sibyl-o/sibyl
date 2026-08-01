"""Verify which broker account each engine is actually authenticated to.

Every other check in this system is the system auditing itself: it reads its own
ledger, folds its own events, and reports its own health. That is why the
2026-07-29 incident went unnoticed — a shutdown flatten placed real sell orders
against a different strategy's equity book, and nothing objected, because every
component agreed with every other component. They were all wrong together.

This module answers a question none of them can: *which broker account is this
unit's credentials actually for?* The answer comes from the broker, keyed on the
credentials systemd will really hand the process — so it is independent of what
the engine believes, what the ledger says, and what any config file claims.

It would have caught the 2026-07-30 finding immediately. ``sibyl-dx-paper-
covered-call`` existed in BOTH systemd scopes; the isolating drop-in was
installed on the dormant USER copy while the live SYSTEM copy had none, so that
engine ran authenticated as Festina for over a day. Config inspection said the
drop-in existed. Only asking the broker "whose account is this?" disagreed.

THE ORDERING RULE IS THE WHOLE POINT. systemd parses ``EnvironmentFile=``
directives in order and a later assignment overwrites an earlier one, so the
effective account is set by the LAST env file that declares a credential — not
the first, and not the unit's own. That is exactly why the drop-in works when it
is attached to the live unit and is a silent no-op when it is attached to a
dormant twin. :func:`effective_env_file` encodes that rule and is the reason
this audit can be run against ``systemctl show`` output rather than needing root
to read ``/proc/<pid>/environ``.

Pure logic here; the impure CLI (systemd queries + broker HTTP) lives in
``scripts/audit_account_bindings.py``. Credential VALUES never enter this module
— it deals in env-file paths and broker-assigned account ids.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

# The credential whose presence marks an env file as "declares a broker
# identity". A file that sets only a URL or a flag does not rebind the account.
ACCOUNT_KEY = "ALPACA_API_KEY"


@dataclass(frozen=True)
class UnitBinding:
    """What systemd will actually hand a unit at exec time.

    ``env_files`` is in systemd's own parse order. Order is load-bearing: see
    :func:`effective_env_file`.
    """

    unit: str
    scope: str  # "system" | "user"
    env_files: tuple[str, ...]
    active: bool
    enabled: bool


@dataclass(frozen=True)
class Finding:
    """One binding that does not match its declared expectation."""

    unit: str
    scope: str
    kind: str
    expected: str
    actual: str
    detail: str

    def __str__(self) -> str:  # pragma: no cover - formatting only
        return (
            f"[{self.kind}] {self.scope}/{self.unit}: "
            f"expected {self.expected}, got {self.actual} — {self.detail}"
        )


#: A unit is expected to bind an account but resolves to a different one.
WRONG_ACCOUNT = "wrong_account"
#: A unit is expected to bind an account but no env file declares credentials.
NO_CREDENTIALS = "no_credentials"
#: The env file that wins is not one we have an account id for.
UNRESOLVED_ACCOUNT = "unresolved_account"
#: A unit binds a broker account but the manifest does not mention it.
UNDECLARED_UNIT = "undeclared_unit"


def parse_environment_files_value(raw: str) -> tuple[str, ...]:
    """Parse ``systemctl show -p EnvironmentFiles --value`` output into ordered paths.

    systemd emits one entry per line as ``/path (ignore_errors=no)`` — the
    annotation is stripped by splitting on the first space. A path containing a
    space would mis-parse, but systemd escapes such paths and none exist under
    ``/etc/sibyl``; the trade is documented rather than silently assumed (panel
    round, 2026-08-01). Empty/whitespace lines are skipped. ORDER IS PRESERVED —
    it is the load-bearing input to :func:`effective_env_file`.
    """
    return tuple(line.split(" ", 1)[0] for line in raw.splitlines() if line.strip())


def effective_env_file(
    env_files: Sequence[str],
    declares_credentials: Mapping[str, bool],
) -> str | None:
    """The env file that actually determines the account, or None.

    systemd applies ``EnvironmentFile=`` directives in order and a later
    assignment wins, so the effective file is the LAST one that declares
    ``ALPACA_API_KEY``. Files that set unrelated variables do not rebind the
    account no matter where they appear.

    This is the rule the covered-call incident turned on: the drop-in is parsed
    after the unit's own ``EnvironmentFile=/etc/sibyl/env``, so it wins — but
    only when it is attached to the copy of the unit that is actually live.
    """
    for path in reversed(list(env_files)):
        if declares_credentials.get(path, False):
            return path
    return None


def audit(
    bindings: Sequence[UnitBinding],
    *,
    expected_account_by_unit: Mapping[str, str],
    account_by_env_file: Mapping[str, str],
    declares_credentials: Mapping[str, bool],
    running_only: bool = True,
) -> list[Finding]:
    """Compare every unit's resolved broker account against the manifest.

    ``account_by_env_file`` maps an env-file path to the account id the BROKER
    returned for those credentials — not a label anyone wrote down. That is what
    makes this an external oracle rather than another config check.

    ``running_only`` skips units that are neither active nor enabled: a dormant
    twin binding the wrong account is a real finding, but it is
    ``dropin_on_dormant_scope``'s to report (see ``scripts/audit_unit_drift.py``),
    and duplicating it here would double-alarm on one condition.
    """
    findings: list[Finding] = []

    for b in bindings:
        if running_only and not (b.active or b.enabled):
            continue

        winner = effective_env_file(b.env_files, declares_credentials)
        expected = expected_account_by_unit.get(b.unit)

        if expected is None:
            # Only a problem if it DOES bind an account — a unit with no broker
            # credentials at all is simply not this audit's business.
            if winner is not None:
                actual = account_by_env_file.get(winner, "<unknown>")
                findings.append(
                    Finding(
                        unit=b.unit,
                        scope=b.scope,
                        kind=UNDECLARED_UNIT,
                        expected="<not in manifest>",
                        actual=actual,
                        detail=(
                            f"binds a broker account via {winner} but no expectation is "
                            "declared; add it to the manifest or confirm it should not trade"
                        ),
                    )
                )
            continue

        if winner is None:
            findings.append(
                Finding(
                    unit=b.unit,
                    scope=b.scope,
                    kind=NO_CREDENTIALS,
                    expected=expected,
                    actual="<none>",
                    detail=(
                        "no EnvironmentFile declares broker credentials; the unit cannot "
                        f"be on {expected}. env_files={list(b.env_files)}"
                    ),
                )
            )
            continue

        resolved = account_by_env_file.get(winner)
        if resolved is None:
            findings.append(
                Finding(
                    unit=b.unit,
                    scope=b.scope,
                    kind=UNRESOLVED_ACCOUNT,
                    expected=expected,
                    actual="<unresolved>",
                    detail=(
                        f"{winner} decides this unit's account but the broker was not "
                        "queried for it — treat as UNVERIFIED, not as passing"
                    ),
                )
            )
            continue

        if resolved != expected:
            findings.append(
                Finding(
                    unit=b.unit,
                    scope=b.scope,
                    kind=WRONG_ACCOUNT,
                    expected=expected,
                    actual=resolved,
                    detail=f"credentials from {winner} resolve to a different broker account",
                )
            )

    return findings
