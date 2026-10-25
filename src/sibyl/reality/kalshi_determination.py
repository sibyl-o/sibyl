"""Transcribe Kalshi's own settlement determination. Nothing of ours in between.

ADR-031 §1.0. This module is the DECODE PATH for the independent realize leg, and
its entire job is to move four strings from the venue's JSON into a dataclass
without interpreting any of them.

WHY IT LOOKS DELIBERATELY STUPID
--------------------------------
A panel defeated an earlier draft of ADR-031 with ``venue_outcome =
OurCodec.parse(raw).result``: venue-sourced, captured at settlement time, raw
retained — and circular, because ``OurCodec`` is the code under suspicion, so both
columns are outputs of the same wrong function and agree forever. The rule that
replaced it is:

    the decode path shares no code with the settle path, and the stored value is
    the venue's own field, untransformed.

So this module imports NOTHING from ``sibyl`` — not the Kalshi client, not
``exchanges.kalshi.schemas.parse_contract``, not ``domains.weather.parser``, not
``domains.crypto.data.kalshi_public_results`` (which is the crypto settle path's
resolver and already folds case, drops non-finalized markets and collapses
everything else to ``None``). stdlib plus ``httpx`` only. Anything richer than
"copy the string" would need a second implementation that does not import the
first, and we do not need anything richer.

Concretely, what is NOT done here:

* no ``.lower()``, ``.strip()`` or other normalisation of ``result``/``status``
* no ``"yes"``/``"no"`` → ``bool`` mapping — the agreement check interprets, and
  refuses anything that is not exactly ``yes`` or ``no``
* no filtering on ``status == "finalized"`` — an un-finalized market is recorded
  as what it is, so "we settled a market the venue had not" is visible instead of
  being silently dropped on the way in
* no strike geometry, no side convention, no ticker→event resolution, no contract
  model, no ledger lookup
* no ``float()`` of ``expiration_value`` — see below

THE FOURTH FIELD: ``expiration_value``
--------------------------------------
The venue publishes the SCALAR it settled on, per market, beside the verdict. Live
probes 2026-09-20 (unauthenticated GET of ``/trade-api/v2/markets/{ticker}``):

* ``KXBTC-26AUG2909-B69750`` → ``expiration_value='77583.15'``, ``result='no'``
* ``KXHIGHCHI-26SEP16-T78`` → ``expiration_value='75.00'``, ``result='no'``
* three ``status='active'`` markets → ``expiration_value=''``

It arrives as a STRING and is stored as one. ``float("77583.15")`` is a number we
computed; the point of this module is that the stored value is the venue's own
bytes. The reader parses, and owns whatever that parse gets wrong.

It is also NOT part of :attr:`VenueDetermination.is_usable`. Usability is a claim
about the VERDICT — a market can settle with an empty scalar, and refusing such a
capture would drop the venue's genuine verdict over a field nothing reads yet.

ATTACHMENT IS PART OF THE CLAIM
-------------------------------
Sourcing every field from the venue still answers the wrong question if our ticker
mapping is wrong: we would capture the venue's genuine, immaculate record for a
DIFFERENT market, and it would agree with our wrong scoring because both were keyed
off the same wrong mapping. So the venue's own ``ticker`` is transcribed alongside
the key we asked with, and a determination whose echo is not byte-identical to the
request is ``unverifiable`` — never ``confirmed``, and never counted as evidence by
the agreement check.

For Kalshi weather the ledger's ``contract_id`` IS the venue ticker, so the echo
normally matches exactly; the column exists so that stops being an assumption and
becomes a recorded, falsifiable fact.

A FAILED FETCH IS STILL A RESULT
--------------------------------
Every call returns a :class:`VenueDetermination`. A timeout, a 404, a 500 or a
malformed body produces one with ``fetch_error`` set and ``venue_result`` NULL —
never ``None`` and never an exception. The caller stores it. ADR-031's predicted
death for this whole mechanism is silent attrition: fetches fail, failures become
absent rows, the comparison narrows to what happened to succeed and reports
``mismatches: 0`` forever. A recorded failure is the difference between "the venue
disagreed with nothing" and "we have not asked the venue in a month".

Observe-only: this module reads. It never trades and never writes.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime

logger = logging.getLogger(__name__)

#: Public market endpoint. ``result`` / ``status`` / ``ticker`` are readable with
#: no authentication (re-probed live 2026-09-17 against KXHIGHCHI-26SEP16-T78,
#: which returned ``status="finalized"``, ``result="no"``).
PUBLIC_MARKET_URL = "https://api.elections.kalshi.com/trade-api/v2/markets/{ticker}"

#: The venue's ARCHIVE of settled markets (public, same body shape ``{"market": {...}}``).
#: A settled market leaves the live endpoint, which then answers 404, some weeks after it
#: settles; the archive keeps its final state (ADR-026/ADR-031 errata 2026-09-30,
#: ``docs/adr/evidence/2026-09-30-kalshi-archive.md``). Asked ONLY after a live 404.
ARCHIVE_MARKET_URL = "https://api.elections.kalshi.com/trade-api/v2/historical/markets/{ticker}"
#: The archive endpoint's URL prefix, the one test for "this row's answer came from the
#: archive" (``VenueDetermination.source``, and the remediate script's 404 predicates).
#: Derived from the constant that builds the URL, never retyped.
ARCHIVE_URL_PREFIX = ARCHIVE_MARKET_URL.split("{", 1)[0]
# Readers match it with SQL LIKE (the remediate script's 404 predicates), which needs it
# to hold no LIKE wildcard and no quote. A raise, not an assert: `python -O` strips those.
if set("%_\\'") & set(ARCHIVE_URL_PREFIX):
    raise ValueError(f"ARCHIVE_URL_PREFIX must be LIKE-literal: {ARCHIVE_URL_PREFIX!r}")

#: Which endpoint a capture's last word came from (:attr:`VenueDetermination.source`).
SOURCE_LIVE = "live"
SOURCE_ARCHIVE = "archive"

VENUE = "kalshi"

ATTACHMENT_CONFIRMED = "confirmed"
ATTACHMENT_UNVERIFIABLE = "unverifiable"

_DEFAULT_TIMEOUT_S = 10.0
_DEFAULT_MAX_RETRIES = 3
_DEFAULT_THROTTLE_S = 0.05


@dataclass(frozen=True)
class VenueDetermination:
    """One capture attempt against one venue identifier.

    The ``venue_*`` fields are the venue's own bytes, verbatim; ``None`` means the
    key was absent from the response (or there was no response at all), and ``""``
    means the venue sent an empty string — which is what an unsettled market's
    ``result`` looks like. The two are deliberately distinguishable.

    ONE EXCEPTION, and it is new: ``venue_expiration_value`` is ``None`` when the key
    was absent OR when it arrived as a non-string and was refused rather than coerced.
    Which one is in :attr:`scalar_anomaly`, in memory only. The blanket sentence above
    was left standing when that path was added, which made it false in the very change
    that was meant to stop comments outrunning code (review round 2, 2026-09-20).

    ``requested_ticker`` is OURS: the literal key handed to the venue.
    """

    requested_ticker: str
    venue_ticker: str | None
    venue_result: str | None
    venue_status: str | None
    fetched_at: datetime
    source_url: str
    http_status: int | None = None
    fetch_error: str | None = None
    venue: str = VENUE
    #: The venue's ``expiration_value`` — the scalar it says it settled on — as the
    #: string it arrived as. Defaulted so that constructing a determination without
    #: it stays legal; every code path in this module passes it explicitly.
    venue_expiration_value: str | None = None
    #: The venue's ``settlement_value_dollars`` — what it paid a YES contract — as the
    #: string it arrived as (migration 073, #2393). ``None`` as for the scalar above.
    venue_settlement_value: str | None = None
    #: The venue's ``rules_primary`` — the market's own statement of the station and the
    #: source it settles on ("recorded at Chicago (CLIMDW) ... according to The Weather
    #: Company") — as the string it arrived as (migration 074, #2397). ``None`` as above.
    venue_rules_primary: str | None = None
    #: Why an OBSERVATION field is NULL when the venue DID send its key — set when
    #: ``expiration_value``, ``settlement_value_dollars`` (073, #2393) or ``rules_primary``
    #: (074, #2397) arrived as a non-string. Deliberately NOT folded into ``fetch_error``:
    #: that would make ``is_usable`` False and discard the venue's verdict over a field that
    #: is evidence ABOUT the settlement, which is the thing this class refuses to do. (The
    #: money path reads ``settlement_value_dollars``; a NULL there leaves a scalar verdict
    #: unreadable, never paid.) Not persisted; the table stores the value, not the story of
    #: its absence.
    scalar_anomaly: str | None = None

    @property
    def source(self) -> str:
        """``archive`` when this capture's answer (or failure) came from the venue's archive
        of settled markets, asked only after the live endpoint answered 404; ``live``
        otherwise. Read off ``source_url``, which is stored, so the row records it."""
        return SOURCE_ARCHIVE if self.source_url.startswith(ARCHIVE_URL_PREFIX) else SOURCE_LIVE

    @property
    def attachment(self) -> str:
        """``confirmed`` iff the venue echoed back exactly the key we asked with.

        Byte-identical, not case-insensitive and not normalised: a venue that
        answers a differently-spelled ticker is answering about a market we have
        not established is ours, and ADR-031 says treat that as unverifiable
        rather than verified.
        """
        if self.venue_ticker is not None and self.venue_ticker == self.requested_ticker:
            return ATTACHMENT_CONFIRMED
        return ATTACHMENT_UNVERIFIABLE

    @property
    def is_usable(self) -> bool:
        """True iff this capture can serve as evidence about the requested market.

        Requires a clean fetch, a confirmed attachment, and a ``result`` the venue
        actually populated. Deliberately does NOT decide whether the result string
        is meaningful — that reading belongs to the check, which refuses anything
        other than exactly ``yes`` or ``no``.

        ``venue_expiration_value`` is deliberately NOT required: usability is a
        claim about the verdict, and a market can carry a verdict with an empty
        scalar. Requiring it would discard the venue's genuine verdict over a
        field nothing reads yet.
        """
        return (
            self.fetch_error is None
            and self.attachment == ATTACHMENT_CONFIRMED
            and bool(self.venue_result)
        )


#: Keys ``is_usable`` is a claim about. A type error in one of THESE destroys the
#: capture: a determination whose ticker/result/status cannot be read is not evidence
#: about anything.
#:
#: Not uniform, and the difference matters. A non-string ``ticker`` already dies via
#: ``attachment`` (it cannot echo the request), and a non-string ``result`` already
#: dies via ``bool(venue_result)``. ``status`` is the ONLY key here with no independent
#: backstop — ``is_usable`` never reads it — so its membership is the sole thing
#: standing between a garbled status and a capture that looks clean. That is why the
#: routing test targets ``status``.
USABILITY_KEYS: tuple[str, ...] = ("ticker", "result", "status")

#: Keys transcribed as evidence ABOUT the settlement rather than as the verdict itself.
#: A type error here is reported and dropped, never fatal. ``settlement_value_dollars``
#: (migration 073, #2393) is what the venue PAID a YES contract: ``'1.0000'``/``'0.0000'``
#: for a yes/no market, and for a "last fair price" settle (``result='scalar'``) the
#: price itself, e.g. ``'0.9900'``. It is the one place the venue states that payout.
#: ``rules_primary`` (migration 074, #2397) is the market's own text naming the station
#: and the source it settles on: the record a settlement-source substitution leaves.
OBSERVATION_KEYS: tuple[str, ...] = (
    "expiration_value",
    "settlement_value_dollars",
    "rules_primary",
)

#: The venue keys copied out, in order. DERIVED, deliberately: a new key cannot be
#: transcribed without first being declared fatal or non-fatal above. An earlier
#: revision listed these independently and routed on ``key in USABILITY_KEYS``, so a
#: fifth key would have silently taken the non-fatal branch with nothing at the point
#: of addition forcing the choice — named by all seven review legs.
TRANSCRIBED_KEYS: tuple[str, ...] = USABILITY_KEYS + OBSERVATION_KEYS


def _transcribe(raw: object) -> tuple[dict[str, str | None], str | None, str | None]:
    """``({key: value}, anomaly, scalar_anomaly)`` for each of ``TRANSCRIBED_KEYS``.

    A string field is copied out as-is. A non-string one (the venue shipping a
    number or an object where a string was documented) is NOT coerced: it is left
    NULL and named, because a coerced value is a value we computed.

    Returns a MAPPING rather than a positional tuple so that adding a key cannot
    silently shift an existing field into the wrong column.

    ONLY ``USABILITY_KEYS`` REACH ``anomaly``
    -----------------------------------------
    ``anomaly`` becomes ``fetch_error``, and ``is_usable`` is ``fetch_error is
    None`` — so anything named there destroys the capture. Correct for the three
    fields usability is a claim about; wrong for ``expiration_value``, and this
    module says so two paragraphs up: a missing scalar must not discard the venue's
    genuine verdict. Routing its TYPE error through ``anomaly`` did exactly that.

    Measured on this code before the fix (panel round, 2026-09-20): a body carrying
    ``result='no'``, ``status='finalized'`` and ``expiration_value=77583.15`` (a JSON
    number) transcribed the verdict perfectly and returned ``is_usable=False``, while
    the SAME field merely ABSENT returned ``is_usable=True``. A type change is not a
    worse signal than absence, and the module's own docstring forbade the result.

    A non-string scalar is therefore reported separately in ``scalar_anomaly`` — which
    is attached to the in-memory object and logged at WARNING, and is **not persisted**:
    070 stores the scalar, not the story of its absence. Calling it "recorded" would be
    false in the sense this package uses the word, where the record is the table.

    The consequence is stated where a SQL reader lands (070's docstring and the
    README): ``venue_expiration_value IS NULL`` means the key was absent OR arrived
    non-string, and the table cannot tell you which.
    """
    absent: dict[str, str | None] = dict.fromkeys(TRANSCRIBED_KEYS)
    if not isinstance(raw, dict):
        return absent, f"response body is {type(raw).__name__}, not an object", None
    market = raw.get("market")
    if not isinstance(market, dict):
        return absent, "response carried no `market` object", None

    out: dict[str, str | None] = {}
    anomalies: list[str] = []
    scalar_anomalies: list[str] = []
    for key in TRANSCRIBED_KEYS:
        if key not in market:
            out[key] = None
            continue
        value = market[key]
        if isinstance(value, str):
            out[key] = value
        else:
            out[key] = None
            note = f"`{key}` is {type(value).__name__}, not a string"
            (anomalies if key in USABILITY_KEYS else scalar_anomalies).append(note)
    return (
        out,
        ("; ".join(anomalies) or None),
        ("; ".join(scalar_anomalies) or None),
    )


def fetch_determination(
    client: object,
    requested_ticker: str,
    *,
    max_retries: int = _DEFAULT_MAX_RETRIES,
    throttle_s: float = _DEFAULT_THROTTLE_S,
) -> VenueDetermination:
    """One venue identifier → one :class:`VenueDetermination`. Never raises.

    ``client`` is anything with a ``get(url)`` returning an object carrying
    ``status_code`` and ``json()`` (``httpx.Client`` in production; a stub in
    tests). Retries only genuinely transient outcomes — 429, 5xx, a network
    exception — with bounded exponential backoff. A 404, any other 4xx, or a
    malformed 200 body is a real answer and is recorded as one.

    A LIVE 404 is the TRIGGER to ask the venue's archive of settled markets, not a
    verdict: a settled market leaves the live endpoint weeks after it settles (the archive
    keeps its final state), but a mistyped ticker, or one not yet listed, answers 404 too.
    So on a live 404, and only then (a transient or any other refusal is not "left the
    live endpoint"), the archive is asked, paced by ``throttle_s`` like the next ticker,
    and ITS answer is the one returned, decoded by the same transcription: a verdict, or a
    failure. A 404 from both means neither endpoint returned the market AT CAPTURE TIME.
    ``source`` / ``source_url`` say which endpoint answered.
    """
    live = _fetch_one(client, requested_ticker, PUBLIC_MARKET_URL, max_retries, throttle_s)
    if live.http_status != 404:
        return live
    time.sleep(throttle_s)
    return _fetch_one(client, requested_ticker, ARCHIVE_MARKET_URL, max_retries, throttle_s)


def _fetch_one(
    client: object,
    requested_ticker: str,
    url_template: str,
    max_retries: int,
    throttle_s: float,
) -> VenueDetermination:
    """One endpoint's answer for one identifier (the body of :func:`fetch_determination`)."""
    url = url_template.format(ticker=requested_ticker)
    status: int | None = None
    error: str | None = None

    for attempt in range(max_retries + 1):
        try:
            resp = client.get(url)  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001 — a network error is a recorded outcome
            status, error = None, f"network error: {type(exc).__name__}"
            if attempt < max_retries:
                time.sleep(throttle_s * (2**attempt))
                continue
            break

        status = getattr(resp, "status_code", None)
        if status == 429 or (isinstance(status, int) and status >= 500):
            error = f"HTTP {status}"
            if attempt < max_retries:
                time.sleep(throttle_s * (2**attempt))
                continue
            break

        if status != 200:
            error = f"HTTP {status}"
            break

        try:
            body = resp.json()
        except Exception as exc:  # noqa: BLE001 — malformed body is not retryable
            error = f"undecodable body: {type(exc).__name__}"
            break

        fields, anomaly, scalar_anomaly = _transcribe(body)
        if scalar_anomaly is not None:
            # Visible, but not fatal. The verdict below is still the venue's.
            logger.warning(
                "venue determination scalar anomaly for %s: %s", requested_ticker, scalar_anomaly
            )
        return VenueDetermination(
            requested_ticker=requested_ticker,
            venue_ticker=fields["ticker"],
            venue_result=fields["result"],
            venue_status=fields["status"],
            venue_expiration_value=fields["expiration_value"],
            venue_settlement_value=fields["settlement_value_dollars"],
            venue_rules_primary=fields["rules_primary"],
            scalar_anomaly=scalar_anomaly,
            fetched_at=datetime.now(UTC),
            source_url=url,
            http_status=status,
            fetch_error=anomaly,
        )

    return VenueDetermination(
        requested_ticker=requested_ticker,
        venue_ticker=None,
        venue_result=None,
        venue_status=None,
        venue_expiration_value=None,
        fetched_at=datetime.now(UTC),
        source_url=url,
        http_status=status,
        fetch_error=error or "unreachable",
    )


def determination_from_listing(
    market: object,
    *,
    requested_event: str,
    source_url: str,
    http_status: int | None,
    fetched_at: datetime,
) -> VenueDetermination:
    """One market object out of an EVENT-FILTERED listing (``GET /markets?event_ticker=…``)
    → one :class:`VenueDetermination`, by the same transcription as a single-market fetch
    (:func:`_transcribe`: the same fields, untransformed, and the same fatal/non-fatal
    split). Never raises. Used by ``sibyl.research.crypto_determinations`` (G10).

    ATTACHMENT, FOR A LISTING. The key we asked with is the EVENT, so the falsifiable echo is
    the market's own ``event_ticker``: it must equal ``requested_event`` byte-identically,
    and the market's ``ticker`` must sit under it (``<event>-…``). Either failing sets
    ``fetch_error`` (never usable evidence). ``requested_ticker`` is the venue's ``ticker``,
    because that is the key every reader joins on; with no string ``ticker`` it is the event
    and ``venue_ticker`` is None, so the row is ``unverifiable``.
    """
    fields, anomaly, scalar_anomaly = _transcribe({"market": market})
    ticker = fields["ticker"]
    echo = market.get("event_ticker") if isinstance(market, dict) else None
    errors = [anomaly] if anomaly else []
    if echo != requested_event:
        errors.append(
            f"listed market's event_ticker {echo!r} is not the requested event {requested_event!r}"
        )
    elif ticker is not None and not ticker.startswith(requested_event + "-"):
        errors.append(f"listed ticker {ticker!r} is not under the event {requested_event!r}")
    if scalar_anomaly is not None:
        logger.warning("venue determination scalar anomaly for %s: %s", ticker, scalar_anomaly)
    return VenueDetermination(
        requested_ticker=ticker if ticker is not None else requested_event,
        venue_ticker=ticker,
        venue_result=fields["result"],
        venue_status=fields["status"],
        venue_expiration_value=fields["expiration_value"],
        venue_settlement_value=fields["settlement_value_dollars"],
        venue_rules_primary=fields["rules_primary"],
        scalar_anomaly=scalar_anomaly,
        fetched_at=fetched_at,
        source_url=source_url,
        http_status=http_status,
        fetch_error="; ".join(errors) or None,
    )


def fetch_determinations(
    requested_tickers: Iterable[str],
    *,
    timeout_s: float = _DEFAULT_TIMEOUT_S,
    max_retries: int = _DEFAULT_MAX_RETRIES,
    throttle_s: float = _DEFAULT_THROTTLE_S,
    client_factory: object | None = None,
) -> Iterator[VenueDetermination]:
    """Yield one determination per requested ticker. Never raises.

    If the HTTP client cannot even be constructed, every ticker still yields a
    determination carrying that failure — an unbuilt client must not turn into
    zero rows, which reads identically to "nothing to capture".
    """
    tickers = [t for t in requested_tickers if t]
    if not tickers:
        return

    try:
        if client_factory is not None:
            ctx = client_factory(timeout_s)  # type: ignore[operator]
        else:
            import httpx

            ctx = httpx.Client(timeout=timeout_s)
    except Exception as exc:  # noqa: BLE001
        reason = f"client construction failed: {type(exc).__name__}"
        logger.warning("kalshi determination: %s", reason, exc_info=True)
        now = datetime.now(UTC)
        for ticker in tickers:
            yield VenueDetermination(
                requested_ticker=ticker,
                venue_ticker=None,
                venue_result=None,
                venue_status=None,
                venue_expiration_value=None,
                fetched_at=now,
                source_url=PUBLIC_MARKET_URL.format(ticker=ticker),
                http_status=None,
                fetch_error=reason,
            )
        return

    with ctx as client:  # type: ignore[attr-defined]
        for i, ticker in enumerate(tickers):
            if i > 0:
                time.sleep(throttle_s)
            yield fetch_determination(
                client, ticker, max_retries=max_retries, throttle_s=throttle_s
            )
