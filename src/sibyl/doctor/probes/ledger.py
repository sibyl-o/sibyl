"""Measurement integrity of ``alpha_event_ledger`` — can a number computed off
this table be trusted?

THE INCIDENT THIS WOULD HAVE CAUGHT. On 2026-07-31 the crypto market baseline
was found INVERTED for ~99% of the rows feeding it. ``market_price_cents``
stores the TRADED-SIDE price: a YES row stores the ask (a P(YES) proxy), but a
NO row stores ``100 - bid``, which is the cost of NO — a P(NO) proxy. The
scoreboard read the column as P(YES) for every row. Live counts were 1,049,102
settled ``side='no'`` rows against 10,165 ``side='yes'``, so the baseline was
built almost entirely out of complemented prices. Correcting it moved the
headline ``rps_skill`` from -0.2226 to -0.1772: the sign survived, the magnitude
was wrong by ~20%.

Nothing about that was hard to see. A single ``GROUP BY domain`` counting the
two side tokens would have shown a 99:1 split in one second, and a 99:1 split in
a column whose meaning DEPENDS on the side is a question you have to answer
before you trust anything downstream of it. The count had simply never been
taken.

So this probe takes it, along with the three other ways a number off this ledger
turns out to be built on rows that were never scoreable in the first place:
the 50c paper-daemon placeholder, NULL prices, and settlement staleness. Each is
a case where the arithmetic downstream is perfectly correct and the input cohort
is not what the reader believes it is.

READ-ONLY, AND AGGREGATE-ONLY. ``alpha_event_ledger`` passed 10^6 rows in July
2026 and doctor may be run on an already-unhealthy box, so every query here is a
``GROUP BY`` that returns at most one row per domain. No statement in this module
transfers ledger ROWS, and none writes.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sibyl.doctor.probe import Finding, Severity, SkipProbe

_LEDGER_TABLE = "public.alpha_event_ledger"

# The population every check counts, published verbatim in `measured` so a reader
# never has to guess which rows a number came from. Backtest rows are excluded
# because every measurement consumer excludes them (`COALESCE(is_backtest,
# FALSE) = FALSE` is in the scoreboard's own reads) — counting them here would
# describe a cohort no scoreboard actually scores.
_SETTLED_POPULATION = "settled_at IS NOT NULL AND COALESCE(is_backtest, FALSE) = FALSE"

#: how far a domain's newest REAL settlement may lag its newest settlement of
#: any kind before the gap is itself the finding. One day absorbs ordinary
#: scheduling skew between a decision path and a shadow forecaster.
_SHADOW_GAP_DAYS = 1.0

#: How long `record_only` retains RESOLVING POWER for a domain.
#:
#: `record_only` is a RECORDING-MODE flag, not a liveness flag. A domain that
#: still writes some `record_only = FALSE` rows is one where the flag separates
#: two live populations, so "the real ones stopped" is a real measurement. A
#: domain that has written none for a month is one where the flag is CONSTANT,
#: and a constant carries no information: a decision path that died and a
#: writer that was changed to tag every row as a forecast produce the identical
#: column. Past this age the honest verdict is "this ledger cannot answer",
#: never "the domain is dead".
#:
#: This is a PREDICATE, not an allowlist — it names no domain, it is re-derived
#: from the live timestamps on every run, and it stops applying to a domain the
#: instant that domain writes one real row again. There is nothing to expire
#: because there is nothing standing.
_RECORD_ONLY_WINDOW_DAYS = 30.0

#: Silence — no settled row of ANY kind, real or record_only — that is long
#: enough to be a stopped producer rather than a slow one.
#:
#: Strictly longer than `_STALE_WARN_DAYS` so the two checks form a ladder
#: instead of contradicting each other at the same age: past 14d check 4 says
#: "measurement-starved" (WARN), and past 21d this check says "the producer
#: stopped" (CRITICAL). The extra week is one full settlement cadence for the
#: slowest domain here — sports settle weekly — so a domain gets a complete
#: additional cycle to prove it is alive before the claim hardens.
#:
#: This is the DEATH signature, and unlike a `record_only` verdict it clears on
#: its own the moment one row of any kind arrives.
_SILENT_CRITICAL_DAYS = 21.0

# The paper daemon writes an exact 50 when it has no quote to record. It is a
# sentinel, not a price, and `_market_rps_for_event` rejects the WHOLE event when
# any bracket carries one. Kept as an int because the column is INTEGER, so this
# is an exact comparison rather than a float equality test.
_PLACEHOLDER_MARKET_CENTS = 50

# Past this share of a domain's settled rows the market baseline is mostly
# unscoreable rather than occasionally thin: one ineligible bracket disqualifies
# its entire event, so the fraction of LOST EVENTS is strictly worse than the
# fraction of bad rows shown here. Placeholder and NULL prices share the
# threshold because they fail through the identical code path.
_INELIGIBLE_WARN_FRACTION = 0.25

# A domain whose side-known rows are this lopsided is one where "read the column
# as P(YES)" is not an occasional error but the default outcome.
_HEAVY_SKEW_FRACTION = 0.90

# Sports settle weekly, so a few days of silence is normal and crying wolf at
# that range would train the reader to ignore this check. Two weeks is not normal
# for any domain here, including out-of-season ones — those are genuinely starved
# and should read that way.
_STALE_NOTE_DAYS = 3.0
_STALE_WARN_DAYS = 14.0

_SECONDS_PER_DAY = 86400.0

# The 7 domain plugins. Listed because a domain with zero settled rows produces
# NO row from a GROUP BY and would therefore be invisible — the freshness check
# would pass by asking about nothing, which is precisely how a dead detector
# looks from the outside.
_EXPECTED_DOMAINS = ("crypto", "economics", "equities", "mlb", "nfl", "nhl", "weather")

# Bounds the result set no matter what the domain column contains. Seven plugins
# exist, so this only ever engages if something is writing junk domains — in
# which case truncation is itself reported rather than hidden.
_MAX_DOMAIN_ROWS = 50

_TABLE_PRESENT_SQL = "SELECT to_regclass(%s) IS NOT NULL AS table_present"

# One pass, one row per domain, no row transfer. `now()` rides along so ages are
# computed against the DATABASE clock: doctor is often run from a laptop over a
# tunnel, and a skewed local clock would silently manufacture or hide staleness.
_LEDGER_AGGREGATE_SQL = f"""
SELECT
    domain,
    now() AS db_now,
    COUNT(*) AS settled_rows,
    COUNT(*) FILTER (WHERE lower(btrim(side)) = 'no') AS side_no_rows,
    COUNT(*) FILTER (WHERE lower(btrim(side)) = 'yes') AS side_yes_rows,
    COUNT(*) FILTER (WHERE side IS NULL) AS side_null_rows,
    COUNT(*) FILTER (
        WHERE side IS NOT NULL AND lower(btrim(side)) NOT IN ('yes', 'no')
    ) AS side_unrecognized_rows,
    COUNT(*) FILTER (
        WHERE market_price_cents = {_PLACEHOLDER_MARKET_CENTS}
    ) AS placeholder_price_rows,
    COUNT(*) FILTER (WHERE market_price_cents IS NULL) AS null_price_rows,
    MAX(settled_at) AS newest_settled_at,
    COUNT(*) FILTER (WHERE COALESCE(record_only, FALSE) = FALSE) AS real_rows,
    MAX(settled_at) FILTER (
        WHERE COALESCE(record_only, FALSE) = FALSE
    ) AS newest_real_settled_at
FROM alpha_event_ledger
WHERE {_SETTLED_POPULATION}
GROUP BY domain
ORDER BY domain
LIMIT {_MAX_DOMAIN_ROWS}
"""


@dataclass(frozen=True)
class DomainStats:
    """One domain's settled-row census — raw counts, exactly as the DB returned
    them. Nothing here is derived; the finding builders do the dividing."""

    domain: str
    settled_rows: int
    side_no_rows: int
    side_yes_rows: int
    side_null_rows: int
    side_unrecognized_rows: int
    placeholder_price_rows: int
    null_price_rows: int
    newest_settled_at: Any = None
    #: rows written with `record_only = FALSE`. This counts a RECORDING MODE,
    #: not decisions: it is what the writer tagged the row as, and a writer can
    #: be changed. `live_trader._record_crypto_full_ladders` was (2026-07-14,
    #: d296a1358 / PR #1353), and every crypto row has been `record_only = TRUE`
    #: since, while the crypto book kept filling orders. So a low or frozen
    #: count here means "few rows were tagged real", and only sometimes also
    #: means "few decisions were made". `classify_liveness` is where that
    #: distinction is enforced; do not read this field as a decision census.
    real_rows: int = 0
    newest_real_settled_at: Any = None

    @property
    def side_known_rows(self) -> int:
        return self.side_no_rows + self.side_yes_rows

    @property
    def side_unusable_rows(self) -> int:
        """Rows the canonical converter cannot polarize.

        NULL and unrecognized tokens are summed because they fail identically
        under any side-aware converter that fails closed on unknown polarity:
        both vanish from the market baseline without ever surfacing as a loss.

        Stated as a property of a correct side-aware read, NOT as a claim about
        code in this tree — ``canonical_market_p_yes_cents`` lands in PR #1606
        and is not on this branch. Naming a symbol that does not exist here is
        how a remedy sends the next reader hunting for something they cannot
        find.
        """
        return self.side_null_rows + self.side_unrecognized_rows


def _coerce_int(value: Any) -> int:
    """COUNT() is never NULL, but a missing key must not crash a diagnostic."""
    if value is None:
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def parse_domain_row(row: dict[str, Any]) -> DomainStats:
    return DomainStats(
        domain=str(row.get("domain") or "?"),
        settled_rows=_coerce_int(row.get("settled_rows")),
        side_no_rows=_coerce_int(row.get("side_no_rows")),
        side_yes_rows=_coerce_int(row.get("side_yes_rows")),
        side_null_rows=_coerce_int(row.get("side_null_rows")),
        side_unrecognized_rows=_coerce_int(row.get("side_unrecognized_rows")),
        placeholder_price_rows=_coerce_int(row.get("placeholder_price_rows")),
        null_price_rows=_coerce_int(row.get("null_price_rows")),
        newest_settled_at=row.get("newest_settled_at"),
        real_rows=int(row.get("real_rows") or 0),
        newest_real_settled_at=row.get("newest_real_settled_at"),
    )


def no_side_fraction(stats: DomainStats) -> float | None:
    """Share of SIDE-KNOWN rows that are NO-side, or None if none are known.

    The denominator deliberately excludes unusable sides: mixing them in would
    dilute the skew with rows that are not on either side of the question.
    """
    known = stats.side_known_rows
    if known == 0:
        return None
    return stats.side_no_rows / known


def ineligible_severity(bad_rows: int, settled_rows: int) -> Severity:
    """Classify one domain's unscoreable-price share.

    Pure so the live fractions can be pinned in a test without a database.
    """
    if bad_rows == 0:
        return Severity.OK
    if settled_rows > 0 and bad_rows / settled_rows >= _INELIGIBLE_WARN_FRACTION:
        return Severity.WARN
    return Severity.NOTE


def staleness_severity(age_days: float | None) -> Severity:
    """Classify a domain's settlement age. ``None`` means the domain produced no
    settled rows at all, which is the worst case, not the absent one."""
    if age_days is None:
        return Severity.WARN
    if age_days >= _STALE_WARN_DAYS:
        return Severity.WARN
    if age_days >= _STALE_NOTE_DAYS:
        return Severity.NOTE
    return Severity.OK


#: Verdicts from :func:`classify_liveness`. Plain strings, not an enum, because
#: each one is printed verbatim in the finding a human reads — the token in the
#: report is the token the classifier returned, with no rendering layer between
#: them that could drift.
LIVE = "live"
SILENT = "silent"
STALLED = "stalled"
UNMEASURABLE = "unmeasurable"
NEVER_REAL = "never_real"
UNKNOWN_AGE = "unknown_age"

#: What each verdict is worth. UNMEASURABLE is deliberately NOT ranked above
#: CRITICAL even though it is an instrument limitation and `Severity.ERROR`
#: exists for exactly those. ERROR is for an instrument that BROKE — a
#: thermometer that reads nothing today and read fine yesterday, where the
#: remedy is to go fix it. This instrument did not break; it was never able to
#: answer this question for a domain that records every row as a forecast, and
#: it never will be. A permanent ERROR is a worse lie than the CRITICAL it
#: replaces: it says "go repair the probe" about a probe that is working
#: correctly, and it would page harder, forever, for a condition nobody can
#: clear. WARN plus text that says the word "cannot" is the honest rank.
_LIVENESS_SEVERITY: dict[str, Severity] = {
    LIVE: Severity.OK,
    SILENT: Severity.CRITICAL,
    STALLED: Severity.CRITICAL,
    UNMEASURABLE: Severity.WARN,
    NEVER_REAL: Severity.WARN,
    UNKNOWN_AGE: Severity.WARN,
}


def classify_liveness(
    *,
    real_rows: int,
    settled_rows: int,
    real_age_days: float | None,
    any_age_days: float | None,
) -> str:
    """Can this ledger say whether a domain's decision path is alive, and if so, is it?

    Ordered most-specific first, because the states overlap and the strongest
    CLAIM is not the strongest severity — a silent domain also has a stale real
    row, but "nothing at all is arriving" is a measurement, while "the real ones
    stopped" is an inference about a flag.

    1. ``silent``   — nothing of any kind has settled for a long time. The
       producer stopped. This is the death signature, it needs no flag to
       detect, and it clears the moment one row arrives.
    2. ``never_real`` — the domain has never written a real row. Not the same
       statement as "it stopped", and never was.
    3. ``unknown_age`` — the timestamps could not be subtracted. Reported, not
       skipped: a check that silently drops the rows it cannot evaluate is a
       detector firing into a void.
    4. ``stalled``  — real rows stopped while other rows keep arriving, AND the
       domain wrote real rows recently enough that ``record_only`` still splits
       two live populations. Genuine shadow masking.
    5. ``unmeasurable`` — same shape as ``stalled``, but no real row for longer
       than :data:`_RECORD_ONLY_WINDOW_DAYS`. The flag is constant for this
       domain, so a dead decision path and a writer retagged to record-only are
       the SAME measurement and this table cannot choose between them.

    Pure, so every threshold can be pinned against live numbers without a
    database.
    """
    if settled_rows <= 0:
        return LIVE
    if any_age_days is not None and any_age_days >= _SILENT_CRITICAL_DAYS:
        return SILENT
    if real_rows == 0:
        return NEVER_REAL
    if real_age_days is None or any_age_days is None:
        return UNKNOWN_AGE
    if real_age_days - any_age_days >= _SHADOW_GAP_DAYS:
        if real_age_days > _RECORD_ONLY_WINDOW_DAYS:
            return UNMEASURABLE
        return STALLED
    return LIVE


def liveness_severity(verdict: str) -> Severity:
    """Severity for a :func:`classify_liveness` verdict.

    An unrecognised token is ERROR, not OK: a verdict this function does not
    know is the classifier and the reporter having drifted apart, which is the
    instrument failing rather than the system.
    """
    return _LIVENESS_SEVERITY.get(verdict, Severity.ERROR)


def _age_days(newest: Any, db_now: Any) -> float | None:
    """Age of the newest settlement in days, or None if it is not computable.

    Returns None rather than guessing when the two timestamps cannot be
    subtracted (one naive, one aware). A wrong age here would be exactly the
    2026-07-31 "average reported as a rate" mistake in another costume.
    """
    if newest is None or db_now is None:
        return None
    try:
        delta = db_now - newest
        return float(delta.total_seconds()) / _SECONDS_PER_DAY
    except (TypeError, AttributeError):
        return None


def _staleness_sort_key(age_days: float | None) -> float:
    """Sort key placing the stalest domain first.

    An age that could not be computed sorts LAST — it must not pretend to be
    either fresh or stale. ``+inf`` rather than a large constant because a
    clock-skewed row can yield a NEGATIVE age (settled_at in the future), and a
    finite sentinel would then sort behind it.
    """
    return -age_days if age_days is not None else float("inf")


def _stamp(value: Any) -> Any:
    """Render a timestamp for `measured` without changing what it says."""
    isoformat = getattr(value, "isoformat", None)
    return isoformat() if callable(isoformat) else value


def _resolve_db(db: Any | None) -> Any:
    """Return an injected DB handle, or build the shared one.

    Imported locally: `sibyl.db` pulls in psycopg2, and `sibyl doctor` must stay
    cheap to start on a host that has no database at all.
    """
    if db is not None:
        return db
    try:
        from sibyl.db import get_db
    except Exception as exc:  # noqa: BLE001 - any import failure means "not here"
        raise SkipProbe(f"sibyl.db is unavailable ({type(exc).__name__}: {exc})") from exc
    try:
        return get_db()
    except Exception as exc:  # noqa: BLE001 - unconfigured is a location, not a fault
        raise SkipProbe(f"no database configured ({type(exc).__name__}: {exc})") from exc


class LedgerProbe:
    """Is the ``alpha_event_ledger`` cohort what a reader of it believes?

    ``db`` is injectable so tests run against a fake; the default resolves the
    shared :class:`~sibyl.db.SibylDatabase` singleton lazily, inside
    :meth:`run`, so constructing the probe never touches a socket.
    """

    name = "ledger"
    summary = "alpha_event_ledger integrity — side skew, unscoreable prices, freshness"

    def __init__(self, db: Any | None = None) -> None:
        self._db = db

    def run(self) -> list[Finding]:
        db = _resolve_db(self._db)

        # Everything up to and including this query is the "can I run here?"
        # phase, so a failure is a SKIP: no reachable ledger is a fact about
        # where doctor was invoked. Once it succeeds the environment is proven,
        # and any later failure is a real error that must propagate rather than
        # be laundered into a skip.
        try:
            present = db.fetch_all_dicts(_TABLE_PRESENT_SQL, (_LEDGER_TABLE,))
        except Exception as exc:  # noqa: BLE001 - unreachable DB is a location
            raise SkipProbe(f"database unreachable ({type(exc).__name__}: {exc})") from exc
        if not present or not present[0].get("table_present"):
            raise SkipProbe(f"{_LEDGER_TABLE} does not exist in this database")

        rows = db.fetch_all_dicts(_LEDGER_AGGREGATE_SQL)
        stats = [parse_domain_row(row) for row in rows]
        db_now = rows[0].get("db_now") if rows else None

        if not stats:
            return [self._empty_ledger_finding()]

        findings = [
            self._side_skew_finding(stats),
            self._unscoreable_price_finding(
                stats,
                count_of=lambda s: s.placeholder_price_rows,
                key="placeholder_price_rows",
                noun=f"the exact-{_PLACEHOLDER_MARKET_CENTS}c placeholder price",
                cause=(
                    f"{_PLACEHOLDER_MARKET_CENTS} is what the paper daemon writes when it "
                    "has no quote to record, so those rows carry a sentinel rather than a "
                    "market opinion"
                ),
                remedy=(
                    "Any EVENT containing one placeholder bracket is dropped whole from the "
                    "market baseline, so the share of lost events exceeds the row share "
                    "above. Fix the writer to persist the real touch price (or to record no "
                    "price at all, which is at least honest) before reading market-relative "
                    "skill for this domain."
                ),
            ),
            self._unscoreable_price_finding(
                stats,
                count_of=lambda s: s.null_price_rows,
                key="null_price_rows",
                noun="a NULL market_price_cents",
                cause="no price was persisted at decision time for those rows",
                cause_is_absence=True,
                remedy=(
                    "A NULL price makes its event market-ineligible exactly as the "
                    "placeholder does. Check that the decision path stamps a price for this "
                    "domain; until it does, model-vs-market numbers here are computed on the "
                    "surviving minority of events, not on the cohort."
                ),
            ),
            self._freshness_finding(stats, db_now),
            self._shadow_masking_finding(stats, db_now),
        ]
        if len(rows) >= _MAX_DOMAIN_ROWS:
            findings.append(self._truncation_finding(len(rows)))
        return findings

    def _empty_ledger_finding(self) -> Finding:
        """A reachable but empty ledger is a WARN, not an OK.

        Every downstream number is vacuous in this state, and returning a clean
        bill of health for it is the failure this whole package exists to stop.
        """
        return Finding(
            probe=self.name,
            severity=Severity.WARN,
            headline="alpha_event_ledger holds 0 settled non-backtest rows",
            measured={
                "settled_rows_total": 0,
                "domains_examined": 0,
                "population_filter": _SETTLED_POPULATION,
            },
            inferred=(
                "no measurement computed off this ledger has any support; a scoreboard "
                "reading it will produce empty series rather than an error"
            ),
            remedy=(
                "Expected on a fresh or restored database. On a production box it means the "
                "settlement path is not writing — check the settlement bus subscribers and "
                "sibyl-settlement-reconciler.timer."
            ),
        )

    def _side_skew_finding(self, stats: list[DomainStats]) -> Finding:
        """CHECK 1 — how the settled cohort splits across ``side``.

        WARN when any side is unusable, because those rows leave the market
        baseline silently; otherwise NOTE, since a skew is a fact about the
        strategy mix and not by itself a defect.
        """
        # Unusable sides first, then most NO-skewed, then biggest: the ordering
        # of `measured` is the triage order.
        ordered = sorted(
            stats,
            key=lambda s: (
                -s.side_unusable_rows,
                -(no_side_fraction(s) or 0.0),
                -s.settled_rows,
            ),
        )
        worst = ordered[0]

        measured: dict[str, Any] = {
            "population_filter": _SETTLED_POPULATION,
            "domains_examined": len(stats),
        }
        for s in ordered:
            measured[f"{s.domain}_settled_rows"] = s.settled_rows
            measured[f"{s.domain}_side_no_rows"] = s.side_no_rows
            measured[f"{s.domain}_side_yes_rows"] = s.side_yes_rows
            measured[f"{s.domain}_side_null_rows"] = s.side_null_rows
            measured[f"{s.domain}_side_unrecognized_rows"] = s.side_unrecognized_rows

        unusable_total = sum(s.side_unusable_rows for s in stats)
        severity = Severity.WARN if unusable_total else Severity.NOTE

        headline = (
            f"{worst.domain}: {worst.side_no_rows:,} settled rows are side='no' "
            f"vs {worst.side_yes_rows:,} side='yes'"
        )
        if worst.side_unusable_rows:
            headline += f", and {worst.side_unusable_rows:,} carry no usable side"

        # Every operand of every fraction below is already in `measured`, which
        # is the only condition under which a derived number may be stated.
        parts: list[str] = []
        skewed = [s for s in ordered if (no_side_fraction(s) or 0.0) >= _HEAVY_SKEW_FRACTION]
        for s in skewed:
            fraction = no_side_fraction(s) or 0.0
            parts.append(
                f"{s.domain} is {fraction * 100:.1f}% NO-side "
                f"({s.side_no_rows} of {s.side_known_rows} side-known rows)"
            )
        if skewed:
            parts.append(
                "market_price_cents on a NO row is 100 - bid (the cost of NO), so any "
                "consumer reading the column as P(YES) is inverted for that share of the "
                "cohort — this is the 2026-07-31 crypto baseline bug"
            )
        else:
            parts.append("no domain is skewed past 90% toward one side")
        if unusable_total:
            parts.append(
                f"{unusable_total} row(s) have a NULL or unrecognized side; the canonical "
                "converter fails closed on those, so they drop out of the market baseline "
                "without appearing anywhere as a loss"
            )

        return Finding(
            probe=self.name,
            severity=severity,
            headline=headline,
            measured=measured,
            inferred="; ".join(parts),
            remedy=(
                "Read the column through a side-aware canonical converter, never as a "
                "raw P(YES): it must complement NO rows and fail closed on unknown "
                "polarity. (canonical_market_p_yes_cents in sibyl/monitoring/scoreboard.py "
                "does exactly this once PR #1606 merges — it is NOT on this branch yet.) "
                "Any query that drops `side` from its projection reinstates the inversion "
                "silently. Rows with no usable side need a writer fix in "
                "AlphaEventLedger.record_prediction; they are unscoreable until then."
            ),
        )

    def _unscoreable_price_finding(
        self,
        stats: list[DomainStats],
        *,
        count_of: Callable[[DomainStats], int],
        key: str,
        noun: str,
        cause: str,
        remedy: str,
        cause_is_absence: bool = False,
    ) -> Finding:
        """CHECKS 2 and 3 — rows whose price cannot enter the market baseline.

        Shared between the placeholder and the NULL case on purpose: they are not
        merely similar, they disqualify an event through the same branch of
        ``_market_rps_for_event``, so measuring them to different standards would
        misrepresent one of them.
        """
        ordered = sorted(
            stats,
            key=lambda s: (
                -(count_of(s) / s.settled_rows if s.settled_rows else 0.0),
                -count_of(s),
            ),
        )

        measured: dict[str, Any] = {
            "population_filter": _SETTLED_POPULATION,
            "domains_examined": len(stats),
            f"{key}_total": sum(count_of(s) for s in stats),
            "settled_rows_total": sum(s.settled_rows for s in stats),
        }
        for s in ordered:
            measured[f"{s.domain}_{key}"] = count_of(s)
            measured[f"{s.domain}_settled_rows"] = s.settled_rows
        if not cause_is_absence:
            measured["placeholder_sentinel_cents"] = _PLACEHOLDER_MARKET_CENTS

        severity = max(
            (ineligible_severity(count_of(s), s.settled_rows) for s in stats),
            default=Severity.OK,
        )

        worst = ordered[0]
        if count_of(worst) == 0:
            headline = f"no settled row in {len(stats)} domain(s) carries {noun}"
            inferred = f"{cause}; no event is disqualified from the market baseline this way"
        else:
            headline = (
                f"{worst.domain}: {count_of(worst):,} of {worst.settled_rows:,} settled "
                f"rows carry {noun}"
            )
            offenders = [
                f"{s.domain} {count_of(s) / s.settled_rows * 100:.1f}% "
                f"({count_of(s)} of {s.settled_rows})"
                for s in ordered
                if count_of(s) and s.settled_rows
            ]
            inferred = f"{cause}; unscoreable share by domain: " + ", ".join(offenders)

        return Finding(
            probe=self.name,
            severity=severity,
            headline=headline,
            measured=measured,
            inferred=inferred,
            remedy=remedy,
        )

    def _shadow_masking_finding(self, stats: list[DomainStats], db_now: Any) -> Finding:
        """CHECK 5 — is a domain's decision path alive, and can this table tell?

        THE HAZARD IS REAL. A ``record_only`` row settles and scores exactly
        like a real one — that is the point of it — so every check that counts
        settled rows is blind to a domain whose output has become entirely
        forecasts. Row counts, settlement freshness and ~1,590 scoreboard series
        can all stay green on record-only output alone.

        THE FIRST INSTRUMENT FOR IT WAS WRONG, and this is the correction.
        Shipped 2026-08-29 (PR #1998), the check read ``record_only = FALSE`` as
        "a decision path acted" and reported crypto as *stalled since
        2026-07-15* at CRITICAL, on the reasoning that its real production had
        stopped and only its shadow forecaster survived.

        Crypto's production did not stop. What changed on 2026-07-14 was the
        WRITER: commit ``d296a1358`` (PR #1353, "P1b full-ladder partition
        recording") made ``_record_crypto_full_ladders`` the single writer of
        the crypto partition and tagged **every** crypto row ``record_only =
        True``, because crypto paper is observe-only and every row is therefore
        a forecast rather than a trade. The book kept trading straight through
        it: ``paper_ledger_events`` holds 1,902 crypto fills covering 166,772
        contracts between 2026-08-05 and 2026-08-29. Two other modules already
        state the rule in as many words — ``scoreboard.py`` ("every crypto row
        is record_only") and ``measurement_health.py``, both of which scope
        their ``record_only`` exclusions to weather *because* of it.

        So the CRITICAL was unclearable by construction. No crypto row will ever
        be written with ``record_only = FALSE`` again; ``newest_real_settled_at``
        is frozen at 2026-07-15 forever and its age only grows. With PR #2072
        routing doctor CRITICALs into the incident queue, that is one crypto
        incident per day in perpetuity, from a false premise.

        THE FIX IS TO STOP TREATING A RECORDING-MODE FLAG AS A LIVENESS SIGNAL.
        ``record_only`` discriminates only while a domain writes both kinds of
        row. Once it writes one kind, the column is a constant, and a constant
        cannot distinguish a decision path that died from a writer that was
        changed — those are the SAME measurement. :func:`classify_liveness`
        makes that the reportable outcome, so the check now emits one of:

        * **silent** (CRITICAL) — nothing of any kind has settled for
          :data:`_SILENT_CRITICAL_DAYS`. The producer stopped. This needs no
          flag, it is the actual death signature, and it clears by itself the
          moment a row arrives.
        * **stalled** (CRITICAL) — real rows stopped while other rows keep
          arriving, and the domain wrote real rows inside
          :data:`_RECORD_ONLY_WINDOW_DAYS`, so the flag still splits two live
          populations. This is the original hazard, kept.
        * **unmeasurable** (WARN) — the same shape, but no real row for longer
          than that window. Says the ledger cannot answer, and says which other
          source can.
        * **never_real** (WARN) — never wrote a real row at all. A different
          statement from "it stopped", and it always was.

        WHAT THIS DELIBERATELY DOES NOT DO. It does not consult
        ``paper_ledger_events`` — the obvious "measure liveness from fills"
        source — because that table's ``domain`` column is a DIFFERENT namespace
        from this one's. Live gmk carries ``copy``, ``vrp``, ``unknown``,
        ``mm_economics``, ``weather_ensemble`` and six separate ``equities_*``
        books there, and ``paper_ledger.domain_from_checkpoint_path`` documents
        its own history of filing 257 crypto fills under the literal domain
        ``"state.json"``. Joining two mismatched namespaces to rescue one
        verdict would build a second instrument with the first one's disease.
        The remedy names that table for a HUMAN to read, which is the right
        weight for evidence that needs a namespace judgement.

        A CONSEQUENCE, STATED RATHER THAN HIDDEN: ``stalled`` decays into
        ``unmeasurable`` as a domain's last real row ages past the window. That
        is not the claim weakening arbitrarily — the confidence in "it stopped"
        came from having recent real rows to compare against, and it should
        expire with them.
        """
        verdicts: list[tuple[DomainStats, str, float | None, float | None]] = []
        measured: dict[str, Any] = {
            "population_filter": _SETTLED_POPULATION,
            "db_now": _stamp(db_now),
            "shadow_definition": "record_only IS NOT TRUE counts as real",
            "domains_examined": len(stats),
            "shadow_gap_days": _SHADOW_GAP_DAYS,
            "record_only_window_days": _RECORD_ONLY_WINDOW_DAYS,
            "silent_critical_days": _SILENT_CRITICAL_DAYS,
        }

        for s in stats:
            shadow = max(s.settled_rows - s.real_rows, 0)
            measured[f"{s.domain}_real_rows"] = s.real_rows
            measured[f"{s.domain}_shadow_rows"] = shadow
            measured[f"{s.domain}_newest_settled_at"] = _stamp(s.newest_settled_at)
            measured[f"{s.domain}_newest_real_settled_at"] = _stamp(s.newest_real_settled_at)
            real_age = _age_days(s.newest_real_settled_at, db_now)
            any_age = _age_days(s.newest_settled_at, db_now)
            verdicts.append(
                (
                    s,
                    classify_liveness(
                        real_rows=s.real_rows,
                        settled_rows=s.settled_rows,
                        real_age_days=real_age,
                        any_age_days=any_age,
                    ),
                    real_age,
                    any_age,
                )
            )

        severity = max((liveness_severity(v) for _, v, _, _ in verdicts), default=Severity.OK)

        # Worst first: the triage order is the reading order.
        flagged = sorted(
            (v for v in verdicts if v[1] != LIVE),
            key=lambda v: -liveness_severity(v[1]),
        )
        if not flagged:
            headline = "no domain is kept fresh by shadow rows alone"
        else:
            groups: dict[str, list[str]] = {}
            for s, verdict, _, _ in flagged:
                groups.setdefault(verdict, []).append(s.domain)
            headline = "; ".join(
                f"{len(names)} domain(s) {verdict.upper()}: " + ", ".join(names)
                for verdict, names in groups.items()
            )

        bits: list[str] = []
        for s, verdict, real_age, any_age in flagged:
            if verdict == SILENT:
                bits.append(
                    f"{s.domain} has settled NOTHING of any kind for "
                    f"{any_age:.1f}d (newest {_stamp(s.newest_settled_at)}) — its "
                    f"producer stopped, which is the death signature, and this one "
                    f"is true whatever record_only says and clears when a row arrives"
                )
            elif verdict == STALLED:
                bits.append(
                    f"{s.domain} last wrote a real row {_stamp(s.newest_real_settled_at)} "
                    f"({real_age:.1f}d ago) while still settling record_only rows today, "
                    f"and it was writing real rows inside the "
                    f"{_RECORD_ONLY_WINDOW_DAYS:.0f}d window, so record_only still "
                    f"separates two live populations here and this IS a stall"
                )
            elif verdict == UNMEASURABLE:
                bits.append(
                    f"{s.domain} has written no record_only=FALSE row for "
                    f"{real_age:.1f}d — longer than the "
                    f"{_RECORD_ONLY_WINDOW_DAYS:.0f}d window — while rows keep "
                    f"arriving ({any_age:.1f}d old). record_only is a RECORDING-MODE "
                    f"flag: with it constant, a decision path that died and a writer "
                    f"changed to record every row as a forecast are the same "
                    f"measurement. This ledger CANNOT say whether {s.domain} is "
                    f"alive, and it is not saying that it is"
                )
            elif verdict == NEVER_REAL:
                bits.append(
                    f"{s.domain} has NEVER written a real row ({s.settled_rows} settled, "
                    "all record_only) — by design for a record-only domain, but it "
                    "cannot be read as a live decision path"
                )
            else:  # UNKNOWN_AGE and any future token liveness_severity flags
                bits.append(
                    f"{s.domain} verdict {verdict!r}: its ages were not computable "
                    "(clock types differ), so liveness was not evaluated — reported "
                    "rather than dropped, because a check that silently skips the "
                    "rows it cannot read is a detector firing into a void"
                )
        inferred = "; ".join(bits) or (
            "every domain's newest real settlement tracks its newest settlement"
        )

        return Finding(
            probe=self.name,
            severity=severity,
            headline=headline,
            measured=measured,
            inferred=inferred,
            remedy=(
                "SILENT: the producer stopped — check that domain's paper daemon and "
                "settlement subscriber; it clears when rows resume. STALLED: a "
                "forecaster settles and scores like production, so counts and "
                "staleness stay green while nothing is decided — check whether the "
                "decision path is writing record_only for everything. UNMEASURABLE: "
                "do NOT read it as healthy and do NOT read it as dead. Answer it from "
                "a source that does not share record_only's semantics — fills and "
                "settlements in paper_ledger_events, or the daemon's own heartbeat — "
                "but note that table's `domain` column is a different namespace from "
                "this one's (it carries copy, vrp, unknown, mm_economics, "
                "weather_ensemble and six equities_* books), so match the books by "
                "hand rather than joining on the name."
            ),
        )

    def _freshness_finding(self, stats: list[DomainStats], db_now: Any) -> Finding:
        """CHECK 4 — when each domain last settled anything.

        Includes domains that are ABSENT from the aggregate. A domain with zero
        settled rows produces no GROUP BY row, so a naive freshness check passes
        by asking about nothing — the same shape as a detector that fires into a
        void. Absence is the strongest form of starvation, so it is reported as
        such rather than omitted.

        DELIBERATELY COUNTS ``record_only`` ROWS, and is right to. This check
        asks "is the DATA fresh enough to score?", and a record-only row scores
        exactly like any other — the scoreboard's own crypto cohort includes
        them (``scoreboard.py`` excludes ``record_only`` for weather ONLY). So
        no ``record_only``-as-liveness assumption lives here: reading a
        forecast-only domain as fresh is the correct answer to THIS question.
        Whether anything is DECIDING is check 5's question, and it is a
        different one — which is exactly why a domain can be green here and
        flagged there.
        """
        present = {s.domain for s in stats}
        missing = [d for d in _EXPECTED_DOMAINS if d not in present]

        ages: dict[str, float | None] = {
            s.domain: _age_days(s.newest_settled_at, db_now) for s in stats
        }
        ordered = sorted(stats, key=lambda s: _staleness_sort_key(ages[s.domain]))

        measured: dict[str, Any] = {
            "population_filter": _SETTLED_POPULATION,
            "db_now": _stamp(db_now),
            "domains_examined": len(stats),
            "domains_expected": list(_EXPECTED_DOMAINS),
            "domains_with_zero_settled_rows": missing,
        }
        for s in ordered:
            measured[f"{s.domain}_newest_settled_at"] = _stamp(s.newest_settled_at)
            measured[f"{s.domain}_settled_rows"] = s.settled_rows

        severity = max(
            [staleness_severity(ages[s.domain]) for s in stats]
            + [staleness_severity(None) for _ in missing],
            default=Severity.OK,
        )

        stalest = ordered[0]
        if missing:
            headline = (
                f"{len(missing)} of {len(_EXPECTED_DOMAINS)} domains have 0 settled rows: "
                + ", ".join(missing)
            )
        else:
            headline = (
                f"{stalest.domain} last settled at {_stamp(stalest.newest_settled_at)} "
                f"(database clock {_stamp(db_now)})"
            )

        # Ages are DERIVED from the two timestamps published above, so they are
        # stated here and never in the headline or in `measured`.
        parts: list[str] = []
        for s in ordered:
            age = ages[s.domain]
            parts.append(
                f"{s.domain} {age:.1f}d"
                if age is not None
                else f"{s.domain} age-not-computable (clock types differ)"
            )
        inferred = "days since newest settlement: " + ", ".join(parts)
        if missing:
            inferred += (
                f"; {', '.join(missing)} produced no settled row at all, so no age exists "
                "and every measurement for them is computed on nothing"
            )

        return Finding(
            probe=self.name,
            severity=severity,
            headline=headline,
            measured=measured,
            inferred=inferred,
            remedy=(
                f"Past {_STALE_WARN_DAYS:.0f} days a domain is measurement-starved regardless "
                "of how good its other numbers look — a promotion gate reading it is ranking "
                "on stale evidence. Check that domain's settlement subscriber and its market "
                "scanner; sibyl-settlement-reconciler.timer back-fills aged-open rows."
            ),
        )

    def _truncation_finding(self, returned: int) -> Finding:
        return Finding(
            probe=self.name,
            severity=Severity.NOTE,
            headline=f"domain aggregate hit its {_MAX_DOMAIN_ROWS}-row cap ({returned} returned)",
            measured={
                "domain_rows_returned": returned,
                "domain_row_limit": _MAX_DOMAIN_ROWS,
                "domains_expected": list(_EXPECTED_DOMAINS),
            },
            inferred=(
                "the checks above describe only the domains that fit under the cap; with 7 "
                "plugins defined, hitting it means something is writing unexpected domain values"
            ),
            remedy="Inspect DISTINCT domain in alpha_event_ledger — the writer is stamping junk.",
        )


__all__ = [
    "LIVE",
    "NEVER_REAL",
    "SILENT",
    "STALLED",
    "UNKNOWN_AGE",
    "UNMEASURABLE",
    "DomainStats",
    "LedgerProbe",
    "classify_liveness",
    "ineligible_severity",
    "liveness_severity",
    "no_side_fraction",
    "parse_domain_row",
    "staleness_severity",
]
