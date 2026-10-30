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
  ``4 July 2026``, ``4 Jul 26``, ``04-Jul-26``, ``Jul 4 '26``, ``04JUL2026``, and year first
  (fold 3) ``2026-Jul-04``, ``2026 July 4``, ``2026/Jul/4th``;
* ``dotted`` (fold 3): ``04.07.2026``, ``7.4.2026``. THE DOTTED RULE: ``D.M.YYYY`` or
  ``M.D.YYYY`` (1-2 digit fields, a four-digit ``20YY`` year), not inside a longer dotted
  run, read BOTH ways like ``us``; any other dotted run is a version and passes (``1.26.4``,
  ``2026.1``, ``7.4.26``, ``1.7.4.2026``); ``2026.07.04`` is ``iso``;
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
* ``month_range`` (fold 3): a month-name range sharing ONE year, whose span overlaps:
  ``June–November 2026``, ``Jun-Nov 2026``, ``June to November 2026``, ``between June and
  November 2026``, ``Oct 1-19, 2026``, ``Jun 1 - Nov 1 2026``, ``1–30 June 2026``, ``1 June
  – 30 November 2026`` (an end before its start wraps the year, read both ways:
  ``Nov–Feb 2026``);
* ``range``: two date expressions of ANY form above joined by ``..``, ``...``, ``…``,
  ``~``, ``/``, a dash or ``--``, an arrow, ``to`` / ``through`` / ``thru`` / ``until`` /
  ``till``, ``between X and Y``, or a comma under THE COMMA RULE (fold 3: ``X, Y``, the
  comma optionally between quotes as in a JSON array ``["X", "Y"]``, is a range only as a
  TWO-item list: no date expression comma-joined directly before ``X`` or after ``Y``;
  three or more comma-joined dates are a list of days, each read alone), whose span
  overlaps the holdout although neither endpoint is in it (``2026-06-01..2026-11-01``,
  ``June 2026 through October 2026``, ``2026-05..2026-11``, ``20260601..20261101``,
  ``2026-06-01, 2026-11-01``); ``json_range``: a JSON object with ``start``/``end`` (or
  ``from``/``to``, ``start_date``/``end_date``, ``begin``/``end``, ``lo``/``hi``) date
  (or epoch) values in any key order, quotes escaped or not (the repo's
  ``inspired_by_data_seen`` shape, as canonical JSON serializes it), whose span overlaps.
  Since fold 3 every JSON object is DECODED (``json.JSONDecoder().raw_decode`` at each
  ``{``, escaped quotes unescaped as a fallback, a string holding JSON decoded again) and
  the pair is read within each object AT ANY DEPTH, so an object that also holds a nested
  object is read; a start and an end in DIFFERENT objects are not a pair.

An expression inside a longer one is read as part of it (``June 2026`` inside
``21 June 2026`` is that day).

KNOWN LIMITS (not refused; each probed at fold 3): an open-ended or relative phrase
(``since 2026-06-01``, ``after 2026-06-21``, ``the 120 days before 2026-10-20``); a year
alone (``2026``); a date or a month-day range with no year (``July 4``, ``Jun 1 - Nov 1``,
``Jul 26``: TRAIN has 2025's); an ISO week (``2026-W30``) or ordinal day (``2026-185``); a
dotted run outside THE DOTTED RULE (``1.7.4.2026``); a list of three or more comma-joined
dates (``2026-05-01, 2026-06-01, 2026-11-01``) and ``X and Y`` without ``between``; a
range joined by any other words (``2026-06-01 up to 2026-11-01``); a mixed-order
month-name range (``June – 30 November 2026``); a JSON start and end in different
objects, or under keys other than the pairs above; a start/end object that does not
decode as JSON AND holds a nested object (e.g. a trailing comma plus a nested object,
``{"start": "2026-06-01", "end": "2026-11-01", "m": {"a": 1},}``: the innermost-object
regex never sees an object holding another); a Python-dict (single-quoted) spelling of the
pair (``{'start': '2026-06-01', 'end': '2026-11-01'}``, nested or not); spelled-out or
non-English days and months (``July fourth, 2026``, ``July the 4th, 2026``, ``Juli 4 2026``);
(fold 5) a space-separated numeric date ``2026 08 03``.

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
The refusal is ACTIONABLE (fold 3, tau 2026-10-29): it names ``where``, the forms matched,
each match's text (cut at :data:`MESSAGE_TEXT_MAX`) and offset, and says to use explicit
ISO dates/ranges within TRAIN (``<=`` the split's ``train_end``) or forward (``>=`` its
``forward_start``), both read from the split and rendered ISO.
"""

from __future__ import annotations

import bisect
import json
import re
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any

from sibyl.civil import Basis, civil_day
from sibyl.research.hunt_crypto_split import CryptoSplit, load_crypto_split

CRYPTO_HOLDOUT_STEERING = "CRYPTO_HOLDOUT_STEERING"
#: Fold 5 (tau): a text over :data:`STEERING_TEXT_MAX_BYTES` is refused unread.
CRYPTO_STEERING_TEXT_TOO_LARGE = "CRYPTO_STEERING_TEXT_TOO_LARGE"
#: Fold 5 (tau): a text nested past the interpreter's recursion limit (a RecursionError
#: anywhere in the scan) is refused, never a crash.
CRYPTO_STEERING_TEXT_TOO_DEEP = "CRYPTO_STEERING_TEXT_TOO_DEEP"
#: The largest text the ban reads, in UTF-8 bytes, before and after normalising (fold 5,
#: tau: 512 KB of ``{ a `` took 15.9 s). A generator-facing card or prompt that large is
#: itself a bug; the largest committed one is far below it (PR #2758 fold 5).
STEERING_TEXT_MAX_BYTES = 256 * 1024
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
#: Year first with a month name (fold 3): ``2026-Jul-04``, ``2026 July 4``, ``2026/Jul/4th``.
_YMD_NAME_RE = re.compile(
    rf"(?i){_NB}{_Y4}[-/._\s]+({_MON_ALT})\.?[-/._\s]+([0-9]{{1,2}}){_ORD}{_NA}"
)
#: THE DOTTED RULE (fold 3): ``D.M.YYYY`` or ``M.D.YYYY`` (1-2 digit fields, a four-digit
#: ``20YY`` year), not inside a longer dotted run, read both ways like ``us``. Any other
#: dotted run is a version and passes (``1.26.4``, ``2026.1``, ``7.4.26``, ``1.7.4.2026``).
_DOTTED_RE = re.compile(
    r"(?<![0-9A-Za-z])(?<![0-9]\.)([0-9]{1,2})\.([0-9]{1,2})\.(20[0-9]{2})"
    r"(?![0-9A-Za-z]|\.[0-9])"
)
#: What joins the two ends of a month-name range sharing one year (fold 3).
_MR_JOIN = (
    r"\s*(?:\.\.\.?|…|~|～|/|–|—|-{1,2}|→|->|\bto\b|\bthrough\b|\bthru\b|\buntil\b"
    r"|\btill\b|\band\b)\s*"
)
_MR_SEP = r"(?:\s*,\s*|[\s-]+|\s*(?=['’]))"
_MR_YEAR = r"(?:(?P<y4>20[0-9]{2})|['’](?P<y2>[0-9]{2}))"
#: A month-name range sharing ONE year, month first (fold 3): ``June–November 2026``,
#: ``Jun-Nov 2026``, ``June to November 2026``, ``Oct 1-19, 2026``, ``Jun 1 - Nov 1 2026``.
_MONTH_RANGE_RE = re.compile(
    rf"(?i)\b(?P<m1>{_MON_ALT})\.?(?:[\s-]*(?P<d1>[0-9]{{1,2}}){_ORD})?(?P<join>{_MR_JOIN})"
    rf"(?:(?P<m2>{_MON_ALT})\.?)?(?:[\s-]*(?P<d2>[0-9]{{1,2}}){_ORD})?{_MR_SEP}{_MR_YEAR}(?![0-9])"
)
#: The same, day first: ``1–30 June 2026``, ``1 June – 30 November 2026``.
_MONTH_RANGE_DMY_RE = re.compile(
    rf"(?i)(?<![0-9A-Za-z])(?<![0-9][-/._])(?P<d1>[0-9]{{1,2}}){_ORD}"
    rf"(?:[\s-]+(?P<m1>{_MON_ALT})\.?)?(?P<join>{_MR_JOIN})"
    rf"(?P<d2>[0-9]{{1,2}}){_ORD}[\s-]+(?P<m2>{_MON_ALT})\.?{_MR_SEP}{_MR_YEAR}(?![0-9])"
)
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
    r"(?i)\s*(?:\.\.\.?|…|~|～|/|–|—|-{1,2}|→|->|to|through|thru|until|till|and)\s*"
)
#: THE COMMA RULE (fold 3): ``X, Y`` (the comma optionally between quotes, as in a JSON
#: array ``["X", "Y"]``) joins a range only when it is a TWO-item list: no date expression
#: is comma-joined directly before ``X`` or after ``Y``. Three or more comma-joined dates
#: are a list of days, each read alone.
#: Written so no two whitespace runs are adjacent (fold 6): ``\s*(q)?\s*`` backtracked
#: quadratically over a long whitespace join with no comma; ``\s*(q\s*)?`` reads the same.
_COMMA_JOIN_RE = re.compile(r"\s*(?:\\*[\"']\s*)?,\s*(?:\\*[\"']\s*)?")
#: An innermost JSON object (no nested braces), and a ``"key": "value"`` pair in it (the
#: quotes optionally backslash-escaped: JSON inside a JSON string). Fold 3: every JSON object
#: is ALSO decoded (:func:`_json_objects`) and its start/end pairs read at any depth; this
#: innermost-object pass is kept for text that does not decode (a trailing comma).
_JSON_OBJECT_RE = re.compile(r"\{[^{}]*\}")
_JSON_PAIR_RE = re.compile(r'(?<!\\)\\*"([A-Za-z_]+)\\*"\s*:\s*\\*"([^"\\]*)\\*"')
_JSON_RANGE_KEYS = (("start", "end"), ("from", "to"), ("start_date", "end_date"),
                    ("begin", "end"), ("lo", "hi"))  # fmt: skip
_JSON_DECODER = json.JSONDecoder()
#: Both start only at the FIRST backslash of a run (fold 6): a match is leftmost and
#: greedy, so it never starts inside a run anyway, and a try at every position of a long
#: run of backslashes with no quote after it was quadratic.
_ESCAPED_QUOTE_RE = re.compile(r'(?<!\\)\\+"')
#: The first window :func:`_decode_at` decodes in (fold 5), growing 4x on a truncation.
_DECODE_WINDOW = 1024
#: A decode failure this close to a window's end may be the window's (a cut literal,
#: ``-Infinity``, a ``\uXXXX\uXXXX`` pair); one further in is the text's own.
_TRUNCATION_MARGIN = 16
#: How much a :func:`_json_objects` scan may decode beyond each attempt's first window:
#: this many times its text's length, plus :data:`_DECODE_SLACK` characters. Real JSON
#: never nears it (a decoded object is skipped whole; a growing window costs about 4x the
#: object once); unclosed nesting re-read from every inner ``{`` does (``{"a":[0,...`` at
#: depth 2,600 cost 7 s), and is refused :data:`CRYPTO_STEERING_TEXT_TOO_DEEP`.
_DECODE_BUDGET_FACTOR = 16
_DECODE_SLACK = 64 * 1024
#: JSON's whitespace (RFC 8259): what may separate ``{`` from its first key or ``}``.
_JSON_WS = " \t\n\r"
#: The Unicode dash class (fold 5): U+2010..U+2015 and U+2212 MINUS SIGN read as ``-``.
_DASHES = dict.fromkeys([*range(0x2010, 0x2016), 0x2212], "-")
#: How deep a JSON string holding JSON is decoded again (``json.dumps`` of a ``json.dumps``).
_JSON_STRING_DEPTH = 4
#: The longest matched text the refusal message quotes (the rest is cut, marked ``…``).
MESSAGE_TEXT_MAX = 80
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

    def __init__(
        self, where: str, findings: list[Finding], *, train_end: date, forward_start: date
    ) -> None:
        self.where = where
        self.findings = findings
        forms = ", ".join(sorted({f.form for f in findings}))
        shown = "; ".join(
            f"{f.form} {f.text[:MESSAGE_TEXT_MAX]!r}"
            f"{'…' if len(f.text) > MESSAGE_TEXT_MAX else ''} at offset {f.start}"
            for f in findings[:5]
        )
        more = f" (+{len(findings) - 5} more)" if len(findings) > 5 else ""
        super().__init__(
            f"{CRYPTO_HOLDOUT_STEERING}: {where} names the crypto holdout"
            f" (ADR-032 Amendment 2026-10-29 (c)); forms matched: {forms}; {shown}{more}"
            " (offsets in the normalised text)."
            f" To fix: use explicit ISO dates/ranges within TRAIN (<= {train_end.isoformat()})"
            f" or forward (>= {forward_start.isoformat()})"
        )


class CryptoSteeringTextTooLarge(CryptoHoldoutSteering):
    """A crypto text over :data:`STEERING_TEXT_MAX_BYTES` (fold 5): refused, not read."""

    code = CRYPTO_STEERING_TEXT_TOO_LARGE

    def __init__(self, where: str, size: int, *, normalised: bool = False) -> None:
        self.where = where
        self.findings = []
        what = "once normalised (NFKC) " if normalised else ""
        ValueError.__init__(
            self,
            f"{CRYPTO_STEERING_TEXT_TOO_LARGE}: {where} is {size} bytes of UTF-8 {what}(the"
            f" steering ban reads at most {STEERING_TEXT_MAX_BYTES}; ADR-032 Amendment"
            " 2026-10-29 (c)): a generator-facing text that large is itself a bug",
        )


class CryptoSteeringTextTooDeep(CryptoHoldoutSteering):
    """A RecursionError anywhere in the scan of a crypto text (fold 5): refused."""

    code = CRYPTO_STEERING_TEXT_TOO_DEEP

    def __init__(self, where: str, size: int) -> None:
        self.where = where
        self.findings = []
        ValueError.__init__(
            self,
            f"{CRYPTO_STEERING_TEXT_TOO_DEEP}: {where} ({size} bytes of UTF-8) is nested too"
            " deep for the steering ban to read (a RecursionError, or unclosed JSON nesting"
            f" past {_DECODE_BUDGET_FACTOR}x its length to decode; ADR-032 Amendment"
            " 2026-10-29 (c)): refused",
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


def _month_range_spans(m: re.Match[str]) -> tuple[tuple[date, date], ...]:
    """The day ranges a month-name range sharing one year can be read as (fold 3). A side
    with no month takes the other's; with no day, its month's first (start) or last (end)
    day. An end before its start wraps the year (``Nov–Feb 2026``), read both ways."""
    if m["m1"] is None and m["m2"] is None:
        return ()
    if m["m2"] is None and (m["d1"] is None or m["d2"] is None):
        return ()  # "Jun-21, 2026" is a day (month_name), not a range
    y = _year(m["y4"], m["y2"])
    m1 = _MONTH_NAMES[(m["m1"] or m["m2"]).lower()]
    m2 = _MONTH_NAMES[(m["m2"] or m["m1"]).lower()]

    def ends(y1: int, y2: int) -> tuple[date, date] | None:
        lo = _date(y1, m1, int(m["d1"])) if m["d1"] else _month_span(y1, m1)[0]
        hi = _date(y2, m2, int(m["d2"])) if m["d2"] else _month_span(y2, m2)[1]
        return None if lo is None or hi is None else (lo, hi)

    same = ends(y, y)
    if same is None:
        return ()
    if same[0] <= same[1]:
        return (same,)
    if m["m2"] is None or m1 == m2:
        return ()  # "Oct 19-5, 2026": no such range
    wraps = (ends(y - 1, y), ends(y, y + 1))
    return tuple(w for w in wraps if w is not None)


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
    for m in _YMD_NAME_RE.finditer(text):
        add("month_name", m, _day(_date(int(m[1]), _MONTH_NAMES[m[2].lower()], int(m[3]))))
    for m in _DOTTED_RE.finditer(text):
        a, b, y = int(m[1]), int(m[2]), int(m[3])
        add("dotted", m, tuple(dict.fromkeys(_day(_date(y, a, b)) + _day(_date(y, b, a)))))
    for rx in (_MONTH_RANGE_RE, _MONTH_RANGE_DMY_RE):
        for m in rx.finditer(text):
            if m["join"].strip().lower() == "and" and not _after_between(text, m.start()):
                continue  # "June and November 2026" is a month and a month-year
            add("month_range", m, _month_range_spans(m))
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


def _brace_matches(text: str) -> dict[int, int]:
    """The index of the ``}`` that balances each ``{`` (plain brace counting, as the
    :func:`_json_objects` fallback reads it), from ONE forward scan; an unclosed ``{`` has
    no entry. Linear in ``len(text)``: the fallback no longer rescans to the end per ``{``."""
    out: dict[int, int] = {}
    stack: list[int] = []
    for j, ch in enumerate(text):
        if ch == "{":
            stack.append(j)
        elif ch == "}" and stack:
            out[stack.pop()] = j
    return out


def normalise(text: str) -> str:
    """The text the ban reads (fold 5): ``unicodedata.normalize("NFKC", text)`` (fullwidth
    digits and hyphen to ASCII, ``…`` to ``...``), then the Unicode dash class U+2010..U+2015
    and U+2212 to ``-``. Every :class:`Finding` offset is into THIS text."""
    return unicodedata.normalize("NFKC", text).translate(_DASHES)


def _utf8_size(text: str) -> int:
    return len(text.encode("utf-8", "surrogatepass"))


class _DecodeBudgetExceeded(RecursionError):
    """A JSON scan past its decode budget (:data:`_DECODE_BUDGET_FACTOR`): refused as too
    deep by :func:`check_generator_text`, like the RecursionError it stands in for."""


def _decode_at(s: str, p: int, budget: list[int] | None = None) -> tuple[Any, int] | None:
    """``json.JSONDecoder().raw_decode(s, p)`` (``None`` where it raises JSONDecodeError;
    a RecursionError propagates), decoded in a window from ``p`` that grows 4x only while a
    failure may be the window's cut (fold 5): a failure's error object counts lines over
    the text it is handed, so a failing decode costs its window, never the whole prefix.
    The same verdict: a decode that completes in a window completes identically in ``s``,
    and a failure before the window's last :data:`_TRUNCATION_MARGIN` characters (other
    than an unterminated string) did not read past it. ``budget`` (a one-item list) is
    charged each grown window's length; past zero, :class:`_DecodeBudgetExceeded`."""
    w = _DECODE_WINDOW
    while True:
        hi = min(len(s), p + w)
        chunk = s[p:hi]
        if budget is not None and w > _DECODE_WINDOW:
            budget[0] -= len(chunk)
            if budget[0] < 0:
                raise _DecodeBudgetExceeded("the JSON scan's decode budget")
        try:
            obj, end = _JSON_DECODER.raw_decode(chunk)
        except json.JSONDecodeError as exc:
            if hi >= len(s) or (
                exc.pos < len(chunk) - _TRUNCATION_MARGIN
                and not exc.msg.startswith("Unterminated string")
            ):  # fmt: skip
                return None
            w *= 4
            continue
        return obj, p + end


def _may_open_object(s: str, p: int) -> bool:
    """Whether a JSON object can start at ``s[p] == "{"``: its first non-whitespace
    character after ``{`` is ``"`` (a key) or ``}``. Else every decode there fails."""
    q = p + 1
    while q < len(s) and s[q] in _JSON_WS:
        q += 1
    return q < len(s) and s[q] in '"}'


class _Unescaped:
    """``text`` with every backslash-escaped quote (:data:`_ESCAPED_QUOTE_RE`) unescaped,
    built ONCE (fold 5: fold 4 re-substituted each ``{``'s balanced span), with the map from
    a ``text`` index outside any escape to its index in the unescaped text."""

    def __init__(self, text: str) -> None:
        self.starts: list[int] = []
        self.ends: list[int] = []
        self.removed: list[int] = []  # characters removed by the escapes up to each end
        parts: list[str] = []
        last = gone = 0
        for m in _ESCAPED_QUOTE_RE.finditer(text):
            parts.append(text[last : m.start()])
            parts.append('"')
            gone += (m.end() - m.start()) - 1
            self.starts.append(m.start())
            self.ends.append(m.end())
            self.removed.append(gone)
            last = m.end()
        parts.append(text[last:])
        self.text = "".join(parts)

    def has_escape(self, lo: int, hi: int) -> bool:
        """Whether an escape starts in ``text[lo:hi]``."""
        k = bisect.bisect_left(self.starts, lo)
        return k < len(self.starts) and self.starts[k] < hi

    def index(self, i: int) -> int:
        k = bisect.bisect_right(self.ends, i)
        return i - (self.removed[k - 1] if k else 0)


def _json_objects(text: str) -> list[tuple[int, int, Any]]:
    """``(start, end, object)`` for each JSON object in ``text`` not inside an earlier one:
    ``json.JSONDecoder().raw_decode`` at each ``{``; if that fails, the balanced ``{...}``
    from there with its backslash-escaped quotes unescaped (JSON inside a JSON string).

    Bounded (fold 5; the same objects as fold 4's, pinned by a reference and a fuzz): a
    ``{`` no key or ``}`` follows is skipped (no decode can succeed there); a decode runs in
    a growing window (:func:`_decode_at`); the unescaped text is built once, and the
    fallback decodes in it only for a span holding an escape (without one it IS the failed
    decode) and accepts only an object ending exactly at the span's ``}``. Grown windows
    are charged to one budget (:data:`_DECODE_BUDGET_FACTOR`); past it the scan raises
    :class:`_DecodeBudgetExceeded` (a RecursionError): unclosed nesting, refused."""
    out: list[tuple[int, int, Any]] = []
    budget = [_DECODE_BUDGET_FACTOR * len(text) + _DECODE_SLACK]
    close = _brace_matches(text)
    unesc = _Unescaped(text) if "\\" in text else None
    i = 0
    while (p := text.find("{", i)) != -1:
        hit = _decode_at(text, p, budget) if _may_open_object(text, p) else None
        obj, end = hit if hit is not None else (None, p)
        if hit is None and unesc is not None and (j := close.get(p)) is not None:
            if unesc.has_escape(p, j + 1):
                up, uj = unesc.index(p), unesc.index(j)
                if _may_open_object(unesc.text, up):
                    alt = _decode_at(unesc.text, up, budget)
                    if alt is not None and alt[1] == uj + 1:
                        obj, end = alt[0], j + 1
        if not isinstance(obj, dict):
            i = p + 1
            continue
        out.append((p, end, obj))
        i = end
    return out


def _json_dicts(obj: Any, depth: int) -> list[dict[str, str]]:
    """Every object in a decoded JSON value, at any depth, as ``{lower-cased key: scalar
    value as text}`` (a start/end pair is read within ONE object); a string holding JSON is
    decoded again, :data:`_JSON_STRING_DEPTH` levels deep."""
    out: list[dict[str, str]] = []
    if isinstance(obj, dict):
        out.append({
            str(k).lower(): str(v) for k, v in obj.items()
            if isinstance(v, str | int | float) and not isinstance(v, bool)
        })  # fmt: skip
        for v in obj.values():
            out.extend(_json_dicts(v, depth))
    elif isinstance(obj, list):
        for v in obj:
            out.extend(_json_dicts(v, depth))
    elif isinstance(obj, str) and "{" in obj and depth < _JSON_STRING_DEPTH:
        for _, _, inner in _json_objects(obj):
            out.extend(_json_dicts(inner, depth + 1))
    return out


def _inside_longer(exprs: list[_Expr]) -> list[bool]:
    """For each of ``exprs`` (sorted by start, then longest first), whether it lies inside a
    LONGER one, in one pass (fold 5; fold 4 compared every pair): an earlier expression, or
    one starting with it and longer, reaching its end. Identical spans are adjacent and
    contain each other only when one is longer, so the reach is taken before each run."""
    out: list[bool] = []
    reach = -1  # the furthest end among the expressions before the current span's run
    k = 0
    while k < len(exprs):
        span = (exprs[k].start, exprs[k].end)
        run = k
        while run < len(exprs) and (exprs[run].start, exprs[run].end) == span:
            out.append(reach >= span[1])
            run += 1
        reach = max(reach, span[1])
        k = run
    return out


def _after_between(text: str, at: int) -> bool:
    """Whether ``text[:at]`` ends in the word ``between`` and whitespace (``(?i)\\bbetween\\s*$``
    over the prefix), read backwards from ``at`` (fold 5: the regex rescanned the prefix)."""
    j = at
    while j > 0 and text[j - 1].isspace():
        j -= 1
    if j < 7 or text[j - 7 : j].lower() != "between":
        return False
    return j == 7 or not (text[j - 8].isalnum() or text[j - 8] == "_")


def steering_findings(text: str, holdout_start: date, holdout_end: date) -> list[Finding]:
    """Every holdout-naming match in ``text`` (any domain: the caller gates), in text order.
    ``text`` is read :func:`normalise`-d: each finding's offset and text are the normalised
    text's (fold 5). A RecursionError (JSON nested past the recursion limit) propagates;
    :func:`check_generator_text` refuses it."""
    text = normalise(text)

    def overlaps(lo: date, hi: date) -> bool:
        return lo <= holdout_end and hi >= holdout_start

    exprs = _expressions(text)
    # An expression inside a longer one is read as part of it ("June 2026" in "21 June 2026"
    # is the day, not the month); one that only partly overlaps another is read alone.
    inside = _inside_longer(exprs)
    out = [
        Finding(e.form, e.start, e.text) for e, nested in zip(exprs, inside, strict=True)
        if not nested and any(overlaps(*s) for s in e.spans)
    ]  # fmt: skip
    seq = _outermost(exprs)
    pairs = list(zip(seq, seq[1:], strict=False))
    joins = [text[a.end : b.start] for a, b in pairs]
    comma = [_COMMA_JOIN_RE.fullmatch(j) is not None for j in joins]
    for i, (a, b) in enumerate(pairs):
        if comma[i]:
            # THE COMMA RULE: a two-item list only (a third comma-joined date on either side
            # makes it a list of days, each read alone)
            if (i > 0 and comma[i - 1]) or (i + 1 < len(pairs) and comma[i + 1]):
                continue
        elif not _RANGE_JOIN_RE.fullmatch(joins[i]):
            continue
        elif joins[i].strip().lower() == "and" and not _after_between(text, a.start):
            continue  # "X and Y" is two dates; "between X and Y" is a range
        lo = min(s[0] for s in a.spans + b.spans)
        hi = max(s[1] for s in a.spans + b.spans)
        if overlaps(lo, hi):
            out.append(Finding("range", a.start, text[a.start : b.end]))

    def json_overlaps(values: Mapping[str, str]) -> bool:
        for k_lo, k_hi in _JSON_RANGE_KEYS:
            if k_lo not in values or k_hi not in values:
                continue  # a missing key reads as "" (no expression): fold 5 skips the scan
            # a decoded value can carry an escaped dash or digit (``\\u2013``): normalised too
            lo_e = _expressions(normalise(values[k_lo]))
            hi_e = _expressions(normalise(values[k_hi]))
            if lo_e and hi_e:
                lo = min(s[0] for s in lo_e[0].spans)
                hi = max(s[1] for s in hi_e[0].spans)
                if overlaps(lo, hi):
                    return True
        return False

    decoded = _json_objects(text)
    # every decodable JSON object, its start/end pairs read in EACH object at any depth
    for start, end, obj in decoded:
        if any(json_overlaps(d) for d in _json_dicts(obj, 0)):
            out.append(Finding("json_range", start, text[start:end][:160]))
    # and every innermost object outside them (one that does not decode: a trailing comma)
    starts = [start for start, _, _ in decoded]  # in text order, never overlapping
    for m in _JSON_OBJECT_RE.finditer(text):
        k = bisect.bisect_right(starts, m.start()) - 1
        if k >= 0 and m.start() < decoded[k][1]:
            continue
        found: dict[str, str] = {}
        for p in _JSON_PAIR_RE.finditer(m.group(0)):
            found.setdefault(p[1].lower(), p[2])
        if json_overlaps(found):
            out.append(Finding("json_range", m.start(), m.group(0)[:160]))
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
    docstring). A non-crypto ``domain`` returns without reading ``text``.

    Bounded (fold 5): a text over :data:`STEERING_TEXT_MAX_BYTES` UTF-8 bytes, raw or
    normalised, refuses :class:`CryptoSteeringTextTooLarge` unread; a RecursionError
    anywhere in the scan refuses :class:`CryptoSteeringTextTooDeep`. Both are
    :class:`CryptoHoldoutSteering` (``.code`` names which)."""
    if domain != STEERING_DOMAIN:
        return
    size = _utf8_size(text)
    if size > STEERING_TEXT_MAX_BYTES:  # before any scan, normalising included
        raise CryptoSteeringTextTooLarge(where, size)
    norm = normalise(text)
    if (n := _utf8_size(norm)) > STEERING_TEXT_MAX_BYTES:  # NFKC can expand 18x
        raise CryptoSteeringTextTooLarge(where, n, normalised=True)
    s = split if split is not None else load_crypto_split()
    try:
        found = steering_findings(norm, *holdout_window(s))
    except RecursionError:
        raise CryptoSteeringTextTooDeep(where, size) from None
    if found:
        raise CryptoHoldoutSteering(where, found, train_end=s.train_end,
                                    forward_start=s.forward_start)  # fmt: skip
