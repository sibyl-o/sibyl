"""The crypto holdout STEERING BAN (ADR-032 Amendment 2026-10-29 (c); operator dro, 2026-10-29:
"Keep it, disclose, require forward").

WHY. The crypto holdout (2026-06-22..2026-10-19, ``configs/hunt/crypto_split.toml``) was seen
in aggregate before the hunt: gmk's ``alpha_event_ledger`` holds crypto predictions and
settlements through 2026-08-29, and repo fixtures carry holdout-dated outcomes
(``docs/process/2026-10-29-crypto-holdout-exposure.md``). What the holdout can still certify
is GENERATOR NON-ADAPTIVITY: the generator never sees it. This module is that guarantee's
textual half: no generator-facing text of the crypto domain may name the holdout's days.

THE RULE. :func:`check_generator_text` raises :class:`CryptoHoldoutSteering`
(``CRYPTO_HOLDOUT_STEERING``) when ``domain == "crypto"`` and the text contains any of:

* ``ticker``: a KXBTC*/KXETH* ticker or event (``KXBTC-26JUL0417``, ``-B64875`` or not; a
  file-name spelling ``kxbtc_26jul0417`` too) whose ``YYMONDD`` lies in the holdout;
* ``token``: a bare ``YYMONDD[HH]`` event token (``26JUL04``, ``26JUL0417``) in the holdout;
* a calendar date in the holdout: ``iso`` (``2026-07-04``, ``2026/07/04``, also inside a
  timestamp), ``compact`` (``20260704``, exactly 8 digits), ``us`` (``07/04/2026``,
  ``7/4/2026``, ``07-04-2026``, ``07/04/26``; read D/M/Y only when M/D/Y is not a date),
  ``month_name`` (``Jul 4 2026``, ``July 4, 2026``, ``Oct. 19th 2026``, ``4 July 2026``);
* ``epoch_s``: a 10-digit epoch second whose America/New_York date is in the holdout;
* ``range``: two ISO dates joined by ``..``, ``/``, a dash or ``to``/``through``/``thru``
  whose span OVERLAPS the holdout (a range straddling it has no endpoint inside it);
* ``month``: a month wholly inside the holdout (``July 2026``, ``Aug 2026``, ``2026-08``);
  June and October 2026 are partly TRAIN / forward and are not refused by month alone.

PRECISION (the edges are pinned both sides in the tests). The window is read from the split
(:func:`holdout_window`), never hard-coded, so ``2026-06-21`` and ``2026-10-20`` pass and
``2026-06-22`` and ``2026-10-19`` refuse in every form. The excluded day 2026-07-15 is inside
the holdout (it is excluded from the STORE) and is refused. Not refused: a date with no year
(``July 4``: TRAIN has 2025-07-04 too), a digit run inside an alphanumeric run (a sha), an
ISO week (``2026-W30``), dotted versions.

THE DOMAIN. The ban reads only crypto text: for any other domain :func:`check_generator_text`
returns without reading it. A weather or NFL packet names its own days inside 06-22..10-19
(each domain has its own split), and a non-crypto generator proposes no crypto spec, so its
text cannot steer a crypto holdout read.

THE CHOKEPOINTS (pinned by ``tests/unit/research/test_hunt_crypto_steering.py``):
``hunt_cycle.generator_request`` (the generator's system prompt, its rendered user prompt and
every packet card, before the request is recorded or sent) and ``hunt_packets.write_packet``
(every card and ``packet.json``, before the packet directory exists). The checker reports a
match's FORM, offset and matched text only: the text is a date or ticker, never an outcome.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime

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
_TICKER_RE = re.compile(
    rf"(?i){_NB}KX(?:BTC|ETH)[A-Z]*[-_]([0-9]{{2}})({_MON3_ALT})([0-9]{{2}})(?:[0-9]{{2}})?"
    r"(?![0-9])"
)
_TOKEN_RE = re.compile(rf"(?i){_NB}([0-9]{{2}})({_MON3_ALT})([0-9]{{2}})(?:[0-9]{{2}})?{_NA}")
_ISO = r"(20[0-9]{2})[-/]([0-9]{1,2})[-/]([0-9]{1,2})"
_ISO_RE = re.compile(rf"(?<![0-9]){_ISO}(?![0-9])")
_COMPACT_RE = re.compile(rf"{_NB}(20[0-9]{{2}})([0-9]{{2}})([0-9]{{2}}){_NA}")
_US_RE = re.compile(r"(?<![0-9])([0-9]{1,2})([/-])([0-9]{1,2})\2((?:20)?[0-9]{2})(?![0-9/-])")
_ORD = r"(?:st|nd|rd|th)?"
_MDY_RE = re.compile(rf"(?i)\b({_MON_ALT})\.?[\s-]+([0-9]{{1,2}}){_ORD},?[\s-]+(20[0-9]{{2}})\b")
_DMY_RE = re.compile(rf"(?i)\b([0-9]{{1,2}}){_ORD}[\s-]+({_MON_ALT})\.?,?[\s-]+(20[0-9]{{2}})\b")
_MONTH_YEAR_RE = re.compile(rf"(?i)\b({_MON_ALT})\.?,?\s+(20[0-9]{{2}})\b")
_ISO_MONTH_RE = re.compile(r"(?<![0-9A-Za-z/.])(20[0-9]{2})-([0-9]{2})(?![0-9A-Za-z]|-[0-9])")
_EPOCH_RE = re.compile(r"(?<![0-9A-Za-z.])(1[0-9]{9})(?![0-9A-Za-z]|\.[0-9])")
_RANGE_RE = re.compile(
    rf"(?<![0-9]){_ISO}(?:T[0-9:.+Z-]*)?\s*(?:\.\.\.?|/|–|—|\s-\s|\s+(?:to|through|thru)\s+)\s*"
    rf"{_ISO}(?![0-9])",
    re.IGNORECASE,
)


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


def holdout_window(split: CryptoSplit | None = None) -> tuple[date, date]:
    """``(holdout_start, holdout_end)`` of the committed split (or of ``split``)."""
    s = split if split is not None else load_crypto_split()
    return s.holdout_start, s.holdout_end


def _date(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def steering_findings(text: str, holdout_start: date, holdout_end: date) -> list[Finding]:
    """Every holdout-naming match in ``text`` (any domain: the caller gates), in text order."""
    out: list[Finding] = []

    def inside(d: date | None) -> bool:
        return d is not None and holdout_start <= d <= holdout_end

    def add(form: str, m: re.Match[str]) -> None:
        out.append(Finding(form, m.start(), m.group(0)))

    for m in _TICKER_RE.finditer(text):
        if inside(_date(2000 + int(m[1]), _MON3.index(m[2].upper()) + 1, int(m[3]))):
            add("ticker", m)
    for m in _TOKEN_RE.finditer(text):
        if inside(_date(2000 + int(m[1]), _MON3.index(m[2].upper()) + 1, int(m[3]))):
            add("token", m)
    for m in _ISO_RE.finditer(text):
        if inside(_date(int(m[1]), int(m[2]), int(m[3]))):
            add("iso", m)
    for m in _COMPACT_RE.finditer(text):
        if inside(_date(int(m[1]), int(m[2]), int(m[3]))):
            add("compact", m)
    for m in _US_RE.finditer(text):
        a, b, y = int(m[1]), int(m[3]), int(m[4])
        y = y + 2000 if y < 100 else y
        d = _date(y, a, b) or _date(y, b, a)
        if inside(d):
            add("us", m)
    for m in _MDY_RE.finditer(text):
        if inside(_date(int(m[3]), _MONTH_NAMES[m[1].lower()], int(m[2]))):
            add("month_name", m)
    for m in _DMY_RE.finditer(text):
        if inside(_date(int(m[3]), _MONTH_NAMES[m[2].lower()], int(m[1]))):
            add("month_name", m)
    for m in _EPOCH_RE.finditer(text):
        if inside(civil_day(datetime.fromtimestamp(int(m[1]), UTC), Basis.KALSHI_ET)):
            add("epoch_s", m)
    for m in _RANGE_RE.finditer(text):
        lo, hi = _date(int(m[1]), int(m[2]), int(m[3])), _date(int(m[4]), int(m[5]), int(m[6]))
        if lo is not None and hi is not None and lo <= holdout_end and hi >= holdout_start:
            add("range", m)

    def whole_month(y: int, mo: int) -> bool:
        first = date(y, mo, 1)
        last = date(y + (mo == 12), mo % 12 + 1, 1)
        return holdout_start <= first and date.fromordinal(last.toordinal() - 1) <= holdout_end

    for m in _MONTH_YEAR_RE.finditer(text):
        if whole_month(int(m[2]), _MONTH_NAMES[m[1].lower()]):
            add("month", m)
    for m in _ISO_MONTH_RE.finditer(text):
        if 1 <= int(m[2]) <= 12 and whole_month(int(m[1]), int(m[2])):
            add("month", m)
    out.sort(key=lambda f: (f.start, f.form))
    return out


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
