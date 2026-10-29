"""Historical backfill of settled Kalshi crypto hourly events (KXBTC, KXETH): the full ladder
and per-minute candles, as parquet files (research only; the ADR-032 hunt's TRAIN and HOLDOUT
data, each under its own root).

WHY. The forward recorder and the determination capture only see events from the day they
were switched on. The hunt needs months of settled ladders with the book's path through each
hour, and the venue keeps both: live endpoints for recent events, ``/historical/…`` for
events settled before its cutoff (``GET /historical/cutoff`` said 2026-08-28T00:00:00Z on
2026-10-27). This module reads both, GET only, public and unauthenticated, and writes files.
No table, no migration, no timer.

THE ENDPOINTS (probed 2026-10-27; exactly four paths, :func:`guard_url`):
- ``GET /markets?event_ticker=<E>&limit=200[&cursor=]``: the live listing. An ARCHIVED event
  answers 200 with ``{"cursor": "", "markets": []}``, not a 404.
- ``GET /historical/markets?event_ticker=<E>&limit=200[&cursor=]``: the archive listing, asked
  only when the live listing came back empty.
- ``GET /series/<S>/markets/<T>/candlesticks?start_ts=&end_ts=&period_interval=``: live
  candles. An archived market answers 404 ``not_found``; the backfill then asks the archive.
- ``GET /historical/markets/<T>/candlesticks?start_ts=&end_ts=&period_interval=``: archive
  candles, asked directly for a market the archive listing returned.
One request per market (a batch ``/markets/candlesticks?market_tickers=a,b`` works live but
its ``/historical`` twin 404s; batching the live path is a future optimization, not done).

THE TWO CANDLE SCHEMAS. Live candles carry ``open_interest_fp``, ``volume_fp`` and
``*_dollars`` sub-keys (``price`` may be ``{}``); archive candles carry ``open_interest``,
``volume`` and bare ``open/high/low/close`` sub-keys (``price.*`` may be null).
:func:`normalize_candles` maps both onto ONE row shape (:data:`CANDLE_SCHEMA`), values kept as
the venue's verbatim decimal strings (never float). A missing required key, an unknown key or a
value of the wrong type is :class:`SchemaDrift` and fails THAT event loudly; it is never
silently dropped or defaulted.

UNITS. Every price column is a DOLLAR string and says so: ``yes_bid_{open,high,low,close}_dollars``,
``yes_ask_{open,high,low,close}_dollars``, ``price_{open,high,low,close,mean,previous}_dollars``
(``'0.4500'`` is 45 cents; the venue may quote sub-cent, so the string is kept lossless).
:func:`dollars_to_cents_exact` is the ONE conversion to integer cents: it raises on a sub-cent
remainder instead of rounding. ``volume`` and ``open_interest`` are CONTRACT counts (decimal
strings, the live ``*_fp`` fixed-point fields), never dollars.

PLACEHOLDERS (``has_bid``, ``has_ask``). With no resting bid the venue reports the YES bid as
``0`` and with no resting ask the YES ask as ``1`` (one dollar); those are placeholders, not
quotes. Each row carries ``has_bid = yes_bid_close_dollars != 0`` and ``has_ask =
yes_ask_close_dollars != 1`` (Decimal comparison, so ``'0.0000'`` and ``'1.0000'`` count), judged
on the CLOSE because a row is the minute's end state; open/high/low may still touch a
placeholder inside a minute whose close has a real quote. The verbatim values are kept. A
missing or null ``yes_bid``/``yes_ask`` object (or sub-key) is never read as "no quote": it is
:class:`SchemaDrift`.

THE SPLIT (e2's plan §9.2; ``configs/hunt/crypto_split.toml``, parsed ONLY by
:mod:`sibyl.research.hunt_crypto_split`). A run with a :class:`Router` routes each event by its
close's ET date (:func:`event_et_date`, read off the ticker; the day the split is defined on):
a TRAIN date to the TRAIN root, a HOLDOUT date to the HOLDOUT root (the split's relative
roots under the script's ``--data-base``, gmk's repo checkout), an EXCLUDED holdout
day (``excluded_holdout_days``: an outcome already read) to NEITHER: no GET for its own
listing or candles, nothing stored, counted (``excluded_day``) and printed by date only. A
forward date (on or after ``forward_start``) or one before ``train_start`` is refused: the
script refuses such a range (exit 2) before any GET, and the run raises
:class:`~sibyl.research.hunt_crypto_split.CryptoSplitError` if one reaches it anyway. Each
root has its own :class:`BackfillStore` and ``events.jsonl``; ONE lock (the script's, under the
TRAIN root) serializes both, since this writer is their only writer. GUARD: a store built for
a root refuses (:class:`MisroutedWrite`, before a byte is written) any event whose date does
not route to it, so a routing bug cannot put a holdout-dated event under TRAIN or a train-dated
(or excluded-day) one under HOLDOUT. The PRIOR's anchor is read from the root the prior's date
routes to; an excluded-day, pre-split or unstored prior is listed (an in-process read, §9.2's
machine read; its value is never logged for a holdout event). This writer and e2's
``hunt_crypto.load_holdout`` are the only two readers/writers of the holdout root (a static test
pins the files that may name it). Without a router (the unit tests) everything is one TRAIN
store, as before the split.

NO LEAK (holdout events, excluded days included). Stdout, the SUMMARY, the HOLDOUT root's own
``events.jsonl`` and every anomaly or drift line carry ONLY the event ticker or date, the
outcome kind and counts: never a result, ``expiration_value``, settlement field, anchor value,
strike-to-settlement distance, candle value or the YES rung's ticker. Structural, in two
places: (1) :meth:`EventResult.withheld` is applied to a holdout event's result (an
:class:`EventError` included) at ONE point in :func:`backfill_chunks`, before it is logged or
returned, so every reason reads :data:`WITHHELD`; (2) :class:`LogGate`, the run's one free-text
path (the client's 429 lines, the chunk lines), cuts every market ticker to its event while a
holdout event is in hand. A TRAIN event's lines are unchanged.

THE MANIFEST (:func:`regenerate_manifest`). The split's ``holdout_manifest``
(``MANIFEST.jsonl``) under the HOLDOUT root is a PURE FUNCTION of that root's files: one
:func:`~sibyl.research.hunt_crypto_split.manifest_line` per parquet file under ``markets/``
and ``candles/`` (temp files, the lock, the events log and the manifest itself excluded), path
RELATIVE to the root, sorted by path, ``event_ticker`` read from the file, ``close_ts`` the
event's close (ISO UTC); it round-trips through ``parse_manifest`` before it is written. It is
regenerated by rescanning the root (an atomic rewrite when its bytes differ), never by
counting this run's writes: the script does it at the START of every run (a stale manifest
left by an earlier broken run is repaired before anything reads the store) and at the END of
every run whatever its exit (``--rebuild-manifest`` does it alone, asking nothing). An
empty-but-existing root gets an empty manifest; a MISSING root gets none and no directory is
created. The script prints its sha256 for the window record.

THE STARTUP CHECK (:func:`startup_check`, before any GET). Both roots are scanned by file
name (the event's close ET date) and the ``selection_version`` column: a TRAIN-root file dated
on or after ``holdout_start``, or a HOLDOUT-root file dated outside ``[holdout_start,
holdout_end]`` or on an excluded day, refuses the run (the script exits 2; holdout findings
are reported as counts and dates only); a LEGACY markets file under the TRAIN root refuses it
unless ``--reselect`` (the remedy) is given.

THE STORE (one per root: TRAIN ``data/crypto_backfill``, HOLDOUT ``data/crypto_holdout`` under
gmk's repo, per the split)::

    markets/<SERIES>/<EVENT>.parquet   one row per listed market: the FULL ladder, always
    candles/<SERIES>/<EVENT>.parquet   one row per (ticker, end_period_ts) pulled
    events.jsonl                       non-complete outcomes and partition anomalies
    backfill.lock                      the single-flight lock (the script's; TRAIN root only)
    MANIFEST.jsonl                     the holdout manifest (HOLDOUT root only)

Each file is written atomically (a temp file in the same directory, fsync, ``os.replace``).
The candles file is written FIRST and the markets file LAST, so the markets file's presence
and its per-market ``candles_pulled`` flags are the completion record. When a run is about to
replace rows a stored market claims (another period, or an unverified claim), it first rewrites
the markets file with those claims withdrawn, so no crash point leaves the markets file
claiming rows the candles file no longer holds.

THE INVARIANT (checked, not trusted). A market row with ``candles_pulled`` true claims
``candle_count`` rows at ``candle_period`` in the candles file; :meth:`BackfillStore.state`
counts the candles file's rows per ``(ticker, period_interval)`` and a claim holds only when
the count EQUALS ``candle_count`` (an archived far rung can legitimately hold 0 rows; its
claim is ``candle_count`` 0 and still checkable). A claim that fails is UNVERIFIED: the event
is not complete; the next run redoes only the affected rungs (no listing) when its TARGET
(THE STAMP) includes them, and withdraws the claim (``candle_skip_reason``
``candles_unverified``, its rows dropped) when it does not.

COMPLETE. An event is complete FOR A FILTER (rung band, candle period) when both files exist,
it is not LEGACY, every ``candles_pulled`` claim verifies, every market of its TARGET
(:func:`stored_target`, recomputed from the stored ladder and the STORED anchor, no request)
has a verified claim at that period, and its stamp is what the held set IS (THE STAMP). A
re-run skips complete events with ZERO requests. A run with a WIDER rung filter asks no
listing (a finalized ladder does not change): it pulls only the newly selected markets'
candles, adds their rows to the candles file, and rewrites the markets file's flags. An event
interrupted before its markets file was written has no completion record and is redone whole.

THE STAMP (``selection_rule``/``rungs_band``) is derived FROM THE CANDLE SET HELD after the
event's write (:func:`selection_stamp`), never from the band asked: every rung held ->
``all_rungs`` with ``rungs_band`` null; else K = the smallest band around the stored anchor
containing the held set, and the held set must EQUAL that band (e2's view: the pulled set ==
the +-K population). A stored event's TARGET under a run's band is the band of
``max(band, K_held)`` (every rung when all are held): a narrower run never drops held candles
nor narrows the stamp, and a HOLE inside the held band (a rung missing from it) makes the
event incomplete, so the next run pulls it. A stamp that disagrees with the held set is not
complete either; a run rewrites it (zero requests).

ONE PERIOD PER EVENT. A candles file never mixes periods. A run at another ``period`` than an
event's stored candles does NOT touch it: the event is ``period_mismatch`` (zero requests,
nothing written, exit 6), so a quick hourly run cannot silently discard the per-minute TRAIN
data. ``replace_period=True`` (``--replace-period``) drops every stored row of the other
period, resets those markets' flags (``candle_skip_reason`` ``period_replaced``) and pulls the
selected markets at the new period. Consumers may still filter on ``period_interval``.

THE RUNG FILTER IS OUTCOME-BLIND (``selection_version`` 2, rule ``prior_anchor_band``). Which
rungs get candles is decided from information public BEFORE the event's own result: never its
``result``, ``expiration_value``, ``settlement_*`` or any other field of its outcome
(:func:`select_band` sees only the anchor and this event's strike fields). The rule before it
(``outcome_selected_v1``: the rungs nearest the event's OWN settlement scalar plus its YES rung)
put every stored event's winner in the candle set, so any TRAIN statistic on it was void.

- THE PRIOR (e2's rule, the consumer's definition): the SAME-SERIES event whose close
  instant == THIS event's open instant. The open is read off this event's OWN listing
  (:func:`event_open_utc`: every market shares it, a disagreement is drift; ``open_time`` is
  not an outcome field); the prior is named by that instant's ET wall clock
  (:func:`prior_event`) and ACCEPTED only when its own ladder's ``close_time`` equals that
  open exactly (as instants; its markets disagreeing on ``close_time`` is drift). Hourly
  events live 1 h (KXBTC-25JAN1510: open 14:00Z, close 15:00Z), so their prior is 1 h back.
  The 17:00 ET event lives 25 h and opens at 16:00 ET the PREVIOUS day (KXBTC-26OCT2417:
  open 2026-10-23T20:00Z, close 2026-10-24T21:00Z), so its prior is KXBTC-26OCT2316, never
  the same day's 16:00 event (public only in that 25 h market's last hour). Before the
  plan's first listing the prior is an ESTIMATE from the ticker (:func:`expected_prior`: a
  17:00 event -> the previous ET day's 16:00 event, any other hour -> 1 h back), used for the
  reserve and the plan only (:data:`PRIOR_RESERVE`: one prior's listing pages).
- THE ANCHOR is the prior's index value, VERBATIM (e2's view cross-checks these fields
  exactly): ``anchor_value`` is the prior YES rung's ``expiration_value`` string exactly as
  the venue sent it (e.g. ``"95424.78"``) when non-empty (other rungs' values must equal it as
  numbers or it is drift); only when the YES rung's is empty, another market's non-empty one;
  only when every market's is empty (a ladder may carry it on none), the midpoint of its YES
  rung (``between`` ``(floor+cap)/2``, ``less`` ``cap``, ``greater`` ``floor``;
  ``anchor_source`` ``prior_yes_rung``, else ``prior_expiration_value``).
  ``anchor_public_ts`` (a STORED column; the name is kept) is the prior YES rung's
  ``settlement_ts``, the string exactly as sent (e.g. ``"2024-12-02T22:02:39.063595Z"``): an
  AUDIT field only. It is NOT the hunt's anchor public time, which is the prior's close +
  ``hunt_crypto.ANCHOR_PUBLIC_LAG_S`` (900 s; tau ruling 2026-10-28, B2); ``hunt_crypto``
  only cross-checks this string against the prior's own ``settlement_ts``. The
  prior's ladder is read from the store when it is there (zero GETs), else listed (live, then
  the archive), and those GETs count against the event's reserve and the plan. A prior that
  neither listing has is logged ``unlisted`` (terminal) like any event.
- THE PRIOR IS VALIDATED (:func:`validate_prior_markets`), listed or stored, before a field
  of it is read: keyed under the prior, known strike type with decimal strikes, string status
  and result, ISO open/close, an ``expiration_value`` empty or a FINITE decimal; once
  finalized a decimal ``settlement_value_dollars`` and an ISO ``settlement_ts``. A finalized
  prior with no value on any market and no single YES rung has nothing to centre on. Any of
  these is :class:`SchemaDrift` whose message names the prior, the ticker and the FIELD only,
  never the value: THIS event fails as drift (exit 6) and the run goes on.
- NO ANCHOR. When the prior is listed nowhere (reason ``prior_not_listed``) or closes at
  another instant than this event's open (``prior_close_mismatch``), the event's ladder is
  still stored, its candles are skipped
  (``candle_skip_reason`` ``no_anchor``, ``anchor_source`` ``none``), and the event is logged
  ``no_anchor`` and counted (the reason in TRAIN logs; a holdout log keeps only the kind); it
  is complete (re-asking cannot create the prior). THE DAILY-ONLY ERA (before ~2025-01-15):
  nothing closes at 16:00 ET, so a 17:00 event's prior is listed nowhere and EVERY event of
  that era is ``no_anchor`` (TRAIN v1 starts in the hourly era: e2's ruling). ``--all-rungs``
  needs no anchor.
- THE BAND. This event's rungs are ordered by strike position; the rung containing the
  anchor (``between`` ``floor <= v <= cap``, ``less`` ``v < cap``, ``greater`` ``v > floor``;
  else the nearest by Decimal distance) and the ``band`` rungs on each side of it are pulled
  (``--rungs-band`` K: up to 2K+1 rungs). The YES rung is NOT force-included. ``band=None``
  (``--all-rungs``) is the full ladder, rule ``all_rungs``.
- THE ARCHIVE'S DEPTH (probe 2026-10-28). ``/historical/markets`` serves KXBTC/KXETH back to
  the 17:00 ET event of 2024-10-25 (40 markets; 2024-10-23 and 2024-10-20 are not served).
  Before mid-January 2025 only the daily 17:00 ET event exists (so no event anchors: NO
  ANCHOR); by 2025-01-15 hourly events exist (KXBTC-25JAN1510: 75 markets; the prior is 1 h
  back).
  Old archived events carry ``expiration_value`` on the YES rung only (``''`` elsewhere, e.g.
  KXBTC-24DEC0217); recent ones on every rung. The oldest event's 1-minute candles are served.

STORED SELECTION METADATA (every row of ``markets/``, one value per event):
``selection_rule`` (``prior_anchor_band`` | ``all_rungs`` | ``outcome_selected_v1``, null on a
file written before this rule), ``selection_version`` (2; null or 1 = LEGACY), ``rungs_band``
(K; null for ``all_rungs``; the rule and K are what the held candle set IS, THE STAMP),
``anchor_event`` (the prior event's ticker; null with no
anchor), ``anchor_value`` (the venue's decimal string verbatim), ``anchor_source``
(``prior_expiration_value`` | ``prior_yes_rung`` | ``none``; null when no anchor was looked
for, i.e. ``all_rungs``) and ``anchor_public_ts`` (the prior YES rung's ``settlement_ts``,
verbatim: an audit field only, see THE ANCHOR; the hunt's public time is close + 900 s).
``distance_to_settlement`` stays a DESCRIPTIVE column (this
event's own scalar, null when no market carries one); nothing selects on it.

LEGACY EVENTS. A stored event whose rows have no ``selection_version`` or one below 2 was
selected by its outcome. A normal run never mixes it with new-rule events: it is reported
``legacy_selection`` (zero requests, nothing written, logged every run; the script exits 9)
and left untouched. ``reselect=True`` (``--reselect``) resolves its anchor, withdraws every
claim (rows ``selection_rule`` ``outcome_selected_v1``, ``candle_skip_reason`` ``reselected``)
in the markets file FIRST, then replaces the candles file with the new-rule rungs' rows only,
then writes the markets file under the new rule (outcome ``reselected``). A crash at any point
leaves the event legacy, so the next ``--reselect`` run redoes it; the reselect counts against
the budget like any event.

THE CANDLE RANGE CAP. The venue refuses a candlesticks request whose RANGE
``(end_ts - start_ts) / (60 * period)`` exceeds :data:`CANDLE_RANGE_MAX` = 5000 (HTTP 400
``requested time range with candlesticks: 10140.000000, max candlesticks: 5000`` for a 7-day
window at period 1, 2026-10-28; the same week at period 60 answered 200): the cap is on the
range asked, not the candles returned. :func:`candle_windows` splits a longer window into
consecutive requests (a row repeated at a shared boundary is kept once). An event's own
window (25 h at most, 1500 at period 1) is one request.

CHUNKS. A run over ``[start, end]`` is processed in ``chunk_days`` chunks
(:func:`chunks_in_range`; the script's ``--chunk-days``, default 7), newest chunk first with
``order="newest"`` (and newest event first inside it), oldest first otherwise. Each chunk
logs ``CHUNK <start>..<end> complete=<n>/<m>``; a cap stop mid-chunk resumes next run (complete
events are skipped with zero requests).

The FULL ladder is always stored in ``markets/`` (strike fields included) so the partition
stays checkable; each row says ``candles_pulled`` and, when false, ``candle_skip_reason``
(``outside_band``, ``no_anchor``, ``reselected``, ``period_replaced``, ``candles_unverified``;
``not_near_money`` on legacy rows).

OUTCOMES (each root's ``events.jsonl``, one JSON line each, append-only, a torn last line
ignored; a holdout event's reason is :data:`WITHHELD`):
- ``pending``: a listed market is not ``finalized`` yet. Nothing written; asked again.
- ``unlisted``: neither listing has the event. TERMINAL: later runs skip it unless asked to
  retry (an hour the venue never listed does not appear later).
- ``error``: an HTTP status (not 200, not the live-candle 404), a network error, a body that is
  not JSON, a truncated listing, a market not keyed under the event. Nothing written; asked
  again. Network errors and 5xx count toward the breaker.
- ``drift``: :class:`SchemaDrift` in the listing or a candle response. Nothing written; asked
  again (loudly, every run, until the code learns the new shape).
- ``anomalous_partition``: every market finalized but not exactly one YES
  (:func:`~sibyl.research.crypto_determinations.partition_verdict`). The data IS stored and
  the event is complete (re-asking cannot change what the venue finalized); the line is the
  audit record, written once, when the event is stored.
- ``over_budget``: with the full ladder, the listing returned more markets than the reserve
  allowed; no candle asked, nothing written, the run stops at the cap.
- ``period_mismatch``: the event's candles are stored at another period (ONE PERIOD PER
  EVENT). Zero requests, nothing written; asked again (and refused again) every run until the
  period matches or ``--replace-period`` is passed.
- ``no_anchor``: the event is stored with its ladder and no candles (NO ANCHOR above);
  written once, when the event is stored.
- ``legacy_selection``: the event was stored under the outcome-selected rule (LEGACY EVENTS
  above). Zero requests, nothing written; refused every run until ``--reselect``.
- ``excluded_day``: the event is on one of the split's excluded holdout days (THE SPLIT). Zero
  requests, nothing written, NOT logged per event (its date is printed once per run and the
  run counts it); it is skipped on every run, by date, never by a log record.

ROUTING BY THE CUTOFF (``route_by_cutoff``, the script's default; tau 2026-10-29). The venue
archives a market once it settles before ``GET /historical/cutoff``'s ``market_settled_ts``
(timestamps only, never an outcome; read once per chunk, since it advances). An event closing
at least :data:`CUTOFF_MARGIN` before it is listed ARCHIVE first (:func:`listing_order`),
saving the empty live listing an archived event used to cost (its prior's too). Only the
ORDER changes: :func:`list_event` asks the other listing whenever the first lists nothing, so
a cutoff wrong in either direction costs a request and never an event. An unreadable cutoff
(any status but 200, not an aware instant, a network error, a non-JSON body) lists live first,
as before, and is counted per chunk (``cutoff_unreadable``).

LIVE BATCH CANDLES (``live_batch``, the script's default). A live-listed event's band rungs
are pulled by the venue's batch GET (``/markets/candlesticks``: at most
:data:`BATCH_MAX_TICKERS` tickers and :data:`BATCH_MAX_CANDLES` candles a call; the archive has
no batch) when the event's range is one candle window (:func:`pull_live_batch`). Each entry
goes through :func:`normalize_candles` exactly as a single-market live response, so a stored
row is the per-market path's row (pinned to a REAL batch response and the same instant's
single GET, the probe fixture's ``live_batch``). A ticker the batch omits or returns with no
candle, or a group answered other than 200, is pulled per market (live, then the archive);
a batch of any other shape pulls the whole event per market and is counted
(``live_batch_fallback``), never an event failure. The batch GETs join both reserves.
The guard admits a batch only of ONE event's tickers, so a batch belongs to one root (TRAIN or
holdout) by construction and goes through that root's writer like any other pull.

SIGNED READ-ONLY RUNS (P1; dro 2026-10-29, "Yes, read-only at 4 req/s"). A signed run's GETs
carry the account key's headers, from :class:`GetSigner`: built here, apart from every trading
client, it signs GET ONLY (the method is fixed; there is no method argument) and names neither
the key nor its ID in a repr or an error. :class:`SignedGetSession` is its only caller: it
admits a market-data GET :func:`guard_url` admits, or exactly ``/account/limits`` or
``/account/endpoint_costs``, BEFORE signing. :func:`account_problem` runs at startup and
refuses unless the read budget is at least :data:`SIGNED_MIN_READ_TOKENS` tokens a second and
every entry at another cost that might be a GET is under :data:`UNRELATED_COST_PREFIXES`
(fail closed: it never tries to recognise our paths' spellings). The SESSION spaces every
signed GET, the account reads included, by :data:`SIGNED_THROTTLE_S` (4 GETs a second, never
faster); a 401/403 is :class:`AuthRefused`, a hard stop (``BackfillClient(stop_on_auth=True)``).
A value that may be key text (a line break, over :data:`_KEY_PATH_MAX` bytes, a leading
``-----``) is never handed to a filesystem call, and a load failure is raised outside its
``except`` (no cause, no context): an OSError naming the "path" would carry the key.

TRAFFIC. GET only through :class:`BackfillClient`: one request in flight, at least the run's
gap between the starts of two requests (``throttle_s``, default :data:`DEFAULT_THROTTLE_S`
= 3 s, never below :data:`MIN_THROTTLE_S`), a hard per-run request budget it refuses to
exceed, and an allowlist checked before any I/O. The venue's unauthenticated limit is
undocumented and far below the authenticated Basic figure: on gmk the public historical path
answered 429 after 30 requests at 5 req/s (2026-10-27, run 1), and the public live-candles
endpoint after about 75 requests at 1 req/s, while 8-10 s gaps drew only rare 429s
(2026-10-28, run 2). So the client paces conservatively and ADAPTS.

429 (the venue: token buckets, "no penalty or cooldown", "apply exponential backoff", no
Retry-After sent today). The client retries THE SAME request after a wait: the response's
``Retry-After`` (delta-seconds or an HTTP-date) when present and parseable, else
:func:`backoff_s` (30, 60, 120, 240 s ..., capped at :data:`MAX_BACKOFF_S`). After every 429
the run's gap doubles (capped at :data:`MAX_GAP_S`, never lowered) for the rest of the run.
``max_429_retries`` counts RETRIES: the (N+1)-th CONSECUTIVE 429 raises :class:`RateLimited`
(the run stops; the
script writes the BACKFILL's own trip file, never the capture's); any non-429 response resets
the count; a ``Retry-After`` longer than :data:`MAX_BACKOFF_S` also stops (never waited out,
never cut short). Every GET, a 429'd one included, counts against the budget: a retry the
budget cannot pay for raises :class:`BudgetExhausted` without waiting (the event is left
unwritten and redone next run, as at the cap). A run never
STARTS an event whose worst-case request count (:func:`event_reserve`: every listing page,
every listing page of the prior event its anchor needs, and two candle GETs per window of
a live-listed market since a live 404 is followed by the archive) exceeds the remaining
budget, and asks no candle once the listing shows the event's candles cannot fit. No auth, no
signer, no order client: no exchange-client package is imported.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

import pyarrow as pa
import pyarrow.parquet as pq

from sibyl.civil import Basis
from sibyl.research.crypto_determinations import (
    DEFAULT_MARGIN,
    MIN_THROTTLE_S,
    PARTITION_ANOMALOUS,
    PARTITION_PENDING,
    partition_verdict,
    planned_events,
)
from sibyl.research.crypto_determinations import ForbiddenRequest as _CaptureForbidden
from sibyl.research.crypto_determinations import event_ticker as _event_ticker
from sibyl.research.hunt_crypto_split import (
    ROUTE_FORWARD,
    ROUTE_HOLDOUT,
    ROUTE_TRAIN,
    CryptoSplit,
    CryptoSplitError,
    manifest_line,
    parse_manifest,
)

SERIES: tuple[str, ...] = ("KXBTC", "KXETH")
#: 3 s, measured (gmk, run 2, 2026-10-28): the public live-candles endpoint answered 429 after
#: about 75 requests at 1 req/s, while 8-10 s gaps drew only rare 429s.
DEFAULT_THROTTLE_S = 3.0
#: How many times a 429 is waited out and retried in a row; the next 429 stops the run.
DEFAULT_MAX_429_RETRIES = 4
#: The first no-Retry-After backoff; it doubles per consecutive 429, up to MAX_BACKOFF_S.
BACKOFF_BASE_S = 30.0
MAX_BACKOFF_S = 600.0
#: The adaptive inter-request gap never rises above this (nor below the run's throttle).
MAX_GAP_S = 10.0
DEFAULT_MAX_REQUESTS = 2000
#: The ceiling ``--max-requests`` cannot exceed.
MAX_REQUESTS_CEILING = 10_000
#: Rungs on EACH side of the anchor's rung (module docstring, THE BAND): up to 11 rungs.
DEFAULT_RUNGS_BAND = 5
#: The candle-selection rule this code writes; a stored event below it is LEGACY.
SELECTION_VERSION = 2
RULE_PRIOR_BAND = "prior_anchor_band"
RULE_ALL = "all_rungs"
RULE_LEGACY = "outcome_selected_v1"
ANCHOR_PRIOR_VALUE = "prior_expiration_value"
ANCHOR_PRIOR_YES = "prior_yes_rung"
ANCHOR_NONE = "none"
#: The ET clock hour of the 25 h event (it opens at 16:00 ET the previous ET day).
DAILY_HOUR = 17
#: No-anchor reasons (TRAIN logs only; a holdout event's reason is WITHHELD).
PRIOR_NOT_LISTED = "prior_not_listed"
PRIOR_CLOSE_MISMATCH = "prior_close_mismatch"
#: The venue's cap on a candlesticks request's RANGE, (end_ts - start_ts) / (60 * period).
CANDLE_RANGE_MAX = 5000
#: The longest event life the pre-listing reserve assumes (a daily 17:00 ET event: 25 h).
MAX_EVENT_LIFE = timedelta(hours=25)
DEFAULT_CHUNK_DAYS = 7
DEFAULT_PERIOD = 1
PERIODS: tuple[int, ...] = (1, 60)
DEFAULT_MAX_CONSECUTIVE_FAILURES = 3
PAGE_LIMIT = 200
#: Listing pages per path: 3 x 200 = 600 markets. A cursor still open after that is an error.
MAX_PAGES = 3
#: Worst-case listing GETs per event: every page of the live path and of the archive path.
LISTING_RESERVE = 2 * MAX_PAGES
#: Worst-case listing GETs to find an event's anchor: its ONE prior, both paths.
PRIOR_RESERVE = LISTING_RESERVE
#: Markets per event, for the full-ladder reserve and the plan's ESTIMATE only (never a
#: bound on what is stored). KXBTC: 80 on KXBTC-26OCT2417 (the 2026-10-27 probe); the
#: determination capture quotes 188 (KXBTC) and 300 (KXETH) from the scope's ledger.
MARKETS_PER_EVENT: dict[str, int] = {"KXBTC": 188, "KXETH": 300}

_HOST = "api.elections.kalshi.com"
BASE_URL = f"https://{_HOST}/trade-api/v2"
_PREFIX = "/trade-api/v2"
_SERIES_ALT = "|".join(SERIES)
# Always used with ``fullmatch`` (``$`` would accept a trailing newline).
_EVENT_RE = re.compile(rf"(?:{_SERIES_ALT})-[0-9]{{2}}[A-Z]{{3}}[0-9]{{4}}")
_TICKER_RE = re.compile(rf"((?:{_SERIES_ALT})-[0-9]{{2}}[A-Z]{{3}}[0-9]{{4}})-[A-Z0-9.]+")
_EPOCH_RE = re.compile(r"[0-9]+")
_LISTING_PATHS = (f"{_PREFIX}/markets", f"{_PREFIX}/historical/markets")
_LIVE_CANDLES = re.compile(rf"{_PREFIX}/series/([A-Z0-9]+)/markets/([^/]+)/candlesticks")
_HIST_CANDLES = re.compile(rf"{_PREFIX}/historical/markets/([^/]+)/candlesticks")
_LISTING_PARAMS = frozenset({"event_ticker", "limit", "cursor"})
_CANDLE_PARAMS = frozenset({"start_ts", "end_ts", "period_interval"})
#: THE CUTOFF (module docstring, ROUTING BY THE CUTOFF): the venue's live/archive boundary,
#: read with no parameters; it carries timestamps only, never an outcome.
_CUTOFF_PATH = f"{_PREFIX}/historical/cutoff"
#: LIVE BATCH CANDLES: one event's live-listed band rungs in one GET (the venue's batch
#: endpoint takes <= 100 tickers and returns <= 10,000 candles in all; archive has none).
_BATCH_CANDLES = f"{_PREFIX}/markets/candlesticks"
_BATCH_PARAMS = frozenset({"market_tickers", "start_ts", "end_ts", "period_interval"})
BATCH_MAX_TICKERS = 100
BATCH_MAX_CANDLES = 10_000
#: An event is listed archive-first only when it closed at least this long before the
#: cutoff (its settlement, minutes after the close, then also precedes it).
CUTOFF_MARGIN = timedelta(days=1)
_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")

LIVE = "live"
HISTORICAL = "historical"

OUT_PENDING = "pending"
OUT_UNLISTED = "unlisted"
OUT_ERROR = "error"
OUT_DRIFT = "drift"
OUT_ANOMALOUS = "anomalous_partition"
OUT_OVER_BUDGET = "over_budget"
OUT_PERIOD_MISMATCH = "period_mismatch"
OUT_NO_ANCHOR = "no_anchor"
OUT_LEGACY = "legacy_selection"
OUT_RESELECTED = "reselected"
#: An event on one of the split's ``excluded_holdout_days``: never asked, never stored.
OUT_EXCLUDED = "excluded_day"
#: An event's route that is neither root (module docstring, THE SPLIT).
ROUTE_EXCLUDED = OUT_EXCLUDED
#: What every free-text field of a holdout event's result reads (module docstring, NO LEAK).
WITHHELD = "withheld (holdout)"

#: Legacy rows only (the outcome-selected rule's skip reason).
SKIP_NOT_NEAR = "not_near_money"
SKIP_OUTSIDE_BAND = "outside_band"
SKIP_NO_ANCHOR = "no_anchor"
SKIP_RESELECTED = "reselected"
SKIP_PERIOD_REPLACED = "period_replaced"
SKIP_UNVERIFIED = "candles_unverified"


# ── errors ─────────────────────────────────────────────────────────────────────────────────


class ForbiddenRequest(_CaptureForbidden):
    """A URL outside the allowlist. Raised before the inner client sees it. A subclass of the
    capture's own ``ForbiddenRequest`` (tau, #2752): a signed capture's ``fetch_event``
    re-raises it as a hard stop, never records it as a network error."""


class AuthRefused(Exception):
    """A signed run's GET drew 401 or 403: the key was refused. The run stops at once (a hard
    stop; module docstring, SIGNED READ-ONLY RUNS). The message never carries the key."""


class AccountRateLimited(Exception):
    """A signed run's startup account read drew 429 (:func:`account_problem`): the caller
    writes its trip file and stops, as for any 429 (tau, #2752: a refusal string here let
    the capture's 429 go unrecorded, and the backfill's watch resume)."""


class PeerUnhealthy(Exception):
    """A live job the backfill yields to is unhealthy (a trip file, a recorder's tripwire stop,
    a 429 in its journal, or its state unreadable), raised by ``BackfillClient``'s ``health``
    hook BEFORE a GET. The run stops at once and never proceeds (tau, the 10-29 incident)."""


class RateLimited(Exception):
    """The venue kept answering 429 (once more after ``max_429_retries`` retries, or a
    Retry-After longer
    than :data:`MAX_BACKOFF_S`). The run stops."""


class BudgetExhausted(Exception):
    """The per-run request budget is spent; the client refuses the next GET."""


class EventError(Exception):
    """An event-level failure: nothing of the event is written."""

    outcome = OUT_ERROR

    def __init__(self, reason: str, *, transient: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.transient = transient


class SchemaDrift(EventError):
    """A venue object without a required key, with an unknown key, or a wrong-typed value."""

    outcome = OUT_DRIFT


class CorruptLog(Exception):
    """A line of the events log other than its last is not a record."""


class MisroutedWrite(Exception):
    """A write of an event into the root its ET date does not route to (a holdout-dated event
    under the TRAIN root, a train-dated or excluded-day event under the HOLDOUT root). The
    store's own guard (module docstring, THE SPLIT): never an event outcome, the run stops."""


# ── the calendar ───────────────────────────────────────────────────────────────────────────


def events_in_range(
    series: Iterable[str],
    *,
    start: date,
    end: date,
    now: datetime,
    margin: timedelta = DEFAULT_MARGIN,
    order: str = "newest",
) -> list[str]:
    """Every event of ``series`` whose close falls on an ET civil date in ``[start, end]`` and is
    at least ``margin`` in the past, newest first (``order="newest"``) or oldest first. The
    tickers come from :func:`~sibyl.research.crypto_determinations.planned_events`."""
    if order not in ("newest", "oldest"):
        raise ValueError(f"order must be newest or oldest, not {order!r}")
    if end < start:
        raise ValueError("end is before start")
    series = list(series)
    for s in series:
        if s not in SERIES:
            raise ValueError(f"series {s!r} is not one of {SERIES}")
    zone = Basis.KALSHI_ET.zone
    since = datetime.combine(start, dtime(0), tzinfo=zone).astimezone(UTC)
    end_excl = datetime.combine(end + timedelta(days=1), dtime(0), tzinfo=zone).astimezone(UTC)
    # planned_events keeps t with t + margin <= its now: bounding its now at
    # end_excl - 1h + margin keeps every close <= the last hour of ``end``.
    upper = min(now.astimezone(UTC), end_excl - timedelta(hours=1) + margin)
    out = planned_events(series, since=since, now=upper, margin=margin)
    out.sort(key=event_sort_key, reverse=(order == "newest"))
    return out


def event_sort_key(event: str) -> tuple[int, int, int, int, str]:
    """``(yy, month, day, hour, series)`` from ``<S>-<YY><MON><DD><HH>``: chronological."""
    if not _EVENT_RE.fullmatch(event):
        raise ValueError(f"not an hourly event ticker: {event!r}")
    series, code = event.split("-")
    return (int(code[:2]), _MONTHS.index(code[2:5]) + 1, int(code[5:7]), int(code[7:9]), series)


def series_of(event: str) -> str:
    return event.split("-", 1)[0]


def event_et_date(event: str) -> date:
    """The ET civil date of ``<S>-<YY><MON><DD><HH>``'s close, read off the ticker (the ticker
    IS the ET wall clock): the day the split is defined on."""
    yy, month, day, _, _ = event_sort_key(event)
    return date(2000 + yy, month, day)


def event_close_utc(event: str) -> datetime:
    """The close instant of ``<S>-<YY><MON><DD><HH>``: that ET wall-clock hour (the first
    reading of a repeated fall-back hour, whose ticker is one)."""
    yy, month, day, hour, _ = event_sort_key(event)
    wall = datetime(2000 + yy, month, day, hour, tzinfo=Basis.KALSHI_ET.zone)
    return wall.astimezone(UTC)


def expected_prior(event: str) -> str:
    """The prior event the ticker convention EXPECTS (module docstring, THE ANCHOR), for the
    plan and the reserve only, before any listing: the authoritative prior is the event that
    closes at this event's LISTED open (:func:`prior_event`). An event at 17:00 ET lives 25 h
    and opens at 16:00 ET on the previous ET calendar day, so its prior is that day's 16:00
    event (a CALENDAR step on the ticker's own fields, never elapsed time: DST cannot move
    it); any other event lives 1 h, so its prior is 1 h back (a step that lands on ``event``'s
    own ticker, the repeated fall-back hour, steps one hour further)."""
    series, code = event.split("-", 1)
    yy, month, dd, hour, _ = event_sort_key(event)
    if hour == DAILY_HOUR:
        prev = date(2000 + yy, month, dd) - timedelta(days=1)
        return f"{series}-{prev.year % 100:02d}{_MONTHS[prev.month - 1]}{prev.day:02d}16"
    close = event_close_utc(event)
    prior = _event_ticker(series, close - timedelta(hours=1))
    if prior == event:
        prior = _event_ticker(series, close - timedelta(hours=2))
    return prior


def event_open_utc(markets: Sequence[dict[str, Any]], event: str) -> datetime:
    """``event``'s open instant, read off its OWN listing (or stored ladder): every market of
    an event shares it, so a disagreement is :class:`SchemaDrift`. ``open_time`` is not an
    outcome field."""
    opens = {_iso(m.get("open_time"), f"{m.get('ticker')}.open_time") for m in markets}
    if len(opens) != 1:
        raise SchemaDrift(f"{event}: markets disagree on open_time "
                          f"{sorted(o.isoformat() for o in opens)}")  # fmt: skip
    return opens.pop()


def prior_event(event: str, open_utc: datetime) -> str:
    """The AUTHORITATIVE prior: the same-series event whose close instant is ``event``'s open
    instant, named by its close's ET wall clock (:func:`event_ticker`). It is accepted only
    when its own listing closes at exactly that instant (:meth:`PriorResolver.resolve`)."""
    return _event_ticker(series_of(event), open_utc)


@dataclass(frozen=True)
class Chunk:
    """One ``chunk_days`` slice of a run's range, with its events in run order."""

    start: date
    end: date
    events: tuple[str, ...]


def chunks_in_range(
    series: Iterable[str],
    *,
    start: date,
    end: date,
    now: datetime,
    margin: timedelta = DEFAULT_MARGIN,
    order: str = "newest",
    chunk_days: int = DEFAULT_CHUNK_DAYS,
) -> list[Chunk]:
    """``[start, end]`` cut into consecutive ``chunk_days`` slices counted from ``start``, each
    with its :func:`events_in_range`; newest slice first for ``order="newest"``. A slice with
    no event past the margin is kept (its line says ``complete=0/0``)."""
    if chunk_days < 1:
        raise ValueError("chunk_days must be >= 1")
    if end < start:
        raise ValueError("end is before start")
    series = list(series)
    out: list[Chunk] = []
    lo = start
    while lo <= end:
        hi = min(lo + timedelta(days=chunk_days - 1), end)
        ev = events_in_range(series, start=lo, end=hi, now=now, margin=margin, order=order)
        out.append(Chunk(lo, hi, tuple(ev)))
        lo = hi + timedelta(days=1)
    if order == "newest":
        out.reverse()
    return out


# ── the allowlist ──────────────────────────────────────────────────────────────────────────


def _event_of_ticker(ticker: str) -> str | None:
    m = _TICKER_RE.fullmatch(ticker)
    return m.group(1) if m else None


def guard_url(url: str) -> str:
    """``url`` iff it is one of the four allowed GETs with exactly its allowed parameters (a
    listing's ``limit`` is exactly :data:`PAGE_LIMIT`; timestamps are ASCII digits and a
    candle range is within :data:`CANDLE_RANGE_MAX` at its period), for
    an event (or a market under an event) of an allowed series. Raises :class:`ForbiddenRequest`
    otherwise. Never does I/O."""
    parts = urlsplit(url)
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    keys = [k for k, _ in pairs]
    params = dict(pairs)
    if (
        parts.scheme != "https"
        or parts.netloc != _HOST
        or parts.fragment
        or len(keys) != len(set(keys))
    ):
        raise ForbiddenRequest(url)
    path = parts.path
    if path == _CUTOFF_PATH:
        if keys:
            raise ForbiddenRequest(url)
        return url
    if path == _BATCH_CANDLES:
        _guard_batch(url, keys, params)
        return url
    if path in _LISTING_PATHS:
        if (
            not set(keys) <= _LISTING_PARAMS
            or not _EVENT_RE.fullmatch(params.get("event_ticker", ""))
            or params.get("limit") != str(PAGE_LIMIT)
        ):
            raise ForbiddenRequest(url)
        return url
    live = _LIVE_CANDLES.fullmatch(path)
    hist = _HIST_CANDLES.fullmatch(path)
    if live is None and hist is None:
        raise ForbiddenRequest(url)
    ticker = live.group(2) if live else hist.group(1)  # type: ignore[union-attr]
    event = _event_of_ticker(ticker)
    if event is None or (live is not None and live.group(1) != series_of(event)):
        raise ForbiddenRequest(url)
    if set(keys) != _CANDLE_PARAMS or params["period_interval"] not in {str(p) for p in PERIODS}:
        raise ForbiddenRequest(url)
    if not (_EPOCH_RE.fullmatch(params["start_ts"]) and _EPOCH_RE.fullmatch(params["end_ts"])):
        raise ForbiddenRequest(url)
    lo, hi, period = int(params["start_ts"]), int(params["end_ts"]), int(params["period_interval"])
    if hi < lo or hi - lo > CANDLE_RANGE_MAX * 60 * period:  # the venue's 400, refused here
        raise ForbiddenRequest(url)
    return url


def _guard_batch(url: str, keys: list[str], params: dict[str, str]) -> None:
    """A batch candles GET: exactly its parameters, 1..:data:`BATCH_MAX_TICKERS` distinct
    tickers ALL of ONE event of an allowed series (so a batch is one event's, and one root's,
    by construction), the candle range rules of a single-market GET, and at most
    :data:`BATCH_MAX_CANDLES` candles in all."""
    if set(keys) != _BATCH_PARAMS or params["period_interval"] not in {str(p) for p in PERIODS}:
        raise ForbiddenRequest(url)
    tickers = params["market_tickers"].split(",")
    events = {_event_of_ticker(t) for t in tickers}
    if (
        not 1 <= len(tickers) <= BATCH_MAX_TICKERS
        or len(set(tickers)) != len(tickers)
        or len(events) != 1
        or None in events
    ):
        raise ForbiddenRequest(url)
    if not (_EPOCH_RE.fullmatch(params["start_ts"]) and _EPOCH_RE.fullmatch(params["end_ts"])):
        raise ForbiddenRequest(url)
    lo, hi, period = int(params["start_ts"]), int(params["end_ts"]), int(params["period_interval"])
    if hi < lo or hi - lo > CANDLE_RANGE_MAX * 60 * period:
        raise ForbiddenRequest(url)
    if len(tickers) * batch_candles_per_market(lo, hi, period) > BATCH_MAX_CANDLES:
        raise ForbiddenRequest(url)


def batch_candles_per_market(start_ts: int, end_ts: int, period: int) -> int:
    """The most candles one market can return over ``[start_ts, end_ts]`` at ``period``."""
    return (end_ts - start_ts) // (60 * period) + 1


def batch_group_size(start_ts: int, end_ts: int, period: int) -> int:
    """Tickers one batch GET may carry over that range: <= :data:`BATCH_MAX_TICKERS` and
    within :data:`BATCH_MAX_CANDLES` candles in all."""
    per = max(1, BATCH_MAX_CANDLES // batch_candles_per_market(start_ts, end_ts, period))
    return min(BATCH_MAX_TICKERS, per)


def batch_groups(n: int, start_ts: int, end_ts: int, period: int) -> int:
    """The batch GETs ``n`` tickers take over that range (``ceil(n / group)``)."""
    size = batch_group_size(start_ts, end_ts, period)
    return -(-n // size)


def cutoff_url() -> str:
    return f"{BASE_URL}/historical/cutoff"


def batch_candles_url(tickers: Sequence[str], *, start_ts: int, end_ts: int, period: int) -> str:
    q = urlencode({"market_tickers": ",".join(tickers), "start_ts": start_ts,
                   "end_ts": end_ts, "period_interval": period}, safe=",")  # fmt: skip
    return f"{BASE_URL}/markets/candlesticks?{q}"


def listing_url(source: str, event: str, cursor: str | None = None) -> str:
    path = "/markets" if source == LIVE else "/historical/markets"
    params = {"event_ticker": event, "limit": str(PAGE_LIMIT)}
    if cursor:
        params["cursor"] = cursor
    return f"{BASE_URL}{path}?{urlencode(params)}"


def candles_url(source: str, ticker: str, *, start_ts: int, end_ts: int, period: int) -> str:
    event = _event_of_ticker(ticker)
    if event is None:
        raise ForbiddenRequest(ticker)
    t = quote(ticker, safe=".-")
    if source == LIVE:
        path = f"/series/{series_of(event)}/markets/{t}/candlesticks"
    else:
        path = f"/historical/markets/{t}/candlesticks"
    q = urlencode({"start_ts": start_ts, "end_ts": end_ts, "period_interval": period})
    return f"{BASE_URL}{path}?{q}"


def backoff_s(n: int) -> float:
    """The wait after the ``n``-th consecutive 429 (``n >= 1``) that carried no usable
    Retry-After: 30, 60, 120, 240 s ..., capped at :data:`MAX_BACKOFF_S`."""
    if n < 1:
        raise ValueError("n counts 429s from 1")
    return min(BACKOFF_BASE_S * float(2 ** (n - 1)), MAX_BACKOFF_S)


_DELTA_RE = re.compile(r"[0-9]+(?:\.[0-9]+)?")


def parse_retry_after(value: Any, *, now: datetime) -> float | None:
    """Seconds to wait from a ``Retry-After`` value: delta-seconds (``"7"``) or an HTTP-date
    (``"Wed, 28 Oct 2026 01:00:07 GMT"``, measured from ``now``; a past date is 0). None when
    absent or unparseable (the caller then backs off exponentially)."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if _DELTA_RE.fullmatch(text):
        return float(text)
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if when is None:  # pragma: no cover - older Pythons returned None
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)  # an HTTP-date is GMT
    return max(0.0, (when - now).total_seconds())


def _header(resp: Any, name: str) -> Any:
    headers = getattr(resp, "headers", None)
    if headers is None:
        return None
    try:
        got = headers.get(name)
        return got if got is not None else headers.get(name.lower())
    except Exception:  # noqa: BLE001 — an odd headers object is "no header"
        return None


def path_class(path: str) -> str:
    """The endpoint class of an allowlisted path, for the 429 log and the per-class counts:
    ``{live|historical}-{listing|candles}``."""
    if path == _CUTOFF_PATH:
        return "historical-cutoff"
    if path == _BATCH_CANDLES:
        return "live-batch-candles"
    where = "historical" if "/historical/" in path else "live"
    what = "candles" if path.endswith("/candlesticks") else "listing"
    return f"{where}-{what}"


def _counts(by_class: dict[str, int]) -> str:
    return ",".join(f"{k}={v}" for k, v in sorted(by_class.items())) or "-"


class BackfillClient:
    """The ONLY way out: :meth:`get` on an allowlisted URL, one at a time, throttled, inside a
    hard request budget, retrying a 429 after a wait (module docstring, TRAFFIC and 429). No
    attribute delegation: no write verb of the inner client is reachable through it."""

    __slots__ = ("__inner", "__gap", "__clock", "__sleep", "__wall", "__log", "__last",
                 "__max_429", "__streak", "__stop_on_auth", "__health", "max_requests",
                 "requests", "http_429", "requests_by_class", "http_429_by_class")  # fmt: skip

    def __init__(
        self,
        inner: Any,
        *,
        throttle_s: float = DEFAULT_THROTTLE_S,
        max_requests: int = DEFAULT_MAX_REQUESTS,
        max_429_retries: int = DEFAULT_MAX_429_RETRIES,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        wall: Callable[[], datetime] = lambda: datetime.now(UTC),
        log: Callable[[str], None] = lambda _msg: None,
        stop_on_auth: bool = False,
        health: Callable[[], None] | None = None,
    ) -> None:
        if throttle_s < MIN_THROTTLE_S:
            raise ValueError(f"throttle_s {throttle_s} is below the {MIN_THROTTLE_S} s floor")
        if not 0 <= max_requests <= MAX_REQUESTS_CEILING:
            raise ValueError(f"max_requests must be in 0..{MAX_REQUESTS_CEILING}")
        if max_429_retries < 1:
            raise ValueError("max_429_retries must be >= 1")
        self.__inner = inner
        self.__gap = throttle_s
        self.__clock = clock
        self.__sleep = sleep
        self.__wall = wall
        self.__log = log
        self.__last: float | None = None
        self.__max_429 = max_429_retries
        self.__streak = 0
        #: A signed run: a 401/403 is :class:`AuthRefused` (a hard stop), never an event error.
        self.__stop_on_auth = stop_on_auth
        #: Called before EVERY GET (a 429 retry included), after the throttle wait and
        #: OUTSIDE the network-error catch: it may wait (yield to a live job) or raise
        #: :class:`PeerUnhealthy`, which stops the run and is never an event error.
        self.__health = health
        self.max_requests = max_requests
        self.requests = 0
        self.http_429 = 0
        #: Per endpoint class (:func:`path_class`): GETs sent, and 429s drawn. The public
        #: limit per endpoint is undocumented; these counts are how a run measures it.
        self.requests_by_class: dict[str, int] = {}
        self.http_429_by_class: dict[str, int] = {}

    @property
    def remaining(self) -> int:
        return self.max_requests - self.requests

    @property
    def gap_s(self) -> float:
        """The current inter-request gap: the throttle, raised after each 429."""
        return self.__gap

    def get(self, url: str) -> tuple[int, Any]:
        """``(status, body)``; ``body`` is the decoded JSON for a 200, else None. A 429 is
        waited out and the same URL asked again (module docstring, 429). Raises
        :class:`ForbiddenRequest` (before any I/O), :class:`BudgetExhausted` (also when a retry
        cannot be paid for), :class:`RateLimited`, or :class:`EventError` (transient) on a
        network error or a 200 whose body is not JSON."""
        guard_url(url)
        path = urlsplit(url).path
        cls = path_class(path)
        while True:
            if self.requests >= self.max_requests:
                raise BudgetExhausted(f"{self.requests} of {self.max_requests} requests spent")
            if self.__last is not None:
                wait = self.__last + self.__gap - self.__clock()
                if wait > 0:
                    self.__sleep(wait)
            if self.__health is not None:
                self.__health()
            self.__last = self.__clock()
            self.requests += 1
            self.requests_by_class[cls] = self.requests_by_class.get(cls, 0) + 1
            try:
                resp = self.__inner.get(url)
            except Exception as exc:  # noqa: BLE001 — a network error is an event outcome
                raise EventError(f"network error: {type(exc).__name__}", transient=True) from exc
            status = getattr(resp, "status_code", None)
            if self.__stop_on_auth and status in (401, 403):
                raise AuthRefused(f"HTTP {status} on {cls}: the key was refused; stopping")
            if status != 429:
                break
            self.http_429 += 1
            self.http_429_by_class[cls] = self.http_429_by_class.get(cls, 0) + 1
            self.__streak += 1
            n = self.__streak
            self.__log(f"HTTP 429 on {cls} ({path}): request {self.requests} since start, "
                       f"{self.requests_by_class[cls]} on {cls}; by class "
                       f"{_counts(self.requests_by_class)}; gap {self.__gap:g}s")  # fmt: skip
            # max_429_retries counts RETRIES: N retries = N+1 consecutive 429s to stop.
            if n > self.__max_429:
                self.__log(f"429 #{n} in a row on {path}: stopping "
                           f"(max_429_retries={self.__max_429})")  # fmt: skip
                raise RateLimited(f"{n} consecutive 429s; last on {url}")
            hinted = parse_retry_after(_header(resp, "Retry-After"), now=self.__wall())
            if hinted is not None and hinted > MAX_BACKOFF_S:
                self.__log(f"429 #{n} on {path}: Retry-After {hinted:g}s exceeds "
                           f"{MAX_BACKOFF_S:g}s; stopping")  # fmt: skip
                raise RateLimited(f"Retry-After {hinted:g}s on {url}")
            wait = hinted if hinted is not None else backoff_s(n)
            self.__gap = max(self.__gap, min(self.__gap * 2, MAX_GAP_S))
            if self.requests >= self.max_requests:
                self.__log(f"429 #{n} on {path}: the budget cannot pay for a retry; "
                           f"gap now {self.__gap:g}s")  # fmt: skip
                raise BudgetExhausted(f"{self.requests} of {self.max_requests} requests "
                                      f"spent (the last one a 429)")  # fmt: skip
            why = "Retry-After" if hinted is not None else "backoff"
            self.__log(f"429 #{n} on {path}: waiting {wait:g}s ({why}), gap now "
                       f"{self.__gap:g}s, then the same request again")  # fmt: skip
            self.__sleep(wait)
        self.__streak = 0  # any non-429 answer ends the streak
        if not isinstance(status, int):
            raise EventError("response carried no status code", transient=True)
        if status != 200:
            return status, None
        try:
            return status, resp.json()
        except Exception as exc:  # noqa: BLE001 — a malformed body is a real answer
            raise EventError(f"undecodable body: {type(exc).__name__}") from exc


# ── decoding ───────────────────────────────────────────────────────────────────────────────


def to_decimal(value: Any) -> Decimal:
    """A venue number as Decimal: a string verbatim, an int exactly, a JSON float through its
    shortest repr (``85999.99`` → ``Decimal("85999.99")``). Anything else raises ValueError."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"not a number: {value!r}")
    try:
        if isinstance(value, float):
            d = Decimal(repr(value))
        elif isinstance(value, (int, str)):
            d = Decimal(value)
        else:
            raise ValueError(f"not a number: {value!r}")
    except InvalidOperation as exc:
        raise ValueError(f"not a number: {value!r}") from exc
    if not d.is_finite():
        raise ValueError(f"not finite: {value!r}")
    return d


_DOLLARS_RE = re.compile(r"[0-9]+(?:\.[0-9]+)?")


def dollars_to_cents_exact(s: str) -> int:
    """Integer cents from a non-negative DOLLAR decimal string (a ``*_dollars`` candle column):
    ``'0.4500'`` → 45, ``'1.0000'`` → 100. Exact via Decimal; raises ValueError on a sub-cent
    remainder (``'0.4550'``: never rounded), a sign, an exponent, whitespace, a non-finite or
    otherwise malformed value, or a non-string."""
    if not isinstance(s, str) or not _DOLLARS_RE.fullmatch(s):
        raise ValueError(f"not a non-negative dollar decimal string: {s!r}")
    cents = Decimal(s) * 100
    if cents != cents.to_integral_value():
        raise ValueError(f"sub-cent dollar value: {s!r}")
    return int(cents)


def _num_str(value: Any) -> str:
    return str(to_decimal(value))


def _iso(value: Any, what: str) -> datetime:
    if not isinstance(value, str):
        raise SchemaDrift(f"{what} is not a string: {value!r}")
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SchemaDrift(f"{what} is not ISO-8601: {value!r}") from exc
    if t.tzinfo is None:
        raise SchemaDrift(f"{what} has no offset: {value!r}")
    return t


_STRIKE_FIELDS = {"between": ("floor_strike", "cap_strike"), "less": ("cap_strike",),
                  "greater": ("floor_strike",)}  # fmt: skip


def validate_market(m: Any, event: str) -> None:
    """Raise :class:`EventError` (unkeyable) or :class:`SchemaDrift` unless ``m`` is a market
    of ``event`` carrying every field the store needs."""
    if not isinstance(m, dict):
        raise SchemaDrift(f"a listed market is not an object: {type(m).__name__}")
    ticker = m.get("ticker")
    if not isinstance(ticker, str) or _event_of_ticker(ticker) != event:
        raise EventError(f"listed market not keyed under the event: ticker {ticker!r}")
    if m.get("event_ticker") != event:
        raise SchemaDrift(f"{ticker}: event_ticker {m.get('event_ticker')!r} != {event}")
    st = m.get("strike_type")
    # isinstance first: a list/dict strike_type is unhashable, and `in` would raise TypeError
    if not isinstance(st, str) or st not in _STRIKE_FIELDS:
        raise SchemaDrift(f"{ticker}: unknown strike_type {st!r}")
    for k in _STRIKE_FIELDS[st]:
        try:
            to_decimal(m.get(k))
        except ValueError as exc:
            raise SchemaDrift(f"{ticker}: {st} market has no numeric {k}: {exc}") from exc
    for k in ("status", "result"):
        if not isinstance(m.get(k), str):
            raise SchemaDrift(f"{ticker}: {k} is not a string: {m.get(k)!r}")
    _iso(m.get("open_time"), f"{ticker}.open_time")
    _iso(m.get("close_time"), f"{ticker}.close_time")


def validate_final_market(m: dict[str, Any]) -> None:
    """The settlement fields every FINALIZED market must carry. ``expiration_value`` may be the
    empty string (old archived events carry it on the YES rung only); otherwise a number."""
    ticker = m["ticker"]
    try:
        if m.get("expiration_value") != "":
            to_decimal(m.get("expiration_value"))
        to_decimal(m.get("settlement_value_dollars"))
    except ValueError as exc:
        raise SchemaDrift(f"{ticker}: finalized without a settlement value: {exc}") from exc
    _iso(m.get("settlement_ts"), f"{ticker}.settlement_ts")


# The two candle schemas: top-level keys, ``yes_bid``/``yes_ask`` sub-keys, ``price`` sub-keys.
_OHLC = ("open", "high", "low", "close")
_PRICE = ("open", "high", "low", "close", "mean", "previous")
_LIVE_TOP = {"end_period_ts": "end_period_ts", "volume_fp": "volume",
             "open_interest_fp": "open_interest"}  # fmt: skip
_HIST_TOP = {"end_period_ts": "end_period_ts", "volume": "volume",
             "open_interest": "open_interest"}  # fmt: skip
_NESTED = ("price", "yes_bid", "yes_ask")


def _sub(source: str, k: str) -> str:
    return f"{k}_dollars" if source == LIVE else k


def _decimal_string(value: Any, what: str, *, nullable: bool = False) -> str | None:
    """The venue's string, verbatim, after checking it is a finite decimal."""
    if value is None and nullable:
        return None
    if not isinstance(value, str):
        raise SchemaDrift(f"{what} is not a decimal string: {value!r}")
    try:
        to_decimal(value)
    except ValueError as exc:
        raise SchemaDrift(f"{what}: {exc}") from exc
    return value


def normalize_candles(
    body: Any, *, ticker: str, source: str, period: int, event: str
) -> list[dict[str, Any]]:
    """One :data:`CANDLE_SCHEMA` row per candle of a live or archive candle response. Raises
    :class:`SchemaDrift` on any key not in that path's schema, a missing required key, a value
    of the wrong type, a response for another ticker, or two candles with one end time."""
    if not isinstance(body, dict) or not isinstance(body.get("candlesticks"), list):
        raise SchemaDrift(f"{ticker}: candle response has no `candlesticks` list")
    extra = set(body) - {"candlesticks", "ticker"}
    if extra:
        raise SchemaDrift(f"{ticker}: unknown candle-response keys {sorted(extra)}")
    if "ticker" in body and body["ticker"] != ticker:
        raise SchemaDrift(f"candle response for {body['ticker']!r}, asked {ticker!r}")
    top = _LIVE_TOP if source == LIVE else _HIST_TOP
    allowed = set(top) | set(_NESTED)
    rows: list[dict[str, Any]] = []
    seen: set[int] = set()
    for c in body["candlesticks"]:
        if not isinstance(c, dict):
            raise SchemaDrift(f"{ticker}: a candle is not an object")
        keys = set(c)
        if keys != allowed:
            raise SchemaDrift(
                f"{ticker} ({source}): candle keys missing {sorted(allowed - keys)} "
                f"unknown {sorted(keys - allowed)}"
            )
        ts = c["end_period_ts"]
        if not isinstance(ts, int) or isinstance(ts, bool):
            raise SchemaDrift(f"{ticker}: end_period_ts is not an integer: {ts!r}")
        if ts in seen:
            raise SchemaDrift(f"{ticker}: two candles end at {ts}")
        seen.add(ts)
        row: dict[str, Any] = {
            "event_ticker": event, "ticker": ticker, "end_period_ts": ts,
            "period_interval": period, "source": source,
        }  # fmt: skip
        for venue_key, ours in top.items():
            if ours != "end_period_ts":
                row[ours] = _decimal_string(c[venue_key], f"{ticker}.{venue_key}")
        for side in ("yes_bid", "yes_ask"):
            sub = c[side]
            want = {_sub(source, k) for k in _OHLC}
            if not isinstance(sub, dict) or set(sub) != want:
                got = sorted(sub) if isinstance(sub, dict) else sub
                raise SchemaDrift(
                    f"{ticker} ({source}): {side} keys {got}, expected {sorted(want)}"
                )
            for k in _OHLC:
                row[f"{side}_{k}_dollars"] = _decimal_string(
                    sub[_sub(source, k)], f"{ticker}.{side}.{k}"
                )
        price = c["price"]
        want_p = {_sub(source, k) for k in _PRICE}
        if not isinstance(price, dict) or not set(price) <= want_p:
            got = sorted(price) if isinstance(price, dict) else price
            raise SchemaDrift(f"{ticker} ({source}): price keys {got} not within {sorted(want_p)}")
        for k in _PRICE:
            row[f"price_{k}_dollars"] = _decimal_string(
                price.get(_sub(source, k)), f"{ticker}.price.{k}", nullable=True
            )
        # The placeholders, judged on the close (module docstring, PLACEHOLDERS).
        row["has_bid"] = Decimal(row["yes_bid_close_dollars"]) != 0
        row["has_ask"] = Decimal(row["yes_ask_close_dollars"]) != 1
        rows.append(row)
    return rows


# ── the rung filter ────────────────────────────────────────────────────────────────────────


def rung_distance(m: dict[str, Any], value: Decimal) -> Decimal:
    """Distance from the settlement scalar to the rung's strike interval (0 inside it)."""
    st = m["strike_type"]
    if st == "between":
        lo, hi = to_decimal(m["floor_strike"]), to_decimal(m["cap_strike"])
        return lo - value if value < lo else (value - hi if value > hi else Decimal(0))
    if st == "less":
        cap = to_decimal(m["cap_strike"])
        return value - cap if value >= cap else Decimal(0)
    if st == "greater":
        floor = to_decimal(m["floor_strike"])
        return floor - value if value <= floor else Decimal(0)
    raise SchemaDrift(f"{m.get('ticker')}: unknown strike_type {st!r}")


def _expiration_values(markets: Sequence[dict[str, Any]]) -> set[Decimal]:
    return {to_decimal(m["expiration_value"]) for m in markets
            if m.get("expiration_value") not in (None, "")}  # fmt: skip


def event_scalar(markets: Sequence[dict[str, Any]]) -> Decimal | None:
    """An event's ``expiration_value`` (the venue's index average, e.g. ``"64936.59"``; the
    ``settlement_value_dollars`` field is the 0/1 payout, not the scalar): the one value its
    markets carry where non-empty, None when none does, drift when two disagree. DESCRIPTIVE
    (``distance_to_settlement``) and the prior's anchor; never THIS event's selection."""
    values = _expiration_values(markets)
    if len(values) > 1:
        raise SchemaDrift(f"markets disagree on expiration_value: {sorted(map(str, values))}")
    return values.pop() if values else None


@dataclass(frozen=True)
class Anchor:
    """Where an event's candle band is centred (module docstring, THE ANCHOR)."""

    event: str | None  # the prior event read, None when no prior was accepted
    value: Decimal | None  # None: no anchor (ANCHOR_NONE); what the band is centred on
    source: str  # ANCHOR_PRIOR_VALUE | ANCHOR_PRIOR_YES | ANCHOR_NONE
    #: The prior YES rung's ``settlement_ts``, VERBATIM (stored as ``anchor_public_ts``): an
    #: audit field only; the hunt's anchor public time is the prior's close +
    #: ``hunt_crypto.ANCHOR_PUBLIC_LAG_S`` (900 s), never this instant.
    public_ts: str | None
    reason: str = ""
    #: ``anchor_value`` as stored: the venue's ``expiration_value`` string VERBATIM (never
    #: re-formatted through Decimal); the midpoint's ``str`` for ``prior_yes_rung``.
    text: str | None = None


def no_anchor(reason: str, event: str | None = None) -> Anchor:
    return Anchor(event, None, ANCHOR_NONE, None, reason)


def _ev(m: dict[str, Any]) -> str:
    """A market's ``expiration_value`` as the venue sent it ('' when absent or null)."""
    v = m.get("expiration_value")
    return "" if v is None else v if isinstance(v, str) else str(v)


def _yes_rung_mid(m: dict[str, Any]) -> Decimal:
    st = m["strike_type"]
    if st == "between":
        return (to_decimal(m["floor_strike"]) + to_decimal(m["cap_strike"])) / 2
    if st == "less":
        return to_decimal(m["cap_strike"])
    if st == "greater":
        return to_decimal(m["floor_strike"])
    raise SchemaDrift(f"{m.get('ticker')}: unknown strike_type {st!r}")


def _is_decimal(value: Any) -> bool:
    """:func:`to_decimal` accepts ``value`` (finite); never raises, so a caller's message (and
    its exception context) carries no value."""
    try:
        to_decimal(value)
    except ValueError:
        return False
    return True


def _is_instant(value: Any) -> bool:
    """``value`` is an ISO-8601 string with an offset (:func:`_iso` accepts it); never raises."""
    if not isinstance(value, str):
        return False
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return t.tzinfo is not None


def validate_prior_markets(prior: str, markets: Sequence[Any]) -> None:
    """The fields a PRIOR's markets (listed, or read from a store) must carry before its
    anchor is read: an object keyed under ``prior``, a known ``strike_type`` with decimal
    strikes, string ``status`` and ``result``, ISO ``open_time``/``close_time``, and an
    ``expiration_value`` that is empty or a FINITE decimal (``NaN`` is not). Raises
    :class:`SchemaDrift` naming the prior, the ticker and the FIELD only, never the offending
    value (module docstring, THE ANCHOR: a prior may be holdout-dated, and an in-process caller
    sees the message). The event then fails as drift and the run goes on."""
    for m in markets:
        if not isinstance(m, dict):
            raise SchemaDrift(f"prior {prior}: a market is not an object")
        t = m.get("ticker")
        if not isinstance(t, str) or _event_of_ticker(t) != prior:
            raise SchemaDrift(f"prior {prior}: a market's ticker is not keyed under the prior")
        if m.get("event_ticker") != prior:
            raise SchemaDrift(f"prior {prior}: {t}.event_ticker does not name the prior")
        st = m.get("strike_type")
        if not isinstance(st, str) or st not in _STRIKE_FIELDS:  # unhashable-safe
            raise SchemaDrift(f"prior {prior}: {t}.strike_type is not a known strike type")
        for k in _STRIKE_FIELDS[st]:
            if not _is_decimal(m.get(k)):
                raise SchemaDrift(f"prior {prior}: {t}.{k} is not a decimal")
        for k in ("status", "result"):
            if not isinstance(m.get(k), str):
                raise SchemaDrift(f"prior {prior}: {t}.{k} is not a string")
        for k in ("open_time", "close_time"):
            if not _is_instant(m.get(k)):
                raise SchemaDrift(f"prior {prior}: {t}.{k} is not an ISO-8601 instant")
        ev = m.get("expiration_value")
        if ev not in (None, "") and not _is_decimal(ev):
            raise SchemaDrift(f"prior {prior}: {t}.expiration_value is not a finite decimal")


def _validate_prior_final(prior: str, markets: Sequence[dict[str, Any]]) -> None:
    """A FINALIZED prior's settlement fields (as :func:`validate_final_market`), value-free:
    ``settlement_value_dollars`` a decimal, ``settlement_ts`` an ISO instant."""
    for m in markets:
        t = m["ticker"]
        if not _is_decimal(m.get("settlement_value_dollars")):
            raise SchemaDrift(f"prior {prior}: {t}.settlement_value_dollars is not a decimal")
        if not _is_instant(m.get("settlement_ts")):
            raise SchemaDrift(f"prior {prior}: {t}.settlement_ts is not an ISO-8601 instant")


def anchor_from_prior(prior: str, markets: Sequence[dict[str, Any]]) -> Anchor:
    """The anchor a FINALIZED prior event gives, its fields VERBATIM (module docstring, THE
    ANCHOR): ``text`` is the YES rung's ``expiration_value`` string exactly as the venue sent
    it when non-empty, else any other market's non-empty one, else the YES rung's midpoint
    (``prior_yes_rung``); ``public_ts`` is the YES rung's ``settlement_ts`` string exactly as
    sent (the value-carrying market's when there is no single YES rung). Raises
    :class:`EventError` (transient) while the prior is not finalized (asked again),
    :class:`SchemaDrift` on a prior that fails :func:`validate_prior_markets` (or
    :func:`_validate_prior_final` once finalized), whose markets disagree on the value, or
    that carries no value and no single YES rung. No message carries a value."""
    validate_prior_markets(prior, markets)
    if partition_verdict(list(markets))[0] == PARTITION_PENDING:
        raise EventError(f"prior event {prior} is not finalized yet", transient=True)
    _validate_prior_final(prior, markets)
    values = _expiration_values(markets)
    if len(values) > 1:
        raise SchemaDrift(f"prior {prior}: markets disagree on expiration_value "
                          f"({len(values)} distinct values)")  # fmt: skip
    yes = [m for m in markets if m.get("result") == "yes"]
    carrying = sorted((m for m in markets if _ev(m) != ""), key=lambda m: str(m.get("ticker")))
    if len(yes) == 1 and _ev(yes[0]) != "":  # the YES rung FIRST
        src, ts_src, source = yes[0], yes[0], ANCHOR_PRIOR_VALUE
        text = _ev(src)
    elif carrying:
        src, source = carrying[0], ANCHOR_PRIOR_VALUE
        ts_src = yes[0] if len(yes) == 1 else src
        text = _ev(src)
    elif len(yes) == 1:
        src = ts_src = yes[0]
        text, source = str(_yes_rung_mid(yes[0])), ANCHOR_PRIOR_YES
    else:  # nothing to centre on, and re-asking a finalized prior cannot change it: drift
        raise SchemaDrift(f"prior {prior}: no market carries an expiration_value and the "
                          f"partition has no single YES rung")  # fmt: skip
    public = ts_src.get("settlement_ts")
    _iso(public, f"prior {prior} {ts_src['ticker']}.settlement_ts")
    return Anchor(prior, to_decimal(text), source, str(public), text=text)


_STRIKE_KEYS = ("ticker", "strike_type", "floor_strike", "cap_strike")
_TYPE_RANK = {"less": 0, "between": 1, "greater": 2}


def _contains(m: dict[str, Any], v: Decimal) -> bool:
    st = m["strike_type"]
    if st == "between":
        return to_decimal(m["floor_strike"]) <= v <= to_decimal(m["cap_strike"])
    if st == "less":
        return v < to_decimal(m["cap_strike"])
    return v > to_decimal(m["floor_strike"])


def strike_order(markets: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rungs by strike position (lower bound; a ``less`` tail by its cap, first among
    equals), ties by ticker. Each returned dict holds the STRIKE fields only."""
    for m in markets:
        if m.get("strike_type") not in _TYPE_RANK:
            raise SchemaDrift(f"{m.get('ticker')}: unknown strike_type {m.get('strike_type')!r}")

    def key(m: dict[str, Any]) -> tuple[Decimal, int, str]:
        bound = m["cap_strike"] if m["strike_type"] == "less" else m["floor_strike"]
        return (to_decimal(bound), _TYPE_RANK[m["strike_type"]], m["ticker"])

    return sorted(({k: m.get(k) for k in _STRIKE_KEYS} for m in markets), key=key)


def select_band(markets: Sequence[dict[str, Any]], anchor: Decimal, band: int) -> set[str]:
    """The tickers whose candles are pulled: the rung containing ``anchor`` (the first in
    strike order when several do; the nearest by :func:`rung_distance` when none does) and
    the ``band`` rungs on each side of it. OUTCOME-BLIND by construction: it reads the strike
    fields alone (:func:`strike_order` drops every other key before anything is compared)."""
    if band < 0:
        raise ValueError("band must be >= 0 (None = the full ladder)")
    order, at = _band_geometry(markets, anchor)
    return set(order[max(0, at - band) : at + band + 1]) if order else set()


def _band_geometry(markets: Sequence[dict[str, Any]], anchor: Decimal) -> tuple[list[str], int]:
    """``(tickers in strike order, index of the anchor's rung)`` (:func:`select_band`'s
    centre); ``([], -1)`` for an empty ladder."""
    ladder = strike_order(markets)
    if not ladder:
        return [], -1
    inside = [i for i, m in enumerate(ladder) if _contains(m, anchor)]
    if inside:
        at = inside[0]
    else:
        at = min(range(len(ladder)), key=lambda i: (rung_distance(ladder[i], anchor), i))
    return [m["ticker"] for m in ladder], at


def held_band(markets: Sequence[dict[str, Any]], anchor: Decimal, held: Collection[str]) -> int:
    """The smallest K whose band (:func:`select_band`) around ``anchor`` contains every ticker
    of ``held`` (0 for an empty set). Raises :class:`ValueError` on a ticker off the ladder."""
    order, at = _band_geometry(markets, anchor)
    pos = {t: i for i, t in enumerate(order)}
    off = [t for t in held if t not in pos]
    if off:
        raise ValueError(f"{len(off)} held tickers are not on the ladder")
    return max((abs(pos[t] - at) for t in held), default=0)


def selection_stamp(markets: Sequence[dict[str, Any]], held: Collection[str],
                    anchor: Anchor | None) -> tuple[str, int | None] | None:  # fmt: skip
    """``(selection_rule, rungs_band)`` the HELD candle set IS (module docstring, THE STAMP):
    ``(all_rungs, None)`` when every rung of the ladder is held; else ``(prior_anchor_band,
    K)`` when the held set EQUALS the band of the smallest K containing it around the stored
    anchor (e2's view: the pulled set is the +-K population); None when it is neither (a hole,
    an empty set, or no anchor to centre a band on)."""
    every = {m["ticker"] for m in markets}
    held = set(held)
    if every and held == every:
        return RULE_ALL, None
    if anchor is None or anchor.value is None or not held or not held <= every:
        return None
    k = held_band(markets, anchor.value, held)
    if select_band(markets, anchor.value, k) != held:
        return None
    return RULE_PRIOR_BAND, k


def stored_target(markets: Sequence[dict[str, Any]], covered: Collection[str],
                  band: int | None) -> set[str]:  # fmt: skip
    """The tickers a stored new-rule event must hold (verified, at the run's period) under
    ``band``, from its STORED anchor (no request; module docstring, THE STAMP): every rung for
    ``band=None``, for an event stored without an anchor looked for, or when every rung is
    already held; none for an event stored with no anchor; else the band of
    ``max(band, K_held)`` (K_held: the smallest band containing what is held), so a narrower
    run never drops held candles and a hole inside the held band is pulled."""
    every = {m["ticker"] for m in markets}
    anchor = stored_anchor(markets)
    covered = set(covered)
    if band is None or anchor is None or (every and covered == every):
        return every
    if anchor.value is None:
        return set()
    k = held_band(markets, anchor.value, covered & every)
    return select_band(markets, anchor.value, max(band, k))


def stored_anchor(rows: Sequence[dict[str, Any]]) -> Anchor | None:
    """The anchor a stored event was selected with; None when none was looked for."""
    if not rows or rows[0].get("anchor_source") is None:
        return None
    r = rows[0]
    text = r.get("anchor_value") or None
    value = Decimal(text) if text else None
    return Anchor(r.get("anchor_event"), value, r["anchor_source"], r.get("anchor_public_ts"),
                  text=text)  # fmt: skip


def is_legacy(rows: Sequence[dict[str, Any]]) -> bool:
    """A stored event selected by the outcome-selected rule (no ``selection_version``, or one
    below :data:`SELECTION_VERSION`)."""
    return any(r.get("selection_version") is None or r["selection_version"] < SELECTION_VERSION
               for r in rows)  # fmt: skip


def stamp_selection(rows: Iterable[dict[str, Any]], *, band: int | None,
                    anchor: Anchor | None) -> None:  # fmt: skip
    """Write the selection metadata (module docstring, STORED SELECTION METADATA) on ``rows``."""
    for r in rows:
        r.update(
            selection_rule=RULE_ALL if band is None else RULE_PRIOR_BAND,
            selection_version=SELECTION_VERSION, rungs_band=band,
            anchor_event=anchor.event if anchor else None,
            anchor_value=_anchor_text(anchor),
            anchor_source=anchor.source if anchor else None,
            # an audit field (the prior's settlement_ts, verbatim), not the hunt's public
            # time (close + hunt_crypto.ANCHOR_PUBLIC_LAG_S): module docstring, THE ANCHOR
            anchor_public_ts=anchor.public_ts if anchor else None,
        )  # fmt: skip


def _anchor_text(anchor: Anchor | None) -> str | None:
    """``anchor_value`` as stored: the verbatim text (``str(value)`` only for an anchor built
    without one)."""
    if anchor is None or anchor.value is None:
        return None
    return anchor.text if anchor.text is not None else str(anchor.value)


# ── the candle range cap ───────────────────────────────────────────────────────────────────


def candle_windows(start_ts: int, end_ts: int, period: int) -> list[tuple[int, int]]:
    """``[start_ts, end_ts]`` as consecutive request windows, each of RANGE
    ``(end - start) / (60 * period) <= CANDLE_RANGE_MAX`` (module docstring, THE CANDLE RANGE
    CAP); consecutive windows share their boundary instant. One window when it already fits."""
    if end_ts < start_ts:
        raise ValueError("end_ts is before start_ts")
    span = CANDLE_RANGE_MAX * 60 * period
    out = [(start_ts, min(start_ts + span, end_ts))]
    while out[-1][1] < end_ts:
        lo = out[-1][1]
        out.append((lo, min(lo + span, end_ts)))
    return out


# ── signed read-only runs (P1; dro 2026-10-29: "Yes, read-only at 4 req/s") ──────────────

#: A signed run's FLOOR: 4 GETs a second (20% of the Basic tier's documented 20 reads a second,
#: the rest left to the live recorders that may share the account's bucket). Never faster.
SIGNED_THROTTLE_S = 0.25
#: A signed run's DEFAULT gap: 1 GET a second. On 2026-10-29 the first signed run at the floor
#: (9,972 GETs in 41 min) overlapped the unsigned capture's hourly run, which drew a 429 on its
#: second GET; the venue's docs do not say whether signed traffic counts against a per-IP
#: limit, so a signed run yields by default (tau).
SIGNED_DEFAULT_GAP_S = 1.0
#: The read budget a signed run requires (/account/limits ``read.refill_rate``, tokens a
#: second): the Basic tier's 200, i.e. 20 default-cost reads a second.
SIGNED_MIN_READ_TOKENS = 200
#: The venue's default endpoint cost; a signed run refuses unless every path it asks is it.
DEFAULT_ENDPOINT_COST = 10
#: The two account reads a signed run makes, at startup only (never through BackfillClient).
_ACCOUNT_PATHS = (f"{_PREFIX}/account/limits", f"{_PREFIX}/account/endpoint_costs")
#: Path prefixes of the venue's cost list KNOWN to be unrelated to market data (none is a path
#: this module asks). A non-default-cost entry that might be a GET refuses a signed run unless
#: its path is plainly under one of these (:func:`unrelated_cost_path`); keep the list tiny.
#: The last three are from the real list, captured 2026-10-29
#: (``tests/unit/scripts/fixtures/crypto_backfill_account_check_2026-10-29.json``).
UNRELATED_COST_PREFIXES = (
    "/portfolio",  # the account's orders, fills, positions and balance
    "/exchange",  # exchange status and schedule
    "/account",  # the account's own API limits and costs
    "/cfbenchmarks",  # CF Benchmarks reference-rate data (cost 50)
    "/communications",  # RFQs and quotes, i.e. block trading (cost 2)
    "/margin",  # margin balance and orders (cost 5)
)


def unrelated_cost_path(path: Any) -> bool:
    """Whether a cost-list ``path`` is plainly under :data:`UNRELATED_COST_PREFIXES`: lowercased,
    its query dropped, an optional ``/trade-api/v2`` prefix dropped, then one of the prefixes on
    a segment boundary. A ``..`` or a non-string is never unrelated (fail closed)."""
    if not isinstance(path, str):
        return False
    p = path.strip().lower().split("?", 1)[0]
    if ".." in p:
        return False
    if p.startswith(_PREFIX):
        p = p[len(_PREFIX) :]
    return any(p == pre or p.startswith(pre + "/") for pre in UNRELATED_COST_PREFIXES)


#: The longest value :class:`GetSigner` will treat as a key FILE path (a POSIX name limit):
#: a PEM is longer, and stat-ing it puts it in the OSError's message (tau's #2749 review).
_KEY_PATH_MAX = 255


def _may_be_key_path(value: str) -> bool:
    """Whether ``value`` may be a key FILE path: never one with a line break, longer than
    :data:`_KEY_PATH_MAX` bytes, or (after leading whitespace or quotes) starting ``-----``,
    so key text is never handed to a filesystem call."""
    if "\n" in value or "\r" in value or value.lstrip(" \t'\"").startswith("-----"):
        return False
    # surrogatepass: a non-UTF-8 env byte arrives as a lone surrogate, and a plain encode()
    # would raise an error whose args hold the whole value (tau's #2749 verify pass)
    return len(value.encode("utf-8", errors="surrogatepass")) <= _KEY_PATH_MAX


def _read_key_file(value: str) -> str | None:
    """The file's text, or None (any OS error, swallowed: its message would name the path)."""
    text = None
    try:
        path = Path(value)
        if path.is_file():
            text = path.read_text()
    except (OSError, ValueError):
        text = None
    return text


class GetSigner:
    """Kalshi's RSA-PSS request headers for GET ONLY (module docstring, SIGNED READ-ONLY
    RUNS). Built here, apart from every trading client: the method is fixed (there is no method
    argument), so nothing this signs can be an order. The key ID and the key are held in
    private slots; ``repr`` and every error name neither."""

    __slots__ = ("__key_id", "__key")

    def __init__(self, key_id: str, private_key: Any) -> None:
        self.__key_id = key_id
        self.__key = private_key

    def __repr__(self) -> str:
        return "GetSigner(<redacted>)"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> GetSigner:
        """From ``KALSHI_KEY_ID`` and ``KALSHI_PRIVATE_KEY`` (a PEM, inline or a file path),
        the existing env. Raises ValueError naming the VARIABLE, never its value."""
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        env = os.environ if env is None else env
        key_id = env.get("KALSHI_KEY_ID", "")
        data = env.get("KALSHI_PRIVATE_KEY", "")
        if not key_id:
            raise ValueError("KALSHI_KEY_ID is not set")
        if not data:
            raise ValueError("KALSHI_PRIVATE_KEY is not set")
        if _may_be_key_path(data):
            text = _read_key_file(data)
            if text is None:
                raise ValueError("KALSHI_PRIVATE_KEY names no readable file")
            data = text
        key = None
        try:
            key = serialization.load_pem_private_key(data.encode(), password=None)
        except Exception:  # noqa: BLE001 — re-raised below, OUTSIDE this block (no context)
            key = None
        if key is None:  # raised here so neither __cause__ nor __context__ carries the key
            raise ValueError("KALSHI_PRIVATE_KEY is not a readable PEM private key")
        if not isinstance(key, rsa.RSAPrivateKey):
            raise ValueError("KALSHI_PRIVATE_KEY is not an RSA private key")
        return cls(key_id, key)

    def headers(self, path: str, timestamp_ms: int | None = None) -> dict[str, str]:
        """The three headers of a GET of ``path`` (no query: the venue signs the path)."""
        import base64

        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding

        ts = str(int(time.time() * 1000) if timestamp_ms is None else timestamp_ms)
        message = f"{ts}GET{path.split('?')[0]}".encode()
        sig = self.__key.sign(
            message,
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
            hashes.SHA256(),
        )
        return {"KALSHI-ACCESS-KEY": self.__key_id, "KALSHI-ACCESS-TIMESTAMP": ts,
                "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode()}  # fmt: skip


def guard_signed_url(url: str) -> str:
    """``url`` iff a signed run may ask it: a market-data GET :func:`guard_url` admits, or one
    of the two account reads exactly (no query). Raises :class:`ForbiddenRequest` otherwise."""
    parts = urlsplit(url)
    if parts.path in _ACCOUNT_PATHS:
        if parts.scheme != "https" or parts.netloc != _HOST or parts.query or parts.fragment:
            raise ForbiddenRequest(url)
        return url
    return guard_url(url)


class SignedGetSession:
    """A signed run's inner client: :meth:`get` ONLY, each URL through
    :func:`guard_signed_url` BEFORE it is signed, then sent with the signer's GET headers. No
    attribute delegation: the wrapped client's other verbs are unreachable. ``gap_s`` is the
    minimum spacing of its signed GETs, never below :data:`SIGNED_THROTTLE_S` (the signed
    determination capture asks 1 s). A context manager too (the capture's ``with``)."""

    __slots__ = ("__inner", "__signer", "__clock", "__sleep", "__last", "__gap")

    def __init__(
        self, inner: Any, signer: GetSigner, *, clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep, gap_s: float = SIGNED_THROTTLE_S,
    ) -> None:  # fmt: skip
        if not gap_s >= SIGNED_THROTTLE_S:  # a NaN refuses too
            raise ValueError(f"gap_s {gap_s} is below the {SIGNED_THROTTLE_S} s signed floor")
        self.__inner = inner
        self.__signer = signer
        self.__clock = clock
        self.__sleep = sleep
        self.__last: float | None = None
        self.__gap = gap_s

    def get(self, url: str) -> Any:
        """Guard, wait until ``gap_s`` after the last signed GET (whoever asked it: the
        account check, :class:`BackfillClient` or the capture), sign, send."""
        guard_signed_url(url)
        if self.__last is not None:
            wait = self.__last + self.__gap - self.__clock()
            if wait > 0:
                self.__sleep(wait)
        self.__last = self.__clock()
        return self.__inner.get(url, headers=self.__signer.headers(urlsplit(url).path))

    def close(self) -> None:
        close = getattr(self.__inner, "close", None)
        if callable(close):
            close()

    def __enter__(self) -> SignedGetSession:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def account_problem(
    session: SignedGetSession,
    *,
    bodies: dict[str, Any] | None = None,
    before: Callable[[], None] | None = None,
) -> str | None:
    """Why a signed run must not start, or None (module docstring, SIGNED READ-ONLY RUNS):
    ``/account/limits`` must read 200 with ``read.refill_rate`` >= :data:`SIGNED_MIN_READ_TOKENS`
    and ``/account/endpoint_costs`` must read 200 with ``default_cost`` ==
    :data:`DEFAULT_ENDPOINT_COST`, and EVERY entry at another cost whose method might be GET
    (GET in any case, ``*``, empty, missing or not a string) must sit under
    :data:`UNRELATED_COST_PREFIXES` (:func:`unrelated_cost_path`): the check never tries to
    recognise our own paths' spellings, it fails closed (tau's #2749 verify pass). A 401/403 is
    :class:`AuthRefused`; a 429 is :class:`AccountRateLimited`. Two GETs, at startup, spaced
    like every signed GET. ``bodies``, when given, receives both 200 bodies (the first signed
    run's capture). ``before`` runs before EACH of the two reads (the backfill's live-job
    watch: it may wait or raise)."""

    def read(path: str) -> tuple[int | None, Any]:
        if before is not None:
            before()
        resp = session.get(f"{BASE_URL}{path.removeprefix(_PREFIX)}")
        status = getattr(resp, "status_code", None)
        if status in (401, 403):
            raise AuthRefused(f"HTTP {status} on {path}: the key was refused")
        if status == 429:
            raise AccountRateLimited(f"{path.removeprefix(_PREFIX)} answered 429")
        body = None
        if status == 200:
            try:
                body = resp.json()
            except ValueError:
                body = None
        if bodies is not None and body is not None:
            bodies[path.removeprefix(_PREFIX)] = body
        return status, body

    status, limits = read(_ACCOUNT_PATHS[0])
    if status != 200 or not isinstance(limits, dict):
        return f"/account/limits answered {status}"
    bucket = limits.get("read")
    rate = bucket.get("refill_rate") if isinstance(bucket, dict) else None
    if type(rate) is not int or rate < SIGNED_MIN_READ_TOKENS:
        return f"/account/limits read.refill_rate {rate!r} < {SIGNED_MIN_READ_TOKENS} tokens/s"
    status, costs = read(_ACCOUNT_PATHS[1])
    if status != 200 or not isinstance(costs, dict):
        return f"/account/endpoint_costs answered {status}"
    default = costs.get("default_cost")
    if type(default) is not int or default != DEFAULT_ENDPOINT_COST:
        return f"/account/endpoint_costs default_cost {default!r} != {DEFAULT_ENDPOINT_COST}"
    listed = costs.get("endpoint_costs")
    if not isinstance(listed, list):
        return "/account/endpoint_costs has no endpoint_costs list"
    for e in listed:
        if not isinstance(e, dict):
            return f"/account/endpoint_costs lists a non-object {e!r}"
        cost, method = e.get("cost"), e.get("method")
        if type(cost) is int and cost == default:
            continue  # at the default: whatever it is, it costs what we budget
        maybe_get = not isinstance(method, str) or method.strip().upper() in ("GET", "*", "")
        if maybe_get and not unrelated_cost_path(e.get("path")):
            return (f"/account/endpoint_costs lists {method!r} {e.get('path')!r} at cost "
                    f"{cost!r}, not the default {DEFAULT_ENDPOINT_COST}, outside "
                    f"{UNRELATED_COST_PREFIXES}: refused (fail closed)")  # fmt: skip
    return None


# ── the store ──────────────────────────────────────────────────────────────────────────────

MARKET_SCHEMA = pa.schema([
    ("series", pa.string()), ("event_ticker", pa.string()), ("ticker", pa.string()),
    ("strike_type", pa.string()), ("floor_strike", pa.string()), ("cap_strike", pa.string()),
    ("result", pa.string()), ("status", pa.string()), ("expiration_value", pa.string()),
    ("settlement_value_dollars", pa.string()), ("settlement_ts", pa.string()),
    ("open_time", pa.string()), ("close_time", pa.string()), ("source", pa.string()),
    ("fetched_at", pa.string()), ("partition_verdict", pa.string()),
    ("distance_to_settlement", pa.string()), ("candles_pulled", pa.bool_()),
    ("candle_skip_reason", pa.string()), ("candle_period", pa.int32()),
    ("candle_source", pa.string()), ("candle_count", pa.int64()), ("raw_json", pa.string()),
    # the selection metadata (module docstring, STORED SELECTION METADATA)
    ("selection_rule", pa.string()), ("selection_version", pa.int32()),
    ("rungs_band", pa.int32()), ("anchor_event", pa.string()), ("anchor_value", pa.string()),
    ("anchor_source", pa.string()), ("anchor_public_ts", pa.string()),
])  # fmt: skip

#: One row per (ticker, end_period_ts). ``*_dollars``: the venue's DOLLAR decimal strings,
#: verbatim and lossless (:func:`dollars_to_cents_exact` converts, refusing sub-cent);
#: ``price_*_dollars`` may be null (no trade in the period). ``volume``/``open_interest``:
#: CONTRACT counts as decimal strings, not dollars. ``has_bid``/``has_ask``: the close is a real
#: quote, not the venue's 0 / 1 placeholder (module docstring, PLACEHOLDERS).
CANDLE_SCHEMA = pa.schema(
    [("event_ticker", pa.string()), ("ticker", pa.string()), ("end_period_ts", pa.int64()),
     ("period_interval", pa.int32()), ("source", pa.string())]
    + [(f"{s}_{k}_dollars", pa.string()) for s in ("yes_bid", "yes_ask") for k in _OHLC]
    + [(f"price_{k}_dollars", pa.string()) for k in _PRICE]
    + [("volume", pa.string()), ("open_interest", pa.string()),
       ("has_bid", pa.bool_()), ("has_ask", pa.bool_())]
)  # fmt: skip


def _atomic_write(table: pa.Table, path: Path) -> None:
    _atomic_replace(path, lambda fh: pq.write_table(table, fh))


def _atomic_replace(path: Path, write: Callable[[Any], None]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            write(fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    dfd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


@dataclass(frozen=True)
class EventState:
    """What the store holds for an event under a filter."""

    markets: list[dict[str, Any]] | None  # the stored ladder, or None
    missing: frozenset[str] = frozenset()  # selected tickers without VERIFIED candles at period
    other_period: frozenset[str] = frozenset()  # verified claims at another period
    covered: frozenset[str] = frozenset()  # verified claims at the period
    #: ``candles_pulled`` claims the candles file does not back (THE INVARIANT).
    unverified: frozenset[str] = frozenset()
    #: Stored under the outcome-selected rule (module docstring, LEGACY EVENTS).
    legacy: bool = False
    #: The stored ``selection_rule``/``rungs_band`` is not what the held candle set IS (module
    #: docstring, THE STAMP): not complete; a run rewrites the stamp (zero requests).
    misstamped: bool = False

    @property
    def stored(self) -> bool:
        return self.markets is not None

    @property
    def complete(self) -> bool:
        return (self.stored and not self.legacy and not self.missing and not self.unverified
                and not self.misstamped)  # fmt: skip


class BackfillStore:
    """The parquet files under ``root`` (module docstring, THE STORE). With a ``split`` it is
    one ROOT of it (``role`` ``"train"`` or ``"holdout"``) and every write is GUARDED: an event
    whose ET date does not route to ``role`` raises :class:`MisroutedWrite` before any byte is
    written (module docstring, THE SPLIT). ``writes`` counts the files it wrote."""

    def __init__(self, root: Path, *, split: CryptoSplit | None = None,
                 role: str | None = None) -> None:  # fmt: skip
        if (split is None) != (role is None) or role not in (None, ROUTE_TRAIN, ROUTE_HOLDOUT):
            raise ValueError("a split store needs both split and role ('train' or 'holdout')")
        self.root = Path(root)
        self.split = split
        self.role = role
        self.writes = 0

    def store_for(self, event: str) -> BackfillStore | None:
        """Where ``event``'s ladder is stored: this store (a store is its own one-root router;
        :class:`Router` routes by the split)."""
        return self

    def _guard(self, event: str) -> None:
        split = self.split
        if split is None:
            return
        d = event_et_date(event)
        try:
            route = split.route(d)
        except CryptoSplitError as exc:
            raise MisroutedWrite(f"{event}: {exc}") from exc
        if self.role == ROUTE_TRAIN and route == ROUTE_TRAIN:
            return
        if (
            self.role == ROUTE_HOLDOUT
            and route == ROUTE_HOLDOUT
            and (d not in split.excluded_holdout_days)
        ):
            return
        raise MisroutedWrite(f"{event} (ET date {d}, route {route}"
                             f"{', an excluded day' if d in split.excluded_holdout_days else ''})"
                             f" may not be written under the {self.role} root")  # fmt: skip

    def markets_path(self, event: str) -> Path:
        return self.root / "markets" / series_of(event) / f"{event}.parquet"

    def candles_path(self, event: str) -> Path:
        return self.root / "candles" / series_of(event) / f"{event}.parquet"

    def read_markets(self, event: str) -> list[dict[str, Any]] | None:
        """The stored ladder, every :data:`MARKET_SCHEMA` column present (a file written before
        a column existed reads it as null: a pre-v2 file reads ``selection_version`` null)."""
        p = self.markets_path(event)
        if not p.exists():
            return None
        rows: list[dict[str, Any]] = pq.read_table(p).to_pylist()
        for r in rows:
            for name in MARKET_SCHEMA.names:
                r.setdefault(name, None)
        return rows

    def read_candles(self, event: str) -> list[dict[str, Any]]:
        p = self.candles_path(event)
        return pq.read_table(p).to_pylist() if p.exists() else []

    def write_markets(self, event: str, rows: list[dict[str, Any]]) -> None:
        self._guard(event)
        _atomic_write(pa.Table.from_pylist(rows, schema=MARKET_SCHEMA), self.markets_path(event))
        self.writes += 1

    def write_candles(self, event: str, rows: list[dict[str, Any]]) -> None:
        self._guard(event)
        _atomic_write(pa.Table.from_pylist(rows, schema=CANDLE_SCHEMA), self.candles_path(event))
        self.writes += 1

    def candle_counts(self, event: str) -> Counter[tuple[str, int]]:
        """Rows of the candles file per ``(ticker, period_interval)``."""
        p = self.candles_path(event)
        if not p.exists():
            return Counter()
        t = pq.read_table(p, columns=["ticker", "period_interval"])
        return Counter(zip(t.column("ticker").to_pylist(), t.column("period_interval").to_pylist(),
                           strict=True))  # fmt: skip

    def state(self, event: str, *, band: int | None, period: int) -> EventState:
        """What the store holds for ``event`` under the filter. Both files must exist, and every
        ``candles_pulled`` claim is CHECKED against the candles file (module docstring, THE
        INVARIANT): a claim holds iff the file has exactly ``candle_count`` rows for
        ``(ticker, candle_period)``. Complete iff the event is not LEGACY, every claim holds and
        every market selected from the STORED anchor has a holding claim at ``period``."""
        markets = self.read_markets(event)
        if markets is None or not self.candles_path(event).exists():
            return EventState(None)
        if is_legacy(markets):
            return EventState(markets, legacy=True)
        counts = self.candle_counts(event)
        covered: set[str] = set()
        other: set[str] = set()
        unverified: set[str] = set()
        for m in markets:
            if not m["candles_pulled"]:
                continue
            claim = m["candle_period"]
            n = m["candle_count"]
            if claim is None or n is None or counts[(m["ticker"], claim)] != n:
                unverified.add(m["ticker"])
            elif claim == period:
                covered.add(m["ticker"])
            else:
                other.add(m["ticker"])
        missing = stored_target(markets, covered, band) - covered
        anchor = stored_anchor(markets)
        misstamped = False
        if not missing and not (anchor is not None and anchor.value is None):
            # the stamp must be what the held set IS (an event stored with no anchor holds
            # no candles and keeps the band it was asked with)
            want = selection_stamp(markets, covered, anchor)
            have = {(m["selection_rule"], m["rungs_band"]) for m in markets}
            misstamped = want is None or have != {want}
        return EventState(markets, frozenset(missing), frozenset(other), frozenset(covered),
                          frozenset(unverified), misstamped=misstamped)  # fmt: skip


class EventsLog:
    """``events.jsonl``: one JSON object per line, append-only; a torn LAST line is ignored on
    read and dropped before the next append; a damaged line elsewhere is :class:`CorruptLog`."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def _scan(self, data: bytes) -> tuple[list[dict[str, Any]], int]:
        out: list[dict[str, Any]] = []
        pos = 0
        while pos < len(data):
            nl = data.find(b"\n", pos)
            if nl < 0:
                break
            try:
                rec = json.loads(data[pos:nl].decode())
            except (ValueError, UnicodeDecodeError):
                rec = None
            if not isinstance(rec, dict) or not isinstance(rec.get("event"), str):
                if nl + 1 == len(data):
                    break
                raise CorruptLog(f"{self.path}: line {len(out) + 1} is not a record")
            out.append(rec)
            pos = nl + 1
        return out, pos

    def read(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        return self._scan(self.path.read_bytes())[0]

    def terminal(self) -> set[str]:
        """Events whose last logged outcome is ``unlisted``."""
        last: dict[str, str] = {}
        for rec in self.read():
            last[rec["event"]] = str(rec.get("outcome"))
        return {e for e, o in last.items() if o == OUT_UNLISTED}

    def append(self, event: str, outcome: str, reason: str = "") -> None:
        rec = {"at": datetime.now(UTC).isoformat(), "event": event, "outcome": outcome,
               "reason": reason}  # fmt: skip
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a+b") as fh:
            fh.seek(0)
            _, end = self._scan(fh.read())
            fh.truncate(end)
            fh.write((json.dumps(rec, sort_keys=True) + "\n").encode())
            fh.flush()
            os.fsync(fh.fileno())


# ── the split: two roots, one router ───────────────────────────────────────────────────────

EVENTS_LOG_NAME = "events.jsonl"


class Router:
    """Which root an event belongs to (module docstring, THE SPLIT). Without a ``split`` every
    event is TRAIN and lives in ``train`` (the pre-split behaviour, and the unit tests'). With
    one: an event routes by its close's ET date (:func:`event_et_date`) to ``train`` or
    ``holdout`` (each with its own events log); an excluded day routes to NEITHER
    (:data:`ROUTE_EXCLUDED`); a forward date routes :data:`ROUTE_FORWARD` (no store: a run
    refuses it); a date before ``train_start`` raises :class:`CryptoSplitError`."""

    def __init__(self, train: BackfillStore, train_log: EventsLog, *,
                 split: CryptoSplit | None = None, holdout: BackfillStore | None = None,
                 holdout_log: EventsLog | None = None) -> None:  # fmt: skip
        if split is not None:
            if holdout is None or holdout_log is None:
                raise ValueError("a split router needs the holdout store and its events log")
            if train.split is not split or holdout.split is not split:
                raise ValueError("both stores must be guarded by the router's split")
            if train.role != ROUTE_TRAIN or holdout.role != ROUTE_HOLDOUT:
                raise ValueError("the stores' roles must be train and holdout")
            if train.root.resolve() == holdout.root.resolve() or (
                train_log.path.resolve() == holdout_log.path.resolve()
            ):
                raise ValueError("the train and holdout roots (and logs) must differ")
        elif holdout is not None or holdout_log is not None:
            raise ValueError("a holdout store needs a split")
        self.split = split
        self.train = train
        self.train_log = train_log
        self.holdout = holdout
        self.holdout_log = holdout_log

    def kind(self, event: str) -> str:
        """:data:`ROUTE_TRAIN`, :data:`ROUTE_HOLDOUT`, :data:`ROUTE_EXCLUDED` or
        :data:`ROUTE_FORWARD`; raises :class:`CryptoSplitError` before ``train_start``."""
        if self.split is None:
            return ROUTE_TRAIN
        d = event_et_date(event)
        route = self.split.route(d)
        if route == ROUTE_HOLDOUT and d in self.split.excluded_holdout_days:
            return ROUTE_EXCLUDED
        return route

    def withheld(self, event: str) -> bool:
        """True for an event whose details never leave the process (NO LEAK): holdout-dated,
        excluded days included."""
        try:
            return self.kind(event) in (ROUTE_HOLDOUT, ROUTE_EXCLUDED)
        except CryptoSplitError:
            return False

    def store_for(self, event: str) -> BackfillStore | None:
        """The store ``event``'s date routes to; None for an excluded, forward or pre-split
        date (such a prior is listed, never read from a store)."""
        try:
            kind = self.kind(event)
        except CryptoSplitError:
            return None
        if kind == ROUTE_TRAIN:
            return self.train
        return self.holdout if kind == ROUTE_HOLDOUT else None

    def log_for(self, event: str) -> EventsLog:
        """The events log of ``event``'s root (the holdout's for an excluded day)."""
        if self.holdout_log is not None and self.withheld(event):
            return self.holdout_log
        return self.train_log

    def logs(self) -> list[EventsLog]:
        return [self.train_log] + ([self.holdout_log] if self.holdout_log is not None else [])

    def terminal(self) -> set[str]:
        out: set[str] = set()
        for log in self.logs():
            out |= log.terminal()
        return out


def open_router(split: CryptoSplit, data_base: Path) -> Router:
    """The guarded TRAIN and HOLDOUT stores (``data_base`` joined to the split's relative
    roots), each with its own ``events.jsonl``."""
    base = Path(data_base)
    train = BackfillStore(base / split.train_root, split=split, role=ROUTE_TRAIN)
    holdout = BackfillStore(base / split.holdout_root, split=split, role=ROUTE_HOLDOUT)
    return Router(train, EventsLog(train.root / EVENTS_LOG_NAME), split=split, holdout=holdout,
                  holdout_log=EventsLog(holdout.root / EVENTS_LOG_NAME))  # fmt: skip


def _as_router(store: BackfillStore | None, log: EventsLog | None,
               router: Router | None) -> Router:  # fmt: skip
    if router is not None:
        if store is not None or log is not None:
            raise ValueError("pass a router or a store and a log, not both")
        return router
    if store is None or log is None:
        raise ValueError("a store and a log (or a router) are required")
    return Router(store, log)


class LogGate:
    """The one free-text path out of a run (the client's 429 lines, the chunk lines). While
    ``withhold`` is set (a holdout event is being processed) every market ticker in a line is
    cut to its event (``KXBTC-26JUL1617-B64875`` -> ``KXBTC-26JUL1617-*``), so no rung, the
    YES rung included, is named (module docstring, NO LEAK)."""

    def __init__(self, sink: Callable[[str], None]) -> None:
        self.sink = sink
        self.withhold = False

    def __call__(self, msg: str) -> None:
        self.sink(_TICKER_RE.sub(r"\1-*", msg) if self.withhold else msg)


# ── the holdout manifest ───────────────────────────────────────────────────────────────────


def close_ts_iso(event: str) -> str:
    """The event's close as ISO-8601 UTC with a ``Z`` (from the ticker)."""
    return event_close_utc(event).strftime("%Y-%m-%dT%H:%M:%SZ")


def manifest_text(store: BackfillStore) -> tuple[str, int]:
    """``(text, files)``: one :func:`~sibyl.research.hunt_crypto_split.manifest_line` per
    parquet file under ``store``'s ``markets/`` and ``candles/`` (temp files excluded), path
    RELATIVE to the root, sorted by path, ``event_ticker`` read from the file (it must agree
    with the file name), ``close_ts`` the event's close. Round-trips through
    :func:`~sibyl.research.hunt_crypto_split.parse_manifest` before it is returned."""
    entries: list[tuple[str, str]] = []
    for sub in ("markets", "candles"):
        base = store.root / sub
        if not base.is_dir():
            continue
        for p in base.rglob("*.parquet"):
            if p.name.startswith(".") or not p.is_file():
                continue
            rel = p.relative_to(store.root).as_posix()
            event = p.stem
            if not _EVENT_RE.fullmatch(event):
                raise ValueError(f"{rel}: not an event file")
            data = p.read_bytes()
            named = set(pq.read_table(pa.BufferReader(data), columns=["event_ticker"])
                        .column("event_ticker").to_pylist())  # fmt: skip
            if named - {event}:
                raise ValueError(f"{rel}: holds rows of another event")
            entries.append((rel, manifest_line(rel, data, event, close_ts_iso(event))))
    entries.sort()
    text = "".join(line + "\n" for _, line in entries)
    parse_manifest(text)
    return text, len(entries)


def write_manifest(store: BackfillStore) -> tuple[Path, str, int]:
    """(Re)write the HOLDOUT root's manifest atomically: ``(path, sha256 of its bytes,
    files)``. Only a store that is the split's holdout root has one."""
    split = store.split
    if split is None or store.role != ROUTE_HOLDOUT:
        raise ValueError("only the holdout store has a manifest")
    text, n = manifest_text(store)
    data = text.encode()
    path = store.root / split.holdout_manifest
    _atomic_replace(path, lambda fh: fh.write(data))
    return path, hashlib.sha256(data).hexdigest(), n


@dataclass(frozen=True)
class ManifestState:
    """What :func:`regenerate_manifest` left on disk."""

    path: Path
    sha256: str
    files: int
    changed: bool  # the bytes on disk were stale or missing and were rewritten


def regenerate_manifest(store: BackfillStore) -> ManifestState | None:
    """The manifest as a PURE FUNCTION of the holdout root's contents (module docstring, THE
    MANIFEST): rescan the root and atomically rewrite the manifest when its bytes differ (a
    stale one from an earlier broken run included). An empty-but-existing root gets an empty
    manifest; a MISSING root gets none and no directory is created (None)."""
    split = store.split
    if split is None or store.role != ROUTE_HOLDOUT:
        raise ValueError("only the holdout store has a manifest")
    if not store.root.is_dir():
        return None
    text, n = manifest_text(store)
    data = text.encode()
    path = store.root / split.holdout_manifest
    changed = not path.is_file() or path.read_bytes() != data
    if changed:
        _atomic_replace(path, lambda fh: fh.write(data))
    return ManifestState(path, hashlib.sha256(data).hexdigest(), n, changed)


# ── the startup check (zero requests) ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class StartupFindings:
    """What :func:`startup_check` found (module docstring, THE STARTUP CHECK). Holdout
    findings are counts and dates only."""

    train_forward: tuple[Path, ...] = ()  # TRAIN-root files dated on/after holdout_start
    train_legacy: int = 0  # TRAIN-root markets files of the outcome-selected rule
    holdout_outside: tuple[tuple[date, int], ...] = ()  # (date, files) outside / excluded

    @property
    def refused(self) -> bool:
        return bool(self.train_forward or self.holdout_outside)


def _event_files(root: Path, subs: Iterable[str] = ("markets", "candles")
                 ) -> Iterable[tuple[Path, str]]:  # fmt: skip
    """``(path, event)`` for each event-named parquet file under ``root``'s ``subs`` (temp
    and other files skipped)."""
    for sub in subs:
        base = root / sub
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*.parquet")):
            if p.name.startswith(".") or not p.is_file() or not _EVENT_RE.fullmatch(p.stem):
                continue
            yield p, p.stem


def _file_is_legacy(path: Path) -> bool:
    """A markets file of the outcome-selected rule (:func:`is_legacy`), read from its
    ``selection_version`` column alone (absent: written before the rule)."""
    pf = pq.ParquetFile(path)
    if "selection_version" not in pf.schema_arrow.names:
        return True
    col = pf.read(columns=["selection_version"]).column("selection_version").to_pylist()
    return is_legacy([{"selection_version": v} for v in col])


def startup_check(router: Router) -> StartupFindings:
    """Scan both roots BEFORE any GET (module docstring, THE STARTUP CHECK): TRAIN-root files
    dated (by the event's close ET date) on or after ``holdout_start``, TRAIN-root LEGACY
    markets files, and HOLDOUT-root files dated outside ``[holdout_start, holdout_end]`` or on
    an excluded day. Reads names and the ``selection_version`` column only. Without a split
    nothing is checked."""
    split = router.split
    if split is None:
        return StartupFindings()
    forward = tuple(p for p, e in _event_files(router.train.root)
                    if event_et_date(e) >= split.holdout_start)  # fmt: skip
    legacy = sum(_file_is_legacy(p) for p, _ in _event_files(router.train.root, ("markets",)))
    outside: Counter[date] = Counter()
    if router.holdout is not None:
        for _, e in _event_files(router.holdout.root):
            d = event_et_date(e)
            if not split.in_holdout(d) or d in split.excluded_holdout_days:
                outside[d] += 1
    return StartupFindings(forward, legacy, tuple(sorted(outside.items())))


# ── one event ──────────────────────────────────────────────────────────────────────────────


def fetch_listing(client: BackfillClient, source: str, event: str) -> list[Any]:
    """Every market of ``event`` on one path, following ``cursor``, at most :data:`MAX_PAGES`."""
    markets: list[Any] = []
    cursor: str | None = None
    for _ in range(MAX_PAGES):
        status, body = client.get(listing_url(source, event, cursor))
        if status != 200:
            raise EventError(f"{source} listing HTTP {status}", transient=status >= 500)
        page = body.get("markets") if isinstance(body, dict) else None
        nxt = body.get("cursor") if isinstance(body, dict) else None
        if not isinstance(page, list) or not (nxt is None or isinstance(nxt, str)):
            raise SchemaDrift(f"{source} listing has no `markets` list or a non-string cursor")
        markets.extend(page)
        if not page or not nxt:
            return markets
        cursor = nxt
    raise EventError(f"{source} listing truncated: cursor still open after {MAX_PAGES} pages")


def fetch_cutoff(client: BackfillClient) -> datetime | None:
    """The venue's ``market_settled_ts`` (GET /historical/cutoff): markets settled before it
    are archive-only. None when it cannot be read whole (any status but 200, no such field,
    not an aware instant): the run then lists live first, as before the cutoff existed."""
    status, body = client.get(cutoff_url())
    if status != 200 or not isinstance(body, dict):
        return None
    try:
        return _iso(body.get("market_settled_ts"), "cutoff.market_settled_ts")
    except SchemaDrift:
        return None


def listing_order(event: str, cutoff: datetime | None) -> tuple[str, str]:
    """Which listing to ask first: the archive when ``event`` closed at least
    :data:`CUTOFF_MARGIN` before ``cutoff`` (it settled before it, so live has it no more),
    else live. Only the ORDER: :func:`list_event` always asks the other on an empty answer,
    so a cutoff wrong in either direction costs a request, never an event."""
    if cutoff is not None and event_close_utc(event) + CUTOFF_MARGIN <= cutoff:
        return HISTORICAL, LIVE
    return LIVE, HISTORICAL


def list_event(
    client: BackfillClient, event: str, cutoff: datetime | None
) -> tuple[str, list[Any]]:
    """``(source, markets)`` of ``event``: the first path :func:`listing_order` names, the
    other when that one lists nothing. ``(…, [])`` when neither does."""
    first, second = listing_order(event, cutoff)
    listed = fetch_listing(client, first, event)
    if listed:
        return first, listed
    return second, fetch_listing(client, second, event)


class Stores(Protocol):
    """Where a prior's stored ladder is looked for: a :class:`BackfillStore` (itself) or a
    :class:`Router` (the root the prior's date routes to; None: list it)."""

    def store_for(self, event: str) -> BackfillStore | None: ...


def _stored(stores: Stores, event: str) -> BackfillStore | None:
    s = stores.store_for(event)
    return s if s is not None and s.markets_path(event).exists() else None


def prior_cost(
    event: str,
    store: Stores,
    *,
    terminal: Collection[str] = (),
    free: Collection[str] = (),
) -> int:
    """The listing GETs to find ``event``'s anchor, an ESTIMATE made before any listing from
    :func:`expected_prior` (the listed open may name another prior): :data:`PRIOR_RESERVE`
    (one prior's every listing page), or 0 when that prior is known without a GET (stored in
    the root its date routes to, ``store`` a store or a :class:`Router`; in ``free``: already
    listed this run) or known unlisted (``terminal``)."""
    prior = expected_prior(event)
    if prior in free or prior in terminal or _stored(store, prior) is not None:
        return 0
    return PRIOR_RESERVE


class PriorResolver:
    """Finds an event's anchor (module docstring, THE ANCHOR): the store first (zero GETs),
    then the listings. It keeps the listings it asked (bounded) so a prior's own turn later in
    the run reuses its listing, and records the priors neither listing has (``unlisted``,
    drained into the events log by the run)."""

    CACHE = 256

    def __init__(
        self, client: BackfillClient, store: Stores, *, terminal: set[str] | None = None,
        cutoff: datetime | None = None,
    ) -> None:  # fmt: skip
        self.client = client
        self.store = store
        #: the venue's cutoff (:func:`fetch_cutoff`); None lists live first (as before)
        self.cutoff = cutoff
        self.terminal = terminal if terminal is not None else set()
        self.listings: dict[str, tuple[str, list[Any]]] = {}
        self.unlisted: list[str] = []

    def cost(self, event: str) -> int:
        return prior_cost(event, self.store, terminal=self.terminal, free=self.listings)

    def take(self, event: str) -> tuple[str, list[Any]] | None:
        """``(source, markets)`` of a listing asked earlier this run, or None."""
        return self.listings.pop(event, None)

    def _listing(self, event: str) -> tuple[str, list[Any]] | None:
        if event in self.listings:
            return self.listings[event]
        source, listed = list_event(self.client, event, self.cutoff)
        if not listed:
            return None
        while len(self.listings) >= self.CACHE:
            self.listings.pop(next(iter(self.listings)))
        self.listings[event] = (source, listed)
        return source, listed

    def resolve(self, event: str, open_utc: datetime) -> Anchor:
        """The anchor of ``event`` (open at ``open_utc``, read off its own listing): the prior
        is the same-series event closing at that instant (:func:`prior_event`), ACCEPTED only
        when its ladder closes there exactly. Unlisted -> no anchor (``prior_not_listed``);
        another close -> no anchor (``prior_close_mismatch``). Raises what a listing raises,
        and :class:`EventError`/:class:`SchemaDrift` from the prior's markets
        (:func:`validate_prior_markets`, listed or stored; markets that disagree on
        ``close_time`` are drift). No message carries a value of the prior."""
        prior = prior_event(event, open_utc)
        at = open_utc.astimezone(UTC).isoformat()
        if prior == event:
            return no_anchor(f"{PRIOR_CLOSE_MISMATCH}: the open {at} names {event} itself")
        # the root the prior's date routes to; an excluded-day or pre-split prior has no
        # store and is listed (an in-process read; never logged with a value)
        where = self.store.store_for(prior)
        rows: Sequence[dict[str, Any]] | None = (
            where.read_markets(prior) if where is not None else None
        )
        if rows is None and prior not in self.terminal:
            got = self._listing(prior)
            if got is None:
                self.terminal.add(prior)
                self.unlisted.append(prior)
            else:
                rows = got[1]
        if rows is None:
            return no_anchor(f"{PRIOR_NOT_LISTED}: {prior} (closing at {at}) is listed nowhere")
        # listed or stored, the prior is checked before a field of it is read; a bad one is
        # drift naming the field, never its value (THE ANCHOR)
        validate_prior_markets(prior, rows)
        closes = {_iso(m.get("close_time"), f"{m.get('ticker')}.close_time") for m in rows}
        if len(closes) != 1:
            raise SchemaDrift(f"prior {prior}: markets disagree on close_time "
                              f"({len(closes)} distinct instants)")  # fmt: skip
        close = closes.pop()
        if close != open_utc:
            closed = close.astimezone(UTC).isoformat()
            return no_anchor(f"{PRIOR_CLOSE_MISMATCH}: {prior} closes {closed}, "
                             f"not at the open {at}")  # fmt: skip
        return anchor_from_prior(prior, rows)


def _event_window(rows: Iterable[dict[str, Any]]) -> tuple[int, int]:
    rows = list(rows)
    return (min(_epoch(r["open_time"], "open_time") for r in rows),
            max(_epoch(r["close_time"], "close_time") for r in rows))  # fmt: skip


def _windows(rows: Sequence[dict[str, Any]], period: int) -> int:
    return len(candle_windows(*_event_window(rows), period)) if rows else 1


def candle_reserve(rows: Iterable[dict[str, Any]], windows: int = 1) -> int:
    """The worst-case candle GETs for ``rows``: per request window, 2 for a live-listed market
    (the live path, then the archive on its 404, :func:`pull_candles`), 1 for an archive-listed
    one."""
    return windows * sum(2 if r["source"] == LIVE else 1 for r in rows)


def event_reserve(
    series: str,
    state: EventState,
    band: int | None,
    *,
    period: int = DEFAULT_PERIOD,
    prior: int = 0,
    listing: int = LISTING_RESERVE,
    batch: bool = False,
) -> int:
    """The worst-case GETs to finish an event (with ``batch``: plus a live batch GET per
    candidate rung, the bound on :func:`batch_groups` before the listing names the sources).
    A stored new-rule event: its missing candles (:func:`candle_reserve`, the anchor is
    stored). A LEGACY event being reselected: ``prior``
    (its anchor's listings) plus two candle requests per window per rung the band can select.
    An unstored event: ``listing`` (every listing page; 0 when this run already holds it),
    ``prior``, and two candle requests per window (an event's life is at most
    :data:`MAX_EVENT_LIFE`) per market the filter can select."""
    if state.stored and not state.legacy:
        rows = state.markets or []
        missing = [r for r in rows if r["ticker"] in state.missing]
        return candle_reserve(missing, _windows(rows, period)) + (len(missing) if batch else 0)
    if state.stored:
        rows = state.markets or []
        n = len(rows) if band is None else min(2 * band + 1, len(rows))
        return prior + 2 * n * _windows(rows, period) + (n if batch else 0)
    windows = len(candle_windows(0, int(MAX_EVENT_LIFE.total_seconds()), period))
    candles = 2 * band + 1 if band is not None else MARKETS_PER_EVENT[series]
    return listing + prior + 2 * candles * windows + (candles if batch else 0)


def _epoch(value: Any, what: str) -> int:
    return int(_iso(value, what).timestamp())


def _market_row(m: dict[str, Any], *, event: str, source: str, fetched_at: str,
                verdict: str, value: Decimal | None) -> dict[str, Any]:  # fmt: skip
    def opt(k: str) -> str | None:
        return _num_str(m[k]) if m.get(k) is not None else None

    ev = m.get("expiration_value")
    return {
        "series": series_of(event), "event_ticker": event, "ticker": m["ticker"],
        "strike_type": m["strike_type"], "floor_strike": opt("floor_strike"),
        "cap_strike": opt("cap_strike"), "result": m["result"], "status": m["status"],
        "expiration_value": None if ev is None else str(ev),
        "settlement_value_dollars": str(m["settlement_value_dollars"]),
        "settlement_ts": m["settlement_ts"], "open_time": m["open_time"],
        "close_time": m["close_time"], "source": source, "fetched_at": fetched_at,
        "partition_verdict": verdict,
        # DESCRIPTIVE: this event's own scalar; nothing selects on it
        "distance_to_settlement": None if value is None else str(rung_distance(m, value)),
        "candles_pulled": False, "candle_skip_reason": SKIP_OUTSIDE_BAND,
        "candle_period": None, "candle_source": None, "candle_count": None,
        "raw_json": json.dumps(m, sort_keys=True, separators=(",", ":")),
        "selection_rule": None, "selection_version": None, "rungs_band": None,
        "anchor_event": None, "anchor_value": None, "anchor_source": None,
        "anchor_public_ts": None,
    }  # fmt: skip


def pull_candles(
    client: BackfillClient, row: dict[str, Any], *, start_ts: int, end_ts: int, period: int
) -> tuple[str, list[dict[str, Any]]]:
    """``(source, rows)`` for one market over :func:`candle_windows` (one request per window):
    the archive directly for an archive-listed market; live first for a live-listed one, then
    the archive on a live 404. A row two windows both return (their shared boundary) is kept
    once; two DIFFERENT rows at one end time are :class:`SchemaDrift`."""
    ticker, event = row["ticker"], row["event_ticker"]
    sources = (LIVE, HISTORICAL) if row["source"] == LIVE else (HISTORICAL,)
    windows = candle_windows(start_ts, end_ts, period)
    for source in sources:
        got: dict[int, dict[str, Any]] = {}
        missing = False
        for lo, hi in windows:
            url = candles_url(source, ticker, start_ts=lo, end_ts=hi, period=period)
            status, body = client.get(url)
            if status == 404 and source == LIVE:
                missing = True
                break
            if status != 200:
                raise EventError(f"{ticker}: {source} candles HTTP {status}",
                                 transient=status >= 500)  # fmt: skip
            for c in normalize_candles(body, ticker=ticker, source=source, period=period,
                                       event=event):  # fmt: skip
                ts = c["end_period_ts"]
                if ts in got and got[ts] != c:
                    raise SchemaDrift(f"{ticker}: two different candles end at {ts}")
                got.setdefault(ts, c)
        if not missing:
            return source, [got[t] for t in sorted(got)]
    raise EventError(f"{ticker}: no candles on either path (live 404, archive 404)")


def pull_live_batch(
    client: BackfillClient, tickers: Sequence[str], *, event: str, start_ts: int, end_ts: int,
    period: int,
) -> dict[str, list[dict[str, Any]]]:  # fmt: skip
    """Live candles of ``tickers`` (all of ``event``, one window) by the venue's batch GET, in
    groups of :data:`BATCH_MAX_TICKERS` within :data:`BATCH_MAX_CANDLES`: ``{ticker: rows}``,
    each ticker's entry through :func:`normalize_candles` exactly as a single-market live
    response (so a row is the per-market path's row). A ticker the batch did not return, or a
    group answered other than 200, or an entry with no candle, is ABSENT (the caller pulls it
    per market). A ticker returned twice, one not asked, or any other shape is
    :class:`SchemaDrift`; the caller then pulls the whole event per market and counts it.
    Pinned to a REAL batch response (the probe fixture's ``live_batch``, 2026-10-29)."""
    size = batch_group_size(start_ts, end_ts, period)
    out: dict[str, list[dict[str, Any]]] = {}
    ordered = sorted(tickers)
    for i in range(0, len(ordered), size):
        group = ordered[i : i + size]
        status, body = client.get(
            batch_candles_url(group, start_ts=start_ts, end_ts=end_ts, period=period)
        )
        if status != 200:
            continue  # the per-market path asks these, live then the archive
        entries = body.get("markets") if isinstance(body, dict) else None
        if not isinstance(entries, list) or set(body) != {"markets"}:
            raise SchemaDrift(f"{event}: batch candle response is not {{markets: [...]}}")
        for e in entries:
            if not isinstance(e, dict) or set(e) != {"market_ticker", "candlesticks"}:
                raise SchemaDrift(f"{event}: a batch entry is not {{market_ticker, candlesticks}}")
            t = e["market_ticker"]
            if t not in group or t in out:
                raise SchemaDrift(f"{event}: batch entry for {t!r}, not asked or repeated")
            if isinstance(e["candlesticks"], list) and not e["candlesticks"]:
                # no candle: OMITTED, so the per-market path follows a live 404 to the archive
                continue
            body = {"candlesticks": e["candlesticks"], "ticker": t}
            out[t] = normalize_candles(body, ticker=t, source=LIVE, period=period, event=event)
    return out


def period_mismatch_reason(state: EventState, period: int) -> str:
    stored = sorted({r["candle_period"] for r in state.markets or []
                     if r["ticker"] in state.other_period})  # fmt: skip
    return (f"candles stored at period {stored}, asked {period}; rerun at the stored period, "
            f"or pass replace_period (--replace-period) to drop them")  # fmt: skip


def legacy_reason(state: EventState) -> str:
    versions = sorted({str(r.get("selection_version")) for r in state.markets or []})
    return (f"stored under the outcome-selected rule (selection_version {', '.join(versions)}); "
            f"left untouched; pass reselect (--reselect) to re-pull its candles under "
            f"{RULE_PRIOR_BAND} v{SELECTION_VERSION}")  # fmt: skip


@dataclass
class EventResult:
    event: str
    outcome: str  # "complete", "widened", "reselected", or one of OUT_*
    reason: str = ""
    candles_pulled: int = 0  # markets whose candles this run pulled
    rungs_skipped: int = 0  # markets left without candles by the filter
    no_anchor: str = ""  # stored with no anchor: why (module docstring, NO ANCHOR)
    live_batch_fallback: int = 0  # 1: the live batch drifted; the event was pulled per market

    def withheld(self) -> EventResult:
        """This result with every free-text field replaced by :data:`WITHHELD` (an empty one
        stays empty, so ``no_anchor`` keeps its truth value): what a HOLDOUT event's result
        becomes before anything reads it (module docstring, NO LEAK)."""
        return EventResult(self.event, self.outcome, WITHHELD if self.reason else "",
                           self.candles_pulled, self.rungs_skipped,
                           WITHHELD if self.no_anchor else "",
                           self.live_batch_fallback)  # fmt: skip


_RESET = {"candles_pulled": False, "candle_period": None, "candle_source": None,
          "candle_count": None}  # fmt: skip


def process_event(
    client: BackfillClient,
    store: BackfillStore,
    event: str,
    state: EventState,
    *,
    band: int | None,
    period: int,
    replace_period: bool = False,
    reselect: bool = False,
    resolver: PriorResolver | None = None,
    live_batch: bool = False,
) -> EventResult:
    """Fetch, check and store one event. Raises :class:`EventError` (nothing written),
    :class:`RateLimited` and :class:`BudgetExhausted` to the caller.

    - A LEGACY event is :data:`OUT_LEGACY` (zero requests, nothing written) unless
      ``reselect``: then its anchor is resolved, every claim is withdrawn in the markets file
      FIRST, the candles file is REPLACED by the new-rule rungs' rows, and the markets file is
      written under the new rule (module docstring, LEGACY EVENTS).
    - A stored event holding candles of another period is :data:`OUT_PERIOD_MISMATCH` (zero
      requests, nothing written) unless ``replace_period``: then every other-period row is
      dropped (a candles file never mixes periods) and the selected markets are pulled at
      ``period``. A stored claim that does not verify (THE INVARIANT) is withdrawn: redone
      when selected, else reset to :data:`SKIP_UNVERIFIED`. Only the rows of verified claims
      at ``period`` are kept. The stored anchor is reused (no request).
    - An unstored event is listed (or taken from ``resolver``'s listings), its anchor resolved
      from the PRIOR event, and the band around it pulled. Nothing about this event's outcome
      reaches the selection (:func:`select_band`)."""
    fetched_at = datetime.now(UTC).isoformat()
    resolver = resolver or PriorResolver(client, store)
    if state.legacy and not reselect:
        return EventResult(event, OUT_LEGACY, legacy_reason(state))
    if state.stored and not state.legacy and state.other_period and not replace_period:
        return EventResult(event, OUT_PERIOD_MISMATCH, period_mismatch_reason(state, period))
    withdrawn: list[dict[str, Any]] | None = None
    anomaly = ""
    anchor: Anchor | None = None
    if state.legacy:
        rows = [dict(r) for r in state.markets or []]
        anchor = None if band is None else resolver.resolve(event, event_open_utc(rows, event))
        withdrawn = [dict(r, **_RESET, candle_skip_reason=SKIP_RESELECTED,
                          selection_rule=RULE_LEGACY, selection_version=1)
                     for r in rows]  # fmt: skip
        for r in rows:
            r.update(_RESET, candle_skip_reason=SKIP_OUTSIDE_BAND)
        stamp_selection(rows, band=band, anchor=anchor)
        kept: list[dict[str, Any]] = []
        outcome = OUT_RESELECTED
    elif state.stored:
        rows = [dict(r) for r in state.markets or []]
        kept = [c for c in store.read_candles(event)
                if c["ticker"] in state.covered and c["period_interval"] == period]  # fmt: skip
        for r in rows:
            if r["candles_pulled"] and r["ticker"] not in state.covered:
                other = r["ticker"] in state.other_period
                skip = SKIP_PERIOD_REPLACED if other else SKIP_UNVERIFIED
                r.update(_RESET, candle_skip_reason=skip)
        if any(r != dict(s) for r, s in zip(rows, state.markets or [], strict=True)):
            # Written BEFORE the candles file: no crash point leaves a claim the file lacks.
            withdrawn = [dict(r) for r in rows]
        anchor = stored_anchor(rows)  # kept as stored; the stamp follows the held set below
        outcome = "widened"
    else:
        got = resolver.take(event)
        if got is not None:
            source, listed = got
        else:
            source, listed = list_event(client, event, resolver.cutoff)
        if not listed:
            return EventResult(event, OUT_UNLISTED, "neither listing has the event")
        for m in listed:
            validate_market(m, event)
        if len({m["ticker"] for m in listed}) != len(listed):
            raise SchemaDrift("the listing names a ticker twice")
        verdict, why = partition_verdict(listed)
        if verdict == PARTITION_PENDING:
            return EventResult(event, OUT_PENDING, "a listed market is not finalized")
        for m in listed:
            validate_final_market(m)
        value = event_scalar(listed)  # descriptive only (distance_to_settlement)
        rows = [_market_row(m, event=event, source=source, fetched_at=fetched_at,
                            verdict=verdict, value=value) for m in listed]  # fmt: skip
        anchor = None if band is None else resolver.resolve(event, event_open_utc(listed, event))
        stamp_selection(rows, band=band, anchor=anchor)
        kept = []
        outcome = "complete"
        anomaly = (why or "anomalous partition") if verdict == PARTITION_ANOMALOUS else ""
        if anomaly:
            outcome = OUT_ANOMALOUS
    if state.stored and not state.legacy:
        todo = set(state.missing)
    elif band is None:
        todo = {r["ticker"] for r in rows}
    elif anchor is None or anchor.value is None:
        todo = set()
    else:
        todo = select_band(rows, anchor.value, band)
    unanchored = (
        not (state.stored and not state.legacy)  # a stored event's no_anchor was logged once
        and band is not None
        and anchor is not None
        and anchor.value is None
    )
    if unanchored:
        for r in rows:
            r["candle_skip_reason"] = SKIP_NO_ANCHOR
    start_ts, end_ts = _event_window(rows)
    source_of = {r["ticker"]: r["source"] for r in rows}
    live_todo = sorted(t for t in todo if source_of[t] == LIVE)
    batching = (live_batch and bool(live_todo)
                and len(candle_windows(start_ts, end_ts, period)) == 1)  # fmt: skip
    if not (state.stored and not state.legacy):
        need = candle_reserve((r for r in rows if r["ticker"] in todo),
                              len(candle_windows(start_ts, end_ts, period)))  # fmt: skip
        if batching:  # the batch GETs, on top of every per-market fallback
            need += batch_groups(len(live_todo), start_ts, end_ts, period)
        if need > client.remaining:
            return EventResult(event, OUT_OVER_BUDGET, f"up to {need} candle requests exceed "
                               f"the {client.remaining} left in the budget")  # fmt: skip
    pulled: list[dict[str, Any]] = []
    by_ticker = {r["ticker"]: r for r in rows}
    batched: dict[str, list[dict[str, Any]]] = {}
    fallback = 0
    if batching:
        try:
            batched = pull_live_batch(client, live_todo, event=event, start_ts=start_ts,
                                      end_ts=end_ts, period=period)  # fmt: skip
        except SchemaDrift:
            fallback = 1  # the whole event per market (counted; module docstring)
    for ticker in sorted(todo):
        row = by_ticker[ticker]
        if ticker in batched:  # the live batch's rows ARE the per-market live path's rows
            src, candles = LIVE, batched[ticker]
        else:
            src, candles = pull_candles(client, row, start_ts=start_ts, end_ts=end_ts,
                                        period=period)  # fmt: skip
        pulled.extend(candles)
        row.update(candles_pulled=True, candle_skip_reason=None, candle_period=period,
                   candle_source=src, candle_count=len(candles))  # fmt: skip
    # THE STAMP: what the candle set held after this write IS, never the band asked for.
    held = {r["ticker"] for r in rows if r["candles_pulled"]}
    if anchor is not None and anchor.value is None and not held:  # no anchor: the band asked
        was = rows[0].get("rungs_band") if state.stored and not state.legacy else None
        stamp_selection(rows, band=band if was is None else was, anchor=anchor)
    else:
        stamp = selection_stamp(rows, held, anchor)
        if stamp is None:  # unreachable by construction (todo fills the target band)
            raise EventError(
                f"{event}: the held candle set is not a band of its anchor "
                f"({len(held)} of {len(rows)} rungs held); nothing written"
            )
        stamp_selection(rows, band=stamp[1], anchor=anchor)
    all_candles = sorted(kept + pulled, key=lambda c: (c["ticker"], c["end_period_ts"]))
    if withdrawn is not None:
        store.write_markets(event, sorted(withdrawn, key=lambda r: r["ticker"]))
    store.write_candles(event, all_candles)  # FIRST: the markets file is the completion record
    store.write_markets(event, sorted(rows, key=lambda r: r["ticker"]))
    skipped = sum(1 for r in rows if not r["candles_pulled"])
    reason = anomaly
    if outcome == OUT_RESELECTED and anomaly == "":
        reason = f"anchor {anchor.source if anchor else RULE_ALL}"
    return EventResult(event, outcome, reason, candles_pulled=len(todo), rungs_skipped=skipped,
                       no_anchor=(anchor.reason or "no anchor") if unanchored and anchor
                       else "", live_batch_fallback=fallback)  # fmt: skip


# ── a run ──────────────────────────────────────────────────────────────────────────────────

#: Outcomes that leave the event stored and complete.
STORED_OUTCOMES = frozenset({"complete", "widened", OUT_ANOMALOUS, OUT_RESELECTED})


@dataclass
class ChunkResult:
    start: date | None
    end: date | None
    events: int
    complete: int  # complete after this run (skipped as complete, or stored now)

    def line(self) -> str:
        return f"CHUNK {self.start}..{self.end} complete={self.complete}/{self.events}"


@dataclass
class RunResult:
    planned: int
    requests: int = 0
    skipped_complete: int = 0
    skipped_terminal: int = 0
    completed: int = 0  # events stored this run (complete, widened, anomalous, reselected)
    reselected: int = 0
    candles_pulled: int = 0
    rungs_skipped: int = 0
    rate_limited: bool = False
    cap_reached: bool = False
    breaker_tripped: bool = False
    #: Outcomes that are not a stored event: pending, unlisted, error, drift, over_budget,
    #: period_mismatch, legacy_selection.
    outcomes: list[EventResult] = field(default_factory=list)
    anomalies: list[EventResult] = field(default_factory=list)  # stored, partition anomalous
    no_anchor: list[EventResult] = field(default_factory=list)  # stored without candles
    chunks: list[ChunkResult] = field(default_factory=list)
    log_failed: int = 0
    #: Events stored this run per root (``train``, ``holdout``).
    stored_by_root: Counter[str] = field(default_factory=Counter)
    #: Events on the split's excluded days: never asked, never stored (their ET dates).
    excluded_day: int = 0
    excluded_dates: set[date] = field(default_factory=set)
    #: The venue cutoff read at each chunk's start (``route_by_cutoff``; None: unreadable).
    cutoffs: list[datetime | None] = field(default_factory=list)
    #: Chunks whose cutoff could not be used (any status but 200, a body without an aware
    #: market_settled_ts, a network error, a non-JSON 200): listed live first, counted.
    cutoff_unreadable: int = 0
    #: Stored events whose live batch drifted, so they were pulled per market instead.
    live_batch_fallback: int = 0

    @property
    def failures(self) -> list[EventResult]:
        return [o for o in self.outcomes
                if o.outcome in (OUT_ERROR, OUT_DRIFT, OUT_PERIOD_MISMATCH)]  # fmt: skip

    @property
    def legacy(self) -> list[EventResult]:
        return [o for o in self.outcomes if o.outcome == OUT_LEGACY]


def backfill(events: Sequence[str], **kw: Any) -> RunResult:
    """Process ``events`` in the order given, as one unnamed chunk (:func:`backfill_chunks`)."""
    return backfill_chunks([Chunk(None, None, tuple(events))], **kw)  # type: ignore[arg-type]


def _check_args(band: int | None, period: int, max_consecutive_failures: int) -> None:
    if period not in PERIODS:
        raise ValueError(f"period must be one of {PERIODS}")
    if band is not None and band < 0:
        raise ValueError("band must be >= 0 (None = the full ladder)")
    if max_consecutive_failures < 1:
        raise ValueError("max_consecutive_failures must be >= 1")


def backfill_chunks(
    chunks: Sequence[Chunk],
    *,
    client: BackfillClient,
    store: BackfillStore | None = None,
    log: EventsLog | None = None,
    router: Router | None = None,
    gate: LogGate | None = None,
    band: int | None = DEFAULT_RUNGS_BAND,
    period: int = DEFAULT_PERIOD,
    retry_unlisted: bool = False,
    max_consecutive_failures: int = DEFAULT_MAX_CONSECUTIVE_FAILURES,
    replace_period: bool = False,
    reselect: bool = False,
    say: Callable[[str], None] = lambda _msg: None,
    route_by_cutoff: bool = False,
    live_batch: bool = False,
) -> RunResult:
    """Process each chunk's events in order, chunk by chunk, saying each dated chunk's
    ``CHUNK <start>..<end> complete=<n>/<m>`` when it ends (or the run stops in it). See the
    module docstring. With a ``router`` (instead of ``store`` and ``log``) each event goes to
    the root its date routes to; an excluded day is counted and never asked; a forward or
    pre-split date raises :class:`CryptoSplitError`; a holdout event's result is
    :meth:`EventResult.withheld` before it is logged or returned, and ``gate`` (the client's
    and ``say``'s line path) withholds tickers while it is processed (NO LEAK)."""
    _check_args(band, period, max_consecutive_failures)
    router = _as_router(store, log, router)
    result = RunResult(planned=sum(len(c.events) for c in chunks))
    terminal = set() if retry_unlisted else router.terminal()
    resolver = PriorResolver(client, router, terminal=terminal)
    consecutive = 0

    def note(event: str, outcome: str, reason: str) -> None:
        try:
            router.log_for(event).append(event, outcome, reason)
        except (OSError, CorruptLog):
            result.log_failed += 1

    def drain() -> None:
        while resolver.unlisted:
            note(resolver.unlisted.pop(0), OUT_UNLISTED,
                 "neither listing has the event (asked as a prior)")  # fmt: skip

    stop = False
    for chunk in chunks:
        done = 0
        excluded = sum(router.kind(e) == ROUTE_EXCLUDED for e in chunk.events)
        if route_by_cutoff and client.remaining > 0:  # re-read per chunk: it advances
            try:
                resolver.cutoff = fetch_cutoff(client)
            except EventError:  # a network error or a non-JSON body: live first
                resolver.cutoff = None
            except RateLimited:
                result.rate_limited = stop = True
                break
            except BudgetExhausted:
                result.cap_reached = stop = True
                break
            result.cutoffs.append(resolver.cutoff)
            # any chunk without a usable cutoff (a status, a format, a network error) is
            # counted: a format change must show, not quietly cost a request an event
            result.cutoff_unreadable += resolver.cutoff is None
        for event in chunk.events:
            kind = router.kind(event)
            if kind == ROUTE_EXCLUDED:
                result.excluded_day += 1
                result.excluded_dates.add(event_et_date(event))
                continue
            ev_store = router.store_for(event)
            if kind == ROUTE_FORWARD or ev_store is None:  # the script refuses such a range
                raise CryptoSplitError(f"{event} is dated on or after the split's "
                                       f"forward_start; the backfill never writes the forward "
                                       f"family")  # fmt: skip
            withhold = router.withheld(event)
            state = ev_store.state(event, band=band, period=period)
            if state.complete:
                result.skipped_complete += 1
                done += 1
                continue
            if not state.stored and event in terminal:
                result.skipped_terminal += 1
                continue
            refused = state.stored and (
                (state.legacy and not reselect)
                or (not state.legacy and bool(state.other_period) and not replace_period)
            )
            if not refused:
                needs_anchor = band is not None and (not state.stored or state.legacy)
                reserve = event_reserve(
                    series_of(event), state, band, period=period,
                    prior=resolver.cost(event) if needs_anchor else 0,
                    listing=0 if event in resolver.listings else LISTING_RESERVE,
                    batch=live_batch,
                )  # fmt: skip
                if reserve > client.remaining:
                    result.cap_reached = stop = True
                    break
            try:
                if gate is not None:
                    gate.withhold = withhold
                res = process_event(client, ev_store, event, state, band=band, period=period,
                                    replace_period=replace_period, reselect=reselect,
                                    resolver=resolver, live_batch=live_batch)  # fmt: skip
                if not refused:
                    consecutive = 0
            except RateLimited:
                result.rate_limited = stop = True
                break
            except BudgetExhausted:
                result.cap_reached = stop = True
                break
            except EventError as exc:
                res = EventResult(event, exc.outcome, exc.reason)
                consecutive = consecutive + 1 if exc.transient else 0
            finally:
                if gate is not None:
                    gate.withhold = False
                drain()
            if withhold:  # THE one place a holdout result is cut (NO LEAK)
                res = res.withheld()
            if res.outcome in STORED_OUTCOMES:
                done += 1
                result.completed += 1
                result.stored_by_root[kind] += 1
                result.reselected += res.outcome == OUT_RESELECTED
                result.candles_pulled += res.candles_pulled
                result.rungs_skipped += res.rungs_skipped
                result.live_batch_fallback += res.live_batch_fallback
                if res.outcome == OUT_ANOMALOUS:
                    result.anomalies.append(res)
                if res.no_anchor:
                    result.no_anchor.append(res)
                    note(event, OUT_NO_ANCHOR, res.no_anchor)
            else:
                result.outcomes.append(res)
            if res.outcome not in ("complete", "widened", OUT_RESELECTED):
                note(event, res.outcome, res.reason)
            if res.outcome == OUT_OVER_BUDGET:
                result.cap_reached = stop = True
                break
            if consecutive >= max_consecutive_failures:
                result.breaker_tripped = stop = True
                break
        cr = ChunkResult(chunk.start, chunk.end, len(chunk.events) - excluded, done)
        result.chunks.append(cr)
        if chunk.start is not None:
            say(cr.line())
        if stop:
            break
    result.requests = client.requests
    return result


# ── the plan (zero requests) ───────────────────────────────────────────────────────────────


@dataclass
class Plan:
    events: int = 0
    complete: int = 0
    terminal: int = 0
    stored_partial: int = 0  # stored, missing candles under this filter
    period_mismatch: int = 0  # stored at another period; skipped unless replace_period
    legacy: int = 0  # stored under the outcome-selected rule; refused unless reselect
    reselect: int = 0  # legacy events a reselect run re-pulls
    new: int = 0
    listing_upper: int = 0
    prior_listing_upper: int = 0  # the anchors' prior listings (upper bound)
    candles_exact: int = 0  # for stored events
    candles_estimate: int = 0  # for unstored and reselected events: an ESTIMATE
    train_events: int = 0  # events routed to the TRAIN root
    holdout_events: int = 0  # events routed to the HOLDOUT root
    excluded_day: int = 0  # events on an excluded day: never asked

    @property
    def total(self) -> int:
        return (self.listing_upper + self.prior_listing_upper + self.candles_exact
                + self.candles_estimate)  # fmt: skip

    def add(self, other: Plan) -> None:
        for name in self.__dataclass_fields__:
            setattr(self, name, getattr(self, name) + getattr(other, name))


def plan(
    events: Sequence[str],
    *,
    store: BackfillStore | None = None,
    log: EventsLog | None = None,
    router: Router | None = None,
    band: int | None,
    period: int,
    retry_unlisted: bool = False,
    replace_period: bool = False,
    reselect: bool = False,
    run_events: Collection[str] | None = None,
) -> Plan:
    """What a run would ask, read from the store alone (no client exists here). Candle counts
    are MARKETS per request window (one GET each, two for a live-listed market whose live
    candles 404). A prior that is stored, or is itself one of ``run_events`` (the whole run's
    events; default ``events``), is counted free: the run lists it once either way. With a
    ``router`` each event is read from the root its date routes to and counted per root; an
    excluded day is counted and asks nothing; a forward or pre-split date raises
    :class:`CryptoSplitError`."""
    router = _as_router(store, log, router)
    p = Plan(events=len(events))
    terminal = set() if retry_unlisted else router.terminal()
    free = set(run_events if run_events is not None else events)
    for event in events:
        kind = router.kind(event)
        if kind == ROUTE_EXCLUDED:
            p.excluded_day += 1
            continue
        ev_store = router.store_for(event)
        if kind == ROUTE_FORWARD or ev_store is None:
            raise CryptoSplitError(f"{event} is dated on or after the split's forward_start")
        if kind == ROUTE_HOLDOUT:
            p.holdout_events += 1
        else:
            p.train_events += 1
        state = ev_store.state(event, band=band, period=period)
        if state.complete:
            p.complete += 1
        elif state.legacy and not reselect:
            p.legacy += 1
        elif state.legacy:
            p.reselect += 1
            rows = state.markets or []
            if band is not None:
                p.prior_listing_upper += prior_cost(event, router, terminal=terminal, free=free)
            n = len(rows) if band is None else min(2 * band + 1, len(rows))
            p.candles_estimate += n * _windows(rows, period)
        elif state.stored and state.other_period and not replace_period:
            p.period_mismatch += 1
        elif state.stored:
            p.stored_partial += 1
            p.candles_exact += len(state.missing) * _windows(state.markets or [], period)
        elif event in terminal:
            p.terminal += 1
        else:
            p.new += 1
            p.listing_upper += LISTING_RESERVE
            if band is not None:
                p.prior_listing_upper += prior_cost(event, router, terminal=terminal, free=free)
            est = MARKETS_PER_EVENT[series_of(event)]
            p.candles_estimate += min(2 * band + 1, est) if band is not None else est
    return p
