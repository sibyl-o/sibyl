"""Kalshi player token → gsis_id via rosters_weekly (spec P0-5). Fail closed."""

from __future__ import annotations

import re

from sibyl.domains.nfl.teams import team_for_db
from sibyl.domains.nfl_props.parser import PropTicker

_ROSTER_SQL = """
SELECT DISTINCT ON (gsis_id) gsis_id, team, jersey_number, last_name, position, full_name
FROM rosters_weekly
WHERE season = %s AND team = %s
ORDER BY gsis_id, week DESC
"""

_NONALPHA = re.compile(r"[^A-Z]")


def _norm(s: str | None) -> str:
    return _NONALPHA.sub("", (s or "").upper())


_SUFFIX_TOKENS = frozenset({"SR", "JR", "II", "III", "IV", "V"})


def _surname_key(s: str | None) -> str:
    """Upper, alpha-only, generational suffix removed at a WORD boundary.

    'Samuel Sr.' -> 'SAMUEL', 'Walker III' -> 'WALKER', 'Van Der Vaart' -> 'VANDERVAART';
    a single-token surname is never stripped ('Petrov' -> 'PETROV', 'Levi' -> 'LEVI').
    """
    tokens = re.findall(r"[A-Za-z]+", s or "")
    while len(tokens) > 1 and tokens[-1].upper() in _SUFFIX_TOKENS:
        tokens.pop()
    return "".join(tokens).upper()


def match_roster_rows(
    rows: list[dict], *, surname: str, jersey: int | None, initial: str
) -> list[str]:
    """gsis_ids whose (surname, jersey, initial) ALL match.

    Exact surname match after suffix stripping (a prefix match would let WILL
    claim WILLIAMS); the ticker's jersey is REQUIRED to equal the roster's
    (compared as strings so an INTEGER or TEXT column both work); the initial
    must match the first name when a first name exists (a row with no
    full_name is rejected when an initial is known — fail closed).
    """
    want = _surname_key(surname)
    out: list[str] = []
    for r in rows:
        if r.get("gsis_id") is None:
            continue
        if _surname_key(r.get("last_name")) != want:
            continue
        rj = r.get("jersey_number")
        if jersey is not None and (rj is None or str(rj) != str(jersey)):
            continue
        fn = _norm((r.get("full_name") or "").split(" ")[0])
        if initial and (not fn or not fn.startswith(initial.upper())):
            continue
        out.append(str(r["gsis_id"]))
    return out


class PlayerResolver:
    def __init__(self, db) -> None:
        self._db = db
        self.last_reason = "unset"

    def resolve(self, t: PropTicker) -> str | None:
        teams = (
            [t.team]
            if not t.team_ambiguous
            else sorted({t.away_team, t.home_team}, key=len, reverse=True)
        )
        hits: list[str] = []
        for team in teams:
            rows = self._db.fetch_all_dicts(_ROSTER_SQL, (t.season, team_for_db(team)))
            hits.extend(
                match_roster_rows(rows, surname=t.surname, jersey=t.jersey, initial=t.initial)
            )
        hits = sorted(set(hits))
        if len(hits) == 1:
            self.last_reason = "ok"
            return hits[0]
        self.last_reason = "no_match" if not hits else "ambiguous"
        return None
