"""Hunt data packets: the generator's only view of the data (PILOT PR3, PLAN §3).

PURE builders turn TRAIN-only query rows into four cards, plus the two indexes the
spec validator (``hunt_spec``) and the cycle runner (``hunt_cycle``) consume. The
I/O half (running the committed ``scripts/hunt/sql/*.sql`` read-only on gmk and
building the sandbox) is ``scripts/hunt/build_packets.py``.

Packet layout: ``<out>/<week>/<domain>/``

``data_card.json`` (``hunt-data-card-1``)
    ``{schema, domain, week, train_end, as_of, holdout_rule, notes[], o_columns[],
    suppression, export_window_h, coverage[], inputs{}, facts[]}`` plus, for weather,
    ``max_quote_age_s`` (:data:`MAX_QUOTE_AGE_S`) and ``quote_exclusions{late, stale}``
    (each ``"X of N"`` from the ``*ALL`` coverage row, ``"NA"`` without one).
    ``export_window_h`` is the NFL sandbox export's pre-kickoff window in hours (null for
    weather). An NFL card also carries ``fact_exclusions{<ttc bucket>: "X of N"}``: the
    fact rows dropped because their ttc bucket lies outside the hours the sandbox exports
    or the harness reads (:func:`nfl_split_facts`; N = fact rows before the drop, ``"NA"``
    when the counts were not passed). ``inputs`` carries ``max_cluster_date`` like every
    other dated row. Each fact is ``{id: "P###", pid, domain, week, text, values{},
    query}``. ``values`` holds the cell dims (series, side, band, ttc; ``*ALL`` marks a
    rolled-up dim) and every measured column; a NULL is ``"NA"``. Outcome-revealing
    (class O) columns are ``"[n<10]"`` unless the cell's ``n_clusters`` is an int >= 10
    (a NULL or float count suppresses).
    ``pid`` is a cross-build id (sha256 of ``domain|series|side|band|ttc``, 10 hex).
``terms_card.json`` (``hunt-terms-card-1``)
    ``{schema, domain, week, train_end, as_of, status, unverified_items[], notes[],
    terms[]}``. A weather term is ``{id: "T###", pid, ..., values{series, n, td_first,
    td_last, ex_ticker, geom, src, station_code, template, example_text}}``. An NFL term
    (``nfl_terms.sql``, :func:`build_nfl_terms`) is one CLAUSE of one template's first
    ticker: ``values{series, clause, n, td_first, td_last, ex_ticker, ex_observed_at,
    ex_rules_sha256, template_id, quote}`` (``quote`` is the venue's raw text; the
    ``threshold`` clause adds ``n_floor_ok, n_suffix_ok, ex_floor_strike, ex_n``; the
    ``settlement_source`` clause has no quote and states what the text does not name).
    ``status`` is ``rules_primary`` when venue rules text was read, or
    :data:`TERMS_UNVERIFIED` when none exists as of ``as_of`` (and, for NFL, when
    :func:`nfl_terms_problems` finds a gap).
    A CRYPTO card (:func:`build_crypto_terms`; ``crypto`` is a :data:`TERMS_DOMAINS` member
    but not yet a :data:`PACKET_DOMAINS` one) is built from the backfill's stored venue
    market objects, not SQL; its term is ``{id, ..., values{series, n, td_first, td_last,
    key, ...}}`` and the card adds ``reality[]`` (the R1-R3 results of
    :mod:`sibyl.research.hunt_crypto_terms`, each ``X of N`` with the ``max_close_date`` it
    ran under; the card, and :func:`assert_cards_train_only`, refuse one after ``train_end``,
    one without a date, and, at the card, one with ``N == 0``). It is
    :data:`TERMS_UNVERIFIED` when any of R1-R3 is missing or fails, or while any
    :data:`_CRYPTO_ALWAYS_DEPENDED` item is still unverified (none since 2026-10-29)
    (:func:`crypto_terms_problems`).
``anomalies.json`` (``hunt-anomalies-1``)
    ``{schema, domain, week, train_end, as_of, header, anomalies[]}``; each is
    ``{id: "A###", text, values{}, query}``. Anomalies are PROMPTS, not citable facts.
``graveyard.json`` (``hunt-graveyard-digest-1``)
    ``{schema, domain, view, rows[], charged_fingerprints[]}``; each row is ``{id,
    graveyard_no?, fingerprint, mechanism, mechanism_key, key?, stage, outcome:
    PASS|NON_PASS, reason_code?}``.
    The pass bit is the only outcome shown; ``reason_code`` appears only for a
    non-PASS row killed at a pre-alpha stage (:data:`PRE_ALPHA_STAGES`), never for a
    row past freeze (ADR-032 A13). ``charged_fingerprints`` (audit gap 11) is the sorted
    generator fingerprints of the hunt ledger's charge rows for the domain, read at build
    time (``scripts/hunt/sql/hunt_charges.sql``); V2 refuses each, with no outcome shown.
``packet.json`` (``hunt-packet-1``)
    ``{schema, domain, week, train_end, as_of, files{name: sha256}, sandbox{file,
    dump_sha256, tables{name: {columns, rows, rows_sha256}}}, sql_sha256{},
    content_sha256, sandbox_file_sha256}``. ``content_sha256`` is the sha256 of the
    canonical JSON of every key except itself and ``sandbox_file_sha256``. It depends on
    neither build time nor the SQLite library: the sandbox enters it as
    ``dump_sha256`` (``TrainSandbox.dump_sha256``, a canonical dump of the tables), never
    as file bytes (header bytes 96-99 are the writer library's version).
    ``sandbox_file_sha256`` is integrity METADATA: :class:`PacketIndex` checks the file
    against it on load, AND recomputes the file's ``dump_sha256`` and refuses unless it
    equals the hashed ``sandbox.dump_sha256`` (the unhashed file sha alone could be
    rewritten to match a swapped file).
``build_meta.json``
    Build time, host, per-query wall seconds and row counts. NEVER hashed, never
    shown to the generator.
``train.sqlite``
    The TRAIN sandbox (``hunt_sandbox.TrainSandbox``).

Determinism: rows are re-sorted in Python on an explicit key before numbering (the
server's order is never trusted), values come from JSON (never re-floated from
text), and every JSON file is :func:`canonical_json` (``sort_keys``, compact
separators, ``ensure_ascii=False``, one trailing newline).

Refusals (:class:`PacketRefused`, nothing is written): a missing or malformed
``train_end`` / ``as_of``; ``as_of`` earlier than ``train_end + 1 day`` at 00:00Z;
any row whose cluster date is after ``train_end`` (checked per source, and again over
every emitted card by :func:`assert_cards_train_only`); a row whose columns differ from
the declared schema.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from fractions import Fraction
from pathlib import Path
from typing import Any

from sibyl.civil import Basis, day_bounds
from sibyl.research import hunt_crypto_terms as hct
from sibyl.research.hunt_crypto_split import CryptoSplit
from sibyl.research.hunt_crypto_steering import CryptoHoldoutSteering, check_generator_text
from sibyl.research.hunt_nfl_props import ANCHOR_HOURS, ANCHOR_MAX_AGE_HOURS
from sibyl.research.hunt_sandbox import TrainSandbox
from sibyl.research.hunt_spec import QUOTE_MAX_AGE_S_DEFAULT

# ---- constants ---------------------------------------------------------------------
PACKET_SCHEMA = "hunt-packet-1"
DATA_CARD_SCHEMA = "hunt-data-card-1"
TERMS_CARD_SCHEMA = "hunt-terms-card-1"
ANOMALIES_SCHEMA = "hunt-anomalies-1"
GRAVEYARD_DIGEST_SCHEMA = "hunt-graveyard-digest-1"

#: Packet domains this builder knows (each is a member of ADR-032's HUNT_DOMAINS;
#: NFL props are the domain ``nfl``).
PACKET_DOMAINS = ("weather", "nfl")
#: Domains :func:`terms_card` can build. ``crypto`` has a terms card (crypto plan step 2)
#: before it has packets (step 5 adds it to PACKET_DOMAINS); every other builder refuses it.
TERMS_DOMAINS = (*PACKET_DOMAINS, "crypto")

#: The committed graveyard seed: rows #1-#4 (crossed rungs, H1, H3, H5).
SEED_PATH = Path(__file__).resolve().parent / "data" / "hunt_graveyard_seed.json"

CARD_FILES = ("data_card", "terms_card", "anomalies", "graveyard")
SANDBOX_FILE = "train.sqlite"

#: Outcome-revealing columns (class O): blank on cells with < O_MIN_CLUSTERS clusters.
O_COLUMNS = ("n_settled_quotes", "n_settled_tickers", "side_win_rate_q", "mean_px_settled")
O_MIN_CLUSTERS = 10
SUPPRESSED = "[n<10]"
#: F1: a weather quote is usable only when observed at or before the decision and at most
#: this many seconds before it (the harness's quote_max_age_s default).
MAX_QUOTE_AGE_S: int = QUOTE_MAX_AGE_S_DEFAULT
#: Bounds of a declared NFL export window, hours.
EXPORT_WINDOW_H_RANGE = (1, 24 * 14)
#: ``nfl_facts.sql``'s ttc buckets as half-open ``(lo, hi]`` hours to kickoff, the sandbox
#: export's own cut (``observed_at < kickoff AND observed_at >= kickoff - window``): a quote
#: AT kickoff is in-game ``a:<0h``, one at exactly kickoff - 24h is in ``d:6-24h``. Pinned to
#: the query's CASE (comparator included) by a test, so a new or moved bucket fails a test.
NFL_TTC_BUCKETS_H: dict[str, tuple[float, float]] = {
    "a:<0h": (float("-inf"), 0.0),
    "b:0-1h": (0.0, 1.0),
    "c:1-6h": (1.0, 6.0),
    "d:6-24h": (6.0, 24.0),
    "e:24-72h": (24.0, 72.0),
    "f:>=72h": (72.0, float("inf")),
}
#: The packet.json keys outside ``content_sha256``.
_UNHASHED_PACKET_KEYS = ("content_sha256", "sandbox_file_sha256")
NA = "NA"
TERMS_UNVERIFIED = "[UNVERIFIED: venue terms not read]"

_DIMS = ("series", "side", "band", "ttc")
_FACT_METRICS: dict[str, tuple[str, ...]] = {
    "weather": (
        "n_quotes", "n_tickers", "n_clusters", "n_two_sided",
        "sp_p10", "sp_p50", "sp_p90", "age_p10", "age_p50", "age_p90",
        "fee1_p50", "fee10_pc_p50", *O_COLUMNS,
    ),
    "nfl": (
        "n_quotes", "n_tickers", "n_clusters", "n_two_sided",
        "sp_p10", "sp_p50", "sp_p90", "sz_p10", "sz_p50", "sz_p90",
        "lag_p50", "lag_p99", "fee1_p50", "fee10_pc_p50", *O_COLUMNS,
    ),
}  # fmt: skip
_FACT_QUERY = {"weather": "wx_facts.sql", "nfl": "nfl_facts.sql"}
_TERM_COLUMNS = (
    "series", "n", "td_first", "td_last", "ex_ticker", "geom", "src", "station_code",
    "template", "example_text",
)  # fmt: skip
_SLC_COLUMNS = (
    "series", "side", "geom", "n_tickets", "n_contracts", "n_weeks", "first_day", "last_day",
    "loss_p50", "loss_sum", "pp_p50", "recurring", "max_target_date",
)  # fmt: skip
_ADC_COLUMNS = (
    "domain", "model", "n_tickets", "n_weeks", "first_day", "last_day", "ic_delta_p50",
    "current_ic_p50", "baseline_ic_p50", "recurring", "max_day",
)  # fmt: skip
#: The columns of each domain's coverage rows (``*_coverage.sql``): a row with any other
#: column set is refused, so no unreviewed column reaches the data card (and the generator).
COVERAGE_COLUMNS: dict[str, tuple[str, ...]] = {
    "weather": (
        "series", "rows_train", "train_quarantined", "train_no_touch", "train_not_two_sided",
        "train_quote_n", "train_quote_late", "train_quote_stale", "train_tickers",
        "train_tickers_settled", "train_clusters", "train_clusters_settled", "td_min",
        "max_cluster_date",
    ),
    "nfl": (
        "series", "tickers_train", "settled_yn", "scalar", "no_result_row", "max_cluster_date",
    ),
}  # fmt: skip
#: The columns of each domain's one ``inputs`` digest row (``*_inputs.sql``).
INPUTS_COLUMNS: dict[str, tuple[str, ...]] = {
    "weather": (
        "wx_cohort_rows", "wx_cohort_md5", "vd_weather_rows", "vd_weather_max_fetched_at",
        "max_cluster_date",
    ),
    "nfl": ("nfl_results_rows", "nfl_results_md5", "max_cluster_date"),
}  # fmt: skip

#: Graveyard stages before any alpha is spent: a non-PASS row's reason may be shown.
#: Any other stage (validate, forward, unknown) hides it (fail closed, ADR-032 A13).
PRE_ALPHA_STAGES = frozenset(
    {
        "sql_kill", "train_screen", "freeze", "generate", "spec_validate", "kill_query",
        "red_team", "adjudicate",
    }
)  # fmt: skip

_DOMAIN_NOTES: dict[str, list[str]] = {
    "weather": [
        "Quotes: alpha_event_ledger strategy='weather_baseline' record-only cohort "
        "(raw YES touch); 5 series (KXHIGHCHI, DEN, LAX, MIA, NY).",
        "Displayed size is NOT stored in the PG source; no size column is reported.",
        "Excluded: quarantined rows; quotes observed after the decision (look-ahead).",
        "ttc = hours from quote_observed_at to the end of the target day in local "
        "STANDARD time [UNVERIFIED: the climate-day definition is not in "
        "venue_rules_primary].",
        "Settlement: latest venue_determination row per ticker fetched before as_of.",
        "Rates are QUOTE-weighted: one ticker contributes many rows.",
        "These are measurements, not edges: no fill, no clustering, no test.",
    ],
    "nfl": [
        "Quotes: nfl_prop_ladder_snapshots source='live' only (the candlestick "
        "backfill has no size). Cluster = game (games, season 2026 REG, ET kickoff date).",
        "ttc = hours from observed_at (never captured_at) to kickoff; a:<0h is in-game.",
        "lag_* is capture lag observed_at - captured_at in s; the venue's last-update "
        "time is not stored.",
        "Settlement: nfl_prop_market_results filtered on settled_at (fetched_at is "
        "rewritten by every upsert).",
        "Wide books dominate the far tail: read spread beside every [O] column.",
        "Rates are QUOTE-weighted: one ticker contributes many rows.",
        "These are measurements, not edges: no fill, no clustering, no test.",
    ],
}
_WEATHER_TERMS_UNVERIFIED = [
    "[UNVERIFIED: rules_secondary not stored] climate-day definition (LST vs local time)",
    "[UNVERIFIED: rules_secondary not stored] rounding of the reported high",
    "[UNVERIFIED: rules_secondary not stored] revision and late-report policy",
    "[UNVERIFIED] whether The Weather Company republishes the NWS CLI value for the station",
]
#: The crypto series' fee terms as the VENUE declares them (tau's ruling 2026-10-29: the
#: machine-declared parts are verified from the venue's own objects): ``(fee_type,
#: fee_multiplier)`` per series. ``quadratic`` is the General Trading Fees table with NO maker
#: fee (that is ``quadratic_with_maker_fees``); the taker fee is ``fee_multiplier`` x the base
#: coefficient (:data:`CRYPTO_FEE_BASE_COEFFICIENT`) x C x P x (1 - P). A card is refused
#: unless each series' object, read at card build, still says this (:func:`crypto_fee_problems`).
CRYPTO_FEE_TERMS: dict[str, tuple[str, float]] = {
    "KXBTC": ("quadratic", 1.0),
    "KXETH": ("quadratic", 1.0),
}
#: The base taker coefficient ``kalshi_fee_cents`` charges (7/100): the general formula of every
#: readable capture of the venue's fee schedule PDF (:data:`CRYPTO_FEE_SCHEDULES`, from
#: :data:`CRYPTO_FEE_VERIFIED_FROM`; :data:`_CRYPTO_FEE_COEFF_NOTE`).
CRYPTO_FEE_BASE_COEFFICIENT = Fraction(7, 100)
#: Every READABLE capture of https://kalshi.com/docs/kalshi-fee-schedule.pdf (tau, Wayback CDX,
#: the raw ``id_`` form, re-read by 0c 2026-10-29; the last is the operator's download):
#: ``(capture UTC, footer "Last updated and effective" date or None, sha256[:12])``. The record,
#: with the 3 unreadable captures, full sha256s and the verbatim formula and rounding lines, is
#: ``configs/hunt/kalshi_fee_schedule_history.json`` (pinned to this by a test); no PDF is
#: committed. A version live only between two captures would not be seen.
CRYPTO_FEE_SCHEDULES: tuple[tuple[str, str | None, str], ...] = (
    ("2024-11-07T18:47:28Z", None, "aab1af2b14a9"),
    ("2024-11-26T14:16:11Z", None, "8ca04b9836b1"),
    ("2024-12-28T20:20:03Z", None, "8ca04b9836b1"),
    ("2025-01-08T01:44:37Z", None, "8ca04b9836b1"),
    ("2025-02-01T01:16:04Z", None, "a6a8915b233a"),
    ("2025-05-14T23:18:57Z", None, "413a9e7e28ab"),
    ("2025-06-06T09:43:29Z", "June 5, 2025", "938e1d252f7d"),
    ("2025-06-20T20:33:10Z", "June 18, 2025", "362f6abdcd6f"),
    ("2025-07-08T15:01:26Z", "July 8, 2025", "96e69427580a"),
    ("2025-07-16T05:50:03Z", "July 8, 2025", "96e69427580a"),
    ("2025-09-04T11:59:03Z", "Sept 2, 2025", "a6290fa68539"),
    ("2025-09-17T16:47:53Z", "Sept 17, 2025", "419de709d2a4"),
    ("2025-10-08T23:29:30Z", "Oct 1, 2025", "97f534a6a50a"),
    ("2026-02-14T01:40:36Z", "Feb 5, 2026", "b1a37aa73477"),
    ("2026-06-12T07:56:30Z", "Feb 5, 2026", "b1a37aa73477"),
    ("2026-10-29T18:23:00Z", "July 7, 2026", "c326a69f596a"),
)
#: The earliest readable capture: the coefficient is verified from this date.
CRYPTO_FEE_VERIFIED_FROM = date(2024, 11, 7)
#: sha256 of the operator's download (281 KB, 2026-10-29 14:23 EDT; effective July 7, 2026).
CRYPTO_FEE_SCHEDULE_SHA256 = "c326a69f596a11e8f8be2620402d39a8d4823920c21cc97c93a114d862699601"
#: The day the fee terms were verified (the series objects' ``last_updated_ts``): a series fee
#: change scheduled after it is a change the card has not seen (TERMS_FEE_DRIFT).
CRYPTO_FEE_TERMS_SEEN_THROUGH = datetime(2026, 10, 22, tzinfo=UTC)
#: A card's fee read is current only within this of the card's ``as_of`` (TERMS_FEE_STALE).
CRYPTO_FEE_MAX_AGE = timedelta(hours=24)
#: The one-time checks of 2026-10-29 that a card build does not repeat (cited in the note).
#: Generator-visible, so it names no holdout date (CRYPTO_HOLDOUT_STEERING, #2758): the event
#: overrides were read on the open events and 600 settled per series, 26OCT0316..26OCT3017
#: (this comment, not the card, keeps the range).
_CRYPTO_FEE_PROVENANCE = (
    "first verified 2026-10-29: GET https://api.elections.kalshi.com/trade-api/v2/series/<S> "
    "(11:04:56Z, 11:04:58Z), /series/fee_changes (11:05:18Z, 11:05:21Z) and event fee overrides "
    "(fee_type_override / fee_multiplier_override, /events?series_ticker=<S>&status=open|settled, "
    "11:07:02-11:07:10Z: none on 1,206 of 1,206 events, 3 open + 600 settled per series); "
    "definitions https://docs.kalshi.com/api-reference/market/get-series"
)
#: sha256 of ``configs/hunt/kalshi_fee_schedule_history.json`` (pinned to the file by a test).
CRYPTO_FEE_HISTORY_SHA256 = "eff3a5309fd637cbe868948a3aba21518d0478d08017aa07780f3cd4865ff244"
#: The base coefficient, from the primary sources (tau 2026-10-29). Generator-visible, so it
#: cites the schedule history BY REFERENCE (tau, #2758 review): the captures' dates, effective
#: dates and sha256s are in the manifest, never on the card (several are holdout-dated).
_CRYPTO_FEE_COEFF_NOTE = (
    "Base taker coefficient 0.07: VERIFIED from 2024-11-07 by every readable capture of the "
    "venue's fee schedule https://kalshi.com/docs/kalshi-fee-schedule.pdf (the record: "
    f"configs/hunt/kalshi_fee_schedule_history.json, sha256 {CRYPTO_FEE_HISTORY_SHA256}; "
    f"{len(CRYPTO_FEE_SCHEDULES)} readable captures, the newest the operator's download). The "
    'coefficient is 0.07 in all of them: "fees = round up(0.07 x C x P x (1-P))", and in the '
    'newest "fees = round up(M x 0.07 x C x P x (1-P))" with "M = the multiplier for each '
    'contract (default is 1 unless otherwise indicated)"; its maker formula "fees = round up(M '
    'x 0.0175 x C x P x (1-P))" has "M = the multiplier for each contract (default is 0 unless '
    'otherwise indicated)". Rounding: "round up = rounds to the next cent" in every capture '
    'but the newest, which reads "round up = rounds up such that the fee + positionCost is '
    'rounded to a centicent"; kalshi_fee_cents rounds up to a whole cent, exact for the former '
    "and conservative (under 1c per order) for the latter. No capture names the KXBTC or KXETH "
    "hourlies among its exceptions or maker lists (only KXBTCMAX/MIN/MAX125/MAX150/MAXY/MINY, "
    "KXETHMAX/MIN/MAXY/MINY, KXBTCY and KXETHY); a capped maker fee "
    '"fees = round up(0.0025 x C)" in some captures applies to a named econ and sports list '
    "(KXGDP, KXCPI, KXNBA, ...), and the hunt only takes."
)
#: TRAIN days no readable schedule covers (disclosed, not depended on: tau 2026-10-29).
_CRYPTO_FEE_COEFF_GAP_NOTE = (
    "Disclosed: TRAIN's first 13 days, 2024-10-25..2024-11-06, predate the earliest readable "
    "fee schedule capture (2024-11-07; the 2023-12-02, 2024-11-05 and 2024-11-10 captures are "
    "unreadable). Those are daily 17:00 ET events only, before the hourly series began."
)
_CRYPTO_TERMS_UNVERIFIED = [
    "[UNVERIFIED] can_close_early=true on every market: when the venue closes one early",
    "[UNVERIFIED] which UTC close the repeated ET hour carries on a DST fall-back day",
    "[UNVERIFIED] CF Benchmarks' BRTI / ERTI publication and revision policy",
]
#: Unverified items every crypto spec depends on: while any is listed, the card is
#: TERMS_UNVERIFIED (hunt_spec then refuses every crypto spec). None since the fee schedule
#: history was read (2026-10-29).
_CRYPTO_ALWAYS_DEPENDED: tuple[str, ...] = ()
_CRYPTO_TERMS_NOTES = [
    _CRYPTO_FEE_COEFF_NOTE,
    _CRYPTO_FEE_COEFF_GAP_NOTE,
    "Venue terms: the stored venue market objects (raw_json) of the crypto backfill store, "
    "markets/<SERIES>/<EVENT>.parquet; no SQL (venue_determination stores rules_primary only, "
    "without rules_secondary or custom_strike).",
    "Reality contact (ADR-031): R1 derived vs venue result per rung, R2 backfill vs "
    "venue_determination, R3 the masked rules template and the 0.01 value grid; each X of N.",
    "Every reality check refuses a row closing after its max_close_date (train_end here): "
    "the hook the holdout split (crypto plan step 1b) plugs into.",
    "R1-R3 read the full stored ladder and the venue verdicts, never candles, so they do not "
    "depend on which rungs have candles (the stored candles are outcome-selected, plan §0).",
]
_NFL_TERMS_NOTES = [
    "No venue terms text was read for NFL props: nfl_prop_market_terms (migration 075) "
    "holds no rules text of a TRAIN ticker observed before as_of. Any NFL spec must read "
    "the venue's terms before freeze.",
]
#: Notes on an NFL terms card built from rules text.
_NFL_TERMS_READ_NOTES = [
    "Venue terms: nfl_prop_market_terms (migration 075), the venue's rules_primary / "
    "rules_secondary verbatim; per ticker, the LATEST text version observed before as_of; "
    "TRAIN tickers only (live ladder snapshot of a season-2026 REG game, ET kickoff date "
    "<= train_end).",
    "Tickers are grouped into one template per (series, primary, secondary) after replacing "
    "the player, teams, date and N with placeholders; every quote is the RAW text of the "
    "template's first ticker (C order), never the grouping form.",
    "The text is captured from OPEN markets only (first capture 2026-10-21); the text of a "
    "market settled before then was never stored.",
]
#: Gaps the NFL venue text leaves open: listed on every NFL card built from rules text.
_NFL_TERMS_UNVERIFIED = [
    "[UNVERIFIED: the venue text names no settlement source] which box score or stats "
    "provider decides 'recorded'",
    "[UNVERIFIED: the venue text names no stat-correction policy] whether a later stat "
    "correction moves a settlement",
    "[UNVERIFIED: the venue text says only 'originally scheduled for <date>'] postponement, "
    "suspension and cancellation handling",
    "[UNVERIFIED: the venue text covers only 'active but never takes a snap'] a player who "
    "is NOT active (inactive / did not dress)",
]
#: Clauses every NFL series' template must yield for the card to lift the gate.
NFL_REQUIRED_CLAUSES = (
    "threshold", "originally_scheduled", "active_no_snap", "snap_nullified", "settlement_source",
)  # fmt: skip
_NFL_TERM_COLUMNS = (
    "series", "ticker", "event_ticker", "td", "observed_at", "rules_sha256", "floor_strike",
    "n_floor_strikes", "rules_primary", "rules_secondary",
)  # fmt: skip
_NFL_LEAGUE = r"(?:Pro Football|professional football)"
_NFL_REFERS = re.compile(
    r"^The following market refers to (?P<player>.+?) in the (?P<teams>.+?) "
    + _NFL_LEAGUE
    + r" game originally scheduled for (?P<date>[A-Z][a-z]{2} \d{1,2}, \d{4})\."
)
_NFL_N_PLUS = re.compile(r"\b(\d+)\+")
_NFL_PRIMARY_END = ", then the market resolves to Yes."
#: Words that would name a settlement source or a correction policy; any hit in a
#: template keeps the card UNVERIFIED (an unparsed source clause must be read by a human).
_NFL_SOURCE_WORDS = re.compile(
    r"(?i)\b(source|official|statistic\w*|correct\w*|revis\w*|amend\w*|review\w*|"
    r"provider|box ?score|nfl\.com|elias)\b"
)

_CITE = re.compile(r"^[PTA]\d{3,}$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TS = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z$")
_AS_OF = re.compile(r"^(\d{4}-\d{2}-\d{2})T(\d{2}):(\d{2})(?::(\d{2}))?Z$")


# ---- errors ------------------------------------------------------------------------
class PacketRefused(ValueError):
    """The builder refuses to produce a packet. ``code`` names the rule."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


class PacketIntegrityError(ValueError):
    """A packet on disk does not match its own manifest (or is not a packet)."""


# ---- small helpers -----------------------------------------------------------------
def canonical_json(obj: Any) -> str:
    """The one serialization every hashed packet file uses."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def content_sha256(obj: Any) -> str:
    return sha256_text(canonical_json(obj))


def _sha_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _short_id(*parts: str) -> str:
    return sha256_text("|".join(parts))[:10]


def mechanism_key(text: str) -> str:
    """sha256 of a mechanism's normalized text: NFKC, casefold, every run of
    non-alphanumerics collapsed to one space, stripped. Two phrasings that differ only
    in case, spacing or punctuation share a key."""
    norm = unicodedata.normalize("NFKC", text).casefold()
    norm = re.sub(r"[^0-9a-z]+", " ", norm).strip()
    return sha256_text(norm)


def _parse_date(value: Any) -> date | None:
    if not isinstance(value, str) or not _DATE.match(value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def parse_date(value: Any) -> date | None:
    """A ``YYYY-MM-DD`` string as a date; None for anything else."""
    return _parse_date(value)


# ---- window ------------------------------------------------------------------------
def check_window(train_end: str | None, as_of: str | None) -> tuple[str, str]:
    """Validate ``train_end`` (YYYY-MM-DD) and ``as_of`` (UTC, ``...Z``).

    Returns them normalized (``as_of`` as ``YYYY-MM-DDTHH:MM:SSZ``). Refuses a
    missing value (there is no default and no inference from data), a malformed
    one, and ``as_of < train_end + 1 day`` at 00:00Z.
    """
    if not train_end:
        raise PacketRefused("MISSING_TRAIN_END", "--train-end is required; there is no default")
    if not as_of:
        raise PacketRefused("MISSING_AS_OF", "--as-of is required; there is no default")
    te = _parse_date(train_end)
    if te is None:
        raise PacketRefused("BAD_TRAIN_END", f"{train_end!r} is not YYYY-MM-DD")
    m = _AS_OF.match(as_of)
    if m is None:
        raise PacketRefused("BAD_AS_OF", f"{as_of!r} is not YYYY-MM-DDTHH:MM[:SS]Z")
    stamp = f"{m.group(1)} {m.group(2)}:{m.group(3)}:{m.group(4) or '00'}"
    try:
        ao = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
    except ValueError as exc:
        raise PacketRefused("BAD_AS_OF", str(exc)) from exc
    earliest = datetime.combine(te + timedelta(days=1), time(0), tzinfo=UTC)
    if ao < earliest:
        raise PacketRefused(
            "AS_OF_TOO_EARLY",
            f"as_of {as_of} is before train_end + 1 day ({earliest:%Y-%m-%dT%H:%M:%SZ}); "
            "overnight settlements would be missing",
        )
    return te.isoformat(), ao.strftime("%Y-%m-%dT%H:%M:%SZ")


def assert_train_only(
    rows: Iterable[Mapping[str, Any]],
    date_key: str,
    train_end: str,
    *,
    what: str,
    allow_null: bool = False,
) -> None:
    """Refuse when any row's ``date_key`` is after ``train_end``, or missing (unless
    ``allow_null``: an aggregate over zero rows, e.g. a ROLLUP total, has no date)."""
    te = _parse_date(train_end)
    if te is None:
        raise PacketRefused("BAD_TRAIN_END", train_end)
    for i, row in enumerate(rows):
        if allow_null and row.get(date_key) is None:
            continue
        d = _parse_date(row.get(date_key))
        if d is None:
            raise PacketRefused("ROW_UNDATED", f"{what} row {i}: {date_key}={row.get(date_key)!r}")
        if d > te:
            raise PacketRefused(
                "ROW_AFTER_TRAIN_END", f"{what} row {i}: {date_key}={d} > train_end {te}"
            )


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not _TS.match(value):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def quote_age_class(
    predicted_at: str, quote_observed_at: str | None, max_age_s: int = MAX_QUOTE_AGE_S
) -> str:
    """``"ok"`` when ``quote_observed_at <= predicted_at`` and the gap is at most
    ``max_age_s`` seconds; ``"late"`` when observed after the decision (or never);
    ``"stale"`` when older than ``max_age_s``. Timestamps are UTC ``...Z`` ISO text."""
    pa = _parse_ts(predicted_at)
    if pa is None:
        raise PacketRefused("SCHEMA", f"predicted_at {predicted_at!r} is not UTC ISO")
    if quote_observed_at is None:
        return "late"
    qo = _parse_ts(quote_observed_at)
    if qo is None:
        raise PacketRefused("SCHEMA", f"quote_observed_at {quote_observed_at!r} is not UTC ISO")
    if qo > pa:
        return "late"
    return "stale" if pa - qo > timedelta(seconds=max_age_s) else "ok"


#: Every dated row an emitted card carries: (card, list path, key holding the row dict,
#: date key). ``None`` as the row key means the list item itself is the row.
_CARD_DATED_ROWS: tuple[tuple[str, str, str | None, str], ...] = (
    ("data_card", "facts", "values", "max_cluster_date"),
    ("data_card", "coverage", None, "max_cluster_date"),
    ("terms_card", "terms", "values", "td_last"),
    ("anomalies", "anomalies", "values", "*"),
)
_ANOMALY_DATE_KEYS = ("max_target_date", "max_day")


def assert_cards_train_only(cards: Mapping[str, Mapping[str, Any]], train_end: str) -> None:
    """The builder's last gate: scan every dated row of every emitted card, and the
    data card's ``inputs`` digest, for a cluster date after ``train_end``.

    ``inputs`` must carry ``max_cluster_date`` (null only for a digest over zero rows): a
    digest without a date cannot be shown TRAIN-only and is refused (``ROW_UNDATED``).
    An anomaly carries exactly one of ``max_target_date`` / ``max_day``. A NA (null) date
    on a fact or coverage row is a rolled-up row over zero rows and is allowed."""
    te = _parse_date(train_end)
    if te is None:
        raise PacketRefused("BAD_TRAIN_END", train_end)
    inputs = cards["data_card"].get("inputs")
    if not isinstance(inputs, Mapping) or "max_cluster_date" not in inputs:
        raise PacketRefused("ROW_UNDATED", "data_card.inputs has no max_cluster_date")
    assert_train_only([inputs], "max_cluster_date", train_end, what="inputs", allow_null=True)
    for card, path, sub, key in _CARD_DATED_ROWS:
        for i, item in enumerate(cards[card][path]):
            row = item[sub] if sub else item
            keys = [k for k in _ANOMALY_DATE_KEYS if k in row] if key == "*" else [key]
            if len(keys) != 1:
                raise PacketRefused("ROW_UNDATED", f"{card}.{path}[{i}] has no single date key")
            vals = {keys[0]: None if row.get(keys[0]) == NA else row.get(keys[0])}
            nullable = card == "data_card"
            assert_train_only([vals], keys[0], train_end, what=f"{card}.{path}[{i}]",
                              allow_null=nullable)  # fmt: skip
    # A crypto terms card's R1-R3 results: each carries the max_close_date it ran under.
    for i, item in enumerate(cards["terms_card"].get("reality") or ()):
        assert_train_only([item], "max_close_date", train_end,
                          what=f"terms_card.reality[{i}]")  # fmt: skip


def _check_columns(rows: Sequence[Mapping[str, Any]], expected: Iterable[str], what: str) -> None:
    want = set(expected)
    for i, row in enumerate(rows):
        got = set(row)
        if got != want:
            raise PacketRefused(
                "SCHEMA",
                f"{what} row {i}: missing {sorted(want - got)}, unexpected {sorted(got - want)}",
            )


def check_coverage_inputs(
    domain: str, coverage: Sequence[Mapping[str, Any]], inputs: Mapping[str, Any]
) -> None:
    """Refuse (``SCHEMA``) a coverage row or an inputs digest whose column set is not
    exactly :data:`COVERAGE_COLUMNS` / :data:`INPUTS_COLUMNS` for ``domain``."""
    _domain_ok(domain)
    _check_columns(coverage, COVERAGE_COLUMNS[domain], f"{domain} coverage")
    _check_columns([inputs], INPUTS_COLUMNS[domain], f"{domain} inputs")


def _value(v: Any) -> float | int | str:
    if v is None:
        return NA
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int | float | str):
        return v
    raise PacketRefused("SCHEMA", f"unsupported value type {type(v).__name__}")


# ---- facts -------------------------------------------------------------------------
@dataclass(frozen=True)
class Fact:
    """One citable packet row: a P### data fact, a T### term, or an A### anomaly."""

    id: str
    domain: str
    week: str
    text: str
    values: dict[str, float | int | str]
    query: str  # the committed query file that produced it
    pid: str = ""  # cross-build id (stable across weeks for the same cell)

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "pid": self.pid,
            "domain": self.domain,
            "week": self.week,
            "text": self.text,
            "values": self.values,
            "query": self.query,
        }

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> Fact:
        return cls(
            id=str(d["id"]),
            domain=str(d["domain"]),
            week=str(d["week"]),
            text=str(d["text"]),
            values=dict(d["values"]),
            query=str(d["query"]),
            pid=str(d.get("pid", "")),
        )


def _all_first(v: str) -> tuple[int, str]:
    return (0, "") if v == "*ALL" else (1, v)


def _domain_ok(domain: str) -> None:
    if domain not in PACKET_DOMAINS:
        raise PacketRefused("BAD_DOMAIN", f"{domain!r} not in {PACKET_DOMAINS}")


def build_facts(
    domain: str,
    week: str,
    rows: Sequence[Mapping[str, Any]],
    *,
    train_end: str | None = None,
) -> list[Fact]:
    """Number the fact rows P001.. on (series, side, band, ttc) with ``*ALL`` first."""
    _domain_ok(domain)
    metrics = _FACT_METRICS[domain]
    _check_columns(rows, (*_DIMS, *metrics, "max_cluster_date"), f"{domain} facts")
    if train_end is not None:
        assert_train_only(rows, "max_cluster_date", train_end, what=f"{domain} facts")
    ordered = sorted(
        rows,
        key=lambda r: (
            _all_first(str(r["series"])),
            str(r["side"]),
            str(r["band"]),
            _all_first(str(r["ttc"])),
        ),
    )
    out: list[Fact] = []
    for n, row in enumerate(ordered, start=1):
        fid = f"P{n:03d}"
        values: dict[str, float | int | str] = {k: _value(row[k]) for k in _DIMS}
        nc = row["n_clusters"]
        # Shown only on PROOF of >= 10 clusters: a NULL, float, bool or text count suppresses.
        shown = isinstance(nc, int) and not isinstance(nc, bool) and nc >= O_MIN_CLUSTERS
        for k in metrics:
            values[k] = SUPPRESSED if (not shown and k in O_COLUMNS) else _value(row[k])
        values["max_cluster_date"] = _value(row["max_cluster_date"])
        dims = " ".join(f"{k}={values[k]}" for k in _DIMS)
        body = ", ".join(f"{k}{'[O]' if k in O_COLUMNS else ''}={values[k]}" for k in metrics)
        out.append(
            Fact(
                id=fid,
                domain=domain,
                week=week,
                text=f"{fid} {domain} {dims}: {body}",
                values=values,
                query=_FACT_QUERY[domain],
                pid=_short_id(domain, *(str(row[k]) for k in _DIMS)),
            )
        )
    return out


def _nfl_ttc_covered(ttc: str, export_window_h: int) -> bool:
    """True when the ttc bucket lies WHOLLY inside the pre-kickoff hours some test can read.

    The sandbox's ``nfl_snapshots`` holds quotes observed in ``[kickoff - export_window_h,
    kickoff)`` (``nfl_export_snapshots.sql``); the harness view (``hunt_nfl_props``) decides
    in ``(kickoff - ANCHOR_MAX_AGE_HOURS, kickoff - ANCHOR_HOURS]`` and fills before
    kickoff. Both end before kickoff, so their union is ``(0, max(export_window_h,
    ANCHOR_MAX_AGE_HOURS)]`` hours to kickoff, and a ``(lo, hi]`` bucket is inside it iff
    ``lo >= 0 and hi <= max(...)``. A bucket the window cuts through is not covered: part
    of its quotes are invisible to both. ``*ALL`` (a rolled-up dim) is kept: nfl_facts.sql
    rolls it up over exactly the kept buckets' quotes (:func:`nfl_rollup_hours`)."""
    if ttc == "*ALL":
        return True
    if ttc not in NFL_TTC_BUCKETS_H:
        raise PacketRefused("SCHEMA", f"nfl fact ttc {ttc!r} not in {sorted(NFL_TTC_BUCKETS_H)}")
    lo, hi = NFL_TTC_BUCKETS_H[ttc]
    return lo >= 0 and hi <= max(export_window_h, ANCHOR_MAX_AGE_HOURS)


def _nfl_dropped_buckets(export_window_h: int) -> list[str]:
    return sorted(b for b in NFL_TTC_BUCKETS_H if not _nfl_ttc_covered(b, export_window_h))


def nfl_rollup_hours(export_window_h: int) -> int:
    """The ttc hours nfl_facts.sql rolls ``*ALL`` up over: ``(0, rollup_h]``, the union of
    the kept buckets (contiguous from 0, since a bucket is kept iff its ``hi`` fits). A
    window that cuts through a bucket stops the roll-up at that bucket's ``lo``, so ``*ALL``
    never counts a quote whose own bucket was dropped. Refused if it would pass the export
    window: a kept quote outside ``in_window`` would then be missing from the roll-up."""
    _check_export_window("nfl", export_window_h)
    dropped = set(_nfl_dropped_buckets(export_window_h))
    rollup_h = max(hi for b, (_, hi) in NFL_TTC_BUCKETS_H.items() if b not in dropped)
    if rollup_h > export_window_h:
        raise PacketRefused("BAD_WINDOW", f"rollup {rollup_h} h > export {export_window_h} h")
    return int(rollup_h)


def _check_export_window(domain: str, export_window_h: int | None) -> None:
    lo, hi = EXPORT_WINDOW_H_RANGE
    if domain == "nfl":
        ok = isinstance(export_window_h, int) and not isinstance(export_window_h, bool)
        if not ok or not lo <= export_window_h <= hi:  # type: ignore[operator]
            raise PacketRefused("BAD_WINDOW", f"nfl export_window_h={export_window_h!r}")
    elif export_window_h is not None:
        raise PacketRefused("BAD_WINDOW", f"{domain} has no export window")


def nfl_split_facts(
    rows: Sequence[Mapping[str, Any]], *, export_window_h: int, train_end: str | None = None
) -> tuple[list[Mapping[str, Any]], dict[str, str]]:
    """Split ``nfl_facts.sql`` rows into the rows a test can see and the per-bucket
    ``fact_exclusions`` (``"X of N"``, N = ``len(rows)``; every dropped bucket is listed,
    an empty one as ``"0 of N"``). Call it BEFORE :func:`build_facts`, so the kept facts
    are numbered P001.. densely. With ``train_end``, EVERY row (a dropped one too) must be
    dated on or before it: a dropped row past train_end is still a leak in the query."""
    _check_export_window("nfl", export_window_h)
    _check_columns(rows, (*_DIMS, *_FACT_METRICS["nfl"], "max_cluster_date"), "nfl facts")
    if train_end is not None:
        assert_train_only(rows, "max_cluster_date", train_end, what="nfl facts")
    dropped = dict.fromkeys(_nfl_dropped_buckets(export_window_h), 0)
    kept: list[Mapping[str, Any]] = []
    for row in rows:
        ttc = str(row["ttc"])
        if _nfl_ttc_covered(ttc, export_window_h):
            kept.append(row)
        else:
            dropped[ttc] += 1
    return kept, {b: f"{x} of {len(rows)}" for b, x in dropped.items()}


def _nfl_exclusion_note(export_window_h: int) -> str:
    return (
        f"Dropped: facts in ttc buckets {', '.join(_nfl_dropped_buckets(export_window_h))}. "
        f"The sandbox's nfl_snapshots holds only the last export_window_h={export_window_h} h "
        f"before kickoff, and the harness decides at T-{ANCHOR_HOURS:g}h and fills before "
        "kickoff, so no kill query or harness run can see those quotes. fact_exclusions "
        "counts each dropped bucket as X of N fact rows. ttc=*ALL rows roll up exactly the "
        f"kept buckets' quotes (0 < ttc <= {nfl_rollup_hours(export_window_h)} h, inside the "
        f"sandbox's [kickoff - {export_window_h} h, kickoff)), never a quote whose bucket was "
        "dropped. Measured on the "
        "audit packet (train_end 2026-10-25, as_of 2026-10-26T00:00Z, 24 h window): this "
        "cut the *ALL facts from 123 to 116 rows (7 series cells have no in-window quote) and the "
        "series=*ALL roll-up from 5304288 quotes to 1221283, exactly buckets b+c+d."
    )


def data_card(
    domain: str,
    week: str,
    train_end: str,
    as_of: str,
    facts: Sequence[Fact],
    *,
    coverage: Sequence[Mapping[str, Any]],
    inputs: Mapping[str, Any],
    export_window_h: int | None = None,
    fact_exclusions: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """``export_window_h`` is required (an int in :data:`EXPORT_WINDOW_H_RANGE`) for nfl
    and must be None for weather. ``fact_exclusions`` is :func:`nfl_split_facts`'s count
    (nfl only); an NFL fact whose ttc bucket is not covered is refused (UNCOVERED_FACT)."""
    _domain_ok(domain)
    _check_export_window(domain, export_window_h)
    if domain != "nfl" and fact_exclusions is not None:
        raise PacketRefused("BAD_EXCLUSIONS", f"{domain} has no fact exclusions")
    notes = list(_DOMAIN_NOTES[domain])
    if domain == "nfl":
        assert export_window_h is not None  # _check_export_window
        uncovered = [
            f.id for f in facts if not _nfl_ttc_covered(str(f.values["ttc"]), export_window_h)
        ]
        if uncovered:
            raise PacketRefused(
                "UNCOVERED_FACT", f"nfl facts outside the covered hours: {uncovered}"
            )
        want = _nfl_dropped_buckets(export_window_h)
        if fact_exclusions is not None and sorted(fact_exclusions) != want:
            raise PacketRefused("BAD_EXCLUSIONS", f"{sorted(fact_exclusions)} != {want}")
        notes.append(_nfl_exclusion_note(export_window_h))
    card: dict[str, Any] = {
        "schema": DATA_CARD_SCHEMA,
        "domain": domain,
        "week": week,
        "train_end": train_end,
        "as_of": as_of,
        "holdout_rule": f"every holdout window for this domain must start after {train_end}",
        "notes": notes,
        "o_columns": list(O_COLUMNS),
        "suppression": f"[O] columns read {SUPPRESSED} unless the cell's n_clusters is an "
        f"integer >= {O_MIN_CLUSTERS}; a spec citing an [O] fact records it in "
        "inspired_by_data_seen. CAVEAT: suppression is per cell, so a suppressed cell's [O] "
        "values can be recovered by differencing a rolled-up (*ALL) row against its shown "
        "sibling cells; treat every [O] value in a card you read as seen data.",
        "export_window_h": export_window_h,
        # Sorted here (series, *ALL first): the server's order is never trusted.
        "coverage": [
            dict(r) for r in sorted(coverage, key=lambda r: _all_first(str(r.get("series"))))
        ],
        "inputs": dict(inputs),
        "facts": [f.to_json() for f in facts],
    }
    if domain == "weather":
        card["max_quote_age_s"] = MAX_QUOTE_AGE_S
        card["quote_exclusions"] = _quote_exclusions(coverage)
    else:
        assert export_window_h is not None
        card["fact_exclusions"] = (
            dict(fact_exclusions)
            if fact_exclusions is not None
            else dict.fromkeys(_nfl_dropped_buckets(export_window_h), NA)
        )
    return card


def _quote_exclusions(coverage: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """``{late, stale}`` as ``"X of N"`` from the ``*ALL`` coverage row (N =
    ``train_quote_n``); ``"NA"`` when the row or a count is missing (never a silent 0)."""
    total = [r for r in coverage if r.get("series") == "*ALL"]
    out = {"late": NA, "stale": NA}
    if len(total) != 1:
        return out
    n = total[0].get("train_quote_n")
    for k in out:
        x = total[0].get(f"train_quote_{k}")
        if isinstance(n, int) and isinstance(x, int):
            out[k] = f"{x} of {n}"
    return out


# ---- terms -------------------------------------------------------------------------
def build_terms(
    domain: str,
    week: str,
    rows: Sequence[Mapping[str, Any]],
    *,
    train_end: str,
    as_of: str | None = None,
) -> list[Fact]:
    """Number venue-rules templates T001.. by (series, first target date, template hash).

    NFL rows (``nfl_terms.sql``) go to :func:`build_nfl_terms`, which needs ``as_of``."""
    _domain_ok(domain)
    if domain == "nfl":
        if as_of is None:
            raise PacketRefused("MISSING_AS_OF", "nfl terms are read as of as_of")
        return build_nfl_terms(week, rows, train_end=train_end, as_of=as_of)
    _check_columns(rows, _TERM_COLUMNS, f"{domain} terms")
    assert_train_only(rows, "td_last", train_end, what=f"{domain} terms")
    ordered = sorted(
        rows,
        key=lambda r: (str(r["series"]), str(r["td_first"]), sha256_text(str(r["template"]))),
    )
    out: list[Fact] = []
    for n, row in enumerate(ordered, start=1):
        tid = f"T{n:03d}"
        values = {k: _value(row[k]) for k in _TERM_COLUMNS}
        text = (
            f"{tid} {values['series']} geom={values['geom']} source={values['src']} "
            f"station={values['station_code']} target_dates={values['td_first']}.."
            f"{values['td_last']} n_tickers={values['n']} example={values['ex_ticker']}: "
            f'"{values["example_text"]}"'
        )
        out.append(
            Fact(
                id=tid,
                domain=domain,
                week=week,
                text=text,
                values=values,
                query="wx_terms.sql",
                pid=_short_id(str(row["series"]), str(row["template"])),
            )
        )
    return out


def terms_card(
    domain: str,
    week: str,
    train_end: str,
    as_of: str,
    terms: Sequence[Fact],
    *,
    reality: Sequence[hct.CheckResult] | None = None,
    fee: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """A card with no venue-rules rows is :data:`TERMS_UNVERIFIED` (fail closed). An NFL
    card is also UNVERIFIED when any template lacks a :data:`NFL_REQUIRED_CLAUSES` clause,
    its threshold check fails on any ticker, or its text mentions a settlement source or
    correction word (:func:`nfl_terms_problems`). A crypto card is also UNVERIFIED on any
    :func:`crypto_terms_problems` (``reality`` is crypto's R1-R3 and only crypto's;
    ``fee`` the venue fee read's whole file, ``scripts/hunt/crypto_series_fees.py``, crypto's
    only)."""
    if domain not in TERMS_DOMAINS:
        raise PacketRefused("BAD_DOMAIN", f"{domain!r} not in {TERMS_DOMAINS}")
    if domain == "crypto":
        return _crypto_terms_card(week, train_end, as_of, terms, reality, fee)
    if reality is not None:
        raise PacketRefused("BAD_REALITY", f"{domain} has no reality-contact input")
    if fee is not None:
        raise PacketRefused("BAD_FEE_SERIES", f"{domain} has no venue fee input")
    status = "rules_primary" if terms else TERMS_UNVERIFIED
    unverified = list(_WEATHER_TERMS_UNVERIFIED) if domain == "weather" else []
    notes: list[str] = []
    if domain == "nfl":
        notes = list(_NFL_TERMS_READ_NOTES if terms else _NFL_TERMS_NOTES)
        if terms:
            problems = nfl_terms_problems(terms)
            if problems:
                status = TERMS_UNVERIFIED
            unverified = [*problems, *_NFL_TERMS_UNVERIFIED]
    return {
        "schema": TERMS_CARD_SCHEMA,
        "domain": domain,
        "week": week,
        "train_end": train_end,
        "as_of": as_of,
        "status": status,
        "unverified_items": unverified,
        "notes": notes,
        "terms": [t.to_json() for t in terms],
    }


# ---- crypto terms --------------------------------------------------------------------
def build_crypto_terms(
    week: str, rows: Sequence[Mapping[str, Any]], *, train_end: str,
    split: CryptoSplit | None = None,
) -> list[Fact]:  # fmt: skip
    """Crypto T### terms from stored venue market rows (``raw_json`` + the store's columns):
    :func:`hunt_crypto_terms.term_items`, numbered in its order. A row closing after
    ``train_end`` is refused (``ROW_AFTER_TRAIN_END``), and so is any row the split's
    firewall refuses (``hunt_crypto_terms.guard_rows``). Every term carries ``rows_sha256``
    (:func:`hunt_crypto_terms.rows_sha256` of ``rows``): the row set R1-R3 must have
    checked (:func:`assert_reality_rowset`)."""
    try:
        items = hct.term_items(rows, max_close_date=train_end, split=split)
    except hct.RealityRefused as exc:
        raise PacketRefused("ROW_AFTER_TRAIN_END" if exc.code == "ROW_AFTER_MAX_CLOSE_DATE"
                            else exc.code, exc.detail) from exc  # fmt: skip
    out: list[Fact] = []
    rowset = hct.rows_sha256(rows)
    for n, item in enumerate(items, start=1):
        tid = f"T{n:03d}"
        values = {k: _value(v) for k, v in {**item["values"], "key": item["key"],
                                            "rows_sha256": rowset}.items()}  # fmt: skip
        out.append(
            Fact(
                id=tid,
                domain="crypto",
                week=week,
                text=f"{tid} {item['text']}",
                values=values,
                query="crypto_backfill:markets/<SERIES>/<EVENT>.parquet raw_json",
                pid=_short_id("crypto", str(item["series"]), str(item["key"])),
            )
        )
    assert_train_only([t.values for t in out], "td_last", train_end, what="crypto terms")
    return out


def _venue_ts(raw: Any) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        t = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo is not None and t.utcoffset() is not None else None


def crypto_fee_problems(fee: Mapping[str, Any] | None, as_of: str) -> list[str]:
    """Why the venue's fee read (``scripts/hunt/crypto_series_fees.py``'s file: its
    ``retrieved_at``, each series object's fee fields, each series' fee-change history) does
    not carry the card's fee terms (:data:`CRYPTO_FEE_TERMS`; empty: it does).
    ``TERMS_FEE_UNREAD``: no read, a series' object or history missing (fail closed).
    ``TERMS_FEE_STALE``: ``retrieved_at`` unreadable or more than :data:`CRYPTO_FEE_MAX_AGE`
    from ``as_of``. ``TERMS_FEE_DRIFT``: a ``fee_type`` / ``fee_multiplier`` that differs, or
    a fee change scheduled on or after :data:`CRYPTO_FEE_TERMS_SEEN_THROUGH` (or unreadable):
    a venue change after the card's verification refuses."""
    if fee is None:
        return ["[TERMS_FEE_UNREAD] no venue fee read at card build"]
    out: list[str] = []
    taken, card_at = _parse_ts(fee.get("retrieved_at")), _parse_ts(check_as_of(as_of))
    assert card_at is not None
    if taken is None or abs(card_at - taken) > CRYPTO_FEE_MAX_AGE:
        out.append(f"[TERMS_FEE_STALE] the fee read's retrieved_at {fee.get('retrieved_at')!r}"
                   f" is not within {CRYPTO_FEE_MAX_AGE} of the card's as_of {as_of}")  # fmt: skip
    series, changes = fee.get("series"), fee.get("fee_changes")
    series = series if isinstance(series, Mapping) else {}
    changes = changes if isinstance(changes, Mapping) else {}
    for name, (fee_type, mult) in sorted(CRYPTO_FEE_TERMS.items()):
        hist = changes.get(name)
        if not isinstance(hist, list):
            out.append(f"[TERMS_FEE_UNREAD] {name}: no venue fee-change history")
        else:
            for c in hist:
                at = _venue_ts(c.get("scheduled_ts")) if isinstance(c, Mapping) else None
                if at is None or at >= CRYPTO_FEE_TERMS_SEEN_THROUGH:
                    out.append(f"[TERMS_FEE_DRIFT] {name}: a venue fee change the card has not"
                               f" seen: {c!r}")  # fmt: skip
        obj = series.get(name)
        if not isinstance(obj, Mapping):
            out.append(f"[TERMS_FEE_UNREAD] {name}: no venue series object")
            continue
        got_type, got_mult = obj.get("fee_type"), obj.get("fee_multiplier")
        same_mult = (isinstance(got_mult, int | float) and not isinstance(got_mult, bool)
                     and float(got_mult) == mult)  # fmt: skip
        if got_type != fee_type or not same_mult:
            out.append(
                f"[TERMS_FEE_DRIFT] {name}: the venue says fee_type {got_type!r}, "
                f"fee_multiplier {got_mult!r}; the card says {fee_type!r}, {mult:g}"
            )
    return out


def crypto_terms_problems(
    terms: Sequence[Fact], reality: Sequence[hct.CheckResult] | None,
    fee: Mapping[str, Any] | None, as_of: str,
) -> list[str]:  # fmt: skip
    """Why a crypto terms card cannot lift the gate (empty: it can): no terms; any of
    R1-R3 missing or failing; the venue's series objects not read or not the card's fee
    terms (:func:`crypto_fee_problems`); any :data:`_CRYPTO_ALWAYS_DEPENDED` item still
    unverified."""
    problems: list[str] = []
    if not terms:
        problems.append("[UNVERIFIED] no crypto venue terms were read")
    got = {r.check: r for r in reality or ()}
    for check in ("R1", "R2", "R3"):
        r = got.get(check)
        if r is None:
            problems.append(f"[UNVERIFIED] reality contact {check} was not run")
        elif not r.passed:
            head = "; ".join(r.failures[:3])
            problems.append(f"[UNVERIFIED] reality contact {check} failed: {r.x_of_n} "
                            f"{r.unit} ({len(r.failures)} failures: {head})")  # fmt: skip
    problems += crypto_fee_problems(fee, as_of)
    problems += [f"[UNVERIFIED] always depended on: {i}" for i in _CRYPTO_ALWAYS_DEPENDED
                 if i in _CRYPTO_TERMS_UNVERIFIED]  # fmt: skip
    return problems


def assert_reality_train_only(reality: Sequence[hct.CheckResult], train_end: str) -> None:
    """Refuse a reality result a card dated ``train_end`` cannot carry: one with no
    ``YYYY-MM-DD`` ``max_close_date`` (``REALITY_UNDATED``), one whose ``max_close_date`` is
    after ``train_end`` (``REALITY_AFTER_TRAIN_END``: its rows, and its failure strings, may
    hold later venue verdicts), or one over zero items (``REALITY_EMPTY``). Raised, never
    marked: the failure strings must not reach the card."""
    te = _parse_date(train_end)
    if te is None:
        raise PacketRefused("BAD_TRAIN_END", repr(train_end))
    for i, r in enumerate(reality):
        cap = _parse_date(r.max_close_date)
        if cap is None:
            raise PacketRefused(
                "REALITY_UNDATED", f"reality[{i}] {r.check}: max_close_date={r.max_close_date!r}"
            )
        if cap > te:
            raise PacketRefused(
                "REALITY_AFTER_TRAIN_END",
                f"reality[{i}] {r.check}: max_close_date {cap} > train_end {te}",
            )
        if r.n < 1:
            raise PacketRefused("REALITY_EMPTY", f"reality[{i}] {r.check}: N={r.n} {r.unit}")


def crypto_as_of_floor(train_end: str) -> datetime:
    """The earliest ``as_of`` a crypto card dated ``train_end`` may carry (tau's ruling on
    #2736 minor a): the END of ``train_end``'s ET civil day (``train_end + 1`` 00:00
    America/New_York, ``civil.day_bounds`` under ``Basis.KALSHI_ET``), as a UTC instant. An
    event closing 23:00 ET on ``train_end`` (03:00Z the next day) is settled before it."""
    te = _parse_date(train_end)
    if te is None:
        raise PacketRefused("BAD_TRAIN_END", repr(train_end))
    return day_bounds(te, Basis.KALSHI_ET)[1]


def check_crypto_as_of(train_end: str, as_of: str | datetime) -> datetime:
    """``as_of`` (``YYYY-MM-DDTHH:MM[:SS]Z``, or an aware instant) as a UTC instant, refused
    (``AS_OF_BEFORE_ET_DAY_END``) when it is before :func:`crypto_as_of_floor`: exactly the
    floor is accepted."""
    if isinstance(as_of, datetime):
        if as_of.tzinfo is None or as_of.utcoffset() is None:
            raise PacketRefused("BAD_AS_OF", f"{as_of!r} has no zone")
        at = as_of.astimezone(UTC)
    else:
        parsed = _parse_ts(check_as_of(as_of))
        if parsed is None:
            raise PacketRefused("BAD_AS_OF", repr(as_of))
        at = parsed
    floor = crypto_as_of_floor(train_end)
    if at < floor:
        raise PacketRefused(
            "AS_OF_BEFORE_ET_DAY_END",
            f"as_of {at.isoformat()} is before the end of train_end {train_end}'s ET day"
            f" ({floor.isoformat()}): a crypto event closing that ET evening settles later",
        )
    return at


def assert_reality_rowset(terms: Sequence[Fact], reality: Sequence[hct.CheckResult]) -> None:
    """Refuse (``REALITY_ROWSET_MISMATCH``) R1-R3 that did not check the row set the terms
    were built from: every term's ``rows_sha256`` must be one value, and R1's, R2's (its
    backfill side) and R3's ``rows_sha256`` must each equal it (with no terms, equal each
    other). A result recording none refuses. Nothing to compare without reality."""
    if not reality:
        return
    shas = {r.rows_sha256 for r in reality}
    if terms:
        shas |= {t.values.get("rows_sha256") for t in terms}  # type: ignore[misc]
    if len(shas) != 1 or None in shas:
        got = {r.check: r.rows_sha256 for r in reality}
        raise PacketRefused(
            "REALITY_ROWSET_MISMATCH",
            f"R1-R3 rows_sha256 {got} are not the terms' row set"
            f" {sorted(str(t.values.get('rows_sha256')) for t in terms)[:1]}",
        )


def _crypto_terms_card(
    week: str,
    train_end: str,
    as_of: str,
    terms: Sequence[Fact],
    reality: Sequence[hct.CheckResult] | None,
    fee: Mapping[str, Any] | None,
) -> dict[str, Any]:
    check_crypto_as_of(train_end, as_of)
    assert_reality_train_only(reality or (), train_end)
    assert_reality_rowset(terms, reality or ())
    problems = crypto_terms_problems(terms, reality, fee, as_of)
    fee_ok = not crypto_fee_problems(fee, as_of)
    notes = list(_CRYPTO_TERMS_NOTES)
    if fee_ok and fee is not None:
        # only from what this build read, and only when it carries the card's fee terms
        read = "; ".join(
            f"{n} {fee['series'][n]['fee_type']} x {fee['series'][n]['fee_multiplier']}"
            f" ({len(fee['fee_changes'][n])} fee changes, none on or after "
            f"{CRYPTO_FEE_TERMS_SEEN_THROUGH:%Y-%m-%dT%H:%M:%SZ})" for n in sorted(CRYPTO_FEE_TERMS)
        )  # fmt: skip
        notes.insert(0, f"Fee type and multiplier: VERIFIED (venue objects read"
                        f" {fee['retrieved_at']}: {read}; no maker fee on a quadratic series;"
                        f" {_CRYPTO_FEE_PROVENANCE})")  # fmt: skip
    return {
        "schema": TERMS_CARD_SCHEMA,
        "domain": "crypto",
        "week": week,
        "train_end": train_end,
        "as_of": as_of,
        "status": TERMS_UNVERIFIED if problems else "rules_primary",
        "unverified_items": [*problems, *_CRYPTO_TERMS_UNVERIFIED],
        "notes": notes,
        # what this build read of the venue's fee terms, as read (None: nothing read)
        "fee_read": None
        if fee is None
        else {
            "retrieved_at": fee.get("retrieved_at"),
            "series": fee.get("series"),
            "fee_changes": fee.get("fee_changes"),
        },
        "reality": [r.to_json() for r in reality or ()],
        # the row set the terms were built from (R1-R3 checked exactly it)
        "terms_rows_sha256": next((t.values.get("rows_sha256") for t in terms), None),
        "terms": [t.to_json() for t in terms],
    }


# ---- NFL terms -----------------------------------------------------------------------
def _nfl_latest(rows: Sequence[Mapping[str, Any]], as_of: str) -> list[Mapping[str, Any]]:
    """Per ticker, the latest text version (by observed_at, then rules_sha256) observed
    strictly before ``as_of``; a version observed at or after it is invisible."""
    cutoff = _parse_ts(check_as_of(as_of))
    assert cutoff is not None
    latest: dict[str, tuple[datetime, str, Mapping[str, Any]]] = {}
    for i, row in enumerate(rows):
        obs = _parse_ts(row["observed_at"])
        if obs is None:
            raise PacketRefused("SCHEMA", f"nfl terms row {i}: observed_at {row['observed_at']!r}")
        if obs >= cutoff:
            continue
        key = (obs, str(row["rules_sha256"]))
        have = latest.get(str(row["ticker"]))
        if have is None or key > have[:2]:
            latest[str(row["ticker"])] = (*key, row)
    return [latest[t][2] for t in sorted(latest)]


def check_as_of(as_of: str) -> str:
    """``as_of`` (``YYYY-MM-DDTHH:MM[:SS]Z``) as ``YYYY-MM-DDTHH:MM:SSZ``; refuses others."""
    m = _AS_OF.match(as_of)
    if m is None:
        raise PacketRefused("BAD_AS_OF", f"{as_of!r} is not YYYY-MM-DDTHH:MM[:SS]Z")
    return f"{m.group(1)}T{m.group(2)}:{m.group(3)}:{m.group(4) or '00'}Z"


def _nfl_template(row: Mapping[str, Any]) -> tuple[str, str]:
    """The GROUPING form of a ticker's (primary, secondary): player, teams, date and N
    replaced by placeholders. Never quoted. Text that does not parse groups as itself."""
    rp, rs = str(row["rules_primary"] or ""), str(row["rules_secondary"] or "")
    m = _NFL_REFERS.match(rs)
    if m is None:
        return rp, rs
    out = []
    for text in (rp, rs):
        for k, ph in (("player", "<PLAYER>"), ("teams", "<TEAMS>"), ("date", "<DATE>")):
            text = text.replace(m.group(k), ph)
        out.append(_NFL_N_PLUS.sub("#+", text))
    return out[0], out[1]


def _nfl_threshold_ok(row: Mapping[str, Any]) -> tuple[bool, bool]:
    """(floor_strike == N - 0.5, N == ticker suffix) for the text's single "N+"."""
    ns = _NFL_N_PLUS.findall(str(row["rules_primary"] or ""))
    if len(ns) != 1:
        return False, False
    n = int(ns[0])
    fs, nfs = row["floor_strike"], row["n_floor_strikes"]
    floor_ok = nfs == 1 and isinstance(fs, int | float) and not isinstance(fs, bool)
    floor_ok = floor_ok and float(fs) == n - 0.5
    suffix = str(row["ticker"]).rsplit("-", 1)[-1]
    return floor_ok, suffix.isdigit() and int(suffix) == n


def _nfl_clauses(rp: str, rs: str) -> list[tuple[str, str]]:
    """(clause, verbatim quote) pairs of one ticker's text, in card order."""
    out: list[tuple[str, str]] = []
    if rp.startswith("If ") and rp.endswith(_NFL_PRIMARY_END) and len(_NFL_N_PLUS.findall(rp)) == 1:
        out.append(("threshold", rp))
    m = _NFL_REFERS.match(rs)
    if m is None:
        return out + [("other", p.strip()) for p in rs.split("\n\n") if p.strip()]
    player = re.escape(m.group("player"))
    spans = [("originally_scheduled", m.span())]
    for clause, pat in (
        ("active_no_snap", rf"If {player} is active but never takes a snap, the market "
                           r"settles to the fair market price before game start\."),
        ("snap_nullified", rf"Once {player} takes at least one snap, even if nullified by "
                           r"penalty, the market settles based on [^.]+\."),
    ):  # fmt: skip
        hit = re.search(pat, rs)
        if hit is not None:
            spans.append((clause, hit.span()))
    spans.sort(key=lambda x: x[1])
    pos = 0
    others: list[str] = []
    for clause, (a, b) in spans:
        if a < pos:
            continue
        others += [p.strip() for p in rs[pos:a].split("\n\n") if p.strip()]
        out.append((clause, rs[a:b]))
        pos = b
    others += [p.strip() for p in rs[pos:].split("\n\n") if p.strip()]
    return out + [("other", o) for o in others]


def build_nfl_terms(
    week: str, rows: Sequence[Mapping[str, Any]], *, train_end: str, as_of: str
) -> list[Fact]:
    """NFL props T### terms from ``nfl_terms.sql`` rows: one template per (series,
    primary, secondary) grouping form; per template, one term per clause of its first
    ticker's (C order) RAW text, plus a ``settlement_source`` term stating what the text
    does not name. Templates are numbered by (series, first game date, template hash)."""
    _check_columns(rows, _NFL_TERM_COLUMNS, "nfl terms")
    latest = _nfl_latest(rows, as_of)
    assert_train_only(latest, "td", train_end, what="nfl terms")
    groups: dict[tuple[str, str, str], list[Mapping[str, Any]]] = {}
    for row in latest:
        groups.setdefault((str(row["series"]), *_nfl_template(row)), []).append(row)
    order = sorted(
        groups,
        key=lambda k: (k[0], min(str(r["td"]) for r in groups[k]), sha256_text(k[1] + "|" + k[2])),
    )
    out: list[Fact] = []
    for key in order:
        members = sorted(groups[key], key=lambda r: str(r["ticker"]))
        ex = members[0]
        series = key[0]
        n = len(members)
        checks = [_nfl_threshold_ok(r) for r in members]
        n_source = sum(
            1 for r in members
            if _NFL_SOURCE_WORDS.search(f"{r['rules_primary'] or ''} {r['rules_secondary'] or ''}")
        )  # fmt: skip
        base: dict[str, float | int | str] = {
            "series": series,
            "n": n,
            "td_first": str(min(str(r["td"]) for r in members)),
            "td_last": str(max(str(r["td"]) for r in members)),
            "ex_ticker": str(ex["ticker"]),
            "ex_observed_at": str(ex["observed_at"]),
            "ex_rules_sha256": str(ex["rules_sha256"]),
            "template_id": _short_id(*key),
        }
        head = (
            f"ex={base['ex_ticker']} observed_at={base['ex_observed_at']} n_tickers={n} "
            f"games={base['td_first']}..{base['td_last']}"
        )
        clauses = _nfl_clauses(str(ex["rules_primary"] or ""), str(ex["rules_secondary"] or ""))
        seen: dict[str, int] = {}
        for clause, quote in [*clauses, ("settlement_source", "")]:
            tid = f"T{len(out) + 1:03d}"
            seen[clause] = seen.get(clause, 0) + 1
            values = {**base, "clause": clause}
            if clause == "settlement_source":
                values["n_source_mentions"] = n_source
                values["source_pattern"] = _NFL_SOURCE_WORDS.pattern
                verdict = (
                    "[UNVERIFIED: the venue text names no settlement source and no "
                    f"stat-correction policy]; {n_source} of {n} texts match the source pattern"
                    if n_source == 0
                    else f"[UNVERIFIED: {n_source} of {n} texts mention a source or correction "
                    "word; read them before freeze]"
                )
                text = f"{tid} {series} {clause} {head}: {verdict}"
            else:
                values["quote"] = quote
                extra = ""
                if clause == "threshold":
                    n_floor = sum(1 for f, _ in checks if f)
                    n_suffix = sum(1 for _, s in checks if s)
                    values.update(
                        n_floor_ok=n_floor, n_suffix_ok=n_suffix,
                        ex_floor_strike=_value(ex["floor_strike"]),
                        ex_n=int(_NFL_N_PLUS.findall(quote)[0]),
                    )  # fmt: skip
                    extra = (
                        f' rule: "N+" is stat >= N; floor_strike = N - 0.5 on {n_floor} of {n}; '
                        f"text N = ticker suffix on {n_suffix} of {n}"
                    )
                text = f'{tid} {series} {clause} {head}{extra}: "{quote}"'
            out.append(
                Fact(
                    id=tid,
                    domain="nfl",
                    week=week,
                    text=text,
                    values=values,
                    query="nfl_terms.sql",
                    pid=_short_id(*key, clause, str(seen[clause])),
                )
            )
    return out


def nfl_terms_problems(terms: Sequence[Fact]) -> list[str]:
    """Why an NFL terms card cannot lift the gate (empty: it can). Per template: every
    :data:`NFL_REQUIRED_CLAUSES` clause is present, the threshold check holds on every
    ticker, and no text mentions a settlement source or correction word."""
    by_template: dict[str, list[Fact]] = {}
    for t in terms:
        by_template.setdefault(str(t.values.get("template_id")), []).append(t)
    problems: list[str] = []
    for group in by_template.values():
        series = group[0].values.get("series")
        got = {str(t.values.get("clause")) for t in group}
        for c in NFL_REQUIRED_CLAUSES:
            if c not in got:
                problems.append(f"[UNVERIFIED] {series}: no {c} clause in the venue text")
        for t in group:
            v, n = t.values, t.values.get("n")
            if v.get("clause") == "threshold":
                for k, what in (("n_floor_ok", "floor_strike = N - 0.5"),
                                ("n_suffix_ok", "text N = ticker suffix")):  # fmt: skip
                    if v.get(k) != n:
                        problems.append(f"[UNVERIFIED] {series}: {what} on {v.get(k)} of {n}")
            if v.get("clause") == "settlement_source" and v.get("n_source_mentions") != 0:
                problems.append(
                    f"[UNVERIFIED] {series}: {v.get('n_source_mentions')} of {n} texts mention "
                    "a source or correction word"
                )
    return problems


# ---- anomalies ---------------------------------------------------------------------
def build_anomalies(
    domain: str,
    week: str,
    slc_rows: Sequence[Mapping[str, Any]],
    adc_rows: Sequence[Mapping[str, Any]],
    *,
    train_end: str,
) -> list[Fact]:
    """Recurring settlement-loss clusters, then recurring alpha-decay groups, as A###."""
    _domain_ok(domain)
    _check_columns(slc_rows, _SLC_COLUMNS, f"{domain} settlement_loss")
    _check_columns(adc_rows, _ADC_COLUMNS, f"{domain} alpha_decay")
    assert_train_only(slc_rows, "max_target_date", train_end, what="settlement_loss")
    assert_train_only(adc_rows, "max_day", train_end, what="alpha_decay")
    slc = sorted(
        (r for r in slc_rows if r["recurring"] is True),
        key=lambda r: (-int(r["n_tickets"]), str(r["series"]), str(r["side"]), str(r["geom"])),
    )
    adc = sorted(
        (r for r in adc_rows if r["recurring"] is True),
        key=lambda r: (str(r["domain"]), str(r["model"])),
    )
    out: list[Fact] = []
    for row in slc:
        aid = f"A{len(out) + 1:03d}"
        v = {k: _value(row[k]) for k in _SLC_COLUMNS if k != "recurring"}
        pp = row["pp_p50"]
        pp_s = f"{pp:.2f}" if isinstance(pp, int | float) else NA
        text = (
            f"{aid}: Our model lost money on {v['n_tickets']} {v['series']} "
            f"{str(v['side']).upper()} positions in {v['geom']} cells over {v['n_weeks']} "
            f"weeks ({v['first_day']} -> {v['last_day']}). The median model probability was "
            f"{pp_s} and the median loss was {v['loss_p50']}c. Explain this as a mispricing a "
            "taker could have traded, or as a model error that reveals nothing about the "
            "venue. Cite P### / T###. Do not write a spec from this line alone."
        )
        out.append(Fact(aid, domain, week, text, v, "anomalies_slc.sql"))
    for row in adc:
        aid = f"A{len(out) + 1:03d}"
        v = {k: _value(row[k]) for k in _ADC_COLUMNS if k != "recurring"}
        text = (
            f"{aid}: The {v['model']} model's IC fell on {v['n_tickets']} alpha_decay tickets "
            f"over {v['n_weeks']} weeks ({v['first_day']} -> {v['last_day']}); median "
            f"ic_delta {v['ic_delta_p50']}, current IC {v['current_ic_p50']}, baseline "
            f"{v['baseline_ic_p50']}. This is a model signal, not a venue fact. Cite P### / "
            "T###. Do not write a spec from this line alone."
        )
        out.append(Fact(aid, domain, week, text, v, "anomalies_adc.sql"))
    return out


def anomalies_card(
    domain: str, week: str, train_end: str, as_of: str, anomalies: Sequence[Fact]
) -> dict[str, Any]:
    _domain_ok(domain)
    return {
        "schema": ANOMALIES_SCHEMA,
        "domain": domain,
        "week": week,
        "train_end": train_end,
        "as_of": as_of,
        "header": "These are MODEL losses and model IC drops on other strategies, not venue "
        "mispricings. Recurring = >= 3 tickets over >= 2 ISO weeks. They are prompts, not "
        "specs, and are not citable facts.",
        "anomalies": [a.to_json() for a in anomalies],
    }


# ---- graveyard ---------------------------------------------------------------------
class GraveyardIndex:
    """Every graveyard row known to this cycle: the committed seed plus any
    ``graveyard.jsonl`` files from earlier runs, and the ledger's CHARGED fingerprints.

    ``fingerprints`` holds the non-null spec fingerprints (V2's exact-refusal set): every
    row's, plus ``charged`` (audit gap 11): the generator fingerprints of the hunt ledger's
    ``validate_charge`` / ``forward_charge`` rows, which the packet build reads
    (``scripts/hunt/sql/hunt_charges.sql``) and the packet's graveyard card carries as
    ``charged_fingerprints``. A spec that spent alpha is never re-tested, whatever its look
    did. ``mechanism_keys`` maps :func:`mechanism_key` of each row's mechanism to the row
    id (first row wins), for V2's ``WARN_`` near-duplicate check (a charge has no
    mechanism here: the exact refusal only).
    """

    def __init__(self, rows: Sequence[Mapping[str, Any]], charged: Iterable[str] = ()) -> None:
        self.rows: list[dict[str, Any]] = [dict(r) for r in rows]
        self.charged_fingerprints: frozenset[str] = frozenset(charged)
        fps: set[str] = set()
        keys: dict[str, str] = {}
        seen: set[str] = set()
        for r in self.rows:
            rid = r.get("id")
            mech = r.get("mechanism")
            if not isinstance(rid, str) or not rid:
                raise ValueError(f"graveyard row without an id: {r}")
            if not isinstance(mech, str) or not mech.strip():
                raise ValueError(f"graveyard row {rid} has no mechanism")
            if rid in seen:
                raise ValueError(f"duplicate graveyard id {rid}")
            seen.add(rid)
            fp = r.get("fingerprint")
            if fp:
                fps.add(str(fp))
            keys.setdefault(mechanism_key(mech), rid)
        self.fingerprints: frozenset[str] = frozenset(fps) | self.charged_fingerprints
        self.mechanism_keys: dict[str, str] = keys

    @classmethod
    def load(
        cls, seed: Path, extra: Iterable[Path] = (), charged: Iterable[str] = ()
    ) -> GraveyardIndex:
        doc = json.loads(Path(seed).read_text(encoding="utf-8"))
        rows: list[Mapping[str, Any]] = list(doc["rows"])
        for p in extra:
            for n, line in enumerate(Path(p).read_text(encoding="utf-8").splitlines(), 1):
                if not line.strip():
                    continue
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError(f"{p}:{n} is not a JSON object")
                rows.append(row)
        return cls(rows, charged)


def graveyard_digest(index: GraveyardIndex, domain: str) -> dict[str, Any]:
    """The generator's view of one domain's graveyard: identity, mechanism, stage and
    the pass bit only (PLAN §3). Evidence, digests and record paths never appear."""
    _domain_ok(domain)
    rows: list[dict[str, Any]] = []
    for r in index.rows:
        if r.get("domain") != domain:
            continue
        passed = r.get("outcome") == "PASS"
        stage = str(r.get("stage") or r.get("stage_killed") or "")
        d: dict[str, Any] = {
            "id": r["id"],
            "fingerprint": r.get("fingerprint"),
            "mechanism": r["mechanism"],
            "mechanism_key": mechanism_key(r["mechanism"]),
            "stage": stage,
            "outcome": "PASS" if passed else "NON_PASS",
        }
        if "graveyard_no" in r:
            d["graveyard_no"] = r["graveyard_no"]
        if r.get("program_key"):
            d["key"] = r["program_key"]
        if not passed and stage in PRE_ALPHA_STAGES and r.get("reason_code"):
            d["reason_code"] = r["reason_code"]
        rows.append(d)
    rows.sort(key=lambda d: (d.get("graveyard_no", 10**9), d["id"]))
    return {
        "schema": GRAVEYARD_DIGEST_SCHEMA,
        "domain": domain,
        "view": "fingerprint + mechanism + stage + pass bit; reason only for pre-alpha kills",
        "rows": rows,
        # audit gap 11: the ledger's charged generator fingerprints (no outcome: a charge
        # buries whatever its look did)
        "charged_fingerprints": sorted(index.charged_fingerprints),
    }


# ---- write / load ------------------------------------------------------------------
def write_packet(
    directory: Path,
    *,
    domain: str,
    week: str,
    train_end: str,
    as_of: str,
    cards: Mapping[str, Mapping[str, Any]],
    sandbox: Mapping[str, Any],
    sql_sha256: Mapping[str, str],
    build_meta: Mapping[str, Any],
    sandbox_file: Path | None = None,
) -> str:
    """Write one packet directory atomically (staging dir + rename); return its
    ``content_sha256``. Refuses an existing directory. Files end up read-only.

    Every card and ``packet.json``'s own fields pass the crypto holdout steering ban first
    (``CRYPTO_HOLDOUT_STEERING``, :mod:`sibyl.research.hunt_crypto_steering`; it reads
    crypto packets only), before the directory exists."""
    _domain_ok(domain)
    if set(cards) != set(CARD_FILES):
        raise PacketRefused("SCHEMA", f"cards must be exactly {CARD_FILES}, got {sorted(cards)}")
    header = {"domain": domain, "week": week, "train_end": train_end, "as_of": as_of,
              "sandbox": dict(sandbox), "build_meta": dict(build_meta)}  # fmt: skip
    texts = {f"{name}.json": canonical_json(cards[name]) for name in CARD_FILES}
    texts["packet.json"] = canonical_json(header)
    for where, text in texts.items():
        try:
            check_generator_text(text, domain=domain, where=where)
        except CryptoHoldoutSteering as exc:
            raise PacketRefused(exc.code, str(exc)) from exc
    directory = Path(directory)
    if directory.exists():
        raise FileExistsError(directory)
    directory.parent.mkdir(parents=True, exist_ok=True)
    staging = directory.parent / f".{directory.name}.partial-{os.getpid()}"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir()
    try:
        files: dict[str, str] = {}
        for name in CARD_FILES:
            text = canonical_json(cards[name])
            (staging / f"{name}.json").write_text(text, encoding="utf-8")
            files[f"{name}.json"] = sha256_text(text)
        sb: dict[str, Any] = {"file": None, "dump_sha256": None, "tables": dict(sandbox)}
        file_sha: str | None = None
        if sandbox_file is not None:
            shutil.move(str(sandbox_file), staging / SANDBOX_FILE)
            sb["file"] = SANDBOX_FILE
            sb["dump_sha256"] = TrainSandbox.dump_sha256(staging / SANDBOX_FILE)
            file_sha = _sha_file(staging / SANDBOX_FILE)
        body = {
            "schema": PACKET_SCHEMA,
            "domain": domain,
            "week": week,
            "train_end": train_end,
            "as_of": as_of,
            "files": files,
            "sandbox": sb,
            "sql_sha256": dict(sql_sha256),
        }
        digest = content_sha256(body)
        (staging / "packet.json").write_text(
            canonical_json({**body, "content_sha256": digest, "sandbox_file_sha256": file_sha}),
            encoding="utf-8",
        )
        (staging / "build_meta.json").write_text(canonical_json(dict(build_meta)), "utf-8")
        for p in staging.iterdir():
            p.chmod(0o444)
        os.rename(staging, directory)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return digest


def card_is_unverified(terms_card_json: Mapping[str, Any]) -> bool:
    """The gate bit :class:`PacketIndex` reads off a terms card (``hunt_spec`` refuses every
    spec of a domain whose card is unverified)."""
    return terms_card_json.get("status") == TERMS_UNVERIFIED


class PacketIndex:
    """Citable ids, terms status and sandbox tables of one packet directory
    (``packets/<week>/<domain>/``) or of every domain under a week directory.

    P### / T### ids are numbered per domain, so the same id can exist in two
    domains; the index is keyed by ``(domain, id)``. Resolve a cite within the spec's
    own domain with :meth:`has_in` (or ``has(cite, domain=...)``), or validate against
    :meth:`scoped` (a one-domain view on which ``has`` / ``domain_of`` are unambiguous;
    ``hunt_spec._resolves`` works on it unchanged). On a multi-domain index,
    :meth:`domain_of` returns None for an id in zero or several domains, so a
    domain-blind ``has(c) and domain_of(c) == d`` check fails CLOSED on a shared id.
    Anomaly ids (A###) are prompts and are not citable: ``has`` is False for them; they
    are listed in ``anomaly_ids``.
    """

    def __init__(self) -> None:
        self.facts: dict[tuple[str, str], Fact] = {}
        self.anomalies: dict[tuple[str, str], Fact] = {}
        self.terms_unverified: dict[str, bool] = {}
        self.sandbox_tables_by_domain: dict[str, frozenset[str]] = {}
        self.sandbox_paths: dict[str, Path] = {}
        self.weeks: dict[str, str] = {}
        self.train_ends: dict[str, str] = {}
        self.content_sha256: dict[str, str] = {}

    # ---- loading -----------------------------------------------------------------
    @classmethod
    def load(cls, root: Path) -> PacketIndex:
        root = Path(root)
        if (root / "packet.json").is_file():
            dirs = [root]
        else:
            dirs = sorted(p.parent for p in root.glob("*/packet.json"))
        if not dirs:
            raise PacketIntegrityError(f"no packet.json under {root}")
        idx = cls()
        for d in dirs:
            idx._add(d)
        return idx

    def _add(self, d: Path) -> None:
        try:
            pk = json.loads((d / "packet.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise PacketIntegrityError(f"{d}: unreadable packet.json: {exc}") from exc
        if pk.get("schema") != PACKET_SCHEMA:
            raise PacketIntegrityError(f"{d}: schema {pk.get('schema')!r}")
        body = {k: v for k, v in pk.items() if k not in _UNHASHED_PACKET_KEYS}
        if content_sha256(body) != pk.get("content_sha256"):
            raise PacketIntegrityError(f"{d}: packet.json content_sha256 mismatch")
        for name, want in pk["files"].items():
            p = d / name
            if not p.is_file() or _sha_file(p) != want:
                raise PacketIntegrityError(f"{d}: {name} does not match its manifest digest")
        sb = pk["sandbox"]
        domain = str(pk["domain"])
        if domain in self.weeks:
            raise PacketIntegrityError(f"{d}: domain {domain} loaded twice")
        if sb.get("file"):
            sp = d / sb["file"]
            if not sp.is_file() or _sha_file(sp) != pk.get("sandbox_file_sha256"):
                raise PacketIntegrityError(f"{d}: sandbox file does not match its manifest")
            # sandbox_file_sha256 sits OUTSIDE content_sha256 (it is library-dependent), so
            # it alone proves nothing: the file's canonical dump must equal the HASHED
            # sandbox.dump_sha256, or a swapped file with a rewritten file sha would load.
            if TrainSandbox.dump_sha256(sp) != sb.get("dump_sha256"):
                raise PacketIntegrityError(
                    f"{d}: sandbox file's dump does not match the hashed dump_sha256"
                )
            self.sandbox_paths[domain] = sp
        self.weeks[domain] = str(pk["week"])
        self.train_ends[domain] = str(pk["train_end"])
        self.content_sha256[domain] = str(pk["content_sha256"])
        self.sandbox_tables_by_domain[domain] = frozenset(sb["tables"])
        data = json.loads((d / "data_card.json").read_text(encoding="utf-8"))
        terms = json.loads((d / "terms_card.json").read_text(encoding="utf-8"))
        anoms = json.loads((d / "anomalies.json").read_text(encoding="utf-8"))
        for f in [*data["facts"], *terms["terms"]]:
            fact = Fact.from_json(f)
            self.facts[(domain, fact.id)] = fact
        for a in anoms["anomalies"]:
            fact = Fact.from_json(a)
            self.anomalies[(domain, fact.id)] = fact
        self.terms_unverified[domain] = card_is_unverified(terms)

    # ---- queries -----------------------------------------------------------------
    @property
    def domains(self) -> frozenset[str]:
        return frozenset(self.weeks)

    @property
    def sandbox_tables(self) -> frozenset[str]:
        out: set[str] = set()
        for t in self.sandbox_tables_by_domain.values():
            out |= t
        return frozenset(out)

    @property
    def anomaly_ids(self) -> frozenset[str]:
        return frozenset(i for _, i in self.anomalies)

    def _matches(self, cite_id: str, domain: str | None) -> list[Fact]:
        if not _CITE.match(cite_id):
            return []
        return [f for (dom, i), f in self.facts.items() if i == cite_id and domain in (None, dom)]

    def has(self, cite_id: str, domain: str | None = None) -> bool:
        """True when ``cite_id`` is a P### / T### in the packet (of ``domain``)."""
        return bool(self._matches(cite_id, domain))

    def has_in(self, cite_id: str, domain: str) -> bool:
        """True when ``cite_id`` is a P### / T### of ``domain``'s packet."""
        return (domain, cite_id) in self.facts and bool(_CITE.match(cite_id))

    def scoped(self, domain: str) -> PacketIndex:
        """A view holding only ``domain``'s packet (KeyError for a domain not loaded)."""
        if domain not in self.weeks:
            raise KeyError(domain)
        view = PacketIndex()
        view.facts = {k: f for k, f in self.facts.items() if k[0] == domain}
        view.anomalies = {k: a for k, a in self.anomalies.items() if k[0] == domain}
        for attr in ("terms_unverified", "sandbox_tables_by_domain", "sandbox_paths", "weeks",
                     "train_ends", "content_sha256"):  # fmt: skip
            src = getattr(self, attr)
            setattr(view, attr, {domain: src[domain]} if domain in src else {})
        return view

    def domain_of(self, cite_id: str) -> str | None:
        found = self._matches(cite_id, None)
        return found[0].domain if len(found) == 1 else None

    def fact(self, cite_id: str, domain: str | None = None) -> Fact | None:
        found = self._matches(cite_id, domain)
        return found[0] if len(found) == 1 else None
