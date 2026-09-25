#!/usr/bin/env python3
"""Backfill ``alpha_event_ledger.prob_convention`` on PROVABLE history (pconv PR-2).

Migration 071 (#2330) records WHICH EVENT each row's ``predicted_prob`` is a probability of.
It labels every pre-071 row ``'unknown'``. This tool upgrades exactly the historic rows whose
label the measurement PROVED from code history
(``docs/process/2026-09-24-prob-convention/MEASUREMENT_TABLE.md``; the rules are its
adjudicated ``q3_classify.sql``). Every other row stays ``'unknown'``.

WHAT A RULE MAY USE
-------------------
Identity and time only:
- strategy, model, side, ``record_only``, ``strike_type``;
- the contract id's shape and the expiry its ticker encodes;
- journal- or reflog-proven restart timestamps.

**No rule reads ``predicted_prob``** (pinned by test). A rule never infers a label from the
data's own distribution.

WHAT A LABEL MEANS (identity, never validity)
---------------------------------------------
- ``p_yes``: P(this contract settles YES).
- ``not_p_yes``: a proven DIFFERENT event (the wrong period, geometry, team or expiry).
- ``not_probability``: the equities rank-only NaN.

A row whose orientation is proven but whose VALIDITY is suspect stays ``'unknown'``. That
covers rows stamped at or after close, and tte=0 windows whose running code is unproven.
"Hold" rules claim those rows first, in the table's order.

PROOF HORIZON
-------------
A rule can only speak for rows written by code whose P(YES) path the measurement traced.
- Bounded periods (crypto, MLB, NFL v4, pre-epoch weather) carry their own ``until``.
- Open-ended rules (weather after the 207ccb271 restart, NFL lf4 moneyline, the economics
  wrong-event rules, the equities slate) end at :data:`PROOF_HORIZON`.

The evidence for the open-ended rules, 2026-09-25:
- gmk's checkout moved ``e09bbe229`` (2026-09-20 16:26Z) → ``4345086bf`` (09-23 23:53Z) →
  ``86742bab7`` (09-24 20:09Z, reflog), and every paper daemon restarted at 09-24 21:24Z.
- ``git log e09bbe229..9fb96f1d6`` over the prediction-path files touches only the
  settlement path: #2313's ``settle_reason`` plus ``factory.py`` settlers (#2320, #2297).
- So every row up to the horizon was written by code whose prediction path equals the one
  the tracers read at ``9fb96f1d6``.

Rows after the horizon are reported, never labelled. ``PROOF_HORIZON`` is set at deploy
time to migration 071's deploy restart. Until then it is unset, ``--apply`` refuses, and the
dry-run reports against ``PROVEN_THROUGH``.

This is BY DESIGN, not an unusable tool. The horizon is a measurement of an event that has
not happened yet, so it arrives as a COMMITTED follow-up (pconv PR-2b, drafted, gated on the
071 deploy). The operator's checkout therefore stays clean and :func:`checkout_sha` stamps the
commit that carries the horizon. An operator never edits the constant locally: a modified
copy of this file is refused.

USAGE (operator; after 071 is applied)
--------------------------------------
    .venv/bin/python scripts/backfill_prob_convention.py                  # dry-run (default)
    .venv/bin/python scripts/backfill_prob_convention.py --samples 3      # + example ids
    .venv/bin/python scripts/backfill_prob_convention.py --apply
    .venv/bin/python scripts/backfill_prob_convention.py \
        --revert-basis 'backfill:<rule>@<sha>' --apply

``--apply`` touches ONLY rows still ``'unknown'``. It works in bounded batches, one
transaction each (``statement_timeout``, ``lock_timeout``), and stamps each row with
``prob_convention_basis = 'backfill:<rule>@<sha>'``. The ``<sha>`` is this checkout's HEAD,
and the tool refuses to apply from a modified copy of itself. A rule later found wrong
reverts on exactly its rows with ``--revert-basis``, which also refuses any basis that is
not a ``backfill:`` one: it never touches a writer's label.

BASIS VOCABULARY
----------------
``backfill:<rule>@<sha>`` is written and reverted ONLY by this tool, and it is deliberately NOT
in ``sibyl.learning.prob_convention.KNOWN_BASES``.
That registry validates WRITER declarations on the INSERT path (``alpha_event_ledger.py``); this
tool writes by UPDATE, and migration 071's CHECK asks only for a non-blank basis. A consumer
(pconv PR-3) therefore filters on ``prob_convention``, never on basis membership: the basis
says who vouched, the label says what the probability is of.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

#: The journal-proven restart of `sibyl-paper-weather` onto 207ccb271, the cell geometry.
#: It equals `research.weather_fitness.WEATHER_FITNESS_EPOCH_UTC`, derived independently
#: and pinned equal by test.
WEATHER_EPOCH = datetime(2026, 9, 20, 16, 28, 15, tzinfo=UTC)

#: How far the code-history proof reached when this file was written (see the module
#: docstring): gmk's running code was unchanged on the prediction path through here.
PROVEN_THROUGH = datetime(2026, 9, 25, 14, 38, 18, tzinfo=UTC)

#: Where open-ended rules END for ``--apply``. It is set AT DEPLOY TIME to the restart that put
#: migration 071's writers live (read from the weather traders' ``ExecMainStartTimestamp``).
#: After that restart the writers label their own rows, so the backfill leaves no gap and
#: never reaches past code it did not trace. It must be the FIRST restart after the 09-24
#: 21:24Z restart onto ``86742bab7``: a restart onto any other code first would be the
#: horizon instead. ``None`` = not deployed yet, and ``--apply`` refuses (as it does for a
#: horizon in the future), so no run can guess it. The dry-run reports against
#: ``PROVEN_THROUGH`` meanwhile.
PROOF_HORIZON: datetime | None = None

LABELS = frozenset({"p_yes", "not_p_yes", "not_probability", "unknown"})

BATCH_DEFAULT = 5_000
WINDOW = timedelta(days=1)
_SESSION = (
    "SET LOCAL statement_timeout = '120s'",
    "SET LOCAL lock_timeout = '3s'",
    "SET LOCAL max_parallel_workers_per_gather = 2",
)


@dataclass(frozen=True)
class Rule:
    """One row class of the adjudicated table. ``when`` is SQL over the derived columns of
    :data:`_DERIVED` and never reads ``predicted_prob``. Rules are evaluated in order and the
    FIRST match wins, exactly as the measurement's ``CASE``."""

    name: str
    label: str
    when: str


_CRYPTO_LADDER = "strategy IN ('crypto_full_ladder','shadow_forecaster') AND record_only"
_CRYPTO_PERIOD = "predicted_at < '2026-08-30T00:00:00Z'"  # last analysed row 08-29T12:40Z
_DIRECTIONAL_PERIOD = "predicted_at < '2026-07-16T00:00:00Z'"  # last row 07-15T21:05Z
_MLB_PERIOD = "predicted_at < '2026-08-09T00:00:00Z'"  # last row 08-08T12:23Z; config-pinned off
_MLB_TEAM = "split_part(contract_id,'-',3)"
_MLB_AWAY = f"mlbblk[1] LIKE {_MLB_TEAM} || '%'"
_MLB_HOME = f"mlbblk[1] LIKE '%' || {_MLB_TEAM}"
_MLB_F92_RUNNING = "predicted_at >= '2026-07-03T00:19:40Z'"  # first proven post-f92 process

RULES: tuple[Rule, ...] = (
    # ── equities ───────────────────────────────────────────────────────────────────────
    Rule(
        "eq_rank_only_nan",
        "not_probability",
        "domain='equities' AND strategy='equities_slate'",
    ),
    # ── crypto ─────────────────────────────────────────────────────────────────────────
    Rule("crypto_unparsed_ticker", "unknown", "domain='crypto' AND expiry_et IS NULL"),
    Rule(
        "crypto_ensemble_row_mixture", "unknown", "domain='crypto' AND strategy='signal_ensemble'"
    ),
    Rule(
        "crypto_shadow_observe_mixed_parse_and_intrinsic",
        "unknown",
        "domain='crypto' AND strategy='shadow_forecaster' AND NOT record_only",
    ),
    Rule("crypto_post_close_validity", "unknown", "domain='crypto' AND predicted_at >= expiry_et"),
    Rule(
        "crypto_ladder_evening_wrong_expiry_tte0",
        "not_p_yes",
        f"domain='crypto' AND {_CRYPTO_LADDER} AND evening "
        "AND predicted_at < '2026-07-15T21:23:49Z'",
    ),
    Rule(
        "crypto_ladder_evening_fix_unproven_running",
        "unknown",
        f"domain='crypto' AND {_CRYPTO_LADDER} AND evening "
        "AND predicted_at < '2026-08-02T10:48:06.452464Z'",
    ),
    Rule(
        "crypto_ladder_venue_geometry",
        "p_yes",
        f"domain='crypto' AND {_CRYPTO_LADDER} AND {_CRYPTO_PERIOD}",
    ),
    Rule(
        "crypto_directional_evening_lognormal_era_unproven",
        "unknown",
        "domain='crypto' AND strategy='directional' AND evening "
        "AND predicted_at >= '2026-07-14T23:33:16Z'",
    ),
    Rule(
        "crypto_directional_between",
        "p_yes",
        f"domain='crypto' AND strategy='directional' AND strike_type='between' "
        f"AND {_DIRECTIONAL_PERIOD}",
    ),
    Rule(
        "crypto_directional_tail_venue_proven_by_letter",
        "p_yes",
        "domain='crypto' AND strategy='directional' "
        "AND ((strike_type='less' AND letter='T') OR (strike_type='greater' AND letter='B')) "
        f"AND {_DIRECTIONAL_PERIOD}",
    ),
    Rule(
        "crypto_directional_tail_letter_ambiguous",
        "unknown",
        "domain='crypto' AND strategy='directional'",
    ),
    # ── economics (the experts never loaded; rule_based throughout) ───────────────────
    Rule("econ_cpi_yoy_vs_mom", "not_p_yes", "domain='economics' AND contract_id LIKE 'KXCPI-%'"),
    Rule(
        "econ_fed_h25_parsed_as_hold",
        "not_p_yes",
        "domain='economics' AND contract_id ~ '^KXFEDDECISION-.*-H25$'",
    ),
    Rule(
        "econ_strikeless_event_id",
        "not_p_yes",
        "domain='economics' AND contract_id ~ '^KX(PAYROLLS|RATECUTCOUNT)-[^-]+$'",
    ),
    Rule(
        "econ_gdp_q1_priced_as_next_print",
        "not_p_yes",
        "domain='economics' AND contract_id LIKE 'KXGDP-26Q1-%'",
    ),
    Rule("econ_rule_based_plus_unrecorded_tracker", "unknown", "domain='economics'"),
    # ── weather ────────────────────────────────────────────────────────────────────────
    Rule(
        "weather_cell_geometry_207ccb271_running",
        "p_yes",
        "domain='weather' AND strategy IN ('directional','weather_baseline') "
        "AND predicted_at >= %(weather_epoch)s",
    ),
    Rule(
        "weather_survival_not_cell",
        "not_p_yes",
        "domain='weather' AND strategy IN ('directional','weather_baseline') "
        "AND predicted_at < %(weather_epoch)s",
    ),
    # ── nfl ────────────────────────────────────────────────────────────────────────────
    Rule(
        "nfl_v4_season_future_as_single_game",
        "not_p_yes",
        "domain='nfl' AND model_id='nfl_v4' AND predicted_at < '2026-07-09T00:00:00Z'",
    ),
    Rule(
        "nfl_lf4_ticker_team",
        "p_yes",
        "domain='nfl' AND model_id='nfl_lf4_20260711' AND contract_id LIKE 'KXNFLGAME-%'",
    ),
    # ── mlb (#2315: the away slot is priced with P(home wins)) ────────────────────────
    Rule("mlb_unparsed", "unknown", "domain='mlb' AND mlbblk IS NULL"),
    Rule(
        "mlb_away_slot_home_frame",
        "not_p_yes",
        f"domain='mlb' AND {_MLB_AWAY} AND {_MLB_PERIOD} AND (side='yes' OR {_MLB_F92_RUNNING})",
    ),
    Rule("mlb_away_slot_pre_f92_mix", "unknown", f"domain='mlb' AND {_MLB_AWAY}"),
    Rule(
        "mlb_home_slot",
        "p_yes",
        f"domain='mlb' AND {_MLB_HOME} AND {_MLB_PERIOD} AND (side='yes' OR {_MLB_F92_RUNNING})",
    ),
    Rule("mlb_home_slot_pre_f92_mix", "unknown", f"domain='mlb' AND {_MLB_HOME}"),
)

#: The identity columns and the ticker-derived fields every rule reads, from ONE window of
#: still-'unknown' rows. `predicted_prob` is deliberately not selected.
_DERIVED = r"""
WITH base AS (
  SELECT prediction_id, domain, strategy, side, record_only, model_id, contract_id,
         predicted_at, strike_type,
         substring(split_part(contract_id, '-',
                   array_length(string_to_array(contract_id, '-'), 1)) FROM 1 FOR 1) AS letter,
         regexp_match(split_part(contract_id, '-', 2),
                      '^(\d{2})([A-Z]{3})(\d{2})(\d{2})$') AS ev,
         regexp_match(split_part(contract_id, '-', 2),
                      '^\d{2}[A-Z]{3}\d{2}\d{4}([A-Z]+)$') AS mlbblk
  FROM alpha_event_ledger
  WHERE prob_convention = 'unknown'
    AND domain = %(domain)s
    AND predicted_at >= %(start)s AND predicted_at < %(end)s
), derived AS (
  SELECT base.*,
    CASE WHEN domain = 'crypto' AND ev IS NOT NULL THEN
      make_timestamptz(2000 + ev[1]::int,
        array_position(ARRAY['JAN','FEB','MAR','APR','MAY','JUN','JUL','AUG','SEP','OCT','NOV','DEC'],
                       ev[2]),
        ev[3]::int, ev[4]::int, 0, 0, 'America/New_York') END AS expiry_et,
    CASE WHEN domain = 'crypto' AND ev IS NOT NULL THEN ev[4]::int BETWEEN 20 AND 23 END AS evening
  FROM base
), classified AS (
  SELECT prediction_id, contract_id, predicted_at, __CASE__ AS rule_label FROM derived
)
"""


def _escape_literal_percent(sql: str) -> str:
    """psycopg2 pyformat: a literal ``%`` (a LIKE wildcard) must be ``%%``; the named
    placeholders ``%(name)s`` stay as they are."""
    return re.sub(r"%(?!\()", "%%", sql)


def case_sql(rules: tuple[Rule, ...] = RULES) -> str:
    """The ordered CASE: a beyond-horizon hold first, then the rules, else 'unclassified'."""
    arms = ["WHEN predicted_at >= %(horizon)s THEN 'unknown|beyond_proof_horizon'"]
    arms += [f"WHEN {_escape_literal_percent(r.when)} THEN '{r.label}|{r.name}'" for r in rules]
    return "CASE " + " ".join(arms) + " ELSE 'unknown|unclassified' END"


def derived_sql(rules: tuple[Rule, ...] = RULES) -> str:
    return _DERIVED.replace("__CASE__", case_sql(rules))


DRY_RUN_SQL = derived_sql() + "SELECT rule_label, count(*) FROM classified GROUP BY rule_label"
SAMPLES_SQL = derived_sql() + (
    "SELECT rule_label, contract_id FROM ("
    "  SELECT rule_label, contract_id, "
    "         row_number() OVER (PARTITION BY rule_label ORDER BY contract_id) AS n"
    "  FROM classified) s WHERE n <= %(samples)s"
)
#: One batch. It returns ONE row: how many rows it PICKED, and the rule of each row it
#: UPDATED. The two differ when the ``'unknown'`` recheck skips a picked row that another
#: transaction labelled after this statement's snapshot. The loop ends on an empty PICK, never
#: on a short or empty update: a batch the recheck emptied is not the end of the window
#: (PR-2 panel round 1). A picked row always leaves the pick set, either labelled here or labelled
#: by the other transaction, so the loop terminates. The pick order is fixed, so a re-run
#: from the same state takes the same batches. ``MATERIALIZED`` is explicit although PG 16
#: already materializes a CTE referenced twice (the plans are identical): ``picked`` must
#: count the SAME rows the UPDATE considered, and the keyword keeps that true if the second
#: reference is ever edited away.
APPLY_SQL = derived_sql() + (
    ", pick AS MATERIALIZED ("
    "  SELECT prediction_id, split_part(rule_label, '|', 1) AS label,"
    "         split_part(rule_label, '|', 2) AS rule"
    "  FROM classified WHERE split_part(rule_label, '|', 1) <> 'unknown'"
    "  ORDER BY predicted_at, prediction_id"
    "  LIMIT %(batch)s)"
    ", upd AS ("
    " UPDATE alpha_event_ledger a"
    " SET prob_convention = pick.label,"
    "     prob_convention_basis = 'backfill:' || pick.rule || '@' || %(sha)s"
    " FROM pick"
    " WHERE a.prediction_id = pick.prediction_id AND a.prob_convention = 'unknown'"
    " RETURNING pick.rule)"
    " SELECT (SELECT count(*) FROM pick),"
    "        COALESCE((SELECT array_agg(rule) FROM upd), ARRAY[]::text[])"
)
#: The same shape as :data:`APPLY_SQL`: (picked, updated). The loop ends on an empty pick.
REVERT_SQL = (
    "WITH pick AS MATERIALIZED ("
    "  SELECT prediction_id FROM alpha_event_ledger"
    "  WHERE domain = %(domain)s AND predicted_at >= %(start)s AND predicted_at < %(end)s"
    "    AND prob_convention_basis = %(basis)s"
    "  ORDER BY predicted_at, prediction_id"
    "  LIMIT %(batch)s)"
    ", upd AS ("
    " UPDATE alpha_event_ledger a SET prob_convention = 'unknown', prob_convention_basis = NULL"
    " FROM pick WHERE a.prediction_id = pick.prediction_id"
    "   AND a.prob_convention_basis = %(basis)s"
    " RETURNING 1)"
    " SELECT (SELECT count(*) FROM pick), (SELECT count(*) FROM upd)"
)
_DOMAINS_SQL = (
    "SELECT domain, min(predicted_at), max(predicted_at) FROM alpha_event_ledger "
    "WHERE {where} GROUP BY domain ORDER BY domain"
)


def dry_run_horizon() -> datetime:
    return PROOF_HORIZON if PROOF_HORIZON is not None else PROVEN_THROUGH


def apply_horizon(now: datetime | None = None) -> datetime:
    """The horizon ``--apply`` may use: set, and not in the future, or refused."""
    if PROOF_HORIZON is None:
        raise SystemExit(
            "refusing to apply: PROOF_HORIZON is unset. It is set to migration 071's deploy "
            "restart once the operator has deployed it (see the module docstring)"
        )
    if PROOF_HORIZON > (now or datetime.now(UTC)):
        raise SystemExit(f"refusing to apply: PROOF_HORIZON {PROOF_HORIZON} is in the future")
    return PROOF_HORIZON


def _params(
    domain: str, start: datetime, end: datetime, *, horizon: datetime, **extra: Any
) -> dict[str, Any]:
    return {
        "domain": domain,
        "start": start,
        "end": end,
        "horizon": horizon,
        "weather_epoch": WEATHER_EPOCH,
        **extra,
    }


def _windows(lo: datetime, hi: datetime) -> Iterator[tuple[datetime, datetime]]:
    """Day windows covering [lo, hi], so every statement touches a bounded slice of the
    (domain, predicted_at) index."""
    start = lo.replace(hour=0, minute=0, second=0, microsecond=0)
    while start <= hi:
        yield start, start + WINDOW
        start += WINDOW


def _begin(cur: Any, *, read_only: bool) -> None:
    if read_only:
        cur.execute("SET TRANSACTION READ ONLY")
    for stmt in _SESSION:
        cur.execute(stmt)


def _spans(db: Any, where: str, params: tuple[Any, ...] = ()) -> list[tuple[str, Any, Any]]:
    with db.transaction() as conn, conn.cursor() as cur:
        _begin(cur, read_only=True)
        cur.execute(_DOMAINS_SQL.format(where=where), params)
        return [(d, lo, hi) for d, lo, hi in cur.fetchall() if lo is not None]


def dry_run(db: Any, *, samples: int = 0) -> tuple[Counter[str], dict[str, list[str]]]:
    """Per ``label|rule`` counts over every still-'unknown' row (read-only transactions)."""
    counts: Counter[str] = Counter()
    examples: dict[str, list[str]] = {}
    horizon = dry_run_horizon()
    for domain, lo, hi in _spans(db, "prob_convention = 'unknown'"):
        for start, end in _windows(lo, hi):
            with db.transaction() as conn, conn.cursor() as cur:
                _begin(cur, read_only=True)
                cur.execute(DRY_RUN_SQL, _params(domain, start, end, horizon=horizon))
                for rule_label, n in cur.fetchall():
                    counts[rule_label] += int(n)
                if samples:
                    cur.execute(
                        SAMPLES_SQL, _params(domain, start, end, horizon=horizon, samples=samples)
                    )
                    for rule_label, cid in cur.fetchall():
                        got = examples.setdefault(rule_label, [])
                        if len(got) < samples:
                            got.append(cid)
    return counts, examples


#: A commit sha as ``checkout_sha`` stamps it (``--short=9``, longer when ambiguous).
_SHA = r"[0-9a-f]{7,40}"
#: Exactly the bases :func:`apply` can write: a LABELLING rule of this rule set and a sha. A
#: rule found wrong is reverted BEFORE it is removed from ``RULES`` (or from the checkout that
#: applied it): a basis naming no rule here is refused.
_REVERTABLE = re.compile(
    rf"backfill:(?:{'|'.join(re.escape(r.name) for r in RULES if r.label != 'unknown')})@{_SHA}"
)


def _apply_batch(
    db: Any, domain: str, start: datetime, end: datetime, *, horizon: datetime, batch: int,
    sha: str,
) -> tuple[int, list[str]]:  # fmt: skip
    """ONE batch, one committed transaction: (rows picked, rule of each row updated)."""
    with db.transaction() as conn, conn.cursor() as cur:
        _begin(cur, read_only=False)
        cur.execute(APPLY_SQL, _params(domain, start, end, horizon=horizon, batch=batch, sha=sha))
        picked, rules = cur.fetchone()
    return int(picked), list(rules)


def apply(db: Any, *, sha: str, batch: int = BATCH_DEFAULT) -> Counter[str]:
    """Label every provable still-'unknown' row: one committed transaction per batch."""
    if not isinstance(sha, str) or not re.fullmatch(_SHA, sha):
        # every basis this writes must be one --revert-basis accepts
        raise ValueError(f"a basis needs the rule set's sha (7-40 lowercase hex), got {sha!r}")
    horizon = apply_horizon()
    done: Counter[str] = Counter()
    for domain, lo, hi in _spans(db, "prob_convention = 'unknown'"):
        for start, end in _windows(lo, hi):
            while True:
                picked, rules = _apply_batch(
                    db, domain, start, end, horizon=horizon, batch=batch, sha=sha
                )
                for rule in rules:
                    done[rule] += 1
                if not picked:
                    break
    return done


def check_revertable(basis: str) -> None:
    """Only a ``backfill:<rule>@<sha>`` basis may be reverted: never a writer's label. A FULL
    match, so a writer basis that merely carries an '@' cannot pass."""
    if not isinstance(basis, str) or not _REVERTABLE.fullmatch(basis):
        raise ValueError(f"refusing to revert {basis!r}: only a 'backfill:<rule>@<sha>' basis")


def revert(db: Any, *, basis: str, batch: int = BATCH_DEFAULT) -> int:
    """Reset exactly the rows stamped ``basis`` to ('unknown', NULL). Backfill bases only."""
    check_revertable(basis)
    total = 0
    for domain, lo, hi in _spans(db, "prob_convention_basis = %s", (basis,)):
        for start, end in _windows(lo, hi):
            while True:
                picked, n = _revert_batch(db, domain, start, end, basis=basis, batch=batch)
                total += n
                if not picked:
                    break
    return total


def _revert_batch(
    db: Any, domain: str, start: datetime, end: datetime, *, basis: str, batch: int
) -> tuple[int, int]:
    """ONE batch, one committed transaction: (rows picked, rows reset)."""
    with db.transaction() as conn, conn.cursor() as cur:
        _begin(cur, read_only=False)
        cur.execute(
            REVERT_SQL,
            {"domain": domain, "start": start, "end": end, "basis": basis, "batch": batch},
        )
        picked, n = cur.fetchone()
    return int(picked), int(n)


def checkout_sha() -> str:
    """HEAD of the checkout this script runs from. Refused if THIS file is modified: the
    stamped sha must describe the rules that ran."""
    here = Path(__file__).resolve()
    repo = here.parent.parent

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    if git("status", "--porcelain", "--untracked-files=no", "--", str(here)):
        raise SystemExit(f"refusing: {here.name} is modified; the basis sha would lie")
    return git("rev-parse", "--short=9", "HEAD")


def _report(counts: Counter[str], examples: dict[str, list[str]]) -> None:
    by_label: Counter[str] = Counter()
    state = (
        f"PROOF_HORIZON {PROOF_HORIZON.isoformat()}"
        if PROOF_HORIZON is not None
        else f"PROOF_HORIZON unset (dry-run uses PROVEN_THROUGH {PROVEN_THROUGH.isoformat()}; "
        "--apply refuses)"
    )
    print(f"{state}; weather epoch {WEATHER_EPOCH.isoformat()}")
    print(f"{'label':<16} {'rule':<52} {'rows':>10}")
    for rule_label, n in sorted(counts.items()):
        label, rule = rule_label.split("|", 1)
        by_label[label] += n
        print(f"{label:<16} {rule:<52} {n:>10,}")
        for cid in examples.get(rule_label, []):
            print(f"{'':<16}   e.g. {cid}")
    print("totals: " + ", ".join(f"{k} {v:,}" for k, v in sorted(by_label.items())))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--apply", action="store_true", help="write (default: dry-run)")
    ap.add_argument("--revert-basis", help="reset rows stamped with this backfill basis")
    ap.add_argument("--samples", type=int, default=0, help="example contract ids per rule")
    ap.add_argument("--batch", type=int, default=BATCH_DEFAULT)
    args = ap.parse_args(argv)
    if args.batch <= 0:
        ap.error("--batch must be positive")

    # Refuse before touching git or the database.
    sha = ""
    if args.revert_basis is not None:  # '' is a (refused) basis, not an absent one
        try:
            check_revertable(args.revert_basis)
        except ValueError as exc:
            raise SystemExit(str(exc)) from None
    elif args.apply:
        apply_horizon()
        sha = checkout_sha()

    from sibyl.db import SibylDatabase

    db = SibylDatabase.from_env()
    if args.revert_basis is not None:
        if not args.apply:  # a revert's dry-run: count what it would reset
            with db.transaction() as conn, conn.cursor() as cur:
                _begin(cur, read_only=True)
                cur.execute(
                    "SELECT count(*) FROM alpha_event_ledger WHERE prob_convention_basis = %s",
                    (args.revert_basis,),
                )
                n = int(cur.fetchone()[0])
            print(f"dry-run: would reset {n:,} row(s) stamped {args.revert_basis!r}")
            return 0
        print(f"reset {revert(db, basis=args.revert_basis, batch=args.batch):,} row(s)")
        return 0
    if args.apply:
        done = apply(db, sha=sha, batch=args.batch)
        _report(Counter({f"applied|{k}": v for k, v in done.items()}), {})
        return 0
    counts, examples = dry_run(db, samples=args.samples)
    _report(counts, examples)
    return 0


if __name__ == "__main__":
    sys.exit(main())
