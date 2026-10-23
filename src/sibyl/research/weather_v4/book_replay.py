"""Replay the v4 recorder's order-book stream into top-of-book quotes (weather-20 hunt source).

The v4 recorder (``book_recorder.py``) writes every WebSocket frame it receives to append-only
parquet under ``data/v4_forward/kalshi_book/<UTC date>/``. This module turns that stream back
into a book per ticker and reads its top: ``yes_bid`` = the best YES-side level, ``yes_ask``
= the best NO-side level. Both sides arrive in YES-leg prices (the recorder pins
``use_yes_price=true``; every book row says so in ``price_convention == "yes_leg"``), so a
NO-side level at ``p`` is an offer to SELL YES at ``p`` and the YES ask is the LOWEST NO-side
price. A row with any other convention is refused, never re-interpreted.

VALIDITY. A ticker's book is valid only from its ``orderbook_snapshot`` on, and stops being
valid at the first of:

- a sequence gap on its subscription (``seq`` is per ``sid``, shared by every ticker on it):
  every ticker on that sid is invalid until its next snapshot;
- an ``unsubscribed`` frame for its sid;
- a recorder ``event`` row ``starting`` or ``WS dropped: ...`` (the connection is gone; every
  book is invalid until re-snapshotted).

A sample is also refused when no WebSocket frame of any kind arrived in the ``max_quiet_s``
(120 s, the hunt's ``MAX_QUOTE_AGE_S``) before it: a quiet connection is not evidence that
the book did not move. The recorder receives on the order of 100 frames a second, so this
only bites on an outage the event rows missed.

SELF-CONTAINED BY DESIGN: stdlib only, plus ``pyarrow`` imported inside :func:`iter_parquet`.
``scripts/hunt/wx20_book_extract.py`` ships this file's SOURCE to gmk on the ssh command line
and executes it with gmk's interpreter (gmk is read-only and does not carry this branch), so it
must not import ``sibyl``. A test pins that.

Prices and quantities are parsed to integers (micro-dollars, micro-contracts) from the venue's
decimal strings, never through a float.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field

#: Fixed-point scale for prices and quantities (both arrive as decimal strings).
SCALE = 1_000_000
#: The hunt's quote freshness bound (``hunt_packets.MAX_QUOTE_AGE_S``), as the default.
MAX_QUIET_S = 120
NS = 1_000_000_000
BOOK_TYPES = frozenset({"orderbook_snapshot", "orderbook_delta"})
YES_LEG = "yes_leg"
_DROP_EVENTS = ("starting", "WS dropped")
_FIX = re.compile(r"^(-?)(\d+)(?:\.(\d+))?$")


class ReplayError(ValueError):
    """A row the replay cannot read honestly (an unknown price convention, a bad decimal)."""


def fixed(value: str) -> int:
    """``value`` (a decimal string) in units of 1/SCALE, exactly; more digits than SCALE
    carries are refused rather than rounded."""
    m = _FIX.match(value.strip())
    if m is None:
        raise ReplayError(f"not a decimal string: {value!r}")
    sign, whole, frac = m.groups()
    frac = frac or ""
    digits = len(str(SCALE)) - 1
    if len(frac.rstrip("0")) > digits:
        raise ReplayError(f"{value!r} has more than {digits} decimals")
    n = int(whole) * SCALE + int((frac + "0" * digits)[:digits] or 0)
    return -n if sign else n


@dataclass
class Book:
    """One ticker's book: ``yes`` / ``no`` map a YES-leg price to its quantity (both > 0)."""

    sid: int | None
    yes: dict[int, int] = field(default_factory=dict)
    no: dict[int, int] = field(default_factory=dict)
    best_yes: int | None = None
    best_no: int | None = None
    valid: bool = True
    changed_ns: int = 0

    def rebest(self) -> None:
        self.best_yes = max(self.yes) if self.yes else None
        self.best_no = min(self.no) if self.no else None

    def apply(self, side: str, price: int, delta: int) -> None:
        levels = self.yes if side == "yes" else self.no
        qty = levels.get(price, 0) + delta
        if qty > 0:
            levels[price] = qty
            if side == "yes":
                if self.best_yes is None or price > self.best_yes:
                    self.best_yes = price
            elif self.best_no is None or price < self.best_no:
                self.best_no = price
        else:
            levels.pop(price, None)
            if side == "yes" and price == self.best_yes:
                self.best_yes = max(self.yes) if self.yes else None
            elif side == "no" and price == self.best_no:
                self.best_no = min(self.no) if self.no else None


@dataclass(frozen=True)
class Top:
    """A valid book's top at one instant (micro-dollars; None = that side is empty)."""

    ticker: str
    at_ns: int
    yes_bid: int | None
    yes_ask: int | None
    changed_ns: int


@dataclass
class Replay:
    """Feed rows in receive order (:meth:`feed`); read tops with :meth:`top` / :meth:`tops`."""

    max_quiet_s: int = MAX_QUIET_S
    books: dict[str, Book] = field(default_factory=dict)
    last_seq: dict[int, int] = field(default_factory=dict)
    last_ws_ns: int | None = None
    now_ns: int = 0
    stats: dict[str, int] = field(default_factory=dict)

    def _count(self, key: str) -> None:
        self.stats[key] = self.stats.get(key, 0) + 1

    def _invalidate(self, sid: int | None = None) -> None:
        for b in self.books.values():
            if sid is None or b.sid == sid:
                b.valid = False

    def feed(self, row: Mapping[str, object]) -> None:
        ns = int(row["recv_ns"])  # type: ignore[call-overload]
        if ns < self.now_ns:
            raise ReplayError(f"rows out of order: {ns} after {self.now_ns}")
        self.now_ns = ns
        kind, typ = row.get("kind"), row.get("type")
        if kind == "event":
            raw = row.get("raw")
            text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw or "")
            if text.startswith(_DROP_EVENTS):
                self._invalidate()
                self.last_seq.clear()
                self._count("drop_events")
            return
        if kind == "qa" and typ == "orderbook":
            self._qa(row, ns)
            return
        if kind != "ws":
            return
        self.last_ws_ns = ns
        sid = row.get("sid")
        if typ == "unsubscribed" and isinstance(sid, int):
            self._invalidate(sid)
            self.last_seq.pop(sid, None)
            self._count("unsubscribed")
            return
        seq = row.get("seq")
        if isinstance(sid, int) and isinstance(seq, int):
            # The venue's per-sid sequence runs over EVERY frame on the sid (ok acks of a
            # get_snapshot included), exactly as the recorder checks it; a gap or a stale
            # seq invalidates the sid's books (a trade sid carries none).
            prior = self.last_seq.get(sid)
            if prior is not None and seq != prior + 1:
                self._invalidate(sid)
                self._count("seq_gaps" if seq > prior else "seq_stale")
            if prior is None or seq > prior:
                self.last_seq[sid] = seq
        if typ not in BOOK_TYPES:
            return
        if row.get("price_convention") != YES_LEG:
            raise ReplayError(f"book row with price_convention {row.get('price_convention')!r}")
        ticker = row.get("ticker")
        if not isinstance(ticker, str) or not isinstance(sid, int) or not isinstance(seq, int):
            self._count("unreadable_book_rows")
            if isinstance(sid, int):
                self._invalidate(sid)
            return
        if typ == "orderbook_snapshot":
            levels = json.loads(str(row["levels"]))
            book = Book(sid)
            for p, q in levels.get("yes", []):
                if fixed(q) > 0:
                    book.yes[fixed(p)] = fixed(q)
            for p, q in levels.get("no", []):
                if fixed(q) > 0:
                    book.no[fixed(p)] = fixed(q)
            book.rebest()
            book.changed_ns = ns
            self.books[ticker] = book
            self._count("snapshots")
            return
        book_or_none = self.books.get(ticker)
        if book_or_none is None or not book_or_none.valid or book_or_none.sid != sid:
            self._count("deltas_without_valid_book")
            return
        side = row.get("side")
        if side not in ("yes", "no"):
            raise ReplayError(f"delta side {side!r}")
        book_or_none.apply(str(side), fixed(str(row["price"])), fixed(str(row["qty"])))
        book_or_none.changed_ns = ns
        self._count("deltas")

    def _qa(self, row: Mapping[str, object], ns: int) -> None:
        """The recorder's REST order-book GET (``rest_bids_no_leg``: YES bids and NO bids,
        each in its own leg's price) against the replayed book at the same instant: the
        venue's own top vs ours. REST YES ask = 1 - the best NO bid (no-leg)."""
        if row.get("price_convention") != "rest_bids_no_leg" or not row.get("levels"):
            self._count("qa_unreadable")
            return
        levels = json.loads(str(row["levels"]))
        yes = [fixed(p) for p, q in levels.get("yes", []) if fixed(q) > 0]
        no = [fixed(p) for p, q in levels.get("no", []) if fixed(q) > 0]
        rest = (max(yes) if yes else None, SCALE - max(no) if no else None)
        top = self.top(str(row.get("ticker")), ns)
        if top is None:
            self._count("qa_no_valid_book")
            return
        ours = (top.yes_bid, top.yes_ask)
        self._count("qa_match" if ours == rest else "qa_mismatch")
        if ours != rest:
            for k, a, b in (("bid", ours[0], rest[0]), ("ask", ours[1], rest[1])):
                if a != b:
                    self._count(f"qa_mismatch_{k}")

    def live(self, at_ns: int) -> bool:
        """A WebSocket frame arrived within ``max_quiet_s`` before ``at_ns``."""
        return self.last_ws_ns is not None and at_ns - self.last_ws_ns <= self.max_quiet_s * NS

    def top(self, ticker: str, at_ns: int) -> Top | None:
        """The ticker's top as of ``at_ns`` (every row with recv_ns <= at_ns fed), or None
        when its book is not valid or the connection was quiet."""
        b = self.books.get(ticker)
        if b is None or not b.valid or not self.live(at_ns):
            return None
        return Top(ticker, at_ns, b.best_yes, b.best_no, b.changed_ns)

    def tops(self, at_ns: int, keep: Iterable[str] | None = None) -> list[Top]:
        names = sorted(self.books) if keep is None else sorted(keep)
        out = [self.top(t, at_ns) for t in names]
        return [t for t in out if t is not None]


def run(
    rows: Iterable[Mapping[str, object]],
    *,
    grid_s: int,
    start_ns: int,
    end_ns: int,
    probes: Sequence[tuple[str, str, int]] = (),
    keep_ticker: object = None,
    max_quiet_s: int = MAX_QUIET_S,
) -> Iterator[tuple[str, object]]:
    """Replay ``rows`` (receive order) and yield, in time order:

    - ``("grid", Top)`` for each grid instant ``start_ns + k * grid_s`` (< ``end_ns``) and
      each valid ticker that ``keep_ticker(ticker, at_ns)`` accepts (all when None);
    - ``("probe", (key, Top | None))`` for each ``(key, ticker, at_ns)`` probe;
    - ``("stats", dict)`` once at the end.

    An instant's state includes every row with ``recv_ns <= instant``."""
    rp = Replay(max_quiet_s=max_quiet_s)
    pend = sorted(probes, key=lambda p: (p[2], p[0]))
    pi = 0
    step = grid_s * NS
    g = start_ns

    def due(limit: int) -> Iterator[tuple[str, object]]:
        nonlocal g, pi
        while True:
            next_probe = pend[pi][2] if pi < len(pend) else None
            nxt_g = g if g < end_ns else None
            cands = [x for x in (nxt_g, next_probe) if x is not None and x < limit]
            if not cands:
                return
            t = min(cands)
            if next_probe is not None and next_probe == t:
                key, ticker, at = pend[pi]
                pi += 1
                yield "probe", (key, rp.top(ticker, at))
                continue
            for top in rp.tops(g):
                if keep_ticker is None or keep_ticker(top.ticker, g):  # type: ignore[operator]
                    yield "grid", top
            g += step

    for row in rows:
        ns = int(row["recv_ns"])  # type: ignore[call-overload]
        yield from due(ns)
        rp.feed(row)
    yield from due(2**63)
    yield "stats", dict(rp.stats)


PARQUET_COLUMNS = (
    "recv_ns", "kind", "type", "sid", "seq", "ticker", "price_convention", "side", "price",
    "qty", "levels", "raw",
)  # fmt: skip


def iter_parquet(paths: Sequence[str]) -> Iterator[dict[str, object]]:
    """The recorder's rows from ``paths`` in receive order. ``raw`` is read only for event
    rows (it is the bulk of each file)."""
    import pyarrow.compute as pc  # noqa: PLC0415 - shipped to gmk; see the module docstring
    import pyarrow.parquet as pq  # noqa: PLC0415

    last = -1
    for path in paths:
        cols = [c for c in PARQUET_COLUMNS if c != "raw"]
        t = pq.read_table(path, columns=cols)
        raws: dict[int, object] = {}
        is_event = pc.equal(t.column("kind"), "event")
        if pc.any(is_event).as_py():
            full = pq.read_table(path, columns=["kind", "raw"])
            kinds = full.column("kind").to_pylist()
            rawcol = full.column("raw").to_pylist()
            raws = {i: rawcol[i] for i, k in enumerate(kinds) if k == "event"}
        data = {c: t.column(c).to_pylist() for c in cols}
        order = sorted(range(t.num_rows), key=lambda i: data["recv_ns"][i])
        for i in order:
            row: dict[str, object] = {c: data[c][i] for c in cols}
            row["raw"] = raws.get(i)
            ns = int(row["recv_ns"])  # type: ignore[call-overload]
            if ns < last:
                raise ReplayError(f"{path}: rows before the previous file's last row")
            last = ns
            yield row
