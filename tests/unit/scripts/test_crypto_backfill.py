"""The crypto historical backfill (``sibyl.research.crypto_backfill`` and
``scripts/crypto_backfill.py``): the allowlist, live -> historical routing, the two candle
schemas, the rung filter, resume and widening, the request cap, 429 pacing (retry, backoff,
the adaptive gap) and the backfill's OWN trip file, the recorder refusal, plan mode and the
import boundary. FAKES ONLY: no Kalshi, no gmk, no
systemctl.

Venue objects are the venue's bytes from public GETs probed on 2026-10-27
(``fixtures/crypto_backfill_probe_2026-10-27.json``: each ladder trimmed to its two tails and
the seven rungs around the YES rung; candles trimmed to four per path)."""

from __future__ import annotations

import copy
import importlib.util
import json
import subprocess
import sys
from datetime import UTC, date, datetime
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


def _retick(markets: list[dict], src: str, dst: str) -> list[dict]:
    out = copy.deepcopy(markets)
    for m in out:
        m["ticker"] = m["ticker"].replace(src, dst, 1)
        m["event_ticker"] = dst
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


def run(venue: Venue, root: Path, events: list[str], **kw: Any) -> cb.RunResult:
    max_requests = kw.pop("max_requests", 500)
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
])  # fmt: skip
def test_the_four_allowed_gets_pass(url: str) -> None:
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
    f"{B}/markets/candlesticks?market_tickers={T}",  # the batch path: not allowed
    f"{B}/historical/cutoff",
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


def test_no_order_client_signer_or_key_is_reachable() -> None:
    for path in (_SCRIPT, _MODULE):
        text = path.read_text()
        for needle in (
            "sibyl.exchanges",
            "KALSHI_API_KEY",
            "private_key",
            "sign(",
            "Authorization",
        ):
            assert needle not in text, (path.name, needle)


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
    res = cb.backfill([LIVE_EVENT], client=c, store=cb.BackfillStore(tmp_path),
                      log=cb.EventsLog(tmp_path / "events.jsonl"), rungs=2)  # fmt: skip
    assert res.completed == 1 and not res.rate_limited
    assert v.urls[1] == v.urls[2]  # the SAME request, asked again
    assert want in clock.slept and cb.BACKOFF_BASE_S not in clock.slept
    assert c.http_429 == 1 and res.candles_pulled == 2
    assert res.requests == len(v.urls) == 1 + 1 + 2  # listing, the 429, two candle GETs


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
    reserve = cb.event_reserve("KXBTC", cb.EventState(None), 1)
    rc = cli(tmp_path, v, "--rungs-near-money", "1", "--max-requests", str(reserve),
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
    res = run(v, tmp_path, [LIVE_EVENT], rungs=3)
    assert v.kinds() == ["live-listing"] + ["live-candles"] * 3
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
    assert not skipped["candles_pulled"] and skipped["candle_skip_reason"] == cb.SKIP_NOT_NEAR
    assert skipped["strike_type"] == "less" and skipped["floor_strike"] is None
    assert json.loads(yes["raw_json"])["ticker"] == yes["ticker"]
    candles = _candles_file(tmp_path, LIVE_EVENT)
    assert len(candles) == 3 * len(_FIX["live_candles"]["candlesticks"])
    assert {c["ticker"] for c in candles} == pulled
    # the candle window is the event's min open_time .. max close_time
    q = dict(parse_qsl(urlsplit(v.urls[1]).query))
    assert int(q["start_ts"]) == int(datetime(2026, 10, 23, 20, tzinfo=UTC).timestamp())
    assert int(q["end_ts"]) == int(datetime(2026, 10, 24, 21, tzinfo=UTC).timestamp())


def test_the_yes_rung_is_always_pulled() -> None:
    rows = live_ladder()
    assert f"{LIVE_EVENT}-B80375" in cb.select_rungs(rows, 1)
    # a YES rung far from the scalar (an anomalous ladder) is still pulled
    for m in rows:
        m["result"] = "yes" if m["ticker"].endswith("T91249.99") else "no"
    assert cb.select_rungs(rows, 1) == {f"{LIVE_EVENT}-B80375", f"{LIVE_EVENT}-T91249.99"}
    assert cb.select_rungs(rows, None) == {m["ticker"] for m in rows}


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
    res = run(v, tmp_path, [HIST_EVENT], rungs=2)
    assert v.kinds() == ["live-listing", "hist-listing", "hist-candles", "hist-candles"]
    assert res.completed == 1
    rows = _markets_file(tmp_path, HIST_EVENT)
    assert {r["source"] for r in rows} == {"historical"}
    assert {r["ticker"] for r in rows if r["candles_pulled"]} == {
        f"{HIST_EVENT}-B64875", f"{HIST_EVENT}-B65125"}  # fmt: skip
    assert {c["source"] for c in _candles_file(tmp_path, HIST_EVENT)} == {"historical"}


def test_a_live_candle_404_falls_back_to_historical(tmp_path: Path) -> None:
    v = Venue(live={LIVE_EVENT: live_ladder()})
    v.live_404 = {f"{LIVE_EVENT}-B80375"}
    run(v, tmp_path, [LIVE_EVENT], rungs=1)
    assert v.kinds() == ["live-listing", "live-candles", "hist-candles"]
    row = next(r for r in _markets_file(tmp_path, LIVE_EVENT) if r["candles_pulled"])
    assert row["source"] == "live" and row["candle_source"] == "historical"


def test_pagination_follows_the_cursor(tmp_path: Path) -> None:
    v = Venue(live={LIVE_EVENT: live_ladder()}, page=4)
    run(v, tmp_path, [LIVE_EVENT], rungs=1)
    assert v.kinds()[:3] == ["live-listing"] * 3
    cursors = [dict(parse_qsl(urlsplit(u).query)).get("cursor") for u in v.urls[:3]]
    assert cursors == [None, "4", "8"]
    assert len(_markets_file(tmp_path, LIVE_EVENT)) == 9


def test_a_truncated_listing_is_an_error_and_writes_nothing(tmp_path: Path) -> None:
    v = Venue(live={LIVE_EVENT: live_ladder()}, page=2)  # 9 markets need 5 pages > MAX_PAGES
    res = run(v, tmp_path, [LIVE_EVENT], rungs=1)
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
    res = run(v, tmp_path, [LIVE_EVENT], rungs=2)
    assert [o.outcome for o in res.failures] == [cb.OUT_DRIFT]
    assert not cb.BackfillStore(tmp_path).markets_path(LIVE_EVENT).exists()
    assert cb.EventsLog(tmp_path / "events.jsonl").read()[-1]["outcome"] == cb.OUT_DRIFT


def test_a_market_missing_its_strike_is_drift(tmp_path: Path) -> None:
    ladder = live_ladder()
    del ladder[3]["floor_strike"]
    res = run(Venue(live={LIVE_EVENT: ladder}), tmp_path, [LIVE_EVENT], rungs=2)
    assert [o.outcome for o in res.failures] == [cb.OUT_DRIFT]


# ── outcomes ───────────────────────────────────────────────────────────────────────────────


def test_a_pending_event_writes_nothing_and_is_asked_again(tmp_path: Path) -> None:
    ladder = live_ladder()
    ladder[0]["status"] = "closed"
    v = Venue(live={LIVE_EVENT: ladder})
    res = run(v, tmp_path, [LIVE_EVENT], rungs=2)
    assert [o.outcome for o in res.outcomes] == [cb.OUT_PENDING] and v.kinds() == ["live-listing"]
    assert not cb.BackfillStore(tmp_path).markets_path(LIVE_EVENT).exists()
    v.live[LIVE_EVENT] = live_ladder()
    assert run(v, tmp_path, [LIVE_EVENT], rungs=2).completed == 1


def test_an_unlisted_event_is_terminal_unless_retried(tmp_path: Path) -> None:
    v = Venue()
    res = run(v, tmp_path, [LIVE_EVENT], rungs=2)
    assert [o.outcome for o in res.outcomes] == [cb.OUT_UNLISTED]
    assert v.kinds() == ["live-listing", "hist-listing"]
    again = run(v, tmp_path, [LIVE_EVENT], rungs=2)
    assert again.skipped_terminal == 1 and len(v.urls) == 2
    run(v, tmp_path, [LIVE_EVENT], rungs=2, retry_unlisted=True)
    assert len(v.urls) == 4


def test_an_anomalous_partition_is_stored_once_and_logged(tmp_path: Path) -> None:
    ladder = live_ladder()
    ladder[0]["result"] = "yes"  # two YES
    v = Venue(live={LIVE_EVENT: ladder})
    res = run(v, tmp_path, [LIVE_EVENT], rungs=2)
    assert res.completed == 1 and [a.outcome for a in res.anomalies] == [cb.OUT_ANOMALOUS]
    rows = _markets_file(tmp_path, LIVE_EVENT)
    assert {r["partition_verdict"] for r in rows} == {"anomalous"}
    assert cb.EventsLog(tmp_path / "events.jsonl").read()[-1]["outcome"] == cb.OUT_ANOMALOUS
    n = len(v.urls)
    again = run(v, tmp_path, [LIVE_EVENT], rungs=2)
    assert again.skipped_complete == 1 and not again.anomalies and len(v.urls) == n


@pytest.mark.parametrize(("status", "trips"), [(500, True), (503, True), (499, False),
                                               (404, False)])  # fmt: skip
def test_a_5xx_streak_trips_the_breaker(tmp_path: Path, status: int, trips: bool) -> None:
    v = Venue(status={"/markets?": status})
    events = [f"KXBTC-26OCT24{h:02d}" for h in range(10)]
    res = run(v, tmp_path, events, rungs=2, max_consecutive_failures=3)
    assert res.breaker_tripped is trips
    assert len(v.urls) == (3 if trips else 10)


# ── resume, idempotency, widening ──────────────────────────────────────────────────────────


def test_a_second_run_makes_zero_requests_for_complete_events(tmp_path: Path) -> None:
    v = Venue(live={LIVE_EVENT: live_ladder()}, hist={HIST_EVENT: hist_ladder()})
    run(v, tmp_path, [LIVE_EVENT, HIST_EVENT], rungs=3)
    n = len(v.urls)
    res = run(v, tmp_path, [LIVE_EVENT, HIST_EVENT], rungs=3)
    assert len(v.urls) == n and res.requests == 0 and res.skipped_complete == 2
    # a NARROWER filter is already covered
    assert run(v, tmp_path, [LIVE_EVENT], rungs=1).skipped_complete == 1 and len(v.urls) == n


def test_an_interrupted_event_is_redone_whole_and_identically(tmp_path: Path) -> None:
    v = Venue(live={LIVE_EVENT: live_ladder()})
    run(v, tmp_path, [LIVE_EVENT], rungs=3)
    store = cb.BackfillStore(tmp_path)
    first_m, first_c = _markets_file(tmp_path, LIVE_EVENT), _candles_file(tmp_path, LIVE_EVENT)
    store.markets_path(LIVE_EVENT).unlink()  # the candles were written, the record was not
    n = len(v.urls)
    run(v, tmp_path, [LIVE_EVENT], rungs=3)
    assert v.kinds()[n:] == ["live-listing"] + ["live-candles"] * 3
    drop = lambda rows: [{k: x for k, x in r.items() if k != "fetched_at"} for r in rows]  # noqa: E731
    assert drop(_markets_file(tmp_path, LIVE_EVENT)) == drop(first_m)
    assert _candles_file(tmp_path, LIVE_EVENT) == first_c
    assert not [p for p in store.markets_path(LIVE_EVENT).parent.iterdir() if p.suffix == ".tmp"]


def test_a_wider_filter_pulls_only_the_newly_included_rungs(tmp_path: Path) -> None:
    v = Venue(live={LIVE_EVENT: live_ladder()})
    run(v, tmp_path, [LIVE_EVENT], rungs=2)
    before = _candles_file(tmp_path, LIVE_EVENT)
    n = len(v.urls)
    res = run(v, tmp_path, [LIVE_EVENT], rungs=4)
    assert v.kinds()[n:] == ["live-candles"] * 2  # no listing, two new rungs
    assert res.completed == 1 and res.candles_pulled == 2
    rows = _markets_file(tmp_path, LIVE_EVENT)
    assert sum(r["candles_pulled"] for r in rows) == 4
    after = _candles_file(tmp_path, LIVE_EVENT)
    assert len(after) == 2 * len(before) and all(c in after for c in before)
    assert run(v, tmp_path, [LIVE_EVENT], rungs=4).skipped_complete == 1


def test_another_period_is_refused_and_keeps_the_stored_candles(tmp_path: Path) -> None:
    v = Venue(live={LIVE_EVENT: live_ladder()})
    run(v, tmp_path, [LIVE_EVENT], rungs=1, period=1)
    before_c, before_m = _candles_file(tmp_path, LIVE_EVENT), _markets_file(tmp_path, LIVE_EVENT)
    n = len(v.urls)
    res = run(v, tmp_path, [LIVE_EVENT], rungs=1, period=60)
    assert len(v.urls) == n and res.requests == 0 and res.completed == 0
    assert [o.outcome for o in res.outcomes] == [cb.OUT_PERIOD_MISMATCH]
    assert res.failures and res.failures[0].outcome == cb.OUT_PERIOD_MISMATCH
    assert _candles_file(tmp_path, LIVE_EVENT) == before_c
    assert _markets_file(tmp_path, LIVE_EVENT) == before_m
    # a refused event spends nothing, so it never trips the cap, however small the budget
    res = run(v, tmp_path, [LIVE_EVENT], rungs=1, period=60, max_requests=1)
    assert not res.cap_reached and [o.outcome for o in res.outcomes] == [cb.OUT_PERIOD_MISMATCH]
    p = cb.plan([LIVE_EVENT], store=cb.BackfillStore(tmp_path),
                log=cb.EventsLog(tmp_path / "events.jsonl"), rungs=1, period=60)  # fmt: skip
    assert p.period_mismatch == 1 and p.candles_exact == 0 and p.stored_partial == 0


def test_replace_period_swaps_every_stored_rung_to_the_new_period(tmp_path: Path) -> None:
    v = Venue(live={LIVE_EVENT: live_ladder()})
    run(v, tmp_path, [LIVE_EVENT], rungs=3, period=1)
    n = len(v.urls)
    res = run(v, tmp_path, [LIVE_EVENT], rungs=1, period=60, replace_period=True)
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
    assert run(v, tmp_path, [LIVE_EVENT], rungs=1, period=60).skipped_complete == 1


@pytest.mark.parametrize("crash", ["write_candles", "write_markets"])
def test_a_crash_between_the_two_writes_of_a_widen_is_repaired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, crash: str
) -> None:
    v = Venue(live={LIVE_EVENT: live_ladder()})
    run(v, tmp_path, [LIVE_EVENT], rungs=2)
    real = getattr(cb.BackfillStore, crash)

    def boom(self: cb.BackfillStore, event: str, rows: list) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(cb.BackfillStore, crash, boom)
    with pytest.raises(OSError):
        run(v, tmp_path, [LIVE_EVENT], rungs=4)
    monkeypatch.setattr(cb.BackfillStore, crash, real)
    # whichever write died, the markets file claims nothing the candles file lacks
    assert not cb.BackfillStore(tmp_path).state(LIVE_EVENT, rungs=2, period=1).unverified
    n = len(v.urls)
    res = run(v, tmp_path, [LIVE_EVENT], rungs=4)
    assert res.completed == 1 and v.kinds()[n:] == ["live-candles"] * 2
    rows = _markets_file(tmp_path, LIVE_EVENT)
    want = {r["ticker"] for r in rows if r["candles_pulled"]}
    candles = _candles_file(tmp_path, LIVE_EVENT)
    assert len(want) == 4 and {c["ticker"] for c in candles} == want
    keys = [(c["ticker"], c["end_period_ts"]) for c in candles]
    assert len(keys) == len(set(keys))  # no duplicated rows from the half-written widen


def test_a_crash_inside_replace_period_never_leaves_a_lying_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tau's #2724 repro: --replace-period dropped the period-60 rows and wrote the candles
    file, then died before the markets write; the old markets file still claimed period 60
    and the rerun at 60 skipped as complete with ZERO rows at 60."""
    v = Venue(hist={HIST_EVENT: hist_ladder()})
    run(v, tmp_path, [HIST_EVENT], rungs=3, period=60)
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
        run(v, tmp_path, [HIST_EVENT], rungs=3, period=1, replace_period=True)
    monkeypatch.setattr(cb.BackfillStore, "write_candles", real_c)
    monkeypatch.setattr(cb.BackfillStore, "write_markets", real_m)
    assert calls == ["markets", "candles"]  # the claims were withdrawn BEFORE the candles write
    assert {c["period_interval"] for c in _candles_file(tmp_path, HIST_EVENT)} == {1}
    # the markets file on disk claims nothing at 60 any more
    assert not [r for r in _markets_file(tmp_path, HIST_EVENT)
                if r["candles_pulled"] and r["candle_period"] == 60]  # fmt: skip
    st = store.state(HIST_EVENT, rungs=3, period=60)
    assert not st.complete and st.missing == claimed
    n = len(v.urls)
    res = run(v, tmp_path, [HIST_EVENT], rungs=3, period=60)
    assert res.skipped_complete == 0 and res.completed == 1
    assert v.kinds()[n:] == ["hist-candles"] * len(claimed)  # the rungs, no listing
    candles = _candles_file(tmp_path, HIST_EVENT)
    assert {c["period_interval"] for c in candles} == {60}
    per = {t: sum(c["ticker"] == t for c in candles) for t in claimed}
    rows = {r["ticker"]: r for r in _markets_file(tmp_path, HIST_EVENT)}
    assert all(rows[t]["candles_pulled"] and rows[t]["candle_period"] == 60
               and rows[t]["candle_count"] == per[t] > 0 for t in claimed)  # fmt: skip
    again = run(v, tmp_path, [HIST_EVENT], rungs=3, period=60)
    assert again.skipped_complete == 1 and again.requests == 0


def test_a_claim_the_candles_file_does_not_back_is_redone_not_trusted(tmp_path: Path) -> None:
    """THE INVARIANT, checked on a store no run of this code leaves behind (a crash under the
    pre-fix ordering, or a hand-damaged file): ``candles_pulled`` with ``candle_count`` rows at
    ``candle_period`` must be backed by exactly that many rows in the candles file."""
    v = Venue(live={LIVE_EVENT: live_ladder()})
    run(v, tmp_path, [LIVE_EVENT], rungs=3)
    store = cb.BackfillStore(tmp_path)
    near = sorted(cb.select_rungs(_markets_file(tmp_path, LIVE_EVENT), 1))
    rows = _markets_file(tmp_path, LIVE_EVENT)
    far = sorted(r["ticker"] for r in rows if r["candles_pulled"] and r["ticker"] not in near)
    assert far
    full = _candles_file(tmp_path, LIVE_EVENT)
    # 1. a selected rung's rows vanish: redone alone, no listing
    store.write_candles(LIVE_EVENT, [c for c in full if c["ticker"] != near[0]])
    st = store.state(LIVE_EVENT, rungs=3, period=1)
    assert not st.complete and st.unverified == {near[0]} and st.missing == {near[0]}
    n = len(v.urls)
    res = run(v, tmp_path, [LIVE_EVENT], rungs=3)
    assert res.completed == 1 and v.kinds()[n:] == ["live-candles"]
    assert _candles_file(tmp_path, LIVE_EVENT) == full
    # 2. a claimed rung holds one row too few: a count, not a presence, check
    store.write_candles(LIVE_EVENT, [c for c in full if c != next(
        c for c in full if c["ticker"] == far[0])])  # fmt: skip
    assert store.state(LIVE_EVENT, rungs=3, period=1).unverified == {far[0]}
    # 3. ... and a narrower filter that does not select it withdraws the claim (zero GETs)
    n = len(v.urls)
    res = run(v, tmp_path, [LIVE_EVENT], rungs=1)
    assert res.completed == 1 and len(v.urls) == n
    after = {r["ticker"]: r for r in _markets_file(tmp_path, LIVE_EVENT)}
    assert after[far[0]]["candles_pulled"] is False
    assert after[far[0]]["candle_skip_reason"] == cb.SKIP_UNVERIFIED
    assert far[0] not in {c["ticker"] for c in _candles_file(tmp_path, LIVE_EVENT)}
    st = store.state(LIVE_EVENT, rungs=1, period=1)
    assert st.complete and not st.unverified
    # 4. rows at another period than the claim do not back it
    store.write_candles(LIVE_EVENT, [dict(c, period_interval=60)
                                     for c in _candles_file(tmp_path, LIVE_EVENT)])  # fmt: skip
    st = store.state(LIVE_EVENT, rungs=1, period=1)
    assert not st.complete and not st.other_period and st.unverified


def test_an_archived_rung_with_zero_candles_is_a_verified_claim(tmp_path: Path) -> None:
    empty = {"ticker": "x", "candlesticks": []}
    v = Venue(hist={HIST_EVENT: hist_ladder()}, hist_candles=empty)
    run(v, tmp_path, [HIST_EVENT], rungs=2)
    rows = [r for r in _markets_file(tmp_path, HIST_EVENT) if r["candles_pulled"]]
    assert rows and all(r["candle_count"] == 0 for r in rows)
    assert _candles_file(tmp_path, HIST_EVENT) == []
    assert cb.BackfillStore(tmp_path).state(HIST_EVENT, rungs=2, period=1).complete
    n = len(v.urls)
    assert run(v, tmp_path, [HIST_EVENT], rungs=2).skipped_complete == 1 and len(v.urls) == n


def test_a_markets_file_without_a_candles_file_is_not_complete(tmp_path: Path) -> None:
    v = Venue(live={LIVE_EVENT: live_ladder()})
    run(v, tmp_path, [LIVE_EVENT], rungs=2)
    store = cb.BackfillStore(tmp_path)
    store.candles_path(LIVE_EVENT).unlink()
    assert not store.state(LIVE_EVENT, rungs=2, period=1).complete
    n = len(v.urls)
    res = run(v, tmp_path, [LIVE_EVENT], rungs=2)
    assert res.completed == 1 and v.kinds()[n:] == ["live-listing"] + ["live-candles"] * 2
    assert store.candles_path(LIVE_EVENT).exists()


# ── the cap ────────────────────────────────────────────────────────────────────────────────


def test_never_starts_an_event_it_cannot_finish(tmp_path: Path) -> None:
    v = Venue(live={LIVE_EVENT: live_ladder()})
    # rungs=2 -> 2 + the YES rung, each up to 2 GETs (live, then the archive on a 404)
    reserve = cb.LISTING_RESERVE + 2 * 3
    assert cb.event_reserve("KXBTC", cb.EventState(None), 2) == reserve
    res = run(v, tmp_path, [LIVE_EVENT], rungs=2, max_requests=reserve - 1)
    assert res.cap_reached and v.urls == [] and res.requests == 0
    res = run(v, tmp_path, [LIVE_EVENT], rungs=2, max_requests=reserve)
    assert res.completed == 1 and not res.cap_reached


def test_a_live_listed_event_whose_candles_404_fits_its_reserve(tmp_path: Path) -> None:
    ladder = live_ladder()
    reserve = cb.event_reserve("KXBTC", cb.EventState(None), 8)
    v = Venue(live={LIVE_EVENT: ladder})
    v.live_404 = {m["ticker"] for m in ladder}  # every candle: live 404, then the archive
    res = run(v, tmp_path / "a", [LIVE_EVENT], rungs=8, max_requests=reserve)
    assert res.completed == 1 and not res.cap_reached
    pulled = sum(r["candles_pulled"] for r in _markets_file(tmp_path / "a", LIVE_EVENT))
    assert v.kinds().count("live-candles") == v.kinds().count("hist-candles") == pulled
    v2 = Venue(live={LIVE_EVENT: ladder})
    v2.live_404 = set(v.live_404)
    res = run(v2, tmp_path / "b", [LIVE_EVENT], rungs=8, max_requests=reserve - 1)
    assert res.cap_reached and v2.urls == []  # refused before the first GET, nothing wasted


def test_a_widen_reserves_two_gets_per_live_listed_market(tmp_path: Path) -> None:
    ladder = live_ladder()
    v = Venue(live={LIVE_EVENT: ladder})
    run(v, tmp_path, [LIVE_EVENT], rungs=2)
    v.live_404 = {m["ticker"] for m in ladder}
    state = cb.BackfillStore(tmp_path).state(LIVE_EVENT, rungs=4, period=1)
    assert len(state.missing) == 2 and cb.event_reserve("KXBTC", state, 4) == 4
    n = len(v.urls)
    res = run(v, tmp_path, [LIVE_EVENT], rungs=4, max_requests=3)
    assert res.cap_reached and len(v.urls) == n
    res = run(v, tmp_path, [LIVE_EVENT], rungs=4, max_requests=4)
    assert res.completed == 1 and v.kinds()[n:] == ["live-candles", "hist-candles"] * 2


def test_the_cap_stops_between_events_newest_kept(tmp_path: Path) -> None:
    e2 = "KXBTC-26OCT2418"
    v = Venue(live={LIVE_EVENT: live_ladder(), e2: live_ladder(e2)})
    # e2 spends 3 (a listing, two candle rungs); 1 short of LIVE_EVENT's reserve remains
    budget = cb.event_reserve("KXBTC", cb.EventState(None), 2) + 2
    res = run(v, tmp_path, [e2, LIVE_EVENT], rungs=2, max_requests=budget)
    assert res.cap_reached and res.completed == 1 and res.requests == 3
    assert cb.BackfillStore(tmp_path).markets_path(e2).exists()
    assert not cb.BackfillStore(tmp_path).markets_path(LIVE_EVENT).exists()


def test_a_full_ladder_over_the_budget_asks_no_candles(tmp_path: Path) -> None:
    v = Venue(live={LIVE_EVENT: live_ladder()})
    store = cb.BackfillStore(tmp_path)
    c = client(v, max_requests=5)
    res = cb.process_event(c, store, LIVE_EVENT, cb.EventState(None), rungs=None, period=1)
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
        res = cb.process_event(c, store, event, cb.EventState(None), rungs=None, period=1)
        assert (res.outcome == "complete") is ok, (max_requests, res)
        assert store.markets_path(event).exists() is ok


# ── the script ─────────────────────────────────────────────────────────────────────────────

OK_UNIT = {"LoadState": "loaded", "ActiveState": "active", "ExecMainStatus": "0"}


def cli(tmp_path: Path, venue: Venue | None, *extra: str, show: Any = None,
        built: list | None = None) -> int:  # fmt: skip
    def factory() -> Venue:
        if venue is None:
            raise AssertionError("no client may be built")
        if built is not None:
            built.append(1)
        return venue

    clock = Clock()
    argv = ["--start", "2026-10-25", "--end", "2026-10-25", "--series", "KXBTC",
            "--root", str(tmp_path / "root"), "--own-trip-file", str(tmp_path / "trip"),
            "--peer-trip-file", str(tmp_path / "capture"), *extra]  # fmt: skip
    return script.main(argv, now=CLI_NOW, client_factory=factory,
                       systemctl_show=show or (lambda unit: dict(OK_UNIT)),
                       clock=clock.now, sleep=clock.sleep)  # fmt: skip


def test_cli_runs_one_event_then_resumes_with_zero_requests(tmp_path: Path, capsys) -> None:
    v = Venue(live={CLI_EVENT: live_ladder(CLI_EVENT)})
    assert cli(tmp_path, v) == script.EXIT_OK
    pulled = min(cb.DEFAULT_RUNGS, 9)  # the trimmed ladder has 9 rungs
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
    capture = Path("/home/sibyl/sibyl/data/crypto_forward/crypto_determinations.429-TRIPPED")
    assert script.DEFAULT_PEER_TRIP_FILE == capture == script.cap.DEFAULT_TRIP_FILE
    assert script.DEFAULT_ROOT == Path("/home/sibyl/sibyl/data/crypto_backfill")
    assert script.DEFAULT_OWN_TRIP_FILE == script.DEFAULT_ROOT / "backfill.429-TRIPPED"
    assert script.DEFAULT_OWN_TRIP_FILE != capture
    assert script.cap.RECORDER_TRIPPED_STATUS == "3"
    args = script._parser().parse_args(["--start", "2026-10-25", "--end", "2026-10-25"])
    assert args.throttle_s == cb.DEFAULT_THROTTLE_S == 3.0
    assert args.max_429_retries == cb.DEFAULT_MAX_429_RETRIES == 4
    assert args.own_trip_file is None and args.peer_trip_file is None  # resolved in main()


def test_no_recorder_reads_the_backfills_trip_file() -> None:
    """The one-way yield, read-only against the recorders' registry: they stop on the
    capture's file and never on the backfill's."""
    from sibyl.research.weather_v4.book_registry import load_registry

    profiles = load_registry()
    assert profiles
    for name, prof in profiles.items():
        assert script.DEFAULT_OWN_TRIP_FILE not in prof.peer_trip_files, name
        assert not [t for t in prof.peer_trip_files if t.name == script.TRIP_FILE_NAME], name
    assert any(script.DEFAULT_PEER_TRIP_FILE in p.peer_trip_files for p in profiles.values())


def test_cli_the_own_trip_file_defaults_under_root(tmp_path: Path) -> None:
    v = Venue(live={CLI_EVENT: live_ladder(CLI_EVENT)}, status={"/candlesticks": 429})
    clock = Clock()
    root = tmp_path / "elsewhere"
    argv = ["--start", "2026-10-25", "--end", "2026-10-25", "--series", "KXBTC", "--root",
            str(root), "--peer-trip-file", str(tmp_path / "capture"), "--skip-recorder-check"]  # fmt: skip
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
    assert cli(tmp_path, v, "--rungs-near-money", "2") == script.EXIT_OK  # store it
    capsys.readouterr()

    def show(unit: str) -> None:
        raise AssertionError("plan reads no unit")

    argv = ["--start", "2026-10-24", "--end", "2026-10-25", "--series", "KXBTC", "--series",
            "KXETH", "--root", str(tmp_path / "root"), "--own-trip-file", str(tmp_path / "trip"),
            "--rungs-near-money", "4", "--plan"]  # fmt: skip

    def boom() -> None:
        raise AssertionError("plan built a client")

    assert script.main(argv, now=CLI_NOW, client_factory=boom, systemctl_show=show) == 0
    out = capsys.readouterr().out
    # 24 + 1 hours per series = 50 events; CLI_EVENT stored with 2 candle rungs, 4 wanted now
    assert "events=50 complete=0 terminal_skipped=0 stored_needing_candles=1 new=49" in out
    assert f"listing<={49 * cb.LISTING_RESERVE} (upper bound)" in out
    assert "candles_exact=2 (stored events)" in out
    assert f"candles_estimate~{49 * 4} (ESTIMATE" in out
    total = 49 * cb.LISTING_RESERVE + 2 + 49 * 4
    assert f"total~{total} max_requests=2000 fits=True" in out
    # the runtime: planned requests x the 3.0 s default throttle, 1476 s -> 0:25 (rounded up)
    assert total == 492
    assert ("PLAN runtime~0:25 (h:mm; 492 requests x throttle_s=3.0; EXCLUDES any 429 "
            "backoff and raised gap)") in out  # fmt: skip
    assert script.main([*argv, "--throttle-s", "8"], now=CLI_NOW, client_factory=boom,
                       systemctl_show=show) == 0  # fmt: skip
    assert "PLAN runtime~1:06 (h:mm; 492 requests x throttle_s=8.0;" in capsys.readouterr().out
    # a plan over the budget estimates the run the cap allows
    assert script.main([*argv, "--max-requests", "120"], now=CLI_NOW, client_factory=boom,
                       systemctl_show=show) == 0  # fmt: skip
    assert "PLAN runtime~0:06 (h:mm; 120 requests x" in capsys.readouterr().out


def test_cli_cap_exit_and_newest_first(tmp_path: Path) -> None:
    now = datetime(2026, 10, 25, 5, 31, tzinfo=UTC)  # hours 00 and 01 of Oct 25 are past
    e0, e1 = "KXBTC-26OCT2500", "KXBTC-26OCT2501"
    v = Venue(live={e0: live_ladder(e0), e1: live_ladder(e1)})
    clock = Clock()
    argv = ["--start", "2026-10-25", "--end", "2026-10-25", "--series", "KXBTC",
            "--root", str(tmp_path / "root"), "--own-trip-file", str(tmp_path / "trip"),
            "--peer-trip-file", str(tmp_path / "capture"),
            "--rungs-near-money", "2", "--max-requests", str(cb.LISTING_RESERVE + 2 * 3),
            "--skip-recorder-check"]  # fmt: skip
    rc = script.main(argv, now=now, client_factory=lambda: v, clock=clock.now, sleep=clock.sleep)
    assert rc == script.EXIT_CAP
    store = cb.BackfillStore(tmp_path / "root")
    assert store.markets_path(e1).exists() and not store.markets_path(e0).exists()


@pytest.mark.parametrize("extra", [
    ("--throttle-s", "0.1"),
    ("--max-requests", str(cb.MAX_REQUESTS_CEILING + 1)),
    ("--max-requests", "0"),
    ("--rungs-near-money", "-1"),
])  # fmt: skip
def test_cli_refuses_bad_arguments_asking_nothing(tmp_path: Path, extra: tuple[str, str]) -> None:
    assert cli(tmp_path, None, *extra) == script.EXIT_REFUSED


def test_cli_end_before_start_is_refused(tmp_path: Path) -> None:
    argv = ["--start", "2026-10-25", "--end", "2026-10-24", "--root", str(tmp_path)]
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
    assert cli(tmp_path, Venue(), "--rungs-near-money", "0") == script.EXIT_OK  # 0 == all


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
        ["--start", "2026-10-20", "--end", "2026-10-21", "--root", str(tmp_path / "root"),
         "--peer-trip-file", str(tmp_path / "another"), "--skip-recorder-check"]
    )  # fmt: skip
    assert rc == script.EXIT_TRIPWIRE
    assert f"{capture} exists" in capsys.readouterr().out


def test_a_symlinked_alias_of_a_peer_cannot_be_the_own_trip_file(tmp_path: Path) -> None:
    peer = tmp_path / "capture.429-TRIPPED"
    alias = tmp_path / "alias"
    alias.symlink_to(peer)
    rc = script.main(
        ["--start", "2026-10-20", "--end", "2026-10-21", "--root", str(tmp_path / "root"),
         "--own-trip-file", str(alias), "--peer-trip-file", str(peer), "--skip-recorder-check",
         "--plan"]
    )  # fmt: skip
    assert rc == script.EXIT_REFUSED
