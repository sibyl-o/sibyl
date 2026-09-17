#!/usr/bin/env python3
# scripts/quarantine_weather_truncated_local_day.py
"""Flag the weather ledger rows settled BEFORE the station's local day had closed.

WHY
---
Kalshi weather contracts settle on the OBSERVING STATION's local civil day. The
settlement sweep asked ``datetime.now(UTC).date()`` instead, so its gate opened
at 00:00Z — that station's own UTC offset AHEAD of the day actually ending. PR
#2134 (``4213fe4cd``) fixed the gate by routing it through
``station_tz.local_day_has_closed``. Issue #2106 is the defect; #2125 is the
population.

``_local_day_features`` then aggregated a TRUNCATED day, and truncation can only
shrink an observed range and a precipitation SUM, so a late-evening extreme or a
19:30 thunderstorm records as not-having-happened. That value is written into
``alpha_event_ledger.realized_value`` and ``outcome``, where it becomes the CRPS
ground truth every weather model is scored against. The write is irreversible and
the ledger is append-only, so the fix repaired the FORWARD path and left the
already-written rows alone. This script is that remediation, executed with the
house mechanism: migration 052's ``quarantined`` flag, which excludes a row from
every scoreboard read (``AND NOT COALESCE(quarantined, FALSE)``) WITHOUT deleting
it.

THE ORACLE IS THE SHIPPED FIX'S OWN FUNCTION
--------------------------------------------
The predicate is ``station_tz.local_day_has_closed(city, target_date,
now=settled_at) is False`` — the SAME function, with the same 60-minute margin,
that #2134 put in front of the settler. It is imported, not reimplemented, so
there is one definition of "this day had not closed yet" and the gate and this
pass cannot drift into disagreeing about which rows are contaminated — as long as
neither side overrides ``margin_minutes``. Both take the module default today and
nothing pins them to each other, so if the settler is ever run at a wider margin,
rows it legitimately settled inside the difference would be flagged here. The
city
and the target date come from ``WeatherContractParser`` and
``city_codes.normalize_city``, likewise imported — the same grammar the settler
parses contracts with.

Feeding it ``settled_at`` rather than ``now`` is the whole trick: the question is
not "has this day closed?" (today, every historical day has) but "had it closed
AT THE INSTANT this row's observation window was cut?". The row answers that
about itself.

WHY A STRUCTURAL PREDICATE AND NOT A RE-DERIVATION AGAINST IEM
---------------------------------------------------------------
#2125 re-derived 5,147 settled rows against the IEM ASOS archive and found ~171
whose |delta| exceeds 3°F. That work is DONE and already applied: 171 weather
rows on gmk carry ``quarantine_reason = 'weather_settle:iem_delta_gt_3f'``
(measured 2026-09-16). This pass deliberately does not repeat it, for three
reasons, and the third is the one that matters.

First, it needs no network, so it has no outage mode and cannot produce a partial
population that wears a complete one's clothes.

Second, IEM's ``max_tmpf`` is reported in whole degrees while the ledger stores
decimals, so a naive comparison manufactures a sub-1°F mismatch on roughly half
the corpus — #2125 measured 2,098 of 5,147 "mismatched" at 0.5°F tolerance and
said in terms that the number is an artifact. Any value-based pass therefore
needs a threshold, and the threshold is an operator call #2125 left open.

Third, and decisively: a truncated row's ``realized_value`` is contaminated
whether or not it happens to be right. The measuring apparatus demonstrably could
not observe the whole settlement day. A daily high whose late-evening slice was
never looked at is a LOWER BOUND that the ledger stores as a measurement, and it
is indistinguishable, from the stored row, from a complete one. That is a
provenance fact the row carries about itself, and it is what a quarantine flag
means.

The cost is stated rather than hidden, and it runs the opposite way to the MLB
pass's: this predicate flags rows whose value is coincidentally correct, because
truncation that removed no extreme still leaves the value unverifiable. Those
rows are not separately counted and saying otherwise would be a claim this script
cannot support — separating them requires exactly the value oracle rejected
above.

WHAT IT DELIBERATELY LEAVES IN MEASUREMENT
-------------------------------------------
Measured on gmk 2026-09-16, over all 6,892 settled weather rows. The three
buckets are disjoint and sum to 6,892; the third is carved out of the second
(every row in it had its day closed) because it is the cohort the fixed settler
wrote and it is the evidence the fix works:

    local day had NOT closed at settle   3,063   <- THIS SCRIPT (74 already flagged)
    local day HAD closed at settle       3,365   <- left alone  (97 already flagged)
    settled by the 09-16 re-settle sweep   464   <- left alone  (0 already flagged)

So this pass's expected TO FLAG is **2,989** — 3,063 less the 74 already excluded
by the earlier IEM pass, which ``_SCAN``'s guard never returns. Driving this
file's own ``classify`` over those rows on 2026-09-16 prints exactly that, and
with it the two numbers a review round added because the report was complete
without them and misleading because of it:

* **76 of 330 city-days lose EVERY row this pass can judge** — 1,370 rows. They
  are not necessarily "splits" (their rows may agree perfectly), so the split
  census below cannot see them, and afterwards they have no ground truth left in
  measurement. This is the largest thing the pass does. It is still right to flag
  them: contamination is a property of the row, not of whether a clean sibling
  happens to exist. But an operator approving a run should see how much of the
  corpus goes dark, and it is the real reason ``scripts/rescore_scoreboard.py``
  is a decision and not a footnote. The city-days are named in the report, and
  the ROW count is computed here rather than asserted — an earlier draft carried
  "1,370" from a separate script, which three reviewers correctly refused to
  accept, because ``city_days`` holds sets of values and a row count cannot be
  recovered from those.
* **18 of the 2,989 are flagged ONLY by the publication margin** — their civil
  day had ended and only the final METAR had not published. That is the entire
  cost of adopting the settler's margin here rather than drawing the line at
  local midnight, and it is what anyone who would draw it differently needs in
  order to argue. The report interpolates the margin it actually used rather than
  naming 60 in prose, so the sentence cannot outlive the constant.

All of these are recomputed on every run.

That third bucket is the fix's receipt. All 464 rows settled at a single instant,
2026-09-16T15:36:30Z, and NOT ONE of them has a negative gap to its station's
local close — the minimum is +8.608 h. On the rows written before it, the maximum
EARLINESS per series lands within a minute of that station's own UTC offset (NY
3.986 h, MIA 3.989 h, CHI 4.989 h, DEN 5.999 h, LAX 6.986 h). Those five figures
are not restated here as this script's own measurement: they are
``station_tz.local_day_has_closed``'s, which says it is the one place they live,
and re-deriving them on 2026-09-16 reproduced all five to three decimals.

The middle row is not a clean bill of health and must not be read as one. #2125
documents a SECOND, independent defect over an overlapping population: before the
2026-08-02 station-local fetcher fix (``abeba5a41``), the fetcher aggregated a
UTC window that reached back into the PREVIOUS local afternoon, so it caught the
prior day's peak and the ledger reads HIGH — median −0.8°F with a 15% tail over
3°F, against +0.6°F and a 2% tail afterwards. That is a different mechanism with
a different sign, its remediation is the 171 rows already flagged, and #2125's
own recommendation was explicitly to flag the >3°F tail and NOT the rounding
noise, because "quarantining the rounding noise would discard a CRPS stream that
is already thin, to fix a problem it does not have". Widening this pass to cover
it would overturn that recorded decision silently. The script REPORTS that
cohort's size instead.

Note what the reason for deferring is NOT. An earlier draft said a structural
predicate "cannot see" that defect; that is false, and a reviewer caught it —
``settled_at`` before ``abeba5a41`` is a perfectly good structural cut and it is
sitting right there. The honest ground is the one above: #2125 weighed the
remediation against a thin CRPS stream, came down on flagging only the >3°F tail,
that work is applied, and overturning it is an operator's call rather than a side
effect of a differently-named pass.

The cutover is structural, so there is NO ``--cutover`` flag and no deploy
instant to get wrong. Every row is judged against its own ``settled_at``, so a
row written by the fixed settler cannot be flagged however late gmk deployed, and
a row written by the broken one cannot escape however early. This is the one
respect in which this pass is safer than
``quarantine_festina_decision_prices.py``, whose population genuinely depends on
a deploy instant it cannot know.

THE 13 — MEASURED 14 — CITY-DAYS WITH TWO REALIZED VALUES
----------------------------------------------------------
#2125 reports 13 city-days carrying two different ``realized_value``s for the
same station and date across different strike contracts, and notes that
``AlphaEventLedger.mark_settled`` dedups on ``(contract_id, settled_at)``, so a
contract re-settled at a different instant takes a fresh observation snapshot.
Re-derived here on 2026-09-16 over all 6,892 settled rows the count is **14**,
not 13 — the extra one is ``LAX 2026-09-08``, whose first settlement postdates
the issue. The number is re-taken on every run rather than restated, because it
is a live count and it has already moved once.

THE NUMBER THIS SCRIPT PRINTS IS 8, NOT 14, and the difference is not a
disagreement. The census is taken over the rows ``_SCAN`` returns, which excludes
the 171 rows the earlier IEM pass already flagged; removing those collapses
exactly 6 of the 14 city-days to a single value, leaving 8. Both figures were
measured the same day with this file's own ``classify`` — 341 city-days / 14
splits over all settled rows, 330 city-days / 8 splits over the scanned ones.
A reader reconciling the report against #2125 needs that sentence, and an earlier
draft of this docstring said "all 14" about a report that prints 8.

WHICH VALUE IS TREATED AS TRUTH: the one settled after the station's local day
had closed. Not the higher one, not the later one, not a vote — the one whose
observation window could see the whole day. That is the same predicate the rest
of this script runs on, applied to a question it happens to also answer, and it
is a provenance rule rather than a value judgement, so it needs no threshold and
no oracle.

On the corpus as it stands the rule is decisive on every one, on both populations:
14 of 14 over all settled rows and 8 of 8 over the scanned ones. Every split
city-day contains at least one row settled after local close, those rows agree on
a single value in every case, and flagging the truncated rows leaves exactly one
value standing. So NONE are excluded as unresolvable, and the count of
unresolvable ones is zero.

That is a measurement, not a guarantee, and the script does not assume it. It
re-takes the split-city-day census on every flagging run and reports three
numbers: how many splits exist, how many the predicate resolves to a single
surviving value, and how many it does not. A city-day whose rows were ALL settled
early, or whose post-close rows disagree with each other, resolves to zero or to
two survivors; its rows are still flagged on the same predicate as everything
else, and the report names it so the residual disagreement is visible rather than
silently inherited. This script does not delete the losing rows — the evidence
#2125 asked to preserve stays readable.

Both directions of the two-defect story are present in that census and land where
their mechanisms predict, which is the strongest available check that the
predicate is cutting on the real seam. Measured over all 14 splits on 2026-09-16:

* The thirteen July/early-August splits ALL have the truncated rows reading HIGH
  — 13 of 13, no exceptions — because before the 2026-08-02 fetcher fix the UTC
  window reached into the previous local afternoon and caught the PRIOR day's
  peak. Example: ``CHI 2026-08-01`` truncated 80.6, surviving 73.4.
* The one September split, ``LAX 2026-09-08``, is after that fix, so only the
  gate is in play and the error runs the other way — truncation drops a
  late-evening slice, which can only LOWER an observed high. Its truncated rows
  read 89.6 against a surviving 91.4.

Stated precisely, because the obvious summary is wrong: that September case is
not uniformly low. Its truncated rows hold BOTH 89.6 and 91.4 — the one settled
latest inside the local day, at 00:13:25Z, had already seen the peak — so the
maxima of its truncated and surviving sets are equal, and only a per-row reading
shows the direction. This is also why the predicate is structural rather than
directional: a rule keyed on the sign of the error would need to know which
defect wrote each row, the sign flips across 2026-08-02, and within a single
city-day it does not hold for every row even on one side of that date.

NO VERDICT ON A ROW IT CANNOT PLACE — WHICH LEAVES THAT ROW IN MEASUREMENT
---------------------------------------------------------------------------
The heading used to read "FAIL CLOSED", which names the wrong direction and a
reviewer said so: fail-closed describes the JUDGEMENT (this pass refuses to
guess), while the SCOREBOARD effect is the opposite — an unjudged row keeps being
read as ground truth. Both halves are true and the heading now says the one that
costs something.

A row whose contract will not parse, or whose city has no station timezone, gets
NO verdict. ``city_timezone`` returns ``None`` rather than guessing and
``local_day_has_closed`` propagates that as ``None``, which this script keeps
distinct from ``False``: "the day was still running" and "the instrument cannot
answer" are different claims and only one of them is grounds for flagging. Those
rows are counted, reported, and LEFT IN MEASUREMENT — unverifiable is not
evidence of contamination, and this pass flags only what it can prove.

It is not an outage, so it is not a refusal. Unlike the MLB pass, which fails
closed and exits 1 when statsapi is unreachable, nothing here reaches the network
and an unparseable contract_id is a permanent property of that row rather than a
transient condition that will resolve on a re-run. Refusing the whole population
over one such row would block a remediation forever. On gmk, 2026-09-16, the
count is 0 of 6,892 — every contract parsed and every city resolved — so the
branch is reported rather than exercised, and it is a WARNING because an
unresolvable row is correlated with the defect rather than independent of it.

OPERATIONAL
-----------
Idempotent: ``_SCAN`` carries ``AND NOT COALESCE(quarantined, FALSE)``, so a row
another pass already flagged is neither re-examined nor re-stamped — its
provenance belongs to the pass that wrote it — and a second run of this one flags
none of the rows it flagged before. The 171 rows already carrying
``weather_settle:iem_delta_gt_3f`` are therefore left exactly as they are, 74 of
which this predicate would otherwise have claimed; they are already excluded from
every scoreboard read, so nothing is lost by not re-stamping them.

Except no committed code WRITES that string. Searched across every ref on
2026-09-16, ``git log --all -S 'weather_settle:iem_delta_gt_3f'`` returned
nothing, so those 171 rows were stamped by a tool that was never merged and have
no ``--restore`` path from anything in this repository.

The wording matters, and an earlier draft got it wrong by saying the string
"appears in no committed file". ``PRIOR_REASON`` in this very file IS that
string, pinned by an exact-value test, so from the moment this merges a
``git grep`` finds it and a reader would rightly distrust a warning that claimed
otherwise. What remains true after this merge is the part that matters: nothing
merged can restore those rows, this script included. That is
reported as a warning rather than repaired here: re-stamping them with this
script's reason would make them restorable by this script while silently
reassigning a provenance this pass did not establish, and deciding their fate is
an operator call, not a side effect of a different remediation.

Dry-run is the default. ``--restore`` clears exactly the rows THIS script
flagged, matched on ``quarantine_reason``, and returns before the scan so it
needs no database read beyond its own count. Nothing is deleted or moved; the
rows stay readable throughout.

NO ``model_performance_series`` PURGE. ``quarantine_mlb_lookahead_rows.py``
purges its domain's series points because every row it examined was contaminated.
Here roughly half the domain's settled rows are, so a domain-wide purge would
destroy points built substantially from rows this pass leaves standing. The
script REPORTS the domain's live series-point count instead and warns that points
already built from the flagged rows survive this pass — quarantine is a forward
guard on the READS. Rebuilding them is ``scripts/rescore_scoreboard.py`` and is
the operator's decision.

Run on gmk (needs /etc/sibyl/env for PG; reaches NO network):
    set -a; . /etc/sibyl/env; set +a
    .venv/bin/python scripts/quarantine_weather_truncated_local_day.py            # dry-run
    .venv/bin/python scripts/quarantine_weather_truncated_local_day.py --execute
    .venv/bin/python scripts/quarantine_weather_truncated_local_day.py --restore --execute
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections import defaultdict
from datetime import date, datetime
from typing import Any

from sibyl.domains.weather.city_codes import normalize_city
from sibyl.domains.weather.parser import WeatherContractParser
from sibyl.domains.weather.station_tz import (
    LOCAL_DAY_CLOSE_MARGIN_MINUTES,
    local_day_has_closed,
)

logger = logging.getLogger("quarantine_weather_truncated_local_day")


class _TornApply(RuntimeError):
    """Raised inside the flag transaction to roll it back when the count is short.

    ``rowcount`` can only come out LOWER than the scan's list — ``_FLAG``'s guard
    is monotonic — so a mismatch always means rows left the population between
    the two invocations. Raising discards the partial write.
    """

    def __init__(self, flagged: int) -> None:
        super().__init__(f"flagged {flagged} row(s)")
        self.flagged = flagged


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
#: Deliberately distinct from ``weather_settle:iem_delta_gt_3f``, the key already
#: on 171 weather rows. That pass and this one are different defects over an
#: overlapping population, and reason-scoped restore is only safe while each pass
#: owns its own key.
REASON = "settled before the station-local day closed (weather gate, PR #2134, migration 052)"

#: The key on the rows a previous, UNMERGED pass flagged. Read only — this script
#: never writes it and never restores it. It exists here so the report can say
#: how much of its own population is already excluded, and by what.
PRIOR_REASON = "weather_settle:iem_delta_gt_3f"

DOMAIN = "weather"

# ── SQL ───────────────────────────────────────────────────────────────────────
#: The rows this pass may examine. The ``quarantined`` guard is here in the
#: SELECT as well as on the UPDATE — ``_FLAG`` carries it too — because a row
#: another pass already excluded must not even be judged: flagging it would
#: change nothing about what the scoreboard reads while overwriting a provenance
#: this pass does not own.
#:
#: ``settled_at IS NOT NULL`` because an unsettled row has no observation window
#: to have been cut, and ``realized_value IS NOT NULL`` because that column is
#: what truncation corrupts — a settled row without one has nothing for this pass
#: to be about. Both are reported when they exclude anything.
_SCAN = (
    "SELECT prediction_id, model_id, model_version, contract_id, settled_at, realized_value "
    "FROM alpha_event_ledger "
    "WHERE domain = %(domain)s "
    "AND settled_at IS NOT NULL "
    "AND realized_value IS NOT NULL "
    "AND NOT COALESCE(quarantined, FALSE) "
    "ORDER BY contract_id, settled_at, prediction_id"
)

#: Flag by explicit prediction_id list. There is no SQL predicate for "this
#: station's local day had not closed at this instant" — it needs the tz
#: database, the contract grammar and the city table — so the population is
#: computed in Python and applied by primary key. ``NOT COALESCE(quarantined,
#: FALSE)`` is repeated here even though ``_SCAN`` already filtered: the scan and
#: the write are separate statements and, for a hand-run tool, separate
#: invocations minutes apart.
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

#: Settled rows this pass cannot be about, counted so the gap between "settled
#: weather rows" and "rows scanned" is visible rather than inferred.
_COUNT_SETTLED_WITHOUT_VALUE = (
    "SELECT count(*) AS n FROM alpha_event_ledger "
    "WHERE domain = %(domain)s AND settled_at IS NOT NULL AND realized_value IS NULL"
)

#: Rows already excluded by the earlier, unmerged IEM pass. Reported so an
#: operator reconciling this script's TO FLAG against #2125's numbers can see
#: where the difference went.
_COUNT_PRIOR_PASS = (
    "SELECT count(*) AS n FROM alpha_event_ledger "
    "WHERE domain = %(domain)s AND quarantine_reason = %(prior)s"
)

#: Series points this pass does NOT purge. Reported so the gap is visible rather
#: than inferred from a silence.
_COUNT_SERIES_POINTS = (
    "SELECT count(*) AS n FROM model_performance_series WHERE domain = %(domain)s"
)


def locate(contract_id: str) -> tuple[str, date] | None:
    """``(canonical_city, target_date)`` for a weather contract, or ``None``.

    ``None`` means this pass cannot place the row on any station's calendar —
    the contract did not parse, it carried no city or no target date, or the city
    has no entry in ``CITY_COORDS``. Every branch is a refusal to guess, and the
    caller must keep it distinct from "the day had not closed".

    Uses the settler's own parser and city table rather than splitting the
    ticker, so the two agree by construction about which contract means which
    station-day. Two grammars coexist in the ledger (``KXHIGH-26JAN15-CHI-T35``
    and the compact ``KXHIGHDEN-26AUG01-B92.5``) and only the parser knows both.
    """
    meta = WeatherContractParser().parse(contract_id)
    if meta is None:
        return None
    city = normalize_city(meta.extra.get("city", ""))
    target = meta.extra.get("target_date")
    if not city or not target:
        return None
    try:
        return city, date.fromisoformat(target)
    except (TypeError, ValueError):  # pragma: no cover — parser pins the shape
        return None


def classify(rows: list[tuple]) -> dict[str, Any]:
    """Split scanned ledger rows into the truncated-day population and the rest.

    ``rows``: ``(prediction_id, model_id, model_version, contract_id, settled_at,
    realized_value)``. Returns the prediction_ids to flag, a per-model tally, the
    reason breakdown for everything left alone, and three censuses of what the
    flag would do to the corpus:

    * ``splits`` / ``splits_resolved`` / ``splits_unresolved`` — city-days holding
      more than one ``realized_value``, and whether flagging the truncated rows
      leaves exactly one standing.
    * ``emptied_city_days`` / ``emptied`` / ``emptied_rows`` — city-days that lose
      every row this pass can judge, by count, by name, and by row count.
    * ``margin_only`` / ``margin_minutes`` — how many of the flagged rows are
      flagged only because of the publication margin, and what that margin was.

    Pure — no database, no network, no clock. Every verdict is a function of the
    row's own ``contract_id`` and ``settled_at``, which is what makes this pass
    reproducible and its population stable across re-runs.
    """
    to_flag: list[str] = []
    unresolved: dict[str, int] = {}
    per_model: dict[str, dict[str, int]] = {}
    # (city, target_date) -> {"all": {value...}, "survivors": {value...}}
    city_days: dict[tuple[str, date], dict[str, set[float]]] = defaultdict(
        lambda: {"all": set(), "survivors": set()}
    )
    # Rows per city-day, so the emptied cohort can report a ROW count and not
    # only a city-day count. `city_days` holds SETS of values, from which a row
    # count is not recoverable — three reviewers said the "1,370 rows" figure had
    # no producing mechanism in the file, and they were right: it came from a
    # separate script. A number in this docstring must come out of this file.
    rows_per_city_day: dict[tuple[str, date], int] = defaultdict(int)
    n_checked = 0
    n_margin_only = 0

    for prediction_id, model_id, model_version, contract_id, settled_at, realized_value in rows:
        key = f"{model_id} v{model_version}"
        tally = per_model.setdefault(key, {"scanned": 0, "checked": 0, "TRUNCATED": 0})
        tally["scanned"] += 1

        placed = locate(contract_id)
        if placed is None:
            unresolved["unparsed_or_unknown_city"] = (
                unresolved.get("unparsed_or_unknown_city", 0) + 1
            )
            continue
        city, target_date = placed

        if not isinstance(settled_at, datetime) or settled_at.tzinfo is None:
            # `local_day_has_closed` RAISES on a naive instant, by design. A
            # naive `settled_at` would mean the driver returned an unzoned
            # timestamptz, which is a configuration fault rather than a property
            # of the row; treat it as unresolvable rather than letting one such
            # row abort a population of thousands.
            unresolved["settled_at_not_aware"] = unresolved.get("settled_at_not_aware", 0) + 1
            continue

        # THE ORACLE. The settler's own gate, asked about the instant this row's
        # observation window was cut rather than about now. Tri-state: None is
        # "no timezone for this station", and collapsing it into False would flag
        # a row this pass cannot judge.
        closed = local_day_has_closed(city, target_date, now=settled_at)
        if closed is None:
            unresolved["no_station_timezone"] = unresolved.get("no_station_timezone", 0) + 1
            continue

        tally["checked"] += 1
        n_checked += 1
        value = float(realized_value)
        bucket = city_days[(city, target_date)]
        bucket["all"].add(value)
        rows_per_city_day[(city, target_date)] += 1
        if closed:
            # The day HAD closed: this row's window could see all of it, so it is
            # left in measurement AND it is a candidate truth for its city-day.
            bucket["survivors"].add(value)
            continue

        tally["TRUNCATED"] += 1
        to_flag.append(str(prediction_id))

        # Would this row have survived WITHOUT the 60-minute publication margin?
        # If so its civil day had genuinely ended, and only the margin flags it.
        # That count is the entire cost of adopting the settler's margin here, and
        # it is what a reader who would draw the line at local midnight instead
        # needs in order to argue. It was measured nowhere before.
        if local_day_has_closed(city, target_date, now=settled_at, margin_minutes=0):
            n_margin_only += 1

    # The margin this pass actually used, carried out so the report can name the
    # number instead of hardcoding "60" in a sentence that would quietly become
    # false if the gate's default ever moved. Three reviewers flagged the
    # hardcoded literal for exactly that reason.
    margin = LOCAL_DAY_CLOSE_MARGIN_MINUTES

    splits = {k: v for k, v in city_days.items() if len(v["all"]) > 1}
    resolved = {k: v for k, v in splits.items() if len(v["survivors"]) == 1}
    # The COMPLEMENT of `resolved`, not a second predicate over the same set.
    # Written independently as `len(...) != 1` the two were free to drift: a
    # mutation loosening `== 1` to `>= 1` moved a split into BOTH buckets and
    # produced a report where resolved plus unresolved exceeds splits, and the
    # suite did not notice (hand mutation M8). Deriving one from the other makes
    # that report unrepresentable rather than merely untested.
    unresolved_splits = {k: v for k, v in splits.items() if k not in resolved}

    # City-days this pass empties. A city-day whose rows were ALL settled early is
    # not necessarily a "split" — they may agree perfectly on one value — so the
    # split census is blind to it, and after the flag it has ZERO rows left in
    # measurement: its ground truth leaves the scoreboard. That is the largest
    # thing this pass does and the report did not say it. Flagging them is still
    # right — the provenance argument does not depend on a surviving sibling
    # existing — but an operator approving a run deserves to see how much of the
    # corpus goes dark, and by name, not just by count.
    #
    # "EVERY ROW THIS PASS COULD JUDGE", not every scanned row. A city-day also
    # holding an unparseable or naive-timestamp row keeps that row in measurement
    # while still counting as emptied here, because unresolvable rows never enter
    # a bucket. The distinction is vacuous on the live corpus (0 unresolved of
    # 6,892) and the wording is precise anyway, because the day it stops being
    # vacuous is the day someone reads this number wrong.
    emptied = sorted(k for k, v in city_days.items() if not v["survivors"])

    return {
        "to_flag": to_flag,
        "per_model": per_model,
        "unresolved": unresolved,
        "checked": n_checked,
        "scanned": len(rows),
        "city_days": len(city_days),
        "splits": len(splits),
        "splits_resolved": len(resolved),
        "splits_unresolved": sorted(
            (city, day, sorted(v["all"]), sorted(v["survivors"]))
            for (city, day), v in unresolved_splits.items()
        ),
        "emptied_city_days": len(emptied),
        "emptied": emptied,
        "emptied_rows": sum(rows_per_city_day[k] for k in emptied),
        "margin_only": n_margin_only,
        "margin_minutes": margin,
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
    params: dict[str, Any] = {"domain": DOMAIN, "reason": REASON, "prior": PRIOR_REASON}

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
        # Non-zero on a torn restore — see the note on the flag path below.
        return 0 if restored == n else 1

    with db.get_connection() as conn, conn.cursor() as cur:
        cur.execute(_SCAN, params)
        rows = list(cur.fetchall())
        cur.execute(_COUNT_SETTLED_WITHOUT_VALUE, params)
        n_no_value = int((cur.fetchone() or (0,))[0])
        cur.execute(_COUNT_PRIOR_PASS, params)
        n_prior = int((cur.fetchone() or (0,))[0])
        cur.execute(_COUNT_SERIES_POINTS, params)
        n_series = int((cur.fetchone() or (0,))[0])

    if not rows:
        logger.info(
            "no un-quarantined settled rows with a realized_value in domain=%s — nothing to do",
            DOMAIN,
        )
        return 0

    result = classify(rows)
    to_flag = result["to_flag"]

    logger.info("quarantine scan — domain=%s", DOMAIN)
    logger.info(
        "  scanned (settled, realized_value, not already quarantined): %d", result["scanned"]
    )
    logger.info("  placed on a station calendar: %d", result["checked"])
    logger.info("  TO FLAG (local day had NOT closed at settled_at): %d", len(to_flag))
    logger.info(
        "  LEFT IN MEASUREMENT (local day HAD closed at settled_at): %d",
        result["checked"] - len(to_flag),
    )
    for key in sorted(result["per_model"]):
        s = result["per_model"][key]
        logger.info(
            "    %-28s scanned=%d checked=%d TRUNCATED=%d",
            key,
            s["scanned"],
            s["checked"],
            s["TRUNCATED"],
        )

    if result["unresolved"]:
        logger.info("  NOT FLAGGED because no verdict could be produced:")
        for reason in sorted(result["unresolved"]):
            logger.info("    %-26s %d", reason, result["unresolved"][reason])
        logger.warning(
            "    ^ %d row(s) could not be placed on any station's calendar and are being LEFT "
            "IN MEASUREMENT. That is not evidence they are correct: an unresolvable row is "
            "correlated with the defect rather than independent of it — a city that shipped "
            "without a timezone is exactly a city whose days were never gated. This pass "
            "flags only what it can prove.",
            sum(result["unresolved"].values()),
        )

    logger.info(
        "  city-days seen: %d; carrying MORE THAN ONE realized_value: %d",
        result["city_days"],
        result["splits"],
    )
    logger.info(
        "    of those, resolved to a single value by flagging the truncated rows: %d",
        result["splits_resolved"],
    )
    logger.info(
        "  of the %d to flag, flagged ONLY by the %d-minute publication margin "
        "(their civil day had ended): %d",
        len(to_flag),
        result["margin_minutes"],
        result["margin_only"],
    )
    if result["emptied_city_days"]:
        logger.warning(
            "  %d of %d city-day(s) (%d row(s)) lose EVERY row this pass could judge and "
            "will have no ground truth left in measurement. They are not necessarily "
            "'splits' — their rows may agree perfectly — so the census above cannot see "
            "them. Flagging them is still right: a truncated day is contaminated whether "
            "or not a complete sibling exists. But this is the largest effect this pass "
            "has on the corpus, and it is why %s is an operator decision rather than a "
            "footnote. Named below so the cohort can be inspected before approval.",
            result["emptied_city_days"],
            result["city_days"],
            result["emptied_rows"],
            "scripts/rescore_scoreboard.py",
        )
        for city, day in result["emptied"]:
            logger.warning("      %-5s %s", city, day)
    if result["splits_unresolved"]:
        logger.warning(
            "    %d split city-day(s) do NOT resolve — after flagging, zero or several "
            "values still stand. Their rows are flagged on the same predicate as every "
            "other row; the residual disagreement is an OPEN question about which value "
            "is truth, and nothing here answers it. Named so it is visible:",
            len(result["splits_unresolved"]),
        )
        for city, day, allv, survivors in result["splits_unresolved"]:
            logger.warning("      %-5s %s  all=%s  surviving=%s", city, day, allv, survivors)

    if n_no_value:
        logger.info(
            "  settled rows with NO realized_value (outside this pass by construction): %d",
            n_no_value,
        )
    if n_prior:
        logger.warning(
            "  %d row(s) already carry quarantine_reason=%r from an EARLIER pass and were not "
            "examined. No committed code WRITES that string — this file names it only to "
            "recognise those rows — so they have no --restore path from any merged tool, "
            "this one included. They are left exactly as they are: re-stamping them here "
            "would make them restorable by this script while reassigning a provenance this "
            "pass did not establish. Their fate is an operator decision.",
            n_prior,
            PRIOR_REASON,
        )
    logger.info("  model_performance_series points for domain=%s: %d", DOMAIN, n_series)

    if not args.execute:
        logger.info("DRY-RUN — pass --execute to flag them")
        return 0

    if not to_flag:
        logger.info("nothing to do")
        return 0

    # A TORN APPLY ROLLS BACK. `db.transaction()` rolls back on any exception,
    # so raising inside it discards the partial UPDATE.
    #
    # An earlier version of this fold committed the partial flag and then exited
    # non-zero. Two reviewers independently showed why that is the worst of the
    # three options: the warning told the operator to "re-run the dry-run and
    # reconcile", and that is impossible — `_SCAN` carries `NOT
    # COALESCE(quarantined, FALSE)`, so the rows just flagged are invisible to
    # every subsequent scan, and the only route back would have been `--restore`.
    # Rolling back keeps the approved dry-run population exactly valid, which is
    # what makes a re-run a real instruction rather than a gesture.
    torn = False
    try:
        with db.transaction() as conn, conn.cursor() as cur:
            cur.execute(_FLAG, {**params, "ids": to_flag})
            flagged = cur.rowcount or 0
            if flagged != len(to_flag):
                torn = True
                raise _TornApply(flagged)
    except _TornApply as exc:
        # The approval model is "the operator reads a count, then runs the
        # write". The scan and the write are deliberately not one transaction —
        # the real flow is two invocations minutes apart, so no transaction can
        # span the gap that matters. What one transaction CAN do is refuse to
        # leave half of it applied.
        logger.error(
            "MISMATCH, ROLLED BACK: the scan identified %d row(s) but the UPDATE matched "
            "%d. The population changed between the scan and the write. NOTHING was "
            "flagged — re-run the dry-run, reconcile the new count, and apply again.",
            len(to_flag),
            exc.flagged,
        )
        return 1
    logger.info("flagged %d row(s) quarantined (expected %d)", flagged, len(to_flag))
    if n_series:
        logger.warning(
            "model_performance_series still holds %d point(s) for domain=%s. Quarantine is a "
            "forward guard on the READS: any point already built from the rows just flagged "
            "survives this pass. Unlike the MLB lookahead pass, this one does NOT purge the "
            "domain — roughly half of this domain's settled rows are left standing and those "
            "points are built substantially from them. Rebuilding is "
            "`scripts/rescore_scoreboard.py`, and it is an operator decision.",
            n_series,
            DOMAIN,
        )
    # A TORN APPLY EXITS NON-ZERO. Both sibling passes return 0 here and warn;
    # this one deliberately does not. A partial flag reported as success is the
    # one outcome an operator cannot recover from by reading a count, because the
    # flagged set is no longer the set the approved dry-run described and nothing
    # downstream can tell. Exiting non-zero costs a re-read of a warning that was
    # already printed; exiting zero costs the ability to notice at all.
    return 1 if torn else 0


if __name__ == "__main__":
    sys.exit(main())
