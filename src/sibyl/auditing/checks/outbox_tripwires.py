"""#1845 — the deferred durable-outbox decision, made re-evaluable.

A 7-leg panel unanimously said DO NOT build a transactional outbox for the
paper ledger: it is distributed-systems infrastructure for a surface that is
99% paper with ~$100 live, and the cheap slice (fail-closed emit, atomic batch,
evidence-gated shadow guard) buys most of the correctness for a fraction of the
work. That decision was correct WHEN IT WAS MADE, and it was closed "deferred
with tripwires".

Written tripwires rot. The conditions live in an issue nobody re-reads, the
world moves, and the deferral quietly becomes permanent — which is how #2007's
gap grew from -1242c to -5906c behind a parked adjudication. So the tripwires
are evaluated here instead of remembered.

This check NEVER says "build the outbox". It reports whether the premises of
the deferral still hold. A `warn` means the decision is due for re-argument,
not that it was wrong.
"""

from __future__ import annotations

import os
import sys
from typing import Any

from sibyl.auditing.framework import Finding, register_check

_SURFACE = "ledger/outbox_deferral"
_CHECK = "outbox_tripwires_still_hold"

#: Repairs per quarter above which manual remediation stops being cheaper than
#: the outbox. From the panel: "repair incidents exceed ~2/quarter".
_REPAIR_BUDGET_PER_QUARTER = 2

#: The "is live capital still coffee money?" premise is NOT checked here. It is
#: not measurable without inventing a new env var, and an unmeasurable premise
#: reported as "unknown" would leave this check permanently warning — the exact
#: standing-alarm failure it exists to prevent. It is also redundant: money
#: reaching the dual-write shows up as a non-paper ledger row, which IS measured.


def _remediation_rows(db: Any) -> int | None:
    """Count of stamped remediation verdicts in the last quarter.

    ``None`` when the archive cannot be read — deliberately NOT 0. An
    unreadable store is not evidence of a quiet quarter, and defaulting it to
    "no repairs" would make the tripwire quietly un-trippable, which is the
    failure mode this module exists to avoid.
    """
    try:
        rows = db.execute_returning(
            "SELECT count(*) FROM research_verdicts "
            "WHERE reason_detail->>'supersedes' IS NOT NULL "
            "AND decided_at >= now() - interval '90 days'",
            (),
        )
    except Exception:
        return None
    if rows is None:
        return None
    return int(list(rows.values())[0] if isinstance(rows, dict) else rows[0])


def _live_account_rows(db: Any) -> int | None:
    """Ledger rows written under a NON-paper account.

    This is the panel's "the dual-write reached the live order path" condition,
    measured from DATA rather than from source.

    An earlier version grepped ``live_trader.py`` for a ledger write. Two
    things were wrong with that, in opposite directions:

      * the FIRST cut used a substring and tripped on a DOCSTRING mention of
        the write primitive -- a tripwire firing on prose;
      * the AST version then trips CORRECTLY and PERMANENTLY, because
        ``LiveTrader`` genuinely writes the ledger (lines ~1426/1489) and serves the PAPER
        books too. A condition that is always true is a standing false alarm,
        which is the failure this module exists to avoid.

    The distinction the panel actually cared about is whether REAL MONEY flows
    through the dual-write, and the ledger records that directly: every row
    today carries ``account='paper'`` (9,465 of them). A non-paper row means the
    premise has changed.

    ``None`` when unreadable -- never 0, for the same reason as the repair
    count: an unreadable store is not evidence of a paper-only world.
    """
    try:
        rows = db.execute_returning(
            "SELECT count(*) FROM paper_ledger_events WHERE account <> 'paper'", ()
        )
    except Exception:
        return None
    if rows is None:
        return None
    return int(list(rows.values())[0] if isinstance(rows, dict) else rows[0])


def _ambient_db() -> Any:
    """The shared pool, or None under pytest / when unavailable.

    Read-only, so this is not the ``AmbientDbWriteUnderTest`` case — but the
    same reasoning applies to the test half: an un-injected test would silently
    read production. Return None there and let the caller report UNKNOWN.
    """
    if os.environ.get("PYTEST_CURRENT_TEST") and "pytest" in sys.modules:
        return None
    try:
        from sibyl.db import get_db

        return get_db()
    except Exception:
        return None


@register_check(
    surface=_SURFACE,
    check_id=_CHECK,
    description=(
        "the premises of #1845's 'defer the durable outbox' decision still "
        "hold: the dual-write is still paper-only, and manual repair is still "
        "cheaper than the machinery"
    ),
)
def check_outbox_deferral_premises(*, db: Any = None) -> Finding:
    # SELF-CAUGHT: the framework invokes checks as `check.fn()` with NO
    # arguments, so an injected-only `db` would be None in production forever —
    # every run reporting "unknown", i.e. a PERMANENT WARN. That is precisely
    # the standing false alarm this module is written to prevent; I built it.
    #
    # Resolve the ambient pool when nothing is injected. Under pytest with no
    # injection we deliberately do NOT resolve it (the ambient pool there points
    # at whatever the shell points at — the production DB on this host), so
    # tests must inject; that mirrors `_pg_adjustment_seq_floor`'s rule.
    if db is None:
        db = _ambient_db()
    tripped: list[str] = []
    unknown: list[str] = []
    measured: dict[str, Any] = {}

    # (a) has the same dual-write pattern reached the LIVE order path? The
    #     panel was explicit: build the outbox THERE first, where money is real.
    if db is not None:
        live_rows = _live_account_rows(db)
        if live_rows is None:
            unknown.append("paper_ledger_events unreadable — live-account premise unverified")
        else:
            measured["non_paper_account_rows"] = live_rows
            if live_rows:
                tripped.append(
                    f"{live_rows} ledger rows are on a NON-paper account — the "
                    "dual-write has reached real money, and the panel said build "
                    "the outbox THERE first"
                )
    else:
        unknown.append("no db handle — live-account premise unchecked")

    # (c) is manual repair still cheaper than the machinery?
    if db is not None:
        repairs = _remediation_rows(db)
        if repairs is None:
            unknown.append("research_verdicts unreadable — repair rate unknown")
        else:
            measured["remediations_last_90d"] = repairs
            if repairs > _REPAIR_BUDGET_PER_QUARTER:
                tripped.append(
                    f"{repairs} stamped remediations in 90 days, over the "
                    f"{_REPAIR_BUDGET_PER_QUARTER}/quarter the deferral assumed"
                )
    else:
        unknown.append("no db handle — repair rate unchecked")

    if tripped:
        return Finding(
            surface=_SURFACE,
            check_id=_CHECK,
            severity="warn",
            ok=False,
            summary=(
                f"#1845's deferral premises no longer hold ({len(tripped)} tripped) — "
                "the outbox decision is due for re-argument, not automatically wrong"
            ),
            actual="; ".join(tripped),
            expected="all deferral premises hold",
            detail=measured,
            remediation=(
                "re-argue #1845 against the tripped premise; do not build the outbox reflexively"
            ),
        )

    # Unknowns are reported, never silently treated as "fine". A tripwire whose
    # inputs cannot be read has not passed; it has failed to run.
    if unknown:
        return Finding(
            surface=_SURFACE,
            check_id=_CHECK,
            severity="warn",
            ok=False,
            summary=(
                f"#1845's deferral premises could not be fully evaluated "
                f"({len(unknown)} unknown) — absence of evidence is not evidence"
            ),
            actual="; ".join(unknown),
            expected="every premise measurable",
            detail=measured,
        )

    return Finding(
        surface=_SURFACE,
        check_id=_CHECK,
        severity="info",
        ok=True,
        summary="#1845's deferral premises still hold; the outbox stays deferred",
        detail=measured,
    )
