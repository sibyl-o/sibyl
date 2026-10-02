"""v4-next Kalshi order-book recorder: the pure half (GMK_CAPTURE_PLAN §3 and tau's rulings §7,
#2445). It serves S2+ (the tick-floor maker), S4 and L1's book. RESEARCH ONLY.

READ-ONLY BY CONSTRUCTION. Neither this module nor its entrypoint imports anything from
``sibyl.exchanges``: ``sibyl/exchanges/kalshi/__init__.py`` imports the order-capable
``KalshiClient``, so even ``KalshiAuth`` would load it. Instead:
- the recorder signs its own requests (``Signer``, Ed25519, the venue's spec below);
- its REST requests pass ``check_request``: GET only, on two path patterns (the market list
  and one market's order book);
- its WebSocket commands pass ``ws_command``: subscribe and unsubscribe only.

Tests pin all three, and that no ``sibyl.exchanges`` module is loaded in a fresh interpreter
after importing the entrypoint.

THE KEY is credential isolation, NOT extra rate budget: the account limits and gmk's shared
public IP still apply.
- It is read from the files named by ``SIBYL_KALSHI_RECORDER_KEY_PATH`` (an Ed25519 PEM) and
  ``SIBYL_KALSHI_RECORDER_KEY_ID_PATH``.
- It NEVER falls back to ``KALSHI_KEY_ID`` / ``KALSHI_PRIVATE_KEY``.
- A missing, unreadable, empty or non-Ed25519 key fails closed (``ConfigError``). The message
  names the path and the exception type only; it never shows key material.

SIGNING (the venue's spec, re-pinned here, not copied from ``exchanges/kalshi/auth.py``):
- ``KALSHI-ACCESS-SIGNATURE`` = base64(Ed25519 signature of ``ts_ms + METHOD + path``), where
  the path has its query string stripped;
- ``KALSHI-ACCESS-KEY`` and ``KALSHI-ACCESS-TIMESTAMP`` are sent alongside;
- the WebSocket handshake signs ``GET`` and the WS path.

TRIPWIRES (tau, 2026-10-02):
- The recorder's OWN 401/403/429, on REST or on the WS handshake: STOP FOR GOOD
  (``StopForGood``). It may be contributing.
- A book-side burst (a new ``BOOK_ERROR_MARKERS`` line in the frozen weather books' journals),
  or the recorder's own 5xx: SUSPEND REST (discovery + QA) while the WebSocket stays open.
  - Resume once no new error line has been seen for 30 min.
  - More than 3 suspensions in one America/New_York calendar day: stop for good.
- More than 20 resubscribes (sequence gaps), or 12 reconnects, within an hour: stop for good.
- REST budget: discovery is 20 GETs an hour (one per series); QA is at most 30 order-book GETs
  an hour.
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

_ALLOWED_PATHS = (
    re.compile(r"^/trade-api/v2/markets$"),
    re.compile(r"^/trade-api/v2/markets/[A-Z0-9][A-Z0-9.\-]*/orderbook$"),
)
WS_COMMANDS = frozenset({"subscribe", "unsubscribe", "update_subscription"})
#: update_subscription is allowed ONLY to re-snapshot (asyncapi: get_snapshot "returns an
#: orderbook_snapshot for the requested market_tickers without modifying the subscription").
UPDATE_ACTIONS = frozenset({"get_snapshot"})
#: Pinned on every orderbook subscribe and stored with every frame. asyncapi: the default is
#: false today (NO levels in no-leg pricing) and will FLIP to true, after which false is no
#: longer honored. True is honored now and is the only behavior after the flip, so a stored
#: convention can never be wrong; false would silently double-invert after the flip.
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
QA_PER_HOUR = 30
SUSPEND_QUIET = timedelta(minutes=30)
MAX_SUSPENSIONS_PER_DAY = 3
MAX_RESUBSCRIBES_PER_HOUR = 20
MAX_RECONNECTS_PER_HOUR = 12


class ConfigError(Exception):
    """The recorder cannot start: its key is missing or unusable. Fail closed."""


class StopForGood(Exception):
    """A tripwire fired. The recorder stops and must not restart until tau reads it."""


class RefusedRequest(Exception):
    """A request the recorder must never make (not a GET, a path off the allowlist, a WS
    command other than subscribe/unsubscribe)."""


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
    except OSError as exc:
        raise ConfigError(f"key-id file {id_path} unreadable ({type(exc).__name__})") from None
    if not key_id:
        raise ConfigError(f"key-id file {id_path} is empty")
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
    if not any(p.match(bare) for p in _ALLOWED_PATHS):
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


def journal_messages(lines: Iterable[str], after_us: int) -> tuple[list[str], int]:
    """``journalctl -o json`` lines → (messages strictly after ``after_us``, the newest
    timestamp seen, or ``after_us``)."""
    out: list[str] = []
    newest = after_us
    for line in lines:
        if not line.strip():
            continue
        rec = json.loads(line)
        ts = int(rec.get("__REALTIME_TIMESTAMP", 0))
        if ts <= after_us:
            continue
        msg = rec.get("MESSAGE", "")
        if isinstance(msg, list):  # journald encodes non-UTF-8 messages as a byte array
            msg = bytes(msg).decode("utf-8", "replace")
        out.append(str(msg))
        newest = max(newest, ts)
    return out, newest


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


def qa_batch(tickers: Sequence[str], start: int, n: int = QA_PER_HOUR) -> tuple[list[str], int]:
    """The next ``n`` tickers of a rotation (each at most once per batch), and the next start."""
    if not tickers:
        return [], 0
    k = min(n, len(tickers))
    start %= len(tickers)
    batch = [tickers[(start + i) % len(tickers)] for i in range(k)]
    return batch, (start + k) % len(tickers)


# ── storage ─────────────────────────────────────────────────────────────────────────────

COLUMNS = (
    "recv_ns", "kind", "type", "sid", "seq", "ticker", "raw", "use_yes_price",
    "side", "price", "qty", "levels", "parse_error",
)  # fmt: skip


@dataclass
class ParquetSink:
    """Append-only parquet: each flush writes a NEW file
    ``<root>/<UTC date>/<HHMMSS>_<pid>_<n>.parquet``; an existing file is never rewritten."""

    root: Path
    rows: list[dict] = field(default_factory=list)
    files: int = 0
    bytes_written: int = 0

    def add(self, **row: object) -> None:
        self.rows.append({c: row.get(c) for c in COLUMNS})

    def flush(self) -> Path | None:
        if not self.rows:
            return None
        import pyarrow as pa
        import pyarrow.parquet as pq

        first = datetime.fromtimestamp(int(self.rows[0]["recv_ns"]) / 1e9, tz=UTC)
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
                ("side", pa.string()),
                ("price", pa.string()),  # a Decimal's string, never a float
                ("qty", pa.string()),
                ("levels", pa.string()),
                ("parse_error", pa.string()),
            ]
        )
        table = pa.Table.from_pylist(self.rows, schema=schema)
        tmp = path.with_name(f".{path.name}.tmp")
        pq.write_table(table, tmp, compression="zstd")
        try:
            os.link(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
        self.bytes_written += path.stat().st_size
        self.rows = []
        return path


def summary_line(day: date, stats: Mapping[str, object]) -> str:
    """The one journal line a day tau reads health from (GMK_CAPTURE_PLAN §0)."""
    body = " ".join(f"{k}={stats[k]}" for k in sorted(stats))
    return f"v4-forward SUMMARY recorder day={day.isoformat()} {body}"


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
    typ, msg = data.get("type"), data.get("msg") or {}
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
        return {
            "ticker": msg["market_ticker"],
            "side": msg["taker_side"],
            "price": decimal_str(msg["yes_price_dollars"]),
            "qty": decimal_str(msg["count_fp"]),
        }
    return {"ticker": msg.get("market_ticker") if isinstance(msg, Mapping) else None}


def in_maintenance(now: datetime) -> bool:
    """Kalshi's weekly maintenance, Thursday 03:00-05:00 America/New_York (the docs)."""
    local = now.astimezone(ZoneInfo("America/New_York"))
    return local.weekday() == 3 and 3 <= local.hour < 5


def no_leg_price(yes_leg_price: str) -> str:
    """Under ``use_yes_price=true`` (``USE_YES_PRICE``), a NO-side level arrives in YES-leg
    pricing: a no-side level at ``p`` is a NO bid at ``1 - p`` in no-leg terms. Exact Decimal
    arithmetic: ``"0.4600"`` -> ``"0.5400"``."""
    return str(Decimal("1") - Decimal(decimal_str(yes_leg_price)))
