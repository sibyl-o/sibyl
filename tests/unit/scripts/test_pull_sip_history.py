"""Tests for scripts/pull_sip_history.py — the SIP-history pull into an experiment store.

Every fetcher here is a stub, or the real ``EquityPriceFetcher`` with its HTTP client
swapped for an ``httpx.MockTransport``: no test reaches Alpaca (the unit suite also
runs under ``--disable-socket``).

Pinned:
  * the destination is never the live ``data/equities``, never under it (directly or
    through a symlinked parent), and never an existing directory, unless ``--resume``
    names a pull this tool started;
  * the feed is SIP whatever ``SIBYL_EQUITY_PRICE_FEED`` says, both on the fetcher and
    on the wire, and a fetcher on another feed is refused;
  * the store is the layout the trainer reads (``EquityDataStore(<dest>/store)``);
  * a resumed pull skips finished tickers, retries failed ones, and keeps the window
    it started with;
  * the finished pull writes a sha256sum manifest of exactly the price files and a
    summary of ok/missing tickers with each ticker's date range.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import stat
import sys
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pandas as pd
import pytest

from sibyl.domains.equities.data.price_fetcher import (
    FEED_CONSOLIDATED,
    FEED_IEX_SINGLE_EXCHANGE,
    PRICE_FEED_ENV_VAR,
)
from sibyl.domains.equities.data.store import EquityDataStore

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "pull_sip_history.py"


def _load():
    spec = importlib.util.spec_from_file_location("pull_sip_history", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["pull_sip_history"] = mod
    spec.loader.exec_module(mod)
    return mod


psh = _load()

START = date(2016, 1, 4)
END = date(2016, 1, 8)


def _frame(ticker: str, days: list[str]) -> pd.DataFrame:
    """A fetcher-shaped frame (what ``EquityPriceFetcher.fetch_daily`` returns)."""
    closes = [100.0 + i for i in range(len(days))]
    df = pd.DataFrame(
        {
            "date": pd.to_datetime([f"{d}T05:00:00Z" for d in days], utc=True),
            "open": closes,
            "high": [c + 1 for c in closes],
            "low": [c - 1 for c in closes],
            "close": closes,
            "volume": [1_000_000.0] * len(days),
            "vwap": closes,
        }
    )
    df.attrs["price_feed"] = FEED_CONSOLIDATED
    return df


_DAYS = ["2016-01-04", "2016-01-05", "2016-01-06", "2016-01-07", "2016-01-08"]


def _http_error(status: int, ticker: str = "X") -> httpx.HTTPStatusError:
    req = httpx.Request("GET", f"https://alpaca.invalid/v2/stocks/{ticker}/bars")
    return httpx.HTTPStatusError(
        f"HTTP {status}", request=req, response=httpx.Response(status, request=req)
    )


class StubFetcher:
    """``fetch_daily`` answers from a per-ticker script; a list is consumed in order."""

    def __init__(self, script: dict[str, Any] | None = None, *, feed: str = FEED_CONSOLIDATED):
        self.feed = feed
        self.volume_basis = "consolidated" if feed == FEED_CONSOLIDATED else "single_exchange_iex"
        self.script = dict(script or {})
        self.calls: list[tuple[str, date, date, bool]] = []
        self.closed = False

    async def fetch_daily(
        self, ticker: str, start: date, end: date, *, raise_on_error: bool = False
    ) -> pd.DataFrame:
        self.calls.append((ticker, start, end, raise_on_error))
        outcome = self.script.get(ticker, "ok")
        if isinstance(outcome, list):
            outcome = outcome.pop(0) if len(outcome) > 1 else outcome[0]
        if isinstance(outcome, BaseException):
            raise outcome
        if isinstance(outcome, pd.DataFrame):
            return outcome
        if outcome == "empty":
            return _frame(ticker, [])
        return _frame(ticker, _DAYS)

    async def close(self) -> None:
        self.closed = True

    def tickers_called(self) -> list[str]:
        return [c[0] for c in self.calls]


class Sleeps:
    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


@pytest.fixture
def live(tmp_path: Path) -> Path:
    p = tmp_path / "repo" / "data" / "equities"
    (p / "prices").mkdir(parents=True)
    (p / "prices" / "AAPL.parquet").write_bytes(b"live bytes")
    return p


def _run(
    argv: list[str],
    fetcher: StubFetcher,
    live: Path,
    sleeps: Sleeps | None = None,
    tickers: list[str] | None = None,
) -> int:
    rc: int = psh.main(
        argv,
        fetcher_factory=lambda: fetcher,
        sleep=sleeps or Sleeps(),
        live_stores=[live],
        tickers=tickers if tickers is not None else ["AAA", "BBB", "CCC"],
    )
    return rc


def _window(dest: Path) -> list[str]:
    return ["--dest", str(dest), "--start", START.isoformat(), "--end", END.isoformat()]


# ── the destination ──────────────────────────────────────────────────────────────────


class TestDestinationRefusals:
    def test_refuses_the_live_store_itself(self, live: Path) -> None:
        f = StubFetcher()
        assert _run(_window(live), f, live) == psh.EXIT_REFUSED
        assert f.calls == []
        assert (live / "prices" / "AAPL.parquet").read_bytes() == b"live bytes"

    def test_refuses_a_dest_under_the_live_store(self, live: Path) -> None:
        f = StubFetcher()
        dest = live / "sip_experiment"
        assert _run(_window(dest), f, live) == psh.EXIT_REFUSED
        assert f.calls == []
        assert not dest.exists()

    def test_refuses_a_dest_reached_through_a_symlink_into_the_live_store(
        self, live: Path, tmp_path: Path
    ) -> None:
        link = tmp_path / "innocent_name"
        link.symlink_to(live)
        f = StubFetcher()
        assert _run(_window(link / "sip"), f, live) == psh.EXIT_REFUSED
        assert f.calls == []
        assert not (live / "sip").exists()

    def test_refuses_an_ancestor_of_the_live_store(self, live: Path) -> None:
        f = StubFetcher()
        assert _run([*_window(live.parent), "--resume"], f, live) == psh.EXIT_REFUSED
        assert f.calls == []

    def test_a_sibling_of_the_live_store_is_allowed(self, live: Path) -> None:
        dest = live.parent / "equities_sip"
        assert _run(_window(dest), StubFetcher(), live) == psh.EXIT_OK
        assert (dest / "store" / "prices" / "AAA.parquet").is_file()

    def test_refuses_an_existing_dest(self, live: Path, tmp_path: Path) -> None:
        dest = tmp_path / "already_here"
        dest.mkdir()
        f = StubFetcher()
        assert _run(_window(dest), f, live) == psh.EXIT_REFUSED
        assert f.calls == []
        assert list(dest.iterdir()) == []

    def test_resume_refuses_a_directory_this_tool_did_not_start(
        self, live: Path, tmp_path: Path
    ) -> None:
        dest = tmp_path / "someone_elses"
        dest.mkdir()
        (dest / "notes.txt").write_text("x")
        f = StubFetcher()
        assert _run([*_window(dest), "--resume"], f, live) == psh.EXIT_REFUSED
        assert f.calls == []

    def test_resume_refuses_a_dest_that_does_not_exist(self, live: Path, tmp_path: Path) -> None:
        f = StubFetcher()
        assert _run([*_window(tmp_path / "nope"), "--resume"], f, live) == psh.EXIT_REFUSED
        assert f.calls == []

    def test_refuses_an_end_before_the_start(self, live: Path, tmp_path: Path) -> None:
        dest = tmp_path / "d"
        argv = ["--dest", str(dest), "--start", "2016-01-08", "--end", "2016-01-04"]
        assert _run(argv, StubFetcher(), live) == psh.EXIT_REFUSED
        assert not dest.exists()

    def test_check_dest_names_each_live_store_case(self, live: Path, tmp_path: Path) -> None:
        """Pinned directly: through main() a live store that EXISTS is also refused by the
        exists/--resume checks, which would let a dropped live-store check pass unseen."""
        link = tmp_path / "via_link"
        link.symlink_to(live)
        with pytest.raises(psh.Refusal, match="live store"):
            psh.check_dest(live, [live])
        with pytest.raises(psh.Refusal, match="live store"):
            psh.check_dest(live / "x" / "y", [live])
        with pytest.raises(psh.Refusal, match="live store"):
            psh.check_dest(link / "sip", [live])
        with pytest.raises(psh.Refusal, match="contains the live store"):
            psh.check_dest(live.parent, [live])
        ok = tmp_path / "elsewhere" / "sip"
        assert psh.check_dest(ok, [live]) == ok.resolve()
        assert psh.check_dest(live.parent / "equities_sip", [live]).name == "equities_sip"

    def test_the_default_live_stores_include_the_repo_store(self) -> None:
        defaults = psh.default_live_stores()
        assert (psh.PROJECT_ROOT / "data" / "equities").resolve() in defaults

    def test_a_fetcher_that_cannot_be_built_leaves_no_dest(
        self, live: Path, tmp_path: Path
    ) -> None:
        def broken() -> StubFetcher:
            raise ValueError("ALPACA_API_KEY and ALPACA_API_SECRET are required.")

        dest = tmp_path / "d"
        rc = psh.main(
            _window(dest),
            fetcher_factory=broken,
            sleep=Sleeps(),
            live_stores=[live],
            tickers=["AAA"],
        )
        assert rc == psh.EXIT_REFUSED
        assert not dest.exists()


# ── the feed ─────────────────────────────────────────────────────────────────────────


def _sent_feed(fetcher: Any) -> str:
    """Drive the REAL fetch_daily over a MockTransport and return the wire `feed`."""
    import asyncio

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"bars": [], "next_page_token": None})

    async def go() -> None:
        await fetcher._alpaca_client.aclose()
        fetcher._alpaca_client = httpx.AsyncClient(
            base_url="https://alpaca.invalid", transport=httpx.MockTransport(handler)
        )
        try:
            await fetcher.fetch_daily("AAPL", START, END, raise_on_error=True)
        finally:
            await fetcher.close()

    asyncio.run(go())
    assert len(seen) == 1
    return seen[0].url.params["feed"]


class TestFeedPin:
    @pytest.mark.parametrize("env_value", ["iex", "IEX", "sip", None])
    def test_build_fetcher_is_sip_whatever_the_env_says(
        self, monkeypatch: pytest.MonkeyPatch, env_value: str | None
    ) -> None:
        if env_value is None:
            monkeypatch.delenv(PRICE_FEED_ENV_VAR, raising=False)
        else:
            monkeypatch.setenv(PRICE_FEED_ENV_VAR, env_value)
        f = psh.build_fetcher(api_key="k", api_secret="s")
        assert f.feed == FEED_CONSOLIDATED
        assert f.volume_basis == "consolidated"
        assert _sent_feed(f) == "sip"

    def test_build_fetcher_refuses_missing_credentials(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ALPACA_API_KEY", raising=False)
        monkeypatch.delenv("ALPACA_API_SECRET", raising=False)
        with pytest.raises(ValueError, match="ALPACA_API_KEY"):
            psh.build_fetcher()

    def test_a_fetcher_on_another_feed_is_refused_before_any_fetch(
        self, live: Path, tmp_path: Path
    ) -> None:
        f = StubFetcher(feed=FEED_IEX_SINGLE_EXCHANGE)
        dest = tmp_path / "d"
        assert _run(_window(dest), f, live) == psh.EXIT_REFUSED
        assert f.calls == []
        assert not dest.exists()

    def test_the_run_records_the_feed_and_the_ignored_env_value(
        self, live: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(PRICE_FEED_ENV_VAR, "iex")
        dest = tmp_path / "d"
        assert _run(_window(dest), StubFetcher(), live) == psh.EXIT_OK
        spec = json.loads((dest / "run.json").read_text())
        assert spec["feed"] == "sip"
        assert spec["volume_basis"] == "consolidated"
        assert spec["env_feed_ignored"] == "iex"

    def test_every_fetch_asks_the_fetcher_to_raise(self, live: Path, tmp_path: Path) -> None:
        """A swallowed error would read as 'no bars' and be finalized as missing."""
        f = StubFetcher()
        assert _run(_window(tmp_path / "d"), f, live) == psh.EXIT_OK
        assert f.calls and all(c[3] is True for c in f.calls)


# ── the store the trainer reads ──────────────────────────────────────────────────────


class TestStoreLayout:
    def test_the_trainers_store_reads_every_ticker(self, live: Path, tmp_path: Path) -> None:
        dest = tmp_path / "d"
        f = StubFetcher()
        assert _run(_window(dest), f, live) == psh.EXIT_OK
        assert f.closed
        store = EquityDataStore(dest / "store")
        for t in ("AAA", "BBB", "CCC"):
            df = store.load_prices(t)
            assert len(df) == 5
            assert {"date", "open", "high", "low", "close", "volume", "vwap"} <= set(df.columns)
            assert str(df["date"].dt.tz) == "UTC"
            assert set(df["volume_basis"]) == {"consolidated"}
        assert f.calls[0][1:3] == (START, END)

    def test_the_window_is_passed_to_every_fetch(self, live: Path, tmp_path: Path) -> None:
        f = StubFetcher()
        assert _run(_window(tmp_path / "d"), f, live) == psh.EXIT_OK
        assert {c[1:3] for c in f.calls} == {(START, END)}

    def test_the_end_defaults_to_yesterday_utc(self, live: Path, tmp_path: Path) -> None:
        """SIP is recency-gated on this plan: end=today 403s every ticker
        (scripts/ingest_alpaca_prices.py, measured 2026-08-02)."""
        from datetime import UTC, datetime, timedelta

        dest = tmp_path / "d"
        f = StubFetcher()
        assert _run(["--dest", str(dest)], f, live) == psh.EXIT_OK
        yesterday = datetime.now(UTC).date() - timedelta(days=1)
        assert {c[1:3] for c in f.calls} == {(date(2016, 1, 4), yesterday)}


# ── pacing, retries, aborts ──────────────────────────────────────────────────────────


class TestPacingAndFailures:
    def test_every_request_is_followed_by_the_pace_sleep(self, live: Path, tmp_path: Path) -> None:
        sleeps = Sleeps()
        f = StubFetcher()
        assert _run(_window(tmp_path / "d"), f, live, sleeps) == psh.EXIT_OK
        assert sleeps.calls == [psh.PACE_SECONDS] * 3
        # Half the documented 200 req/min account-wide budget, which the live fleet shares.
        assert 60.0 / psh.PACE_SECONDS <= 100.0

    def test_a_429_is_retried_after_a_backoff(self, live: Path, tmp_path: Path) -> None:
        sleeps = Sleeps()
        f = StubFetcher({"BBB": [_http_error(429, "BBB"), "ok"]})
        dest = tmp_path / "d"
        assert _run(_window(dest), f, live, sleeps) == psh.EXIT_OK
        assert f.tickers_called() == ["AAA", "BBB", "BBB", "CCC"]
        assert psh.BACKOFF_SECONDS[0] in sleeps.calls

    def test_a_transport_error_is_retried(self, live: Path, tmp_path: Path) -> None:
        f = StubFetcher({"AAA": [httpx.ReadTimeout("slow"), "ok"]})
        assert _run(_window(tmp_path / "d"), f, live) == psh.EXIT_OK
        assert f.tickers_called() == ["AAA", "AAA", "BBB", "CCC"]

    @pytest.mark.parametrize("status", [429, 500, 503])
    def test_a_ticker_that_keeps_failing_leaves_the_pull_incomplete(
        self, live: Path, tmp_path: Path, status: int
    ) -> None:
        dest = tmp_path / "d"
        f = StubFetcher({"BBB": [_http_error(status, "BBB")]})
        assert _run(_window(dest), f, live) == psh.EXIT_INCOMPLETE
        assert f.tickers_called().count("BBB") == psh.MAX_ATTEMPTS
        state = json.loads((dest / "state.json").read_text())
        assert state["BBB"]["status"] == "failed"
        assert str(status) in state["BBB"]["error"]
        assert state["AAA"]["status"] == "ok" and state["CCC"]["status"] == "ok"
        assert not (dest / psh.MANIFEST_NAME).exists()
        assert not (dest / psh.SUMMARY_NAME).exists()

    def test_a_non_retryable_status_fails_the_ticker_once(self, live: Path, tmp_path: Path) -> None:
        f = StubFetcher({"BBB": [_http_error(422, "BBB")]})
        assert _run(_window(tmp_path / "d"), f, live) == psh.EXIT_INCOMPLETE
        assert f.tickers_called().count("BBB") == 1

    @pytest.mark.parametrize("status", [401, 403])
    def test_an_entitlement_rejection_aborts_the_whole_pull(
        self, live: Path, tmp_path: Path, status: int
    ) -> None:
        """403 fails for EVERY symbol at once; walking the universe would log 451 of them
        and write nothing (the documented 2026-08-02 failure)."""
        dest = tmp_path / "d"
        f = StubFetcher({"AAA": [_http_error(status, "AAA")]})
        assert _run(_window(dest), f, live) == psh.EXIT_REFUSED
        assert f.tickers_called() == ["AAA"]
        assert f.closed
        assert not (dest / psh.MANIFEST_NAME).exists()

    def test_consecutive_failures_trip_the_breaker(self, live: Path, tmp_path: Path) -> None:
        tickers = [f"T{i:02d}" for i in range(psh.MAX_CONSECUTIVE_FAILURES + 5)]
        f = StubFetcher({t: [_http_error(404, t)] for t in tickers})
        dest = tmp_path / "d"
        assert _run(_window(dest), f, live, tickers=tickers) == psh.EXIT_INCOMPLETE
        assert len(f.tickers_called()) == psh.MAX_CONSECUTIVE_FAILURES

    def test_a_success_resets_the_breaker(self, live: Path, tmp_path: Path) -> None:
        n = psh.MAX_CONSECUTIVE_FAILURES
        bad = [f"B{i:02d}" for i in range(2 * n - 2)]
        # n-1 failures, one success, n-1 failures: never n in a row.
        tickers = [*bad[: n - 1], "GOOD", *bad[n - 1 :]]
        f = StubFetcher({t: [_http_error(404, t)] for t in bad})
        assert _run(_window(tmp_path / "d"), f, live, tickers=tickers) == psh.EXIT_INCOMPLETE
        assert f.tickers_called() == tickers

    def test_an_unexpected_exception_fails_the_ticker_not_the_run(
        self, live: Path, tmp_path: Path
    ) -> None:
        f = StubFetcher({"AAA": [KeyError("t")]})
        dest = tmp_path / "d"
        assert _run(_window(dest), f, live) == psh.EXIT_INCOMPLETE
        assert f.tickers_called() == ["AAA", "BBB", "CCC"]
        assert json.loads((dest / "state.json").read_text())["AAA"]["status"] == "failed"


# ── resume ───────────────────────────────────────────────────────────────────────────


class TestResume:
    def test_resume_skips_finished_tickers_and_retries_failed_ones(
        self, live: Path, tmp_path: Path
    ) -> None:
        dest = tmp_path / "d"
        first = StubFetcher({"BBB": [_http_error(503, "BBB")], "CCC": "empty"})
        assert _run(_window(dest), first, live) == psh.EXIT_INCOMPLETE
        aaa_bytes = (dest / "store" / "prices" / "AAA.parquet").read_bytes()

        second = StubFetcher()
        assert _run(["--dest", str(dest), "--resume"], second, live) == psh.EXIT_OK
        # AAA ok and CCC answered with no bars: neither is fetched again.
        assert second.tickers_called() == ["BBB"]
        assert (dest / "store" / "prices" / "AAA.parquet").read_bytes() == aaa_bytes
        assert (dest / psh.MANIFEST_NAME).is_file()

    def test_resume_refetches_an_ok_ticker_whose_file_is_gone(
        self, live: Path, tmp_path: Path
    ) -> None:
        dest = tmp_path / "d"
        assert _run(_window(dest), StubFetcher({"CCC": [_http_error(503)]}), live) == 2
        (dest / "store" / "prices" / "AAA.parquet").unlink()
        second = StubFetcher()
        assert _run(["--dest", str(dest), "--resume"], second, live) == psh.EXIT_OK
        assert second.tickers_called() == ["AAA", "CCC"]

    def test_resume_keeps_the_recorded_window_and_tickers(self, live: Path, tmp_path: Path) -> None:
        dest = tmp_path / "d"
        assert _run(_window(dest), StubFetcher({"BBB": [_http_error(503)]}), live) == 2
        second = StubFetcher()
        # A later universe edit does not change what a resumed pull fetches.
        rc = _run(["--dest", str(dest), "--resume"], second, live, tickers=["ZZZ"])
        assert rc == psh.EXIT_OK
        assert second.calls == [("BBB", START, END, True)]

    @pytest.mark.parametrize("flag, value", [("--start", "2017-01-03"), ("--end", "2016-01-07")])
    def test_resume_refuses_a_different_window(
        self, live: Path, tmp_path: Path, flag: str, value: str
    ) -> None:
        dest = tmp_path / "d"
        assert _run(_window(dest), StubFetcher({"BBB": [_http_error(503)]}), live) == 2
        second = StubFetcher()
        rc = _run(["--dest", str(dest), "--resume", flag, value], second, live)
        assert rc == psh.EXIT_REFUSED
        assert second.calls == []

    def test_resume_accepts_the_same_window_restated(self, live: Path, tmp_path: Path) -> None:
        dest = tmp_path / "d"
        assert _run(_window(dest), StubFetcher({"BBB": [_http_error(503)]}), live) == 2
        assert _run([*_window(dest), "--resume"], StubFetcher(), live) == psh.EXIT_OK

    def test_a_finished_pull_refuses_resume(self, live: Path, tmp_path: Path) -> None:
        dest = tmp_path / "d"
        assert _run(_window(dest), StubFetcher(), live) == psh.EXIT_OK
        again = StubFetcher()
        assert _run(["--dest", str(dest), "--resume"], again, live) == psh.EXIT_REFUSED
        assert again.calls == []


# ── manifest and summary ─────────────────────────────────────────────────────────────


def _sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


class TestManifestAndSummary:
    def test_the_manifest_lists_exactly_the_price_files_with_their_sha256(
        self, live: Path, tmp_path: Path
    ) -> None:
        dest = tmp_path / "d"
        assert _run(_window(dest), StubFetcher({"CCC": "empty"}), live) == psh.EXIT_OK
        lines = (dest / psh.MANIFEST_NAME).read_text().splitlines()
        prices = dest / "store" / "prices"
        expected = [
            f"{_sha256(prices / f'{t}.parquet')}  ./prices/{t}.parquet" for t in ("AAA", "BBB")
        ]
        assert lines == expected
        # No lock or temp file survives into the frozen store.
        assert sorted(p.name for p in prices.iterdir()) == ["AAA.parquet", "BBB.parquet"]

    def test_verify_store_passes_on_the_written_store_and_catches_a_change(
        self, live: Path, tmp_path: Path
    ) -> None:
        dest = tmp_path / "d"
        assert _run(_window(dest), StubFetcher(), live) == psh.EXIT_OK
        psh.verify_store(dest / "store", dest / psh.MANIFEST_NAME)
        target = dest / "store" / "prices" / "AAA.parquet"
        target.chmod(0o644)
        target.write_bytes(b"tampered")
        with pytest.raises(psh.Refusal, match="changed"):
            psh.verify_store(dest / "store", dest / psh.MANIFEST_NAME)

    def test_the_summary_counts_ok_and_missing_with_date_ranges(
        self, live: Path, tmp_path: Path
    ) -> None:
        dest = tmp_path / "d"
        late = _frame("BBB", ["2016-01-07", "2016-01-08"])
        f = StubFetcher({"BBB": late, "CCC": "empty"})
        assert _run(_window(dest), f, live) == psh.EXIT_OK
        s = json.loads((dest / psh.SUMMARY_NAME).read_text())
        assert s["n_tickers"] == 3
        assert s["n_ok"] == 2
        assert s["n_missing"] == 1
        assert s["missing"] == ["CCC"]
        assert s["start"] == "2016-01-04" and s["end"] == "2016-01-08"
        assert s["feed"] == "sip"
        assert s["tickers"]["AAA"] == {
            "status": "ok",
            "rows": 5,
            "first": "2016-01-04",
            "last": "2016-01-08",
        }
        assert s["tickers"]["BBB"]["first"] == "2016-01-07"
        assert s["tickers"]["CCC"] == {"status": "missing", "rows": 0, "first": None, "last": None}
        assert s["first_bar_min"] == "2016-01-04" and s["last_bar_max"] == "2016-01-08"
        assert s["manifest_sha256"] == _sha256(dest / psh.MANIFEST_NAME)
        assert s["n_files"] == 2

    def test_late_starters_are_listed_past_seven_days(self, live: Path, tmp_path: Path) -> None:
        dest = tmp_path / "d"
        argv = ["--dest", str(dest), "--start", "2016-01-04", "--end", "2016-01-29"]
        f = StubFetcher(
            {
                "EDGE": _frame("EDGE", ["2016-01-11", "2016-01-12"]),  # start + 7: not late
                "LATE": _frame("LATE", ["2016-01-12", "2016-01-13"]),  # start + 8: late
            }
        )
        assert _run(argv, f, live, tickers=["AAA", "EDGE", "LATE"]) == psh.EXIT_OK
        s = json.loads((dest / psh.SUMMARY_NAME).read_text())
        assert s["late_start"] == ["LATE"]
        assert s["n_late_start"] == 1

    def test_an_unexpected_file_in_the_store_blocks_the_manifest(
        self, live: Path, tmp_path: Path
    ) -> None:
        dest = tmp_path / "d"
        assert _run(_window(dest), StubFetcher({"BBB": [_http_error(503)]}), live) == 2
        (dest / "store" / "prices" / "ZZZ.parquet").write_bytes(b"not from this pull")
        assert _run(["--dest", str(dest), "--resume"], StubFetcher(), live) == psh.EXIT_REFUSED
        assert not (dest / psh.MANIFEST_NAME).exists()

    def test_the_finished_store_is_read_only(self, live: Path, tmp_path: Path) -> None:
        dest = tmp_path / "d"
        assert _run(_window(dest), StubFetcher(), live) == psh.EXIT_OK
        frozen = [
            *(dest / "store" / "prices").iterdir(),
            dest / psh.MANIFEST_NAME,
            dest / psh.SUMMARY_NAME,
        ]
        for p in frozen:
            assert not (p.stat().st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)), p

    def test_a_pull_with_no_bars_at_all_is_not_finalized(self, live: Path, tmp_path: Path) -> None:
        dest = tmp_path / "d"
        f = StubFetcher({"AAA": "empty", "BBB": "empty", "CCC": "empty"})
        assert _run(_window(dest), f, live) == psh.EXIT_INCOMPLETE
        assert not (dest / psh.MANIFEST_NAME).exists()

    def test_the_log_lands_under_the_dest(self, live: Path, tmp_path: Path) -> None:
        dest = tmp_path / "d"
        assert _run(_window(dest), StubFetcher(), live) == psh.EXIT_OK
        text = (dest / psh.LOG_NAME).read_text()
        assert "AAA" in text and "exit 0" in text


# ── the universe ─────────────────────────────────────────────────────────────────────


class TestUniverse:
    def test_the_default_universe_is_the_trainers_plus_the_etfs_it_reads(self) -> None:
        from sibyl.domains.equities.data.universe import EquityUniverse
        from sibyl.domains.equities.regime_features import SECTOR_ETFS

        tickers = psh.default_tickers()
        universe = EquityUniverse().get_tickers()
        assert tickers[: len(universe)] == universe
        assert tickers[len(universe) :] == ["SPY", *SECTOR_ETFS]
        assert len(tickers) == len(set(tickers))

    def test_a_fresh_pull_records_its_ticker_list(self, live: Path, tmp_path: Path) -> None:
        dest = tmp_path / "d"
        assert _run(_window(dest), StubFetcher(), live) == psh.EXIT_OK
        spec = json.loads((dest / "run.json").read_text())
        assert spec["tickers"] == ["AAA", "BBB", "CCC"]
        assert spec["start"] == "2016-01-04" and spec["end"] == "2016-01-08"


def test_the_script_never_reads_the_feed_env_var_itself() -> None:
    """The pin is the explicit ctor argument; the script must not consult the env var
    to choose a feed (it only RECORDS the ignored value)."""
    src = _SCRIPT.read_text()
    assert "feed=FEED_CONSOLIDATED" in src
    assert "resolve_price_feed(" not in src
