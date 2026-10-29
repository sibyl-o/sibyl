"""The crypto holdout STEERING BAN (ADR-032 Amendment 2026-10-29 (c); operator dro, 2026-10-29:
"Keep it, disclose, require forward").

WHY. The crypto holdout (2026-06-22..2026-10-19, ``configs/hunt/crypto_split.toml``) was seen
in aggregate before the hunt: gmk's ``alpha_event_ledger`` holds crypto predictions and
settlements through 2026-08-29, and repo fixtures carry holdout-dated outcomes
(``docs/process/2026-10-29-crypto-holdout-exposure.md``). What the holdout can still certify
is GENERATOR NON-ADAPTIVITY: the generator never sees it. This module is that guarantee's
textual half: no generator-facing text of the crypto domain may name the holdout's days.

THE RULE. :func:`check_generator_text` raises :class:`CryptoHoldoutSteering`
(``CRYPTO_HOLDOUT_STEERING``) when ``domain == "crypto"`` and the text contains a DATE
EXPRESSION (any form below) that can be read as a day range overlapping the holdout:

* ``ticker``: a KXBTC*/KXETH* ticker or event (``KXBTC-26JUL0417``, ``-B64875`` or not; a
  file-name spelling ``kxbtc_26jul0417``; an hour as ``T17`` too) whose ``YYMONDD`` is a
  holdout day; ``token``: a bare ``YYMONDD[[T]HH]`` event token (``26JUL04``, ``26JUL04T17``);
* ``iso``: ``2026-07-04``, ``2026/07/04``, ``2026_07_04``, ``2026.07.04``; with a time and
  an OFFSET or ``Z`` it is an instant, read on its America/New_York day (``Basis.KALSHI_ET``,
  as an epoch second is: ``2026-10-20T03:59:59Z`` is 10-19 ET and refuses,
  ``2026-06-22T03:59:59Z`` is 06-21 ET and passes); a bare date, or a time with no zone, is
  the day printed (e2 F1); ``compact``: ``20260704`` (exactly 8 digits), and the compact
  timestamp ``20260704T120000Z`` (on its ET day);
* ``us``: ``07/04/2026``, ``7/4/2026``, ``07-04-2026``, ``07/04/26``; an ambiguous one is
  read BOTH ways (M/D and D/M) and refuses if either is a holdout day;
* ``month_name``: ``Jul 4 2026``, ``July 4, 2026``, ``Jul 4,2026``, ``Oct. 19th 2026``,
  ``4 July 2026``, ``4 Jul 26``, ``04-Jul-26``, ``Jul 4 '26``, ``04JUL2026``;
* ``epoch_s`` / ``epoch_ms``: a 10-digit epoch second or 13-digit millisecond, fractional
  or not (``1783137600.5``), on its ET day;
* ``month``: a month that OVERLAPS the holdout (``July 2026``, ``Aug-2026``, ``Jul '26``,
  ``2026-08``, and since fold 2 ``June 2026`` / ``October 2026`` too: an overlapping month
  names holdout days; ``May 2026`` and ``November 2026`` pass);
* ``quarter``: ``Q3 2026``, ``2026Q3``, ``Q3'26``, ``H2 2026``, ``third quarter of 2026``,
  ``second half of 2026`` when the quarter / half overlaps (Q2, Q3, Q4, H1, H2 of 2026);
* ``season``: ``summer 2026``, ``fall 2026``, ``autumn 2026``, ``2026 autumn`` (northern
  hemisphere at the widest reading: spring Mar 1..Jun 21, summer Jun 1..Sep 22, fall Sep
  1..Dec 21, winter either Dec..Mar; ``spring 2026`` and ``winter 2026`` overlap nothing);
* ``range``: two date expressions of ANY form above joined by ``..``, ``/``, a dash or
  ``--``, an arrow, ``to`` / ``through`` / ``thru`` / ``until`` / ``till``, or
  ``between X and Y``, whose span overlaps the holdout although neither endpoint is in it
  (``2026-06-01..2026-11-01``, ``June 2026 through October 2026``, ``2026-05..2026-11``,
  ``20260601..20261101``); ``json_range``: a JSON object with ``start``/``end`` (or
  ``from``/``to``, ``start_date``/``end_date``, ``begin``/``end``, ``lo``/``hi``) date
  values in any key order, quotes escaped or not (the repo's ``inspired_by_data_seen``
  shape, as canonical JSON serializes it), whose span overlaps.

An expression inside a longer one is read as part of it (``June 2026`` inside
``21 June 2026`` is that day). Known limits (not refused): an open-ended phrase (``since
2026-06-01``, ``after 2026-06-21``), a year alone (``2026``), a date with no year.

PRECISION (the edges are pinned both sides in the tests). The window is read from the split
(:func:`holdout_window`), never hard-coded, so ``2026-06-21`` and ``2026-10-20`` pass and
``2026-06-22`` and ``2026-10-19`` refuse in every form. The excluded day 2026-07-15 is inside
the holdout (it is excluded from the STORE) and is refused. Not refused: a date with no year
(``July 4``: TRAIN has 2025-07-04 too), a digit run inside an alphanumeric run (a sha), an
ISO week (``2026-W30``), a dotted version (``1.26.4``).

THE DOMAIN. The ban reads only crypto text: for any other domain :func:`check_generator_text`
returns without reading it. A weather or NFL packet names its own days inside 06-22..10-19
(each domain has its own split), and a non-crypto generator proposes no crypto spec, so its
text cannot steer a crypto holdout read.

THE CHOKEPOINTS (pinned by ``tests/unit/research/test_hunt_crypto_steering.py``):
``hunt_cycle.generator_request`` (the generator's system prompt, its rendered user prompt and
every packet card, before the request is recorded or sent), ``hunt_cycle.run_cycle`` (the red
team's state brief, before the run dir exists), ``hunt_packets.write_packet`` (every card and
``packet.json``, before the packet directory exists; wired for later: crypto is not yet in
``PACKET_DOMAINS``) and, at FREEZE, ``hunt.freeze_problems`` (:func:`freeze_problems`: the
spec and card as the receipt serializes them, so a hand-written spec or card that never
passed a cycle is read too). The checker reports a
match's FORM, offset and matched text only: the text is a date or ticker, never an outcome.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any

from sibyl.civil import Basis, civil_day
from sibyl.research.hunt_crypto_split import CryptoSplit, load_crypto_split

CRYPTO_HOLDOUT_STEERING = "CRYPTO_HOLDOUT_STEERING"
#: The one domain whose generator-facing text the ban reads (module docstring, THE DOMAIN).
STEERING_DOMAIN = "crypto"

_MON3 = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
_MONTH_NAMES: dict[str, int] = {}
for _i, _full in enumerate(
    ("january", "february", "march", "april", "may", "june", "july", "august", "september",
     "october", "november", "december"), start=1
):  # fmt: skip
    _MONTH_NAMES[_full] = _i
    _MONTH_NAMES[_full[:3]] = _i
_MONTH_NAMES["sept"] = 9
_MON_ALT = "|".join(sorted(_MONTH_NAMES, key=len, reverse=True))
_MON3_ALT = "|".join(_MON3)

# Boundaries: a match never starts or ends inside an alphanumeric run (a sha, a word).
_NB = r"(?<![0-9A-Za-z])"
_NA = r"(?![0-9A-Za-z])"
_Y4 = r"(20[0-9]{2})"
#: A two-digit year written with an apostrophe (``'26``), or a four-digit one.
_YEAR = r"(?:(20[0-9]{2})|['’]([0-9]{2}))"
_ORD = r"(?:st|nd|rd|th)?"
_TZ = r"(?:Z|UTC|GMT|[+-][0-9]{2}(?::?[0-9]{2})?)"
#: An ISO timestamp's time part: ``T`` + HH[:MM[:SS]], or a space + HH:MM[:SS]; then an
#: optional fraction and an optional offset (only an offset makes it an instant: F1).
_ISO_TIME = (
    rf"(?P<time>(?:T[0-9]{{2}}(?::?[0-9]{{2}}){{0,2}}|\s[0-9]{{2}}:[0-9]{{2}}(?::[0-9]{{2}})?)"
    rf"(?:\.[0-9]+)?(?:\s?{_TZ})?)?"
)

_TICKER_RE = re.compile(
    rf"(?i){_NB}KX(?:BTC|ETH)[A-Z]*[-_]([0-9]{{2}})({_MON3_ALT})([0-9]{{2}})(?:T?[0-9]{{2}})?"
    r"(?![0-9])"
)
_TOKEN_RE = re.compile(rf"(?i){_NB}([0-9]{{2}})({_MON3_ALT})([0-9]{{2}})(?:T?[0-9]{{2}})?{_NA}")
_ISO_RE = re.compile(rf"(?<![0-9]){_Y4}([-/._])([0-9]{{1,2}})\2([0-9]{{1,2}}){_ISO_TIME}(?![0-9])")
_COMPACT_RE = re.compile(
    rf"{_NB}{_Y4}([0-9]{{2}})([0-9]{{2}})"
    rf"(?P<time>T[0-9]{{2}}(?:[0-9]{{2}}){{0,2}}(?:\.[0-9]+)?{_TZ}?)?{_NA}"
)
_US_RE = re.compile(r"(?<![0-9])([0-9]{1,2})([/-])([0-9]{1,2})\2((?:20)?[0-9]{2})(?![0-9/-])")
_MDY_RE = re.compile(
    rf"(?i)\b({_MON_ALT})\.?[\s-]+([0-9]{{1,2}}){_ORD}(?:\s*,\s*|[\s-]+){_YEAR}(?![0-9])"
)
_DMY_RE = re.compile(
    rf"(?i)\b([0-9]{{1,2}}){_ORD}[\s-]+({_MON_ALT})\.?(?:\s*,\s*|[\s-]+)"
    r"(?:(20[0-9]{2})|['’]?([0-9]{2}))(?![0-9])"
)
_DMY_COMPACT_RE = re.compile(rf"(?i){_NB}([0-9]{{1,2}})({_MON_ALT}){_Y4}{_NA}")
_MONTH_YEAR_RE = re.compile(rf"(?i)\b({_MON_ALT})\.?(?:\s*,\s*|[\s-]+|\s*(?=['’])){_YEAR}(?![0-9])")
_ISO_MONTH_RE = re.compile(
    r"(?<![0-9A-Za-z/])(?<![0-9]\.)(20[0-9]{2})-([0-9]{2})(?![0-9A-Za-z]|-[0-9])"
)
_QUARTER_RE = re.compile(rf"(?i){_NB}(?:([QH])([1-4])[\s-]*{_YEAR}|{_Y4}[\s-]*([QH])([1-4])){_NA}")
_ORDINALS = {"first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3,
             "fourth": 4, "4th": 4}  # fmt: skip
_ORDINAL_PART_RE = re.compile(
    r"(?i)\b(first|second|third|fourth|1st|2nd|3rd|4th)\s+(quarter|half)\s+(?:of\s+)?"
    r"(20[0-9]{2})\b"
)
_SEASON_ALT = "spring|summer|fall|autumn|winter"
_SEASON_RE = re.compile(
    rf"(?i)\b(?:({_SEASON_ALT})\s*(?:of\s+)?{_YEAR}|{_Y4}\s+({_SEASON_ALT}))(?![0-9A-Za-z])"
)
#: An epoch second (10 digits) or millisecond (13), optionally fractional; never a run's
#: decimals (``0.1782100800``): a digit-dot before it is a fraction, a lone dot is not.
_EPOCH_RE = re.compile(
    r"(?<![0-9A-Za-z])(?<![0-9]\.)(1[0-9]{9}|1[0-9]{12})(?:\.[0-9]+)?(?![0-9A-Za-z]|\.[0-9])"
)
#: What joins two date expressions into a range (``between X and Y`` takes "and").
_RANGE_JOIN_RE = re.compile(
    r"(?i)\s*(?:\.\.\.?|/|–|—|-{1,2}|→|->|to|through|thru|until|till|and)\s*"
)
_BETWEEN_RE = re.compile(r"(?i)\bbetween\s*$")
#: An innermost JSON object (no nested braces), and a ``"key": "value"`` pair in it (the
#: quotes optionally backslash-escaped: JSON inside a JSON string).
_JSON_OBJECT_RE = re.compile(r"\{[^{}]*\}")
_JSON_PAIR_RE = re.compile(r'\\*"([A-Za-z_]+)\\*"\s*:\s*\\*"([^"\\]*)\\*"')
_JSON_RANGE_KEYS = (("start", "end"), ("from", "to"), ("start_date", "end_date"),
                    ("begin", "end"), ("lo", "hi"))  # fmt: skip
#: Northern-hemisphere seasons at their WIDEST (meteorological start, astronomical end):
#: (start month, start day, end month, end day, end-year offset). Winter Y is read both
#: ways (Dec Y-1..Mar Y and Dec Y..Mar Y+1); a season refuses when EITHER reading overlaps.
_SEASONS: dict[str, tuple[tuple[int, int, int, int, int, int], ...]] = {
    "spring": ((0, 3, 1, 0, 6, 21),),
    "summer": ((0, 6, 1, 0, 9, 22),),
    "fall": ((0, 9, 1, 0, 12, 21),),
    "autumn": ((0, 9, 1, 0, 12, 21),),
    "winter": ((-1, 12, 1, 0, 3, 20), (0, 12, 1, 1, 3, 20)),
}


class CryptoHoldoutSteering(ValueError):
    """Generator-facing crypto text names a holdout day (module docstring, THE RULE)."""

    code = CRYPTO_HOLDOUT_STEERING

    def __init__(self, where: str, findings: list[Finding]) -> None:
        self.where = where
        self.findings = findings
        shown = "; ".join(f"{f.form} {f.text!r} at {f.start}" for f in findings[:5])
        more = f" (+{len(findings) - 5} more)" if len(findings) > 5 else ""
        super().__init__(
            f"{CRYPTO_HOLDOUT_STEERING}: {where} names the crypto holdout"
            f" (ADR-032 Amendment 2026-10-29 (c)): {shown}{more}"
        )


@dataclass(frozen=True)
class Finding:
    form: str
    start: int
    text: str


@dataclass(frozen=True)
class _Expr:
    """One date expression: its form, span and every day range it can be read as (an
    ambiguous ``07/04/26`` or a winter has two readings; a refusal needs one)."""

    form: str
    start: int
    end: int
    text: str
    spans: tuple[tuple[date, date], ...]


def holdout_window(split: CryptoSplit | None = None) -> tuple[date, date]:
    """``(holdout_start, holdout_end)`` of the committed split (or of ``split``)."""
    s = split if split is not None else load_crypto_split()
    return s.holdout_start, s.holdout_end


def _date(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def _year(four: str | None, two: str | None) -> int:
    return int(four) if four else 2000 + int(two or 0)


def _month_span(y: int, mo: int) -> tuple[date, date]:
    nxt = date(y + (mo == 12), mo % 12 + 1, 1)
    return date(y, mo, 1), date.fromordinal(nxt.toordinal() - 1)


def _part_span(kind: str, n: int, y: int) -> tuple[date, date] | None:
    """Quarter ``Q<n>`` or half ``H<n>`` of year ``y`` (None: no such part)."""
    size = 3 if kind.upper() == "Q" else 6
    if not 1 <= n <= 12 // size:
        return None
    first = (n - 1) * size + 1
    return _month_span(y, first)[0], _month_span(y, first + size - 1)[1]


def _instant_day(d: date, time_text: str | None) -> date:
    """The day of ``d`` + ``time_text``: its America/New_York day (``Basis.KALSHI_ET``, as
    an epoch second is read) when the time carries an offset or ``Z``; else ``d`` as
    printed (e2 F1: a bare date, or a time with no zone, is the day it names)."""
    if not time_text:
        return d
    m = re.fullmatch(
        rf"[T\s]([0-9]{{2}}):?([0-9]{{2}})?:?([0-9]{{2}})?(?:\.[0-9]+)?\s?({_TZ})?",
        time_text,
        re.IGNORECASE,
    )
    if m is None or not m[4]:
        return d
    hh, mm, ss = int(m[1]), int(m[2] or 0), int(m[3] or 0)
    tz = m[4].upper()
    offset = timedelta(0)
    if tz not in ("Z", "UTC", "GMT"):
        digits = tz[1:].replace(":", "")
        offset = timedelta(hours=int(digits[:2]), minutes=int(digits[2:4] or 0))
        offset = offset if tz[0] == "+" else -offset
    try:
        instant = datetime(d.year, d.month, d.day, hh, mm, ss, tzinfo=timezone(offset))
    except ValueError:
        return d
    return civil_day(instant, Basis.KALSHI_ET)


def _day(d: date | None) -> tuple[tuple[date, date], ...]:
    return () if d is None else ((d, d),)


def _expressions(text: str) -> list[_Expr]:
    """Every date expression in ``text`` (any form, any date), in text order."""
    out: list[_Expr] = []

    def add(form: str, m: re.Match[str], spans: tuple[tuple[date, date], ...]) -> None:
        if spans:
            out.append(_Expr(form, m.start(), m.end(), m.group(0), spans))

    for m in _TICKER_RE.finditer(text):
        add("ticker", m, _day(_date(2000 + int(m[1]), _MON3.index(m[2].upper()) + 1, int(m[3]))))
    for m in _TOKEN_RE.finditer(text):
        add("token", m, _day(_date(2000 + int(m[1]), _MON3.index(m[2].upper()) + 1, int(m[3]))))
    for m in _ISO_RE.finditer(text):
        d = _date(int(m[1]), int(m[3]), int(m[4]))
        add("iso", m, _day(None if d is None else _instant_day(d, m["time"])))
    for m in _COMPACT_RE.finditer(text):
        d = _date(int(m[1]), int(m[2]), int(m[3]))
        add("compact", m, _day(None if d is None else _instant_day(d, m["time"])))
    for m in _US_RE.finditer(text):
        a, b, y = int(m[1]), int(m[3]), int(m[4])
        y = y + 2000 if y < 100 else y
        # both readings (M/D and D/M): an ambiguous date refuses if EITHER is a holdout day
        add("us", m, tuple(dict.fromkeys(_day(_date(y, a, b)) + _day(_date(y, b, a)))))
    for m in _MDY_RE.finditer(text):
        add("month_name", m, _day(_date(_year(m[3], m[4]), _MONTH_NAMES[m[1].lower()], int(m[2]))))
    for m in _DMY_RE.finditer(text):
        add("month_name", m, _day(_date(_year(m[3], m[4]), _MONTH_NAMES[m[2].lower()], int(m[1]))))
    for m in _DMY_COMPACT_RE.finditer(text):
        add("month_name", m, _day(_date(int(m[3]), _MONTH_NAMES[m[2].lower()], int(m[1]))))
    for m in _EPOCH_RE.finditer(text):
        secs = int(m[1]) // (1000 if len(m[1]) == 13 else 1)
        form = "epoch_ms" if len(m[1]) == 13 else "epoch_s"
        add(form, m, _day(civil_day(datetime.fromtimestamp(secs, UTC), Basis.KALSHI_ET)))
    for m in _MONTH_YEAR_RE.finditer(text):
        add("month", m, (_month_span(_year(m[2], m[3]), _MONTH_NAMES[m[1].lower()]),))
    for m in _ISO_MONTH_RE.finditer(text):
        if 1 <= int(m[2]) <= 12:
            add("month", m, (_month_span(int(m[1]), int(m[2])),))
    for m in _QUARTER_RE.finditer(text):
        if m[1]:
            span = _part_span(m[1], int(m[2]), _year(m[3], m[4]))
        else:
            span = _part_span(m[6], int(m[7]), int(m[5]))
        add("quarter", m, () if span is None else (span,))
    for m in _ORDINAL_PART_RE.finditer(text):
        span = _part_span("Q" if m[2].lower() == "quarter" else "H", _ORDINALS[m[1].lower()],
                          int(m[3]))  # fmt: skip
        add("quarter", m, () if span is None else (span,))
    for m in _SEASON_RE.finditer(text):
        name = (m[1] or m[5]).lower()
        y = _year(m[2], m[3]) if m[1] else int(m[4])
        spans = tuple(
            (date(y + y0, m0, d0), date(y + y1, m1, d1))
            for y0, m0, d0, y1, m1, d1 in _SEASONS[name]
        )
        add("season", m, spans)
    out.sort(key=lambda e: (e.start, -(e.end - e.start)))
    return out


def _outermost(exprs: list[_Expr]) -> list[_Expr]:
    """``exprs`` without any expression lying inside another (a token inside its ticker,
    a compact date inside an epoch), in text order: the sequence a range is read from."""
    kept: list[_Expr] = []
    for e in exprs:
        if kept and e.start < kept[-1].end:
            if e.end > kept[-1].end and e.start == kept[-1].start:
                kept[-1] = e
            continue
        kept.append(e)
    return kept


def steering_findings(text: str, holdout_start: date, holdout_end: date) -> list[Finding]:
    """Every holdout-naming match in ``text`` (any domain: the caller gates), in text order."""

    def overlaps(lo: date, hi: date) -> bool:
        return lo <= holdout_end and hi >= holdout_start

    exprs = _expressions(text)
    # An expression inside a longer one is read as part of it ("June 2026" in "21 June 2026"
    # is the day, not the month); one that only partly overlaps another is read alone.
    out = [
        Finding(e.form, e.start, e.text) for e in exprs
        if any(overlaps(*s) for s in e.spans) and not any(
            o is not e and o.start <= e.start and e.end <= o.end
            and (o.end - o.start) > (e.end - e.start) for o in exprs
        )
    ]  # fmt: skip
    seq = _outermost(exprs)
    for a, b in zip(seq, seq[1:], strict=False):
        join = text[a.end : b.start]
        if not _RANGE_JOIN_RE.fullmatch(join):
            continue
        if join.strip().lower() == "and" and not _BETWEEN_RE.search(text[: a.start]):
            continue  # "X and Y" is two dates; "between X and Y" is a range
        lo = min(s[0] for s in a.spans + b.spans)
        hi = max(s[1] for s in a.spans + b.spans)
        if overlaps(lo, hi):
            out.append(Finding("range", a.start, text[a.start : b.end]))
    for obj in _JSON_OBJECT_RE.finditer(text):
        pairs: dict[str, str] = {}
        for p in _JSON_PAIR_RE.finditer(obj.group(0)):
            pairs.setdefault(p[1].lower(), p[2])
        for k_lo, k_hi in _JSON_RANGE_KEYS:
            lo_e, hi_e = _expressions(pairs.get(k_lo, "")), _expressions(pairs.get(k_hi, ""))
            if lo_e and hi_e:
                lo = min(s[0] for s in lo_e[0].spans)
                hi = max(s[1] for s in hi_e[0].spans)
                if overlaps(lo, hi):
                    out.append(Finding("json_range", obj.start(), obj.group(0)[:160]))
                    break
    out.sort(key=lambda f: (f.start, f.form))
    return out


#: The card fields an operator RECORD fills (``hunt_cycle.FREEZE_OPERATOR_FIELDS``): a
#: validate card's window id and holdout range name the holdout BY CONSTRUCTION and are
#: checked against the operator's record (``hunt._validate_window``); they are not text a
#: generator wrote, so the freeze ban does not read them (pinned equal to the cycle's).
FREEZE_OPERATOR_FIELDS = ("window_id", "holdout", "season_id")


def freeze_problems(
    spec: Mapping[str, Any], card: Mapping[str, Any], *, canonical: Callable[[Any], str],
    split: CryptoSplit | None = None,
) -> list[str]:  # fmt: skip
    """The ban at FREEZE (``hunt.freeze_problems``; fold 2, tau M1): a crypto ``spec`` and
    ``card`` as the receipt serializes them (``canonical``: ``hunt._canonical``, the bytes
    ``hunt.spec_digest`` hashes; and the same JSON with non-ASCII unescaped) must not name
    the holdout. A hand-written spec or card reaches ``run_spec --validate`` without passing
    the cycle's chokepoints, so freeze reads it too. The card's
    :data:`FREEZE_OPERATOR_FIELDS` are not read. ``[]`` for any other domain (not read)."""
    domain = str(spec.get("domain") or "")
    if domain != STEERING_DOMAIN:
        return []
    card_text = {k: v for k, v in card.items() if k not in FREEZE_OPERATOR_FIELDS}
    texts: dict[str, str] = {}
    for what, obj in (("the spec", spec), ("the card (operator fields excluded)", card_text)):
        texts[f"{what}, canonical"] = canonical(obj)
        texts[f"{what}, unescaped"] = json.dumps(obj, sort_keys=True, ensure_ascii=False,
                                                 separators=(",", ":"), default=str)  # fmt: skip
    for where, text in texts.items():
        try:
            check_generator_text(text, domain=domain, where=where, split=split)
        except CryptoHoldoutSteering as exc:
            return [str(exc)]
    return []


def check_generator_text(
    text: str, *, domain: str, where: str, split: CryptoSplit | None = None
) -> None:
    """Refuse generator-facing ``text`` of ``domain`` that names the crypto holdout (module
    docstring). A non-crypto ``domain`` returns without reading ``text``."""
    if domain != STEERING_DOMAIN:
        return
    found = steering_findings(text, *holdout_window(split))
    if found:
        raise CryptoHoldoutSteering(where, found)
