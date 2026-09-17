#!/usr/bin/env python3
"""Fill ``alpha_event_ledger.realized_value`` for the sports domains from the box score.

``realized_value`` is defined by migration 046 (DECISION 1) as the **TRUE observed
scalar** the contract is about — for weather, the actual NWS high temp — explicitly
*not* a value reconstructed from which strikes settled. Weather fills it on 100% of
settled rows. MLB and NFL fill it on **zero**: 1,283 and 208 settled rows that know
whether they won and do not know by how much.

For a moneyline contract ("team X wins") the observed scalar is the **signed margin
from the contract's perspective**::

    realized_value = (side team's score) - (opponent's score)

so the contract settles YES exactly when ``realized_value > 0``. That identity is
what makes this worth doing beyond the extra column: it turns every settled sports
row into a check of the ``outcome`` we recorded, and the check costs nothing extra
because the margin has to be computed anyway.

Why the score is fetched rather than joined
-------------------------------------------
``mlb_games`` and ``games`` already hold final scores, and joining them would be one
query. They are not used, on purpose. ``ingest_games.R`` filed each MLB game under
the UTC day of its first pitch rather than its local day, so every game starting at
or after 20:00 ET sat one day late — and the settler, joining our own table on the
ticker's ET date, silently matched the PREVIOUS NIGHT'S game between the same two
teams and wrote that result into ``outcome``. A backfill reading the same table
would have reproduced the same wrong answer and reported perfect agreement.

So the scalar comes from the upstream source in both cases — statsapi for MLB (via
the schedule client already written for ``audit_mlb_settled_outcomes.py``), ESPN's
public scoreboard for NFL — and shares no code with the settle path. This is the
ADR-031 test applied to a column: *if our parser is wrong about what this contract
settles, does this value still hold the right answer?* Here it does, because nothing
we wrote stands between the venue's box score and the number stored.

What is NOT claimed
-------------------
* This does not verify that the contract we scored is the contract Kalshi settled.
  That is the venue-determination check (ADR-031 §1.0), a different instrument.
  Agreement here means our recorded outcome matches the real game we believe the
  ticker names — a wrong ticker→game mapping agrees with itself.
* A tie (NFL, rare) leaves ``realized_value = 0`` and lands in its own bucket rather
  than being forced to a side. Kalshi's treatment of a tie is not assumed here.
* Unresolvable rows are reported separately and never folded into the agreement
  counts. An unmeasured row is not evidence of correctness.

Usage::

    python scripts/backfill_realized_value.py                  # dry run, both domains
    python scripts/backfill_realized_value.py --domain nfl     # one domain
    python scripts/backfill_realized_value.py --apply          # actually write
    python scripts/backfill_realized_value.py --json out.json

Exit codes — stated because nothing else states them::

    0  ran; every row whose outcome could be checked AGREED with the margin
    2  ran; found at least one disagreement (a SUCCESSFUL measurement, not a crash)
    1  BROKEN — could not measure: ledger unreadable, no rows matched, or a
       source lookup failed outright

The asymmetry is deliberate: 2 means "we looked and the ledger is wrong", 1 means
"we could not look".
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from audit_mlb_settled_outcomes import (  # noqa: E402
    _Schedule,
    is_non_team_ticker,
)
from audit_mlb_settled_outcomes import (
    parse_ticker as parse_mlb_ticker,
)

# ── NFL ticker grammar ────────────────────────────────────────────────────────
#
# KXNFLGAME-{YY}{MON}{DD}{AWAY}{HOME}-{TEAM}  — DATE ONLY, no HHMM (unlike MLB).
_NFL_TICKER = re.compile(
    r"^KXNFLGAME-(?P<yy>\d{2})(?P<mon>[A-Z]{3})(?P<dd>\d{2})"
    r"(?P<blob>[A-Z]+)-(?P<side>[A-Z]+)$"
)

_MONTHS = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
}

# ESPN's own abbreviations are canonical here because ESPN is the source. Kalshi
# agrees on every code observed in the ledger so far (LAR, LV, TB, KC, NO ...);
# the alias table exists for the ones where the two conventions are known to
# diverge, and is the first place to look when a ticker lands in `unparsed`.
_NFL_TEAMS = {
    "ARI",
    "ATL",
    "BAL",
    "BUF",
    "CAR",
    "CHI",
    "CIN",
    "CLE",
    "DAL",
    "DEN",
    "DET",
    "GB",
    "HOU",
    "IND",
    "JAX",
    "KC",
    "LAC",
    "LAR",
    "LV",
    "MIA",
    "MIN",
    "NE",
    "NO",
    "NYG",
    "NYJ",
    "PHI",
    "PIT",
    "SEA",
    "SF",
    "TB",
    "TEN",
    "WSH",
}
_NFL_ALIAS = {
    "WAS": "WSH",
    "JAC": "JAX",
    "LA": "LAR",
    "OAK": "LV",
    "SD": "LAC",
    "STL": "LAR",
}


def _nfl_canon(code: str) -> str:
    return _NFL_ALIAS.get(code, code)


def _split_nfl_blob(blob: str, side: str) -> tuple[str, str] | None:
    """``{AWAY}{HOME}`` with no separator; split so BOTH halves are known teams.

    Same rule as the MLB splitter and for the same reason: NFL codes are 2-3
    characters and concatenation is genuinely ambiguous (``NODET`` is NO+DET, but
    nothing in the text rules out a vocabulary where NOD and ET both exist). Both
    halves must resolve, the named side must be one of them, and the split must be
    UNIQUE — two valid splits means the ticker cannot be read from its text alone,
    which is reported rather than guessed.
    """
    hits = []
    for cut in range(2, len(blob) - 1):
        away, home = _nfl_canon(blob[:cut]), _nfl_canon(blob[cut:])
        if away in _NFL_TEAMS and home in _NFL_TEAMS and _nfl_canon(side) in (away, home):
            hits.append((away, home))
    return hits[0] if len(hits) == 1 else None


def parse_nfl_ticker(contract_id: str) -> dict[str, Any] | None:
    m = _NFL_TICKER.match(contract_id)
    if not m:
        return None
    mon = _MONTHS.get(m.group("mon"))
    if mon is None:
        return None
    split = _split_nfl_blob(m.group("blob"), m.group("side"))
    if split is None:
        return None
    away, home = split
    return {
        "date": f"20{m.group('yy')}-{mon:02d}-{int(m.group('dd')):02d}",
        "away": away,
        "home": home,
        "side": _nfl_canon(m.group("side")),
    }


class _EspnScoreboard:
    """ESPN public scoreboard, fetched BY DATE and cached per day.

    Standalone rather than reusing ``sibyl.domains.nfl.ingestion.scores_ingest``:
    that fetcher feeds the ``games`` table the settle path reads, and the point of
    this backfill is a value whose derivation shares nothing with that path.
    """

    URL = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard"

    def __init__(self, pause: float = 0.15) -> None:
        self._cache: dict[str, list[dict[str, Any]] | None] = {}
        self._pause = pause
        self.errors: list[str] = []

    def games_on(self, day: str) -> list[dict[str, Any]] | None:
        """Return final games for ``YYYY-MM-DD``; ``None`` when the fetch failed.

        ``None`` and ``[]`` are different facts and must not share a bucket: an
        empty list means ESPN has no game that day, a failure means we do not know.
        """
        if day in self._cache:
            return self._cache[day]
        url = f"{self.URL}?dates={day.replace('-', '')}"
        # NO User-Agent header. Measured 2026-09-17: this endpoint returns HTTP 403
        # for an explicit UA (both a browser string and a custom one) and 200 for
        # urllib's default. Setting a "polite" UA here silently breaks every fetch.
        try:
            time.sleep(self._pause)
            with urllib.request.urlopen(url, timeout=30) as resp:
                data = json.loads(resp.read().decode())
            # A 200 carrying a CHANGED SHAPE is not an empty schedule. Without this,
            # `data.get("events", [])` turns a payload rename into "no games that day"
            # -> every row `not_found` -> no WARN at all -> a clean-looking exit 0.
            if not isinstance(data, dict) or not isinstance(data.get("events"), list):
                # repr, NOT sorted(data): when `data` is a top-level JSON ARRAY -- the
                # exact shape this guard was added for -- sorted() raises TypeError on
                # unorderable elements, and TypeError is not in the except tuple below.
                # The guard would defeat itself, escaping as a traceback instead of
                # becoming the `fetch_failed` it is supposed to become.
                raise ValueError(
                    f"unexpected payload shape: {type(data).__name__} {repr(data)[:120]}"
                )
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
            # Say WHY on stderr. A swallowed error becomes an empty bucket that
            # reads exactly like "no games that day", and the run reports a clean
            # backfill having fetched nothing.
            self.errors.append(f"{day}: {type(exc).__name__}: {exc}")
            print(f"  WARN espn {day}: {type(exc).__name__}: {exc}", file=sys.stderr)
            self._cache[day] = None
            return None

        out: list[dict[str, Any]] = []
        for event in data.get("events", []):
            comps = event.get("competitions") or []
            if not comps:
                continue
            status = (event.get("status") or {}).get("type") or {}
            rec: dict[str, Any] = {"completed": bool(status.get("completed"))}
            for c in comps[0].get("competitors", []):
                abbr = _nfl_canon(((c.get("team") or {}).get("abbreviation") or "").upper())
                try:
                    score = int(c.get("score"))
                except (TypeError, ValueError):
                    score = None
                if c.get("homeAway") == "home":
                    rec["home"], rec["home_score"] = abbr, score
                else:
                    rec["away"], rec["away_score"] = abbr, score
            out.append(rec)
        self._cache[day] = out
        return out

    def find(self, day: str, away: str, home: str) -> tuple[str, dict[str, Any] | None]:
        games = self.games_on(day)
        if games is None:
            return "fetch_failed", None
        hits = [g for g in games if g.get("away") == away and g.get("home") == home]
        if not hits:
            return "not_found", None
        if len(hits) > 1:
            return "ambiguous", None
        g = hits[0]
        if not g["completed"] or g.get("home_score") is None or g.get("away_score") is None:
            return "not_final", None
        return "ok", g


# `side` (the model's traded side) is deliberately NOT selected. The verdict compares
# the CONTRACT-level `outcome` against the ticker's named team; which side we traded is
# irrelevant to whether the ledger recorded the right result, and selecting it invites a
# future reader to "fix" the comparison into using it.
_SETTLED_SQL = """
    SELECT prediction_id, model_id, model_version, contract_id,
           outcome, realized_value, quarantined
    FROM alpha_event_ledger
    WHERE domain = %s
      AND settled_at IS NOT NULL
      AND NOT is_backtest
    ORDER BY contract_id
"""

_UPDATE_SQL = """
    UPDATE alpha_event_ledger
    SET realized_value = %s
    WHERE prediction_id = %s AND realized_value IS NULL
"""


def _margin_for(side: str, away: str, home: str, away_score: int, home_score: int) -> int:
    """Signed margin from the CONTRACT's perspective (its named team minus the other)."""
    if side == home:
        return home_score - away_score
    return away_score - home_score


def _settled_yes(outcome: Any) -> bool:
    """Did this contract settle YES? ONE predicate, every call site.

    psycopg2 hands back a bool, but the column has carried ``'t'``/``'f'`` text through
    enough paths that the string forms are accepted. It lives here because the tie path
    and the generic path each had their own copy, and two implementations of one
    predicate is precisely the drift `_record_tie` was written to eliminate.

    CALLERS MUST ``None``-CHECK FIRST. ``_settled_yes(None)`` returns False rather than
    raising, so an unguarded caller would read a missing outcome as "settled NO" — a
    fabricated verdict, which is the exact failure class this script exists to catch.
    Both current call sites bucket ``outcome is None`` as ``outcome_null`` before
    reaching here.
    """
    return str(outcome).lower() in ("t", "true", "1", "yes")


def _record_tie(
    *,
    pred_id: Any,
    outcome: Any,
    contract_id: str,
    model_id: str,
    model_version: int,
    parsed: dict[str, Any],
    score: str,
    quar: Any,
    counts: dict[str, int],
    updates: list[tuple[float, Any]],
    disagreements: list[dict[str, Any]],
) -> None:
    """Record a level final. ONE implementation, reached by both sports.

    The two paths arrive here differently — MLB's client returns a dedicated ``"tied"``
    status and never ``"ok"``, NFL's returns ``"ok"`` and the margin computes to zero —
    and there is no tie in the production data or the fixtures, so a divergence between
    them would surface months from now as a surprise. Sharing the body is what makes
    them the same by construction rather than by two comments agreeing.

    A tie is RESOLVED, not a gap: the margin is genuinely zero. That means the identity
    ``outcome == (realized_value > 0)`` applies, and a contract recorded as having
    settled YES on a level final is a real anomaly — it is reported as a disagreement
    rather than absorbed into the ``tie`` bucket.
    """
    counts["resolved"] += 1
    updates.append((0.0, pred_id))
    if outcome is None:
        counts["outcome_null"] += 1
        return
    if not _settled_yes(outcome):
        counts["tie"] += 1
        return
    counts["disagree"] += 1
    disagreements.append(
        {
            "contract_id": contract_id,
            "model": f"{model_id} v{model_version}",
            "side_team": parsed["side"],
            "matchup": f"{parsed['away']}@{parsed['home']}",
            "date": parsed["date"],
            "score": score,
            "margin": 0,
            "recorded_outcome": True,
            "implied_outcome": False,
            "quarantined": bool(quar),
        }
    )


def _process_domain(domain: str, db: Any, limit: int) -> dict[str, Any]:
    rows = db.fetch_all(_SETTLED_SQL, (domain,))
    if limit:
        rows = rows[:limit]
    counts: dict[str, int] = defaultdict(int)
    disagreements: list[dict[str, Any]] = []
    updates: list[tuple[float, Any]] = []

    sched: Any = _Schedule() if domain == "mlb" else _EspnScoreboard()

    for pred_id, model_id, model_version, contract_id, outcome, rv, quar in rows:
        counts["settled"] += 1
        if quar:
            counts["quarantined_seen"] += 1  # counted, never filtered
        if rv is not None:
            counts["already_present"] += 1
            continue

        if domain == "mlb":
            if is_non_team_ticker(contract_id):
                counts["non_team"] += 1
                continue
            p = parse_mlb_ticker(contract_id)
        else:
            p = parse_nfl_ticker(contract_id)
        if p is None:
            counts["unparsed"] += 1
            continue

        status, game = sched.find(p["date"], p["away"], p["home"])
        if status == "tied":
            # The MLB client reports a level final as its own status and never returns
            # "ok" for it, so a tie would otherwise land in `unresolved` and never get
            # the 0.0 the docstring promises. Honour it exactly as the NFL `margin == 0`
            # path below does -- including the `outcome` checks, because a tie is a
            # RESOLVED observation and resolved rows are the ones subject to the
            # identity. Bucketing every tie as `tie` unconditionally would make a
            # contract that settled YES on a tied game -- a real anomaly -- invisible.
            _record_tie(
                pred_id=pred_id,
                outcome=outcome,
                contract_id=contract_id,
                model_id=model_id,
                model_version=model_version,
                parsed=p,
                score="tied",
                quar=quar,
                counts=counts,
                updates=updates,
                disagreements=disagreements,
            )
            continue
        if status != "ok" or game is None:
            counts[status] += 1
            continue

        if domain == "mlb":
            away_score = int(game["teams"]["away"]["score"])
            home_score = int(game["teams"]["home"]["score"])
        else:
            away_score, home_score = int(game["away_score"]), int(game["home_score"])

        margin = _margin_for(p["side"], p["away"], p["home"], away_score, home_score)

        # The tie check comes BEFORE the generic record, not after: `_record_tie` does
        # the whole job (resolved, the 0.0 update, and the verdict), so incrementing
        # here first double-counted every tie — caught by
        # test_a_tie_writes_zero_and_is_resolved, which is the reason these tests exist.
        if margin == 0:
            _record_tie(
                pred_id=pred_id,
                outcome=outcome,
                contract_id=contract_id,
                model_id=model_id,
                model_version=model_version,
                parsed=p,
                score=f"{away_score}-{home_score}",
                quar=quar,
                counts=counts,
                updates=updates,
                disagreements=disagreements,
            )
            continue

        updates.append((float(margin), pred_id))
        counts["resolved"] += 1
        if outcome is None:
            counts["outcome_null"] += 1
            continue
        recorded = _settled_yes(outcome)
        if recorded == (margin > 0):
            counts["agree"] += 1
        else:
            counts["disagree"] += 1
            disagreements.append(
                {
                    "contract_id": contract_id,
                    "model": f"{model_id} v{model_version}",
                    "side_team": p["side"],
                    "matchup": f"{p['away']}@{p['home']}",
                    "date": p["date"],
                    "score": f"{away_score}-{home_score}",
                    "margin": margin,
                    "recorded_outcome": recorded,
                    "implied_outcome": margin > 0,
                    "quarantined": bool(quar),
                }
            )

    return {
        "domain": domain,
        "counts": dict(counts),
        "disagreements": disagreements,
        "updates": updates,
    }


def _dump_json(path: str | None, results: list[dict[str, Any]]) -> None:
    """Write the run record. Called on EVERY terminating path, including BROKEN ones —
    a run that mutated the ledger and then failed is exactly the run whose record
    matters most."""
    if not path:
        return
    Path(path).write_text(
        json.dumps(
            [{k: v for k, v in r.items() if k != "updates"} for r in results],
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Backfill alpha_event_ledger.realized_value")
    ap.add_argument("--domain", default="all", choices=["mlb", "nfl", "all"])
    ap.add_argument("--apply", action="store_true", help="write (default: dry run)")
    ap.add_argument("--json", dest="json_out", default=None)
    ap.add_argument("--limit", type=int, default=0, help="stop after N rows (smoke test)")
    args = ap.parse_args(argv)

    try:
        from sibyl.db import SibylDatabase

        db = SibylDatabase.from_env()
    except Exception as exc:  # noqa: BLE001 — a backfill that cannot read is BROKEN
        print(f"BROKEN: cannot open the database: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    domains = ["mlb", "nfl"] if args.domain == "all" else [args.domain]
    results = []
    for d in domains:
        try:
            results.append(_process_domain(d, db, args.limit))
        except Exception as exc:  # noqa: BLE001
            print(f"BROKEN: {d}: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1

    if not any(r["counts"].get("settled") for r in results):
        print("BROKEN: no settled rows matched — refusing to report a clean run", file=sys.stderr)
        return 1

    total_disagree = 0
    partition_broken: list[str] = []
    for r in results:
        c = r["counts"]
        print(f"\n=== {r['domain']} ===")
        print(f"  settled rows            : {c.get('settled', 0)}")
        print(f"  already had a value     : {c.get('already_present', 0)}")
        print(f"  resolved (value derived): {c.get('resolved', 0)}")
        # Every key that is not an accounting total or a verdict is an
        # unresolved bucket. Enumerated from the data, never from a fixed list:
        # the two schedule clients return different status strings, and a name
        # missing from a hardcoded list disappears from the report while still
        # shrinking the denominator.
        _ACCOUNTING = {
            "settled",
            "already_present",
            "resolved",
            "agree",
            "disagree",
            "tie",
            "outcome_null",
            "quarantined_seen",
        }
        unresolved = {k: v for k, v in sorted(c.items()) if k not in _ACCOUNTING and v}
        print(f"  unresolved ({sum(unresolved.values())}):")
        for k, v in unresolved.items():
            print(f"    {k:<24}: {v}")
        # Every row terminates in exactly one bucket, so the partition must close. This
        # is BY CONSTRUCTION today and unenforced -- a future bare `continue`, or a
        # `continue` added after the quarantined counter, would shrink the denominator
        # invisibly while the report still looked healthy. That is the exact defect class
        # this script exists to catch, so it is checked rather than trusted.
        lhs = c.get("settled", 0)
        rhs = c.get("already_present", 0) + c.get("resolved", 0) + sum(unresolved.values())
        inner = (
            c.get("tie", 0) + c.get("outcome_null", 0) + c.get("agree", 0) + c.get("disagree", 0)
        )
        print(
            f"  partition               : {lhs} = {rhs} (resolved {c.get('resolved', 0)} = {inner})"
        )
        if lhs != rhs or c.get("resolved", 0) != inner:
            partition_broken.append(
                f"{r['domain']}: settled={lhs} != {rhs}, or resolved="
                f"{c.get('resolved', 0)} != {inner}"
            )
        print("  outcome vs margin:")
        print(f"    agree                 : {c.get('agree', 0)}")
        print(f"    DISAGREE              : {c.get('disagree', 0)}")
        if c.get("tie"):
            print(f"    tie (margin 0)        : {c['tie']}")
        if c.get("outcome_null"):
            print(f"    outcome NULL          : {c['outcome_null']}")
        print(
            f"  quarantined rows seen   : {c.get('quarantined_seen', 0)} (counted, never filtered)"
        )
        total_disagree += c.get("disagree", 0)
        for d in r["disagreements"][:10]:
            print(
                f"    ! {d['contract_id']}  {d['date']} {d['matchup']} {d['score']} "
                f"margin={d['margin']:+d} recorded={d['recorded_outcome']} "
                f"implied={d['implied_outcome']}"
            )
        if len(r["disagreements"]) > 10:
            print(f"    ... and {len(r['disagreements']) - 10} more")

    # ── Gates, THEN the write. ────────────────────────────────────────────────────
    #
    # The previous ordering committed first and gated afterwards, so a run could mutate
    # the ledger and then declare itself BROKEN — and because the early `return 1` sat
    # above the WROTE line and the JSON dump, the only surviving artifact said BROKEN
    # while the rows had already landed. Side effects happened; evidence did not.
    #
    # The docstring promises exit 1 = "could not measure". `fetch_failed`/`lookup_failed`
    # mean the source gave NO answer; `no_score` means it called a game final and then
    # carried no score, which is a source-integrity failure of the same kind. `not_found`
    # / `ambiguous*` / `not_final` / `non_team` are TRUTHFUL answers from a successful
    # fetch — a measured absence, not a failure to measure — and are deliberately not
    # counted as `unmeasured`. The ESPN payload-shape guard keeps `not_found` trustworthy.
    #
    # `starved` below is a SEPARATE and stricter test, and the two are not in tension: a
    # domain holding settled rows that produced not one verdict has told us nothing,
    # whatever its statuses say. A whole domain of `not_found` means every ticker we hold
    # names a game the source says does not exist — alarming, not clean.
    unmeasured = 0
    starved = []
    for r in results:
        c = r["counts"]
        unmeasured += c.get("fetch_failed", 0) + c.get("lookup_failed", 0) + c.get("no_score", 0)
        if c.get("settled", 0) and not (c.get("resolved", 0) or c.get("already_present", 0)):
            starved.append(r["domain"])

    # A broken partition means the bookkeeping itself is untrustworthy, so `updates` is
    # not trustworthy either. This one blocks the write outright.
    if partition_broken:
        for msg in partition_broken:
            print(f"BROKEN: bucket partition does not close — {msg}", file=sys.stderr)
        print(
            "REFUSING TO WRITE — the accounting that produced the updates is wrong.",
            file=sys.stderr,
        )
        _dump_json(args.json_out, results)
        return 1

    total_written = 0
    total_skipped = 0
    if args.apply:
        pending_rows = [u for r in results for u in r["updates"]]
        # ONE transaction across every domain. `db.execute` would take its own fresh
        # connection and commit per statement -- so wrapping it in `db.transaction()`
        # bought nothing, and a failure partway left the first domain committed with no
        # report. `transaction()` YIELDS the connection; the writes have to ride it.
        #
        # Writes are ALLOWED when `unmeasured` is non-zero: each resolved row's margin is
        # correct regardless of another row's fetch failing, and the UPDATE is
        # IS NULL-guarded so a later run completes the remainder. The exit code still
        # reports the run as incomplete.
        if pending_rows:
            try:
                with db.transaction() as conn:
                    with conn.cursor() as cur:
                        for value, pred_id in pending_rows:
                            cur.execute(_UPDATE_SQL, (value, pred_id))
                            # rowcount, not len(pending_rows): the `IS NULL` guard makes an
                            # UPDATE a legitimate no-op if a concurrent writer filled the row,
                            # and reporting statements-issued as rows-written is a lie that
                            # reads like success.
                            if cur.rowcount == 1:
                                total_written += 1
                            elif cur.rowcount == 0:
                                total_skipped += 1
                            else:
                                # prediction_id is the PRIMARY KEY, so >1 is impossible unless
                                # the constraint is gone. Never silently fold that into
                                # "skipped (already non-NULL)".
                                raise RuntimeError(
                                    f"UPDATE touched {cur.rowcount} rows for prediction_id="
                                    f"{pred_id!r}; the primary key is not unique"
                                )
            except Exception as exc:  # noqa: BLE001
                # Without this the run died with a bare traceback: no BROKEN line, no JSON
                # record, and exit 1 only by interpreter accident rather than by contract.
                #
                # "Rolled back" is true for every exception raised INSIDE the block. If the
                # commit itself failed (connection dropped mid-commit) the server-side state
                # is ambiguous and no local rollback changes that -- but every write is
                # `IS NULL`-guarded and rowcount-verified per row, so a rerun converges
                # either way. That is why this is exit 1 and not a recovery path.
                print(
                    f"BROKEN: apply failed, transaction rolled back — {type(exc).__name__}: {exc}",
                    file=sys.stderr,
                )
                _dump_json(args.json_out, results)
                return 1
        # A tripwire, not a proof. Every iteration increments exactly one counter or
        # raises, so as written it can only fire if the loop above is later edited to skip
        # or double-count a row. It does NOT catch an unconditional `total_written += 1`:
        # that still sums to len(pending_rows), and the printed line still reads "WROTE 5
        # of 5 attempted", so the denominator does not expose it either. The only real
        # guard against a miscounted write is the rowcount>1 RuntimeError above.
        if total_written + total_skipped != len(pending_rows):
            print(
                f"BROKEN: apply accounting does not close — {total_written} written + "
                f"{total_skipped} skipped != {len(pending_rows)} attempted",
                file=sys.stderr,
            )
            _dump_json(args.json_out, results)
            return 1
        print(
            f"\nWROTE {total_written} realized_value(s) of {len(pending_rows)} attempted"
            + (f"; {total_skipped} skipped (already non-NULL)." if total_skipped else ".")
        )
    else:
        would_write = sum(len(r["updates"]) for r in results)
        print(f"\nDRY RUN — {would_write} row(s) would be written. Re-run with --apply.")

    _dump_json(args.json_out, results)

    # Reported AFTER the write and its tally, so a BROKEN run still leaves a record of
    # exactly what landed. exit 1 deliberately preempts exit 2: a run that could not
    # measure has not earned the right to report its disagreement count as complete.
    if unmeasured or starved:
        detail = f"{unmeasured} row(s) whose source lookup FAILED (not 'absent')"
        if starved:
            detail += f"; domain(s) that resolved nothing: {','.join(starved)}"
        print(
            f"BROKEN: measurement incomplete — {detail} — refusing to report success",
            file=sys.stderr,
        )
        return 1

    return 2 if total_disagree else 0


if __name__ == "__main__":
    raise SystemExit(main())
