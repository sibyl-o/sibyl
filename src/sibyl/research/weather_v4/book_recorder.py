"""v4-next Kalshi order-book recorder: the pure half (GMK_CAPTURE_PLAN §3 and tau's rulings §7,
#2445). It serves S2+ (the tick-floor maker), S4 and L1's book. RESEARCH ONLY.

READ-ONLY BY CONSTRUCTION. Neither this module nor its entrypoint imports anything from
``sibyl.exchanges``: ``sibyl/exchanges/kalshi/__init__.py`` imports the order-capable
``KalshiClient``, so even ``KalshiAuth`` would load it. Instead:
- the recorder signs its own requests (``Signer``, Ed25519, the venue's spec below);
- its REST requests pass ``check_request``: GET only, on two path patterns matched in full
  (the market list and one market's order book);
- its WebSocket commands pass ``ws_command``: subscribe, unsubscribe, and
  update_subscription with ``action=get_snapshot`` only.

Tests pin all three, and that no ``sibyl.exchanges`` module is loaded in a fresh interpreter
after importing the entrypoint.

THE KEY is credential isolation, NOT extra rate budget: the account limits and gmk's shared
public IP still apply.
- It is read from the files named by ``SIBYL_KALSHI_RECORDER_KEY_PATH`` (an Ed25519 PEM) and
  ``SIBYL_KALSHI_RECORDER_KEY_ID_PATH``.
- It NEVER falls back to ``KALSHI_KEY_ID`` / ``KALSHI_PRIVATE_KEY``.
- A missing, unreadable, undecodable, empty or non-Ed25519 key, or a key ID that is not a
  UUID (the venue's form), fails closed (``ConfigError``, exit 2) before anything is sent. The
  message names the path and the exception type only; it never shows key material.

SIGNING (the venue's spec, re-pinned here, not copied from ``exchanges/kalshi/auth.py``):
- ``KALSHI-ACCESS-SIGNATURE`` = base64(Ed25519 signature of ``ts_ms + METHOD + path``), where
  the path has its query string stripped;
- ``KALSHI-ACCESS-KEY`` and ``KALSHI-ACCESS-TIMESTAMP`` are sent alongside;
- the WebSocket handshake signs ``GET`` and the WS path.

TRIPWIRES (tau, 2026-10-02; round-1 fold 2026-10-06):
- The recorder's OWN 401/403/429, on REST or on the WS handshake, or WS error code 9 or 27:
  STOP FOR GOOD (``OwnVenueStop``, exit 3, the one code the capture blocks on). It may be
  contributing. Every other stop for good below exits 7 (``StopForGood``, a recorder limit);
  a peer's stop and the capture's 429 trip file exit 5 (``PeerYield``).
- SUSPEND REST (discovery + QA) while the WebSocket stays open, on any of:
  - a book-side burst: a new ``BOOK_ERROR_MARKERS`` line in the frozen weather books' journals;
  - the recorder's own REST 5xx. A WS HANDSHAKE 5xx only reconnects;
  - a BLIND tripwire: a book with no journal line in the last ``CONTROL_LOOKBACK`` (30 min,
    #2472's positive control), or an unreadable journal (fail closed). The premise is
    #2472's measurement: over about 5 days of the books' journals (from 2026-09-27), silences
    over 5 min ran about 150 a day, but over 10 min only once (a 3.7 h outage). So a
    blind suspension marks a real outage, and the >3-a-day stop fires only on repeated ones.
    A blind check does not count toward the 3-unreadable-in-a-row stop.
  - Resume once no new error has been seen for 30 min.
  - More than 3 suspensions in one America/New_York calendar day: stop for good.
- The journals unreadable 3 checks in a row: stop for good.
- More than ``MAX_RESUBSCRIBES_PER_HOUR`` (20) re-requests in an hour: stop for good. Each
  gap snapshot, each resubscribe after a terminal error code (10/25) and each retry of a
  rejected subscribe counts one. Discovery changes are bounded by discovery itself (20 GETs an
  hour) and are counted in stats only.
- More than ``MAX_RECONNECTS_PER_HOUR`` (6) reconnects in an hour: stop for good. The backoff
  (``backoff_s``: 30, 60, 120, 240, 480, 480… s) makes that reachable after about 24 minutes of
  continuous failure. Reconnects in the Thursday maintenance window wait 300 s and are not
  counted.
- REST budget: discovery is 20 GETs an hour (one per series). QA is ONE continuous rotation of
  order-book GETs, one every 120 s, i.e. 30 an hour.

THE PRICE CONVENTION of every priced row is declared in its ``price_convention`` column:
- ``"yes_leg"``: the WS order book under ``use_yes_price=true``. Both sides are in YES-leg
  terms, so a NO level at ``p`` is the REST NO bid at ``1 - p`` (``no_leg_price``).
- ``"yes_price"``: a WS trade. ``price`` is ``yes_price_dollars``, whatever the direction
  (``taker_outcome_side``).
- ``"rest_bids_no_leg"``: a QA row, the REST order book (``orderbook_fp``). It holds YES bids
  and NO bids, each in its own leg's price. REST has no parameter to change that.
- None on event, discovery and control rows.
"""

from __future__ import annotations

import base64
import json
import os
import re
import time
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pyarrow as pa  # at module load, in the main thread (a first import in a worker
import pyarrow.parquet as pq  # thread segfaulted the next write on macOS; round-2 review N8)
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from sibyl.civil import Basis, civil_day

#: The venue's RECOMMENDED dedicated external hosts (docs "WebSocket API" table and changelog
#: "Dedicated external Trade API endpoints"); signing is unchanged, path only. The shared
#: api.elections.kalshi.com hosts the frozen books use remain supported but are not used here.
REST_BASE = "https://external-api.kalshi.com"
MARKETS_PATH = "/trade-api/v2/markets"
WS_PATH = "/trade-api/ws/v2"
WS_URL = "wss://external-api-ws.kalshi.com" + WS_PATH
KEY_PATH_ENV = "SIBYL_KALSHI_RECORDER_KEY_PATH"
KEY_ID_PATH_ENV = "SIBYL_KALSHI_RECORDER_KEY_ID_PATH"

#: Matched with ``fullmatch``: a trailing newline or suffix never passes.
_ALLOWED_PATHS = (
    re.compile(r"/trade-api/v2/markets"),
    re.compile(r"/trade-api/v2/markets/[A-Z0-9][A-Z0-9.\-]*/orderbook"),
)
#: The venue's API key IDs are UUIDs; anything else in the key-id file (a pasted PEM, say)
#: must never be sent as a header.
_KEY_ID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
WS_COMMANDS = frozenset({"subscribe", "unsubscribe", "update_subscription"})
#: update_subscription is allowed ONLY to re-snapshot (asyncapi: get_snapshot "returns an
#: orderbook_snapshot for the requested market_tickers without modifying the subscription").
UPDATE_ACTIONS = frozenset({"get_snapshot"})
#: Pinned on every orderbook subscribe and stored with every order-book row. asyncapi: the
#: default is false today (NO levels in no-leg pricing) and will FLIP to true, after which
#: false is no longer honored. True is honored now and is the only behavior after the flip,
#: so a stored convention can never be wrong; false would silently double-invert after it.
USE_YES_PRICE = True
#: WS error codes (asyncapi): 27 "Too many requests" and 9 "Authentication required" are the
#: recorder's OWN limit/auth, so stop for good; 10 "Channel error" and 25 "Subscription buffer
#: overflow" are terminal for that subscription, so resubscribe it.
WS_STOP_CODES = frozenset({9, 27})
WS_TERMINAL_CODES = frozenset({10, 25})
STOP_STATUSES = frozenset({401, 403, 429})
#: The four Kalshi-client log lines of the weather books (exchanges/kalshi/client.py), matched
#: verbatim. A bare "429" would match trace-id digits.
BOOK_ERROR_MARKERS = (
    "Rate limited (attempt",
    "Server error ",
    "Connection error (attempt",
    "Timeout (attempt",
)
BOOK_UNITS = ("sibyl-paper-weather", "sibyl-paper-weather-ensemble")
#: #2472's positive control: each book must have logged a line in the LAST 30 minutes, or the
#: tripwire is blind (an exactly-30-minute-old line still counts).
CONTROL_LOOKBACK = timedelta(minutes=30)
#: Per journalctl call, so a SIGTERM always completes inside the unit's TimeoutStopSec=60.
JOURNAL_TIMEOUT_S = 20
QA_PER_HOUR = 30
SUSPEND_QUIET = timedelta(minutes=30)
MAX_SUSPENSIONS_PER_DAY = 3
MAX_RESUBSCRIBES_PER_HOUR = 20
MAX_RECONNECTS_PER_HOUR = 6
BACKOFF_BASE_S = 30
BACKOFF_CAP_S = 480
#: price_convention values (see the module docstring)
CONV_WS_BOOK, CONV_TRADE, CONV_QA = "yes_leg", "yes_price", "rest_bids_no_leg"
_INT64 = (-(2**63), 2**63 - 1)


class ConfigError(Exception):
    """The recorder cannot start: its key is missing or unusable. Fail closed."""


class StopForGood(Exception):
    """The recorder stops for good and must not restart until tau reads it.

    ``exit_code`` is the process's exit status and ``headline`` the journal line's prefix. Each
    kind of stop has its own code so systemd and the determination capture can tell them apart
    (each unit's ``RestartPreventExitStatus`` lists every code). The capture blocks ONLY on 3,
    the recorder's OWN venue answer (``OwnVenueStop``; tau 2026-10-27). This base, 7, is every
    other stop for good: a recorder LIMIT (more than 3 REST suspensions in an ET day, the
    re-request or reconnect limits, unreadable book journals, the roll or relist budgets). The
    capture's 429 trip file is a PEER stop (``PeerYield``, 5), not this."""

    exit_code = 7
    headline = "STOPPED FOR GOOD"


class OwnVenueStop(StopForGood):
    """The recorder's OWN venue 401/403/429 (REST or the WS handshake) or WS error code 9/27
    (the WS twins: 9 "Authentication required", 27 "Too many requests"). Exit 3: the ONLY code
    the determination capture blocks on (one account, one IP: this recorder may be contributing
    to the limit). The journal line reads ``STOPPED FOR GOOD: own …``, which is what a peer's
    ``auth_only`` reader keys on (the text, never the exit code)."""

    exit_code = 3


class ByteCapReached(StopForGood):
    """The profile's daily byte cap (G8). Exit 4, not 3: a volume limit on this root, not a
    venue tripwire, so the capture does not block on it and the crypto unit's day-roll timer
    starts it again when the ET day rolls. Its line is NOT a ``STOPPED FOR GOOD`` line, so a
    ``yield`` peer never reads it as a stop."""

    exit_code = 4
    headline = "BYTE CAP (down until the ET day rolls)"


class PeerYield(StopForGood):
    """A PEER stop: a recorder stopped because its PEER logged a stop (crypto's ``yield``: any
    weather stop for good; weather's ``auth_only``: crypto's own 401/403/429 or WS 9/27), or
    because the crypto determination capture's 429 trip file holds an ``HTTP 429`` line (#2706;
    tau 2026-10-27: the capture's 429, never this recorder's own). Exit 5, not 3: this
    recorder's own requests drew nothing, so the capture, which blocks only on a recorder's own
    venue stop (3), is not left blocked by it once the peer is fixed (the peer's own 3 blocks
    while it is down; the capture refuses on its own trip file). The line still reads
    ``STOPPED FOR GOOD``."""

    exit_code = 5


class PartitionStop(StopForGood):
    """Every enabled series failed its partition check on ``PARTITION_STOP_AFTER`` consecutive
    discoveries (the crypto profile; a single failure only skips that series until it passes
    again). Exit 6: a venue GEOMETRY change for tau to read, never a venue limit, so the capture
    does not block on it. Its line is not a ``STOPPED FOR GOOD`` line."""

    exit_code = 6
    headline = "STOPPED (partition)"


#: Every exit status a ``StopForGood`` can produce; the units list them all.
STOP_EXIT_CODES = frozenset(
    c.exit_code for c in (StopForGood, OwnVenueStop, ByteCapReached, PeerYield, PartitionStop)
)


class RefusedRequest(Exception):
    """A request the recorder must never make (not a GET, a path off the allowlist, a WS
    command other than subscribe, unsubscribe or update_subscription get_snapshot)."""


# ── signing ─────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Signer:
    key_id: str
    key: ed25519.Ed25519PrivateKey = field(repr=False)

    def headers(self, method: str, path: str, ts_ms: int | None = None) -> dict[str, str]:
        ts = str(int(time.time() * 1000) if ts_ms is None else ts_ms)
        message = f"{ts}{method.upper()}{path.split('?')[0]}".encode()
        return {
            "KALSHI-ACCESS-KEY": self.key_id,
            "KALSHI-ACCESS-TIMESTAMP": ts,
            "KALSHI-ACCESS-SIGNATURE": base64.b64encode(self.key.sign(message)).decode(),
        }

    def ws_headers(self) -> dict[str, str]:
        return self.headers("GET", WS_PATH)


def load_signer(env: Mapping[str, str] = os.environ) -> Signer:
    """The recorder's own Ed25519 key, from the two files its unit names. Fail closed."""
    key_path, id_path = env.get(KEY_PATH_ENV, ""), env.get(KEY_ID_PATH_ENV, "")
    if not key_path or not id_path:
        raise ConfigError(
            f"{KEY_PATH_ENV} and {KEY_ID_PATH_ENV} must both be set; the recorder never uses "
            "KALSHI_KEY_ID / KALSHI_PRIVATE_KEY"
        )
    try:
        key_id = Path(id_path).read_text().strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"key-id file {id_path} unreadable ({type(exc).__name__})") from None
    if not key_id:
        raise ConfigError(f"key-id file {id_path} is empty")
    if not _KEY_ID.fullmatch(key_id):
        raise ConfigError(f"key-id file {id_path} does not hold a UUID key ID")
    try:
        data = Path(key_path).read_bytes()
    except OSError as exc:
        raise ConfigError(f"key file {key_path} unreadable ({type(exc).__name__})") from None
    try:
        key = serialization.load_pem_private_key(data, password=None)
    except (ValueError, TypeError) as exc:
        raise ConfigError(f"key file {key_path} is not a PEM key ({type(exc).__name__})") from None
    if not isinstance(key, ed25519.Ed25519PrivateKey):
        raise ConfigError(f"key file {key_path} holds a {type(key).__name__}, not an Ed25519 key")
    return Signer(key_id, key)


# ── what the recorder may send ──────────────────────────────────────────────────────────


def check_request(method: str, path: str) -> None:
    if method.upper() != "GET":
        raise RefusedRequest(f"{method} is never allowed")
    bare = path.split("?")[0]
    if not any(p.fullmatch(bare) for p in _ALLOWED_PATHS):
        raise RefusedRequest(f"path {bare!r} is not on the allowlist")


def orderbook_path(ticker: str) -> str:
    path = f"{MARKETS_PATH}/{ticker}/orderbook"
    check_request("GET", path)
    return path


def ws_command(cmd_id: int, cmd: str, **params: object) -> str:
    if cmd not in WS_COMMANDS:
        raise RefusedRequest(f"WS command {cmd!r} is never allowed")
    if cmd == "update_subscription" and params.get("action") not in UPDATE_ACTIONS:
        raise RefusedRequest(
            f"update_subscription action {params.get('action')!r} is never allowed"
        )
    return json.dumps({"id": cmd_id, "cmd": cmd, "params": params})


def classify_status(status: int) -> str:
    """'ok' (200), 'stop' (401/403/429), 'venue' (5xx) or 'other'."""
    if status == 200:
        return "ok"
    if status in STOP_STATUSES:
        return "stop"
    return "venue" if status >= 500 else "other"


# ── the book-side tripwire ──────────────────────────────────────────────────────────────


def count_book_errors(messages: Iterable[str]) -> int:
    return sum(any(m in msg for m in BOOK_ERROR_MARKERS) for msg in messages)


def journal_entries(lines: Iterable[str]) -> tuple[list[tuple[int, str]], str | None]:
    """``journalctl -o json`` lines → ([(µs timestamp, message)], the last entry's
    ``__CURSOR``, or None when there is no entry). Progress is the cursor, never the
    timestamp: tied or stepped timestamps cannot skip a line. Raises ValueError, KeyError or
    TypeError on a malformed line; the caller treats that as unreadable."""
    out: list[tuple[int, str]] = []
    cursor: str | None = None
    for line in lines:
        if not line.strip():
            continue
        rec = json.loads(line)
        cur = rec["__CURSOR"]
        if not isinstance(cur, str):
            raise TypeError(f"__CURSOR is a {type(cur).__name__}")
        msg = rec.get("MESSAGE", "")
        if isinstance(msg, list):  # journald encodes non-UTF-8 messages as a byte array
            msg = bytes(msg).decode("utf-8", "replace")
        out.append((int(rec["__REALTIME_TIMESTAMP"]), str(msg)))
        cursor = cur
    return out, cursor


@dataclass
class Suspender:
    """REST suspension under book-side bursts (tau's ruling 1). ``observe`` is fed the count of
    new book-error lines at each check and returns the transition, if any:
    'suspend', 'extend', 'resume' or 'stop'."""

    quiet: timedelta = SUSPEND_QUIET
    max_per_day: int = MAX_SUSPENSIONS_PER_DAY
    suspended: bool = False
    last_error: datetime | None = None
    day: date | None = None
    today: int = 0

    def observe(self, now: datetime, new_errors: int) -> str | None:
        d = civil_day(now, Basis.KALSHI_ET)  # the Eastern day of the markets recorded
        if d != self.day:
            self.day, self.today = d, 0
        if new_errors > 0:
            self.last_error = now
            if self.suspended:
                return "extend"
            self.suspended = True
            self.today += 1
            return "stop" if self.today > self.max_per_day else "suspend"
        if self.suspended and self.last_error is not None and now - self.last_error >= self.quiet:
            self.suspended = False
            return "resume"
        return None

    @property
    def rest_allowed(self) -> bool:
        return not self.suspended


@dataclass
class RateWindow:
    """Events in a sliding hour; ``add`` returns True when the count exceeds ``limit``."""

    limit: int
    window: timedelta = timedelta(hours=1)
    events: deque[datetime] = field(default_factory=deque)

    def add(self, now: datetime) -> bool:
        self.events.append(now)
        while self.events and now - self.events[0] > self.window:
            self.events.popleft()
        return len(self.events) > self.limit


def backoff_s(n: int) -> int:
    """The wait before reconnect attempt ``n`` (1-based, within the hour):
    30, 60, 120, 240, 480, 480, … s. The cap is the value the schedule reaches."""
    return min(BACKOFF_CAP_S, int(BACKOFF_BASE_S * 2 ** (n - 1)))


def qa_next(tickers: Sequence[str], start: int) -> tuple[str | None, int]:
    """The next ticker of the QA rotation, and the next position."""
    if not tickers:
        return None, 0
    start %= len(tickers)
    return tickers[start], (start + 1) % len(tickers)


# ── storage ─────────────────────────────────────────────────────────────────────────────

#: Each column's storage type. ``add`` coerces a value of any other type to None and records
#: why in ``parse_error``, so one poisoned frame can never fail a flush.
_TYPES: dict[str, tuple[type, ...]] = {
    "recv_ns": (int,), "kind": (str,), "type": (str,), "sid": (int,), "seq": (int,),
    "ticker": (str,), "raw": (bytes,), "use_yes_price": (bool,), "price_convention": (str,),
    "side": (str,), "price": (str,), "qty": (str,), "levels": (str,), "parse_error": (str,),
}  # fmt: skip
COLUMNS = tuple(_TYPES)


def encodable(s: str) -> str:
    """``s`` with anything UTF-8 cannot encode (a lone surrogate) replaced by "?"."""
    return s.encode("utf-8", "replace").decode("utf-8")


#: The venue's WS message types the recorder knows. A stats key is derived only from these, so
#: a venue ``type`` can never inject a field into the SUMMARY line.
KNOWN_TYPES = frozenset(
    {"orderbook_snapshot", "orderbook_delta", "trade", "subscribed", "unsubscribed", "ok", "error"}
)


def as_int64(value: object) -> int | None:
    """``value`` when it is an int (never a bool) within int64, else None."""
    if isinstance(value, int) and not isinstance(value, bool) and _INT64[0] <= value <= _INT64[1]:
        return value
    return None


@dataclass
class ParquetSink:
    """Append-only parquet: each write makes a NEW file
    ``<root>/<UTC date>/<HHMMSS>_<pid>_<n>.parquet``; an existing file is never rewritten."""

    root: Path
    rows: list[dict] = field(default_factory=list)
    files: int = 0

    def add(self, **row: object) -> None:
        clean = {c: row.get(c) for c in COLUMNS}
        bad = []
        for c, ok in _TYPES.items():
            v = clean[c]
            if v is None:
                continue
            if (int in ok and as_int64(v) is None) or not isinstance(v, ok):
                bad.append(f"{c}: {type(v).__name__} {encodable(str(v))[:40]!r}")
                clean[c] = None
            elif isinstance(v, str) and encodable(v) != v:  # a lone surrogate: raw keeps it
                bad.append(f"{c}: not UTF-8 encodable")
                clean[c] = encodable(v)
        if bad:
            prior = clean["parse_error"]
            clean["parse_error"] = "; ".join([str(prior), *bad] if prior else bad)
        self.rows.append(clean)

    def take(self) -> list[dict]:
        """Swap the buffer out, so frames keep arriving while the batch is written."""
        rows, self.rows = self.rows, []
        return rows

    def restore(self, rows: list[dict]) -> None:
        """A batch whose write failed goes back IN FRONT of the newer rows, never lost."""
        self.rows[:0] = rows

    def write(self, rows: list[dict]) -> tuple[Path, int, str | None] | None:
        """One new file for ``rows``: (its path, its size, a note), or None for no rows.
        PUBLICATION IS THE COMMIT POINT: once ``os.link`` succeeds the batch is written, so a
        later cleanup or stat failure is returned as the note, never raised (raising would make
        the caller re-queue rows that are already in a file)."""
        if not rows:
            return None
        first = datetime.fromtimestamp(int(rows[0]["recv_ns"]) / 1e9, tz=UTC)
        self.files += 1
        path = (
            self.root
            / civil_day(first, Basis.INTERNAL_UTC).isoformat()  # the folder: bookkeeping
            / f"{first:%H%M%S}_{os.getpid()}_{self.files}.parquet"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        schema = pa.schema(
            [
                ("recv_ns", pa.int64()),
                ("kind", pa.string()),
                ("type", pa.string()),
                ("sid", pa.int64()),
                ("seq", pa.int64()),
                ("ticker", pa.string()),
                ("raw", pa.binary()),  # the frame's bytes exactly as received
                ("use_yes_price", pa.bool_()),
                ("price_convention", pa.string()),
                ("side", pa.string()),
                ("price", pa.string()),  # a Decimal's string, never a float
                ("qty", pa.string()),
                ("levels", pa.string()),
                ("parse_error", pa.string()),
            ]
        )
        table = pa.Table.from_pylist(rows, schema=schema)
        tmp = path.with_name(f".{path.name}.tmp")
        pq.write_table(table, tmp, compression="zstd")
        try:
            os.link(tmp, path)  # the commit point
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        try:
            tmp.unlink(missing_ok=True)
            return path, path.stat().st_size, None
        except OSError as exc:
            return path, 0, f"published, but its cleanup or stat failed ({type(exc).__name__})"

    def flush(self) -> Path | None:
        """Synchronous take + write; a failed write restores the batch and re-raises."""
        rows = self.take()
        try:
            done = self.write(rows)
        except BaseException:
            self.restore(rows)
            raise
        return done[0] if done else None


_SINK_FILE = re.compile(r"(\d{6})_\d+_\d+\.parquet")


def day_bytes_on_disk(root: Path, et_day: date) -> int:
    """The bytes of ``root``'s published parquet files whose first row falls in ``et_day``
    (America/New_York), whichever process wrote them. ``ParquetSink`` folders by the first
    row's UTC date and names a file by its UTC ``HHMMSS``, so an ET day spans two UTC folders.
    Unpublished temps (``.<name>.tmp``) and files not named by the sink are never counted."""
    total = 0
    for folder in (et_day, et_day + timedelta(days=1)):  # ET is behind UTC: day D and D+1
        d = root / folder.isoformat()
        if not d.is_dir():
            continue
        for p in d.iterdir():
            m = _SINK_FILE.fullmatch(p.name)
            if m is None:
                continue
            first = datetime.strptime(f"{folder.isoformat()}{m.group(1)}", "%Y-%m-%d%H%M%S")
            if civil_day(first.replace(tzinfo=UTC), Basis.KALSHI_ET) != et_day:
                continue
            try:
                total += p.stat().st_size
            except OSError:
                continue
    return total


def summary_line(
    day: date, stats: Mapping[str, object], final: bool = False, label: str = "v4-forward"
) -> str:
    """The one journal line a day tau reads health from (GMK_CAPTURE_PLAN §0). The line
    printed at exit is marked ``final``: it covers the day so far. ``label`` is the recorder
    profile's (``book_registry``): the weather recorder's is ``v4-forward``, unchanged."""
    body = " ".join(f"{k}={stats[k]}" for k in sorted(stats))
    tag = " final" if final else ""
    return f"{label} SUMMARY recorder{tag} day={day.isoformat()} {body}"


# ── parsing (Decimal strings; the RAW frame is always kept, so a parser bug loses nothing) ──


def decimal_str(value: object) -> str:
    """A venue ``*_dollars`` / ``*_fp`` string, validated as a Decimal and kept as its string.
    Never through a float (``int(float("0.29") * 100)`` is 28)."""
    if not isinstance(value, str):
        raise ValueError(f"expected a decimal string, got {type(value).__name__}")
    d = Decimal(value)
    if not d.is_finite():
        raise ValueError(f"not a finite decimal: {value!r}")
    return str(d)


def _levels(msg: Mapping, key: str) -> list[list[str]]:
    """A snapshot side; the venue OMITS the key for an empty side (empty, not an error)."""
    return [[decimal_str(p), decimal_str(q)] for p, q in msg.get(key, [])]


def parse_frame(data: Mapping) -> dict:
    """The parsed columns for one WS frame (asyncapi field names, 2026-10-02 re-read). Raises
    ValueError/KeyError/TypeError/InvalidOperation on a malformed frame; the caller records the
    raw bytes and the error."""
    typ, msg = data.get("type"), data.get("msg")
    if msg is None:
        msg = {}
    if typ in ("orderbook_snapshot", "orderbook_delta", "trade") and not isinstance(msg, Mapping):
        raise TypeError(f"msg is a {type(msg).__name__}")
    if typ == "orderbook_snapshot":
        levels = {"yes": _levels(msg, "yes_dollars_fp"), "no": _levels(msg, "no_dollars_fp")}
        return {"ticker": msg["market_ticker"], "levels": json.dumps(levels)}
    if typ == "orderbook_delta":
        for k in ("market_ticker", "market_id", "price_dollars", "delta_fp", "side"):
            if k not in msg:
                raise KeyError(k)
        if msg["side"] not in ("yes", "no"):
            raise ValueError(f"side {msg['side']!r}")
        return {
            "ticker": msg["market_ticker"],
            "side": msg["side"],
            "price": decimal_str(msg["price_dollars"]),
            "qty": decimal_str(msg["delta_fp"]),  # may be negative, e.g. "-54.00"
        }
    if typ == "trade":
        # The direction is the canonical taker_outcome_side (asyncapi: required); the
        # deprecated taker_side is read ONLY when the canonical field is absent. The price is
        # yes_price_dollars whatever the direction: direction never inverts the price.
        side = msg["taker_outcome_side"] if "taker_outcome_side" in msg else msg["taker_side"]
        return {
            "ticker": msg["market_ticker"],
            "side": side,
            "price": decimal_str(msg["yes_price_dollars"]),
            "qty": decimal_str(msg["count_fp"]),
        }
    return {"ticker": msg.get("market_ticker") if isinstance(msg, Mapping) else None}


def parse_rest_orderbook(data: object) -> dict:
    """A QA row's ``levels`` from the REST order book (``orderbook_fp``; openapi): YES bids and
    NO bids, each in its own leg's price, as Decimal strings. The REMOVED integer-cent shape
    (``{"orderbook": {"yes": [[1, 5]], …}}``) raises KeyError, so it becomes the row's
    parse_error."""
    if not isinstance(data, Mapping):
        raise TypeError(f"body is a {type(data).__name__}")
    book = data["orderbook_fp"]
    if not isinstance(book, Mapping):
        raise TypeError(f"orderbook_fp is a {type(book).__name__}")
    levels = {"yes": _levels(book, "yes_dollars"), "no": _levels(book, "no_dollars")}
    return {"levels": json.dumps(levels)}


def in_maintenance(now: datetime) -> bool:
    """Kalshi's weekly maintenance, Thursday 03:00-05:00 America/New_York (the docs)."""
    local = now.astimezone(ZoneInfo("America/New_York"))
    return local.weekday() == 3 and 3 <= local.hour < 5


def no_leg_price(yes_leg_price: str) -> str:
    """Under ``use_yes_price=true`` (``USE_YES_PRICE``), a NO-side level arrives in YES-leg
    pricing: a no-side level at ``p`` is a NO bid at ``1 - p`` in no-leg terms, i.e. the REST
    order book's ``no_dollars`` price. Exact Decimal arithmetic: ``"0.4600"`` -> ``"0.5400"``."""
    return str(Decimal("1") - Decimal(decimal_str(yes_leg_price)))
