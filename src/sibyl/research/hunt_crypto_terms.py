"""Crypto (KXBTC / KXETH) venue terms and the ADR-031 reality contact R1-R3 (crypto hunt plan
step 2). Pure functions over rows: no network, no database; the one read is the committed
split (``configs/hunt/crypto_split.toml``, once, when no ``split`` is passed).

WHY. Every other gate compares our code to our code. These three compare our reading of the
contract to the venue's own record, so they fail when the WORLD moves (a new index, a new
averaging window, a boundary settled the other way), not when our code moves.

THE VENUE'S TERMS (read from the stored market objects, ``raw_json`` of
``data/crypto_forward_backfill/markets/<SERIES>/<EVENT>.parquet`` on gmk, events closing on or
after 2026-10-20; e.g. ``KXBTC-26OCT2512``):

- ``rules_primary`` (between): "If the simple average of the sixty seconds of CF Benchmarks'
  Bitcoin Real-Time Index (BRTI) before 12 PM EDT is between 71200-71299.99 at 12 PM EDT on
  Oct 25, 2026, then the market resolves to Yes." with ``floor_strike`` 71200,
  ``cap_strike`` 71299.99, subtitle "$71,200 to 71,299.99": a CLOSED interval
  ``floor <= v <= cap`` on the 0.01 grid.
- (less) "... is below 71200 at 12 PM EDT ..." with ``cap_strike`` 71200, subtitle
  "$71,199.99 or below": STRICT ``v < cap``.
- (greater) "... is above 89799.99 at 12 PM EDT ..." with ``floor_strike`` 89799.99, subtitle
  "$89,800 or above": STRICT ``v > floor``.
- ``rules_secondary``: "... At the last minute before expiration, 60 RTI prices are collected.
  The official and final value is the average of these prices."
- ``custom_strike`` ``{"round_digits": "2"}``, ``settlement_timer_seconds`` 60,
  ``price_level_structure`` "linear_cent". KXETH reads the same with "Ethereum Real-Time
  Index (ERTI)".

THE CHECKS. Each takes rows and a REQUIRED ``max_close_date`` (``YYYY-MM-DD``): a row whose
close date (the ET date of the venue ``close_time``; for a ``venue_determination`` row, the ET
date the ticker names) is after it is REFUSED (:class:`RealityRefused`), never filtered. This
is the hook the holdout split (plan step 1b) plugs into: the caller passes the TRAIN end,
and a mis-routed row stops the check instead of being read. Then ``hunt_crypto.
assert_train_only`` runs on the rows (:func:`guard_rows`): a ``max_close_date`` on or before
the split's ``train_end`` makes it a TRAIN read (every row TRAIN-dated), one on or after
``forward_start`` a FORWARD read (every row forward-dated), and one inside the holdout
refuses (``MAX_CLOSE_DATE_IN_HOLDOUT``): no check ever reads a holdout row.

Every :class:`CheckResult` records ``rows_sha256`` (:func:`rows_sha256`: the sha256 of the
rows it checked, each restricted to :data:`ROWSET_FIELDS`, the fields the checks and the
terms read; R2's is its backfill side, ``vd_rows_sha256`` its ``venue_determination``
side): the terms card refuses R1-R3 that did not check the row set its terms were built
from (``REALITY_ROWSET_MISMATCH``).

- :func:`check_r1` (derived vs venue): per event, the outcome derived from
  ``expiration_value`` and the strike fields equals the venue ``result`` on EVERY rung,
  exactly one rung settles YES (venue and derived), the event has one ``expiration_value``,
  and every ``strike_type`` is in :data:`STRIKE_TYPES` (any other fails closed).
- :func:`check_r2` (backfill vs ``venue_determination``): per event present in both, the same
  single YES ticker and the same ``expiration_value``.
- :func:`check_r3` (rules template): the masked ``rules_primary`` / ``rules_secondary`` plus
  the venue's rounding and averaging fields hash to the series' pinned
  :data:`RULES_TEMPLATE_SHA256`. Only strike numbers, the ET hour, the date and ticker-shaped
  tokens are masked (:func:`rules_template`); a new index name, averaging window or rounding
  changes the hash.

Each returns a :class:`CheckResult`: ``X of N`` plus the failing items. ``N == 0`` is NOT a
pass (nothing was checked).
"""

from __future__ import annotations

import functools
import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from sibyl.civil import Basis, civil_day
from sibyl.research.hunt_crypto_split import CryptoSplit, load_crypto_split

ET = ZoneInfo("America/New_York")
SERIES = ("KXBTC", "KXETH")
#: The venue strike types this domain reads; any other fails R1 closed.
STRIKE_TYPES = frozenset({"between", "less", "greater"})
#: Index name per series (rules_primary, quoted in the module docstring).
SETTLEMENT_INDEX = {"KXBTC": "CF Benchmarks' Bitcoin Real-Time Index (BRTI)",
                    "KXETH": "CF Benchmarks' Ethereum Real-Time Index (ERTI)"}  # fmt: skip
#: The ET close hour of the daily (or, on Friday, the weekly) contract: a different contract in
#: the hourly slot, excluded from the v1 population (plan §8 A6).
DAILY_SLOT_ET_HOUR = 17
#: sha256 of :func:`rules_template` per (series, strike_type), read from the stored venue
#: objects of every event closing 2026-10-21 .. 2026-10-26 (the census in the PR body). Two per
#: key, first ``custom_strike`` null ("null custom"), then ``{"round_digits": "2"}``: the
#: venue object carries it from the ``-26OCT2301`` events on and is null before. Any other
#: template fails R3.
RULES_TEMPLATE_SHA256: dict[tuple[str, str], frozenset[str]] = {
    ("KXBTC", "between"): frozenset(
        {
            "9728b21996ce78746a4cff31e6344606a5973eddff9bb66a8e8088573730625d",  # null custom
            "b1b9990481b5a755bd95909a8ab98fab99b935bdd313782217231ec268869fd3",  # round_digits "2"
        }
    ),
    ("KXBTC", "less"): frozenset(
        {
            "36da62cceb41216d85f2782a83e384072f8fdcab955180e04c8af85df25d8ae6",  # null custom
            "3eb4e60106d2ac19718bb4c69a2e42a42caef1fcd22b8736ffd6a9695f09ca84",  # round_digits "2"
        }
    ),
    ("KXBTC", "greater"): frozenset(
        {
            "0e42f0b657d788ebf894de8b6b63fcfd76df96c31bc3c7bb503f7135fa92a039",  # null custom
            "63f9893bfa65b18d1c3a9f0794f8ed741fb8f72029d4ed03c0accc8b4f68740c",  # round_digits "2"
        }
    ),
    ("KXETH", "between"): frozenset(
        {
            "f117fa095bb48084b8a93c3a476c90f527ce37c1afaa58990a8cc89b2fe9effb",  # null custom
            "93c3e3c0c6921daf4827e750cf4982001adec8492eb046fa4b1003a4957efbe3",  # round_digits "2"
        }
    ),
    ("KXETH", "less"): frozenset(
        {
            "6a43e98855f1b6e8e09eaf2cfa97a02e0789fdd69c6f2cfe159bafeaa24f31ac",  # null custom
            "6aca96250e0ad1fea8d946c2691577b59f7a88aefb205798fcdf1d448ce293af",  # round_digits "2"
        }
    ),
    ("KXETH", "greater"): frozenset(
        {
            "730540e9987c45f5817e84c5010e53e26d2f4540f3ada486b2b3640cb6de5ff3",  # null custom
            "6e4a7be6792b628657405c3a9a9b13647567a28cff19c53e461b1a4d4865df8a",  # round_digits "2"
        }
    ),
}
#: The settlement value's grid: the venue's round_digits "2" (and the 0.01 strike grid).
VALUE_QUANTUM = Decimal("0.01")

_TICKER_DATE = re.compile(r"^(\d{2})([A-Z]{3})(\d{2})(\d{2})$")
_MONTH_NAMES = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
_MONTHS = {m: i for i, m in enumerate(_MONTH_NAMES, 1)}
_MAX_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class RealityRefused(ValueError):
    """A check refused its input before checking (a row after ``max_close_date``, an undated
    row, a bad ``max_close_date``)."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class CheckResult:
    """One reality-contact result: ``x`` of ``n`` ``unit`` passed; ``failures`` names each
    failing item. ``passed`` needs ``n > 0``, ``x == n`` and no failure. ``max_close_date``
    is the cap the check refused rows after (None: not recorded; a terms card refuses it,
    as it refuses a cap after its ``train_end`` or ``n == 0``)."""

    check: str
    x: int
    n: int
    unit: str
    failures: tuple[str, ...] = ()
    detail: Mapping[str, int | str] = field(default_factory=dict)
    max_close_date: str | None = None
    #: :func:`rows_sha256` of the rows checked (R2: its backfill side); None: not recorded
    #: (a terms card refuses it, ``REALITY_ROWSET_MISMATCH``).
    rows_sha256: str | None = None
    #: R2 only: :func:`rows_sha256` of the ``venue_determination`` rows it compared against
    #: (the latest row per ticker).
    vd_rows_sha256: str | None = None
    #: R2 only: WHICH determinations it compared against (:data:`VD_SOURCES`): the TRAIN
    #: determination files (``crypto_train_determinations``) or ``venue_determination``.
    vd_source: str | None = None

    @property
    def passed(self) -> bool:
        return self.n > 0 and self.x == self.n and not self.failures

    @property
    def x_of_n(self) -> str:
        return f"{self.x} of {self.n}"

    def to_json(self) -> dict[str, Any]:
        return {
            "check": self.check,
            "passed": self.passed,
            "x_of_n": self.x_of_n,
            "n": self.n,
            "max_close_date": self.max_close_date,
            "rows_sha256": self.rows_sha256,
            "vd_rows_sha256": self.vd_rows_sha256,
            "vd_source": self.vd_source,
            "unit": self.unit,
            "failures": list(self.failures),
            "detail": dict(self.detail),
        }


# ---- dates ---------------------------------------------------------------------------------
def _max_date(max_close_date: str) -> date:
    if not isinstance(max_close_date, str) or not _MAX_DATE.match(max_close_date):
        raise RealityRefused("BAD_MAX_CLOSE_DATE", repr(max_close_date))
    return date.fromisoformat(max_close_date)


def ticker_et_date(ticker: str) -> date | None:
    """The ET close date a crypto ticker names (``KXBTC-26OCT2512`` → 2026-10-25), else None."""
    parts = str(ticker).split("-")
    m = _TICKER_DATE.match(parts[1]) if len(parts) > 1 else None
    if m is None or m.group(2) not in _MONTHS:
        return None
    try:
        return date(2000 + int(m.group(1)), _MONTHS[m.group(2)], int(m.group(3)))
    except ValueError:
        return None


def _close_et(close_time: Any) -> datetime | None:
    if not isinstance(close_time, str):
        return None
    try:
        t = datetime.fromisoformat(close_time.replace("Z", "+00:00"))
    except ValueError:
        return None
    return None if t.tzinfo is None else t.astimezone(ET)


def close_et_date(row: Mapping[str, Any]) -> date | None:
    """The ET date of the row's venue ``close_time``; a row without one (a
    ``venue_determination`` row) is dated by the ET date its ticker names."""
    if "close_time" in row:
        t = _close_et(row.get("close_time"))
        return None if t is None else civil_day(t, Basis.KALSHI_ET)
    return ticker_et_date(str(row.get("requested_ticker") or row.get("ticker") or ""))


@functools.cache
def _committed_split() -> CryptoSplit:
    return load_crypto_split()


#: Every row field R1, R2 (its backfill side), R3, :func:`guard_rows` (with the split's
#: ``hunt_crypto.assert_train_only``: ``split_sha256``) and :func:`term_items` read,
#: directly or through :func:`_market` (``raw_json``, else the row itself): what
#: :func:`rows_sha256` binds. A field outside it is read by none of them (tau 2026-10-29: a
#: tickers-only digest let a rules-text swap pass the row-set binding). This constant and
#: :data:`VD_ROWSET_FIELDS` are checked against the readers' code by an AST scan
#: (``tests/unit/research/test_hunt_crypto_rowset_scan.py``): a field read and not listed,
#: or listed and read by none, fails it.
ROWSET_FIELDS: tuple[str, ...] = (
    "ticker", "event_ticker", "series", "strike_type", "result", "expiration_value",
    "floor_strike", "cap_strike", "close_time", "requested_ticker", "raw_json",
    "rules_primary", "rules_secondary", "custom_strike", "settlement_timer_seconds",
    "price_level_structure", "yes_sub_title", "split_sha256",
)  # fmt: skip
#: The ``venue_determination`` fields R2 (and :func:`guard_rows`) read: ``vd_rows_sha256``.
VD_ROWSET_FIELDS: tuple[str, ...] = (
    "requested_ticker", "ticker", "event_ticker", "close_time", "venue_result",
    "venue_expiration_value", "fetched_at", "determination_id", "split_sha256",
    # #2760: read by R2's source binding and the TRAIN record check (refuse-or-run)
    "role", "venue_ticker",
)  # fmt: skip


def rows_sha256(
    rows: Iterable[Mapping[str, Any]], key: str = "ticker",
    fields: Sequence[str] = ROWSET_FIELDS,
) -> str:  # fmt: skip
    """sha256 of the rows, one per line, sorted by ``key`` (the ticker): each row's
    canonical JSON (sorted keys, ``(",", ":")``, ``ensure_ascii=False``) restricted to
    ``fields`` that it carries (a field's presence is bound too): the identity of the row
    set a check or the terms ran over."""
    lines = sorted(
        (str(r.get(key)),
         json.dumps({k: r[k] for k in fields if k in r}, sort_keys=True,
                    separators=(",", ":"), ensure_ascii=False, default=str))
        for r in rows
    )  # fmt: skip
    return hashlib.sha256("\n".join(line for _, line in lines).encode("utf-8")).hexdigest()


def guard_rows(
    rows: Iterable[Mapping[str, Any]], max_close_date: str, *, what: str,
    split: CryptoSplit | None = None,
) -> list[Mapping[str, Any]]:  # fmt: skip
    """``rows`` as a list, or :class:`RealityRefused` when any row is undated or closes after
    ``max_close_date`` (the holdout hook: refused, never filtered), then the split's
    firewall (``hunt_crypto.assert_train_only``, module docstring THE CHECKS; ``split``
    default: the committed one), its refusal code kept."""
    cap = _max_date(max_close_date)
    out = list(rows)
    for i, row in enumerate(out):
        d = close_et_date(row)
        if d is None:
            raise RealityRefused("ROW_UNDATED", f"{what} row {i}: no close date")
        if d > cap:
            raise RealityRefused("ROW_AFTER_MAX_CLOSE_DATE", f"{what} row {i}: closes {d} > {cap}")
    from sibyl.research import hunt_crypto  # noqa: PLC0415 — hunt_crypto imports this module

    s = split if split is not None else _committed_split()
    if cap <= s.train_end:
        family = "train"
    elif cap < s.forward_start:
        raise RealityRefused("MAX_CLOSE_DATE_IN_HOLDOUT", f"{what}: max_close_date {cap} is in"
                             f" the holdout {s.holdout_start}..{s.holdout_end}")  # fmt: skip
    else:
        family = "forward"
    try:
        hunt_crypto.assert_train_only((), out, s, family=family)
    except hunt_crypto.TrainOnlyRefused as exc:
        raise RealityRefused(exc.code, f"{what}: {exc.detail}") from None
    return out


# ---- R1 ------------------------------------------------------------------------------------
def _dec(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        d = Decimal(repr(value) if isinstance(value, float) else str(value))
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def derive_yes(
    strike_type: str, floor: Decimal | None, cap: Decimal | None, value: Decimal
) -> bool:
    """The venue's settlement rule (module docstring): between is the CLOSED [floor, cap],
    less is STRICTLY below cap, greater is STRICTLY above floor. Raises ValueError for any
    other strike type or a missing bound."""
    if strike_type == "between":
        if floor is None or cap is None:
            raise ValueError("between rung without floor_strike and cap_strike")
        return floor <= value <= cap
    if strike_type == "less":
        if cap is None:
            raise ValueError("less rung without cap_strike")
        return value < cap
    if strike_type == "greater":
        if floor is None:
            raise ValueError("greater rung without floor_strike")
        return value > floor
    raise ValueError(f"strike_type {strike_type!r} not in {sorted(STRIKE_TYPES)}")


def _by_event(rows: Sequence[Mapping[str, Any]], key: str) -> dict[str, list[Mapping[str, Any]]]:
    out: dict[str, list[Mapping[str, Any]]] = {}
    for r in rows:
        ev = r.get("event_ticker") or str(r.get(key, "")).rsplit("-", 1)[0]
        out.setdefault(str(ev), []).append(r)
    return out


def check_r1(
    rows: Iterable[Mapping[str, Any]], *, max_close_date: str, split: CryptoSplit | None = None
) -> CheckResult:
    """R1: per event, derived == venue result on every rung, exactly one YES (venue and
    derived), one expiration_value, every strike_type known. Unit: events."""
    got = guard_rows(rows, max_close_date, what="R1 market", split=split)
    events = _by_event(got, "ticker")
    failures: list[str] = []
    ok_events = rows_agree = 0
    for ev in sorted(events):
        members = events[ev]
        bad: list[str] = []
        values = {_dec(r.get("expiration_value")) for r in members}
        value = next(iter(values)) if len(values) == 1 else None
        if value is None:
            bad.append(f"{ev}: expiration_value not one number ({len(values)} distinct)")
        venue_yes = derived_yes = 0
        for r in sorted(members, key=lambda r: str(r.get("ticker"))):
            t, st, result = r.get("ticker"), r.get("strike_type"), r.get("result")
            if st not in STRIKE_TYPES:
                bad.append(f"{t}: strike_type {st!r} not in {sorted(STRIKE_TYPES)}")
                continue
            if result not in ("yes", "no"):
                bad.append(f"{t}: venue result {result!r} is not yes/no")
                continue
            venue_yes += result == "yes"
            if value is None:
                continue
            try:
                d = derive_yes(str(st), _dec(r.get("floor_strike")), _dec(r.get("cap_strike")),
                               value)  # fmt: skip
            except ValueError as exc:
                bad.append(f"{t}: {exc}")
                continue
            derived_yes += d
            if d == (result == "yes"):
                rows_agree += 1
            else:
                bad.append(f"{t}: derived {'yes' if d else 'no'} != venue {result} "
                           f"({st} floor={r.get('floor_strike')} cap={r.get('cap_strike')} "
                           f"value={value})")  # fmt: skip
        if venue_yes != 1:
            bad.append(f"{ev}: {venue_yes} venue YES rungs (exactly one required)")
        if derived_yes != 1 and value is not None:
            bad.append(f"{ev}: {derived_yes} derived YES rungs (exactly one required)")
        if bad:
            failures += bad
        else:
            ok_events += 1
    return CheckResult(
        "R1", ok_events, len(events), "events", tuple(failures),
        {"rows_agree": f"{rows_agree} of {len(got)}"}, max_close_date=max_close_date,
        rows_sha256=rows_sha256(got),
    )  # fmt: skip


# ---- R2 ------------------------------------------------------------------------------------
def _latest_vd(rows: Sequence[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    """The latest ``venue_determination`` row per requested_ticker (fetched_at, then id)."""
    latest: dict[str, Mapping[str, Any]] = {}
    for r in rows:
        t = str(r["requested_ticker"])
        key = (str(r.get("fetched_at")), str(r.get("determination_id", "")))
        have = latest.get(t)
        if have is None or key > (
            str(have.get("fetched_at")),
            str(have.get("determination_id", "")),
        ):
            latest[t] = r
    return latest


#: Where R2's determinations come from, named by the caller (0c and 26, 2026-10-30): the TRAIN
#: determination files (``crypto_train_determinations.train_rows_from_records``; a packet's R2,
#: capped at ``train_end``) or ``venue_determination`` (the forward rows). One source per check:
#: mixing them would hide which source carried which event.
VD_SOURCES: tuple[str, ...] = ("train_files", "venue_determination")


def _bind_vd_source(
    vd_rows: Iterable[Mapping[str, Any]], vd_source: str, split: CryptoSplit | None
) -> Sequence[Mapping[str, Any]]:
    """The rows must BE what ``vd_source`` says (tau, #2760: a caller-stated label bound to
    nothing let PG rows pass as ``train_files`` and raw records skip the TRAIN record check):
    ``train_files`` rows go through ``crypto_train_determinations.train_rows_from_records``
    here (columns, ``role == "train"``, this split's sha, the fetched_at form, TRAIN dates);
    ``venue_determination`` rows may carry no ``role`` (a TRAIN file record is never one).
    Refusals are :class:`RealityRefused`, their codes kept."""
    rows = list(vd_rows)
    if vd_source == "venue_determination":
        if any("role" in r for r in rows):
            raise RealityRefused("VD_SOURCE_MISMATCH", "a venue_determination row carries role")
        return rows
    from sibyl.research import crypto_train_determinations as ctd  # noqa: PLC0415 — it imports us
    from sibyl.research import hunt_crypto  # noqa: PLC0415 — hunt_crypto imports this module

    try:
        return ctd.train_rows_from_records(rows, split if split is not None else _committed_split())
    except ctd.TrainRowsRefused as exc:
        raise RealityRefused(exc.code, f"R2 train_files: {exc}") from None
    except hunt_crypto.TrainOnlyRefused as exc:
        raise RealityRefused(exc.code, f"R2 train_files: {exc.detail}") from None


def check_r2(
    backfill_rows: Iterable[Mapping[str, Any]],
    vd_rows: Iterable[Mapping[str, Any]],
    *,
    max_close_date: str,
    vd_source: str,
    split: CryptoSplit | None = None,
) -> CheckResult:
    """R2: per event in BOTH the backfill and ``venue_determination`` (latest row per
    ticker), every latest row settled yes/no, one YES ticker on each side, the same ticker,
    and the same expiration_value. ``r`` names a backfill row and ``v`` a
    ``venue_determination`` row (the row-set scan, ``test_hunt_crypto_rowset_scan.py``, reads
    them by name to check :data:`ROWSET_FIELDS` / :data:`VD_ROWSET_FIELDS`).
    Unit: shared events. Events on one side only are counted in ``detail``, not failed.
    ``vd_source`` (:data:`VD_SOURCES`, required) names where ``vd_rows`` came from; it is
    recorded on the result."""
    if vd_source not in VD_SOURCES:
        raise RealityRefused("BAD_VD_SOURCE", f"{vd_source!r} is not one of {VD_SOURCES}")
    vd_rows = _bind_vd_source(vd_rows, vd_source, split)
    bf_rows = guard_rows(backfill_rows, max_close_date, what="R2 backfill", split=split)
    bf = _by_event(bf_rows, "ticker")
    vd_latest = _latest_vd(guard_rows(vd_rows, max_close_date, what="R2 venue_determination",
                                      split=split))  # fmt: skip
    vd = _by_event(list(vd_latest.values()), "requested_ticker")
    shared = sorted(set(bf) & set(vd))
    failures: list[str] = []
    ok = 0
    for ev in shared:
        b_yes = sorted(str(r["ticker"]) for r in bf[ev] if r.get("result") == "yes")
        v_yes = sorted(str(v["requested_ticker"]) for v in vd[ev] if v.get("venue_result") == "yes")
        b_val = {_dec(r.get("expiration_value")) for r in bf[ev]}
        v_val = {_dec(v.get("venue_expiration_value")) for v in vd[ev]
                 if v.get("venue_result") in ("yes", "no")}  # fmt: skip
        bad: list[str] = []
        unsettled = sorted(str(v["requested_ticker"]) for v in vd[ev]
                           if v.get("venue_result") not in ("yes", "no"))  # fmt: skip
        if unsettled:
            bad.append(f"{ev}: venue_determination's latest row is not yes/no on "
                       f"{len(unsettled)} rungs (e.g. {unsettled[0]})")  # fmt: skip
        if len(b_yes) != 1 or len(v_yes) != 1 or b_yes != v_yes:
            bad.append(f"{ev}: YES ticker backfill {b_yes} != venue_determination {v_yes}")
        if len(b_val) != 1 or len(v_val) != 1 or None in b_val or b_val != v_val:
            bad.append(f"{ev}: expiration_value backfill {sorted(map(str, b_val))} != "
                       f"venue_determination {sorted(map(str, v_val))}")  # fmt: skip
        if bad:
            failures += bad
        else:
            ok += 1
    detail = {
        "backfill_events": len(bf),
        "vd_events": len(vd),
        "backfill_only": len(set(bf) - set(vd)),
        "vd_only": len(set(vd) - set(bf)),
    }
    return CheckResult("R2", ok, len(shared), "shared events", tuple(failures), detail,
                       max_close_date=max_close_date, rows_sha256=rows_sha256(bf_rows),
                       vd_rows_sha256=rows_sha256(vd_latest.values(), "requested_ticker",
                                                  VD_ROWSET_FIELDS),
                       vd_source=vd_source)  # fmt: skip


# ---- R3 ------------------------------------------------------------------------------------
#: Masks applied to ``rules_primary`` in this order. Only the slots that name the event (the
#: ET hour and zone, the date) and the strike numbers are masked; every word, and every number
#: in ``rules_secondary`` ("60 RTI prices"), stays, so a new index, window or rounding moves
#: the hash. A strike with more than 2 decimals leaves its extra digits unmasked.
_TICKER_TOKEN = re.compile(r"\bKX[A-Z0-9]+-[A-Z0-9.\-]+")
_HOUR = re.compile(r"\b\d{1,2} (?:AM|PM) E[DS]T\b")
_DATE = re.compile(r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec) \d{1,2}, \d{4}\b")
_STRIKE = re.compile(r"(?<![\d.])\d+(?:\.\d{2})?(?![\d])")


def rules_template(market: Mapping[str, Any]) -> str:
    """The masked terms of one venue market object (``raw_json`` decoded): rules_primary with
    tickers, the ET hour, the date and strike numbers masked; rules_secondary with tickers
    masked only; and the venue's ``custom_strike``, ``settlement_timer_seconds`` and
    ``price_level_structure`` verbatim."""
    rp = _TICKER_TOKEN.sub("<TICKER>", str(market.get("rules_primary") or ""))
    rp = _STRIKE.sub("<N>", _DATE.sub("<DATE>", _HOUR.sub("<HOUR>", rp)))
    rs = _TICKER_TOKEN.sub("<TICKER>", str(market.get("rules_secondary") or ""))
    extra = json.dumps(
        {k: market.get(k) for k in ("custom_strike", "settlement_timer_seconds",
                                    "price_level_structure")},
        sort_keys=True, separators=(",", ":"),
    )  # fmt: skip
    return f"{rp}\n--\n{rs}\n--\n{extra}"


def template_sha256(market: Mapping[str, Any]) -> str:
    return hashlib.sha256(rules_template(market).encode("utf-8")).hexdigest()


def _market(row: Mapping[str, Any]) -> Mapping[str, Any]:
    raw = row.get("raw_json")
    return json.loads(raw) if isinstance(raw, str) else row


def check_r3(
    rows: Iterable[Mapping[str, Any]],
    *,
    max_close_date: str,
    pinned: Mapping[tuple[str, str], frozenset[str]] | None = None,
    split: CryptoSplit | None = None,
) -> CheckResult:
    """R3: every market's :func:`template_sha256` is pinned for its (series, strike_type)
    (default :data:`RULES_TEMPLATE_SHA256`; an unpinned key fails), and its
    ``expiration_value`` lies on the :data:`VALUE_QUANTUM` grid (the rounding, checked on
    the value itself). Unit: markets."""
    pins = RULES_TEMPLATE_SHA256 if pinned is None else pinned
    got = guard_rows(rows, max_close_date, what="R3 market", split=split)
    seen: dict[tuple[str, str, str], list[str]] = {}
    off_grid: list[str] = []
    ok = 0
    for r in got:
        series = str(r.get("series") or str(r.get("ticker", "")).split("-", 1)[0])
        st = str(r.get("strike_type"))
        sha = template_sha256(_market(r))
        value = _dec(r.get("expiration_value"))
        on_grid = value is not None and value == value.quantize(VALUE_QUANTUM)
        if not on_grid:
            off_grid.append(str(r.get("ticker")))
        if sha in pins.get((series, st), frozenset()) and on_grid:
            ok += 1
        elif sha not in pins.get((series, st), frozenset()):
            seen.setdefault((series, st, sha), []).append(str(r.get("ticker")))
    failures = [
        f"{s} {st}: template {sha[:12]} not pinned on {len(t)} markets (e.g. {min(t)})"
        for (s, st, sha), t in sorted(seen.items())
    ]
    if off_grid:
        failures.append(f"expiration_value off the {VALUE_QUANTUM} grid on {len(off_grid)} "
                        f"markets (e.g. {min(off_grid)})")  # fmt: skip
    return CheckResult("R3", ok, len(got), "markets", tuple(failures),
                       max_close_date=max_close_date, rows_sha256=rows_sha256(got))  # fmt: skip


def reality_contact(
    backfill_rows: Sequence[Mapping[str, Any]],
    vd_rows: Sequence[Mapping[str, Any]],
    *,
    max_close_date: str,
    vd_source: str,
    split: CryptoSplit | None = None,
) -> list[CheckResult]:
    """R1, R2, R3 over one set of rows (the card's ``reality`` input); ``vd_source`` is R2's."""
    return [
        check_r1(backfill_rows, max_close_date=max_close_date, split=split),
        check_r2(
            backfill_rows, vd_rows, max_close_date=max_close_date, vd_source=vd_source, split=split
        ),  # fmt: skip
        check_r3(backfill_rows, max_close_date=max_close_date, split=split),
    ]


# ---- the terms card's items ----------------------------------------------------------------
def is_daily_slot(row: Mapping[str, Any]) -> bool:
    """True for an event closing at the 17:00 ET slot (the daily, or the weekly on Friday)."""
    t = _close_et(row.get("close_time"))
    return t is not None and t.hour == DAILY_SLOT_ET_HOUR and t.minute == 0


def term_items(
    rows: Iterable[Mapping[str, Any]], *, max_close_date: str, split: CryptoSplit | None = None
) -> list[dict[str, Any]]:
    """The crypto T items (unnumbered) from stored venue market rows: per series, the
    settlement source and averaging (quoting rules_primary / rules_secondary), the rounding
    fields, one strike-semantics item per strike type (quoting its rules_primary); then the
    v1 calendar. Each item is ``{key, series, text, values}``; ``values`` carries
    ``td_first`` / ``td_last`` (ET close dates) for the TRAIN-only scan."""
    got = guard_rows(rows, max_close_date, what="crypto terms", split=split)
    out: list[dict[str, Any]] = []
    by_series: dict[str, list[Mapping[str, Any]]] = {}
    for r in got:
        by_series.setdefault(str(r.get("series")), []).append(r)
    rule = {"between": "YES iff floor_strike <= value <= cap_strike (closed, 0.01 grid)",
            "less": "YES iff value < cap_strike (strict)",
            "greater": "YES iff value > floor_strike (strict)"}  # fmt: skip
    for series in sorted(by_series):
        members = sorted(by_series[series], key=lambda r: str(r.get("ticker")))
        dates = sorted(d for d in (close_et_date(r) for r in members) if d is not None)
        base = {"series": series, "n": len(members), "td_first": str(dates[0]),
                "td_last": str(dates[-1])}  # fmt: skip
        ex = _market(members[0])
        out.append({
            "key": "source", "series": series,
            "text": (f"{series} settles on {SETTLEMENT_INDEX.get(series, '[UNKNOWN INDEX]')}: "
                     "the simple average of the 60 RTI prints in the last minute before the "
                     "ET-hour close"),
            "values": {**base, "ex_ticker": str(members[0].get("ticker")),
                       "quote": str(ex.get("rules_primary")),
                       "quote_secondary": str(ex.get("rules_secondary"))},
        })  # fmt: skip
        out.append({
            "key": "rounding", "series": series,
            "text": (f"{series} value stored to custom_strike.round_digits="
                     f"{(ex.get('custom_strike') or {}).get('round_digits')!s} decimals; "
                     f"settlement_timer_seconds={ex.get('settlement_timer_seconds')!s}; "
                     f"price_level_structure={ex.get('price_level_structure')!s}"),
            "values": {**base, "ex_ticker": str(members[0].get("ticker")),
                       "template_sha256": template_sha256(ex)},
        })  # fmt: skip
        for st in ("between", "less", "greater"):
            hit = [r for r in members if r.get("strike_type") == st]
            if not hit:
                continue
            m = _market(hit[0])
            out.append({
                "key": f"strike_{st}", "series": series,
                "text": f"{series} {st}: {rule[st]}",
                "values": {**base, "n": len(hit), "ex_ticker": str(hit[0].get("ticker")),
                           "ex_floor_strike": str(hit[0].get("floor_strike")),
                           "ex_cap_strike": str(hit[0].get("cap_strike")),
                           "quote": str(m.get("rules_primary")),
                           "subtitle": str(m.get("yes_sub_title"))},
            })  # fmt: skip
    if got:
        events = {str(r.get("event_ticker")): r for r in got}
        daily = sorted(e for e, r in events.items() if is_daily_slot(r))
        dates = sorted(d for d in (close_et_date(r) for r in got) if d is not None)
        out.append({
            "key": "calendar", "series": "*ALL",
            "text": (f"v1 population = the HOURLY events only: {len(events) - len(daily)} of "
                     f"{len(events)} events; the {DAILY_SLOT_ET_HOUR}:00 ET slot (the daily, "
                     f"or the weekly on Friday) is a different contract and is excluded "
                     f"({len(daily)} events)"),
            "values": {"series": "*ALL", "n": len(events), "n_daily_slot": len(daily),
                       "td_first": str(dates[0]), "td_last": str(dates[-1])},
        })  # fmt: skip
    return out
