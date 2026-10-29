"""The crypto historical backfill (``sibyl.research.crypto_backfill`` and
``scripts/crypto_backfill.py``): the allowlist, live -> historical routing, the two candle
schemas, the OUTCOME-BLIND rung band (the prior event's anchor), legacy events and reselect,
the candle range cap, chunks, resume and widening, the request cap, 429 pacing (retry, backoff,
the adaptive gap) and the backfill's OWN trip file, the recorder refusal, plan mode and the
import boundary. FAKES ONLY: no Kalshi, no gmk, no
systemctl.

Venue objects are the venue's bytes from public GETs probed on 2026-10-27
(``fixtures/crypto_backfill_probe_2026-10-27.json``: each ladder trimmed to its two tails and
the seven rungs around the YES rung; candles trimmed to four per path). The archive-depth
shapes (an old archived ladder carrying ``expiration_value`` on its YES rung only; the 400 on a
candle range over 5000 periods) are from the 2026-10-28 probe, rebuilt here from the 2026-10-27
ladders rather than stored."""

from __future__ import annotations

import ast
import copy
import importlib.util
import io
import json
import os
import subprocess
import sys
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import pyarrow.parquet as pq
import pytest

from sibyl.research import crypto_backfill as cb

_REPO = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO / "scripts" / "crypto_backfill.py"
_MODULE = _REPO / "src" / "sibyl" / "research" / "crypto_backfill.py"
_FIX = json.loads(
    (Path(__file__).parent / "fixtures" / "crypto_backfill_probe_2026-10-27.json").read_text()
)

LIVE_EVENT = "KXBTC-26OCT2417"  # live-listed in the probe (close 2026-10-24T21:00Z)
HIST_EVENT = "KXBTC-26JUL1517"  # archived: live listing empty, /historical has it
CLI_EVENT = "KXBTC-26OCT2500"  # close 2026-10-25T04:00Z = 00:00 EDT
CLI_NOW = datetime(2026, 10, 25, 4, 31, tzinfo=UTC)  # only hour 00 is past close + 30 min


def _load_script() -> Any:
    spec = importlib.util.spec_from_file_location("crypto_backfill_script", _SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


script = _load_script()

#: The script's path defaults AS IMPORTED (the real gmk paths): only the pins read them.
_GMK_DEFAULTS = {
    name: getattr(script, name)
    for name in ("DEFAULT_DATA_BASE", "DEFAULT_TRAIN_ROOT", "DEFAULT_OWN_TRIP_FILE",
                 "DEFAULT_PEER_TRIP_FILE")
} | {"cap.DEFAULT_TRIP_FILE": script.cap.DEFAULT_TRIP_FILE}  # fmt: skip


@pytest.fixture(autouse=True)
def _hermetic_defaults(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: Any) -> Path:
    """Every path default under a per-test tmp dir: the one-way yield ALWAYS checks the
    capture's trip file, whatever ``--peer-trip-file`` says, so a test left on the real default
    read gmk's LIVE file and went red on every PR while it existed (2026-10-29, 79 tests). The
    scripts conftest's ``gmk_data_guard`` fails any touch of the real tree."""
    base = tmp_path_factory.mktemp("gmk_base")
    capture = base / "data" / "crypto_forward" / "crypto_determinations.429-TRIPPED"
    train = base / "data" / "crypto_backfill"
    monkeypatch.setattr(script.cap, "DEFAULT_TRIP_FILE", capture)
    monkeypatch.setattr(script, "DEFAULT_PEER_TRIP_FILE", capture)
    monkeypatch.setattr(script, "DEFAULT_DATA_BASE", base)
    monkeypatch.setattr(script, "DEFAULT_TRAIN_ROOT", train)
    monkeypatch.setattr(script, "DEFAULT_OWN_TRIP_FILE", train / script.TRIP_FILE_NAME)
    return base


#: The watch's REAL readers, as imported (the autouse fixture below replaces them per test).
_REAL_READERS = (script.read_unit_state, script.read_timer_next, script.read_journal,
                 script.read_lock_held)  # fmt: skip


@pytest.fixture(autouse=True)
def _hermetic_live_readers(monkeypatch: pytest.MonkeyPatch) -> None:
    """The live-job watch's real readers run systemctl and journalctl: never in a test. By
    default the capture is idle, its timer unscheduled, every journal empty; a test of the
    watch passes its own readers to ``main``."""
    monkeypatch.setattr(script, "read_unit_state", lambda unit: "inactive")
    monkeypatch.setattr(script, "read_timer_next", lambda timer: (True, None))
    monkeypatch.setattr(script, "read_journal", lambda unit, cursor, since: ([], cursor))
    monkeypatch.setattr(script, "read_lock_held", lambda path: False)


def write_split(base: Path, *, train_root: str = "root", holdout_root: str | None = None,
                train_start: str = "2024-10-25", train_end: str = "2026-12-31",
                holdout_start: str = "2027-01-01", holdout_end: str = "2027-01-31",
                forward_start: str = "2027-02-01", excluded: tuple[str, ...] = ("2027-01-15",),
                name: str = "split.toml", drop: str | None = None,
                extra: str = "") -> Path:  # fmt: skip
    """A split toml under ``base`` (the default: every 2026 date is TRAIN, so the pre-split
    CLI tests keep their dates). ``drop``: a key left out; ``extra``: lines appended."""
    keys = {
        "train_start": train_start, "train_end": train_end, "holdout_start": holdout_start,
        "holdout_end": holdout_end, "forward_start": forward_start,
        "train_root": train_root, "holdout_root": holdout_root or f"{train_root}_holdout",
        "holdout_manifest": "MANIFEST.jsonl", "forward_backfill_root": "fwd",
    }  # fmt: skip
    lines = [f'{k} = "{v}"' for k, v in keys.items() if k != drop]
    if drop != "excluded_holdout_days":
        lines.append("excluded_holdout_days = [" + ", ".join(f'"{d}"' for d in excluded) + "]")
    if drop != "series":
        lines.append('series = ["KXBTC", "KXETH"]')
    base.mkdir(parents=True, exist_ok=True)
    path = base / name
    path.write_text("\n".join(lines) + "\n" + extra)
    return path


#: The script's per-event paths (no cutoff read, no live batch): the CLI tests below pin
#: request sequences and budgets of those paths; the P2 tests pin the defaults themselves.
PER_EVENT = ["--no-cutoff-routing", "--no-live-batch"]


def _root_args(root: Path) -> list[str]:
    """``--data-base``/``--split`` making ``root`` the TRAIN root (the old ``--root``), on the
    per-event paths (:data:`PER_EVENT`)."""
    split = write_split(root.parent, train_root=root.name, name=f"{root.name}.split.toml")
    return ["--data-base", str(root.parent), "--split", str(split), *PER_EVENT]


def _iso_z(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _retick(markets: list[dict], src: str, dst: str) -> list[dict]:
    """``markets`` renamed to ``dst``, its open/close times set the way the venue's are (the
    probes): the close is ``dst``'s ET wall clock, the open the close of the prior the ticker
    convention expects (an hourly event 1 h back; the 17:00 ET event at 16:00 ET the previous
    day, 25 h)."""
    out = copy.deepcopy(markets)
    close = _iso_z(cb.event_close_utc(dst))
    opened = _iso_z(cb.event_close_utc(cb.expected_prior(dst)))
    for m in out:
        m["ticker"] = m["ticker"].replace(src, dst, 1)
        m["event_ticker"] = dst
        m["open_time"], m["close_time"] = opened, close
    return out


def live_ladder(event: str = LIVE_EVENT) -> list[dict]:
    return _retick(_FIX["live_listing"]["markets"], LIVE_EVENT, event)


def hist_ladder(event: str = HIST_EVENT) -> list[dict]:
    return _retick(_FIX["historical_listing"]["markets"], HIST_EVENT, event)


class _Resp:
    def __init__(self, status: int, body: Any = None, headers: dict | None = None) -> None:
        self.status_code = status
        self._body = body
        self.headers = headers or {}

    def json(self) -> Any:
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class Venue:
    """Routes the four allowed GETs. ``live``/``hist``: event -> markets. ``page``: listing
    page size (cursor = next offset). ``live_404``: tickers whose LIVE candles 404 (default:
    every ticker of an archive-only event). ``status``: a substring of the URL -> a status
    answered instead (e.g. 429). ``script``: responses answered to the next GETs in order
    (None = route normally), before ``status``."""

    def __init__(self, live: dict | None = None, hist: dict | None = None, *,
                 page: int | None = None, status: dict[str, int] | None = None,
                 live_candles: dict | None = None, hist_candles: dict | None = None) -> None:  # fmt: skip
        self.live = live or {}
        self.hist = hist or {}
        self.page = page
        self.status = status or {}
        self.live_404: set[str] = set()
        self.live_candles = live_candles or _FIX["live_candles"]
        self.hist_candles = hist_candles or _FIX["archive_candles"]
        self.script: list[_Resp | None] = []
        self.urls: list[str] = []
        self.closed = False
        #: GET /historical/cutoff: the market_settled_ts answered (None: a 404)
        self.cutoff: str | None = None
        #: the live batch: tickers it leaves out, and a status answered instead of 200
        self.batch_omit: set[str] = set()
        self.batch_status: int | None = None

    def close(self) -> None:
        self.closed = True

    def get(self, url: str) -> _Resp:
        self.urls.append(url)
        if self.script:
            scripted = self.script.pop(0)
            if scripted is not None:
                return scripted
        for frag, st in self.status.items():
            if frag in url:
                return _Resp(st, {"error": {"code": "x"}})
        parts = urlsplit(url)
        q = dict(parse_qsl(parts.query))
        path = parts.path
        if path.endswith("/historical/cutoff"):
            if self.cutoff is None:
                return _Resp(404, {"error": {"code": "not_found"}})
            return _Resp(200, {"market_settled_ts": self.cutoff, "trades_created_ts": self.cutoff,
                               "orders_updated_ts": self.cutoff,
                               "market_positions_last_updated_ts": self.cutoff})  # fmt: skip
        if path.endswith("/markets/candlesticks"):  # the live batch: what single GETs return
            if self.batch_status is not None:
                return _Resp(self.batch_status, {"error": {"code": "x"}})
            entries = []
            for t in q["market_tickers"].split(","):
                if (
                    t in self.batch_omit
                    or t in self.live_404
                    or t.rsplit("-", 1)[0] not in self.live
                ):
                    continue
                entries.append({"market_ticker": t, "candlesticks":
                                copy.deepcopy(self.live_candles["candlesticks"])})  # fmt: skip
            return _Resp(200, {"markets": entries})
        if path.endswith("/candlesticks"):
            ticker = path.split("/")[-2]
            event = ticker.rsplit("-", 1)[0]
            if "/historical/" in path:
                body = copy.deepcopy(self.hist_candles)
            else:
                if ticker in self.live_404 or event not in self.live:
                    return _Resp(404, _FIX["live_404"])
                body = copy.deepcopy(self.live_candles)
            body["ticker"] = ticker
            return _Resp(200, body)
        book = self.hist if "/historical/" in path else self.live
        markets = book.get(q["event_ticker"], [])
        if self.page is None:
            return _Resp(200, {"cursor": "", "markets": copy.deepcopy(markets)})
        off = int(q.get("cursor") or 0)
        chunk = markets[off : off + self.page]
        nxt = str(off + self.page) if off + self.page < len(markets) else ""
        return _Resp(200, {"cursor": nxt, "markets": copy.deepcopy(chunk)})

    def kinds(self) -> list[str]:
        out = []
        for u in self.urls:
            p = urlsplit(u).path
            if p.endswith("/historical/cutoff") or p.endswith("/markets/candlesticks"):
                out.append("cutoff" if p.endswith("/cutoff") else "live-batch")
                continue
            hist = "/historical/" in p
            kind = "candles" if p.endswith("/candlesticks") else "listing"
            out.append(f"{'hist' if hist else 'live'}-{kind}")
        return out


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0
        self.slept: list[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.t += s


def client(venue: Venue, *, max_requests: int = 500, clock: Clock | None = None,
           throttle_s: float = 0.2) -> cb.BackfillClient:  # fmt: skip
    c = clock or Clock()
    return cb.BackfillClient(venue, throttle_s=throttle_s, max_requests=max_requests,
                             clock=c.now, sleep=c.sleep)  # fmt: skip


def seed_prior(root: Path, event: str, value: str | None = "80404.83", *,
               yes: str | None = None, prior: str | None = None) -> str:  # fmt: skip
    """Store the PRIOR event's ladder (no candles file) so ``event``'s anchor is read from the
    store with zero GETs. ``value``: every market's expiration_value (None: blank everywhere,
    the YES rung named by ``yes`` suffix). ``prior``: default the expected prior (the fixture
    ladders open where it closes, :func:`_retick`)."""
    prior = prior or cb.expected_prior(event)
    ladder = live_ladder(prior)
    for m in ladder:
        m["expiration_value"] = value if value is not None else ""
        if yes is not None:
            m["result"] = "yes" if m["ticker"].endswith(yes) else "no"
    rows = [cb._market_row(m, event=prior, source=cb.LIVE, fetched_at="x", verdict="ok",
                           value=None) for m in ladder]  # fmt: skip
    # stamped as the current code writes a ladder (a v2 row): an unstamped file is LEGACY,
    # which the startup check refuses under the TRAIN root
    cb.stamp_selection(rows, band=None, anchor=None)
    cb.BackfillStore(root).write_markets(prior, rows)
    return prior


def _seed_all(venue: Venue, root: Path, events: list[str]) -> None:
    """Seed the expected prior of each event the venue lists (at that event's own fixture scalar, so
    the band sits where the fixture's YES rung is), unless the prior is itself in ``events``."""
    for e in events:
        ladder = venue.live.get(e) or venue.hist.get(e)
        prior = cb.expected_prior(e)
        if (
            ladder
            and prior not in events
            and not cb.BackfillStore(root).markets_path(prior).exists()
        ):
            seed_prior(root, e, str(ladder[0]["expiration_value"]))


def run(venue: Venue, root: Path, events: list[str], *, seed: bool = True,
        **kw: Any) -> cb.RunResult:  # fmt: skip
    max_requests = kw.pop("max_requests", 500)
    if seed:
        _seed_all(venue, root, events)
    return cb.backfill(events, client=client(venue, max_requests=max_requests),
                       store=cb.BackfillStore(root), log=cb.EventsLog(root / "events.jsonl"),
                       **kw)  # fmt: skip


def _markets_file(root: Path, event: str) -> list[dict]:
    return pq.read_table(cb.BackfillStore(root).markets_path(event)).to_pylist()


def _candles_file(root: Path, event: str) -> list[dict]:
    return pq.read_table(cb.BackfillStore(root).candles_path(event)).to_pylist()


# ── the allowlist ──────────────────────────────────────────────────────────────────────────

B = "https://api.elections.kalshi.com/trade-api/v2"
T = "KXBTC-26OCT2417-B80375"
CQ = "start_ts=1&end_ts=2&period_interval=1"


@pytest.mark.parametrize("url", [
    f"{B}/markets?event_ticker=KXBTC-26OCT2417&limit=200",
    f"{B}/markets?event_ticker=KXETH-26OCT2417&limit=200&cursor=abc",
    f"{B}/historical/markets?event_ticker=KXBTC-26JUL1517&limit=200",
    f"{B}/series/KXBTC/markets/{T}/candlesticks?{CQ}",
    f"{B}/historical/markets/{T}/candlesticks?start_ts=1&end_ts=2&period_interval=60",
    f"{B}/historical/cutoff",  # the live/archive boundary: timestamps only
    f"{B}/markets/candlesticks?market_tickers={T},{T}X&start_ts=1&end_ts=2&period_interval=1",
])  # fmt: skip
def test_the_allowed_gets_pass(url: str) -> None:
    assert cb.guard_url(url) == url


@pytest.mark.parametrize("url", [
    f"http://api.elections.kalshi.com/trade-api/v2/markets?event_ticker={LIVE_EVENT}",
    f"https://api.kalshi.com/trade-api/v2/markets?event_ticker={LIVE_EVENT}",
    f"https://evil.example/trade-api/v2/markets?event_ticker={LIVE_EVENT}",
    f"{B}/portfolio/orders?event_ticker={LIVE_EVENT}",
    f"{B}/markets/{T}/orderbook",
    f"{B}/markets?event_ticker=KXHIGHNY-26OCT2417",  # another series
    f"{B}/markets?event_ticker=KXSOL-26OCT2417",
    f"{B}/markets",  # no event filter
    f"{B}/markets?event_ticker={LIVE_EVENT}&status=open",  # extra param
    f"{B}/markets?event_ticker={LIVE_EVENT}&event_ticker=KXBTC-26OCT2418",  # duplicate
    f"{B}/markets?event_ticker={LIVE_EVENT}#frag",
    f"{B}/series/KXETH/markets/{T}/candlesticks?{CQ}",  # series segment != ticker's series
    f"{B}/series/KXHIGHNY/markets/KXHIGHNY-26OCT2417-B70/candlesticks?{CQ}",
    f"{B}/series/KXBTC/markets/{T}/candlesticks?{CQ}&limit=5",  # extra param
    f"{B}/series/KXBTC/markets/{T}/candlesticks?start_ts=1&end_ts=2",  # missing period
    f"{B}/series/KXBTC/markets/{T}/candlesticks?start_ts=1&end_ts=2&period_interval=1440",
    f"{B}/historical/markets/{T}/candlesticks?start_ts=-1&end_ts=2&period_interval=1",
    f"{B}/markets/candlesticks?market_tickers={T}",  # a batch missing its window
    f"{B}/historical/cutoff?limit=1",  # the cutoff takes no parameter
    # a batch of TWO events: it could span two roots (TRAIN and holdout); one event only
    f"{B}/markets/candlesticks?market_tickers={T},KXBTC-26OCT2418-B1&start_ts=1&end_ts=2"
    "&period_interval=1",
    f"{B}/markets/candlesticks?market_tickers={T},{T}&start_ts=1&end_ts=2&period_interval=1",
    f"{B}/markets/candlesticks?market_tickers=KXHIGHNY-26OCT2417-B70&start_ts=1&end_ts=2"
    "&period_interval=1",  # another series
    f"{B}/markets/candlesticks?market_tickers={T}&start_ts=1&end_ts=2&period_interval=1440",
    f"{B}/markets/candlesticks?market_tickers={T}&start_ts=1&end_ts=2&period_interval=1"
    "&include_latest_before_start=true",  # extra param
    # 101 tickers, and 3 tickers x 3,601 one-minute candles (> 10,000 in all)
    f"{B}/markets/candlesticks?market_tickers="
    + ",".join(f"{T}{i}" for i in range(101)) + "&start_ts=1&end_ts=2&period_interval=1",
    f"{B}/markets/candlesticks?market_tickers={T},{T}A,{T}B&start_ts=0&end_ts=216000"
    "&period_interval=1",
    f"{B}/markets?event_ticker={LIVE_EVENT}%0A&limit=200",  # `$` matches before a final \n
    f"{B}/historical/markets?event_ticker={LIVE_EVENT}%0A&limit=200",
    f"{B}/markets?event_ticker={LIVE_EVENT}&limit=999999",  # limit is pinned to the page
    f"{B}/markets?event_ticker={LIVE_EVENT}&limit=",
    f"{B}/markets?event_ticker={LIVE_EVENT}",  # limit is required
    f"{B}/historical/markets/{T}/candlesticks?start_ts=%D9%A1&end_ts=2&period_interval=1",
])  # fmt: skip
def test_everything_else_is_refused_before_io(url: str) -> None:
    v = Venue()
    with pytest.raises(cb.ForbiddenRequest):
        client(v).get(url)
    assert v.urls == []


def test_the_client_exposes_get_and_nothing_else() -> None:
    c = client(Venue())
    for verb in ("post", "put", "delete", "patch", "request", "send"):
        assert not hasattr(c, verb), verb
    text = _MODULE.read_text() + _SCRIPT.read_text()
    for call in (".post(", ".put(", ".delete(", ".patch(", ".request(", ".send("):
        assert call not in text, call


def test_no_order_client_is_reachable_and_signing_lives_only_in_the_get_signer() -> None:
    """No trading code is imported or reachable. Since P1 (dro 2026-10-29: "Yes, read-only at
    4 req/s") a key IS read, by GetSigner ONLY: every `.sign(` and every private-key use sits
    inside that class, which signs GET only."""
    for path in (_SCRIPT, _MODULE):
        text = path.read_text()
        for needle in ("sibyl.exchanges", "KALSHI_API_KEY", "Authorization"):
            assert needle not in text, (path.name, needle)
    assert ".sign(" not in _SCRIPT.read_text() and "private_key" not in _SCRIPT.read_text()
    tree = ast.parse(_MODULE.read_text())
    (signer,) = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "GetSigner"]
    inside = {id(n) for n in ast.walk(signer)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in ("sign", "load_pem_private_key"):
                assert id(node) in inside, (node.func.attr, node.lineno)
    headers = next(n for n in signer.body if isinstance(n, ast.FunctionDef) and n.name == "headers")
    assert [a.arg for a in headers.args.args] == ["self", "path", "timestamp_ms"]  # no method


def test_a_fresh_interpreter_loads_no_exchange_module_with_the_script() -> None:
    probe = (
        "import json, sys, importlib.util\n"
        f"spec = importlib.util.spec_from_file_location('s', {str(_SCRIPT)!r})\n"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        "print(json.dumps(sorted(k for k in sys.modules if k.startswith('sibyl.'))))\n"
    )
    out = subprocess.run([sys.executable, "-c", probe], cwd=_REPO, capture_output=True,
                         text=True, check=True)  # fmt: skip
    loaded = json.loads(out.stdout.strip().splitlines()[-1])
    assert "sibyl.research.crypto_backfill" in loaded
    for banned in ("sibyl.exchanges", "sibyl.execution", "sibyl.trading", "sibyl.domains"):
        assert not [m for m in loaded if m == banned or m.startswith(banned + ".")], banned


# ── the throttle and the budget ────────────────────────────────────────────────────────────


def test_requests_are_at_least_the_throttle_apart() -> None:
    clock = Clock()
    v = Venue(live={LIVE_EVENT: live_ladder()})
    times: list[float] = []
    real_get = v.get

    def timed(url: str) -> _Resp:
        times.append(clock.t)
        return real_get(url)

    v.get = timed  # type: ignore[method-assign]
    c = cb.BackfillClient(v, throttle_s=0.2, clock=clock.now, sleep=clock.sleep)
    for _ in range(5):
        c.get(cb.listing_url(cb.LIVE, LIVE_EVENT))
    gaps = [b - a for a, b in zip(times, times[1:], strict=False)]
    assert len(gaps) == 4 and min(gaps) >= 0.2 - 1e-9
    assert min(gaps) >= cb.MIN_THROTTLE_S


@pytest.mark.parametrize("throttle", [0.0, 0.1, 0.149])
def test_a_throttle_below_the_floor_is_refused(throttle: float) -> None:
    with pytest.raises(ValueError):
        cb.BackfillClient(Venue(), throttle_s=throttle)


def test_the_budget_is_a_hard_ceiling() -> None:
    v = Venue(live={LIVE_EVENT: live_ladder()})
    c = client(v, max_requests=2)
    c.get(cb.listing_url(cb.LIVE, LIVE_EVENT))
    c.get(cb.listing_url(cb.LIVE, LIVE_EVENT))
    with pytest.raises(cb.BudgetExhausted):
        c.get(cb.listing_url(cb.LIVE, LIVE_EVENT))
    assert len(v.urls) == 2
    with pytest.raises(ValueError):
        cb.BackfillClient(v, max_requests=cb.MAX_REQUESTS_CEILING + 1)


# ── 429: retry, backoff, the adaptive gap ───────────────────────────────────────────────────

WALL = datetime(2026, 10, 28, 1, 0, 0, tzinfo=UTC)


def _r429(retry_after: str | None = None) -> _Resp:
    return _Resp(429, {"error": {}}, {"Retry-After": retry_after} if retry_after else None)


def pacing_client(v: Venue, clock: Clock, **kw: Any) -> cb.BackfillClient:
    kw.setdefault("throttle_s", 1.0)
    return cb.BackfillClient(v, clock=clock.now, sleep=clock.sleep, wall=lambda: WALL, **kw)


@pytest.mark.parametrize(("header", "want"), [
    ("7", 7.0),
    (" 12 ", 12.0),
    ("Wed, 28 Oct 2026 01:00:45 GMT", 45.0),  # an HTTP-date, from the wall clock
])  # fmt: skip
def test_a_429_with_retry_after_waits_that_long_and_the_event_completes(
    tmp_path: Path, header: str, want: float
) -> None:
    v = Venue(live={LIVE_EVENT: live_ladder()})
    v.script = [None, _r429(header)]  # the listing passes; the first candle GET is a 429
    clock = Clock()
    c = pacing_client(v, clock)
    seed_prior(tmp_path, LIVE_EVENT)
    res = cb.backfill([LIVE_EVENT], client=c, store=cb.BackfillStore(tmp_path),
                      log=cb.EventsLog(tmp_path / "events.jsonl"), band=1)  # fmt: skip
    assert res.completed == 1 and not res.rate_limited
    assert v.urls[1] == v.urls[2]  # the SAME request, asked again
    assert want in clock.slept and cb.BACKOFF_BASE_S not in clock.slept
    assert c.http_429 == 1 and res.candles_pulled == 3
    assert res.requests == len(v.urls) == 1 + 1 + 3  # listing, the 429, three candle GETs


@pytest.mark.parametrize("header", [None, "soon", "", "-5", "Wed, 99 Foo 2026 GMT"])
def test_a_429_without_a_usable_retry_after_backs_off_exponentially(header: str | None) -> None:
    v = Venue(live={LIVE_EVENT: live_ladder()})
    v.script = [_r429(header), _r429(header), _r429(header)]
    clock = Clock()
    c = pacing_client(v, clock, max_429_retries=4)
    status, body = c.get(cb.listing_url(cb.LIVE, LIVE_EVENT))
    assert status == 200 and body["markets"]
    assert [s for s in clock.slept if s >= 30] == [30.0, 60.0, 120.0]
    assert len(v.urls) == 4 and len(set(v.urls)) == 1


def test_backoff_doubles_from_30_and_caps_at_600() -> None:
    assert [cb.backoff_s(n) for n in range(1, 8)] == [30, 60, 120, 240, 480, 600, 600]
    with pytest.raises(ValueError):
        cb.backoff_s(0)


def test_the_gap_rises_after_each_429_and_stays_up() -> None:
    clock = Clock()
    v = Venue(live={LIVE_EVENT: live_ladder()})
    times: list[float] = []
    real_get = v.get

    def timed(url: str) -> _Resp:
        times.append(clock.t)
        return real_get(url)

    v.get = timed  # type: ignore[method-assign]
    c = pacing_client(v, clock, max_429_retries=50)
    url = cb.listing_url(cb.LIVE, LIVE_EVENT)
    c.get(url)
    c.get(url)
    assert c.gap_s == 1.0 and times[1] - times[0] == pytest.approx(1.0)
    v.script = [_r429("0")]  # Retry-After 0: only the raised gap spaces the retry
    c.get(url)
    assert c.gap_s == 2.0 and times[3] - times[2] == pytest.approx(2.0)
    c.get(url)
    c.get(url)
    assert times[4] - times[3] == pytest.approx(2.0) == times[5] - times[4]  # for the run
    for want in (4.0, 8.0, 10.0, 10.0):  # doubles, capped at MAX_GAP_S
        v.script = [_r429("0")]
        c.get(url)
        assert c.gap_s == want
    assert cb.MAX_GAP_S == 10.0
    # a throttle above the cap is never lowered
    slow = pacing_client(Venue(live={LIVE_EVENT: live_ladder()}), Clock(), throttle_s=12.0)
    slow._BackfillClient__inner.script = [_r429("0")]  # type: ignore[attr-defined]
    slow.get(url)
    assert slow.gap_s == 12.0


@pytest.mark.parametrize("n", [1, 2, 4])
def test_n_consecutive_429s_raise_rate_limited(n: int) -> None:
    v = Venue(status={"/markets?": 429})
    clock = Clock()
    c = pacing_client(v, clock, max_429_retries=n)
    with pytest.raises(cb.RateLimited):
        c.get(cb.listing_url(cb.LIVE, LIVE_EVENT))
    # N RETRIES: N+1 requests, N backoff waits, then the (N+1)-th 429 stops
    assert len(v.urls) == n + 1 and c.http_429 == n + 1 and c.requests == n + 1
    assert [s for s in clock.slept if s >= 30] == [cb.backoff_s(k) for k in range(1, n + 1)]


def test_a_success_between_429s_resets_the_count() -> None:
    n = 3
    v = Venue(live={LIVE_EVENT: live_ladder()})
    v.script = [_r429()] * n + [None] + [_r429()] * n + [None]  # N, success, N, success
    c = pacing_client(v, Clock(), max_429_retries=n)
    url = cb.listing_url(cb.LIVE, LIVE_EVENT)
    assert c.get(url)[0] == 200
    assert c.get(url)[0] == 200  # never stopped: the streak was reset by the success
    assert c.http_429 == 2 * n and len(v.urls) == 2 * n + 2
    # a non-429 error answer (a live-candle 404) also ends a streak
    v.script = [_r429()] * n + [_Resp(404, {})] + [_r429()] * n + [None]
    assert c.get(url)[0] == 404 and c.get(url)[0] == 200


def test_a_retry_after_beyond_the_cap_stops_instead_of_waiting() -> None:
    v = Venue(live={LIVE_EVENT: live_ladder()})
    v.script = [_r429(str(int(cb.MAX_BACKOFF_S) + 1))]
    clock = Clock()
    c = pacing_client(v, clock)
    with pytest.raises(cb.RateLimited):
        c.get(cb.listing_url(cb.LIVE, LIVE_EVENT))
    assert len(v.urls) == 1 and not [s for s in clock.slept if s >= 30]


def test_429_retries_count_against_the_budget(tmp_path: Path) -> None:
    v = Venue(live={LIVE_EVENT: live_ladder()})
    v.script = [_r429()]
    clock = Clock()
    c = pacing_client(v, clock, max_requests=1)
    with pytest.raises(cb.BudgetExhausted):
        c.get(cb.listing_url(cb.LIVE, LIVE_EVENT))
    assert len(v.urls) == 1 and c.requests == 1 and clock.slept == []  # no pointless wait
    c2 = pacing_client(Venue(live={LIVE_EVENT: live_ladder()}), Clock(), max_requests=2)
    c2._BackfillClient__inner.script = [_r429()]  # type: ignore[attr-defined]
    assert c2.get(cb.listing_url(cb.LIVE, LIVE_EVENT))[0] == 200 and c2.requests == 2


def test_cli_429_retries_reaching_the_cap_stop_cleanly(tmp_path: Path) -> None:
    v = Venue(live={CLI_EVENT: live_ladder(CLI_EVENT)}, status={"/candlesticks": 429})
    reserve = cb.event_reserve("KXBTC", cb.EventState(None), 0)
    rc = cli(tmp_path, v, "--rungs-band", "0", "--max-requests", str(reserve),
             "--max-429-retries", "50")  # fmt: skip
    assert rc == script.EXIT_CAP and len(v.urls) == reserve
    assert not (tmp_path / "trip").exists() and not (tmp_path / "capture").exists()
    assert not cb.BackfillStore(tmp_path / "root").markets_path(CLI_EVENT).exists()


def test_cli_rejects_max_429_retries_below_one(tmp_path: Path) -> None:
    assert cli(tmp_path, None, "--max-429-retries", "0") == script.EXIT_REFUSED


# ── the calendar ───────────────────────────────────────────────────────────────────────────


def test_events_in_range_are_et_dates_newest_first_and_past_the_margin() -> None:
    now = datetime(2026, 10, 25, 6, 31, tzinfo=UTC)  # 02:31 EDT on Oct 25
    ev = cb.events_in_range(["KXBTC"], start=date(2026, 10, 24), end=date(2026, 10, 25), now=now)
    assert ev[0] == "KXBTC-26OCT2502" and ev[-1] == "KXBTC-26OCT2400"
    assert len(ev) == 24 + 3
    old = cb.events_in_range(["KXBTC", "KXETH"], start=date(2026, 10, 24),
                             end=date(2026, 10, 24), now=now, order="oldest")  # fmt: skip
    assert len(old) == 48 and old[:2] == ["KXBTC-26OCT2400", "KXETH-26OCT2400"]
    assert old[-1] == "KXETH-26OCT2423"  # the end date's last hour, nothing of Oct 25
    with pytest.raises(ValueError):
        cb.events_in_range(["KXSOL"], start=date(2026, 10, 24), end=date(2026, 10, 24), now=now)


# ── the live path ──────────────────────────────────────────────────────────────────────────


def test_live_path_stores_the_full_ladder_and_candles_for_the_near_rungs(tmp_path: Path) -> None:
    v = Venue(live={LIVE_EVENT: live_ladder()})
    res = run(v, tmp_path, [LIVE_EVENT], band=1)
    assert v.kinds() == ["live-listing"] + ["live-candles"] * 3  # the prior is stored: 0 GETs
    assert res.completed == 1 and res.candles_pulled == 3 and res.rungs_skipped == 6
    rows = {r["ticker"]: r for r in _markets_file(tmp_path, LIVE_EVENT)}
    assert len(rows) == 9  # the WHOLE ladder, every rung
    pulled = {t for t, r in rows.items() if r["candles_pulled"]}
    assert pulled == {f"{LIVE_EVENT}-B80375", f"{LIVE_EVENT}-B80625", f"{LIVE_EVENT}-B80125"}
    yes = rows[f"{LIVE_EVENT}-B80375"]
    assert yes["result"] == "yes" and yes["distance_to_settlement"] == "0"
    assert yes["floor_strike"] == "80250" and yes["cap_strike"] == "80499.99"
    assert yes["expiration_value"] == "80404.83" and yes["source"] == "live"
    assert yes["candle_source"] == "live" and yes["candle_period"] == 1
    skipped = rows[f"{LIVE_EVENT}-T71750"]
    assert not skipped["candles_pulled"] and skipped["candle_skip_reason"] == cb.SKIP_OUTSIDE_BAND
    assert skipped["strike_type"] == "less" and skipped["floor_strike"] is None
    assert json.loads(yes["raw_json"])["ticker"] == yes["ticker"]
    # the selection metadata, one value per event, on every row
    meta = {(r["selection_rule"], r["selection_version"], r["rungs_band"], r["anchor_event"],
             r["anchor_value"], r["anchor_source"], r["anchor_public_ts"]) for r in rows.values()}  # fmt: skip
    assert meta == {(cb.RULE_PRIOR_BAND, 2, 1, "KXBTC-26OCT2316", "80404.83",
                     cb.ANCHOR_PRIOR_VALUE, "2026-10-24T21:02:52.449073Z")}  # fmt: skip
    candles = _candles_file(tmp_path, LIVE_EVENT)
    assert len(candles) == 3 * len(_FIX["live_candles"]["candlesticks"])
    assert {c["ticker"] for c in candles} == pulled
    # the candle window is the event's min open_time .. max close_time
    q = dict(parse_qsl(urlsplit(v.urls[1]).query))
    assert int(q["start_ts"]) == int(datetime(2026, 10, 23, 20, tzinfo=UTC).timestamp())
    assert int(q["end_ts"]) == int(datetime(2026, 10, 24, 21, tzinfo=UTC).timestamp())


def test_the_yes_rung_is_not_force_included() -> None:
    rows = live_ladder()
    for m in rows:
        m["result"] = "yes" if m["ticker"].endswith("T91249.99") else "no"
    got = cb.select_band(rows, Decimal("80404.83"), 1)
    assert got == {f"{LIVE_EVENT}-{s}" for s in ("B80125", "B80375", "B80625")}
    assert f"{LIVE_EVENT}-T91249.99" not in got


@pytest.mark.parametrize(("st", "floor", "cap", "value", "want"), [
    ("between", 80250, 80499.99, "80404.83", "0"),
    ("between", 80500, 80749.99, "80404.83", "95.17"),
    ("between", 80000, 80249.99, "80404.83", "154.84"),
    ("less", None, 71750, "80404.83", "8654.83"),
    ("less", None, 81000, "80404.83", "0"),
    ("greater", 91249.99, None, "80404.83", "10845.16"),
    ("greater", 80000, None, "80404.83", "0"),
])  # fmt: skip
def test_rung_distance_is_decimal_to_the_strike_interval(st, floor, cap, value, want) -> None:
    m = {"strike_type": st, "floor_strike": floor, "cap_strike": cap}
    assert cb.rung_distance(m, Decimal(value)) == Decimal(want)


# ── the archived path ──────────────────────────────────────────────────────────────────────


def test_an_archived_event_is_read_from_historical(tmp_path: Path) -> None:
    v = Venue(hist={HIST_EVENT: hist_ladder()})
    res = run(v, tmp_path, [HIST_EVENT], band=1)
    assert v.kinds() == ["live-listing", "hist-listing"] + ["hist-candles"] * 3
    assert res.completed == 1
    rows = _markets_file(tmp_path, HIST_EVENT)
    assert {r["source"] for r in rows} == {"historical"}
    assert {r["ticker"] for r in rows if r["candles_pulled"]} == {
        f"{HIST_EVENT}-B64625", f"{HIST_EVENT}-B64875", f"{HIST_EVENT}-B65125"}  # fmt: skip
    assert {c["source"] for c in _candles_file(tmp_path, HIST_EVENT)} == {"historical"}


def test_a_live_candle_404_falls_back_to_historical(tmp_path: Path) -> None:
    v = Venue(live={LIVE_EVENT: live_ladder()})
    v.live_404 = {f"{LIVE_EVENT}-B80375"}
    run(v, tmp_path, [LIVE_EVENT], band=0)
    assert v.kinds() == ["live-listing", "live-candles", "hist-candles"]
    row = next(r for r in _markets_file(tmp_path, LIVE_EVENT) if r["candles_pulled"])
    assert row["source"] == "live" and row["candle_source"] == "historical"


def test_pagination_follows_the_cursor(tmp_path: Path) -> None:
    v = Venue(live={LIVE_EVENT: live_ladder()}, page=4)
    run(v, tmp_path, [LIVE_EVENT], band=0)
    assert v.kinds()[:3] == ["live-listing"] * 3
    cursors = [dict(parse_qsl(urlsplit(u).query)).get("cursor") for u in v.urls[:3]]
    assert cursors == [None, "4", "8"]
    assert len(_markets_file(tmp_path, LIVE_EVENT)) == 9


def test_a_truncated_listing_is_an_error_and_writes_nothing(tmp_path: Path) -> None:
    v = Venue(live={LIVE_EVENT: live_ladder()}, page=2)  # 9 markets need 5 pages > MAX_PAGES
    res = run(v, tmp_path, [LIVE_EVENT], band=0)
    assert [o.outcome for o in res.outcomes] == [cb.OUT_ERROR]
    assert "truncated" in res.outcomes[0].reason
    assert len(v.urls) == cb.MAX_PAGES
    assert not cb.BackfillStore(tmp_path).markets_path(LIVE_EVENT).exists()


# ── the two candle schemas ─────────────────────────────────────────────────────────────────


def _as_archive(live_body: dict) -> dict:
    out = {"ticker": live_body["ticker"], "candlesticks": []}
    for c in live_body["candlesticks"]:
        out["candlesticks"].append({
            "end_period_ts": c["end_period_ts"], "open_interest": c["open_interest_fp"],
            "volume": c["volume_fp"],
            "price": {k: c["price"].get(f"{k}_dollars") for k in cb._PRICE},
            "yes_ask": {k.removesuffix("_dollars"): v for k, v in c["yes_ask"].items()},
            "yes_bid": {k.removesuffix("_dollars"): v for k, v in c["yes_bid"].items()},
        })  # fmt: skip
    return out


def test_both_candle_schemas_normalize_identically() -> None:
    live = copy.deepcopy(_FIX["live_candles"])
    full = copy.deepcopy(live["candlesticks"][0])
    full["end_period_ts"] += 7
    full["price"] = {f"{k}_dollars": f"0.{i}100" for i, k in enumerate(cb._PRICE)}
    live["candlesticks"].append(full)
    kw = {"ticker": live["ticker"], "period": 1, "event": "E"}
    a = cb.normalize_candles(live, source=cb.LIVE, **kw)
    b = cb.normalize_candles(_as_archive(live), source=cb.HISTORICAL, **kw)
    strip = [{k: v for k, v in r.items() if k != "source"} for r in a]
    assert strip == [{k: v for k, v in r.items() if k != "source"} for r in b]
    assert a[-1]["price_mean_dollars"] == "0.4100" and a[0]["price_open_dollars"] is None
    # verbatim strings, never float
    assert all(isinstance(r["yes_bid_close_dollars"], str) for r in a)
    # and the probe's own archive bytes decode
    arch = cb.normalize_candles(_FIX["archive_candles"], source=cb.HISTORICAL,
                                ticker=_FIX["archive_candles"]["ticker"], period=1, event="E")  # fmt: skip
    assert arch[-1]["price_previous_dollars"] == "0.1000" and arch[-1]["open_interest"] == "94.07"


CANDLE_COLUMNS = [
    "event_ticker", "ticker", "end_period_ts", "period_interval", "source",
    "yes_bid_open_dollars", "yes_bid_high_dollars", "yes_bid_low_dollars",
    "yes_bid_close_dollars",
    "yes_ask_open_dollars", "yes_ask_high_dollars", "yes_ask_low_dollars",
    "yes_ask_close_dollars",
    "price_open_dollars", "price_high_dollars", "price_low_dollars", "price_close_dollars",
    "price_mean_dollars", "price_previous_dollars",
    "volume", "open_interest", "has_bid", "has_ask",
]  # fmt: skip


@pytest.mark.parametrize("source", [cb.LIVE, cb.HISTORICAL])
def test_the_candle_columns_are_pinned_and_name_their_units(source: str) -> None:
    assert cb.CANDLE_SCHEMA.names == CANDLE_COLUMNS
    body = _FIX["live_candles"] if source == cb.LIVE else _FIX["archive_candles"]
    rows = cb.normalize_candles(body, ticker=body["ticker"], source=source, period=1, event="E")
    assert rows and all(sorted(r) == sorted(CANDLE_COLUMNS) for r in rows)
    # every price column is a dollar column; the counts are not
    prices = [c for c in CANDLE_COLUMNS if c.startswith(("yes_bid_", "yes_ask_", "price_"))]
    assert prices and all(c.endswith("_dollars") for c in prices)
    assert not any(c.startswith(("volume", "open_interest")) and "dollars" in c
                   for c in CANDLE_COLUMNS)  # fmt: skip


@pytest.mark.parametrize(("s", "cents"), [
    ("0.4500", 45), ("0.45", 45), ("1.0000", 100), ("0", 0), ("0.0000", 0), ("0.01", 1),
    ("12.34", 1234), ("0.990000", 99),
])  # fmt: skip
def test_dollars_to_cents_is_exact(s: str, cents: int) -> None:
    got = cb.dollars_to_cents_exact(s)
    assert got == cents and type(got) is int


@pytest.mark.parametrize("bad", [
    "0.4550", "0.001", "0.9999",  # sub-cent: never rounded
    "-0.45", "+0.45", "NaN", "Infinity", "inf", "1e-2", "", " 0.45", "0.45 ", "0.", ".45",
    "abc", "0,45", None, 0.45, 45, Decimal("0.45"),
])  # fmt: skip
def test_dollars_to_cents_refuses_sub_cent_and_garbage(bad: Any) -> None:
    with pytest.raises(ValueError):
        cb.dollars_to_cents_exact(bad)


def _set_close(body: dict, i: int, *, bid: str | None = None, ask: str | None = None) -> None:
    c = body["candlesticks"][i]
    suffix = "_dollars" if "volume_fp" in c else ""
    if bid is not None:
        c["yes_bid"][f"close{suffix}"] = bid
    if ask is not None:
        c["yes_ask"][f"close{suffix}"] = ask


@pytest.mark.parametrize("source", [cb.LIVE, cb.HISTORICAL])
def test_has_bid_and_has_ask_flag_the_venue_placeholders_on_the_close(source: str) -> None:
    body = copy.deepcopy(_FIX["live_candles"] if source == cb.LIVE else _FIX["archive_candles"])
    # the probe's own rows all close on real quotes (some OPEN at a 0 bid: not a placeholder close)
    real = cb.normalize_candles(body, ticker=body["ticker"], source=source, period=1, event="E")
    assert all(r["has_bid"] is True and r["has_ask"] is True for r in real)
    assert any(r["yes_bid_open_dollars"] == "0.0000" for r in real)  # the close decides
    _set_close(body, 0, bid="0.0000")  # no bid at the close
    _set_close(body, 1, ask="1.0000")  # no ask at the close
    _set_close(body, 2, bid="0", ask="1")  # neither, unpadded: a Decimal comparison
    rows = cb.normalize_candles(body, ticker=body["ticker"], source=source, period=1, event="E")
    want = [(False, True), (True, False), (False, False), (True, True)]
    assert [(r["has_bid"], r["has_ask"]) for r in rows] == want
    # the verbatim placeholder values are kept
    assert rows[0]["yes_bid_close_dollars"] == "0.0000"
    assert rows[1]["yes_ask_close_dollars"] == "1.0000"
    assert rows[2]["yes_bid_close_dollars"] == "0" and rows[2]["yes_ask_close_dollars"] == "1"


@pytest.mark.parametrize("side", ["yes_bid", "yes_ask"])
@pytest.mark.parametrize("source", [cb.LIVE, cb.HISTORICAL])
def test_a_missing_bid_or_ask_is_drift_never_no_quote(source: str, side: str) -> None:
    for mutate in (lambda c: c.update({side: None}), lambda c: c.pop(side),
                   lambda c: c[side].update({k: None for k in c[side]})):  # fmt: skip
        body = copy.deepcopy(_FIX["live_candles"] if source == cb.LIVE
                             else _FIX["archive_candles"])  # fmt: skip
        mutate(body["candlesticks"][0])
        with pytest.raises(cb.SchemaDrift):
            cb.normalize_candles(body, ticker=body["ticker"], source=source, period=1, event="E")


@pytest.mark.parametrize("mutate", [
    lambda c: c.update(new_field="1"),  # an unknown key
    lambda c: c.pop("volume_fp"),  # a missing key
    lambda c: c["yes_bid"].pop("open_dollars"),
    lambda c: c["yes_bid"].update(open="0.1"),  # the OTHER path's key
    lambda c: c["price"].update(weird_dollars="0.1"),
    lambda c: c.update(volume_fp=3.0),  # a float, not the venue's string
    lambda c: c.update(end_period_ts="1792785660"),
    lambda c: c["yes_ask"].update(close_dollars="NaN"),
])  # fmt: skip
def test_schema_drift_fails_the_event_loudly(mutate: Any) -> None:
    body = copy.deepcopy(_FIX["live_candles"])
    mutate(body["candlesticks"][0])
    with pytest.raises(cb.SchemaDrift):
        cb.normalize_candles(body, ticker=body["ticker"], source=cb.LIVE, period=1, event="E")


def test_drift_in_a_candle_response_writes_nothing_and_is_logged(tmp_path: Path) -> None:
    bad = copy.deepcopy(_FIX["live_candles"])
    bad["candlesticks"][0]["surprise"] = 1
    v = Venue(live={LIVE_EVENT: live_ladder()}, live_candles=bad)
    res = run(v, tmp_path, [LIVE_EVENT], band=1)
    assert [o.outcome for o in res.failures] == [cb.OUT_DRIFT]
    assert not cb.BackfillStore(tmp_path).markets_path(LIVE_EVENT).exists()
    assert cb.EventsLog(tmp_path / "events.jsonl").read()[-1]["outcome"] == cb.OUT_DRIFT


def test_a_market_missing_its_strike_is_drift(tmp_path: Path) -> None:
    ladder = live_ladder()
    del ladder[3]["floor_strike"]
    res = run(Venue(live={LIVE_EVENT: ladder}), tmp_path, [LIVE_EVENT], band=1)
    assert [o.outcome for o in res.failures] == [cb.OUT_DRIFT]


# ── outcomes ───────────────────────────────────────────────────────────────────────────────


def test_a_pending_event_writes_nothing_and_is_asked_again(tmp_path: Path) -> None:
    ladder = live_ladder()
    ladder[0]["status"] = "closed"
    v = Venue(live={LIVE_EVENT: ladder})
    res = run(v, tmp_path, [LIVE_EVENT], band=1)
    assert [o.outcome for o in res.outcomes] == [cb.OUT_PENDING] and v.kinds() == ["live-listing"]
    assert not cb.BackfillStore(tmp_path).markets_path(LIVE_EVENT).exists()
    v.live[LIVE_EVENT] = live_ladder()
    assert run(v, tmp_path, [LIVE_EVENT], band=1).completed == 1


def test_an_unlisted_event_is_terminal_unless_retried(tmp_path: Path) -> None:
    v = Venue()
    res = run(v, tmp_path, [LIVE_EVENT], band=1)
    assert [o.outcome for o in res.outcomes] == [cb.OUT_UNLISTED]
    assert v.kinds() == ["live-listing", "hist-listing"]
    again = run(v, tmp_path, [LIVE_EVENT], band=1)
    assert again.skipped_terminal == 1 and len(v.urls) == 2
    run(v, tmp_path, [LIVE_EVENT], band=1, retry_unlisted=True)
    assert len(v.urls) == 4


def test_an_anomalous_partition_is_stored_once_and_logged(tmp_path: Path) -> None:
    ladder = live_ladder()
    ladder[0]["result"] = "yes"  # two YES
    v = Venue(live={LIVE_EVENT: ladder})
    res = run(v, tmp_path, [LIVE_EVENT], band=1)
    assert res.completed == 1 and [a.outcome for a in res.anomalies] == [cb.OUT_ANOMALOUS]
    rows = _markets_file(tmp_path, LIVE_EVENT)
    assert {r["partition_verdict"] for r in rows} == {"anomalous"}
    assert cb.EventsLog(tmp_path / "events.jsonl").read()[-1]["outcome"] == cb.OUT_ANOMALOUS
    n = len(v.urls)
    again = run(v, tmp_path, [LIVE_EVENT], band=1)
    assert again.skipped_complete == 1 and not again.anomalies and len(v.urls) == n


@pytest.mark.parametrize(("status", "trips"), [(500, True), (503, True), (499, False),
                                               (404, False)])  # fmt: skip
def test_a_5xx_streak_trips_the_breaker(tmp_path: Path, status: int, trips: bool) -> None:
    v = Venue(status={"/markets?": status})
    events = [f"KXBTC-26OCT24{h:02d}" for h in range(10)]
    res = run(v, tmp_path, events, band=1, max_consecutive_failures=3)
    assert res.breaker_tripped is trips
    assert len(v.urls) == (3 if trips else 10)


# ── resume, idempotency, widening ──────────────────────────────────────────────────────────


def test_a_second_run_makes_zero_requests_for_complete_events(tmp_path: Path) -> None:
    v = Venue(live={LIVE_EVENT: live_ladder()}, hist={HIST_EVENT: hist_ladder()})
    run(v, tmp_path, [LIVE_EVENT, HIST_EVENT], band=1)
    n = len(v.urls)
    res = run(v, tmp_path, [LIVE_EVENT, HIST_EVENT], band=1)
    assert len(v.urls) == n and res.requests == 0 and res.skipped_complete == 2
    # a NARROWER filter is already covered
    assert run(v, tmp_path, [LIVE_EVENT], band=0).skipped_complete == 1 and len(v.urls) == n


def test_an_interrupted_event_is_redone_whole_and_identically(tmp_path: Path) -> None:
    v = Venue(live={LIVE_EVENT: live_ladder()})
    run(v, tmp_path, [LIVE_EVENT], band=1)
    store = cb.BackfillStore(tmp_path)
    first_m, first_c = _markets_file(tmp_path, LIVE_EVENT), _candles_file(tmp_path, LIVE_EVENT)
    store.markets_path(LIVE_EVENT).unlink()  # the candles were written, the record was not
    n = len(v.urls)
    run(v, tmp_path, [LIVE_EVENT], band=1)
    assert v.kinds()[n:] == ["live-listing"] + ["live-candles"] * 3
    drop = lambda rows: [{k: x for k, x in r.items() if k != "fetched_at"} for r in rows]  # noqa: E731
    assert drop(_markets_file(tmp_path, LIVE_EVENT)) == drop(first_m)
    assert _candles_file(tmp_path, LIVE_EVENT) == first_c
    assert not [p for p in store.markets_path(LIVE_EVENT).parent.iterdir() if p.suffix == ".tmp"]


def test_a_wider_filter_pulls_only_the_newly_included_rungs(tmp_path: Path) -> None:
    v = Venue(live={LIVE_EVENT: live_ladder()})
    run(v, tmp_path, [LIVE_EVENT], band=1)
    before = _candles_file(tmp_path, LIVE_EVENT)
    n = len(v.urls)
    res = run(v, tmp_path, [LIVE_EVENT], band=2)
    assert v.kinds()[n:] == ["live-candles"] * 2  # no listing, no prior, two new rungs
    assert res.completed == 1 and res.candles_pulled == 2
    rows = _markets_file(tmp_path, LIVE_EVENT)
    assert sum(r["candles_pulled"] for r in rows) == 5
    assert {r["rungs_band"] for r in rows} == {2}
    after = _candles_file(tmp_path, LIVE_EVENT)
    assert 3 * len(after) == 5 * len(before) and all(c in after for c in before)
    assert run(v, tmp_path, [LIVE_EVENT], band=2).skipped_complete == 1


def test_another_period_is_refused_and_keeps_the_stored_candles(tmp_path: Path) -> None:
    v = Venue(live={LIVE_EVENT: live_ladder()})
    run(v, tmp_path, [LIVE_EVENT], band=0, period=1)
    before_c, before_m = _candles_file(tmp_path, LIVE_EVENT), _markets_file(tmp_path, LIVE_EVENT)
    n = len(v.urls)
    res = run(v, tmp_path, [LIVE_EVENT], band=0, period=60)
    assert len(v.urls) == n and res.requests == 0 and res.completed == 0
    assert [o.outcome for o in res.outcomes] == [cb.OUT_PERIOD_MISMATCH]
    assert res.failures and res.failures[0].outcome == cb.OUT_PERIOD_MISMATCH
    assert _candles_file(tmp_path, LIVE_EVENT) == before_c
    assert _markets_file(tmp_path, LIVE_EVENT) == before_m
    # a refused event spends nothing, so it never trips the cap, however small the budget
    res = run(v, tmp_path, [LIVE_EVENT], band=0, period=60, max_requests=1)
    assert not res.cap_reached and [o.outcome for o in res.outcomes] == [cb.OUT_PERIOD_MISMATCH]
    p = cb.plan([LIVE_EVENT], store=cb.BackfillStore(tmp_path),
                log=cb.EventsLog(tmp_path / "events.jsonl"), band=0, period=60)  # fmt: skip
    assert p.period_mismatch == 1 and p.candles_exact == 0 and p.stored_partial == 0


def test_replace_period_swaps_every_stored_rung_to_the_new_period(tmp_path: Path) -> None:
    v = Venue(live={LIVE_EVENT: live_ladder()})
    run(v, tmp_path, [LIVE_EVENT], band=1, period=1)
    n = len(v.urls)
    res = run(v, tmp_path, [LIVE_EVENT], band=0, period=60, replace_period=True)
    assert res.completed == 1 and v.kinds()[n:] == ["live-candles"]
    assert dict(parse_qsl(urlsplit(v.urls[-1]).query))["period_interval"] == "60"
    candles = _candles_file(tmp_path, LIVE_EVENT)
    assert {c["period_interval"] for c in candles} == {60}  # never a mixed file
    rows = _markets_file(tmp_path, LIVE_EVENT)
    pulled = [r for r in rows if r["candles_pulled"]]
    assert len(pulled) == 1 and pulled[0]["candle_period"] == 60
    assert {c["ticker"] for c in candles} == {pulled[0]["ticker"]}
    replaced = [r for r in rows if r["candle_skip_reason"] == cb.SKIP_PERIOD_REPLACED]
    assert len(replaced) == 2 and all(r["candle_period"] is None for r in replaced)
    assert run(v, tmp_path, [LIVE_EVENT], band=0, period=60).skipped_complete == 1


@pytest.mark.parametrize("crash", ["write_candles", "write_markets"])
def test_a_crash_between_the_two_writes_of_a_widen_is_repaired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, crash: str
) -> None:
    v = Venue(live={LIVE_EVENT: live_ladder()})
    run(v, tmp_path, [LIVE_EVENT], band=1)
    real = getattr(cb.BackfillStore, crash)

    def boom(self: cb.BackfillStore, event: str, rows: list) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(cb.BackfillStore, crash, boom)
    with pytest.raises(OSError):
        run(v, tmp_path, [LIVE_EVENT], band=2)
    monkeypatch.setattr(cb.BackfillStore, crash, real)
    # whichever write died, the markets file claims nothing the candles file lacks
    assert not cb.BackfillStore(tmp_path).state(LIVE_EVENT, band=1, period=1).unverified
    n = len(v.urls)
    res = run(v, tmp_path, [LIVE_EVENT], band=2)
    assert res.completed == 1 and v.kinds()[n:] == ["live-candles"] * 2
    rows = _markets_file(tmp_path, LIVE_EVENT)
    want = {r["ticker"] for r in rows if r["candles_pulled"]}
    candles = _candles_file(tmp_path, LIVE_EVENT)
    assert len(want) == 5 and {c["ticker"] for c in candles} == want
    keys = [(c["ticker"], c["end_period_ts"]) for c in candles]
    assert len(keys) == len(set(keys))  # no duplicated rows from the half-written widen


def test_a_crash_inside_replace_period_never_leaves_a_lying_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tau's #2724 repro: --replace-period dropped the period-60 rows and wrote the candles
    file, then died before the markets write; the old markets file still claimed period 60
    and the rerun at 60 skipped as complete with ZERO rows at 60."""
    v = Venue(hist={HIST_EVENT: hist_ladder()})
    run(v, tmp_path, [HIST_EVENT], band=1, period=60)
    store = cb.BackfillStore(tmp_path)
    claimed = {r["ticker"] for r in _markets_file(tmp_path, HIST_EVENT) if r["candles_pulled"]}
    assert claimed and {c["period_interval"] for c in _candles_file(tmp_path, HIST_EVENT)} == {60}
    real_c, real_m = cb.BackfillStore.write_candles, cb.BackfillStore.write_markets
    calls: list[str] = []

    def candles(self: cb.BackfillStore, event: str, rows: list) -> None:
        calls.append("candles")
        real_c(self, event, rows)

    def markets(self: cb.BackfillStore, event: str, rows: list) -> None:
        if "candles" in calls:  # the crash point: after the candles write
            raise OSError("killed")
        calls.append("markets")
        real_m(self, event, rows)

    monkeypatch.setattr(cb.BackfillStore, "write_candles", candles)
    monkeypatch.setattr(cb.BackfillStore, "write_markets", markets)
    with pytest.raises(OSError):
        run(v, tmp_path, [HIST_EVENT], band=1, period=1, replace_period=True)
    monkeypatch.setattr(cb.BackfillStore, "write_candles", real_c)
    monkeypatch.setattr(cb.BackfillStore, "write_markets", real_m)
    assert calls == ["markets", "candles"]  # the claims were withdrawn BEFORE the candles write
    assert {c["period_interval"] for c in _candles_file(tmp_path, HIST_EVENT)} == {1}
    # the markets file on disk claims nothing at 60 any more
    assert not [r for r in _markets_file(tmp_path, HIST_EVENT)
                if r["candles_pulled"] and r["candle_period"] == 60]  # fmt: skip
    st = store.state(HIST_EVENT, band=1, period=60)
    assert not st.complete and st.missing == claimed
    n = len(v.urls)
    res = run(v, tmp_path, [HIST_EVENT], band=1, period=60)
    assert res.skipped_complete == 0 and res.completed == 1
    assert v.kinds()[n:] == ["hist-candles"] * len(claimed)  # the rungs, no listing
    candles = _candles_file(tmp_path, HIST_EVENT)
    assert {c["period_interval"] for c in candles} == {60}
    per = {t: sum(c["ticker"] == t for c in candles) for t in claimed}
    rows = {r["ticker"]: r for r in _markets_file(tmp_path, HIST_EVENT)}
    assert all(rows[t]["candles_pulled"] and rows[t]["candle_period"] == 60
               and rows[t]["candle_count"] == per[t] > 0 for t in claimed)  # fmt: skip
    again = run(v, tmp_path, [HIST_EVENT], band=1, period=60)
    assert again.skipped_complete == 1 and again.requests == 0


def test_a_claim_the_candles_file_does_not_back_is_redone_not_trusted(tmp_path: Path) -> None:
    """THE INVARIANT, checked on a store no run of this code leaves behind (a crash under the
    pre-fix ordering, or a hand-damaged file): ``candles_pulled`` with ``candle_count`` rows at
    ``candle_period`` must be backed by exactly that many rows in the candles file."""
    v = Venue(live={LIVE_EVENT: live_ladder()})
    run(v, tmp_path, [LIVE_EVENT], band=1)
    store = cb.BackfillStore(tmp_path)
    rows = _markets_file(tmp_path, LIVE_EVENT)
    near = sorted(cb.select_band(rows, Decimal(rows[0]["anchor_value"]), 0))
    far = sorted(r["ticker"] for r in rows if r["candles_pulled"] and r["ticker"] not in near)
    assert len(far) == 2
    full = _candles_file(tmp_path, LIVE_EVENT)
    # 1. a selected rung's rows vanish: redone alone, no listing
    store.write_candles(LIVE_EVENT, [c for c in full if c["ticker"] != near[0]])
    st = store.state(LIVE_EVENT, band=1, period=1)
    assert not st.complete and st.unverified == {near[0]} and st.missing == {near[0]}
    n = len(v.urls)
    res = run(v, tmp_path, [LIVE_EVENT], band=1)
    assert res.completed == 1 and v.kinds()[n:] == ["live-candles"]
    assert _candles_file(tmp_path, LIVE_EVENT) == full
    # 2. a claimed rung holds one row too few: a count, not a presence, check
    store.write_candles(LIVE_EVENT, [c for c in full if c != next(
        c for c in full if c["ticker"] == far[0])])  # fmt: skip
    assert store.state(LIVE_EVENT, band=1, period=1).unverified == {far[0]}
    # 3. ... a narrower filter still REPAIRS it: the held set (band 1 less that rung) is a
    # hole inside band 1, so band 1 is the target and the rung is pulled again (THE STAMP)
    n = len(v.urls)
    res = run(v, tmp_path, [LIVE_EVENT], band=0)
    assert res.completed == 1 and v.kinds()[n:] == ["live-candles"]
    assert _candles_file(tmp_path, LIVE_EVENT) == full
    assert {r["rungs_band"] for r in _markets_file(tmp_path, LIVE_EVENT)} == {1}
    # 3b. both outer rungs unverified: the held set is band 0 exactly; a band-0 run withdraws
    # both claims (zero GETs) and the stamp follows the candles held (band 0, never 1)
    store.write_candles(LIVE_EVENT, [c for c in full if c["ticker"] in near]
                        + [c for c in full if c["ticker"] in far][1:-1])  # fmt: skip
    assert store.state(LIVE_EVENT, band=1, period=1).unverified == set(far)
    n = len(v.urls)
    res = run(v, tmp_path, [LIVE_EVENT], band=0)
    assert res.completed == 1 and len(v.urls) == n
    after = {r["ticker"]: r for r in _markets_file(tmp_path, LIVE_EVENT)}
    for t in far:
        assert after[t]["candles_pulled"] is False
        assert after[t]["candle_skip_reason"] == cb.SKIP_UNVERIFIED
    assert {c["ticker"] for c in _candles_file(tmp_path, LIVE_EVENT)} == set(near)
    assert {(r["selection_rule"], r["rungs_band"]) for r in after.values()} == {
        (cb.RULE_PRIOR_BAND, 0)}  # fmt: skip
    st = store.state(LIVE_EVENT, band=0, period=1)
    assert st.complete and not st.unverified
    # 4. rows at another period than the claim do not back it
    store.write_candles(LIVE_EVENT, [dict(c, period_interval=60)
                                     for c in _candles_file(tmp_path, LIVE_EVENT)])  # fmt: skip
    st = store.state(LIVE_EVENT, band=0, period=1)
    assert not st.complete and not st.other_period and st.unverified


def test_an_archived_rung_with_zero_candles_is_a_verified_claim(tmp_path: Path) -> None:
    empty = {"ticker": "x", "candlesticks": []}
    v = Venue(hist={HIST_EVENT: hist_ladder()}, hist_candles=empty)
    run(v, tmp_path, [HIST_EVENT], band=1)
    rows = [r for r in _markets_file(tmp_path, HIST_EVENT) if r["candles_pulled"]]
    assert rows and all(r["candle_count"] == 0 for r in rows)
    assert _candles_file(tmp_path, HIST_EVENT) == []
    assert cb.BackfillStore(tmp_path).state(HIST_EVENT, band=1, period=1).complete
    n = len(v.urls)
    assert run(v, tmp_path, [HIST_EVENT], band=1).skipped_complete == 1 and len(v.urls) == n


def test_a_markets_file_without_a_candles_file_is_not_complete(tmp_path: Path) -> None:
    v = Venue(live={LIVE_EVENT: live_ladder()})
    run(v, tmp_path, [LIVE_EVENT], band=1)
    store = cb.BackfillStore(tmp_path)
    store.candles_path(LIVE_EVENT).unlink()
    assert not store.state(LIVE_EVENT, band=1, period=1).complete
    n = len(v.urls)
    res = run(v, tmp_path, [LIVE_EVENT], band=1)
    assert res.completed == 1 and v.kinds()[n:] == ["live-listing"] + ["live-candles"] * 3
    assert store.candles_path(LIVE_EVENT).exists()


# ── the cap ────────────────────────────────────────────────────────────────────────────────


def test_never_starts_an_event_it_cannot_finish(tmp_path: Path) -> None:
    v = Venue(live={LIVE_EVENT: live_ladder()})
    # band=1 -> 3 rungs, each up to 2 GETs (live, then the archive on a 404); the prior is
    # stored, so its anchor costs nothing
    reserve = cb.LISTING_RESERVE + 2 * 3
    assert cb.event_reserve("KXBTC", cb.EventState(None), 1) == reserve
    res = run(v, tmp_path, [LIVE_EVENT], band=1, max_requests=reserve - 1)
    assert res.cap_reached and v.urls == [] and res.requests == 0
    res = run(v, tmp_path, [LIVE_EVENT], band=1, max_requests=reserve)
    assert res.completed == 1 and not res.cap_reached


def test_a_live_listed_event_whose_candles_404_fits_its_reserve(tmp_path: Path) -> None:
    ladder = live_ladder()
    reserve = cb.event_reserve("KXBTC", cb.EventState(None), 4)
    v = Venue(live={LIVE_EVENT: ladder})
    v.live_404 = {m["ticker"] for m in ladder}  # every candle: live 404, then the archive
    res = run(v, tmp_path / "a", [LIVE_EVENT], band=4, max_requests=reserve)
    assert res.completed == 1 and not res.cap_reached
    pulled = sum(r["candles_pulled"] for r in _markets_file(tmp_path / "a", LIVE_EVENT))
    assert v.kinds().count("live-candles") == v.kinds().count("hist-candles") == pulled
    v2 = Venue(live={LIVE_EVENT: ladder})
    v2.live_404 = set(v.live_404)
    res = run(v2, tmp_path / "b", [LIVE_EVENT], band=4, max_requests=reserve - 1)
    assert res.cap_reached and v2.urls == []  # refused before the first GET, nothing wasted


def test_a_widen_reserves_two_gets_per_live_listed_market(tmp_path: Path) -> None:
    ladder = live_ladder()
    v = Venue(live={LIVE_EVENT: ladder})
    run(v, tmp_path, [LIVE_EVENT], band=1)
    v.live_404 = {m["ticker"] for m in ladder}
    state = cb.BackfillStore(tmp_path).state(LIVE_EVENT, band=2, period=1)
    assert len(state.missing) == 2 and cb.event_reserve("KXBTC", state, 4) == 4
    n = len(v.urls)
    res = run(v, tmp_path, [LIVE_EVENT], band=2, max_requests=3)
    assert res.cap_reached and len(v.urls) == n
    res = run(v, tmp_path, [LIVE_EVENT], band=2, max_requests=4)
    assert res.completed == 1 and v.kinds()[n:] == ["live-candles", "hist-candles"] * 2


def test_the_cap_stops_between_events_newest_kept(tmp_path: Path) -> None:
    e2 = "KXBTC-26OCT2420"  # not LIVE_EVENT's neighbour: each has its own stored prior
    v = Venue(live={LIVE_EVENT: live_ladder(), e2: live_ladder(e2)})
    # e2 spends 4 (a listing, three candle rungs); less than LIVE_EVENT's reserve remains
    budget = cb.event_reserve("KXBTC", cb.EventState(None), 1) + 2
    res = run(v, tmp_path, [e2, LIVE_EVENT], band=1, max_requests=budget)
    assert res.cap_reached and res.completed == 1 and res.requests == 4
    assert cb.BackfillStore(tmp_path).markets_path(e2).exists()
    assert not cb.BackfillStore(tmp_path).markets_path(LIVE_EVENT).exists()


def test_a_full_ladder_over_the_budget_asks_no_candles(tmp_path: Path) -> None:
    v = Venue(live={LIVE_EVENT: live_ladder()})
    store = cb.BackfillStore(tmp_path)
    c = client(v, max_requests=5)
    res = cb.process_event(c, store, LIVE_EVENT, cb.EventState(None), band=None, period=1)
    assert res.outcome == cb.OUT_OVER_BUDGET and v.kinds() == ["live-listing"]
    assert not store.markets_path(LIVE_EVENT).exists()


@pytest.mark.parametrize("live", [True, False])
def test_a_full_ladder_exactly_at_the_budget_completes(tmp_path: Path, live: bool) -> None:
    # live-listed: 1 listing GET + 2 per market; archived: 2 listing GETs + 1 per market
    event = LIVE_EVENT if live else HIST_EVENT
    ladder = live_ladder() if live else hist_ladder()
    budget = 1 + 2 * len(ladder) if live else 2 + len(ladder)
    for max_requests, ok in ((budget, True), (budget - 1, False)):
        v = Venue(live={event: ladder}) if live else Venue(hist={event: ladder})
        store = cb.BackfillStore(tmp_path / str(max_requests))
        c = client(v, max_requests=max_requests)
        res = cb.process_event(c, store, event, cb.EventState(None), band=None, period=1)
        assert (res.outcome == "complete") is ok, (max_requests, res)
        assert store.markets_path(event).exists() is ok


# ── the script ─────────────────────────────────────────────────────────────────────────────

OK_UNIT = {"LoadState": "loaded", "ActiveState": "active", "ExecMainStatus": "0"}


def cli(tmp_path: Path, venue: Venue | None, *extra: str, show: Any = None,
        built: list | None = None, seed: bool = True, clock: Clock | None = None,
        **main_kw: Any) -> int:  # fmt: skip
    """One script run over CLI_EVENT's day; ``seed`` stores CLI_EVENT's prior first, so its
    anchor costs zero GETs."""
    if seed and not cb.BackfillStore(tmp_path / "root").markets_path("KXBTC-26OCT2423").exists():
        seed_prior(tmp_path / "root", CLI_EVENT)

    def factory() -> Venue:
        if venue is None:
            raise AssertionError("no client may be built")
        if built is not None:
            built.append(1)
        return venue

    clock = clock or Clock()
    argv = ["--start", "2026-10-25", "--end", "2026-10-25", "--series", "KXBTC",
            *_root_args(tmp_path / "root"), "--own-trip-file", str(tmp_path / "trip"),
            "--peer-trip-file", str(tmp_path / "capture"), *extra]  # fmt: skip
    return script.main(argv, now=CLI_NOW, client_factory=factory,
                       systemctl_show=show or (lambda unit: dict(OK_UNIT)),
                       clock=clock.now, sleep=clock.sleep, **main_kw)  # fmt: skip


def test_cli_runs_one_event_then_resumes_with_zero_requests(tmp_path: Path, capsys) -> None:
    v = Venue(live={CLI_EVENT: live_ladder(CLI_EVENT)})
    assert cli(tmp_path, v) == script.EXIT_OK
    pulled = min(2 * cb.DEFAULT_RUNGS_BAND + 1, 9)  # the trimmed ladder has 9 rungs
    assert v.kinds() == ["live-listing"] + ["live-candles"] * pulled and v.closed
    out = capsys.readouterr().out
    assert "rungs_skipped=0 " in out and "stored=1 " in out and "requests=10 " in out
    assert cli(tmp_path, v) == script.EXIT_OK
    assert len(v.urls) == 1 + pulled
    assert "skipped_complete=1" in capsys.readouterr().out


def test_cli_a_429_streak_writes_only_the_backfills_own_trip_file(tmp_path: Path,
                                                                 capsys) -> None:  # fmt: skip
    """The 2026-10-27 incident: the backfill's 429 wrote the CAPTURE's trip file and stopped
    both live recorders. Now N consecutive 429s write the backfill's own file alone."""
    from sibyl.research.weather_v4.book_registry import load_registry, trip_file_429

    before = {name: prof.peer_trip_files for name, prof in load_registry().items()}
    v = Venue(live={CLI_EVENT: live_ladder(CLI_EVENT)}, status={"/candlesticks": 429})
    assert cli(tmp_path, v) == script.EXIT_RATE_LIMITED
    n = cb.DEFAULT_MAX_429_RETRIES
    assert v.kinds() == ["live-listing"] + ["live-candles"] * (n + 1)  # 1 + N retries, same URL
    assert len(set(v.urls[1:])) == 1
    text = (tmp_path / "trip").read_text()
    assert text.endswith(" HTTP 429 from the venue (crypto backfill)\n")
    stamp = trip_file_429(text)
    assert stamp is not None and not stamp.startswith("<unparsed")
    assert datetime.fromisoformat(stamp).tzinfo is not None
    assert not (tmp_path / "capture").exists()  # the capture's file: never written
    assert {name: prof.peer_trip_files for name, prof in load_registry().items()} == before
    assert not cb.BackfillStore(tmp_path / "root").markets_path(CLI_EVENT).exists()
    out = capsys.readouterr().out
    assert "429 #1 on /trade-api/v2/series/KXBTC/markets/" in out
    assert "waiting 30s (backoff), gap now 6s" in out and "waiting 240s (backoff)" in out
    assert f"429 #{n + 1} in a row" in out and "http_429=5 gap_s=10" in out
    # tau 10-27: every 429 names its endpoint class and the request count since start
    assert "HTTP 429 on live-candles (/trade-api/v2/series/KXBTC/markets/" in out
    assert "request 2 since start, 1 on live-candles" in out
    assert "requests_by_class=live-candles=5,live-listing=1" in out
    assert "http_429_by_class=live-candles=5" in out
    # and the own trip file now blocks the next run, asking nothing
    assert cli(tmp_path, None) == script.EXIT_TRIPWIRE


def test_the_default_trip_files_are_decoupled() -> None:
    g = _GMK_DEFAULTS  # the defaults as imported; every test runs on tmp copies of them
    capture = Path("/home/sibyl/sibyl/data/crypto_forward/crypto_determinations.429-TRIPPED")
    assert g["DEFAULT_PEER_TRIP_FILE"] == capture == g["cap.DEFAULT_TRIP_FILE"]
    assert g["DEFAULT_TRAIN_ROOT"] == Path("/home/sibyl/sibyl/data/crypto_backfill")
    assert g["DEFAULT_TRAIN_ROOT"] == g["DEFAULT_DATA_BASE"] / (
        script.hcs.load_crypto_split().train_root)  # fmt: skip
    assert g["DEFAULT_OWN_TRIP_FILE"] == g["DEFAULT_TRAIN_ROOT"] / "backfill.429-TRIPPED"
    assert g["DEFAULT_OWN_TRIP_FILE"] != capture
    assert script.cap.RECORDER_TRIPPED_STATUS == "3"
    args = script._parser().parse_args(["--start", "2026-10-25", "--end", "2026-10-25"])
    assert args.throttle_s is None  # resolved in main(): 3 s public, 1 s signed
    assert script._default_throttle(signed=False) == cb.DEFAULT_THROTTLE_S == 3.0
    # the 10-29 incident: the signed DEFAULT yields (1 GET/s); 4 GET/s is only the floor
    assert script._default_throttle(signed=True) == cb.SIGNED_DEFAULT_GAP_S == 1.0
    assert cb.SIGNED_THROTTLE_S == 0.25
    assert args.max_429_retries == cb.DEFAULT_MAX_429_RETRIES == 4
    assert args.own_trip_file is None and args.peer_trip_file is None  # resolved in main()


def test_no_recorder_reads_the_backfills_trip_file() -> None:
    """The one-way yield, read-only against the recorders' registry: they stop on the
    capture's file and never on the backfill's."""
    from sibyl.research.weather_v4.book_registry import load_registry

    profiles = load_registry()
    assert profiles
    for name, prof in profiles.items():
        assert _GMK_DEFAULTS["DEFAULT_OWN_TRIP_FILE"] not in prof.peer_trip_files, name
        assert not [t for t in prof.peer_trip_files if t.name == script.TRIP_FILE_NAME], name
    real_capture = _GMK_DEFAULTS["DEFAULT_PEER_TRIP_FILE"]
    assert any(real_capture in p.peer_trip_files for p in profiles.values())


def test_a_tripped_real_capture_file_cannot_reach_the_suite(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """gmk on 2026-10-29, simulated: the real capture trip file EXISTS with a 429 line (a
    layer over the guard answers for it), and a plain CLI run still proceeds. Were any default
    still the real path, this run would stop at the tripwire (exit 8)."""
    real = {str(_GMK_DEFAULTS["DEFAULT_PEER_TRIP_FILE"]), str(_GMK_DEFAULTS["cap.DEFAULT_TRIP_FILE"]),
            str(_GMK_DEFAULTS["DEFAULT_OWN_TRIP_FILE"])}  # fmt: skip
    asked: list[str] = []
    guarded_stat, guarded_open = os.stat, io.open

    def stat(path: Any, *a: Any, **k: Any) -> Any:
        if isinstance(path, (str, os.PathLike)) and os.fspath(path) in real:
            asked.append(os.fspath(path))
            return os.stat_result((0o100644, 0, 0, 1, 0, 0, 60, 0, 0, 0))
        return guarded_stat(path, *a, **k)

    def open_(path: Any, *a: Any, **k: Any) -> Any:
        if isinstance(path, (str, os.PathLike)) and os.fspath(path) in real:
            asked.append(os.fspath(path))
            return io.StringIO("2026-10-29T15:35:25+00:00 HTTP 429 from the venue\n")
        return guarded_open(path, *a, **k)

    monkeypatch.setattr(os, "stat", stat)
    monkeypatch.setattr(io, "open", open_)
    assert Path(next(iter(real))).exists()  # the simulation really answers for the real path
    asked.clear()
    v = Venue(live={CLI_EVENT: live_ladder(CLI_EVENT)})
    assert cli(tmp_path, v) == script.EXIT_OK
    assert asked == [] and v.urls  # the real files were never consulted; the run asked


def test_cli_the_own_trip_file_defaults_under_root(tmp_path: Path) -> None:
    v = Venue(live={CLI_EVENT: live_ladder(CLI_EVENT)}, status={"/candlesticks": 429})
    clock = Clock()
    root = tmp_path / "elsewhere"
    seed_prior(root, CLI_EVENT)
    argv = ["--start", "2026-10-25", "--end", "2026-10-25", "--series", "KXBTC",
            *_root_args(root), "--peer-trip-file", str(tmp_path / "capture"), "--skip-recorder-check"]  # fmt: skip
    rc = script.main(argv, now=CLI_NOW, client_factory=lambda: v, clock=clock.now,
                     sleep=clock.sleep)  # fmt: skip
    assert rc == script.EXIT_RATE_LIMITED
    assert (root / "backfill.429-TRIPPED").read_text().endswith(script.TRIP_LINE + "\n")
    assert not (tmp_path / "capture").exists()


@pytest.mark.parametrize("which", ["own", "capture", "second-peer"])
def test_cli_refuses_on_a_trip_file_even_off_gmk(tmp_path: Path, which: str) -> None:
    name = {"own": "trip", "capture": "capture", "second-peer": "peer2"}[which]
    (tmp_path / name).write_text("2026-10-27T00:00:00+00:00 HTTP 429 from the venue\n")
    built: list = []
    extra = ("--peer-trip-file", str(tmp_path / "peer2"))
    v = Venue(live={CLI_EVENT: live_ladder(CLI_EVENT)})
    assert cli(tmp_path, v, *extra, built=built) == script.EXIT_TRIPWIRE
    assert cli(tmp_path, v, *extra, "--skip-recorder-check", built=built) == script.EXIT_TRIPWIRE
    assert v.urls == [] and built == []  # zero requests, no client built
    assert (tmp_path / name).read_text().startswith("2026-10-27T00:00:00")  # never rewritten


def test_cli_refuses_an_own_trip_file_that_is_a_peers(tmp_path: Path) -> None:
    assert cli(tmp_path, None, "--own-trip-file", str(tmp_path / "capture")) == (
        script.EXIT_REFUSED
    )


@pytest.mark.parametrize(("props", "code"), [
    ({"LoadState": "loaded", "ActiveState": "failed", "ExecMainStatus": "3"}, 8),
    (None, 8),  # unreadable: fail closed
    ({"LoadState": "loaded"}, 8),  # missing keys: fail closed
    ({"LoadState": "loaded", "ActiveState": "inactive", "ExecMainStatus": "6"}, 0),
    ({"LoadState": "loaded", "ActiveState": "inactive", "ExecMainStatus": "5"}, 0),
])  # fmt: skip
def test_cli_recorder_refusal_keys_on_exit_status_3_alone(tmp_path: Path, props, code) -> None:
    v = Venue(live={CLI_EVENT: live_ladder(CLI_EVENT)})
    asked: list[str] = []

    def show(unit: str) -> dict[str, str] | None:
        asked.append(unit)
        return copy.deepcopy(props)

    rc = cli(tmp_path, v if code == 0 else None, show=show)
    assert rc == code
    assert asked[0] == "sibyl-v4-kalshi-book-recorder.service"


@pytest.mark.parametrize("props", [
    {"LoadState": "loaded", "ActiveState": "failed", "ExecMainStatus": "3"},
    None,  # unreadable: fail closed
])  # fmt: skip
def test_cli_a_tripped_second_recorder_also_refuses(tmp_path: Path, props) -> None:
    asked: list[str] = []

    def show(unit: str) -> dict[str, str] | None:
        asked.append(unit)
        if unit == "sibyl-crypto-kalshi-book-recorder.service":
            return copy.deepcopy(props)
        return dict(OK_UNIT)

    assert cli(tmp_path, None, show=show) == script.EXIT_TRIPWIRE
    assert asked == ["sibyl-v4-kalshi-book-recorder.service",
                     "sibyl-crypto-kalshi-book-recorder.service"]  # fmt: skip


def test_cli_skip_recorder_check_never_reads_units(tmp_path: Path) -> None:
    v = Venue(live={CLI_EVENT: live_ladder(CLI_EVENT)})

    def show(unit: str) -> None:
        raise AssertionError("no unit may be read")

    assert cli(tmp_path, v, "--skip-recorder-check", show=show) == script.EXIT_OK


def test_cli_plan_makes_zero_requests_and_prints_counts(tmp_path: Path, capsys) -> None:
    v = Venue(live={CLI_EVENT: live_ladder(CLI_EVENT)})
    assert cli(tmp_path, v, "--rungs-band", "0") == script.EXIT_OK  # store it: 1 rung
    capsys.readouterr()

    def show(unit: str) -> None:
        raise AssertionError("plan reads no unit")

    argv = ["--start", "2026-10-24", "--end", "2026-10-25", "--series", "KXBTC", "--series",
            "KXETH", *_root_args(tmp_path / "root"), "--own-trip-file", str(tmp_path / "trip"),
            "--rungs-band", "1", "--plan"]  # fmt: skip

    def boom() -> None:
        raise AssertionError("plan built a client")

    assert script.main(argv, now=CLI_NOW, client_factory=boom, systemctl_show=show) == 0
    out = capsys.readouterr().out
    # 24 + 1 hours per series = 50 events; CLI_EVENT stored with 1 candle rung, 3 wanted now
    assert "chunks=1 events=50 complete=0 terminal_skipped=0 stored_needing_candles=1 new=49" in out
    assert "PLAN CHUNK 2026-10-24..2026-10-25 events=50 complete=0 new=49" in out
    assert f"listing<={49 * cb.LISTING_RESERVE} (upper bound)" in out
    # every new event's expected prior is in the run (listed once either way) or stored,
    # except, per series, the first hour's (23:00 the day before) and the 17:00 event's (the
    # previous day's 16:00): one prior's listings each
    assert f"prior_listing<={4 * cb.PRIOR_RESERVE} (upper bound" in out
    assert "candles_exact=2 (stored events)" in out
    assert f"candles_estimate~{49 * 3} (ESTIMATE" in out
    total = 49 * cb.LISTING_RESERVE + 4 * cb.PRIOR_RESERVE + 2 + 49 * 3
    assert f"total~{total} max_requests=2000 fits=True" in out
    # the runtime: planned requests x the 3.0 s default throttle, 1401 s -> 0:24 (rounded up)
    assert total == 467
    assert ("PLAN runtime~0:24 (h:mm; 467 requests x throttle_s=3.0; EXCLUDES any 429 "
            "backoff and raised gap)") in out  # fmt: skip
    assert script.main([*argv, "--throttle-s", "8"], now=CLI_NOW, client_factory=boom,
                       systemctl_show=show) == 0  # fmt: skip
    assert "PLAN runtime~1:03 (h:mm; 467 requests x throttle_s=8.0;" in capsys.readouterr().out
    # a plan over the budget estimates the run the cap allows
    assert script.main([*argv, "--max-requests", "120"], now=CLI_NOW, client_factory=boom,
                       systemctl_show=show) == 0  # fmt: skip
    assert "PLAN runtime~0:06 (h:mm; 120 requests x" in capsys.readouterr().out


def test_cli_cap_exit_and_newest_first(tmp_path: Path) -> None:
    now = datetime(2026, 10, 25, 5, 31, tzinfo=UTC)  # hours 00 and 01 of Oct 25 are past
    e0, e1 = "KXBTC-26OCT2500", "KXBTC-26OCT2501"
    v = Venue(live={e0: live_ladder(e0), e1: live_ladder(e1)})
    clock = Clock()
    # e0's LADDER is stored (no candles file: not stored as an event), so e1's anchor costs 0
    seed_prior(tmp_path / "root", e1)
    argv = ["--start", "2026-10-25", "--end", "2026-10-25", "--series", "KXBTC",
            *_root_args(tmp_path / "root"), "--own-trip-file", str(tmp_path / "trip"),
            "--peer-trip-file", str(tmp_path / "capture"), "--rungs-band", "1",
            "--max-requests", str(cb.event_reserve("KXBTC", cb.EventState(None), 1)),
            "--skip-recorder-check"]  # fmt: skip
    rc = script.main(argv, now=now, client_factory=lambda: v, clock=clock.now, sleep=clock.sleep)
    assert rc == script.EXIT_CAP
    store = cb.BackfillStore(tmp_path / "root")
    assert store.state(e1, band=1, period=1).complete
    assert not store.state(e0, band=1, period=1).stored  # never started: its reserve is short


@pytest.mark.parametrize("extra", [
    ("--throttle-s", "0.1"),
    ("--max-requests", str(cb.MAX_REQUESTS_CEILING + 1)),
    ("--max-requests", "0"),
    ("--rungs-band", "-1"),
    ("--chunk-days", "0"),
])  # fmt: skip
def test_cli_refuses_bad_arguments_asking_nothing(tmp_path: Path, extra: tuple[str, str]) -> None:
    assert cli(tmp_path, None, *extra) == script.EXIT_REFUSED


def test_cli_end_before_start_is_refused(tmp_path: Path) -> None:
    argv = ["--start", "2026-10-25", "--end", "2026-10-24", *_root_args(tmp_path / "root")]
    assert script.main(argv, now=CLI_NOW, client_factory=None) == script.EXIT_REFUSED


def test_cli_lock_held_exits_5(tmp_path: Path) -> None:
    root = tmp_path / "root"
    with script.cap.single_flight(root / "backfill.lock"):
        assert cli(tmp_path, None) == script.EXIT_LOCKED


def test_cli_failed_event_exits_6(tmp_path: Path) -> None:
    v = Venue(live={CLI_EVENT: live_ladder(CLI_EVENT)}, status={"/candlesticks": 500})
    assert cli(tmp_path, v, "--max-consecutive-failures", "5") == script.EXIT_FAILED


def test_cli_all_rungs_pulls_the_whole_ladder(tmp_path: Path) -> None:
    v = Venue(live={CLI_EVENT: live_ladder(CLI_EVENT)})
    assert cli(tmp_path, v, "--all-rungs") == script.EXIT_OK
    assert v.kinds().count("live-candles") == 9
    rows = _markets_file(tmp_path / "root", CLI_EVENT)
    assert {(r["selection_rule"], r["anchor_source"], r["rungs_band"]) for r in rows} == {
        (cb.RULE_ALL, None, None)}  # fmt: skip
    # --all-rungs needs no anchor: no prior is looked for
    v2 = Venue(live={CLI_EVENT: live_ladder(CLI_EVENT)})
    assert cli(tmp_path / "b", v2, "--all-rungs", seed=False) == script.EXIT_OK
    assert v2.kinds() == ["live-listing"] + ["live-candles"] * 9


def test_the_events_log_ignores_a_torn_tail_and_refuses_a_damaged_middle(tmp_path: Path) -> None:
    log = cb.EventsLog(tmp_path / "root" / "events.jsonl")
    log.append("KXBTC-26OCT2400", cb.OUT_UNLISTED)
    with open(log.path, "ab") as fh:
        fh.write(b'{"event": "KXBTC-26OCT24')  # a write cut short
    assert log.terminal() == {"KXBTC-26OCT2400"}
    log.append("KXBTC-26OCT2401", cb.OUT_PENDING)  # drops the torn tail first
    assert [r["event"] for r in log.read()] == ["KXBTC-26OCT2400", "KXBTC-26OCT2401"]
    log.path.write_bytes(b"garbage\n" + log.path.read_bytes())
    with pytest.raises(cb.CorruptLog):
        log.read()
    assert cli(tmp_path, None) == script.EXIT_BROKEN


@pytest.mark.parametrize(
    ("path", "cls"),
    [
        ("/trade-api/v2/markets", "live-listing"),
        ("/trade-api/v2/historical/markets", "historical-listing"),
        ("/trade-api/v2/series/KXBTC/markets/KXBTC-26OCT2417-B80375/candlesticks", "live-candles"),
        (
            "/trade-api/v2/historical/markets/KXBTC-26JUL1517-B64875/candlesticks",
            "historical-candles",
        ),
    ],
)
def test_every_allowlisted_path_has_its_endpoint_class(path: str, cls: str) -> None:
    assert cb.path_class(path) == cls


def test_a_named_peer_is_added_to_the_capture_file_never_replacing_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """One-way yield: naming another --peer-trip-file must not drop the capture's file."""
    capture = tmp_path / "capture.429-TRIPPED"
    capture.write_text("2026-10-27T21:31:00+00:00 HTTP 429 from the venue\n")
    monkeypatch.setattr(script, "DEFAULT_PEER_TRIP_FILE", capture)
    rc = script.main(
        ["--start", "2026-10-20", "--end", "2026-10-21", *_root_args(tmp_path / "root"),
         "--peer-trip-file", str(tmp_path / "another"), "--skip-recorder-check"]
    )  # fmt: skip
    assert rc == script.EXIT_TRIPWIRE
    assert f"{capture} exists" in capsys.readouterr().out


def test_a_symlinked_alias_of_a_peer_cannot_be_the_own_trip_file(tmp_path: Path) -> None:
    peer = tmp_path / "capture.429-TRIPPED"
    alias = tmp_path / "alias"
    alias.symlink_to(peer)
    rc = script.main(
        ["--start", "2026-10-20", "--end", "2026-10-21", *_root_args(tmp_path / "root"),
         "--own-trip-file", str(alias), "--peer-trip-file", str(peer), "--skip-recorder-check",
         "--plan"]
    )  # fmt: skip
    assert rc == script.EXIT_REFUSED


# ── the outcome-blind band: the prior event's anchor ───────────────────────────────────────

PRIOR = "KXBTC-26OCT2316"  # LIVE_EVENT's prior: it closes at LIVE_EVENT's open (25 h event)
PRIOR_TS = "2026-10-24T21:02:52.449073Z"  # the fixture ladder's settlement_ts


def _prior_ladder(value: str, event: str = PRIOR) -> list[dict]:
    ladder = live_ladder(event)
    for m in ladder:
        m["expiration_value"] = value
    return ladder


def _selected(root: Path, event: str) -> set[str]:
    return {r["ticker"] for r in _markets_file(root, event) if r["candles_pulled"]}


def _t(*suffixes: str, event: str = LIVE_EVENT) -> set[str]:
    return {f"{event}-{s}" for s in suffixes}


@pytest.mark.parametrize(("anchor", "band", "want"), [
    ("80404.83", 0, ("B80375",)),
    ("80250", 0, ("B80375",)),  # a between floor is inside
    ("80499.99", 0, ("B80375",)),  # ... and so is its cap
    ("80499.996", 0, ("B80625",)),  # in the gap between two rungs: the nearest
    ("80404.83", 1, ("B80125", "B80375", "B80625")),
    ("71000", 1, ("T71750", "B79625")),  # inside the less tail; the band clips at the end
    ("95000", 1, ("B81125", "T91249.99")),  # inside the greater tail
    ("80404.83", 10, ("T71750", "B79625", "B79875", "B80125", "B80375", "B80625", "B80875",
                      "B81125", "T91249.99")),
])  # fmt: skip
def test_select_band_centres_on_the_anchors_rung(anchor: str, band: int, want: tuple) -> None:
    assert cb.select_band(live_ladder(), Decimal(anchor), band) == _t(*want)


def test_select_band_reads_the_strike_fields_alone() -> None:
    rows = live_ladder()
    base = cb.select_band(rows, Decimal("80404.83"), 1)
    for m in rows:  # every other field of every market, gone or scrambled
        for k in list(m):
            if k not in ("ticker", "strike_type", "floor_strike", "cap_strike"):
                m[k] = "SCRAMBLED"
    assert cb.select_band(rows, Decimal("80404.83"), 1) == base
    with pytest.raises(ValueError):
        cb.select_band(rows, Decimal("1"), -1)


def _blind(root: Path, ladder: list[dict], prior_value: str = "80404.83") -> set[str]:
    v = Venue(live={LIVE_EVENT: ladder, PRIOR: _prior_ladder(prior_value)})
    res = run(v, root, [LIVE_EVENT], band=1, seed=False)
    assert res.completed == 1, res
    assert v.kinds() == ["live-listing", "live-listing"] + ["live-candles"] * 3  # own, prior
    return _selected(root, LIVE_EVENT)


def _yes_far(ladder: list[dict]) -> None:
    """The event settles on its far tail: result, payouts, scalar and settlement times all move."""
    for m in ladder:
        far = m["ticker"].endswith("T91249.99")
        m["result"] = "yes" if far else "no"
        m["settlement_value_dollars"] = "1.0000" if far else "0.0000"
        m["expiration_value"] = "95000.00"
        m["settlement_ts"] = "2026-10-24T21:09:00Z"


def _yes_low_old_shape(ladder: list[dict]) -> None:
    """Settles on the low tail, the scalar on the YES rung only (the old archive's shape)."""
    for m in ladder:
        low = m["ticker"].endswith("T71750")
        m["result"] = "yes" if low else "no"
        m["expiration_value"] = "70000.01" if low else ""


def _blank(ladder: list[dict]) -> None:
    for m in ladder:
        m["expiration_value"] = ""


@pytest.mark.parametrize("mutate", [_yes_far, _yes_low_old_shape, _blank])
def test_the_events_own_outcome_never_moves_its_candle_selection(tmp_path: Path, mutate) -> None:
    """THE outcome-blindness test: mutating ONLY this event's outcome fields leaves its stored
    candle rungs identical; moving the PRIOR event's value moves them."""
    base = _blind(tmp_path / "base", live_ladder())
    assert base == _t("B80125", "B80375", "B80625")
    ladder = live_ladder()
    mutate(ladder)
    assert _blind(tmp_path / "mutated", ladder) == base
    rows = _markets_file(tmp_path / "mutated", LIVE_EVENT)
    assert {(r["anchor_event"], r["anchor_value"], r["anchor_source"], r["anchor_public_ts"])
            for r in rows} == {(PRIOR, "80404.83", cb.ANCHOR_PRIOR_VALUE, PRIOR_TS)}  # fmt: skip
    # the yes rung is stored as the venue settled it, candles or not
    yes = {r["ticker"] for r in rows if r["result"] == "yes"}
    assert len(yes) == 1
    # the prior's value moves: the band moves with it, whatever this event did
    assert _blind(tmp_path / "moved", live_ladder(), prior_value="79600") == _t(
        "T71750", "B79625", "B79875")  # fmt: skip
    assert _blind(tmp_path / "moved2", ladder, prior_value="81100") == _t(
        "B80875", "B81125", "T91249.99")  # fmt: skip


def test_the_anchor_is_any_markets_value_else_the_yes_rung_midpoint() -> None:
    ladder = live_ladder(PRIOR)
    yes = next(m for m in ladder if m["result"] == "yes")  # B80375 [80250, 80499.99]
    # the old archive's shape: the value on the YES rung only
    for m in ladder:
        m["expiration_value"] = "80404.83" if m is yes else ""
    a = cb.anchor_from_prior(PRIOR, ladder)
    assert (a.event, a.value, a.source, a.public_ts) == (
        PRIOR, Decimal("80404.83"), cb.ANCHOR_PRIOR_VALUE, PRIOR_TS)  # fmt: skip
    # ANY market: a value carried on a NO rung only is still the value
    for m in ladder:
        m["expiration_value"] = "80111.11" if m["ticker"].endswith("T71750") else ""
    assert cb.anchor_from_prior(PRIOR, ladder).value == Decimal("80111.11")
    # blank everywhere: the YES rung's midpoint
    for m in ladder:
        m["expiration_value"] = ""
    a = cb.anchor_from_prior(PRIOR, ladder)
    assert (a.value, a.source) == (Decimal("80374.995"), cb.ANCHOR_PRIOR_YES)
    # a YES tail: less -> its cap, greater -> its floor
    for tail, want in (("T71750", "71750"), ("T91249.99", "91249.99")):
        for m in ladder:
            m["result"] = "yes" if m["ticker"].endswith(tail) else "no"
        assert cb.anchor_from_prior(PRIOR, ladder).value == Decimal(want)
    # no value and not exactly one YES: nothing to centre on in a finalized prior: drift
    for m in ladder:
        m["result"] = "no"
    with pytest.raises(cb.SchemaDrift, match="no single YES rung"):
        cb.anchor_from_prior(PRIOR, ladder)
    # two disagreeing values: drift; a prior not finalized: asked again
    disagree = _prior_ladder("80404.83")
    disagree[0]["expiration_value"] = "1.00"
    with pytest.raises(cb.SchemaDrift):
        cb.anchor_from_prior(PRIOR, disagree)
    pending = _prior_ladder("80404.83")
    pending[0]["status"] = "closed"
    with pytest.raises(cb.EventError) as exc:
        cb.anchor_from_prior(PRIOR, pending)
    assert exc.value.transient


@pytest.mark.parametrize(
    ("event", "prior"),
    [
        (LIVE_EVENT, PRIOR),  # 17:00 ET: the previous ET day's 16:00 event
        ("KXBTC-26OCT2416", "KXBTC-26OCT2415"),  # any other hour: 1 h back
        ("KXBTC-25JAN1510", "KXBTC-25JAN1509"),  # the probe's hourly event
        ("KXETH-26NOV0100", "KXETH-26OCT3123"),  # 1 h back across midnight and a month
        ("KXBTC-25JAN0100", "KXBTC-24DEC3123"),  # ... and a year
        # the fall-back hour (01:00 ET repeats on 2026-11-01): 02:00 EST's prior is 01:00
        ("KXBTC-26NOV0102", "KXBTC-26NOV0101"),
        ("KXBTC-26NOV0101", "KXBTC-26NOV0100"),
        ("KXBTC-26NOV0217", "KXBTC-26NOV0116"),  # the day after fall-back (25 h)
        ("KXBTC-26NOV0117", "KXBTC-26OCT3116"),  # fall-back day itself (26 h elapsed)
        ("KXBTC-26MAR0917", "KXBTC-26MAR0816"),  # the day after spring-forward
        ("KXBTC-26MAR0817", "KXBTC-26MAR0716"),  # spring-forward day (24 h elapsed)
        ("KXBTC-26MAR0117", "KXBTC-26FEB2816"),  # month boundary
        ("KXBTC-26JAN0117", "KXBTC-25DEC3116"),  # year boundary
        ("KXBTC-28MAR0117", "KXBTC-28FEB2916"),  # leap day
        ("KXBTC-24OCT2617", "KXBTC-24OCT2516"),  # daily era: an event never listed
        ("KXETH-24NOV0317", "KXETH-24NOV0216"),
    ],
)
def test_expected_prior_is_the_ticker_conventions_estimate(event: str, prior: str) -> None:
    assert cb.expected_prior(event) == prior


def test_the_17h_events_open_is_the_previous_et_days_16h_close_across_dst() -> None:
    """The probes: KXBTC-26OCT2417 opens 2026-10-23T20:00Z; the 17:00 event of 2026-11-02 opens
    at 16:00 EST of 11-01 (21:00Z); that of 2026-03-09 at 16:00 EDT of 03-08 (20:00Z)."""
    want = {
        LIVE_EVENT: datetime(2026, 10, 23, 20, tzinfo=UTC),
        "KXBTC-26NOV0217": datetime(2026, 11, 1, 21, tzinfo=UTC),
        "KXBTC-26MAR0917": datetime(2026, 3, 8, 20, tzinfo=UTC),
        "KXBTC-26JAN1517": datetime(2026, 1, 14, 21, tzinfo=UTC),
        "KXBTC-24DEC0217": datetime(2024, 12, 1, 21, tzinfo=UTC),
    }
    for event, opened in want.items():
        prior = cb.expected_prior(event)
        assert cb.event_close_utc(prior) == opened
        assert cb.prior_event(event, opened) == prior
    assert cb.event_close_utc(LIVE_EVENT) == datetime(2026, 10, 24, 21, tzinfo=UTC)


def _anchor_of(root: Path, event: str) -> set[tuple]:
    return {(r["anchor_event"], r["anchor_value"], r["anchor_source"], r["anchor_public_ts"])
            for r in _markets_file(root, event)}  # fmt: skip


def _listed(v: Venue) -> list[str]:
    return [dict(parse_qsl(urlsplit(u).query))["event_ticker"] for u in v.urls
            if not urlsplit(u).path.endswith(("/candlesticks", "/historical/cutoff"))]  # fmt: skip


def test_an_hourly_events_prior_is_1h_back_and_anchors(tmp_path: Path) -> None:
    ev, prior = "KXBTC-25JAN1510", "KXBTC-25JAN1509"
    ladder = hist_ladder(ev)
    assert {(m["open_time"], m["close_time"]) for m in ladder} == {
        ("2025-01-15T14:00:00Z", "2025-01-15T15:00:00Z")}  # the probe's  # fmt: skip
    v = Venue(hist={ev: ladder, prior: hist_ladder(prior)})
    res = run(v, tmp_path, [ev], band=1, seed=False)
    assert res.completed == 1 and not res.no_anchor
    assert _listed(v) == [ev, ev, prior, prior]  # live (empty), then the archive, each
    assert _anchor_of(tmp_path, ev) == {
        (prior, "64936.59", cb.ANCHOR_PRIOR_VALUE, "2026-07-15T21:03:36.875756Z")}  # fmt: skip
    assert _selected(tmp_path, ev) == _t("B64625", "B64875", "B65125", event=ev)


def test_the_17h_event_anchors_on_the_previous_days_16h_event_never_todays(
    tmp_path: Path,
) -> None:
    """MUST SURVIVE the old rule: today's 16:00 event (26OCT2416, 1 h back) is listed with
    ANOTHER value; the anchor is still 26OCT2316's, the event closing at 26OCT2417's open."""
    today = "KXBTC-26OCT2416"
    v = Venue(live={LIVE_EVENT: live_ladder(), PRIOR: _prior_ladder("80404.83"),
                    today: _prior_ladder("81100", today),
                    "KXBTC-26OCT2317": _prior_ladder("79600", "KXBTC-26OCT2317")})  # fmt: skip
    res = run(v, tmp_path, [LIVE_EVENT], band=1, seed=False)
    assert res.completed == 1 and not res.no_anchor
    assert _listed(v) == [LIVE_EVENT, PRIOR]  # neither today's 16:00 nor yesterday's 17:00
    assert _anchor_of(tmp_path, LIVE_EVENT) == {
        (PRIOR, "80404.83", cb.ANCHOR_PRIOR_VALUE, PRIOR_TS)}  # fmt: skip
    assert _selected(tmp_path, LIVE_EVENT) == _t("B80125", "B80375", "B80625")


@pytest.mark.parametrize(
    ("event", "prior", "opened", "decoys"),
    [
        # fall-back: 2026-11-02 17:00 EST opens 2026-11-01 16:00 EST (21:00Z)
        ("KXBTC-26NOV0217", "KXBTC-26NOV0116", "2026-11-01T21:00:00Z",
         ("KXBTC-26NOV0216", "KXBTC-26NOV0117")),
        # spring-forward: 2026-03-09 17:00 EDT opens 2026-03-08 16:00 EDT (20:00Z)
        ("KXBTC-26MAR0917", "KXBTC-26MAR0816", "2026-03-08T20:00:00Z",
         ("KXBTC-26MAR0916", "KXBTC-26MAR0817")),
    ],
)  # fmt: skip
def test_across_dst_the_17h_event_anchors_on_the_event_closing_at_its_open(
    tmp_path: Path, event: str, prior: str, opened: str, decoys: tuple[str, ...]
) -> None:
    ladder = live_ladder(event)
    assert {m["open_time"] for m in ladder} == {opened}
    assert {m["close_time"] for m in live_ladder(prior)} == {opened}
    live = {event: ladder, prior: _prior_ladder("80404.83", prior)}
    live.update({d: _prior_ladder("81100", d) for d in decoys})  # the old rules' priors
    v = Venue(live=live)
    res = run(v, tmp_path, [event], band=1, seed=False)
    assert res.completed == 1 and not res.no_anchor
    assert _listed(v) == [event, prior]
    assert {r[:3] for r in _anchor_of(tmp_path, event)} == {
        (prior, "80404.83", cb.ANCHOR_PRIOR_VALUE)}  # fmt: skip


def _old_archive(ladder: list[dict]) -> list[dict]:
    """The pre-2025 archive's shape (probe 2026-10-28, e.g. KXBTC-24DEC0217-B95250): the
    expiration_value on the YES rung only, '' on every other rung."""
    for m in ladder:
        if m["result"] != "yes":
            m["expiration_value"] = ""
    return ladder


def test_the_daily_only_era_has_no_anchor(tmp_path: Path) -> None:
    """Before mid-January 2025 only the 17:00 ET event exists: nothing closes at 16:00 ET, so
    KXBTC-24OCT2617's prior (24OCT2516) is listed nowhere and the event gets NO anchor, even
    though the previous day's 17:00 event is in the archive (it closes at 17:00, not at the
    open)."""
    ev, prior, day_back = "KXBTC-24OCT2617", "KXBTC-24OCT2516", "KXBTC-24OCT2517"
    v = Venue(
        hist={ev: _old_archive(hist_ladder(ev)), day_back: _old_archive(hist_ladder(day_back))}
    )
    res = run(v, tmp_path, [ev], band=1, seed=False)
    assert res.completed == 1 and [o.event for o in res.no_anchor] == [ev]
    assert cb.PRIOR_NOT_LISTED in res.no_anchor[0].no_anchor  # a TRAIN log names the reason
    assert v.kinds() == ["live-listing", "hist-listing",  # the event: archived
                         "live-listing", "hist-listing"]  # its prior: listed nowhere  # fmt: skip
    assert _listed(v) == [ev, ev, prior, prior]
    rows = _markets_file(tmp_path, ev)
    assert len(rows) == 9 and not any(r["candles_pulled"] for r in rows)
    assert {(r["anchor_event"], r["anchor_value"], r["anchor_source"], r["candle_skip_reason"])
            for r in rows} == {(None, None, cb.ANCHOR_NONE, cb.SKIP_NO_ANCHOR)}  # fmt: skip
    assert _candles_file(tmp_path, ev) == []
    # the '' scalars are stored verbatim; the distance column is descriptive
    assert {r["expiration_value"] for r in rows} == {"", "64936.59"}
    # the prior is now known unlisted: no later run asks it again
    assert cb.EventsLog(tmp_path / "events.jsonl").terminal() == {prior}


def test_the_listings_open_time_overrides_the_ticker_convention(tmp_path: Path) -> None:
    """A listing whose open is 2026-10-24T20:00Z (not the convention's 10-23T20:00Z) anchors
    on the event closing THEN, 26OCT2416, not on the expected 26OCT2316."""
    ladder = live_ladder()
    for m in ladder:
        m["open_time"] = "2026-10-24T20:00:00Z"
    today = "KXBTC-26OCT2416"
    v = Venue(live={LIVE_EVENT: ladder, PRIOR: _prior_ladder("80404.83"),
                    today: _prior_ladder("81100", today)})  # fmt: skip
    res = run(v, tmp_path, [LIVE_EVENT], band=1, seed=False)
    assert res.completed == 1 and not res.no_anchor
    assert _listed(v) == [LIVE_EVENT, today]
    assert {r[:3] for r in _anchor_of(tmp_path, LIVE_EVENT)} == {
        (today, "81100", cb.ANCHOR_PRIOR_VALUE)}  # fmt: skip
    assert _selected(tmp_path, LIVE_EVENT) == _t("B80875", "B81125", "T91249.99")


@pytest.mark.parametrize("stored", [False, True])
def test_a_prior_closing_at_another_instant_is_no_anchor(tmp_path: Path, stored: bool) -> None:
    prior_ladder = _prior_ladder("80404.83")
    for m in prior_ladder:
        m["close_time"] = "2026-10-23T21:00:00Z"  # 1 h after LIVE_EVENT's open
    v = Venue(live={LIVE_EVENT: live_ladder()})
    if stored:
        rows = [cb._market_row(m, event=PRIOR, source=cb.LIVE, fetched_at="x", verdict="ok",
                               value=None) for m in prior_ladder]  # fmt: skip
        cb.BackfillStore(tmp_path).write_markets(PRIOR, rows)
    else:
        v.live[PRIOR] = prior_ladder
    res = run(v, tmp_path, [LIVE_EVENT], band=1, seed=False)
    assert res.completed == 1 and [o.event for o in res.no_anchor] == [LIVE_EVENT]
    assert cb.PRIOR_CLOSE_MISMATCH in res.no_anchor[0].no_anchor
    assert {r[:3] for r in _anchor_of(tmp_path, LIVE_EVENT)} == {(None, None, cb.ANCHOR_NONE)}
    assert not _selected(tmp_path, LIVE_EVENT) and _candles_file(tmp_path, LIVE_EVENT) == []
    assert cb.EventsLog(tmp_path / "events.jsonl").terminal() == set()  # listed, not unlisted


def test_markets_disagreeing_on_open_time_or_the_priors_close_time_are_drift(
    tmp_path: Path,
) -> None:
    ladder = live_ladder()
    ladder[3]["open_time"] = "2026-10-23T21:00:00Z"
    v = Venue(live={LIVE_EVENT: ladder, PRIOR: _prior_ladder("80404.83")})
    res = run(v, tmp_path / "open", [LIVE_EVENT], band=1, seed=False)
    assert [o.outcome for o in res.failures] == [cb.OUT_DRIFT]
    assert "open_time" in res.failures[0].reason and _listed(v) == [LIVE_EVENT]
    prior = _prior_ladder("80404.83")
    prior[2]["close_time"] = "2026-10-23T21:00:00Z"
    v = Venue(live={LIVE_EVENT: live_ladder(), PRIOR: prior})
    res = run(v, tmp_path / "close", [LIVE_EVENT], band=1, seed=False)
    assert [o.outcome for o in res.failures] == [cb.OUT_DRIFT]
    assert "close_time" in res.failures[0].reason
    assert not cb.BackfillStore(tmp_path / "close").markets_path(LIVE_EVENT).exists()
    # the same instant written two ways is ONE open (instants, not strings)
    same = live_ladder()
    same[3]["open_time"] = "2026-10-23T20:00:00+00:00"
    assert cb.event_open_utc(same, LIVE_EVENT) == datetime(2026, 10, 23, 20, tzinfo=UTC)


def test_the_anchor_fields_are_the_venues_strings_verbatim(tmp_path: Path) -> None:
    """``anchor_value`` is the prior YES rung's expiration_value string as sent (a trailing zero
    survives) and ``anchor_public_ts`` its settlement_ts string as sent (never re-formatted)."""
    ladder = _prior_ladder("95424.78", "KXBTC-24DEC0116")
    yes = next(m for m in ladder if m["result"] == "yes")
    yes["expiration_value"] = "95424.780"  # the YES rung FIRST; the others equal as numbers
    for m in ladder:
        m["settlement_ts"] = "2024-12-01T21:02:40Z" if m is not yes else (
            "2024-12-02T22:02:39.063595Z")  # fmt: skip
    a = cb.anchor_from_prior("KXBTC-24DEC0116", ladder)
    assert (a.text, a.value, a.public_ts) == ("95424.780", Decimal("95424.78"),
                                              "2024-12-02T22:02:39.063595Z")  # fmt: skip
    # the YES rung blank: another market's string, still verbatim; the ts still the YES rung's
    yes["expiration_value"] = ""
    for m in ladder:
        if m is not yes:
            m["expiration_value"] = "95424.7800"
    a = cb.anchor_from_prior("KXBTC-24DEC0116", ladder)
    assert (a.text, a.source, a.public_ts) == (
        "95424.7800", cb.ANCHOR_PRIOR_VALUE, "2024-12-02T22:02:39.063595Z")  # fmt: skip
    # end to end: stored byte-for-byte (a 5-digit fraction a datetime round trip would pad)
    prior = _prior_ladder("80404.83")
    for m in prior:
        m["settlement_ts"] = "2026-10-23T21:01:39.18498Z"
        if m["result"] == "yes":
            m["expiration_value"] = "80404.830"
    v = Venue(live={LIVE_EVENT: live_ladder(), PRIOR: prior})
    res = run(v, tmp_path, [LIVE_EVENT], band=1, seed=False)
    assert res.completed == 1
    assert _anchor_of(tmp_path, LIVE_EVENT) == {
        (PRIOR, "80404.830", cb.ANCHOR_PRIOR_VALUE, "2026-10-23T21:01:39.18498Z")}  # fmt: skip
    # the stored text is what a re-run (and a widen) reads back
    assert cb.stored_anchor(_markets_file(tmp_path, LIVE_EVENT)).text == "80404.830"
    res = run(v, tmp_path, [LIVE_EVENT], band=2, seed=False)
    assert {r["anchor_value"] for r in _markets_file(tmp_path, LIVE_EVENT)} == {"80404.830"}


def test_no_listed_prior_stores_the_ladder_without_candles(tmp_path: Path, capsys) -> None:
    v = Venue(live={LIVE_EVENT: live_ladder()})
    res = run(v, tmp_path, [LIVE_EVENT], band=1, seed=False)
    assert v.kinds() == ["live-listing"] + ["live-listing", "hist-listing"]
    assert res.completed == 1 and [o.event for o in res.no_anchor] == [LIVE_EVENT]
    rows = _markets_file(tmp_path, LIVE_EVENT)
    assert len(rows) == 9 and not any(r["candles_pulled"] for r in rows)
    assert {r["candle_skip_reason"] for r in rows} == {cb.SKIP_NO_ANCHOR}
    assert {(r["selection_rule"], r["selection_version"], r["anchor_source"], r["anchor_value"])
            for r in rows} == {(cb.RULE_PRIOR_BAND, 2, cb.ANCHOR_NONE, None)}  # fmt: skip
    assert _candles_file(tmp_path, LIVE_EVENT) == []
    log = cb.EventsLog(tmp_path / "events.jsonl").read()
    assert [(r["event"], r["outcome"]) for r in log] == [
        (PRIOR, cb.OUT_UNLISTED), (LIVE_EVENT, cb.OUT_NO_ANCHOR)]  # fmt: skip
    assert log[-1]["reason"].startswith(cb.PRIOR_NOT_LISTED)
    # complete: re-asking cannot create the prior
    n = len(v.urls)
    assert run(v, tmp_path, [LIVE_EVENT], band=1, seed=False).skipped_complete == 1
    assert len(v.urls) == n
    # the script counts it and exits 0 (a fact of the venue, not a failure)
    v2 = Venue(live={CLI_EVENT: live_ladder(CLI_EVENT)})
    assert cli(tmp_path / "cli", v2, seed=False) == script.EXIT_OK
    out = capsys.readouterr().out
    assert f"NO-ANCHOR event={CLI_EVENT}" in out and " no_anchor=1 " in out


def test_the_reserve_counts_the_prior_listings(tmp_path: Path) -> None:
    ladders = {LIVE_EVENT: live_ladder(), PRIOR: _prior_ladder("80404.83")}
    reserve = cb.event_reserve("KXBTC", cb.EventState(None), 1, prior=cb.PRIOR_RESERVE)
    assert reserve == cb.LISTING_RESERVE + cb.PRIOR_RESERVE + 2 * 3
    v = Venue(live=ladders)
    res = run(v, tmp_path / "a", [LIVE_EVENT], band=1, seed=False, max_requests=reserve - 1)
    assert res.cap_reached and v.urls == []  # refused before the first GET
    res = run(Venue(live=ladders), tmp_path / "b", [LIVE_EVENT], band=1, seed=False,
              max_requests=reserve)  # fmt: skip
    assert res.completed == 1 and not res.cap_reached
    # a stored prior costs nothing
    seed_prior(tmp_path / "c", LIVE_EVENT)
    res = run(Venue(live=ladders), tmp_path / "c", [LIVE_EVENT], band=1, seed=False,
              max_requests=cb.LISTING_RESERVE + 2 * 3)  # fmt: skip
    assert res.completed == 1


@pytest.mark.parametrize("order", ["newest", "oldest"])
def test_a_priors_listing_is_asked_once(tmp_path: Path, order: str) -> None:
    e2 = "KXBTC-26OCT2418"  # LIVE_EVENT is its prior
    v = Venue(live={e2: live_ladder(e2), LIVE_EVENT: live_ladder()})
    seed_prior(tmp_path, LIVE_EVENT)
    events = [e2, LIVE_EVENT] if order == "newest" else [LIVE_EVENT, e2]
    res = run(v, tmp_path, events, band=1, seed=False)
    assert res.completed == 2
    listed = [dict(parse_qsl(urlsplit(u).query))["event_ticker"] for u in v.urls
              if not urlsplit(u).path.endswith("/candlesticks")]  # fmt: skip
    # newest: LIVE_EVENT listed as e2's prior, its own turn reuses it; oldest: e2 reads the
    # stored ladder. Either way each event is listed once.
    assert sorted(listed) == sorted([e2, LIVE_EVENT])
    assert {r["anchor_event"] for r in _markets_file(tmp_path, e2)} == {LIVE_EVENT}


# ── legacy events and reselect ─────────────────────────────────────────────────────────────

_NEW_COLUMNS = ("selection_rule", "selection_version", "rungs_band", "anchor_event",
                "anchor_value", "anchor_source", "anchor_public_ts")  # fmt: skip


def _make_legacy(root: Path, event: str) -> None:
    """Rewrite a stored event's markets file as the pre-v2 code wrote it: the old schema (no
    selection columns), the old skip reason."""
    import pyarrow as pa

    schema = pa.schema([f for f in cb.MARKET_SCHEMA if f.name not in _NEW_COLUMNS])
    rows = [{k: v for k, v in r.items() if k not in _NEW_COLUMNS}
            for r in _markets_file(root, event)]  # fmt: skip
    for r in rows:
        if not r["candles_pulled"]:
            r["candle_skip_reason"] = cb.SKIP_NOT_NEAR
    pq.write_table(pa.Table.from_pylist(rows, schema=schema),
                   cb.BackfillStore(root).markets_path(event))  # fmt: skip


def _legacy_store(root: Path) -> Venue:
    """LIVE_EVENT stored by the OLD rule (every rung's candles, its YES rung among them), and
    its prior stored with a value in B79625 (so the new band 0 is that one rung)."""
    v = Venue(live={LIVE_EVENT: live_ladder()})
    run(v, root, [LIVE_EVENT], band=None, seed=False)
    _make_legacy(root, LIVE_EVENT)
    seed_prior(root, LIVE_EVENT, "79600")
    return v


def test_a_legacy_event_is_reported_and_never_mixed(tmp_path: Path) -> None:
    v = _legacy_store(tmp_path)
    store = cb.BackfillStore(tmp_path)
    assert pq.read_table(store.markets_path(LIVE_EVENT)).schema.get_field_index(
        "selection_version") == -1  # fmt: skip
    st = store.state(LIVE_EVENT, band=0, period=1)
    assert st.legacy and st.stored and not st.complete
    before = (
        store.markets_path(LIVE_EVENT).read_bytes(),
        store.candles_path(LIVE_EVENT).read_bytes(),
    )
    n = len(v.urls)
    for band in (0, None):  # neither a band run nor a full-ladder run touches it
        res = run(v, tmp_path, [LIVE_EVENT], band=band, seed=False, max_requests=1)
        assert [o.outcome for o in res.outcomes] == [cb.OUT_LEGACY] and res.legacy
        assert res.requests == 0 and not res.cap_reached and not res.failures
        assert "--reselect" in res.outcomes[0].reason
    assert len(v.urls) == n
    after = (
        store.markets_path(LIVE_EVENT).read_bytes(),
        store.candles_path(LIVE_EVENT).read_bytes(),
    )
    assert after == before
    assert cb.EventsLog(tmp_path / "events.jsonl").read()[-1]["outcome"] == cb.OUT_LEGACY
    p = cb.plan([LIVE_EVENT], store=store, log=cb.EventsLog(tmp_path / "events.jsonl"), band=0,
                period=1)  # fmt: skip
    assert p.legacy == 1 and p.total == 0
    p = cb.plan([LIVE_EVENT], store=store, log=cb.EventsLog(tmp_path / "events.jsonl"), band=0,
                period=1, reselect=True)  # fmt: skip
    assert p.reselect == 1 and p.legacy == 0 and p.candles_estimate == 1


def test_reselect_repulls_only_the_new_rule_rungs(tmp_path: Path) -> None:
    v = _legacy_store(tmp_path)
    old = {c["ticker"] for c in _candles_file(tmp_path, LIVE_EVENT)}
    assert len(old) == 9  # every rung, the YES rung B80375 among them
    n = len(v.urls)
    res = run(v, tmp_path, [LIVE_EVENT], band=0, seed=False, reselect=True)
    assert res.completed == 1 and res.reselected == 1
    assert v.kinds()[n:] == ["live-candles"]  # no listing: the ladder and the prior are stored
    candles = _candles_file(tmp_path, LIVE_EVENT)
    assert {c["ticker"] for c in candles} == _t("B79625")  # no old-rule row is left
    rows = _markets_file(tmp_path, LIVE_EVENT)
    assert _selected(tmp_path, LIVE_EVENT) == _t("B79625")
    assert {(r["selection_rule"], r["selection_version"], r["rungs_band"], r["anchor_value"])
            for r in rows} == {(cb.RULE_PRIOR_BAND, 2, 0, "79600")}  # fmt: skip
    assert {r["candle_skip_reason"] for r in rows if not r["candles_pulled"]} == {
        cb.SKIP_OUTSIDE_BAND}  # fmt: skip
    again = run(v, tmp_path, [LIVE_EVENT], band=0, seed=False)
    assert again.skipped_complete == 1 and again.requests == 0


@pytest.mark.parametrize("crash", ["candles", "final_markets"])
def test_a_crash_mid_reselect_is_redone_by_the_next_reselect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, crash: str
) -> None:
    v = _legacy_store(tmp_path)
    store = cb.BackfillStore(tmp_path)
    real_c, real_m = cb.BackfillStore.write_candles, cb.BackfillStore.write_markets
    calls: list[str] = []

    def candles(self: cb.BackfillStore, event: str, rows: list) -> None:
        calls.append("candles")
        if crash == "candles":
            raise OSError("killed")
        real_c(self, event, rows)

    def markets(self: cb.BackfillStore, event: str, rows: list) -> None:
        calls.append("markets")
        if crash == "final_markets" and "candles" in calls:
            raise OSError("killed")
        real_m(self, event, rows)

    monkeypatch.setattr(cb.BackfillStore, "write_candles", candles)
    monkeypatch.setattr(cb.BackfillStore, "write_markets", markets)
    with pytest.raises(OSError):
        run(v, tmp_path, [LIVE_EVENT], band=0, seed=False, reselect=True)
    monkeypatch.setattr(cb.BackfillStore, "write_candles", real_c)
    monkeypatch.setattr(cb.BackfillStore, "write_markets", real_m)
    assert calls[:2] == ["markets", "candles"]  # the claims were withdrawn FIRST
    rows = _markets_file(tmp_path, LIVE_EVENT)
    assert not any(r["candles_pulled"] for r in rows)  # no claim the candles file lacks
    assert {(r["selection_rule"], r["selection_version"]) for r in rows} == {(cb.RULE_LEGACY, 1)}
    assert {r["candle_skip_reason"] for r in rows} == {cb.SKIP_RESELECTED}
    # still legacy: a normal run refuses it
    assert [o.outcome for o in run(v, tmp_path, [LIVE_EVENT], band=0, seed=False).outcomes] == [
        cb.OUT_LEGACY]  # fmt: skip
    res = run(v, tmp_path, [LIVE_EVENT], band=0, seed=False, reselect=True)
    assert res.reselected == 1
    assert {c["ticker"] for c in _candles_file(tmp_path, LIVE_EVENT)} == _t("B79625")
    keys = [(c["ticker"], c["end_period_ts"]) for c in _candles_file(tmp_path, LIVE_EVENT)]
    assert len(keys) == len(set(keys))
    assert store.state(LIVE_EVENT, band=0, period=1).complete


def test_cli_a_legacy_event_exits_9_and_reselect_clears_it(tmp_path: Path, capsys) -> None:
    root = tmp_path / "root"
    v = Venue(live={CLI_EVENT: live_ladder(CLI_EVENT)})
    assert cli(tmp_path, v, "--all-rungs") == script.EXIT_OK
    _make_legacy(root, CLI_EVENT)
    capsys.readouterr()
    # THE STARTUP CHECK: a LEGACY file under the TRAIN root refuses the run, asking nothing
    n = len(v.urls)
    assert cli(tmp_path, v) == script.EXIT_REFUSED and len(v.urls) == n
    out = capsys.readouterr().out
    assert "REFUSED: 1 markets files under the TRAIN root are LEGACY" in out
    assert "--reselect" in out and "nothing asked" in out
    # the plan still reports it (read-only), and says a run would refuse
    assert cli(tmp_path, v, "--plan") == script.EXIT_OK
    out = capsys.readouterr().out
    assert "legacy=1" in out and "PLAN startup-check: a run would refuse (exit 2)" in out
    assert cli(tmp_path, v, "--reselect") == script.EXIT_OK  # the remedy passes through
    assert " reselected=1 " in capsys.readouterr().out
    assert cli(tmp_path, v) == script.EXIT_OK
    assert "PLAN startup-check: ok" in (cli(tmp_path, v, "--plan"), capsys.readouterr().out)[1]


def test_a_legacy_event_in_a_holdout_root_still_exits_9(tmp_path: Path, capsys) -> None:
    """The startup check refuses LEGACY under the TRAIN root only; a legacy HOLDOUT event is
    reported per event (exit 9) as before."""
    hold = tmp_path / "hold"
    r = small_router(tmp_path)
    seed_prior(r.train.root, "KXBTC-26OCT2400")
    day = "2026-10-24"
    ev = "KXBTC-26OCT2400"
    v = Venue(live={ev: live_ladder(ev)})
    now = cb.event_close_utc(ev) + cb.DEFAULT_MARGIN
    assert split_cli(tmp_path, v, day, day, "--rungs-band", "1", now=now) == script.EXIT_OK
    _make_legacy(hold, ev)
    capsys.readouterr()
    assert split_cli(tmp_path, v, day, day, "--rungs-band", "1", now=now) == script.EXIT_LEGACY
    assert f"LEGACY_SELECTION event={ev}" in capsys.readouterr().out


# ── the candle range cap ───────────────────────────────────────────────────────────────────

WEEK_START = 1729800000


def test_a_range_over_5000_periods_is_split_like_the_probes_week() -> None:
    """The 2026-10-28 probe: period 1 over 10140 minutes answered HTTP 400 ("requested time
    range with candlesticks: 10140.000000, max candlesticks: 5000"); period 60 answered 200."""
    end = WEEK_START + 10140 * 60
    w = cb.candle_windows(WEEK_START, end, 1)
    assert [(hi - lo) // 60 for lo, hi in w] == [5000, 5000, 140]
    assert w[0][0] == WEEK_START and w[-1][1] == end
    assert all(a[1] == b[0] for a, b in zip(w, w[1:], strict=False))  # consecutive
    assert cb.candle_windows(WEEK_START, end, 60) == [(WEEK_START, end)]
    life = WEEK_START + 25 * 3600  # an event's own 25 h window: 1500 periods, one request
    assert cb.candle_windows(WEEK_START, life, 1) == [(WEEK_START, life)]
    exact = WEEK_START + cb.CANDLE_RANGE_MAX * 60
    assert cb.candle_windows(WEEK_START, exact, 1) == [(WEEK_START, exact)]
    # the guard refuses the probe's 400 before any I/O; exactly 5000 passes
    v = Venue()
    with pytest.raises(cb.ForbiddenRequest):
        client(v).get(cb.candles_url(cb.HISTORICAL, T, start_ts=WEEK_START, end_ts=end, period=1))
    assert v.urls == []
    ok = cb.candles_url(cb.HISTORICAL, T, start_ts=WEEK_START, end_ts=exact, period=1)
    assert cb.guard_url(ok) == ok


def _week_ladder() -> list[dict]:
    ladder = hist_ladder()
    for m in ladder:  # opened 7 d 7 h before its close: 10500 minutes
        m["open_time"] = "2026-07-08T14:00:00Z"
    return ladder


def test_an_event_window_over_the_cap_is_pulled_in_consecutive_requests(tmp_path: Path) -> None:
    v = Venue(hist={HIST_EVENT: _week_ladder()})
    # the prior is the event closing at the listed open (2026-07-08T14:00Z = 10:00 EDT)
    seed_prior(tmp_path, HIST_EVENT, "64936.59", prior="KXBTC-26JUL0810")
    res = run(v, tmp_path, [HIST_EVENT], band=0, seed=False)
    assert res.completed == 1
    assert v.kinds() == ["live-listing", "hist-listing"] + ["hist-candles"] * 3
    qs = [dict(parse_qsl(urlsplit(u).query)) for u in v.urls[2:]]
    spans = [(int(q["end_ts"]) - int(q["start_ts"])) // 60 for q in qs]
    assert spans == [5000, 5000, 500] and qs[0]["end_ts"] == qs[1]["start_ts"]
    # each window answered the same candles: one row per end time
    n = len(_FIX["archive_candles"]["candlesticks"])
    rows = [r for r in _markets_file(tmp_path, HIST_EVENT) if r["candles_pulled"]]
    assert [r["candle_count"] for r in rows] == [n] and len(
        _candles_file(tmp_path, HIST_EVENT)
    ) == n


def test_two_different_candles_at_one_end_time_across_windows_are_drift(tmp_path: Path) -> None:
    other = copy.deepcopy(_FIX["archive_candles"])
    other["candlesticks"][0]["volume"] = "999.00"
    v = Venue(hist={HIST_EVENT: _week_ladder()})
    v.script = [None, None, None, _Resp(200, other)]  # listings, window 1, then window 2
    res = run(v, tmp_path, [HIST_EVENT], band=0)
    assert [o.outcome for o in res.failures] == [cb.OUT_DRIFT]
    assert not cb.BackfillStore(tmp_path).markets_path(HIST_EVENT).exists()


# ── chunks ─────────────────────────────────────────────────────────────────────────────────


def test_chunks_are_consecutive_slices_newest_first() -> None:
    now = datetime(2026, 10, 27, 12, tzinfo=UTC)
    kw = {"start": date(2026, 10, 1), "end": date(2026, 10, 16), "now": now, "chunk_days": 7}
    new = cb.chunks_in_range(["KXBTC"], **kw)
    assert [(c.start.day, c.end.day) for c in new] == [(15, 16), (8, 14), (1, 7)]
    assert new[0].events[0] == "KXBTC-26OCT1623" and new[0].events[-1] == "KXBTC-26OCT1500"
    old = cb.chunks_in_range(["KXBTC"], order="oldest", **kw)
    assert [(c.start.day, c.end.day) for c in old] == [(1, 7), (8, 14), (15, 16)]
    assert old[0].events[0] == "KXBTC-26OCT0100"
    flat = [e for c in new for e in c.events]
    assert flat == cb.events_in_range(["KXBTC"], start=kw["start"], end=kw["end"], now=now)
    with pytest.raises(ValueError):
        cb.chunks_in_range(["KXBTC"], **{**kw, "chunk_days": 0})


def test_cli_logs_each_chunk_and_a_capped_run_resumes(tmp_path: Path, capsys) -> None:
    now = datetime(2026, 10, 27, 4, 31, tzinfo=UTC)  # hour 00 of Oct 27 is past its margin
    events = [f"KXBTC-26OCT26{h:02d}" for h in range(24)] + ["KXBTC-26OCT2700"]
    v = Venue(live={e: live_ladder(e) for e in events})
    root = tmp_path / "root"
    seed_prior(root, "KXBTC-26OCT2600")
    seed_prior(root, "KXBTC-26OCT2617")  # its prior is 26OCT2516, outside the run

    def main(*extra: str) -> int:
        clock = Clock()
        argv = ["--start", "2026-10-26", "--end", "2026-10-27", "--series", "KXBTC",
                *_root_args(root), "--own-trip-file", str(tmp_path / "trip"),
                "--peer-trip-file", str(tmp_path / "capture"), "--skip-recorder-check",
                "--chunk-days", "1", "--rungs-band", "1", *extra]  # fmt: skip
        return script.main(argv, now=now, client_factory=lambda: v, clock=clock.now,
                           sleep=clock.sleep)  # fmt: skip

    assert main("--max-requests", "40") == script.EXIT_CAP
    out = capsys.readouterr().out
    lines = [ln for ln in out.splitlines() if " CHUNK " in ln]
    assert lines == ["crypto-backfill CHUNK 2026-10-27..2026-10-27 complete=1/1",
                     "crypto-backfill CHUNK 2026-10-26..2026-10-26 complete=7/24"]  # fmt: skip
    assert main("--plan") == script.EXIT_OK
    out = capsys.readouterr().out
    assert "PLAN CHUNK 2026-10-27..2026-10-27 events=1 complete=1 new=0" in out
    assert "PLAN CHUNK 2026-10-26..2026-10-26 events=24 complete=7 new=17" in out
    assert main() == script.EXIT_OK
    lines = [ln for ln in capsys.readouterr().out.splitlines() if " CHUNK " in ln]
    assert lines == ["crypto-backfill CHUNK 2026-10-27..2026-10-27 complete=1/1",
                     "crypto-backfill CHUNK 2026-10-26..2026-10-26 complete=24/24"]  # fmt: skip
    listed = [dict(parse_qsl(urlsplit(u).query))["event_ticker"] for u in v.urls
              if not urlsplit(u).path.endswith("/candlesticks")]  # fmt: skip
    # every event listed once over both runs
    again = {e: n for e, n in Counter(listed).items() if n != 1}
    # (26OCT2617's prior is stored, so the capped run stopped on 26OCT2616's own reserve
    # before listing it: a prior listed and then left unprocessed would be listed twice)
    assert set(listed) == set(events) and again == {}


# ── the hunt's TRAIN / HOLDOUT split (e2's plan §9.2) ──────────────────────────────────────
#
# A small split: TRAIN 2026-10-01..10-23, HOLDOUT 2026-10-24..10-26 with 10-25 EXCLUDED,
# FORWARD from 2026-10-27. Roots: <tmp>/train and <tmp>/hold.

from sibyl.research import hunt_crypto_split as hcs  # noqa: E402

TRAIN_EV = "KXBTC-26OCT2317"
HOLD_EV = "KXBTC-26OCT2417"
EXCL_EV = "KXBTC-26OCT2517"
HOLD_EV2 = "KXBTC-26OCT2617"
SPLIT_NOW = datetime(2026, 10, 27, 12, tzinfo=UTC)


def small_split(base: Path) -> Path:
    return write_split(base, train_root="train", holdout_root="hold", train_start="2026-10-01",
                       train_end="2026-10-23", holdout_start="2026-10-24",
                       holdout_end="2026-10-26", forward_start="2026-10-27",
                       excluded=("2026-10-25",))  # fmt: skip


def small_router(base: Path) -> cb.Router:
    return cb.open_router(hcs.load_crypto_split(small_split(base)), base)


def split_cli(base: Path, venue: Venue | None, start: str, end: str, *extra: str,
              now: datetime = SPLIT_NOW, built: list | None = None,
              split: Path | None = None) -> int:  # fmt: skip
    def factory() -> Venue:
        if venue is None:
            raise AssertionError("no client may be built")
        if built is not None:
            built.append(1)
        return venue

    clock = Clock()
    argv = ["--start", start, "--end", end, "--series", "KXBTC", "--data-base", str(base),
            "--split", str(split or small_split(base)), "--peer-trip-file",
            str(base / "capture"), "--skip-recorder-check", *PER_EVENT, *extra]  # fmt: skip
    return script.main(argv, now=now, client_factory=factory, clock=clock.now,
                       sleep=clock.sleep)  # fmt: skip


def _files(root: Path) -> set[str]:
    return (
        {p.relative_to(root).as_posix() for p in root.rglob("*.parquet")}
        if root.exists()
        else set()
    )


def test_the_router_routes_by_the_close_et_date(tmp_path: Path) -> None:
    r = small_router(tmp_path)
    assert r.kind("KXBTC-26OCT2323") == cb.ROUTE_TRAIN
    assert r.kind("KXBTC-26OCT2400") == cb.ROUTE_HOLDOUT  # 00:00 ET Oct 24 = 04:00Z
    assert r.kind("KXBTC-26OCT2500") == r.kind(EXCL_EV) == cb.ROUTE_EXCLUDED
    assert r.kind("KXBTC-26OCT2623") == cb.ROUTE_HOLDOUT
    assert r.kind("KXBTC-26OCT2700") == cb.ROUTE_FORWARD
    with pytest.raises(hcs.CryptoSplitError):
        r.kind("KXBTC-26SEP3023")
    assert r.store_for(TRAIN_EV) is r.train and r.store_for(HOLD_EV) is r.holdout
    assert r.store_for(EXCL_EV) is None and r.store_for("KXBTC-26SEP3023") is None
    assert r.log_for(TRAIN_EV) is r.train_log and r.log_for(HOLD_EV) is r.holdout_log
    assert r.log_for(EXCL_EV) is r.holdout_log
    assert r.train.root == tmp_path / "train" and r.holdout is not None
    assert r.holdout.root == tmp_path / "hold"


def test_a_range_over_train_holdout_and_the_excluded_day_routes_each_event(tmp_path: Path,
                                                                           capsys) -> None:  # fmt: skip
    events = [TRAIN_EV, HOLD_EV, EXCL_EV, HOLD_EV2]
    v = Venue(live={e: live_ladder(e) for e in events})
    rc = split_cli(tmp_path, v, "2026-10-23", "2026-10-26")
    out = capsys.readouterr().out
    assert rc == script.EXIT_OK, out
    train, hold = tmp_path / "train", tmp_path / "hold"
    assert _files(train) == {f"markets/KXBTC/{TRAIN_EV}.parquet",
                             f"candles/KXBTC/{TRAIN_EV}.parquet"}  # fmt: skip
    assert _files(hold) == {f"{k}/KXBTC/{e}.parquet" for k in ("markets", "candles")
                            for e in (HOLD_EV, HOLD_EV2)}  # fmt: skip
    # the excluded day: nothing stored anywhere, no candle asked, never listed as itself
    assert not [p for p in tmp_path.rglob("*26OCT25*")]
    assert not [u for u in v.urls if "26OCT25" in u and u.split("?")[0].endswith("/candlesticks")]
    asked = [dict(parse_qsl(urlsplit(u).query)).get("event_ticker") for u in v.urls]
    # an excluded-day event is listed ONLY as a prior (26OCT2617's: 26OCT2516, closing at its
    # open; 26OCT2600's: 26OCT2523), never for its own turn
    assert {e for e in asked if e and "26OCT25" in e} <= {"KXBTC-26OCT2516", "KXBTC-26OCT2523"}
    assert "excluded_day=24 " in out and "train_stored=1 holdout_stored=2 " in out
    assert "EXCLUDED-DAY date=2026-10-25 (the split's excluded holdout day" in out
    assert (train / "events.jsonl").exists() and (hold / "events.jsonl").exists()
    held = [json.loads(x) for x in (hold / "events.jsonl").read_text().splitlines()]
    assert held and all(cb.event_et_date(r["event"]) >= date(2026, 10, 24) for r in held)
    trained = [json.loads(x) for x in (train / "events.jsonl").read_text().splitlines()]
    assert trained and all(cb.event_et_date(r["event"]) <= date(2026, 10, 23) for r in trained)
    # one lock, under TRAIN (the holdout root holds data, its log and its manifest only)
    assert (train / "backfill.lock").exists() and not (hold / "backfill.lock").exists()
    # a range reaching forward_start is refused, asking nothing
    built: list = []
    assert split_cli(tmp_path, v, "2026-10-26", "2026-10-27", built=built) == script.EXIT_REFUSED
    assert built == [] and "forward_start 2026-10-27" in capsys.readouterr().out


@pytest.mark.parametrize(("start", "end", "ok"), [
    ("2026-10-01", "2026-10-26", True),  # train_start .. the last holdout day
    ("2026-09-30", "2026-10-01", False),  # the day before train_start
    ("2026-10-26", "2026-10-27", False),  # forward_start
    ("2026-10-27", "2026-10-27", False),
])  # fmt: skip
def test_the_script_refuses_dates_outside_the_split(tmp_path: Path, start: str, end: str,
                                                    ok: bool, capsys) -> None:  # fmt: skip
    built: list = []
    rc = split_cli(tmp_path, None, start, end, "--plan", built=built)
    out = capsys.readouterr().out
    assert (rc == script.EXIT_OK) is ok, out
    assert built == []
    if not ok:
        assert rc == script.EXIT_REFUSED and "nothing asked" in out
        assert ("train_start 2026-10-01" in out) or ("forward_start 2026-10-27" in out)


def test_the_plan_counts_per_root_and_asks_nothing(tmp_path: Path, capsys) -> None:
    rc = split_cli(tmp_path, None, "2026-10-23", "2026-10-26", "--plan")
    out = capsys.readouterr().out
    assert rc == script.EXIT_OK, out
    assert (
        "PLAN roots: train_events=24 holdout_events=48 excluded_day=24 (never asked) "
        "forward_start=2026-10-27 (refused)" in out
    )
    assert "train=24 holdout=48 excluded_day=24" in out  # the one 7-day chunk
    assert not (tmp_path / "hold").exists()


@pytest.mark.parametrize("broken", ["missing", "not-toml", "no-key", "overlap", "abs-root"])
def test_the_script_refuses_a_missing_or_broken_split_with_zero_requests(
    tmp_path: Path, broken: str, capsys
) -> None:
    split = {
        "missing": tmp_path / "absent.toml",
        "not-toml": tmp_path / "bad.toml",
        "no-key": write_split(tmp_path, name="nokey.toml", drop="holdout_end"),
        "overlap": write_split(tmp_path, name="overlap.toml", train_end="2027-01-01"),
        "abs-root": write_split(tmp_path, name="abs.toml", holdout_root="/abs/hold"),
    }[broken]
    if broken == "not-toml":
        split.write_text("train_start = [\n")
    built: list = []
    v = Venue(live={TRAIN_EV: live_ladder(TRAIN_EV)})
    for extra in ((), ("--plan",)):
        rc = split_cli(tmp_path, v, "2026-10-23", "2026-10-23", *extra, built=built,
                       split=split)  # fmt: skip
        assert rc == script.EXIT_REFUSED
    assert built == [] and v.urls == []
    assert "REFUSED: the split cannot be loaded" in capsys.readouterr().out
    assert not (tmp_path / "train").exists()


# ── the mis-route guard ────────────────────────────────────────────────────────────────────


def _rows(event: str) -> list[dict]:
    return [cb._market_row(m, event=event, source=cb.LIVE, fetched_at="x", verdict="ok",
                           value=None) for m in live_ladder(event)]  # fmt: skip


@pytest.mark.parametrize("write", ["write_markets", "write_candles"])
def test_the_store_refuses_a_misrouted_write_both_ways(tmp_path: Path, write: str) -> None:
    r = small_router(tmp_path)
    assert r.holdout is not None

    def put(store: cb.BackfillStore, event: str) -> None:
        getattr(store, write)(event, _rows(event) if write == "write_markets" else [])

    for store, event in ((r.train, HOLD_EV), (r.train, EXCL_EV), (r.train, "KXBTC-26OCT2700"),
                         (r.holdout, TRAIN_EV), (r.holdout, EXCL_EV),
                         (r.holdout, "KXBTC-26OCT2700"), (r.train, "KXBTC-26SEP3023")):  # fmt: skip
        with pytest.raises(cb.MisroutedWrite):
            put(store, event)
    assert _files(tmp_path / "train") == set() and _files(tmp_path / "hold") == set()
    assert r.train.writes == r.holdout.writes == 0
    put(r.train, TRAIN_EV)  # the controls: the routed writes land
    put(r.holdout, HOLD_EV)
    assert r.train.writes == r.holdout.writes == 1


def test_a_deliberately_misrouted_event_raises_and_writes_nothing(tmp_path: Path) -> None:
    r = small_router(tmp_path)
    v = Venue(live={HOLD_EV: live_ladder(HOLD_EV)})
    with pytest.raises(cb.MisroutedWrite):
        cb.process_event(client(v), r.train, HOLD_EV, cb.EventState(None), band=None, period=1)
    assert _files(tmp_path / "train") == set()


def test_a_split_store_needs_its_split_and_role(tmp_path: Path) -> None:
    s = hcs.load_crypto_split(small_split(tmp_path))
    with pytest.raises(ValueError):
        cb.BackfillStore(tmp_path, split=s)
    with pytest.raises(ValueError):
        cb.BackfillStore(tmp_path, role="holdout")
    with pytest.raises(ValueError):
        cb.BackfillStore(tmp_path, split=s, role="forward")
    t = cb.BackfillStore(tmp_path / "a", split=s, role="train")
    with pytest.raises(ValueError):  # one root for both is refused
        cb.Router(t, cb.EventsLog(tmp_path / "a/e"), split=s,
                  holdout=cb.BackfillStore(tmp_path / "a", split=s, role="holdout"),
                  holdout_log=cb.EventsLog(tmp_path / "b/e"))  # fmt: skip


# ── the prior anchor across roots ──────────────────────────────────────────────────────────


def test_a_holdout_events_prior_is_read_from_the_train_root(tmp_path: Path) -> None:
    """KXBTC-26OCT2400's 1 h prior is 26OCT2323 (TRAIN): read there, zero listing GETs."""
    r = small_router(tmp_path)
    ev = "KXBTC-26OCT2400"
    seed_prior(r.train.root, ev)
    v = Venue(live={ev: live_ladder(ev)})
    res = cb.backfill([ev], client=client(v), router=r, band=1)
    assert res.stored_by_root == Counter({cb.ROUTE_HOLDOUT: 1})
    assert v.kinds() == ["live-listing"] + ["live-candles"] * 3
    rows = pq.read_table(r.holdout.markets_path(ev)).to_pylist()
    assert {x["anchor_event"] for x in rows} == {"KXBTC-26OCT2323"}


def test_an_excluded_day_prior_is_listed_never_read_from_a_store(tmp_path: Path) -> None:
    """KXBTC-26OCT2600's prior is 26OCT2523 (EXCLUDED): a ladder planted under either root
    is NOT read; it is listed (an in-process read)."""
    r = small_router(tmp_path)
    ev, prior = "KXBTC-26OCT2600", "KXBTC-26OCT2523"
    for root in (r.train.root, tmp_path / "hold"):
        cb.BackfillStore(root).write_markets(prior, _rows(prior))  # planted, unguarded
    v = Venue(live={ev: live_ladder(ev), prior: live_ladder(prior)})
    res = cb.backfill([ev], client=client(v), router=r, band=1)
    assert res.stored_by_root == Counter({cb.ROUTE_HOLDOUT: 1})
    assert v.kinds()[:2] == ["live-listing", "live-listing"]
    assert dict(parse_qsl(urlsplit(v.urls[1]).query))["event_ticker"] == prior


# ── NO LEAK ────────────────────────────────────────────────────────────────────────────────

SENT_VALUE = "424242.42"
SENT_RUNG = "B424242"
SENT_CANDLE = "0.4242"


def _sentinel_ladder(event: str, kind: str) -> list[dict]:
    ladder = live_ladder(event)
    for m in ladder:
        m["expiration_value"] = SENT_VALUE
        if m["result"] == "yes":  # the YES rung's ticker carries a sentinel strike
            m["ticker"] = f"{event}-{SENT_RUNG}"
    if kind == "anomaly":  # two YES rungs: stored, logged as anomalous
        ladder[1]["result"] = "yes"
    if kind == "value_drift":  # markets disagree on the scalar: drift naming both values
        ladder[0]["expiration_value"] = "424243.43"
    return ladder


def _sentinel_venue(event: str, kind: str) -> Venue:
    candles = copy.deepcopy(_FIX["live_candles"])
    if kind == "candle_drift":  # a float where a decimal string belongs: drift naming it
        candles["candlesticks"][0]["yes_bid"]["close_dollars"] = float(SENT_CANDLE)
    status = {"/candlesticks": 429} if kind == "rate_limited" else None
    return Venue(live={event: _sentinel_ladder(event, kind)}, live_candles=candles,
                 status=status)  # fmt: skip


KIND_SENTINELS = {
    "anomaly": ("settled yes",),  # the partition detail (counts of YES rungs)
    "value_drift": (SENT_VALUE, "424243.43"),
    "candle_drift": (SENT_CANDLE, SENT_RUNG),
    "rate_limited": (SENT_RUNG,),  # the 429 line's path names the rung
}


@pytest.mark.parametrize("kind", sorted(KIND_SENTINELS))
@pytest.mark.parametrize("where", ["holdout", "train"])
def test_no_outcome_of_a_holdout_event_reaches_any_log(tmp_path: Path, kind: str, where: str,
                                                       capfd) -> None:  # fmt: skip
    """The holdout event's detail never leaves the process; the SAME event TRAIN-dated shows
    it where it always did (the must-survive control: the sentinels are reachable)."""
    event = HOLD_EV if where == "holdout" else TRAIN_EV
    r = small_router(tmp_path)
    store = r.holdout if where == "holdout" else r.train
    assert store is not None
    # the band sits on the fixture's YES rung; the prior in the root its date routes to
    prior_store = r.store_for(cb.expected_prior(event))
    assert prior_store is not None
    seed_prior(prior_store.root, event, "80404.83")
    day = cb.event_et_date(event).isoformat()
    now = cb.event_close_utc(event) + cb.DEFAULT_MARGIN
    rc = split_cli(tmp_path, _sentinel_venue(event, kind), day, day, "--rungs-band", "1",
                   now=now)  # fmt: skip
    expected = {
        "anomaly": script.EXIT_FAILED,
        "value_drift": script.EXIT_FAILED,
        "candle_drift": script.EXIT_FAILED,
        "rate_limited": script.EXIT_RATE_LIMITED,
    }
    assert rc == expected[kind]
    cap = capfd.readouterr()
    logs = "".join(p.read_text() for p in tmp_path.rglob("events.jsonl"))
    seen = cap.out + cap.err + logs
    assert event in cap.out  # the ticker itself is allowed
    if where == "train":
        for s in KIND_SENTINELS[kind]:
            assert s in seen, (s, seen)
    else:
        for s in {*KIND_SENTINELS[kind], SENT_VALUE, SENT_CANDLE, SENT_RUNG}:
            assert s not in seen, (s, seen)
        assert cb.WITHHELD in seen or kind == "rate_limited"
        assert "80404.83" not in seen  # the anchor value
        if kind == "rate_limited":
            assert f"{event}-*" in cap.out  # the 429 line names the event, cut at the rung


@pytest.mark.parametrize("why", [cb.PRIOR_NOT_LISTED, cb.PRIOR_CLOSE_MISMATCH])
@pytest.mark.parametrize("where", ["holdout", "train"])
def test_a_no_anchor_reason_is_logged_for_train_and_withheld_for_holdout(
    tmp_path: Path, where: str, why: str, capsys
) -> None:
    event = HOLD_EV if where == "holdout" else TRAIN_EV
    prior = cb.expected_prior(event)
    live = {event: live_ladder(event)}
    if why == cb.PRIOR_CLOSE_MISMATCH:
        live[prior] = _prior_ladder("80404.83", prior)
        for m in live[prior]:
            m["close_time"] = "2020-01-01T00:00:00Z"
    day = cb.event_et_date(event).isoformat()
    now = cb.event_close_utc(event) + cb.DEFAULT_MARGIN
    assert split_cli(tmp_path, Venue(live=live), day, day, now=now) == script.EXIT_OK
    out = capsys.readouterr().out
    root = tmp_path / ("hold" if where == "holdout" else "train")
    rows = [json.loads(x) for x in (root / "events.jsonl").read_text().splitlines()]
    mine = [r for r in rows if r["event"] == event]
    assert [r["outcome"] for r in mine] == [cb.OUT_NO_ANCHOR]
    seen = out + "".join(p.read_text() for p in tmp_path.rglob("events.jsonl"))
    if where == "train":
        assert mine[0]["reason"].startswith(why) and why in out
    else:
        assert mine[0]["reason"] == cb.WITHHELD and why not in seen


def test_a_withheld_result_keeps_only_the_kind_and_counts() -> None:
    res = cb.EventResult("E", cb.OUT_DRIFT, f"values {SENT_VALUE}", 3, 4, "why")
    w = res.withheld()
    assert (w.event, w.outcome, w.candles_pulled, w.rungs_skipped) == ("E", cb.OUT_DRIFT, 3, 4)
    assert w.reason == w.no_anchor == cb.WITHHELD
    assert cb.EventResult("E", "complete").withheld().reason == ""


# ── the manifest ───────────────────────────────────────────────────────────────────────────


def test_the_manifest_lists_every_holdout_file_and_is_rewritten(tmp_path: Path,
                                                                capsys) -> None:  # fmt: skip
    import hashlib

    hold = tmp_path / "hold"
    v = Venue(live={e: live_ladder(e) for e in (TRAIN_EV, HOLD_EV, HOLD_EV2)})
    assert split_cli(tmp_path, v, "2026-10-23", "2026-10-23") == script.EXIT_OK
    out = capsys.readouterr().out
    assert not hold.exists() and "MANIFEST" not in out  # no holdout write: no manifest
    assert split_cli(tmp_path, v, "2026-10-24", "2026-10-24") == script.EXIT_OK
    out = capsys.readouterr().out
    text = (hold / "MANIFEST.jsonl").read_text()
    sha = hashlib.sha256(text.encode()).hexdigest()
    assert f"MANIFEST {hold / 'MANIFEST.jsonl'} files=2 sha256={sha}" in out
    entries = hcs.parse_manifest(text)
    assert [e.path for e in entries] == [f"candles/KXBTC/{HOLD_EV}.parquet",
                                         f"markets/KXBTC/{HOLD_EV}.parquet"]  # fmt: skip
    for e in entries:
        assert not Path(e.path).is_absolute()
        assert e.sha256 == hashlib.sha256((hold / e.path).read_bytes()).hexdigest()
        assert e.event_ticker == HOLD_EV and e.close_ts == "2026-10-24T21:00:00Z"
    assert text == "".join(hcs.manifest_line(e.path, (hold / e.path).read_bytes(),
                                             e.event_ticker, e.close_ts) + "\n"
                           for e in entries)  # fmt: skip
    for word in ("result", "expiration", "settlement", "anchor", "yes"):
        assert word not in text
    # a stray temp file, the lock and the log are never listed
    (hold / "markets" / "KXBTC" / ".x.parquet.123.tmp").write_bytes(b"t")
    # a second run that writes under the holdout rewrites it
    assert split_cli(tmp_path, v, "2026-10-26", "2026-10-26") == script.EXIT_OK
    capsys.readouterr()
    paths = [e.path for e in hcs.parse_manifest((hold / "MANIFEST.jsonl").read_text())]
    assert paths == sorted(paths) and len(paths) == 4
    assert f"markets/KXBTC/{HOLD_EV2}.parquet" in paths
    assert not [p for p in hold.iterdir() if p.name.startswith(".MANIFEST")]  # atomic
    # a re-run that writes nothing regenerates it to the same bytes (a pure function of the
    # root), prints it for the window record, and never says it was stale
    before = (hold / "MANIFEST.jsonl").read_bytes()
    assert split_cli(tmp_path, v, "2026-10-26", "2026-10-26") == script.EXIT_OK
    out = capsys.readouterr().out
    sha = hashlib.sha256(before).hexdigest()
    assert f"MANIFEST {hold / 'MANIFEST.jsonl'} files=4 sha256={sha}" in out
    assert "stale or missing" not in out
    assert (hold / "MANIFEST.jsonl").read_bytes() == before


def test_only_the_holdout_store_has_a_manifest(tmp_path: Path) -> None:
    r = small_router(tmp_path)
    with pytest.raises(ValueError):
        cb.write_manifest(r.train)
    with pytest.raises(ValueError):
        cb.write_manifest(cb.BackfillStore(tmp_path))
    assert r.holdout is not None
    path, sha, n = cb.write_manifest(r.holdout)  # an empty root: an empty manifest
    assert (path.read_text(), n) == ("", 0)


def test_an_unexpected_crash_prints_frames_never_its_message(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Plan §9.2: no holdout outcome in any log. An exception message can carry a value from
    the event being processed, so the entry point prints the type and frames only."""

    # built at runtime: a traceback frame shows SOURCE lines, so a literal in the raise would
    # appear there; a real leak would be a runtime value, which the frames never show
    value, rung = "4242" + "42.42", "B999" + "777"

    def boom(*_a: object, **_k: object) -> int:
        raise ValueError(f"expiration_value {value} on KXBTC-26OCT0317-{rung}")

    monkeypatch.setattr(script, "main", boom)
    assert script.cli() == script.EXIT_BROKEN
    err = capsys.readouterr().err
    assert "CRASH ValueError: message withheld" in err and "boom" in err  # the frame is named
    assert "424242.42" not in err and "B999777" not in err


# ── review 2738: the manifest is always regenerated ────────────────────────────────────────


def _manifest_oracle(hold: Path) -> str:
    """The manifest the holdout root's files call for, computed here from the files alone."""
    lines = []
    for sub in ("markets", "candles"):
        base = hold / sub
        for p in base.rglob("*.parquet") if base.is_dir() else ():
            if not p.name.startswith("."):
                rel = p.relative_to(hold).as_posix()
                lines.append((rel, hcs.manifest_line(rel, p.read_bytes(), p.stem,
                                                     cb.close_ts_iso(p.stem))))  # fmt: skip
    return "".join(line + "\n" for _, line in sorted(lines))


def _tree(base: Path, *, skip: tuple[str, ...] = ()) -> dict[str, bytes]:
    return {p.relative_to(base).as_posix(): p.read_bytes() for p in base.rglob("*")
            if p.is_file() and p.name not in skip}  # fmt: skip


HOLD_PRIOR2 = "KXBTC-26OCT2516"  # HOLD_EV2's prior: an EXCLUDED-day event, listed


def test_reviewer_probe_a_crash_after_one_holdout_event_leaves_a_correct_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """The reviewer's probe on 871203662: a run hits OSError after storing one holdout event;
    the rerun exited 0 and MANIFEST.jsonl did not exist. Now the crashed run leaves a manifest
    listing that event's files, and a rerun that writes nothing repairs a missing one."""
    hold = tmp_path / "hold"
    v = Venue(live={e: live_ladder(e) for e in (HOLD_EV, HOLD_EV2)})
    real = cb.BackfillStore.write_candles

    def boom(self: cb.BackfillStore, event: str, rows: list) -> None:
        if event == HOLD_EV2:
            raise OSError("disk full")
        real(self, event, rows)

    monkeypatch.setattr(cb.BackfillStore, "write_candles", boom)
    rc = split_cli(tmp_path, v, "2026-10-24", "2026-10-26", "--order", "oldest")
    monkeypatch.setattr(cb.BackfillStore, "write_candles", real)
    out = capsys.readouterr().out
    assert rc == script.EXIT_BROKEN and "BROKEN: a store write failed" in out
    text = (hold / "MANIFEST.jsonl").read_text()
    assert text == _manifest_oracle(hold)
    assert [e.path for e in hcs.parse_manifest(text)] == [
        f"candles/KXBTC/{HOLD_EV}.parquet", f"markets/KXBTC/{HOLD_EV}.parquet"]  # fmt: skip
    # the old code's leftover: the files, no manifest; a rerun that writes nothing repairs it
    (hold / "MANIFEST.jsonl").unlink()
    n = len(v.urls)
    assert split_cli(tmp_path, v, "2026-10-24", "2026-10-24") == script.EXIT_OK
    assert len(v.urls) == n  # nothing asked, nothing written: writes == 0
    assert (hold / "MANIFEST.jsonl").read_text() == text
    assert "(regenerated at start: the manifest was stale or missing)" in capsys.readouterr().out


def _fail_on(monkeypatch: pytest.MonkeyPatch, method: str, event: str, exc: Exception) -> None:
    real = getattr(cb.BackfillStore, method)

    def wrapped(self: cb.BackfillStore, ev: str, rows: list) -> None:
        if ev == event:
            raise exc
        real(self, ev, rows)

    monkeypatch.setattr(cb.BackfillStore, method, wrapped)


@pytest.mark.parametrize("exit_kind", ["ok", "broken", "rate_limited", "cap", "drift", "legacy",
                                       "tripwire", "exception"])  # fmt: skip
def test_every_exit_leaves_the_manifest_a_function_of_the_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exit_kind: str, capsys
) -> None:
    """OK, BROKEN, rate-limited, cap, drift, legacy, tripwire and an unexpected exception: the
    manifest on disk afterwards is exactly what the holdout root's files call for, and the
    run's own exit is kept. The broken and exception cases leave a NEW holdout file mid-run
    (the candles written, the markets write killed): only the END regeneration can list it."""
    hold = tmp_path / "hold"
    assert split_cli(tmp_path, Venue(live={HOLD_EV: live_ladder(HOLD_EV)}), "2026-10-24",
                     "2026-10-24") == script.EXIT_OK  # fmt: skip
    (hold / "MANIFEST.jsonl").write_text("stale\n")
    candles = copy.deepcopy(_FIX["live_candles"])
    if exit_kind == "drift":
        candles["candlesticks"][0]["yes_bid"]["close_dollars"] = 0.42
    v = Venue(live={HOLD_EV2: live_ladder(HOLD_EV2),
                    HOLD_PRIOR2: _prior_ladder("80404.83", HOLD_PRIOR2)},
              live_candles=candles,
              status={"/candlesticks": 429} if exit_kind == "rate_limited" else None)  # fmt: skip
    day, extra = "2026-10-26", ["--rungs-band", "1"]
    if exit_kind == "cap":
        extra += ["--max-requests", "1"]
    if exit_kind == "legacy":
        _make_legacy(hold, HOLD_EV)
        day = "2026-10-24"
    if exit_kind == "tripwire":
        (tmp_path / "train").mkdir(exist_ok=True)
        (tmp_path / "train" / script.TRIP_FILE_NAME).write_text("x\n")
    if exit_kind == "broken":
        _fail_on(monkeypatch, "write_markets", HOLD_EV2, OSError("killed"))
    if exit_kind == "exception":
        _fail_on(monkeypatch, "write_markets", HOLD_EV2, RuntimeError("unexpected"))
    want = {"ok": script.EXIT_OK, "broken": script.EXIT_BROKEN, "drift": script.EXIT_FAILED,
            "rate_limited": script.EXIT_RATE_LIMITED, "cap": script.EXIT_CAP,
            "legacy": script.EXIT_LEGACY, "tripwire": script.EXIT_TRIPWIRE}  # fmt: skip
    if exit_kind == "exception":
        with pytest.raises(RuntimeError, match="unexpected"):
            split_cli(tmp_path, v, day, day, *extra)
    else:
        assert split_cli(tmp_path, v, day, day, *extra) == want[exit_kind]
    monkeypatch.undo()
    text = (hold / "MANIFEST.jsonl").read_text()
    assert text == _manifest_oracle(hold)
    if exit_kind in ("broken", "exception", "ok"):
        assert f"candles/KXBTC/{HOLD_EV2}.parquet" in text  # written mid-run, listed at the end
    out = capsys.readouterr().out
    assert out.rstrip().splitlines()[-1].startswith("crypto-backfill MANIFEST ")


def test_the_manifest_is_regenerated_before_the_first_get(tmp_path: Path, capsys) -> None:
    """A stale manifest left by an older broken run is repaired at the START of a run, before
    anything reads the holdout store (the first GET sees the repaired bytes)."""
    hold = tmp_path / "hold"
    assert split_cli(tmp_path, Venue(live={HOLD_EV: live_ladder(HOLD_EV)}), "2026-10-24",
                     "2026-10-24") == script.EXIT_OK  # fmt: skip
    want = _manifest_oracle(hold)
    (hold / "MANIFEST.jsonl").write_text("stale\n")
    seen: list[str] = []

    class Watching(Venue):
        def get(self, url: str) -> _Resp:
            if not seen:
                seen.append((hold / "MANIFEST.jsonl").read_text())
            return super().get(url)

    v = Watching(live={HOLD_EV2: live_ladder(HOLD_EV2)})
    assert split_cli(tmp_path, v, "2026-10-26", "2026-10-26") == script.EXIT_OK
    assert seen == [want]
    assert "(regenerated at start: the manifest was stale or missing)" in capsys.readouterr().out


def test_an_empty_holdout_root_gets_an_empty_manifest_a_missing_one_none(tmp_path: Path) -> None:
    v = Venue(live={TRAIN_EV: live_ladder(TRAIN_EV)})
    assert split_cli(tmp_path / "a", v, "2026-10-23", "2026-10-23") == script.EXIT_OK
    assert not (tmp_path / "a" / "hold").exists()  # missing: none, and no directory made
    (tmp_path / "b" / "hold").mkdir(parents=True)
    assert split_cli(tmp_path / "b", v, "2026-10-23", "2026-10-23") == script.EXIT_OK
    assert (tmp_path / "b" / "hold" / "MANIFEST.jsonl").read_text() == ""
    r = small_router(tmp_path / "c")
    assert r.holdout is not None and cb.regenerate_manifest(r.holdout) is None
    assert not (tmp_path / "c" / "hold").exists()


def _rebuild(base: Path, split: Path) -> int:
    def factory() -> Venue:
        raise AssertionError("--rebuild-manifest builds no client")

    def show(unit: str) -> dict[str, str]:
        raise AssertionError("--rebuild-manifest reads no unit")

    return script.main(["--rebuild-manifest", "--data-base", str(base), "--split", str(split)],
                       client_factory=factory, systemctl_show=show)  # fmt: skip


def test_rebuild_manifest_rescans_asks_nothing_and_touches_nothing_else(tmp_path: Path,
                                                                       capsys) -> None:  # fmt: skip
    import hashlib

    import pyarrow as pa

    hold = tmp_path / "hold"
    assert split_cli(tmp_path, Venue(live={HOLD_EV: live_ladder(HOLD_EV)}), "2026-10-24",
                     "2026-10-24") == script.EXIT_OK  # fmt: skip
    split = tmp_path / "split.toml"
    old = (hold / "MANIFEST.jsonl").read_bytes()
    # a holdout file changed behind the writer's back
    p = hold / "markets" / "KXBTC" / f"{HOLD_EV}.parquet"
    rows = pq.read_table(p).to_pylist()
    rows[0]["fetched_at"] = "tampered"
    pq.write_table(pa.Table.from_pylist(rows, schema=cb.MARKET_SCHEMA), p)
    before = _tree(tmp_path, skip=("MANIFEST.jsonl",))
    capsys.readouterr()
    assert _rebuild(tmp_path, split) == script.EXIT_OK
    new = (hold / "MANIFEST.jsonl").read_bytes()
    assert new != old and new.decode() == _manifest_oracle(hold)
    sha = hashlib.sha256(new).hexdigest()
    assert (f"MANIFEST {hold / 'MANIFEST.jsonl'} files=2 sha256={sha} (rebuilt; rewritten; "
            f"nothing asked)") in capsys.readouterr().out  # fmt: skip
    assert _tree(tmp_path, skip=("MANIFEST.jsonl",)) == before  # nothing else touched
    # a missing holdout root: no manifest, nothing created
    fresh = tmp_path / "fresh"
    fresh_split = small_split(fresh)
    assert _rebuild(fresh, fresh_split) == script.EXIT_OK
    assert sorted(p.name for p in fresh.iterdir()) == ["split.toml"]
    assert "no holdout root" in capsys.readouterr().out


def test_a_failed_regeneration_never_masks_the_runs_own_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    hold = tmp_path / "hold"
    # at the START (a non-event parquet under the holdout root): BROKEN, nothing asked
    (hold / "markets" / "KXBTC").mkdir(parents=True)
    (hold / "markets" / "KXBTC" / "stray.parquet").write_bytes(b"x")
    built: list = []
    v = Venue(live={TRAIN_EV: live_ladder(TRAIN_EV)})
    assert split_cli(tmp_path, v, "2026-10-23", "2026-10-23", built=built) == script.EXIT_BROKEN
    assert built == [] and v.urls == []
    assert "manifest was not regenerated (start)" in capsys.readouterr().out
    (hold / "markets" / "KXBTC" / "stray.parquet").unlink()
    # at the END: an OK run becomes BROKEN, any other exit is kept
    real = cb.regenerate_manifest
    calls: list[int] = []

    def flaky(store: cb.BackfillStore) -> cb.ManifestState | None:
        calls.append(1)
        if len(calls) % 2 == 0:
            raise OSError("disk gone at the end")
        return real(store)

    monkeypatch.setattr(cb, "regenerate_manifest", flaky)
    assert split_cli(tmp_path, v, "2026-10-23", "2026-10-23") == script.EXIT_BROKEN
    assert "manifest was not regenerated (end): disk gone" in capsys.readouterr().out
    bad = copy.deepcopy(_FIX["live_candles"])
    bad["candlesticks"][0]["yes_bid"]["close_dollars"] = 0.42
    drift = Venue(live={HOLD_EV: live_ladder(HOLD_EV)}, live_candles=bad)
    seed_prior(tmp_path / "train", HOLD_EV)
    assert split_cli(tmp_path, drift, "2026-10-24", "2026-10-24", "--rungs-band",
                     "1") == script.EXIT_FAILED  # fmt: skip
    # an unexpected error type in the regeneration: reported by type only, the exit kept
    calls.clear()

    def odd(store: cb.BackfillStore) -> cb.ManifestState | None:
        calls.append(1)
        if len(calls) % 2 == 0:
            raise KeyError("a value 424242.42")
        return real(store)

    monkeypatch.setattr(cb, "regenerate_manifest", odd)
    capsys.readouterr()
    assert split_cli(tmp_path, drift, "2026-10-24", "2026-10-24", "--rungs-band",
                     "1") == script.EXIT_FAILED  # fmt: skip
    out = capsys.readouterr().out
    assert "KeyError (message withheld)" in out and "424242.42" not in out


# ── review 2738: an unvalidated prior is value-free drift ──────────────────────────────────

SENT_PRIOR_VALUE = "SENTINEL-Q"
SENT_PRIOR_NAN = "NaN424242"
SENT_PRIOR_TS = "SETTLED-Q-TS"


def _bad_prior(ladder: list[dict], kind: str) -> list[dict]:
    for m in ladder:
        if kind == "non_decimal" and m["result"] == "yes":
            m["expiration_value"] = SENT_PRIOR_VALUE
        if kind == "nan":
            m["expiration_value"] = SENT_PRIOR_NAN
        if kind == "blank_no_yes":
            m["expiration_value"], m["result"] = "", "no"
        if kind == "bad_settlement_ts":
            m["settlement_ts"] = SENT_PRIOR_TS
    if kind == "unhashable_strike":  # a list is unhashable: `in` on a dict would raise TypeError
        ladder[0]["strike_type"] = ["between"]
    return ladder


PRIOR_KINDS = {"non_decimal": "expiration_value", "nan": "expiration_value",
               "blank_no_yes": "no single YES rung", "bad_settlement_ts": "settlement_ts",
               "unhashable_strike": "strike_type"}  # fmt: skip
PRIOR_SENTINELS = (SENT_PRIOR_VALUE, "424242", SENT_PRIOR_TS)


@pytest.mark.parametrize("kind", sorted(PRIOR_KINDS))
def test_a_bad_prior_is_drift_naming_the_field_never_the_value(kind: str) -> None:
    import traceback

    with pytest.raises(cb.SchemaDrift) as exc:
        cb.anchor_from_prior(PRIOR, _bad_prior(_prior_ladder("80404.83"), kind))
    assert PRIOR in str(exc.value) and PRIOR_KINDS[kind] in str(exc.value)
    # the message, its chained context and its frames: no value anywhere
    text = "".join(traceback.format_exception(exc.value))
    for s in PRIOR_SENTINELS:
        assert s not in text, (s, text)
    # a stored prior (as _market_row keeps it) is checked the same way
    rows = [cb._market_row(m, event=PRIOR, source=cb.LIVE, fetched_at="x", verdict="ok",
                           value=None) for m in _bad_prior(_prior_ladder("80404.83"), kind)]  # fmt: skip
    with pytest.raises(cb.SchemaDrift):
        cb.anchor_from_prior(PRIOR, rows)


#: (day, the event whose prior is bad, its prior, the next event, the next event's root)
PRIOR_CASES = {
    # a TRAIN event, its TRAIN prior listed / stored in the TRAIN root
    "train_listed": ("2026-10-23", "KXBTC-26OCT2317", "KXBTC-26OCT2216", "KXBTC-26OCT2318",
                     "train"),
    "train_stored": ("2026-10-23", "KXBTC-26OCT2317", "KXBTC-26OCT2216", "KXBTC-26OCT2318",
                     "train"),
    # a HOLDOUT event whose prior is TRAIN-dated
    "holdout_event_train_prior": ("2026-10-24", "KXBTC-26OCT2400", "KXBTC-26OCT2323",
                                  "KXBTC-26OCT2401", "hold"),
    # a HOLDOUT event whose prior is HOLDOUT-dated (the prior is itself in the run: it fails
    # on its own turn too, withheld)
    "holdout_prior": ("2026-10-24", "KXBTC-26OCT2401", "KXBTC-26OCT2400", "KXBTC-26OCT2402",
                      "hold"),
}  # fmt: skip


@pytest.mark.parametrize("kind", sorted(PRIOR_KINDS))
@pytest.mark.parametrize("case", sorted(PRIOR_CASES))
def test_a_bad_prior_fails_its_event_as_drift_and_the_run_goes_on(
    tmp_path: Path, case: str, kind: str, capfd
) -> None:
    if case == "train_stored" and kind == "unhashable_strike":
        # a stored prior passed validation when written; the parquet string column cannot
        # even hold a list, so this pairing cannot occur (the listed cases cover the type)
        pytest.skip("a stored prior cannot carry a non-string strike_type")
    day, bad_ev, prior, next_ev, next_root = PRIOR_CASES[case]
    live = {bad_ev: live_ladder(bad_ev), next_ev: live_ladder(next_ev)}
    bad = _bad_prior(_prior_ladder("80404.83", prior), kind)
    if case == "train_stored":
        rows = [cb._market_row(m, event=prior, source=cb.LIVE, fetched_at="x", verdict="ok",
                               value=None) for m in bad]  # fmt: skip
        cb.stamp_selection(rows, band=None, anchor=None)
        cb.BackfillStore(tmp_path / "train").write_markets(prior, rows)
    else:
        live[prior] = bad
    if case == "holdout_prior":  # the prior's own turn: anchored on a good TRAIN prior
        live["KXBTC-26OCT2323"] = _prior_ladder("80404.83", "KXBTC-26OCT2323")
    now = cb.event_close_utc(next_ev) + cb.DEFAULT_MARGIN
    rc = split_cli(tmp_path, Venue(live=live), day, day, "--order", "oldest", "--rungs-band",
                   "1", now=now)  # fmt: skip
    cap = capfd.readouterr()
    logs = {p.parent.name: [json.loads(x) for x in p.read_text().splitlines()]
            for p in tmp_path.rglob("events.jsonl")}  # fmt: skip
    root = "train" if case.startswith("train") else "hold"
    mine = [r for r in logs[root] if r["event"] == bad_ev]
    assert rc == script.EXIT_FAILED, cap.out
    assert [r["outcome"] for r in mine] == [cb.OUT_DRIFT]
    assert cb.BackfillStore(tmp_path / next_root).markets_path(next_ev).exists()  # went on
    assert f"DRIFT event={bad_ev}" in cap.out
    seen = cap.out + cap.err + json.dumps(logs)
    for s in PRIOR_SENTINELS:
        assert s not in seen, (s, seen)
    if root == "train":  # the control: a TRAIN event's reason names the field
        assert PRIOR_KINDS[kind] in mine[0]["reason"] and prior in mine[0]["reason"]
    else:
        assert mine[0]["reason"] == cb.WITHHELD


# ── review 2738: the startup check ─────────────────────────────────────────────────────────


def _stamped_rows(event: str) -> list[dict]:
    rows = _rows(event)
    cb.stamp_selection(rows, band=None, anchor=None)
    return rows


def test_the_startup_check_refuses_forward_dated_train_files(tmp_path: Path, capsys) -> None:
    train = cb.BackfillStore(tmp_path / "train")  # unguarded: files a broken run left
    train.write_markets(HOLD_EV, _stamped_rows(HOLD_EV))  # a holdout date
    train.write_candles("KXBTC-26OCT2700", [])  # a forward date
    train.write_markets("KXBTC-26OCT2323", _stamped_rows("KXBTC-26OCT2323"))  # the control
    built: list = []
    v = Venue(live={TRAIN_EV: live_ladder(TRAIN_EV)})
    rc = split_cli(tmp_path, v, "2026-10-23", "2026-10-23", built=built)
    out = capsys.readouterr().out
    assert rc == script.EXIT_REFUSED and built == [] and v.urls == []
    assert ("REFUSED: 2 files under the TRAIN root are dated on or after the split's "
            "holdout_start 2026-10-24") in out  # fmt: skip
    assert str(train.markets_path(HOLD_EV)) in out
    assert str(train.candles_path("KXBTC-26OCT2700")) in out
    assert "26OCT2323" not in out and "nothing asked" in out
    # --plan stays read-only and says a run would refuse
    assert split_cli(tmp_path, v, "2026-10-23", "2026-10-23", "--plan") == script.EXIT_OK
    assert "PLAN startup-check: a run would refuse (exit 2)" in capsys.readouterr().out
    # removed: the run goes
    train.markets_path(HOLD_EV).unlink()
    train.candles_path("KXBTC-26OCT2700").unlink()
    assert split_cli(tmp_path, v, "2026-10-23", "2026-10-23") == script.EXIT_OK


def test_the_startup_check_refuses_holdout_files_outside_the_holdout(tmp_path: Path,
                                                                     capsys) -> None:  # fmt: skip
    hold = cb.BackfillStore(tmp_path / "hold")  # unguarded
    hold.write_markets(TRAIN_EV, _stamped_rows(TRAIN_EV))  # a TRAIN date
    hold.write_candles(EXCL_EV, [])  # an excluded day
    hold.write_markets(HOLD_EV, _stamped_rows(HOLD_EV))  # the control: in the holdout
    built: list = []
    v = Venue(live={TRAIN_EV: live_ladder(TRAIN_EV)})
    rc = split_cli(tmp_path, v, "2026-10-23", "2026-10-23", built=built)
    out = capsys.readouterr().out
    assert rc == script.EXIT_REFUSED and built == [] and v.urls == []
    assert ("2 files under the HOLDOUT root are dated outside 2026-10-24..2026-10-26 or on an "
            "excluded day (date=files: 2026-10-23=1, 2026-10-25=1)") in out  # fmt: skip
    for ticker in (TRAIN_EV, EXCL_EV, HOLD_EV):  # counts and dates only
        assert ticker not in out


def test_the_startup_check_counts_legacy_train_files_and_reselect_passes(tmp_path: Path,
                                                                         capsys) -> None:  # fmt: skip
    root = tmp_path / "train"
    v = Venue(live={TRAIN_EV: live_ladder(TRAIN_EV)})
    seed_prior(root, TRAIN_EV)
    assert split_cli(tmp_path, v, "2026-10-23", "2026-10-23", "--all-rungs") == script.EXIT_OK
    capsys.readouterr()
    found = cb.startup_check(small_router(tmp_path))
    assert found.train_legacy == 0 and not found.refused
    _make_legacy(root, TRAIN_EV)
    cb.BackfillStore(root).write_markets("KXBTC-26OCT2201", [dict(r, selection_version=1)
                                         for r in _stamped_rows("KXBTC-26OCT2201")])  # fmt: skip
    assert cb.startup_check(small_router(tmp_path)).train_legacy == 2
    built: list = []
    n = len(v.urls)
    assert split_cli(tmp_path, v, "2026-10-23", "2026-10-23", built=built) == script.EXIT_REFUSED
    assert built == [] and len(v.urls) == n
    assert "2 markets files under the TRAIN root are LEGACY" in capsys.readouterr().out
    # --reselect is the remedy: it passes the check and reselects the in-range event
    rc = split_cli(tmp_path, v, "2026-10-23", "2026-10-23", "--reselect")
    out = capsys.readouterr().out
    assert rc == script.EXIT_OK and " reselected=1 " in out, out


# ── review 2738: the stamp follows the held candles ────────────────────────────────────────


def wide_ladder(event: str = LIVE_EVENT, extra: int = 8) -> list[dict]:
    """The fixture ladder with ``extra`` more 250-wide rungs on each side of its betweens (25
    rungs): a band of 5 is not the whole ladder."""
    ladder = live_ladder(event)
    tmpl = next(m for m in ladder if m["ticker"].endswith("-B80625"))
    for i in range(1, extra + 1):
        for floor in (79500 - 250 * i, 81000 + 250 * i):
            m = copy.deepcopy(tmpl)
            m.update(floor_strike=floor, cap_strike=round(floor + 249.99, 2), result="no",
                     ticker=f"{event}-B{floor + 125}")  # fmt: skip
            ladder.append(m)
    return ladder


def _e2_accepts(root: Path, event: str) -> tuple[str, int | None]:
    """e2's population rule: the pulled set (the claims AND the candles file) EQUALS the
    stamp's population (every rung for all_rungs; the +-K band around the stored anchor)."""
    rows = _markets_file(root, event)
    held = {r["ticker"] for r in rows if r["candles_pulled"]}
    in_file = {c["ticker"] for c in _candles_file(root, event)}
    stamps = {(r["selection_rule"], r["rungs_band"]) for r in rows}
    assert len(stamps) == 1, stamps
    rule, k = stamps.pop()
    if rule == cb.RULE_ALL:
        assert k is None
        pop = {r["ticker"] for r in rows}
    else:
        assert rule == cb.RULE_PRIOR_BAND and k is not None
        pop = cb.select_band(rows, Decimal(rows[0]["anchor_value"]), k)
    assert held == pop == in_file, (rule, k, sorted(held ^ pop), sorted(in_file ^ pop))
    return rule, k


def test_all_rungs_then_a_band_stays_all_rungs(tmp_path: Path) -> None:
    v = Venue(live={LIVE_EVENT: wide_ladder()})
    run(v, tmp_path, [LIVE_EVENT], band=None)
    assert _e2_accepts(tmp_path, LIVE_EVENT) == (cb.RULE_ALL, None)
    before = _candles_file(tmp_path, LIVE_EVENT)
    res = run(v, tmp_path, [LIVE_EVENT], band=3)
    assert res.requests == 0 and res.skipped_complete == 1
    assert _e2_accepts(tmp_path, LIVE_EVENT) == (cb.RULE_ALL, None)
    assert _candles_file(tmp_path, LIVE_EVENT) == before  # no candle dropped


def test_band_5_then_band_2_stays_band_5(tmp_path: Path) -> None:
    v = Venue(live={LIVE_EVENT: wide_ladder()})
    run(v, tmp_path, [LIVE_EVENT], band=5)
    assert _e2_accepts(tmp_path, LIVE_EVENT) == (cb.RULE_PRIOR_BAND, 5)
    assert len(_selected(tmp_path, LIVE_EVENT)) == 11
    res = run(v, tmp_path, [LIVE_EVENT], band=2)
    assert res.requests == 0 and res.skipped_complete == 1
    assert _e2_accepts(tmp_path, LIVE_EVENT) == (cb.RULE_PRIOR_BAND, 5)


def test_band_2_then_band_5_widens_and_stamps_5(tmp_path: Path) -> None:
    v = Venue(live={LIVE_EVENT: wide_ladder()})
    run(v, tmp_path, [LIVE_EVENT], band=2)
    assert _e2_accepts(tmp_path, LIVE_EVENT) == (cb.RULE_PRIOR_BAND, 2)
    n = len(v.urls)
    res = run(v, tmp_path, [LIVE_EVENT], band=5)
    assert res.completed == 1 and v.kinds()[n:] == ["live-candles"] * 6
    assert _e2_accepts(tmp_path, LIVE_EVENT) == (cb.RULE_PRIOR_BAND, 5)


def test_a_band_covering_the_whole_ladder_is_stamped_all_rungs(tmp_path: Path) -> None:
    v = Venue(live={LIVE_EVENT: live_ladder()})  # 9 rungs: band 5 around B80375 is all of it
    run(v, tmp_path, [LIVE_EVENT], band=5)
    assert _e2_accepts(tmp_path, LIVE_EVENT) == (cb.RULE_ALL, None)


@pytest.mark.parametrize("where", ["interior", "edge"])
def test_a_planted_hole_is_not_complete_and_the_next_run_repairs_it(tmp_path: Path,
                                                                    where: str) -> None:  # fmt: skip
    import pyarrow as pa

    v = Venue(live={LIVE_EVENT: wide_ladder()})
    run(v, tmp_path, [LIVE_EVENT], band=5)
    store = cb.BackfillStore(tmp_path)
    rows = _markets_file(tmp_path, LIVE_EVENT)
    order, at = cb._band_geometry(rows, Decimal("80404.83"))
    hole = order[at + (3 if where == "interior" else -5)]
    # a hole, not a lying claim: the rung's rows gone AND its claim withdrawn
    store.write_candles(LIVE_EVENT, [c for c in _candles_file(tmp_path, LIVE_EVENT)
                                     if c["ticker"] != hole])  # fmt: skip
    for r in rows:
        if r["ticker"] == hole:
            r.update(candles_pulled=False, candle_skip_reason=cb.SKIP_OUTSIDE_BAND,
                     candle_period=None, candle_source=None, candle_count=None)  # fmt: skip
    pq.write_table(pa.Table.from_pylist(rows, schema=cb.MARKET_SCHEMA),
                   store.markets_path(LIVE_EVENT))  # fmt: skip
    st = store.state(LIVE_EVENT, band=2, period=1)
    assert not st.complete and st.missing == {hole} and not st.unverified
    n = len(v.urls)
    res = run(v, tmp_path, [LIVE_EVENT], band=2)  # a NARROWER run still repairs it
    assert res.completed == 1 and v.kinds()[n:] == ["live-candles"]
    assert _e2_accepts(tmp_path, LIVE_EVENT) == (cb.RULE_PRIOR_BAND, 5)
    assert store.state(LIVE_EVENT, band=2, period=1).complete


@pytest.mark.parametrize(("lie", "want"), [
    ((cb.RULE_PRIOR_BAND, 3), (cb.RULE_PRIOR_BAND, 5)),  # a band narrower than held
    ((cb.RULE_PRIOR_BAND, 7), (cb.RULE_PRIOR_BAND, 5)),  # ... wider than held
    ((cb.RULE_ALL, None), (cb.RULE_PRIOR_BAND, 5)),
])  # fmt: skip
def test_a_stamp_that_disagrees_with_the_held_set_is_rewritten(tmp_path: Path, lie: tuple,
                                                               want: tuple) -> None:  # fmt: skip
    import pyarrow as pa

    v = Venue(live={LIVE_EVENT: wide_ladder()})
    run(v, tmp_path, [LIVE_EVENT], band=5)
    store = cb.BackfillStore(tmp_path)
    rows = [dict(r, selection_rule=lie[0], rungs_band=lie[1])
            for r in _markets_file(tmp_path, LIVE_EVENT)]  # fmt: skip
    pq.write_table(pa.Table.from_pylist(rows, schema=cb.MARKET_SCHEMA),
                   store.markets_path(LIVE_EVENT))  # fmt: skip
    st = store.state(LIVE_EVENT, band=2, period=1)
    assert st.misstamped and not st.complete and not st.missing
    n = len(v.urls)
    res = run(v, tmp_path, [LIVE_EVENT], band=2)
    assert res.completed == 1 and len(v.urls) == n  # a rewrite, zero requests
    assert _e2_accepts(tmp_path, LIVE_EVENT) == want


def test_replace_period_stamps_the_band_actually_held(tmp_path: Path) -> None:
    """Band 1 at period 1, then band 0 at period 60 with --replace-period: one rung is held at
    60, so the stamp is band 0 (the old max(band, was) said 1 over a one-rung set)."""
    v = Venue(live={LIVE_EVENT: wide_ladder()})
    run(v, tmp_path, [LIVE_EVENT], band=1, period=1)
    run(v, tmp_path, [LIVE_EVENT], band=0, period=60, replace_period=True)
    assert _e2_accepts(tmp_path, LIVE_EVENT) == (cb.RULE_PRIOR_BAND, 0)


@pytest.mark.parametrize("drop", ["--start", "--end"])
def test_a_run_without_start_or_end_is_refused_asking_nothing(tmp_path: Path, drop: str,
                                                              capsys) -> None:  # fmt: skip
    argv = ["--start", "2026-10-25", "--end", "2026-10-25", *_root_args(tmp_path / "root"),
            "--skip-recorder-check"]  # fmt: skip
    i = argv.index(drop)
    del argv[i : i + 2]

    def factory() -> Venue:
        raise AssertionError("no client may be built")

    assert script.main(argv, client_factory=factory) == script.EXIT_REFUSED
    assert "--start and --end are required (unless --rebuild-manifest)" in capsys.readouterr().out


@pytest.mark.parametrize("bad", [["between"], {"x": 1}, None, 3])
def test_an_unhashable_or_odd_strike_type_is_drift_not_a_crash(bad: object) -> None:
    ladder = hist_ladder(HIST_EVENT)
    ladder[0]["strike_type"] = bad
    with pytest.raises(cb.SchemaDrift):
        cb.validate_market(ladder[0], HIST_EVENT)


# ── P2: cutoff-routed listing and live batch candles (throughput, tau 2026-10-29) ──────────

CUTOFF = "2026-08-30T00:00:00Z"  # the venue's market_settled_ts, read 2026-10-29


def _no_fetched_at(rows: list[dict]) -> list[dict]:
    return [{k: v for k, v in r.items() if k != "fetched_at"} for r in rows]


def _same_store(a: Path, b: Path, event: str) -> None:
    """Byte-for-byte the same selection and candles (fetched_at is the wall clock)."""
    assert _no_fetched_at(_markets_file(a, event)) == _no_fetched_at(_markets_file(b, event))
    assert _candles_file(a, event) == _candles_file(b, event)


def _live_venue() -> Venue:
    return Venue(live={LIVE_EVENT: live_ladder()})


def test_a_live_batch_stores_exactly_what_the_per_market_path_stores(tmp_path: Path) -> None:
    per, bat = Venue(live={LIVE_EVENT: live_ladder()}), _live_venue()
    a = run(per, tmp_path / "per", [LIVE_EVENT], band=5)
    b = run(bat, tmp_path / "batch", [LIVE_EVENT], band=5, live_batch=True)
    assert a.completed == b.completed == 1
    _same_store(tmp_path / "per", tmp_path / "batch", LIVE_EVENT)
    held = sum(r["candles_pulled"] for r in _markets_file(tmp_path / "per", LIVE_EVENT))
    assert held == 9  # the fixture ladder's edge cuts the +-5 band to 9 rungs
    assert per.kinds().count("live-candles") == held and "live-batch" not in per.kinds()
    # a 25 h event's 1,501 one-minute candles a rung: 6 rungs a batch under the 10,000 cap
    per_batch = cb.BATCH_MAX_CANDLES // 1501
    assert per_batch == 6
    n_batches = -(-held // per_batch)
    assert bat.kinds().count("live-batch") == n_batches and "live-candles" not in bat.kinds()
    assert b.requests == a.requests - held + n_batches


def test_a_ticker_the_batch_leaves_out_is_pulled_per_market(tmp_path: Path) -> None:
    run(Venue(live={LIVE_EVENT: live_ladder()}), tmp_path / "per", [LIVE_EVENT], band=5)
    v = _live_venue()
    held = sorted(r["ticker"] for r in _markets_file(tmp_path / "per", LIVE_EVENT)
                  if r["candles_pulled"])  # fmt: skip
    v.batch_omit = {held[0], held[-1]}
    assert run(v, tmp_path / "batch", [LIVE_EVENT], band=5, live_batch=True).completed == 1
    _same_store(tmp_path / "per", tmp_path / "batch", LIVE_EVENT)
    singles = [u for u in v.urls if urlsplit(u).path.endswith("/candlesticks")
               and not urlsplit(u).path.endswith("/markets/candlesticks")]  # fmt: skip
    assert sorted(urlsplit(u).path.split("/")[-2] for u in singles) == sorted(v.batch_omit)


@pytest.mark.parametrize("status", [400, 404, 500])
def test_a_batch_not_answered_200_falls_back_per_market(tmp_path: Path, status: int) -> None:
    run(Venue(live={LIVE_EVENT: live_ladder()}), tmp_path / "per", [LIVE_EVENT], band=5)
    v = _live_venue()
    v.batch_status = status
    assert run(v, tmp_path / "batch", [LIVE_EVENT], band=5, live_batch=True).completed == 1
    _same_store(tmp_path / "per", tmp_path / "batch", LIVE_EVENT)
    held = sum(r["candles_pulled"] for r in _markets_file(tmp_path / "per", LIVE_EVENT))
    assert v.kinds().count("live-candles") == held


@pytest.mark.parametrize("bad", [
    {"markets": [], "cursor": ""},  # an unknown top-level key (the reviewer's probe)
    {"markets": [{"market_ticker": "KXBTC-26OCT2417-B1", "candlesticks": []}]},  # not asked
    {"markets": [{"ticker": "x", "candlesticks": []}]},  # the wrong entry key
])  # fmt: skip
def test_a_drifted_batch_pulls_the_event_per_market_and_counts_it(
    tmp_path: Path, bad: dict
) -> None:
    """tau's #2747 review: a batch of another shape is never an event failure: the event is
    pulled per market (stored exactly as the per-market path stores it) and counted."""
    run(Venue(live={LIVE_EVENT: live_ladder()}), tmp_path / "per", [LIVE_EVENT], band=5)
    v = _live_venue()
    _seed_all(v, tmp_path / "batch", [LIVE_EVENT])
    v.script = [None, _Resp(200, bad)]  # the listing, then the first batch
    res = run(v, tmp_path / "batch", [LIVE_EVENT], band=5, live_batch=True, seed=False)
    assert res.completed == 1 and res.live_batch_fallback == 1 and not res.outcomes
    _same_store(tmp_path / "per", tmp_path / "batch", LIVE_EVENT)


def test_the_batch_parser_reads_a_real_batch_response_as_the_single_live_path() -> None:
    """ADR-031 reality contact: the venue's own batch bytes (probe fixture ``live_batch``,
    2026-10-29, a forward event) parse to exactly the rows its single-market GET of the same
    instant parses to, ticker by ticker."""
    batch, single = _FIX["live_batch"], _FIX["live_batch_single"]
    q = dict(parse_qsl(urlsplit(batch["url"]).query))
    tickers = q["market_tickers"].split(",")
    lo, hi = int(q["start_ts"]), int(q["end_ts"])

    class _Once:
        def get(self, url: str) -> tuple[int, Any]:
            assert url == cb.batch_candles_url(tickers, start_ts=lo, end_ts=hi, period=1)
            return 200, batch["body"]

    event = tickers[0].rsplit("-", 1)[0]
    got = cb.pull_live_batch(_Once(), tickers, event=event, start_ts=lo, end_ts=hi, period=1)  # type: ignore[arg-type]
    assert set(got) == set(tickers) and all(got[t] for t in tickers)
    t1 = urlsplit(single["url"]).path.split("/")[-2]
    want = cb.normalize_candles(single["body"], ticker=t1, source=cb.LIVE, period=1, event=event)
    assert got[t1] == want and len(want) == 9
    assert set(batch["body"]) == {"markets"}  # the real top level: no cursor
    assert all(set(e) == {"market_ticker", "candlesticks"} for e in batch["body"]["markets"])


def test_an_empty_batch_entry_is_omitted_and_pulled_per_market(tmp_path: Path) -> None:
    """A rung the batch returns with no candle follows the per-market path (live, then the
    archive on its 404), never stored as complete with zero candles."""
    run(Venue(live={LIVE_EVENT: live_ladder()}), tmp_path / "per", [LIVE_EVENT], band=5)
    held = sorted(r["ticker"] for r in _markets_file(tmp_path / "per", LIVE_EVENT)
                  if r["candles_pulled"])  # fmt: skip
    v = _live_venue()
    real = v.get

    def get(url: str) -> _Resp:
        resp = real(url)
        if urlsplit(url).path.endswith("/markets/candlesticks"):
            for e in resp._body["markets"]:
                if e["market_ticker"] == held[0]:
                    e["candlesticks"] = []
        return resp

    v.get = get  # type: ignore[method-assign]
    assert run(v, tmp_path / "batch", [LIVE_EVENT], band=5, live_batch=True).completed == 1
    _same_store(tmp_path / "per", tmp_path / "batch", LIVE_EVENT)
    singles = [u for u in v.urls if urlsplit(u).path.endswith(f"/{held[0]}/candlesticks")]
    assert len(singles) == 1


@pytest.mark.parametrize("failure", ["network", "non_json"])
def test_an_unreadable_cutoff_is_counted_and_lists_live_first(tmp_path: Path, failure: str) -> None:
    """tau's #2747 MAJOR (1): never a crash; the chunk lists live first."""
    ev, prior, v = _hourly_pair()
    if failure == "network":
        v.script = [_Resp(200, ConnectionError("boom"))]  # .json() raises
    else:
        v.script = [_Resp(200, ValueError("not json"))]
    res = run(v, tmp_path, [ev], band=1, seed=False, route_by_cutoff=True)
    assert res.completed == 1 and res.cutoffs == [None] and res.cutoff_unreadable == 1
    assert _listed(v) == [ev, ev, prior, prior]


def test_the_reserve_counts_the_batch_gets() -> None:
    state = cb.EventState(markets=None, missing=frozenset(), other_period=frozenset(),
                          covered=frozenset(), unverified=frozenset(), legacy=False,
                          misstamped=False)  # fmt: skip
    plain = cb.event_reserve("KXBTC", state, 5)
    assert cb.event_reserve("KXBTC", state, 5, batch=True) == plain + 11
    assert cb.batch_groups(9, 0, 90000, 1) == 2 and cb.batch_groups(11, 0, 3540, 1) == 1


def test_an_archive_event_never_asks_the_live_batch(tmp_path: Path) -> None:
    v = Venue(hist={HIST_EVENT: hist_ladder()})
    assert run(v, tmp_path, [HIST_EVENT], band=2, live_batch=True).completed == 1
    assert "live-batch" not in v.kinds() and v.kinds().count("hist-candles") == 5


def test_a_batch_names_one_event_so_it_lands_in_one_root(tmp_path: Path) -> None:
    """tau's pin: a batch is one event's band (the guard refuses two events), and the event
    is written by the root its date routes to: a holdout event's batch only reaches the
    holdout root."""
    events = [TRAIN_EV, HOLD_EV]
    v = Venue(live={e: live_ladder(e) for e in events})
    router = small_router(tmp_path)
    for e in events:
        prior = cb.expected_prior(e)
        store = router.store_for(prior)
        assert store is not None
        seed_prior(store.root, e, str(live_ladder(e)[0]["expiration_value"]))
    res = cb.backfill(events, client=client(v), router=router, band=5, live_batch=True)
    assert res.completed == 2
    for u in v.urls:
        if urlsplit(u).path.endswith("/markets/candlesticks"):
            tickers = dict(parse_qsl(urlsplit(u).query))["market_tickers"].split(",")
            assert len({t.rsplit("-", 1)[0] for t in tickers}) == 1
    assert _files(tmp_path / "train") >= {f"candles/KXBTC/{TRAIN_EV}.parquet"}
    assert f"candles/KXBTC/{HOLD_EV}.parquet" not in _files(tmp_path / "train")
    assert f"candles/KXBTC/{HOLD_EV}.parquet" in _files(tmp_path / "hold")


def _hourly_pair() -> tuple[str, str, Venue]:
    ev, prior = "KXBTC-25JAN1510", "KXBTC-25JAN1509"
    return ev, prior, Venue(hist={ev: hist_ladder(ev), prior: hist_ladder(prior)})


def test_an_archived_event_is_listed_archive_first_by_the_cutoff(tmp_path: Path) -> None:
    ev, prior, plain = _hourly_pair()
    run(plain, tmp_path / "plain", [ev], band=1, seed=False)
    assert _listed(plain) == [ev, ev, prior, prior]  # live (empty), then the archive, each
    _, _, routed = _hourly_pair()
    routed.cutoff = CUTOFF
    res = run(routed, tmp_path / "routed", [ev], band=1, seed=False, route_by_cutoff=True)
    assert res.completed == 1 and res.cutoffs == [datetime(2026, 8, 30, tzinfo=UTC)]
    assert res.cutoff_unreadable == 0
    assert _listed(routed) == [ev, prior]  # one listing each: the archive directly
    assert routed.kinds()[0] == "cutoff" and "live-listing" not in routed.kinds()
    _same_store(tmp_path / "plain", tmp_path / "routed", ev)


@pytest.mark.parametrize("cutoff", [
    "2027-06-01T00:00:00Z",  # LATER than the truth: a live event is asked archive-first
    "2024-01-01T00:00:00Z",  # EARLIER: an archived one is asked live-first (as before)
])  # fmt: skip
def test_a_wrong_cutoff_costs_a_request_never_an_event(tmp_path: Path, cutoff: str) -> None:
    """tau's pin: the cutoff only orders the two listings; an empty answer always asks the
    other, so a cutoff wrong in either direction routes nothing AWAY from its data."""
    run(_live_venue(), tmp_path / "plain-live", [LIVE_EVENT], band=5)
    ev, _, plain = _hourly_pair()
    run(plain, tmp_path / "plain-hist", [ev], band=1, seed=False)
    v = _live_venue()
    v.cutoff = cutoff
    assert run(v, tmp_path / "live", [LIVE_EVENT], band=5, route_by_cutoff=True).completed == 1
    _same_store(tmp_path / "plain-live", tmp_path / "live", LIVE_EVENT)
    ev, _, h = _hourly_pair()
    h.cutoff = cutoff
    assert run(h, tmp_path / "hist", [ev], band=1, seed=False, route_by_cutoff=True).completed == 1
    _same_store(tmp_path / "plain-hist", tmp_path / "hist", ev)


@pytest.mark.parametrize("answer", [None, "yesterday", "2026-08-30T00:00:00"])
def test_an_unreadable_cutoff_lists_live_first_as_before(tmp_path: Path, answer: Any) -> None:
    ev, prior, v = _hourly_pair()
    v.cutoff = answer
    res = run(v, tmp_path, [ev], band=1, seed=False, route_by_cutoff=True)
    assert res.completed == 1 and res.cutoffs == [None] and res.cutoff_unreadable == 1
    assert _listed(v) == [ev, ev, prior, prior]


def test_routing_is_off_unless_asked(tmp_path: Path) -> None:
    ev, prior, v = _hourly_pair()
    v.cutoff = CUTOFF
    run(v, tmp_path, [ev], band=1, seed=False)
    assert "cutoff" not in v.kinds() and _listed(v) == [ev, ev, prior, prior]


def test_a_script_run_routes_by_the_cutoff_and_batches_by_default(tmp_path: Path,
                                                                    capsys) -> None:  # fmt: skip
    """No flags: the run reads the cutoff and batches a live event's band, says so on its
    START line, and stores what the per-event paths store."""

    def cli(base: Path, venue: Venue, *extra: str) -> int:
        clock = Clock()
        argv = ["--start", "2026-10-24", "--end", "2026-10-24", "--series", "KXBTC",
                "--data-base", str(base), "--split", str(small_split(base)), "--peer-trip-file",
                str(base / "capture"), "--skip-recorder-check", "--rungs-band", "5", *extra]  # fmt: skip
        return script.main(argv, now=SPLIT_NOW, client_factory=lambda: venue, clock=clock.now,
                           sleep=clock.sleep)  # fmt: skip

    def venue() -> Venue:
        v = Venue(live={HOLD_EV: live_ladder(HOLD_EV)})
        v.cutoff = CUTOFF
        return v

    for base, extra in ((tmp_path / "per", PER_EVENT), (tmp_path / "fast", [])):
        router = small_router(base)
        store = router.store_for(cb.expected_prior(HOLD_EV))
        assert store is not None
        seed_prior(store.root, HOLD_EV, str(live_ladder(HOLD_EV)[0]["expiration_value"]))
    per, fast = venue(), venue()
    assert cli(tmp_path / "per", per, *PER_EVENT) == script.EXIT_OK
    capsys.readouterr()
    assert cli(tmp_path / "fast", fast) == script.EXIT_OK
    out = capsys.readouterr().out
    assert "route_by_cutoff=True live_batch=True" in out
    assert fast.kinds()[0] == "cutoff" and "live-batch" in fast.kinds()
    assert "cutoff" not in per.kinds() and "live-batch" not in per.kinds()
    _same_store(tmp_path / "per" / "hold", tmp_path / "fast" / "hold", HOLD_EV)
    assert len(fast.urls) < len(per.urls)


@pytest.mark.parametrize(("seconds_short", "first"), [(0, cb.HISTORICAL), (1, cb.LIVE)])
def test_the_cutoff_margin_is_one_day_on_both_sides(seconds_short: int, first: str) -> None:
    """An event is asked archive-first only when it closed at least CUTOFF_MARGIN before the
    cutoff: exactly a day is archive-first, a second less is live-first."""
    close = cb.event_close_utc(LIVE_EVENT)
    cutoff = close + cb.CUTOFF_MARGIN - timedelta(seconds=seconds_short)
    assert cb.listing_order(LIVE_EVENT, cutoff)[0] == first
    assert cb.CUTOFF_MARGIN == timedelta(days=1)
    assert cb.listing_order(LIVE_EVENT, None) == (cb.LIVE, cb.HISTORICAL)


def test_a_cutoff_answered_other_than_200_is_never_read(tmp_path: Path) -> None:
    """Even a non-200 body carrying a well-formed market_settled_ts is ignored."""
    ev, prior, v = _hourly_pair()
    v.script = [_Resp(500, {"market_settled_ts": CUTOFF})]
    res = run(v, tmp_path, [ev], band=1, seed=False, route_by_cutoff=True)
    assert res.completed == 1 and res.cutoffs == [None] and res.cutoff_unreadable == 1
    assert _listed(v) == [ev, ev, prior, prior]


def test_the_event_check_counts_the_batch_gets_on_top_of_the_fallback(tmp_path: Path) -> None:
    """After the listing, 9 live rungs need 18 per-market GETs (live, then the archive) and 2
    batch GETs: 20. With 19 left, a batching event is over budget; a per-market one is not."""
    for batch, want in ((True, cb.OUT_OVER_BUDGET), (False, "complete")):
        root = tmp_path / str(batch)
        v = _live_venue()
        _seed_all(v, root, [LIVE_EVENT])
        store = cb.BackfillStore(root)
        state = store.state(LIVE_EVENT, band=5, period=1)
        res = cb.process_event(client(v, max_requests=20), store, LIVE_EVENT, state, band=5,
                               period=1, live_batch=batch)  # fmt: skip
        assert res.outcome == want, (batch, res)


def test_the_chunk_reserve_counts_the_batch_gets(tmp_path: Path) -> None:
    """An unstored band-5 event reserves 28 GETs per market and 39 with the batch: a 30-GET
    budget asks nothing for it when batching, and stores it when not."""
    v = _live_venue()
    res = run(v, tmp_path / "b", [LIVE_EVENT], band=5, live_batch=True, max_requests=30)
    assert res.cap_reached and res.requests == 0 and v.urls == []
    assert run(_live_venue(), tmp_path / "p", [LIVE_EVENT], band=5, max_requests=30).completed == 1


def test_a_withheld_result_keeps_its_fallback_count() -> None:
    r = cb.EventResult("KXBTC-26OCT2417", "complete", "x", 3, 4, "y", live_batch_fallback=1)
    w = r.withheld()
    assert w.live_batch_fallback == 1 and w.reason == cb.WITHHELD and w.no_anchor == cb.WITHHELD


# ── P1: signed read-only GETs (dro 2026-10-29, "Yes, read-only at 4 req/s") ───────────────

KEY_ID = "kid-0f9e8d7c6b5a49382716"  # a test key ID; it must never reach any output


@pytest.fixture(scope="module")
def rsa_key() -> Any:
    from cryptography.hazmat.primitives.asymmetric import rsa

    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _pem(key: Any) -> str:
    from cryptography.hazmat.primitives import serialization

    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()).decode()  # fmt: skip


def _verify(key: Any, headers: dict[str, str], method: str, path: str) -> bool:
    import base64

    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    msg = f"{headers['KALSHI-ACCESS-TIMESTAMP']}{method}{path}".encode()
    try:
        key.public_key().verify(
            base64.b64decode(headers["KALSHI-ACCESS-SIGNATURE"]), msg,
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
            hashes.SHA256(),
        )  # fmt: skip
    except InvalidSignature:
        return False
    return True


def test_the_signer_signs_get_and_only_get(rsa_key: Any) -> None:
    s = cb.GetSigner(KEY_ID, rsa_key)
    path = "/trade-api/v2/historical/markets/KXBTC-25JAN1510-B1/candlesticks"
    h = s.headers(path + "?start_ts=1&end_ts=2&period_interval=1", timestamp_ms=1700000000000)
    assert h["KALSHI-ACCESS-KEY"] == KEY_ID and h["KALSHI-ACCESS-TIMESTAMP"] == "1700000000000"
    assert _verify(rsa_key, h, "GET", path)  # the venue's message: ts + GET + path, no query
    for verb in ("POST", "PUT", "DELETE", "PATCH"):
        assert not _verify(rsa_key, h, verb, path)
    assert repr(s) == "GetSigner(<redacted>)" and KEY_ID not in repr(s)
    for verb in ("post", "put", "delete", "patch", "request", "send", "sign"):
        assert not hasattr(s, verb), verb


@pytest.mark.parametrize(("env", "needle"), [
    ({}, "KALSHI_KEY_ID is not set"),
    ({"KALSHI_KEY_ID": KEY_ID}, "KALSHI_PRIVATE_KEY is not set"),
    ({"KALSHI_KEY_ID": KEY_ID, "KALSHI_PRIVATE_KEY": "-----BEGIN NOT A KEY-----"},
     "not a readable PEM"),
])  # fmt: skip
def test_a_missing_or_bad_key_names_the_variable_never_its_value(env: dict, needle: str) -> None:
    with pytest.raises(ValueError, match=needle) as err:
        cb.GetSigner.from_env(env)
    assert KEY_ID not in str(err.value) and "BEGIN" not in str(err.value)


def test_the_signer_reads_the_key_inline_or_from_a_file(rsa_key: Any, tmp_path: Path) -> None:
    f = tmp_path / "k.pem"
    f.write_text(_pem(rsa_key))
    for value in (_pem(rsa_key), str(f)):
        s = cb.GetSigner.from_env({"KALSHI_KEY_ID": KEY_ID, "KALSHI_PRIVATE_KEY": value})
        assert _verify(
            rsa_key, s.headers("/trade-api/v2/markets", 1), "GET", "/trade-api/v2/markets"
        )


class _Recorder:
    """An inner client recording what reaches it (URL and headers)."""

    def __init__(self, venue: Venue) -> None:
        self.venue = venue
        self.sent: list[tuple[str, dict]] = []

    def get(self, url: str, headers: dict | None = None) -> _Resp:
        self.sent.append((url, dict(headers or {})))
        return self.venue.get(url)


@pytest.mark.parametrize("url", [
    f"{B}/portfolio/orders",
    f"{B}/portfolio/balance",
    f"{B}/account/limits?x=1",
    f"{B}/account/api_keys",
    f"{B}/markets/{T}/orderbook",
    "https://evil.example/trade-api/v2/account/limits",
])  # fmt: skip
def test_the_signed_session_refuses_any_url_outside_the_allowlist(rsa_key: Any, url: str) -> None:
    rec = _Recorder(Venue())
    sess = cb.SignedGetSession(rec, cb.GetSigner(KEY_ID, rsa_key))
    with pytest.raises(cb.ForbiddenRequest):
        sess.get(url)
    assert rec.sent == []  # refused BEFORE anything was signed or sent
    for verb in ("post", "put", "delete", "patch", "request", "send"):
        assert not hasattr(sess, verb), verb


def test_the_signed_session_signs_each_allowed_get(rsa_key: Any) -> None:
    rec = _Recorder(Venue(hist={HIST_EVENT: hist_ladder()}))
    sess = cb.SignedGetSession(rec, cb.GetSigner(KEY_ID, rsa_key))
    url = cb.listing_url(cb.HISTORICAL, HIST_EVENT)
    assert sess.get(url).status_code == 200
    ((sent, headers),) = rec.sent
    assert sent == url and _verify(rsa_key, headers, "GET", urlsplit(url).path)


def _account_venue(limits: Any = None, costs: Any = None) -> Venue:
    v = Venue(hist={HIST_EVENT: hist_ladder()})
    lim = limits if limits is not None else {"usage_tier": "basic",
        "read": {"refill_rate": 200, "bucket_capacity": 600},
        "write": {"refill_rate": 100, "bucket_capacity": 100}, "grants": []}  # fmt: skip
    cst = costs if costs is not None else {"default_cost": 10, "endpoint_costs": [
        {"method": "GET", "path": "/portfolio/balance", "cost": 5}]}  # fmt: skip
    real = v.get

    def get(url: str) -> _Resp:
        path = urlsplit(url).path
        if path.endswith("/account/limits"):
            v.urls.append(url)
            return lim if isinstance(lim, _Resp) else _Resp(200, lim)
        if path.endswith("/account/endpoint_costs"):
            v.urls.append(url)
            return cst if isinstance(cst, _Resp) else _Resp(200, cst)
        return real(url)

    v.get = get  # type: ignore[method-assign]
    return v


def test_the_account_check_passes_a_basic_tier_at_default_costs(rsa_key: Any) -> None:
    sess = cb.SignedGetSession(_Recorder(_account_venue()), cb.GetSigner(KEY_ID, rsa_key))
    assert cb.account_problem(sess) is None


@pytest.mark.parametrize(("limits", "costs", "needle"), [
    ({"read": {"refill_rate": 199}}, None, "refill_rate 199 < 200"),
    ({"read": {}}, None, "refill_rate None"),
    ({"read": {"refill_rate": "200"}}, None, "refill_rate '200'"),
    (_Resp(500, None), None, "/account/limits answered 500"),
    (None, {"default_cost": 20, "endpoint_costs": []}, "default_cost 20"),
    (None, {"default_cost": 10}, "no endpoint_costs list"),
    (None, {"default_cost": 10, "endpoint_costs": [
        {"method": "GET", "path": "/historical/markets/{ticker}/candlesticks", "cost": 20}]},
     "'/historical/markets/{ticker}/candlesticks' at cost 20"),
    (None, {"default_cost": 10, "endpoint_costs": [
        {"method": "GET", "path": "/trade-api/v2/markets", "cost": 15}]}, "'/trade-api/v2/markets' at cost 15"),
    (None, _Resp(404, None), "/account/endpoint_costs answered 404"),
])  # fmt: skip
def test_the_account_check_refuses(rsa_key: Any, limits: Any, costs: Any, needle: str) -> None:
    sess = cb.SignedGetSession(_Recorder(_account_venue(limits, costs)),
                               cb.GetSigner(KEY_ID, rsa_key))  # fmt: skip
    problem = cb.account_problem(sess)
    assert problem is not None and needle in problem


@pytest.mark.parametrize("status", [401, 403])
def test_a_refused_key_at_startup_is_auth(rsa_key: Any, status: int) -> None:
    sess = cb.SignedGetSession(_Recorder(_account_venue(limits=_Resp(status, None))),
                               cb.GetSigner(KEY_ID, rsa_key))  # fmt: skip
    with pytest.raises(cb.AuthRefused):
        cb.account_problem(sess)


@pytest.mark.parametrize("status", [401, 403])
def test_a_refused_key_mid_run_stops_a_signed_client_only(status: int) -> None:
    v = Venue(status={"historical/markets": status})
    with pytest.raises(cb.AuthRefused):
        cb.BackfillClient(v, stop_on_auth=True).get(cb.listing_url(cb.HISTORICAL, HIST_EVENT))
    # an unsigned client answers the status as before (an event outcome, not a stop)
    assert cb.BackfillClient(v).get(cb.listing_url(cb.HISTORICAL, HIST_EVENT))[0] == status


def _signed_cli(base: Path, venue: Venue, monkeypatch: pytest.MonkeyPatch, rsa_key: Any,
                *extra: str, clock: Clock | None = None) -> int:  # fmt: skip
    monkeypatch.setenv("KALSHI_KEY_ID", KEY_ID)
    monkeypatch.setenv("KALSHI_PRIVATE_KEY", _pem(rsa_key))
    clock = clock or Clock()
    argv = ["--start", "2026-10-24", "--end", "2026-10-24", "--series", "KXBTC",
            "--data-base", str(base), "--split", str(small_split(base)), "--peer-trip-file",
            str(base / "capture"), "--skip-recorder-check", "--signed", *extra]  # fmt: skip
    rec = _Recorder(venue)
    return script.main(argv, now=SPLIT_NOW, client_factory=lambda: rec, clock=clock.now,
                       sleep=clock.sleep)  # fmt: skip


def _seed_hold(base: Path) -> None:
    store = small_router(base).store_for(cb.expected_prior(HOLD_EV))
    assert store is not None
    seed_prior(store.root, HOLD_EV, str(live_ladder(HOLD_EV)[0]["expiration_value"]))


def test_a_signed_run_stores_what_a_public_run_stores_and_never_prints_the_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rsa_key: Any, capsys
) -> None:
    for base in (tmp_path / "pub", tmp_path / "signed"):
        _seed_hold(base)
    pub = Venue(live={HOLD_EV: live_ladder(HOLD_EV)})
    assert split_cli(tmp_path / "pub", pub, "2026-10-24", "2026-10-24", "--rungs-band", "5") == 0
    capsys.readouterr()
    sv = _account_venue()
    sv.live = {HOLD_EV: live_ladder(HOLD_EV)}
    rc = _signed_cli(tmp_path / "signed", sv, monkeypatch, rsa_key, "--rungs-band", "5")
    out = capsys.readouterr()
    text = out.out + out.err
    assert rc == script.EXIT_OK, text
    assert "signed=True" in text and "throttle_s=1.0" in text
    _same_store(tmp_path / "pub" / "hold", tmp_path / "signed" / "hold", HOLD_EV)
    for needle in (KEY_ID, KEY_ID[:8], "BEGIN", "PRIVATE KEY"):  # tau: grep the output
        assert needle not in text, needle


def test_a_signed_run_refuses_a_gap_under_quarter_second(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rsa_key: Any, capsys
) -> None:
    rc = _signed_cli(tmp_path, _account_venue(), monkeypatch, rsa_key, "--throttle-s", "0.2")
    assert rc == script.EXIT_REFUSED and "at most 4 GETs a second" in capsys.readouterr().out


def test_a_signed_run_refuses_a_failed_account_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rsa_key: Any, capsys
) -> None:
    v = _account_venue(limits={"read": {"refill_rate": 100}})
    rc = _signed_cli(tmp_path, v, monkeypatch, rsa_key)
    out = capsys.readouterr().out
    assert rc == script.EXIT_REFUSED and "refill_rate 100 < 200" in out
    assert all("/account/" in u for u in v.urls)  # no market data was asked


@pytest.mark.parametrize("when", ["startup", "mid-run"])
def test_a_refused_key_stops_the_run_and_writes_the_own_trip_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rsa_key: Any, capsys, when: str
) -> None:
    _seed_hold(tmp_path)
    if when == "startup":
        v = _account_venue(limits=_Resp(401, None))
    else:
        v = _account_venue()
        v.live = {HOLD_EV: live_ladder(HOLD_EV)}
        v.status = {"markets?event_ticker": 403}
    rc = _signed_cli(tmp_path, v, monkeypatch, rsa_key)
    text = capsys.readouterr().out
    assert rc == script.EXIT_AUTH == 10, text
    assert (tmp_path / "train" / "backfill.429-TRIPPED").exists()
    assert KEY_ID not in text and KEY_ID[:8] not in text


def test_a_signed_run_with_no_key_refuses_before_any_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.delenv("KALSHI_KEY_ID", raising=False)
    monkeypatch.delenv("KALSHI_PRIVATE_KEY", raising=False)
    built: list = []
    rc = split_cli(tmp_path, Venue(), "2026-10-24", "2026-10-24", "--signed", built=built)
    assert rc == script.EXIT_REFUSED and built == []
    assert "KALSHI_KEY_ID is not set" in capsys.readouterr().out


# ── P1 security folds (tau's #2749 review) ────────────────────────────────────────────────


def _key_lines(pem: str) -> list[str]:
    return [ln for ln in pem.splitlines() if ln and "-----" not in ln]


@pytest.mark.parametrize("lead", ["\n", " ", '"', "\t", "'"])
def test_no_key_text_reaches_a_filesystem_call_or_an_exception(
    rsa_key: Any, monkeypatch: pytest.MonkeyPatch, lead: str
) -> None:
    """A PEM with a leading newline, space or quote is never stat-ed (an OSError would name it),
    and a bad one raises an error carrying no key line in its str, repr, cause or context."""
    pem = _pem(rsa_key)
    statted: list[str] = []
    real = Path.is_file

    def spy(self: Path) -> bool:
        statted.append(str(self))
        return real(self)

    monkeypatch.setattr(Path, "is_file", spy)
    broken = lead + pem.replace(_key_lines(pem)[3], "!!!!")  # a PEM that cannot load
    with pytest.raises(ValueError) as err:
        cb.GetSigner.from_env({"KALSHI_KEY_ID": KEY_ID, "KALSHI_PRIVATE_KEY": broken})
    assert statted == []
    exc = err.value
    texts = [str(exc), repr(exc), repr(exc.__cause__), repr(exc.__context__)]
    assert exc.__cause__ is None and exc.__context__ is None
    for line in _key_lines(pem):
        assert not any(line in t for t in texts)
    assert not any(KEY_ID in t for t in texts)


@pytest.mark.parametrize("value", ["x" * 256, "a\nb", "-----BEGIN", "  -----BEGIN"])
def test_a_value_that_may_be_key_text_is_never_a_path(value: str) -> None:
    assert not cb._may_be_key_path(value)
    assert cb._may_be_key_path("/etc/sibyl/kalshi.pem")


def test_an_unreadable_key_file_names_no_path(tmp_path: Path) -> None:
    missing = str(tmp_path / "nope.pem")
    with pytest.raises(ValueError, match="names no readable file") as err:
        cb.GetSigner.from_env({"KALSHI_KEY_ID": KEY_ID, "KALSHI_PRIVATE_KEY": missing})
    assert missing not in str(err.value) and err.value.__context__ is None


def test_every_signed_get_is_a_quarter_second_apart_from_startup(rsa_key: Any) -> None:
    """The two account reads and the first market GET used to leave at ~0 s; the session now
    spaces EVERY signed GET (whoever asks) by SIGNED_THROTTLE_S."""
    clock = Clock()
    v = _account_venue()
    sent: list[float] = []

    class _Timed:
        def get(self, url: str, headers: dict | None = None) -> _Resp:
            sent.append(clock.now())
            return v.get(url)

    sess = cb.SignedGetSession(_Timed(), cb.GetSigner(KEY_ID, rsa_key), clock=clock.now,
                               sleep=clock.sleep)  # fmt: skip
    assert cb.account_problem(sess) is None
    bc = cb.BackfillClient(sess, throttle_s=cb.SIGNED_THROTTLE_S, clock=clock.now,
                           sleep=clock.sleep, stop_on_auth=True)  # fmt: skip
    bc.get(cb.listing_url(cb.HISTORICAL, HIST_EVENT))
    bc.get(cb.listing_url(cb.HISTORICAL, HIST_EVENT))
    assert len(sent) == 4
    gaps = [b - a for a, b in zip(sent, sent[1:], strict=False)]
    assert all(g >= cb.SIGNED_THROTTLE_S - 1e-9 for g in gaps), gaps


@pytest.mark.parametrize(("path", "cost", "refused"), [
    ("/trade-api/v2/historical/markets/{market_ticker}/candlesticks/", 20, True),
    ("/historical/markets/{ticker}/candlesticks", 10, False),  # the default: fine
    ("/series/{series}/markets/{market}/candlesticks", 15, True),
    ("/trade-api/v2/markets/", 12, True),
    ("/markets/candlesticks", 30, True),
    ("/historical/cutoff", 11, True),
    ("/markets/{ticker}/orderbook", 50, True),  # not ours, but not KNOWN unrelated: refused
    ("/portfolio/balance", 5, False),
])  # fmt: skip
def test_the_cost_check_reads_every_spelling(rsa_key: Any, path: str, cost: int,
                                             refused: bool) -> None:  # fmt: skip
    costs = {"default_cost": 10, "endpoint_costs": [{"method": "GET", "path": path, "cost": cost}]}
    sess = cb.SignedGetSession(
        _Recorder(_account_venue(costs=costs)), cb.GetSigner(KEY_ID, rsa_key)
    )
    assert (cb.account_problem(sess) is not None) is refused


@pytest.mark.parametrize(("entry", "refused"), [
    ({"method": "GET", "path": "/markets", "cost": "20"}, True),  # unreadable cost
    ({"method": None, "path": "/historical/markets", "cost": 10}, False),  # at the default
    ({"method": "GET", "path": 5, "cost": 10}, False),  # at the default
    ({"method": None, "path": "/historical/markets", "cost": 12}, True),  # method unknown
    ({"method": "GET", "path": 5, "cost": 12}, True),  # path unreadable
    ("not an object", True),
    ({"method": "GET", "path": "/series/{s}/x", "cost": "?"}, True),
    ({"method": "GET", "path": "/portfolio/orders", "cost": "?"}, False),  # not under ours
])  # fmt: skip
def test_an_unreadable_cost_entry_under_our_paths_fails_closed(
    rsa_key: Any, entry: Any, refused: bool
) -> None:
    costs = {"default_cost": 10, "endpoint_costs": [entry]}
    sess = cb.SignedGetSession(
        _Recorder(_account_venue(costs=costs)), cb.GetSigner(KEY_ID, rsa_key)
    )
    assert (cb.account_problem(sess) is not None) is refused


@pytest.mark.parametrize(("path", "unrelated"), [
    ("/portfolio/balance", True),
    ("/trade-api/v2/portfolio/balance", True),
    ("/PORTFOLIO/balance?compute_available_balance=true", True),
    ("/exchange/status", True),
    ("/account/limits", True),
    ("/portfolio", True),
    ("/portfolio?subaccount=0", True),  # the query stripped: only then is it "/portfolio"
    ("/portfolioX/balance", False),  # a segment boundary, not a string prefix
    ("/portfolio/../markets", False),
    ("portfolio/balance", False),  # no leading slash: not plainly unrelated
    ("https://api.elections.kalshi.com/trade-api/v2/portfolio/balance", False),
    ("/markets", False),
    (5, False),
    (None, False),
    # the real list's ":name" and "*name" templates (2026-10-29): a template segment only ever
    # FOLLOWS a matched prefix; one in the prefix position matches nothing (fail closed)
    ("/trade-api/v2/cfbenchmarks", True),
    ("/trade-api/v2/cfbenchmarks/*endpoint", True),
    ("/trade-api/v2/communications/rfqs/:rfq_id/quotes/:quote_id", True),
    ("/trade-api/v2/margin/balance", True),
    ("/*endpoint", False),  # a catch-all at the root would cover our paths
    ("/trade-api/v2/*endpoint", False),
    ("/*/markets", False),
    ("/:prefix/markets", False),
    ("*", False),
    ("/cfbenchmarks*", False),  # no segment boundary after the prefix
    ("/cfbenchmarks*endpoint", False),
    ("/cfbenchmarksx", False),
    ("/marginal/markets", False),
    ("/communicationsx", False),
])  # fmt: skip
def test_only_plainly_unrelated_cost_paths_are_exempt(path: Any, unrelated: bool) -> None:
    assert cb.unrelated_cost_path(path) is unrelated
    assert cb.UNRELATED_COST_PREFIXES == (
        "/portfolio", "/exchange", "/account", "/cfbenchmarks", "/communications", "/margin")  # fmt: skip


#: The REAL account bodies, from the first signed run on gmk (2026-10-29).
ACCOUNT_CAPTURE = (
    Path(__file__).parent / "fixtures" / "crypto_backfill_account_check_2026-10-29.json"
)


def _real_account() -> dict[str, Any]:
    return json.loads(ACCOUNT_CAPTURE.read_text())["bodies"]


def test_the_real_account_capture_passes_the_check(rsa_key: Any) -> None:
    bodies = _real_account()
    v = _account_venue(bodies["/account/limits"], bodies["/account/endpoint_costs"])
    sess = cb.SignedGetSession(_Recorder(v), cb.GetSigner(KEY_ID, rsa_key))
    assert cb.account_problem(sess) is None


def test_the_real_account_capture_refused_under_the_old_prefixes(
    rsa_key: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The symptom: the first signed run on gmk refused on the real list's /cfbenchmarks."""
    monkeypatch.setattr(cb, "UNRELATED_COST_PREFIXES", ("/portfolio", "/exchange", "/account"))
    bodies = _real_account()
    v = _account_venue(bodies["/account/limits"], bodies["/account/endpoint_costs"])
    problem = cb.account_problem(cb.SignedGetSession(_Recorder(v), cb.GetSigner(KEY_ID, rsa_key)))
    assert problem is not None and "'/trade-api/v2/cfbenchmarks' at cost 50" in problem


def test_the_real_account_capture_still_refuses_a_market_data_path_off_the_default(
    rsa_key: Any,
) -> None:
    """A must-refuse control on the real bytes: the capture passing is not a vacuous pass."""
    bodies = copy.deepcopy(_real_account())
    costs = bodies["/account/endpoint_costs"]
    costs["endpoint_costs"].append(
        {
            "method": "GET",
            "path": "/trade-api/v2/historical/markets/:ticker/candlesticks",
            "cost": 20,
        }
    )
    v = _account_venue(bodies["/account/limits"], costs)
    problem = cb.account_problem(cb.SignedGetSession(_Recorder(v), cb.GetSigner(KEY_ID, rsa_key)))
    assert problem is not None and "fail closed" in problem


def test_the_real_account_capture_lets_a_signed_run_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rsa_key: Any
) -> None:
    _seed_hold(tmp_path)
    bodies = _real_account()
    v = _account_venue(bodies["/account/limits"], bodies["/account/endpoint_costs"])
    v.live = {HOLD_EV: live_ladder(HOLD_EV)}
    assert _signed_cli(tmp_path, v, monkeypatch, rsa_key) == script.EXIT_OK
    assert any("/account/endpoint_costs" in u for u in v.urls)
    assert any("/account/" not in u for u in v.urls)  # market data was asked after the check


def test_a_signed_run_captures_the_account_bodies_without_the_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rsa_key: Any, capsys
) -> None:
    _seed_hold(tmp_path)
    v = _account_venue()
    v.live = {HOLD_EV: live_ladder(HOLD_EV)}
    assert _signed_cli(tmp_path, v, monkeypatch, rsa_key) == script.EXIT_OK
    cap = tmp_path / "train" / script.ACCOUNT_CAPTURE_NAME
    doc = json.loads(cap.read_text())
    assert set(doc["bodies"]) == {"/account/limits", "/account/endpoint_costs"}
    assert doc["bodies"]["/account/endpoint_costs"]["default_cost"] == 10
    assert KEY_ID not in cap.read_text() and "BEGIN" not in cap.read_text()


def test_a_signed_cli_run_spaces_every_get_from_the_account_reads_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rsa_key: Any
) -> None:
    """End to end, on the run's own clock: the account reads and every market GET after them
    are at least SIGNED_THROTTLE_S apart (the session is given the run's clock)."""
    _seed_hold(tmp_path)
    clock = Clock()
    v = _account_venue()
    v.live = {HOLD_EV: live_ladder(HOLD_EV)}
    sent: list[tuple[float, str]] = []
    real = v.get

    def timed(url: str) -> _Resp:
        sent.append((clock.now(), urlsplit(url).path))
        return real(url)

    v.get = timed  # type: ignore[method-assign]
    assert _signed_cli(tmp_path, v, monkeypatch, rsa_key, clock=clock) == script.EXIT_OK
    assert [p for _, p in sent[:2]] == ["/trade-api/v2/account/limits",
                                        "/trade-api/v2/account/endpoint_costs"]  # fmt: skip
    times = [t for t, _ in sent]
    assert len(times) > 3
    assert all(b - a >= cb.SIGNED_THROTTLE_S - 1e-9 for a, b in zip(times, times[1:], strict=False))


@pytest.mark.parametrize("default", [10.0, "10", None, True])
def test_a_default_cost_that_is_not_the_int_10_refuses(rsa_key: Any, default: Any) -> None:
    costs = {"default_cost": default, "endpoint_costs": []}
    sess = cb.SignedGetSession(
        _Recorder(_account_venue(costs=costs)), cb.GetSigner(KEY_ID, rsa_key)
    )
    assert "default_cost" in (cb.account_problem(sess) or "")


@pytest.mark.parametrize("entry", [
    {"method": "GET", "path": "/markets?event_ticker=x", "cost": 30},
    {"method": "GET", "path": "/MARKETS", "cost": 30},
    {"method": "GET", "path": "markets", "cost": 30},
    {"method": "GET", "path": "https://api.elections.kalshi.com/trade-api/v2/markets", "cost": 30},
    {"method": "GET", "path": "//markets", "cost": 30},
    {"method": "GET", "path": "/v2/markets", "cost": 30},
    {"method": "GET", "path": "/historical/markets/:ticker/candlesticks", "cost": 30},
    {"method": "*", "path": "/anything", "cost": 30},
    {"method": "get", "path": "/historical/cutoff", "cost": 30},
    {"path": "/markets/candlesticks", "cost": 30},  # no method
    {"method": 5, "path": "/x", "cost": 30},
    {"method": "GET", "path": "/brand-new/endpoint", "cost": 30},
    {"method": "GET", "path": "/markets", "cost": "30"},  # an unreadable cost
    {"method": "GET", "path": "/markets", "cost": 10.0},  # not the int default
    {"method": "GET", "path": "/markets", "cost": "10"},
])  # fmt: skip
def test_any_maybe_get_entry_off_the_default_refuses_whatever_its_spelling(
    rsa_key: Any, entry: dict
) -> None:
    """tau's #2749 verify pass: every spelling that slipped the old matcher at cost 30."""
    costs = {"default_cost": 10, "endpoint_costs": [entry]}
    sess = cb.SignedGetSession(
        _Recorder(_account_venue(costs=costs)), cb.GetSigner(KEY_ID, rsa_key)
    )
    assert "fail closed" in (cb.account_problem(sess) or "")


@pytest.mark.parametrize("entry", [
    {"method": "GET", "path": "/portfolio/balance", "cost": 5},  # the documented one
    {"method": "GET", "path": "/trade-api/v2/portfolio/balance", "cost": 50},
    {"method": "POST", "path": "/portfolio/orders", "cost": 20},  # not a GET
    {"method": "DELETE", "path": "/markets", "cost": 2},  # not a GET, whatever its path
    {"method": "GET", "path": "/markets", "cost": 10},  # at the default
])  # fmt: skip
def test_unrelated_or_default_or_non_get_entries_pass(rsa_key: Any, entry: dict) -> None:
    costs = {"default_cost": 10, "endpoint_costs": [entry]}
    sess = cb.SignedGetSession(
        _Recorder(_account_venue(costs=costs)), cb.GetSigner(KEY_ID, rsa_key)
    )
    assert cb.account_problem(sess) is None


def test_a_non_utf8_key_byte_never_leaks_through_an_encode_error(rsa_key: Any) -> None:
    """os.environ yields a lone surrogate for a non-UTF-8 byte; a plain encode() raised an
    error whose args held the whole value. The helper never raises, and the load failure is
    the fixed ValueError, with no cause and no context."""
    pem = _pem(rsa_key)
    for bad in ("\udcff" + pem, pem[:40] + "\udcff" + pem[40:], "\udcff" * 10):
        assert cb._may_be_key_path(bad) in (True, False)  # never raises
        with pytest.raises(ValueError) as err:
            cb.GetSigner.from_env({"KALSHI_KEY_ID": KEY_ID, "KALSHI_PRIVATE_KEY": bad})
        exc = err.value
        assert exc.__cause__ is None and exc.__context__ is None
        texts = [str(exc), repr(exc), repr(exc.args)]
        for line in _key_lines(pem):
            assert not any(line in t for t in texts)


# ── the live-job watch: the backfill YIELDS (tau, after the 10-29 incident) ─────────────────

WALL0 = 1_793_290_000.0  # an epoch second on 2026-10-29: the watch's wall clock = WALL0 + Clock.t
#: The capture's REAL 429 line from gmk's journal, 2026-10-29T11:35:25-04:00 (verbatim).
CAPTURE_429_LINE = "crypto-determinations EVENT-FAILURE event=KXBTC-26OCT2903 reason=HTTP 429"


def _watch(tmp_path: Path, *, state: Any = None, timer: Any = None, journal: Any = None,
           show: Any = None, skip: bool = False,
           lock: Any = None) -> tuple[Any, Clock, list[str]]:  # fmt: skip
    off_gmk = ["--skip-recorder-check"] if skip else []
    argv = ["--start", "2026-10-25", "--end", "2026-10-25", *off_gmk]
    args = script._parser().parse_args(argv)
    args.own_trip_file, args.peer_trip_file = tmp_path / "own", [tmp_path / "capture"]
    clock, said = Clock(), []
    w = script.LiveJobWatch(
        args,
        show=show or (lambda unit: dict(OK_UNIT)),
        unit_state=state or (lambda unit: "inactive"),
        timer_next=timer or (lambda t: (True, None)),
        journal=journal or (lambda unit, cursor, since: ([], cursor)),
        lock_held=lock or (lambda path: False),
        wall=lambda: WALL0 + clock.t,
        clock=clock.now,
        sleep=clock.sleep,
        say=said.append,
    )
    return w, clock, said


def test_an_idle_capture_costs_no_wait_and_health_runs_every_25_gets(tmp_path: Path) -> None:
    w, clock, _ = _watch(tmp_path)
    for _ in range(51):
        w()
    assert clock.slept == [] and w.yields == 0
    assert script.HEALTH_EVERY == 25 and w.checks == 3  # before GETs 1, 26 and 51


@pytest.mark.parametrize(("state", "busy"), [
    ("inactive", False), ("failed", False),  # the capture's unit sits 'failed' after an exit 8
    ("activating", True), ("active", True), ("deactivating", True), ("reloading", True),
    ("something-new", True), (None, True),  # unknown or unreadable: busy (fail closed)
])  # fmt: skip
def test_the_capture_is_busy_unless_inactive_or_failed(
    tmp_path: Path, state: str | None, busy: bool
) -> None:
    w, _, _ = _watch(tmp_path, state=lambda unit: state)
    assert (w.capture_busy() is not None) is busy


@pytest.mark.parametrize(("ahead", "busy"), [
    (script.CAPTURE_LEAD_S, True), (script.CAPTURE_LEAD_S + 0.001, False), (0.0, True),
    (-5.0, True),  # a past "next" is not a schedule to trust
])  # fmt: skip
def test_the_capture_timer_lead_window_is_pinned_at_its_bound(
    tmp_path: Path, ahead: float, busy: bool
) -> None:
    clock_box: list[Clock] = []
    w, clock, _ = _watch(tmp_path, timer=lambda t: (True, WALL0 + clock_box[0].t + ahead))
    clock_box.append(clock)
    assert (w.capture_busy() is not None) is busy
    assert script.CAPTURE_LEAD_S == 60.0


@pytest.mark.parametrize(("timer", "busy"), [
    ((False, None), True),  # unreadable: busy
    ((True, None), False),  # readable, not scheduled
])  # fmt: skip
def test_an_unreadable_timer_counts_as_busy(tmp_path: Path, timer: Any, busy: bool) -> None:
    w, _, _ = _watch(tmp_path, timer=lambda t: timer)
    assert (w.capture_busy() is not None) is busy


def test_a_busy_capture_holds_every_get_until_idle_plus_the_settle(tmp_path: Path) -> None:
    states = iter(["active", "active", "active", "inactive", "inactive"])
    checks: list[int] = []
    w, clock, said = _watch(tmp_path, state=lambda unit: next(states))
    real_check = w.check
    w.check = lambda: (checks.append(len(clock.slept)), real_check())[1]
    w()
    # busy (seen) -> poll busy, poll busy, poll idle -> settle 60 s -> still idle -> go
    poll, settle = script.YIELD_POLL_S, script.CAPTURE_SETTLE_S
    assert clock.slept == [poll, poll, poll, settle]
    assert (poll, settle) == (5.0, 60.0)
    assert w.yields == 1 and w.yield_s == 75.0
    assert checks == [4]  # the health check runs AFTER the yield, before the GET
    assert said[0].startswith("YIELD: sibyl-crypto-determinations.service is active")
    assert said[-1] == "YIELD over after 75 s"


def test_a_capture_that_restarts_inside_the_settle_is_waited_out_again(tmp_path: Path) -> None:
    states = iter(["active", "inactive", "activating", "inactive", "inactive"])
    w, clock, _ = _watch(tmp_path, state=lambda unit: next(states))
    w()
    assert clock.slept == [5.0, 60.0, 5.0, 60.0]


@pytest.mark.parametrize(("polls", "stops"), [(360, False), (361, True)])
def test_a_yield_over_the_cap_stops_the_run(tmp_path: Path, polls: int, stops: bool) -> None:
    """MAX_YIELD_S = 1800 s = 360 polls of 5 s: the 361st busy poll is past it."""
    n = [0]

    def state(unit: str) -> str:
        n[0] += 1
        return "active" if n[0] <= polls + 1 else "inactive"

    w, _, _ = _watch(tmp_path, state=state)
    if stops:
        with pytest.raises(cb.PeerUnhealthy, match="yielded over 1800 s"):
            w()
    else:
        w()
    assert script.MAX_YIELD_S == 1800.0


def test_a_trip_file_mid_run_stops_at_the_next_health_check(tmp_path: Path) -> None:
    w, _, _ = _watch(tmp_path)
    w()  # GET 1: checked, clean
    (tmp_path / "capture").write_text("2026-10-29T15:35:25+00:00 HTTP 429 from the venue\n")
    for _ in range(24):
        w()  # GETs 2..25: no check between
    with pytest.raises(cb.PeerUnhealthy, match="a peer job was rate limited"):
        w()  # GET 26


def test_a_recorder_tripwire_stop_mid_run_stops_the_run(tmp_path: Path) -> None:
    tripped = {"LoadState": "loaded", "ActiveState": "failed", "ExecMainStatus": "3"}
    w, _, _ = _watch(tmp_path, show=lambda unit: dict(tripped))
    with pytest.raises(cb.PeerUnhealthy, match="stopped by its tripwire"):
        w()


@pytest.mark.parametrize(("unit", "line", "stops"), [
    (script.CAPTURE_UNIT, CAPTURE_429_LINE, True),
    (script.CAPTURE_UNIT, CAPTURE_429_LINE + "0", False),  # HTTP 4290
    (script.CAPTURE_UNIT, "x " + CAPTURE_429_LINE, False),  # quoted inside another line
    (script.CAPTURE_UNIT, CAPTURE_429_LINE.replace("EVENT-FAILURE", "ANOMALY"), False),
    # the SUMMARY a bare "429" grep matched (gmk, 10-29): never a stop
    (script.CAPTURE_UNIT, "crypto-determinations SUMMARY planned_events=10 asked=2 requests=2 "
                          "event_errors=2 recorded=0 usable=0 final=0", False),
    ("sibyl-crypto-kalshi-book-recorder.service",
     "crypto-forward recorder: STOPPED FOR GOOD: own REST 429 on /trade-api/v2/markets", True),
    ("sibyl-v4-kalshi-book-recorder.service",
     "v4-forward recorder: STOPPED FOR GOOD: own WS error code 27: Too many requests", True),
    ("sibyl-crypto-kalshi-book-recorder.service",  # a 5xx suspension is not a 429
     "crypto-forward recorder: REST suspend (own REST 503); suspensions today 1", False),
    ("sibyl-crypto-kalshi-book-recorder.service",  # a PEER stop is not its own
     "crypto-forward recorder: STOPPED FOR GOOD: peer recorder x logged its own venue 429", False),
    ("sibyl-crypto-kalshi-book-recorder.service", CAPTURE_429_LINE, False),  # wrong unit
])  # fmt: skip
def test_only_a_jobs_own_429_line_in_its_journal_stops_the_run(
    tmp_path: Path, unit: str, line: str, stops: bool
) -> None:
    def journal(u: str, cursor: str | None, since: int) -> Any:
        return ([(1, line)] if u == unit else []), "c"

    w, _, _ = _watch(tmp_path, journal=journal)
    if stops:
        with pytest.raises(cb.PeerUnhealthy, match=f"{unit} logged its own"):
            w()
    else:
        w()


def test_the_journal_reads_every_job_from_the_run_start_by_cursor(tmp_path: Path) -> None:
    calls: list[tuple[str, str | None, int]] = []

    def journal(unit: str, cursor: str | None, since: int) -> Any:
        calls.append((unit, cursor, since))
        return [], f"{unit}#{len(calls)}"

    w, _, _ = _watch(tmp_path, journal=journal)
    for _ in range(26):
        w()
    units = [script.CAPTURE_UNIT, *script.cap.DEFAULT_TRIPWIRE_UNITS]
    assert [c[0] for c in calls] == units * 2
    assert all(c[1] is None and c[2] == int(WALL0 + 1000.0) for c in calls[:3])  # since start
    assert [c[1] for c in calls[3:]] == [f"{u}#{i + 1}" for i, u in enumerate(units)]


def test_an_unreadable_journal_stops_the_run(tmp_path: Path) -> None:
    w, _, _ = _watch(tmp_path, journal=lambda unit, cursor, since: None)
    with pytest.raises(cb.PeerUnhealthy, match="journal \\(fail closed\\)"):
        w()


def test_off_gmk_the_watch_rereads_only_the_trip_files(tmp_path: Path) -> None:
    def never(*a: Any) -> Any:
        raise AssertionError("no unit, timer or journal is read off gmk")

    w, _, _ = _watch(tmp_path, state=never, timer=never, journal=never, show=never, skip=True)
    w()
    (tmp_path / "capture").write_text("2026-10-29T15:35:25+00:00 HTTP 429 from the venue\n")
    for _ in range(24):
        w()
    with pytest.raises(cb.PeerUnhealthy):
        w()


def test_the_health_hook_runs_before_every_get_and_its_stop_is_never_an_event_error() -> None:
    v = Venue(live={LIVE_EVENT: live_ladder(LIVE_EVENT)}, status={"/candlesticks": 429})
    calls: list[int] = []

    def health() -> None:
        calls.append(len(v.urls))
        if len(calls) == 3:
            raise cb.PeerUnhealthy("a peer 429")

    clock = Clock()
    c = cb.BackfillClient(v, throttle_s=0.2, clock=clock.now, sleep=clock.sleep, health=health)
    c.get(cb.listing_url(cb.LIVE, LIVE_EVENT))
    with pytest.raises(cb.PeerUnhealthy):  # a 429 retry asks the hook again
        c.get(cb.candles_url(cb.LIVE, LIVE_EVENT + "-B85500", start_ts=0, end_ts=60, period=1))
    assert calls == [0, 1, 2] and len(v.urls) == 2 and c.requests == 2


def test_cli_a_journal_429_stops_before_any_get_and_writes_no_trip_file(
    tmp_path: Path, capsys
) -> None:
    v = Venue(live={CLI_EVENT: live_ladder(CLI_EVENT)})

    def journal(unit: str, cursor: str | None, since: int) -> Any:
        return ([(1, CAPTURE_429_LINE)] if unit == script.CAPTURE_UNIT else []), "c"

    assert cli(tmp_path, v, journal=journal) == script.EXIT_TRIPWIRE
    out = capsys.readouterr().out
    assert "TRIPWIRE (mid-run): sibyl-crypto-determinations.service logged its own HTTP 429" in out
    assert v.urls == [] and not (tmp_path / "trip").exists()


def test_cli_a_busy_capture_is_yielded_to_and_the_run_completes(tmp_path: Path, capsys) -> None:
    v = Venue(live={CLI_EVENT: live_ladder(CLI_EVENT)})
    clock = Clock()
    asked_at: list[float] = []
    real = v.get

    def timed(url: str) -> _Resp:
        asked_at.append(clock.t)
        return real(url)

    v.get = timed  # type: ignore[method-assign]
    states = iter(["active"] * 3 + ["inactive"] * 100)
    assert cli(tmp_path, v, clock=clock, unit_state=lambda unit: next(states)) == script.EXIT_OK
    assert min(asked_at) >= 1000.0 + 3 * 5.0 + 60.0  # nothing asked while it was busy
    # 10 GETs: one check, before GET 1 (its yield and the 25-GET cadence fall on the same GET)
    assert "health_checks=1 yields=1 yield_s=75" in capsys.readouterr().out


def test_cli_signed_the_account_reads_wait_on_the_watch_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rsa_key: Any, capsys
) -> None:
    v = _account_venue()
    monkeypatch.setattr(script, "read_journal", lambda unit, cursor, since: (
        [(1, CAPTURE_429_LINE)] if unit == script.CAPTURE_UNIT else [], "c"))  # fmt: skip
    monkeypatch.setenv("KALSHI_KEY_ID", KEY_ID)
    monkeypatch.setenv("KALSHI_PRIVATE_KEY", _pem(rsa_key))
    clock = Clock()
    argv = ["--start", "2026-10-24", "--end", "2026-10-24", "--series", "KXBTC",
            "--data-base", str(tmp_path), "--split", str(small_split(tmp_path)),
            "--peer-trip-file", str(tmp_path / "capture"), "--signed"]  # fmt: skip
    rc = script.main(argv, now=SPLIT_NOW, client_factory=lambda: _Recorder(v), clock=clock.now,
                     sleep=clock.sleep, systemctl_show=lambda unit: dict(OK_UNIT))  # fmt: skip
    assert rc == script.EXIT_TRIPWIRE and v.urls == []  # not even /account/limits
    assert KEY_ID not in capsys.readouterr().out


class _Ran:
    def __init__(self, stdout: str, returncode: int = 0) -> None:
        self.stdout, self.returncode = stdout, returncode


def _fake_run(monkeypatch: pytest.MonkeyPatch, *answers: Any) -> list[list[str]]:
    cmds: list[list[str]] = []
    it = iter(answers)

    def run(cmd: list[str], **kw: Any) -> Any:
        cmds.append(cmd)
        ans = next(it)
        if isinstance(ans, BaseException):
            raise ans
        return ans

    monkeypatch.setattr(script.subprocess, "run", run)
    return cmds


#: ``systemctl --user list-timers --all --output=json sibyl-crypto-determinations.timer`` on gmk,
#: 2026-10-29 (verbatim; ``next`` is µs since the epoch: 13:35:03 EDT).
TIMER_JSON = ('[{"next":1793295303778313,"left":1793295303778313,"last":1793291711966084,'
              '"passed":1334026895176,"unit":"sibyl-crypto-determinations.timer",'
              '"activates":"sibyl-crypto-determinations.service"}]')  # fmt: skip


@pytest.mark.parametrize(("answer", "expected"), [
    (_Ran(TIMER_JSON), (True, 1793295303.778313)),
    (_Ran(TIMER_JSON.replace("1793295303778313,\"left", "null,\"left")), (True, None)),
    (_Ran(TIMER_JSON, returncode=1), (False, None)),
    (_Ran("not json"), (False, None)),
    (_Ran("[]"), (False, None)),  # no row for the timer
    (_Ran(TIMER_JSON.replace("1793295303778313,\"left", "\"soon\",\"left")), (False, None)),
    (OSError("no systemctl"), (False, None)),
])  # fmt: skip
def test_the_timer_reader_parses_list_timers_json(
    monkeypatch: pytest.MonkeyPatch, answer: Any, expected: Any
) -> None:
    cmds = _fake_run(monkeypatch, answer)
    assert _REAL_READERS[1](script.CAPTURE_TIMER) == expected
    assert cmds == [["systemctl", "--user", "list-timers", "--all", "--output=json",
                     script.CAPTURE_TIMER]]  # fmt: skip


def _jline(cursor: str, ts: int, msg: Any) -> str:
    return json.dumps({"__CURSOR": cursor, "__REALTIME_TIMESTAMP": str(ts), "MESSAGE": msg})


def test_the_journal_reader_reads_from_the_start_then_by_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = list(CAPTURE_429_LINE.encode())  # journald's byte-array form of a message
    out = "\n".join([_jline("c1", 10, "hello"), "", _jline("c2", 11, raw)])
    cmds = _fake_run(monkeypatch, _Ran(out), _Ran(""))
    read = _REAL_READERS[2]
    assert read(script.CAPTURE_UNIT, None, 1793290000) == (
        [(10, "hello"), (11, CAPTURE_429_LINE)],
        "c2",
    )
    assert read(script.CAPTURE_UNIT, "c2", 1793290000) == ([], "c2")  # nothing new: same cursor
    assert cmds[0][:5] == ["journalctl", "--user", "-u", script.CAPTURE_UNIT, "--since"]
    assert cmds[0][5] == "@1793290000"
    assert cmds[1][4:6] == ["--after-cursor", "c2"]


@pytest.mark.parametrize("answer", [
    _Ran("", returncode=1), _Ran("{not json"), _Ran(json.dumps({"MESSAGE": "x"})),
    OSError("no journalctl"), subprocess.TimeoutExpired("journalctl", 20),
])  # fmt: skip
def test_an_unreadable_journal_reads_as_none(monkeypatch: pytest.MonkeyPatch, answer: Any) -> None:
    _fake_run(monkeypatch, answer)
    assert _REAL_READERS[2](script.CAPTURE_UNIT, None, 0) is None


@pytest.mark.parametrize(("props", "state"), [
    ({"LoadState": "loaded", "ActiveState": "failed", "ExecMainStatus": "8"}, "failed"),
    ({"LoadState": "loaded", "ActiveState": ""}, None),
    (None, None),
])  # fmt: skip
def test_the_unit_state_reader(
    monkeypatch: pytest.MonkeyPatch, props: Any, state: str | None
) -> None:
    monkeypatch.setattr(script.cap, "systemctl_show", lambda unit: props)
    assert _REAL_READERS[0](script.CAPTURE_UNIT) == state


def test_a_yield_on_a_later_get_is_followed_by_a_health_check(tmp_path: Path) -> None:
    """The capture can fail while the backfill waits on it: a yield mid-cadence (GET 5)
    triggers its own check, not only the every-25 one."""
    states = iter(["inactive"] * 4 + ["active", "inactive", "inactive"] + ["inactive"] * 10)
    w, _, _ = _watch(tmp_path, state=lambda unit: next(states))
    for _ in range(6):
        w()
    assert w.yields == 1 and w.checks == 2  # before GET 1, and after GET 5's yield


def test_an_unreadable_capture_state_is_named_as_unreadable(tmp_path: Path) -> None:
    w, _, _ = _watch(tmp_path, state=lambda unit: None)
    assert w.capture_busy() == "sibyl-crypto-determinations.service's state is unreadable"


# ── SignedGetSession's gap (the signed capture asks 1 s; dro 2026-10-29) ─────────────────


@pytest.mark.parametrize("gap", [0.2499, float("nan"), -1.0])
def test_a_signed_session_refuses_a_gap_under_the_floor(rsa_key: Any, gap: float) -> None:
    with pytest.raises(ValueError, match="signed floor"):
        cb.SignedGetSession(_Recorder(Venue()), cb.GetSigner(KEY_ID, rsa_key), gap_s=gap)
    cb.SignedGetSession(_Recorder(Venue()), cb.GetSigner(KEY_ID, rsa_key), gap_s=0.25)


def test_a_signed_session_spaces_its_gets_by_its_gap_and_closes_as_a_context(
    rsa_key: Any,
) -> None:
    v = _account_venue()
    clock = Clock()

    class Closing(_Recorder):
        def close(self) -> None:
            self.venue.close()

    rec = Closing(v)
    with cb.SignedGetSession(rec, cb.GetSigner(KEY_ID, rsa_key), clock=clock.now,
                             sleep=clock.sleep, gap_s=1.0) as sess:  # fmt: skip
        assert cb.account_problem(sess) is None
    assert clock.slept == [1.0] and v.closed  # the two account reads, 1 s apart; then closed


def test_a_signed_backfill_spaces_its_account_reads_by_its_throttle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rsa_key: Any
) -> None:
    _seed_hold(tmp_path)
    clock = Clock()
    v = _account_venue()
    v.live = {HOLD_EV: live_ladder(HOLD_EV)}
    asked: list[tuple[float, str]] = []
    real = v.get

    def timed(url: str) -> _Resp:
        asked.append((clock.t, urlsplit(url).path))
        return real(url)

    v.get = timed  # type: ignore[method-assign]
    assert _signed_cli(tmp_path, v, monkeypatch, rsa_key, clock=clock) == script.EXIT_OK
    (t1, p1), (t2, p2) = asked[:2]
    assert p1.endswith("/account/limits") and p2.endswith("/account/endpoint_costs")
    assert t2 - t1 >= 1.0  # the 1 s signed default, not the 0.25 s floor


# ── #2752 review: startup 429, the capture's lock, the account reads' hook ───────────────

#: ``/proc/locks`` on gmk, 2026-10-29 (verbatim head) plus a WRITE lock on the capture's lock
#: file (dev 103:06, inode 35673761, as gmk's stat reports it) and a blocked waiter.
PROC_LOCKS = """1: FLOCK  ADVISORY  READ 75909 103:06:37815897 0 EOF
2: FLOCK  ADVISORY  READ 75909 103:06:37815896 0 EOF
3: FLOCK  ADVISORY  WRITE 3249727 103:06:35673761 0 EOF
4: -> FLOCK  ADVISORY  WRITE 3249800 103:06:35673762 0 EOF
"""


@pytest.mark.parametrize(("ino", "held"), [
    (35673761, True),  # the WRITE lock line
    (35673762, False),  # only a blocked waiter: held by no one
    (35673760, False),
])  # fmt: skip
def test_the_proc_locks_parser(ino: int, held: bool) -> None:
    assert script.locks_hold(PROC_LOCKS, f"103:06:{ino}") is held
    assert script.locks_hold(PROC_LOCKS, "103:07:35673761") is False  # another device


@pytest.mark.parametrize(("held", "busy"), [(True, True), (None, True), (False, False)])
def test_a_held_capture_lock_is_busy(tmp_path: Path, held: Any, busy: bool) -> None:
    """A hand-run recovery capture holds the lock with its unit inactive (tau, #2752)."""
    seen: list[Path] = []
    w, _, _ = _watch(tmp_path, lock=lambda path: (seen.append(path), held)[1])
    assert (w.capture_busy() is not None) is busy
    assert seen == [script.cap.DEFAULT_LOCK_PATH]


def test_the_lock_reader_never_takes_the_lock_and_reads_absent_as_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fcntl

    monkeypatch.setattr(fcntl, "flock", lambda *a: (_ for _ in ()).throw(AssertionError("taken")))
    assert _REAL_READERS[3](tmp_path / "absent.lock") is False
    lock = tmp_path / "c.lock"
    lock.write_text("")
    st = os.stat(lock)
    row = f"9: FLOCK  ADVISORY  WRITE 1 {script.lock_ident(st)} 0 EOF"
    real_read = Path.read_text

    def proc(self: Path, *a: Any, **k: Any) -> str:
        if str(self) == "/proc/locks":
            return row + "\n"
        return real_read(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", proc)
    assert _REAL_READERS[3](lock) is True


def test_a_lock_ident_is_majmin_hex_and_the_inode() -> None:
    st = os.stat_result((0o100664, 35673761, 0, 1, 0, 0, 0, 0, 0, 0))
    ident = script.lock_ident(st)
    assert ident.endswith(":35673761") and ident.count(":") == 2


def test_the_watch_matches_the_captures_startup_429_line() -> None:
    line = (f"{script.cap._TAG} {script.cap.STARTUP_429_LINE}: /account/limits answered 429; "
            "wrote /x/crypto_determinations.429-TRIPPED")  # fmt: skip
    assert script.journal_429(script.CAPTURE_UNIT, line) == "its own HTTP 429"
    assert script.journal_429(script.CAPTURE_UNIT, "x " + line) is None  # anchored


def test_the_account_reads_each_wait_on_the_hook(rsa_key: Any) -> None:
    v = _account_venue()
    rec = _Recorder(v)
    calls: list[int] = []
    sess = cb.SignedGetSession(rec, cb.GetSigner(KEY_ID, rsa_key))
    assert cb.account_problem(sess, before=lambda: calls.append(len(rec.sent))) is None
    assert calls == [0, 1]  # before EACH read, not once before both


@pytest.mark.parametrize("which", ["limits", "costs"])
def test_a_429_on_an_account_read_is_rate_limited_not_a_refusal(rsa_key: Any, which: str) -> None:
    v = _account_venue(**{which: _Resp(429, None)})
    sess = cb.SignedGetSession(_Recorder(v), cb.GetSigner(KEY_ID, rsa_key))
    with pytest.raises(cb.AccountRateLimited, match="answered 429"):
        cb.account_problem(sess)


def test_a_signed_backfill_429_at_startup_writes_its_own_trip_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rsa_key: Any, capsys
) -> None:
    rc = _signed_cli(tmp_path, _account_venue(limits=_Resp(429, None)), monkeypatch, rsa_key)
    out = capsys.readouterr().out
    assert rc == script.EXIT_RATE_LIMITED and "RATE LIMITED at the --signed startup check" in out
    assert (
        (tmp_path / "train" / "backfill.429-TRIPPED").read_text().endswith(f"{script.TRIP_LINE}\n")
    )


def test_a_network_error_in_the_backfills_account_check_is_a_recorded_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rsa_key: Any, capsys
) -> None:
    v = _account_venue()
    real = v.get

    def boom(url: str) -> _Resp:
        if "/account/" in url:
            raise ConnectionError("down")
        return real(url)

    v.get = boom  # type: ignore[method-assign]
    rc = _signed_cli(tmp_path, v, monkeypatch, rsa_key)
    out = capsys.readouterr()
    assert rc == script.EXIT_BREAKER and "STARTUP-FAILURE" in out.out and "Traceback" not in out.err


def test_the_signed_allowlist_refusal_is_the_captures_hard_stop() -> None:
    from sibyl.research import crypto_determinations as cd

    assert issubclass(cb.ForbiddenRequest, cd.ForbiddenRequest)

    class Refusing:
        def get(self, url: str) -> Any:
            raise cb.ForbiddenRequest(url)

    with pytest.raises(cb.ForbiddenRequest):  # never a recorded network error
        cd.fetch_event(Refusing(), "KXBTC-26OCT2903")  # type: ignore[arg-type]


@pytest.mark.parametrize("err", [ZeroDivisionError("a code bug"), KeyError("x")])
def test_a_code_bug_in_the_backfills_account_check_crashes_with_its_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rsa_key: Any, err: Exception
) -> None:
    """tau, #2752: only a TRANSPORT failure is a recorded network stop (exit 3, retried by the
    loop); a code bug propagates, never disguised as a network error."""

    def bug(*a: Any, **k: Any) -> Any:
        raise err

    monkeypatch.setattr(cb, "account_problem", bug)
    with pytest.raises(type(err)):
        _signed_cli(tmp_path, _account_venue(), monkeypatch, rsa_key)


def test_an_httpx_timeout_in_the_backfills_account_check_is_a_recorded_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rsa_key: Any, capsys
) -> None:
    import httpx

    def timeout(*a: Any, **k: Any) -> Any:
        raise httpx.ReadTimeout("slow")

    monkeypatch.setattr(cb, "account_problem", timeout)
    assert _signed_cli(tmp_path, _account_venue(), monkeypatch, rsa_key) == script.EXIT_BREAKER
    assert (
        "STARTUP-FAILURE: the --signed account check failed: ReadTimeout" in capsys.readouterr().out
    )


def test_the_train_determination_captures_429_file_stops_the_backfill(tmp_path: Path) -> None:
    """The other bulk job's own 429 (one IP): the backfill refuses on it, asking nothing."""
    from sibyl.research import crypto_train_determinations as ctd

    trip = ctd.train_paths(tmp_path / "root").trip
    trip.parent.mkdir(parents=True)
    trip.write_text("2026-10-29T20:00:00+00:00 HTTP 429 from the venue (TRAIN determinations)\n")
    v = Venue(live={CLI_EVENT: live_ladder(CLI_EVENT)})
    assert cli(tmp_path, v, "--skip-recorder-check") == script.EXIT_TRIPWIRE
    assert v.urls == []
