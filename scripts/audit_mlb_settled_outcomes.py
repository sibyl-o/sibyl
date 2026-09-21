#!/usr/bin/env python3
"""Re-derive every settled MLB ledger outcome from statsapi and report disagreements.

`ingest_games.R` filed each game under the UTC day of its first pitch rather than
its local calendar day, so every game starting at or after 20:00 ET sat one day
late in ``mlb_games``. The settler joins ``(game_date, home_team, away_team)`` on
the ticker's ET date, and in a series that shifted row does not miss quietly — it
matches the PREVIOUS NIGHT'S game between the same two teams and writes that
result into ``alpha_event_ledger.outcome``.

Fixing the ingest repairs ``mlb_games`` on the next run, because it does
delete-season-then-insert. It does **not** repair the ledger: those rows are
append-only, they are the ground truth every MLB model has been scored against,
and one of the models scored on them (``mlb_20260712``) was REVOKED on 2026-08-08
by the first completed pre-registered promotion verdict in this system's life.

So this script exists to answer the only question that matters for remediation:
**how many settled outcomes are actually wrong, and which models were scored on
them.** It is READ-ONLY — it writes nothing, quarantines nothing, and takes no
view on what should be done with the answer. Deciding that is the operator's.

Method, and its limits, stated so the number is not over-read:

* The ticker carries the ET civil date, the ET start time, and both teams
  (``KXMLBGAME-{YY}{MON}{DD}{HHMM}{AWAY}{HOME}-{TEAM}``). statsapi's
  ``officialDate`` is the same local day the ticker names, so the join is exact
  and needs no timezone arithmetic on our side.
* A row counts as WRONG only when statsapi returns a final score for that exact
  matchup on that exact official date AND the derived winner disagrees with the
  recorded outcome. Anything unresolvable is reported separately and never folded
  into the disagreement count — an unmeasured row is not evidence of correctness.
* Doubleheaders are reported as ``ambiguous`` rather than guessed: two games with
  the same teams and official date cannot be told apart from the ticker's date
  alone, and picking one would be the same class of guess this whole change is
  about.

Usage::

    python scripts/audit_mlb_settled_outcomes.py            # summary
    python scripts/audit_mlb_settled_outcomes.py --json out.json
    python scripts/audit_mlb_settled_outcomes.py --model mlb_20260712
    python scripts/audit_mlb_settled_outcomes.py --strict    # unreadable ticker => BROKEN

Exit codes — stated here because nothing else states them, and a caller that guesses
will read this backwards::

    0  the audit ran and every checked outcome agreed
    2  the audit ran and found disagreements  (a SUCCESSFUL measurement, not a crash)
    1  BROKEN — the audit could not measure: the ledger was unreadable, no settled
       rows matched, a statsapi lookup failed, nothing was verified, or --strict was
       given and a ticker could not be read

Note the asymmetry on purpose: 2 means "we looked and the ledger is wrong", 1 means
"we could not look". A `set -e` caller sees both as failure, which is right; a caller
that wants to distinguish "no findings" from "no measurement" must test for 1.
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
from typing import Any

_TICKER = re.compile(
    r"^KXMLBGAME-(?P<yy>\d{2})(?P<mon>[A-Z]{3})(?P<dd>\d{2})(?P<hh>\d{2})(?P<mi>\d{2})"
    r"(?P<blob>[A-Z]+)-(?P<side>[A-Z]+)$"
)
_MONTHS = {
    m: i
    for i, m in enumerate(
        ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1
    )
}

# statsapi team id -> the DB/ticker abbreviation, mirroring ingest_games.R's team_map
TEAM_BY_ID = {
    108: "LAA",
    109: "ARI",
    110: "BAL",
    111: "BOS",
    112: "CHC",
    113: "CIN",
    114: "CLE",
    115: "COL",
    116: "DET",
    117: "HOU",
    118: "KCR",
    119: "LAD",
    120: "WSN",
    121: "NYM",
    133: "OAK",
    134: "PIT",
    135: "SDP",
    136: "SEA",
    137: "SFG",
    138: "STL",
    139: "TBR",
    140: "TEX",
    141: "TOR",
    142: "MIN",
    143: "PHI",
    144: "ATL",
    145: "CHW",
    146: "MIA",
    147: "NYY",
    158: "MIL",
}
# Kalshi's code for a team is not always the DB abbreviation. Every gap here is a
# franchise whose games leave the denominator without ever being counted wrong, so
# `--strict` turns any unreadable ticker into a BROKEN exit rather than letting one
# drop out quietly. (That flag is defined in `main`; panel review 2026-09-11 caught
# this comment describing it while it did not yet exist.)
#
# `AZ` was missing on the first run and panel review predicted exactly that: 10 of
# the 149 distinct settled tickers were Arizona games, all silently unresolvable.
_TICKER_ALIAS = {
    "ATH": "OAK",
    "AZ": "ARI",
    "SF": "SFG",
    "TB": "TBR",
    "KC": "KCR",
    "SD": "SDP",
    "WSH": "WSN",
    "CWS": "CHW",
}

# Not team games. The All-Star Game uses league codes in the same ticker grammar,
# so it parses structurally and then fails every lookup. It gets its OWN counter
# (`non_team`), because "we know what this is and it has no box score" and "our
# team vocabulary has a hole" are different facts and must not share a bucket —
# `--strict` keys off the second one.
_NON_TEAM_BLOBS = {"ALNL", "NLAL"}

_KNOWN = set(TEAM_BY_ID.values())


def _canon(code: str) -> str:
    return _TICKER_ALIAS.get(code, code)


_SETTLED_SQL = """
    SELECT model_id, model_version, contract_id, outcome
    FROM alpha_event_ledger
    WHERE domain = 'mlb'
      AND settled_at IS NOT NULL
      AND contract_id LIKE 'KXMLBGAME-%'
    ORDER BY contract_id
"""


def _split_blob(blob: str, side: str) -> tuple[str, str] | None:
    """``{AWAY}{HOME}`` with no separator; split so BOTH halves are known teams.

    An earlier version returned the first cut where ``side`` matched either half,
    without checking the other half was a team at all. That is only safe under an
    invariant nothing asserts — that no team code is a prefix of another once the
    two are concatenated. The alias table is itself evidence the vocabulary changes
    (Oakland became ATH), and the failure is silent: a bad split yields a code no
    lookup matches, the row lands in ``not_found``, and it leaves the denominator
    without ever being counted wrong.

    So both halves must resolve, and the split must be UNIQUE. Two valid splits
    means the ticker cannot be read from its text alone, which is reported rather
    than guessed.
    """
    hits = []
    for cut in range(2, len(blob) - 1):
        away, home = _canon(blob[:cut]), _canon(blob[cut:])
        if away in _KNOWN and home in _KNOWN and _canon(side) in (away, home):
            hits.append((away, home))
    return hits[0] if len(hits) == 1 else None


def is_non_team_ticker(contract_id: str) -> bool:
    """True for a structurally valid ticker that names no team (the All-Star Game).

    Separate from ``parse_ticker`` returning ``None`` on purpose. Both mean "no box
    score to check", but only one of them means our team vocabulary has a hole, and
    the whole point of the ``unparsed`` bucket is to make that hole visible.
    """
    m = _TICKER.match(contract_id)
    if m is None:
        return False
    return m.group("blob") in _NON_TEAM_BLOBS


def winner_of(game: dict[str, Any], parsed: dict[str, Any]) -> str:
    """Which side the box score says won, in the ticker's own vocabulary.

    Exported rather than inlined so that every tool deciding "is this ledger row
    wrong" derives the winner the SAME way. `quarantine_mlb_wrong_day_settlements`
    QUARANTINES the rows this derivation calls wrong, so a second copy of the
    expression there would be free to drift and flag a different set of rows than
    this audit reports on the same data.

    It does NOT read this script's output: it runs its own scan and calls these
    functions directly. (An earlier wording said it "acts on the number this
    audit prints", which describes a coupling that does not exist — panel round
    5, Grok R3.) Sharing these functions removes the winner and the coercion as
    drift surfaces; the agree/disagree comparison itself is still written out in
    each caller.

    Callers must only pass a game this module's `_Schedule.find` returned with
    status `ok` — that is what guarantees both scores are present and unequal.
    """
    t = game["teams"]
    return str(parsed["home"] if t["home"]["score"] > t["away"]["score"] else parsed["away"])


def read_recorded_outcome(outcome: Any) -> bool | None:
    """The ledger's `outcome` as a bool — or None when it states nothing.

    The column is BOOLEAN in Postgres but reaches us as `t`/`f` through some
    drivers, so both spellings are accepted.

    NULL returns None rather than False. `str(None).lower()` is `"none"`, which
    is not in the truthy set, so the obvious reading silently turns "this row
    records no outcome" into "this row records a loss" — and a consumer that
    quarantines on disagreement would then flag an absent measurement as a wrong
    one. `outcome` IS nullable (`information_schema`, gmk: `outcome | boolean |
    is_nullable YES`), so this is reachable, not hypothetical; there are 0 such
    settled rows today. Callers decide what a None means for them; neither the
    audit nor the quarantine treats it as a verdict.
    """
    if outcome is None:
        return None
    return str(outcome).lower() in ("t", "true", "1", "yes")


def parse_ticker(contract_id: str) -> dict[str, Any] | None:
    m = _TICKER.match(contract_id)
    if not m:
        return None
    if m.group("blob") in _NON_TEAM_BLOBS:
        return None  # see is_non_team_ticker — callers must test that FIRST
    mon = _MONTHS.get(m.group("mon"))
    if mon is None:
        return None
    split = _split_blob(m.group("blob"), m.group("side"))
    if split is None:
        return None
    away, home = split
    return {
        "date": f"20{m.group('yy')}-{mon:02d}-{int(m.group('dd')):02d}",
        "et_hhmm": m.group("hh") + m.group("mi"),
        "away": _canon(away),
        "home": _canon(home),
        "side": _canon(m.group("side")),
    }


class _Schedule:
    """statsapi day lookups, memoised. One request per distinct date."""

    def __init__(self, pause: float = 0.12) -> None:
        self._cache: dict[str, list[dict[str, Any]]] = {}
        self._pause = pause
        # Days whose lookup FAILED, kept apart from days that legitimately held no
        # matching game. Without this the two are indistinguishable downstream: a
        # total statsapi outage makes every row `not_found`, `checked` stays 0, and
        # the script reports "wrong: 0" and exits clean having verified nothing.
        self.failed_days: set[str] = set()
        self.ok_days: set[str] = set()

    def games_on(self, day: str) -> list[dict[str, Any]]:
        if day in self._cache:
            return self._cache[day]
        url = f"https://statsapi.mlb.com/api/v1/schedule?sportId=1&date={day}"
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                payload = json.load(r)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            print(f"  WARN {day}: {type(exc).__name__}: {exc}", file=sys.stderr)
            self._cache[day] = []
            self.failed_days.add(day)
            return []
        out = [g for d in payload.get("dates", []) for g in d.get("games", [])]
        self._cache[day] = out
        self.ok_days.add(day)
        time.sleep(self._pause)
        return out

    def find(self, day: str, away: str, home: str) -> tuple[str, dict[str, Any] | None]:
        games = self.games_on(day)
        if day in self.failed_days:
            # Distinct from `not_found`: we did not learn that the game is absent,
            # we failed to ask. Counting this as "not found" would let an outage
            # masquerade as a measurement.
            return "lookup_failed", None
        hits = []
        for g in games:
            if g.get("officialDate") != day:
                continue
            t = g.get("teams", {})
            a = TEAM_BY_ID.get(t.get("away", {}).get("team", {}).get("id"))
            h = TEAM_BY_ID.get(t.get("home", {}).get("team", {}).get("id"))
            if a == away and h == home:
                hits.append(g)
        if not hits:
            return "not_found", None
        if len(hits) > 1:
            return "ambiguous_doubleheader", None
        g = hits[0]
        t = g["teams"]
        # Only a COMPLETED game can decide a settlement. A live or suspended game
        # exposes a partial score, and scoring it would mint a false DISAGREE
        # against a contract that settled correctly.
        state = str((g.get("status") or {}).get("abstractGameState", ""))
        if state != "Final":
            return "not_final", None
        if t["home"].get("score") is None or t["away"].get("score") is None:
            return "no_score", None
        # A tie decides nothing. `home if home > away else away` would silently
        # score equal scores as an away win and report a DISAGREE for it.
        if t["home"]["score"] == t["away"]["score"]:
            return "tied", None
        return "ok", g


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--model", default=None, help="restrict to one model_id")
    ap.add_argument("--json", dest="json_out", default=None)
    ap.add_argument("--limit", type=int, default=0, help="stop after N rows (smoke test)")
    ap.add_argument(
        "--strict",
        action="store_true",
        help="exit BROKEN (1) if any ticker could not be read at all — a team-code "
        "gap silently shrinks the denominator instead of being counted wrong",
    )
    args = ap.parse_args(argv)

    try:
        from sibyl.db import SibylDatabase

        db = SibylDatabase.from_env()
        # No params tuple: the statement contains a literal `%` in its LIKE, and
        # psycopg2 only treats `%` as a placeholder when params are supplied.
        # Passing `()` makes it try to interpolate and raise IndexError.
        rows = db.fetch_all(_SETTLED_SQL)
    except Exception as exc:  # noqa: BLE001 — a gate that cannot read is BROKEN, not clean
        print(f"BROKEN: cannot read the ledger: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    rows = [r for r in rows if not args.model or r[0] == args.model]
    if args.limit:
        rows = rows[: args.limit]
    if not rows:
        print(
            "BROKEN: no settled MLB rows matched — refusing to report a clean audit",
            file=sys.stderr,
        )
        return 1

    sched = _Schedule()
    per_model: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    disagreements: list[dict[str, Any]] = []

    for model_id, model_version, contract_id, outcome in rows:
        key = f"{model_id} v{model_version}"
        per_model[key]["settled"] += 1
        if is_non_team_ticker(contract_id):
            # Known, named, and box-score-less. Its own bucket so it cannot pad
            # `unparsed`, which exists to expose vocabulary gaps.
            per_model[key]["non_team"] += 1
            continue
        p = parse_ticker(contract_id)
        if p is None:
            per_model[key]["unparsed"] += 1
            continue
        late = p["et_hhmm"] >= "2000"
        if late:
            per_model[key]["late_start"] += 1
        status, game = sched.find(p["date"], p["away"], p["home"])
        if status != "ok" or game is None:
            per_model[key][status] += 1
            continue
        winner = winner_of(game, p)
        truth = winner == p["side"]
        recorded = read_recorded_outcome(outcome)
        if recorded is None:
            # A settled row that records no outcome is not a disagreement; it is
            # a row with nothing to compare. Reading it as `False` goes wrong in
            # BOTH directions, and the second is the worse one for an oracle: a
            # DISAGREE minted against a contract whose result was never written
            # when the side won, and a phantom AGREE — a row counted as VERIFIED
            # — when it lost. (An earlier wording named only the DISAGREE half;
            # panel round 5, Kimi Finding 2.)
            per_model[key]["no_outcome"] += 1
            continue
        per_model[key]["checked"] += 1
        if truth == recorded:
            per_model[key]["agree"] += 1
        else:
            per_model[key]["DISAGREE"] += 1
            if late:
                per_model[key]["DISAGREE_late"] += 1
            disagreements.append(
                {
                    "model": key,
                    "contract_id": contract_id,
                    "official_date": p["date"],
                    "et_start": p["et_hhmm"],
                    "late_start": late,
                    "matchup": f"{p['away']}@{p['home']}",
                    "true_winner": winner,
                    "side": p["side"],
                    "recorded_outcome": recorded,
                    "true_outcome": truth,
                }
            )

    header = (
        f"{'model':<28} {'settled':>8} {'checked':>8} {'agree':>7} "
        f"{'WRONG':>7} {'WRONG@late':>11} {'late':>6} {'unresolved':>11}"
    )
    print(header)
    print("-" * len(header))
    for key in sorted(per_model):
        s = per_model[key]
        # "unresolved" = no verdict was produced for this row, whatever the reason
        # — including `unparsed` and `non_team`, which the previous version
        # subtracted out. Deliberate: this is the same denominator the ceiling
        # below uses (`settled - checked`), and a column that disagreed with the
        # ceiling was itself a way to under-read the unmeasured tail. The reason
        # breakdown immediately below says WHY, which is where the distinction
        # belongs.
        unresolved = s["settled"] - s["checked"]
        print(
            f"{key:<28} {s['settled']:>8} {s['checked']:>8} {s['agree']:>7} "
            f"{s['DISAGREE']:>7} {s['DISAGREE_late']:>11} {s['late_start']:>6} "
            f"{unresolved:>11}"
        )
    total_wrong = sum(s["DISAGREE"] for s in per_model.values())
    total_checked = sum(s["checked"] for s in per_model.values())
    total_settled = sum(s["settled"] for s in per_model.values())
    total_unparsed = sum(s["unparsed"] for s in per_model.values())
    lookups_failed = sum(s["lookup_failed"] for s in per_model.values())

    # `WRONG@late` is the defect's own signature: the shifted row can only be wrong
    # for a game starting at/after 20:00 ET. It was accumulated but never printed
    # before (panel review 2026-09-11) — the single most diagnostic number in the
    # run was reachable only through --json.
    print("\nwhy rows could not be verified:")
    for reason in (
        "lookup_failed",
        "not_found",
        "ambiguous_doubleheader",
        "not_final",
        "tied",
        "no_score",
        "no_outcome",
        "non_team",
        "unparsed",
    ):
        n = sum(s[reason] for s in per_model.values())
        if n:
            print(f"  {reason:<24} {n}")

    # A RANGE, not a point estimate. Panel review, six of seven legs: `unresolved`
    # is correlated with the defect rather than independent of it — a postponement
    # both shifts a date and makes the game hard to resolve, a doubleheader is
    # created by the same postponement, and a vocabulary gap excludes a whole
    # franchise. Quoting wrong/checked alone reads as a measurement of the tree
    # when it is a measurement of the part that could be measured.
    if total_settled:
        lo = 100.0 * total_wrong / total_settled
        hi = 100.0 * (total_wrong + (total_settled - total_checked)) / total_settled
        print(
            f"\nwrong: {total_wrong} of {total_settled} settled  "
            f"(floor {lo:.1f}%, ceiling {hi:.1f}% if every unverifiable row is also wrong)"
        )
        print(
            "Unverifiable rows are NOT counted as correct, and they are not independent\n"
            "of the defect — a postponement shifts a date AND makes the game hard to\n"
            "resolve. Treat the floor as a floor."
        )

    if args.json_out:
        with open(args.json_out, "w") as f:
            json.dump(
                {
                    "per_model": {k: dict(v) for k, v in per_model.items()},
                    "disagreements": disagreements,
                },
                f,
                indent=2,
            )
        print(f"wrote {args.json_out}")

    # ─── refuse to report a measurement that did not happen ───
    #
    # Every branch below is the same failure in a different costume: the script
    # finished, printed a number, and exited 0 having verified nothing. A statsapi
    # outage is the sharp case — `games_on` caches [] per failed day, every row
    # would have become `not_found`, `checked` would be 0, and the summary would
    # read "wrong: 0 of 1283 settled" with a clean exit. An audit that cannot read
    # its source is BROKEN, exactly as a DB it cannot read already is.
    if lookups_failed:
        print(
            f"BROKEN: {lookups_failed} row(s) could not be looked up at all "
            f"({len(sched.failed_days)} statsapi day request(s) failed). The audit is "
            "INCOMPLETE — the numbers above are not a measurement of the ledger. "
            "Re-run when statsapi is reachable.",
            file=sys.stderr,
        )
        return 1
    if not total_checked:
        print(
            "BROKEN: zero rows were verified against statsapi — refusing to report a "
            "clean audit on an empty denominator",
            file=sys.stderr,
        )
        return 1
    if args.strict and total_unparsed:
        print(
            f"BROKEN (--strict): {total_unparsed} ticker(s) could not be read. A team "
            "code we do not know drops that franchise out of the denominator without "
            "ever being counted wrong; fix _TICKER_ALIAS before trusting the rate.",
            file=sys.stderr,
        )
        return 1
    return 2 if total_wrong else 0


if __name__ == "__main__":
    raise SystemExit(main())
