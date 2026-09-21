#!/usr/bin/env python3
# scripts/quarantine_mlb_wrong_day_settlements.py
"""Flag the MLB ledger rows whose settled outcome came from the WRONG DAY'S GAME.

WHY
---
``ingest_games.R`` filed each game under the UTC day of its first pitch instead
of its local calendar day, so every game starting at or after 20:00 ET sat one
day late in ``mlb_games``. The MLB settler joins
``(game_date, home_team, away_team)`` on the ticker's ET date
(``cli/factory.py``), and a shifted row does not miss quietly — in a series it
matches the PREVIOUS NIGHT'S game between the same two teams and writes that
result into ``alpha_event_ledger.outcome``. PR #2159 (``3b1b91195``) fixed the
ingest.

Fixing the ingest repairs ``mlb_games`` on the next nightly run, because it does
delete-season-then-insert. It does NOT repair the ledger: those rows are
append-only, and they are the ground truth every MLB model has been scored
against — including ``mlb_20260712``, REVOKED on 2026-08-08 by the first
completed pre-registered promotion verdict in this system's life.

This script is that remediation, executed with the house mechanism: migration
052's ``quarantined`` flag, which excludes a row from every scoreboard read
(``AND NOT COALESCE(quarantined, FALSE)``) WITHOUT deleting it.

THE ORACLE IS ``scripts/audit_mlb_settled_outcomes.py``, NOT A RE-DERIVATION
---------------------------------------------------------------------------
That audit is already merged, panel-reviewed and read-only, and it answers
exactly the question this script acts on. It is IMPORTED here — ``parse_ticker``,
``is_non_team_ticker``, ``_Schedule``, ``winner_of`` and ``read_recorded_outcome``
are used verbatim — rather than reimplemented, so there is ONE definition of
"this row's outcome is wrong" and the two tools cannot drift into disagreeing
about which rows those are.

That list is exact, and it was not always. Until panel round 4 the winner
derivation and the outcome coercion were a SECOND COPY in this file, under this
same "cannot drift" sentence, with an inline comment conceding it "mirrors the
audit's own coercion" — a mirror is a copy, and copies drift. ``winner_of`` and
``read_recorded_outcome`` were lifted into the audit so the claim is now
something the code performs rather than something this docstring asserts.

Stated exactly, because "cannot drift" is a strong word: the ticker grammar, the
team vocabulary, the game lookup, the winner derivation and the outcome coercion
are now single-sourced. The agree/disagree COMPARISON (`truth == recorded`) is
still written out in each caller, as is the decision to ACT on it — which is this
script's job and not the audit's. This script does not read the audit's output;
it runs its own scan and calls the audit's functions.

A row is in the population iff the audit's own classification says ``ok`` (a
single completed, non-tied game exists on statsapi for the ticker's official date
and matchup) AND the winner it derives disagrees with the recorded ``outcome``.

WHY THE *HARM*, NOT THE RECONSTRUCTED *MECHANISM*
--------------------------------------------------
There is a wider population one could imagine flagging: every row whose
settlement JOINED a different game, whether or not the answer happened to come
out right. It is not used here, and the reason is a measurement, not a
preference.

Reconstructing that join requires knowing what ``mlb_games`` held AT SETTLEMENT
TIME, and that state is gone. The nightly ingest has since rewritten the current
season: measured 2026-09-12 against statsapi, all 2,430 of the 2026 rows now
agree with ``officialDate`` — 0 disagree, where the same measurement on
2026-09-12T01:41Z found 582. Replaying the join against today's table therefore
answers a different question than the one that matters, and a reconstruction that
assumes "today's rows, shifted back by a day" is an assumption about history that
nothing can check. One case already refutes it: the settlement of
``KXMLBGAME-26JUL021410CINMIL-CIN`` is demonstrably wrong, yet under that
reconstruction the settler would have HELD on an ambiguous pair rather than
settling at all.

The recorded outcome versus statsapi needs none of that. statsapi is the
authority, it is queryable today, and the comparison is to the ledger column the
scoreboard actually reads. So the predicate is the one that can be checked.

The cost is stated rather than hidden: a row settled from the wrong game that
COINCIDENTALLY agrees with the right game's result stays in measurement. Its
recorded outcome is correct, so it corrupts no score; its provenance is still
contaminated.

Those rows are NOT separately counted, and saying otherwise would be a claim this
script cannot support (panel round 4, DeepSeek Q3 — an earlier draft of this
paragraph said they were "reported"). Identifying them requires exactly the
settlement-time reconstruction rejected above: a row that agrees is
indistinguishable, from today's data, from a row that was settled correctly. They
are inside the ``checked`` total and nowhere else. The honest statement is that
this pass flags the provable harm and makes no claim about the size of that
class.

FAIL CLOSED ON A STATSAPI OUTAGE
--------------------------------
The population is only knowable if every lookup succeeded. A partial answer here
is worse than none: the rows that failed to resolve stay in measurement while the
operator reads a number that looks like the whole population. So if
``_Schedule.failed_days`` is non-empty after the scan, the script REFUSES —
flagging nothing, exit 1 — and names the days. That refusal governs the FLAG
path, which is the only one that reaches statsapi: ``--restore`` returns before
the schedule is ever built, so an outage neither blocks it nor affects it. (An
earlier wording said "restoring nothing", which reads as a claim about restore
mode — panel round 6, Grok and GLM.) This mirrors
the audit's own BROKEN exit, and it is the same lesson: an outage must not be
able to wear a measurement's clothes.

Rows the audit cannot resolve for a NON-outage reason (``not_found``,
``ambiguous_doubleheader``, ``not_final``, ``tied``, ``no_score``,
``no_outcome``, ``non_team``, ``unparsed`` — the eight NON-outage buckets
``classify`` writes; it writes a ninth, ``lookup_failed``, which is the outage
and is what the refusal above keys on) are counted and reported, and are NOT
flagged. An unverifiable row
is not evidence of correctness, but it is also not evidence of contamination, and
this pass only flags what it can prove.

OPERATIONAL
-----------
Idempotent: the population SELECT carries ``AND NOT COALESCE(quarantined,
FALSE)``, so a row another pass already flagged is neither re-examined nor
re-stamped — its provenance belongs to the pass that wrote it — and a second run
of this one flags none of the rows it flagged before. That is not the same as
"flags zero": a row whose game was ``not_final`` when the first run looked and
is Final when the second one does becomes flaggable then. That is the intended
behaviour, not a break in idempotency, and the earlier absolute overstated it
(panel round 6, Kimi). Dry-run is the default. ``--restore`` clears exactly the
rows THIS script flagged, matched on ``quarantine_reason``. Nothing is deleted or
moved; the rows stay readable throughout.

NO ``model_performance_series`` PURGE, and that is a decision with a reason.
``quarantine_mlb_lookahead_rows.py`` purges the whole MLB domain's series points
after flagging, because EVERY MLB row it examined was contaminated. Here at most
a few dozen rows of 1,283 are, so a domain-wide purge would destroy points built
overwhelmingly from correct rows. The script instead REPORTS the domain's live
series-point count and warns that points already built from the flagged rows
survive this pass. Rebuilding them is ``scripts/rescore_scoreboard.py`` and is
the operator's call.

Run on gmk (needs /etc/sibyl/env for PG; reaches statsapi over the network):
    set -a; . /etc/sibyl/env; set +a
    .venv/bin/python scripts/quarantine_mlb_wrong_day_settlements.py             # dry-run
    .venv/bin/python scripts/quarantine_mlb_wrong_day_settlements.py --execute
    .venv/bin/python scripts/quarantine_mlb_wrong_day_settlements.py --restore --execute
"""

from __future__ import annotations

import argparse
import importlib.util
import logging
import sys
from pathlib import Path
from typing import Any

logger = logging.getLogger("quarantine_mlb_wrong_day")

#: Stamped into ``quarantine_reason`` on every row this script flags, and the
#: ONLY key ``--restore`` matches on.
#:
#: PERMANENT ON-DISK KEY — NEVER EDIT IT. Flag and restore read this same object,
#: so the two cannot drift within one version of this file; they CAN drift across
#: commits. Edit this string after a flag run and the stamped rows become
#: invisible to ``--restore``, which reports "nothing to do" and leaves them
#: excluded. The script logs it verbatim on every run that reaches the database,
#: so the operating record always carries what a manual recovery would need.
#:
#: Deliberately distinct from ``quarantine_mlb_lookahead_rows.py``'s
#: ``"predicted_at>=game_start (MLB lookahead, migration 052)"``. That pass and
#: this one are different defects over the same domain, and reason-scoped restore
#: is only safe while each pass owns its own key.
REASON = "settled vs the wrong day (mlb_games.game_date was the UTC day, PR #2159, migration 052)"

DOMAIN = "mlb"

#: The audit script, loaded by path. ``scripts/`` is not a package, and the
#: sibling unit suite (``tests/unit/scripts/``) loads its subjects the same way.
_AUDIT_PATH = Path(__file__).resolve().parent / "audit_mlb_settled_outcomes.py"


def load_audit() -> Any:
    """Import ``audit_mlb_settled_outcomes`` as the single classification oracle.

    Loaded rather than duplicated ON PURPOSE. Every function this script needs —
    the ticker grammar, the team-alias table, the statsapi lookup and its
    ``ok``/``not_found``/``tied``/... verdicts — already exists there, reviewed,
    and a second copy would be free to disagree with the audit about which rows
    are wrong.

    What is shared is the PER-ROW VERDICT, not the total, and the distinction is
    not pedantry: the audit's ``_SETTLED_SQL`` carries no ``quarantined``
    predicate while this script's ``_SCAN`` does. The audit therefore measures
    every settled row while this pass examines only the un-quarantined ones
    (1,283 and 574 respectively on gmk, measured 2026-09-16 — a census, not a
    guarantee; re-take it before relying on it).

    So an operator reconciling ``wrong: N`` against ``TO FLAG: M``, when both ran
    against the same schedule state, should expect ``M <= N``, and ``N - M`` is
    the WRONG rows sitting inside the already-quarantined set — not the size of
    that set. The two are very different numbers: today ``N - M`` is 0 while 709
    rows are quarantined. The totals diverge once this pass FLAGS its first row
    (a dry run changes nothing) and stay diverged until a ``--restore``, because
    the audit keeps reporting the newly flagged rows as WRONG while a second run
    here flags none of them.

    (An earlier wording said the two "must be the same number", which this
    file's own SQL refutes — panel round 6. The replacement then said they
    "diverge permanently the moment this pass runs" and that the gap was the
    quarantined rows, both of which this file's own text refutes — panel round 7,
    five legs. Two consecutive rounds on one paragraph.)
    """
    spec = importlib.util.spec_from_file_location("_mlb_settle_audit", _AUDIT_PATH)
    if spec is None or spec.loader is None:  # pragma: no cover — packaging failure
        raise ImportError(f"cannot load the audit oracle from {_AUDIT_PATH}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ── SQL ───────────────────────────────────────────────────────────────────────
#: The rows this pass may examine. The ``quarantined`` guard is here in the
#: SELECT as well as on the UPDATE — ``_FLAG`` carries it too — because a row
#: another pass already excluded must not even be looked up: that would spend a
#: statsapi request to decide something that changes nothing, and would let this
#: script's reason overwrite a provenance it does not own. (An earlier wording
#: said the guard was "not bolted onto the UPDATE", which describes a ``_FLAG``
#: that does not exist — panel round 4, Kimi Q3c.)
#:
#: ``settled_at IS NOT NULL`` mirrors the audit's ``_SETTLED_SQL``: an unsettled
#: row has no outcome to be wrong. ``contract_id LIKE 'KXMLBGAME-%%'`` likewise —
#: the legacy ``KXMLB-{YY}-WIN-{TEAM}`` form carries no date and no matchup, so
#: nothing can be said about which game it settled against.
_SCAN = (
    "SELECT prediction_id, model_id, model_version, contract_id, outcome "
    "FROM alpha_event_ledger "
    "WHERE domain = %(domain)s "
    "AND settled_at IS NOT NULL "
    "AND contract_id LIKE 'KXMLBGAME-%%' "
    "AND NOT COALESCE(quarantined, FALSE) "
    "ORDER BY contract_id, prediction_id"
)

#: Flag by explicit prediction_id list. There is no SQL predicate for "statsapi
#: disagrees with this row", so the population is computed in Python and applied
#: by primary key. ``NOT COALESCE(quarantined, FALSE)`` is repeated here even
#: though ``_SCAN`` already filtered: the scan and the write are separate
#: statements and, for a hand-run tool, separate invocations.
_FLAG = (
    "UPDATE alpha_event_ledger "
    "SET quarantined = TRUE, quarantine_reason = %(reason)s "
    "WHERE prediction_id = ANY(%(ids)s::uuid[]) "
    "AND NOT COALESCE(quarantined, FALSE)"
)

_RESTORE = (
    "UPDATE alpha_event_ledger "
    "SET quarantined = FALSE, quarantine_reason = NULL "
    "WHERE quarantine_reason = %(reason)s"
)

_COUNT_RESTORABLE = (
    "SELECT count(*) AS n FROM alpha_event_ledger WHERE quarantine_reason = %(reason)s"
)

#: Series points this pass does NOT purge. Reported so the gap is visible rather
#: than inferred from a silence.
_COUNT_SERIES_POINTS = (
    "SELECT count(*) AS n FROM model_performance_series WHERE domain = %(domain)s"
)


def classify(rows: list[tuple], audit: Any, sched: Any) -> dict[str, Any]:
    """Split scanned ledger rows into the wrong-day population and the rest.

    ``rows``: ``(prediction_id, model_id, model_version, contract_id, outcome)``.
    Returns the prediction_ids to flag, a per-model tally, and the reason
    breakdown for everything left alone.

    Pure with respect to the DATABASE — ``sched`` is the only I/O, and it is
    injected so the unit suite can drive every branch without the network.
    """
    to_flag: list[str] = []
    unresolved: dict[str, int] = {}
    per_model: dict[str, dict[str, int]] = {}
    detail: list[dict[str, Any]] = []
    n_checked = 0

    for prediction_id, model_id, model_version, contract_id, outcome in rows:
        key = f"{model_id} v{model_version}"
        tally = per_model.setdefault(key, {"scanned": 0, "checked": 0, "WRONG": 0})
        tally["scanned"] += 1

        if audit.is_non_team_ticker(contract_id):
            unresolved["non_team"] = unresolved.get("non_team", 0) + 1
            continue
        parsed = audit.parse_ticker(contract_id)
        if parsed is None:
            unresolved["unparsed"] = unresolved.get("unparsed", 0) + 1
            continue

        status, game = sched.find(parsed["date"], parsed["away"], parsed["home"])
        if status != "ok" or game is None:
            unresolved[status] = unresolved.get(status, 0) + 1
            continue

        # IMPORTED, not mirrored. Both of these used to be a second copy of the
        # audit's expressions living in this file, under a docstring claiming the
        # two tools "cannot drift" — which a copy is precisely free to do (panel
        # round 4: Kimi F3/Q3a and GLM Issue 1, independently). They are now the
        # audit's own functions, so widening its coercion set or changing its
        # winner derivation moves this script with it.
        winner = audit.winner_of(game, parsed)
        truth = winner == parsed["side"]
        recorded = audit.read_recorded_outcome(outcome)
        if recorded is None:
            # A settled row that records NO outcome has nothing to disagree with.
            # `str(None).lower()` is `"none"`, so the obvious coercion reads NULL
            # as a recorded LOSS and flags the row whenever statsapi says the side
            # won — quarantining an absent measurement as a wrong one, which is
            # the opposite of "this pass only flags what it can prove". `outcome`
            # IS nullable, so this is reachable (panel round 4: Kimi F5, GLM
            # Issue 4, DeepSeek Q4 — three legs).
            unresolved["no_outcome"] = unresolved.get("no_outcome", 0) + 1
            continue
        tally["checked"] += 1
        n_checked += 1
        if truth == recorded:
            continue

        tally["WRONG"] += 1
        to_flag.append(str(prediction_id))
        detail.append(
            {
                "prediction_id": str(prediction_id),
                "model": key,
                "contract_id": contract_id,
                "official_date": parsed["date"],
                "et_start": parsed["et_hhmm"],
                "late_start": parsed["et_hhmm"] >= "2000",
                "true_winner": winner,
                "side": parsed["side"],
                "recorded_outcome": recorded,
            }
        )

    return {
        "to_flag": to_flag,
        "detail": detail,
        "per_model": per_model,
        "unresolved": unresolved,
        "checked": n_checked,
        "scanned": len(rows),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--execute", action="store_true", help="apply (default: dry-run)")
    ap.add_argument(
        "--restore",
        action="store_true",
        help="UNFLAG the rows this script previously flagged (matched on quarantine_reason)",
    )
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    from sibyl.db import SibylDatabase

    # `SibylDatabase()` builds a config from dataclass DEFAULTS — including an
    # empty password — and fails only at connect time. `from_env()` is the
    # env-aware constructor.
    db = SibylDatabase.from_env()
    params: dict[str, Any] = {"domain": DOMAIN, "reason": REASON}

    # The reason stamp is a permanent on-disk key and the ONLY thing --restore
    # matches on. Log it verbatim on every run that reaches the database.
    logger.info("reason stamp: %s", REASON)

    if args.restore:
        with db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(_COUNT_RESTORABLE, params)
            n = int((cur.fetchone() or (0,))[0])
        logger.info("restore: %d row(s) carry this script's quarantine_reason", n)
        if not args.execute:
            logger.info("restore: DRY-RUN — pass --execute to apply")
            return 0
        if not n:
            logger.info("restore: nothing to do")
            return 0
        with db.transaction() as conn, conn.cursor() as cur:
            cur.execute(_RESTORE, params)
            restored = cur.rowcount or 0
        if restored != n:
            logger.warning(
                "restore: scan counted %d row(s) but %d were un-flagged — the set changed "
                "between the scan and the write (another pass, or a manual edit?).",
                n,
                restored,
            )
        logger.info("restore: un-flagged %d row(s); they re-enter every scoreboard read", restored)
        return 0

    audit = load_audit()
    sched = audit._Schedule()  # noqa: SLF001 — the oracle's lookup, used deliberately

    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(_SCAN, params)
        rows = list(cur.fetchall())
        cur.execute(_COUNT_SERIES_POINTS, params)
        n_series = int((cur.fetchone() or (0,))[0])

    if not rows:
        logger.info("no un-quarantined settled KXMLBGAME rows in domain=%s — nothing to do", DOMAIN)
        return 0

    result = classify(rows, audit, sched)

    # FAIL CLOSED. A day whose lookup failed is a row whose verdict we do not
    # have, and flagging the rows that happened to resolve while reporting a
    # count that looks like the whole population is precisely the failure the
    # audit's own BROKEN exit exists to prevent.
    if sched.failed_days:
        logger.error(
            "REFUSING: %d statsapi day lookup(s) failed (%s). The population is only "
            "knowable when every lookup succeeded — a partial pass would flag some "
            "contaminated rows, leave the rest in measurement, and report a number that "
            "looks complete. Nothing was written. Re-run when statsapi is reachable.",
            len(sched.failed_days),
            ", ".join(sorted(sched.failed_days)),
        )
        return 1

    to_flag = result["to_flag"]
    logger.info("quarantine scan — domain=%s", DOMAIN)
    logger.info("  scanned (settled, KXMLBGAME, not already quarantined): %d", result["scanned"])
    logger.info("  verified against statsapi: %d", result["checked"])
    logger.info("  TO FLAG (recorded outcome != the real game's result): %d", len(to_flag))
    for key in sorted(result["per_model"]):
        s = result["per_model"][key]
        logger.info(
            "    %-28s scanned=%d checked=%d WRONG=%d", key, s["scanned"], s["checked"], s["WRONG"]
        )
    if result["unresolved"]:
        logger.info("  NOT FLAGGED because no verdict could be produced:")
        for reason in sorted(result["unresolved"]):
            logger.info("    %-24s %d", reason, result["unresolved"][reason])
        logger.warning(
            "    ^ %d row(s) could not be verified and are being LEFT IN MEASUREMENT. That "
            "is not evidence they are correct: an unresolvable row is correlated with the "
            "defect rather than independent of it — a postponement shifts a date AND makes "
            "the game hard to resolve. This pass flags only what it can prove.",
            sum(result["unresolved"].values()),
        )
    logger.info("  model_performance_series points for domain=%s: %d", DOMAIN, n_series)

    if not args.execute:
        logger.info("DRY-RUN — pass --execute to flag them")
        return 0

    if not to_flag:
        logger.info("nothing to do")
        return 0

    with db.transaction() as conn, conn.cursor() as cur:
        cur.execute(_FLAG, {**params, "ids": to_flag})
        flagged = cur.rowcount or 0
    logger.info("flagged %d row(s) quarantined (expected %d)", flagged, len(to_flag))
    if flagged != len(to_flag):
        # The approval model is "the operator reads a count, then runs the
        # write". The scan and the write are deliberately not one transaction —
        # the real flow is two invocations minutes apart, so no transaction can
        # span the gap that matters. Detection is the honest closure.
        logger.warning(
            "MISMATCH: the scan identified %d row(s) but %d were flagged. The population "
            "changed between the scan and the write. Re-run the dry-run and reconcile "
            "before treating this pass as the approved one.",
            len(to_flag),
            flagged,
        )
    if n_series:
        logger.warning(
            "model_performance_series still holds %d point(s) for domain=%s. Quarantine is a "
            "forward guard on the READS: any point already built from the rows just flagged "
            "survives this pass. Unlike the MLB lookahead pass, this one does NOT purge the "
            "domain — those points are built overwhelmingly from rows that are correct. "
            "Rebuilding is `scripts/rescore_scoreboard.py`, and it is an operator decision.",
            n_series,
            DOMAIN,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
