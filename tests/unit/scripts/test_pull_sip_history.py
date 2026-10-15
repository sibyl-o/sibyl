"""Tests for scripts/pull_sip_history.py — the SIP-history pull into an experiment store.

Every fetcher here is a stub, or the real ``EquityPriceFetcher`` with its HTTP client
swapped for an ``httpx.MockTransport``: no test reaches Alpaca (the unit suite also
runs under ``--disable-socket``).

Pinned:
  * the destination is never the live ``data/equities``, never under it (directly or
    through a symlinked parent), and never an existing directory, unless ``--resume``
    names a pull this tool started;
  * no link INSIDE the destination (``store``, ``store/prices``, a price, lock or temp
    file, a dest-level file) carries a write into the live store: refused before the
    first fetch and again at the write site, with the live store's bytes unchanged;
  * the feed is SIP whatever ``SIBYL_EQUITY_PRICE_FEED`` says, both on the fetcher and
    on the wire, and a fetcher on another feed is refused;
  * the store is the layout the trainer reads (``EquityDataStore(<dest>/store)``);
  * a resumed pull continues only the run that started the dest (tool id, run_id,
    ticker list, and every store file accounted for), skips finished tickers, retries
    failed and once-empty ones, and keeps the window it started with;
  * a 429 waits at least its Retry-After, and repeated 429s stop the run; one pull at
    a time holds the dest;
  * the finished pull writes a sha256sum manifest of exactly the ok tickers' price
    files and a summary of ok/missing tickers with each ticker's date range, late
    starts and early ends.
"""

from __future__ import annotations

import fcntl
import hashlib
import importlib.util
import json
import os
import re
import shutil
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


def _http_error(
    status: int, ticker: str = "X", *, retry_after: str | None = None
) -> httpx.HTTPStatusError:
    req = httpx.Request("GET", f"https://alpaca.invalid/v2/stocks/{ticker}/bars")
    headers = {} if retry_after is None else {"Retry-After": retry_after}
    return httpx.HTTPStatusError(
        f"HTTP {status}", request=req, response=httpx.Response(status, request=req, headers=headers)
    )


class Clock:
    """A monotonic clock the tests move: by each stubbed sleep, and by each fetch."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class StubFetcher:
    """``fetch_daily`` answers from a per-ticker script; a list is consumed in order.

    A callable in the script runs at fetch time (to change the dest mid-run) and its
    return value is the answer."""

    def __init__(
        self,
        script: dict[str, Any] | None = None,
        *,
        feed: str = FEED_CONSOLIDATED,
        clock: Clock | None = None,
        seconds_per_call: float = 0.0,
    ):
        self.feed = feed
        self.volume_basis = "consolidated" if feed == FEED_CONSOLIDATED else "single_exchange_iex"
        self.script = dict(script or {})
        self.calls: list[tuple[str, date, date, bool]] = []
        self.closed = False
        self.clock = clock
        self.seconds_per_call = seconds_per_call

    async def fetch_daily(
        self, ticker: str, start: date, end: date, *, raise_on_error: bool = False
    ) -> pd.DataFrame:
        self.calls.append((ticker, start, end, raise_on_error))
        if self.clock is not None:
            self.clock.now += self.seconds_per_call
        outcome = self.script.get(ticker, "ok")
        if isinstance(outcome, list):
            outcome = outcome.pop(0) if len(outcome) > 1 else outcome[0]
        if callable(outcome):
            outcome = outcome()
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
    def __init__(self, clock: Clock | None = None) -> None:
        self.calls: list[float] = []
        self.clock = clock

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        if self.clock is not None:
            self.clock.now += seconds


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
    **kwargs: Any,
) -> int:
    rc: int = psh.main(
        argv,
        fetcher_factory=lambda: fetcher,
        sleep=sleeps or Sleeps(),
        live_stores=[live],
        tickers=tickers if tickers is not None else ["AAA", "BBB", "CCC"],
        **kwargs,
    )
    return rc


def _window(dest: Path) -> list[str]:
    return ["--dest", str(dest), "--start", START.isoformat(), "--end", END.isoformat()]


def _resume(dest: Path) -> list[str]:
    return ["--dest", str(dest), "--resume"]


def _state(dest: Path) -> dict[str, Any]:
    state: dict[str, Any] = json.loads((dest / "state.json").read_text())
    return state


def _entries(dest: Path) -> dict[str, Any]:
    """The per-ticker entries of state.json."""
    entries: dict[str, Any] = _state(dest)["tickers"]
    return entries


def _tree(root: Path) -> dict[str, tuple[Any, ...]]:
    """Every entry under ``root``: a link's target, a file's sha256 and mode, or 'dir'."""
    out: dict[str, tuple[Any, ...]] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if p.is_symlink():
            out[rel] = ("link", os.readlink(p))
        elif p.is_file():
            out[rel] = ("file", _sha256(p), stat.S_IMODE(p.stat().st_mode))
        else:
            out[rel] = ("dir",)
    return out


def _log(caplog: pytest.LogCaptureFixture) -> str:
    return "\n".join(r.getMessage() for r in caplog.records)


def _interrupted(live: Path, tmp_path: Path) -> Path:
    """A pull stopped with AAA and CCC ok and BBB failed; the live store also holds a
    BBB file, so a write that escapes into it would change bytes the test checks."""
    dest = tmp_path / "d"
    assert _run(_window(dest), StubFetcher({"BBB": [_http_error(503, "BBB")]}), live) == 2
    (live / "prices" / "BBB.parquet").write_bytes(b"live BBB bytes")
    return dest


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

    def test_the_default_live_stores_include_the_cwd_store(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The trainer reads the CWD-relative data/equities, which need not be the repo's."""
        monkeypatch.chdir(tmp_path)
        assert (tmp_path / "data" / "equities").resolve() in psh.default_live_stores()

    def test_a_dest_created_between_planning_and_mkdir_is_a_clean_refusal(
        self, live: Path, tmp_path: Path
    ) -> None:
        dest = tmp_path / "d"
        f = StubFetcher()

        def factory() -> StubFetcher:
            dest.mkdir()  # appears after plan_run checked it, before run() creates it
            return f

        rc = psh.main(
            _window(dest),
            fetcher_factory=factory,
            sleep=Sleeps(),
            live_stores=[live],
            tickers=["A"],
        )
        assert rc == psh.EXIT_REFUSED
        assert f.calls == []
        assert list(dest.iterdir()) == []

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
        """A swallowed error would read as 'no bars' and be recorded as missing."""
        f = StubFetcher()
        assert _run(_window(tmp_path / "d"), f, live) == psh.EXIT_OK
        assert f.calls and all(c[3] is True for c in f.calls)


# ── no link inside the dest reaches the live store (fold-1 MUST 1) ───────────────────


class TestNoLinkInsideTheDestReachesTheLiveStore:
    """``check_dest`` resolves only --dest. A link planted INSIDE it (dest/store,
    dest/store/prices, a per-ticker file, a dest-level file) would carry the pull's
    writes into the live IEX store, so every path the pull writes is checked before the
    first fetch and again where it writes."""

    @pytest.mark.parametrize("placement", ["store", "store/prices"])
    def test_resume_refuses_a_store_directory_linked_into_the_live_store(
        self, live: Path, tmp_path: Path, placement: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        dest = _interrupted(live, tmp_path)
        link = dest / placement
        shutil.move(str(link), str(tmp_path / "moved_out"))
        link.symlink_to(live if placement == "store" else live / "prices")
        before = _tree(live)
        f = StubFetcher()
        assert _run(_resume(dest), f, live) == psh.EXIT_REFUSED
        assert f.calls == []
        assert _tree(live) == before
        assert f"{link} is a symlink" in _log(caplog)

    @pytest.mark.parametrize("name", ["pull.log", "state.json.tmp"])
    def test_resume_refuses_a_dest_file_linked_into_the_live_store(
        self, live: Path, tmp_path: Path, name: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        dest = _interrupted(live, tmp_path)
        (dest / name).unlink(missing_ok=True)
        (dest / name).symlink_to(live / "prices" / "AAPL.parquet")
        before = _tree(live)
        f = StubFetcher()
        assert _run(_resume(dest), f, live) == psh.EXIT_REFUSED
        assert f.calls == []
        assert _tree(live) == before
        assert f"{dest / name} is a symlink" in _log(caplog)

    def test_a_fresh_run_checks_every_path_before_the_first_fetch(
        self,
        live: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A link that appears after mkdir (planted here right after the lock is taken)
        is refused before run.json, state.json or any fetch."""
        dest = tmp_path / "d"
        real_acquire = psh.acquire_lock

        def acquire_then_plant(d: Path) -> int:
            fd: int = real_acquire(d)
            (d / "store").symlink_to(live)
            return fd

        monkeypatch.setattr(psh, "acquire_lock", acquire_then_plant)
        before = _tree(live)
        f = StubFetcher()
        assert _run(_window(dest), f, live) == psh.EXIT_REFUSED
        assert f.calls == []
        assert _tree(live) == before
        assert not (dest / "run.json").exists()
        assert f"{dest / 'store'} is a symlink" in _log(caplog)

    def test_resume_refuses_a_temp_file_hard_linked_to_a_live_file(
        self, live: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        dest = _interrupted(live, tmp_path)
        tmp = dest / "store" / "prices" / "BBB.parquet.tmp"
        os.link(live / "prices" / "BBB.parquet", tmp)
        before = _tree(live)
        f = StubFetcher()
        assert _run(_resume(dest), f, live) == psh.EXIT_REFUSED
        assert f.calls == []
        assert _tree(live) == before
        assert f"{tmp} is a hard link" in _log(caplog)

    @pytest.mark.parametrize(
        "plant",
        [
            "tmp_symlink",
            "lock_symlink",
            "parquet_symlink",
            "tmp_hard_link",
            "prices_dir_symlink",
            "dest_swapped_for_a_link_to_the_live_store",
        ],
    )
    def test_a_link_planted_mid_run_is_refused_at_the_write_site(
        self, live: Path, tmp_path: Path, plant: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The pre-fetch check has passed; the link appears while BBB is being fetched."""
        dest = tmp_path / "d"
        live_bbb = live / "prices" / "BBB.parquet"
        live_bbb.write_bytes(b"live BBB bytes")
        prices = dest / "store" / "prices"
        before: dict[str, tuple[Any, ...]] = {}

        def plant_then_answer() -> pd.DataFrame:
            if plant == "tmp_symlink":
                (prices / "BBB.parquet.tmp").symlink_to(live_bbb)
            elif plant == "lock_symlink":
                (prices / "BBB.parquet.lock").symlink_to(live_bbb)
            elif plant == "parquet_symlink":
                (prices / "BBB.parquet").symlink_to(live_bbb)
            elif plant == "tmp_hard_link":
                os.link(live_bbb, prices / "BBB.parquet.tmp")
            elif plant == "prices_dir_symlink":
                shutil.move(str(prices), str(tmp_path / "moved_out"))
                prices.symlink_to(live / "prices")
            else:
                shutil.move(str(dest), str(tmp_path / "moved_out"))
                (live / "store" / "prices").mkdir(parents=True)
                dest.symlink_to(live)
            before.update(_tree(live))  # after the plant: only the pull's writes count
            return _frame("BBB", _DAYS)

        f = StubFetcher({"BBB": plant_then_answer})
        assert _run(_window(dest), f, live) == psh.EXIT_REFUSED
        assert f.tickers_called() == ["AAA", "BBB"]
        assert _tree(live) == before
        reason = {
            "tmp_hard_link": "is a hard link",
            "dest_swapped_for_a_link_to_the_live_store": "on or under the live store",
        }.get(plant, "is a symlink")
        assert re.search(rf"REFUSED: .*{reason}", _log(caplog))

    def test_a_state_temp_link_planted_mid_run_is_refused_at_the_state_write(
        self, live: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        dest = tmp_path / "d"
        before: dict[str, tuple[Any, ...]] = {}

        def plant_then_fail() -> Any:
            (dest / "state.json.tmp").symlink_to(live / "prices" / "AAPL.parquet")
            before.update(_tree(live))
            return _http_error(422, "BBB")  # not retried: one attempt, then a state write

        f = StubFetcher({"BBB": [plant_then_fail]})
        assert _run(_window(dest), f, live) == psh.EXIT_REFUSED
        assert _tree(live) == before
        assert f"{dest / 'state.json.tmp'} is a symlink" in _log(caplog)

    def test_a_leftover_state_temp_file_does_not_block_a_resume(
        self, live: Path, tmp_path: Path
    ) -> None:
        """A crash inside the atomic state write leaves a regular state.json.tmp; the next
        write removes it and creates its own (never writing through an existing name)."""
        dest = _interrupted(live, tmp_path)
        (dest / "state.json.tmp").write_text("half a write")
        assert _run(_resume(dest), StubFetcher(), live) == psh.EXIT_OK
        assert not (dest / "state.json.tmp").exists()

    @pytest.mark.parametrize("name", ["store", "store/prices"])
    def test_check_write_paths_names_a_linked_store_directory(
        self, live: Path, tmp_path: Path, name: str
    ) -> None:
        dest = (tmp_path / "d").resolve()
        (dest / "store").mkdir(parents=True)
        if name == "store/prices":
            (dest / "store" / "prices").symlink_to(live / "prices")
        else:
            (dest / "store").rmdir()
            (dest / "store").symlink_to(live)
        with pytest.raises(psh.Refusal, match="is a symlink"):
            psh.check_write_paths(dest, ["AAA"], [live])

    def test_check_write_paths_names_a_path_that_resolves_into_the_live_store(
        self, live: Path, tmp_path: Path
    ) -> None:
        """A dest replaced by a link after check_dest: no component of dest/store is a
        link itself, but it resolves under the live store."""
        dest = tmp_path / "d"
        dest.symlink_to(live)
        with pytest.raises(psh.Refusal, match="on or under the live store"):
            psh.check_write_paths(dest, ["AAA"], [live])

    def test_check_write_paths_names_a_path_that_resolves_elsewhere(
        self, live: Path, tmp_path: Path
    ) -> None:
        dest = tmp_path / "d"
        (tmp_path / "elsewhere").mkdir()
        dest.symlink_to(tmp_path / "elsewhere")
        with pytest.raises(psh.Refusal, match="resolves to"):
            psh.check_write_paths(dest, ["AAA"], [live])

    def test_check_write_paths_passes_a_plain_dest_and_the_pulls_own_leftovers(
        self, live: Path, tmp_path: Path
    ) -> None:
        """Must-survive: the pull's own lock and temp files are regular files."""
        dest = (tmp_path / "d").resolve()
        prices = dest / "store" / "prices"
        prices.mkdir(parents=True)
        for name in ("AAA.parquet", "AAA.parquet.lock", "AAA.parquet.tmp"):
            (prices / name).write_bytes(b"ours")
        (dest / "pull.log").write_text("log")
        psh.check_write_paths(dest, ["AAA", "BBB"], [live])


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
        before = datetime.now(UTC).date() - timedelta(days=1)
        assert _run(["--dest", str(dest)], f, live) == psh.EXIT_OK
        after = datetime.now(UTC).date() - timedelta(days=1)
        # Read on both sides of the run: a UTC midnight between them is not a failure.
        assert {c[1:3] for c in f.calls} in ({(START, before)}, {(START, after)})

    def test_the_default_end_is_the_utc_day_not_the_eastern_one(self) -> None:
        """02:00 UTC on Oct 15 is still Oct 14 in New York: the declared basis is UTC."""
        from datetime import UTC, datetime

        now = datetime(2026, 10, 15, 2, 0, tzinfo=UTC)
        assert psh._yesterday_utc(now) == date(2026, 10, 14)

    def test_bar_days_are_nyse_session_days(self, live: Path, tmp_path: Path) -> None:
        """A bar's day is its NYSE session (the stamp's America/New_York day), not the UTC
        date: 03:00 UTC on Jan 5 is 22:00 on Jan 4 in New York."""
        dest = tmp_path / "d"
        frame = _frame("AAA", ["2016-01-06", "2016-01-07"])
        frame.loc[0, "date"] = pd.Timestamp("2016-01-05T03:00:00Z")
        f = StubFetcher({"AAA": frame})
        assert _run(_window(dest), f, live, tickers=["AAA"]) == psh.EXIT_OK
        assert _entries(dest)["AAA"]["first"] == "2016-01-04"
        s = json.loads((dest / psh.SUMMARY_NAME).read_text())
        assert s["tickers"]["AAA"]["first"] == "2016-01-04"
        assert s["tickers"]["AAA"]["last"] == "2016-01-07"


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

    @pytest.mark.parametrize("status", [500, 503])
    def test_a_ticker_that_keeps_failing_leaves_the_pull_incomplete(
        self, live: Path, tmp_path: Path, status: int
    ) -> None:
        dest = tmp_path / "d"
        f = StubFetcher({"BBB": [_http_error(status, "BBB")]})
        assert _run(_window(dest), f, live) == psh.EXIT_INCOMPLETE
        assert f.tickers_called().count("BBB") == psh.MAX_ATTEMPTS
        state = _entries(dest)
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
        assert _entries(dest)["AAA"]["status"] == "failed"


# ── the account-wide rate budget (fold-1 MUST 3) ─────────────────────────────────────


class TestRateBudget:
    """The 200/min budget is account-wide and shared with the live fleet: a 429 means the
    fleet is being starved, so the pull backs off as told and stops on repeated 429s."""

    def test_a_429_waits_at_least_its_retry_after(self, live: Path, tmp_path: Path) -> None:
        sleeps = Sleeps()
        f = StubFetcher({"BBB": [_http_error(429, "BBB", retry_after="120"), "ok"]})
        assert _run(_window(tmp_path / "d"), f, live, sleeps) == psh.EXIT_OK
        assert 120.0 in sleeps.calls
        assert psh.BACKOFF_SECONDS[0] not in sleeps.calls

    @pytest.mark.parametrize("value", ["1", "soon", ""])
    def test_a_short_or_unreadable_retry_after_keeps_the_backoff(
        self, live: Path, tmp_path: Path, value: str
    ) -> None:
        sleeps = Sleeps()
        f = StubFetcher({"BBB": [_http_error(429, "BBB", retry_after=value), "ok"]})
        assert _run(_window(tmp_path / "d"), f, live, sleeps) == psh.EXIT_OK
        assert psh.BACKOFF_SECONDS[0] in sleeps.calls

    def test_retry_after_reads_seconds_and_http_dates(self) -> None:
        from datetime import UTC, datetime

        now = datetime(2026, 10, 15, 12, 0, 0, tzinfo=UTC)
        assert psh.retry_after_seconds("120", now) == 120.0
        assert psh.retry_after_seconds("Thu, 15 Oct 2026 12:02:00 GMT", now) == 120.0
        assert psh.retry_after_seconds("Thu, 15 Oct 2026 11:00:00 GMT", now) == 0.0
        assert psh.retry_after_seconds(None, now) is None
        assert psh.retry_after_seconds("-5", now) is None
        assert psh.retry_after_seconds("soon", now) is None

    def test_a_retry_after_beyond_the_cap_stops_the_run(
        self, live: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        sleeps = Sleeps()
        dest = tmp_path / "d"
        f = StubFetcher({"BBB": [_http_error(429, "BBB", retry_after="86400"), "ok"]})
        assert _run(_window(dest), f, live, sleeps) == psh.EXIT_INCOMPLETE
        assert f.tickers_called() == ["AAA", "BBB"]
        assert 86400.0 not in sleeps.calls
        assert "BBB" not in _entries(dest)
        assert "ABORTED" in _log(caplog)

    def test_repeated_429s_stop_the_whole_run(
        self, live: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Three 429s inside the window, each on a different ticker that a retry would
        have saved: the run stops instead of competing with the fleet."""
        dest = tmp_path / "d"
        tickers = ["AAA", "BBB", "CCC", "DDD"]
        f = StubFetcher({t: [_http_error(429, t), "ok"] for t in ("AAA", "BBB", "CCC")})
        assert _run(_window(dest), f, live, tickers=tickers) == psh.EXIT_INCOMPLETE
        assert f.tickers_called() == ["AAA", "AAA", "BBB", "BBB", "CCC"]
        assert "DDD" not in f.tickers_called()
        assert "ABORTED" in _log(caplog)
        assert not (dest / psh.MANIFEST_NAME).exists()
        assert psh.RATE_LIMIT_ABORT_COUNT == 3
        # Resumable: the stopped ticker and the unreached one are fetched next time.
        second = StubFetcher()
        assert _run(_resume(dest), second, live) == psh.EXIT_OK
        assert second.tickers_called() == ["CCC", "DDD"]

    def test_429s_spread_beyond_the_window_do_not_stop_the_run(
        self, live: Path, tmp_path: Path
    ) -> None:
        """Must-survive: the count is per window, not per run."""
        clock = Clock()
        sleeps = Sleeps(clock)
        spacing = psh.RATE_LIMIT_WINDOW_SECONDS / 2 + 1
        tickers = ["AAA", "BBB", "CCC", "DDD"]
        f = StubFetcher(
            {t: [_http_error(429, t), "ok"] for t in ("AAA", "BBB", "CCC", "DDD")},
            clock=clock,
            seconds_per_call=spacing,
        )
        rc = _run(_window(tmp_path / "d"), f, live, sleeps, tickers=tickers, clock=clock)
        assert rc == psh.EXIT_OK
        assert len(f.calls) == 8

    def test_a_second_pull_on_a_held_dest_refuses_before_any_fetch(
        self, live: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        dest = _interrupted(live, tmp_path)
        fd = os.open(dest / "pull.lock", os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            f = StubFetcher()
            assert _run(_resume(dest), f, live) == psh.EXIT_REFUSED
            assert f.calls == []
            assert "held by another pull" in _log(caplog)
        finally:
            os.close(fd)
        # Released: the same resume now runs.
        assert _run(_resume(dest), StubFetcher(), live) == psh.EXIT_OK

    def test_the_lock_is_held_while_fetching(self, live: Path, tmp_path: Path) -> None:
        dest = tmp_path / "d"
        held: list[bool] = []

        def probe() -> pd.DataFrame:
            fd = os.open(dest / "pull.lock", os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held.append(False)
            except BlockingIOError:
                held.append(True)
            finally:
                os.close(fd)
            return _frame("BBB", _DAYS)

        assert _run(_window(dest), StubFetcher({"BBB": probe}), live) == psh.EXIT_OK
        assert held == [True]

    def test_the_help_names_the_launch_window(self) -> None:
        doc = psh.__doc__ or ""
        assert "LAUNCH WINDOW" in doc
        assert "sibyl-ingest-equities.timer" in doc and "sibyl-ingest-etfs.timer" in doc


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
        # AAA is ok and is not fetched again; BBB failed and CCC answered with no bars
        # once, so both are asked again.
        assert second.tickers_called() == ["BBB", "CCC"]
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


# ── resume continues only the run that started the dest (fold-1 MUST 2) ─────────────


def _edit_json(path: Path, edit: Any) -> None:
    payload = json.loads(path.read_text())
    edit(payload)
    path.write_text(json.dumps(payload))


class TestResumeContinuesOnlyThisRun:
    def test_run_json_carries_the_tool_id_and_a_run_id_that_state_json_echoes(
        self, live: Path, tmp_path: Path
    ) -> None:
        dest = _interrupted(live, tmp_path)
        spec = json.loads((dest / "run.json").read_text())
        state = _state(dest)
        assert spec["tool"] == "scripts/pull_sip_history.py"
        assert re.fullmatch(r"[0-9a-f]{32}", spec["run_id"])
        assert state["run_id"] == spec["run_id"]
        assert state["tool"] == spec["tool"]

    @pytest.mark.parametrize(
        "case, edit, reason",
        [
            (
                "another tool",
                lambda s: s.update(tool="scripts/ingest_alpaca_prices.py"),
                "not this tool",
            ),
            ("no run_id", lambda s: s.pop("run_id"), "no run_id"),
            (
                "an edited ticker list",
                lambda s: s.update(tickers=[*s["tickers"], "ZZZ"], n_tickers=4),
                "ticker list",
            ),
            ("a miscounted ticker list", lambda s: s.update(n_tickers=99), "n_tickers"),
        ],
    )
    def test_resume_refuses_a_run_json_this_run_did_not_write(
        self,
        live: Path,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        case: str,
        edit: Any,
        reason: str,
    ) -> None:
        dest = _interrupted(live, tmp_path)
        _edit_json(dest / "run.json", edit)
        f = StubFetcher()
        assert _run(_resume(dest), f, live) == psh.EXIT_REFUSED, case
        assert f.calls == []
        assert re.search(rf"REFUSED: .*{reason}", _log(caplog))

    def _entries_of(self, state: dict[str, Any]) -> dict[str, Any]:
        entries: dict[str, Any] = state["tickers"] if "tickers" in state else state
        return entries

    @pytest.mark.parametrize(
        "case, reason",
        [
            ("another run's state", "run_id"),
            ("another tool's state", "not written by this tool"),
            ("a ticker outside the list", "not in run.json"),
        ],
    )
    def test_resume_refuses_a_state_json_from_another_run(
        self, live: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture, case: str, reason: str
    ) -> None:
        dest = _interrupted(live, tmp_path)

        def edit(state: dict[str, Any]) -> None:
            if case == "another run's state":
                state["run_id"] = "0" * 32
            elif case == "another tool's state":
                state["tool"] = "scripts/ingest_alpaca_prices.py"
            else:
                self._entries_of(state)["QQQ"] = dict(self._entries_of(state)["AAA"])

        _edit_json(dest / "state.json", edit)
        f = StubFetcher()
        assert _run(_resume(dest), f, live) == psh.EXIT_REFUSED
        assert f.calls == []
        assert re.search(rf"REFUSED: .*{reason}", _log(caplog))

    @pytest.mark.parametrize("rel", ["prices/BBB.parquet", "prices/BBB.parquet.lock", "notes.txt"])
    def test_resume_refuses_a_store_file_this_run_did_not_write(
        self, live: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture, rel: str
    ) -> None:
        """BBB failed, so this run never wrote a BBB file: one in the store came from
        elsewhere, and an overwrite=True save would silently replace it."""
        dest = _interrupted(live, tmp_path)
        stray = dest / "store" / rel
        stray.write_bytes(b"not from this run")
        f = StubFetcher()
        assert _run(_resume(dest), f, live) == psh.EXIT_REFUSED
        assert f.calls == []
        assert stray.read_bytes() == b"not from this run"
        assert re.search(r"REFUSED: .*not a file this run wrote", _log(caplog))

    def test_resume_checks_the_dest_again_under_the_lock(
        self, live: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A file that appears after planning (here, while the fetcher is built) is caught
        by the second check, taken under the lock before the first fetch."""
        dest = _interrupted(live, tmp_path)
        stray = dest / "store" / "prices" / "BBB.parquet"
        f = StubFetcher()

        def factory() -> StubFetcher:
            stray.write_bytes(b"not from this run")
            return f

        rc = psh.main(
            _resume(dest),
            fetcher_factory=factory,
            sleep=Sleeps(),
            live_stores=[live],
            tickers=None,
        )
        assert rc == psh.EXIT_REFUSED
        assert f.calls == []
        assert stray.read_bytes() == b"not from this run"
        assert re.search(r"REFUSED: .*not a file this run wrote", _log(caplog))

    def test_a_file_written_before_a_crash_is_resumed_over(
        self, live: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Must-survive: a crash between the parquet write and the state update leaves a
        file this run wrote but never marked ok; resume rewrites it."""
        dest = tmp_path / "d"
        real_save = EquityDataStore.save_prices

        def save_then_crash(self: EquityDataStore, ticker: str, df: pd.DataFrame, **kw: Any) -> int:
            rows: int = real_save(self, ticker, df, **kw)
            if ticker == "BBB":
                raise RuntimeError("crash after the write, before the state update")
            return rows

        with monkeypatch.context() as m:
            m.setattr(EquityDataStore, "save_prices", save_then_crash)
            with pytest.raises(RuntimeError, match="crash after the write"):
                _run(_window(dest), StubFetcher(), live)
        assert (dest / "store" / "prices" / "BBB.parquet").is_file()
        assert "BBB" not in _entries(dest) or _entries(dest)["BBB"]["status"] != "ok"

        second = StubFetcher()
        assert _run(_resume(dest), second, live) == psh.EXIT_OK
        assert second.tickers_called() == ["BBB", "CCC"]


# ── manifest and summary ─────────────────────────────────────────────────────────────


def _sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


class TestManifestAndSummary:
    def test_the_manifest_lists_exactly_the_price_files_with_their_sha256(
        self, live: Path, tmp_path: Path
    ) -> None:
        dest = tmp_path / "d"
        assert _run(_window(dest), StubFetcher({"CCC": "empty"}), live) == psh.EXIT_INCOMPLETE
        assert _run(_resume(dest), StubFetcher({"CCC": "empty"}), live) == psh.EXIT_OK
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
        assert _run(_window(dest), f, live) == psh.EXIT_INCOMPLETE
        assert _run(_resume(dest), StubFetcher({"CCC": "empty"}), live) == psh.EXIT_OK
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
        ccc = s["tickers"]["CCC"]
        assert {k: ccc[k] for k in ("status", "rows", "first", "last", "empty_answers")} == {
            "status": "missing",
            "rows": 0,
            "first": None,
            "last": None,
            "empty_answers": 2,
        }
        assert "no bars" in ccc["reason"]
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

    def test_early_enders_are_listed_past_seven_days(self, live: Path, tmp_path: Path) -> None:
        """A ticker whose bars stop well before --end is flagged, mirroring late_start."""
        dest = tmp_path / "d"
        argv = ["--dest", str(dest), "--start", "2016-01-04", "--end", "2016-01-29"]
        f = StubFetcher(
            {
                "FULL": _frame("FULL", ["2016-01-04", "2016-01-29"]),
                "EDGE": _frame("EDGE", ["2016-01-04", "2016-01-22"]),  # end - 7: not early
                "EARLY": _frame("EARLY", ["2016-01-04", "2016-01-21"]),  # end - 8: early
            }
        )
        assert _run(argv, f, live, tickers=["FULL", "EDGE", "EARLY"]) == psh.EXIT_OK
        s = json.loads((dest / psh.SUMMARY_NAME).read_text())
        assert s["early_end"] == ["EARLY"]
        assert s["n_early_end"] == 1
        assert s["early_end_days"] == 7
        assert s["late_start"] == []

    def test_an_empty_answer_is_missing_with_a_reason_and_asked_again_on_resume(
        self, live: Path, tmp_path: Path
    ) -> None:
        """A 200 with no bars cannot be told from a truncated answer, so one is not final:
        it is recorded with its reason and asked again by --resume."""
        dest = tmp_path / "d"
        assert _run(_window(dest), StubFetcher({"CCC": "empty"}), live) == psh.EXIT_INCOMPLETE
        ccc = _entries(dest)["CCC"]
        assert ccc["status"] == "missing"
        assert ccc["empty_answers"] == 1
        assert "no bars" in ccc["reason"] and "2016-01-04..2016-01-08" in ccc["reason"]
        assert not (dest / psh.MANIFEST_NAME).exists()

        second = StubFetcher({"CCC": "empty"})
        assert _run(_resume(dest), second, live) == psh.EXIT_OK
        assert second.tickers_called() == ["CCC"]
        assert json.loads((dest / psh.SUMMARY_NAME).read_text())["missing"] == ["CCC"]

    def test_an_empty_answer_then_bars_on_resume_is_ok(self, live: Path, tmp_path: Path) -> None:
        dest = tmp_path / "d"
        assert _run(_window(dest), StubFetcher({"CCC": "empty"}), live) == psh.EXIT_INCOMPLETE
        assert _run(_resume(dest), StubFetcher(), live) == psh.EXIT_OK
        s = json.loads((dest / psh.SUMMARY_NAME).read_text())
        assert s["missing"] == [] and s["n_ok"] == 3

    def test_finalize_refuses_a_file_for_a_ticker_not_marked_ok(
        self,
        live: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """BBB's bars were written, then the run crashed; on resume BBB answers with no
        bars twice. Its file is not an ok ticker's file, so nothing is frozen."""
        dest = tmp_path / "d"
        real_save = EquityDataStore.save_prices

        def save_then_crash(self: EquityDataStore, ticker: str, df: pd.DataFrame, **kw: Any) -> int:
            rows: int = real_save(self, ticker, df, **kw)
            if ticker == "BBB":
                raise RuntimeError("crash after the write")
            return rows

        with monkeypatch.context() as m:
            m.setattr(EquityDataStore, "save_prices", save_then_crash)
            with pytest.raises(RuntimeError):
                _run(_window(dest), StubFetcher(), live)
        assert _run(_resume(dest), StubFetcher({"BBB": "empty"}), live) == psh.EXIT_INCOMPLETE
        rc = _run(_resume(dest), StubFetcher({"BBB": "empty"}), live)
        assert rc == psh.EXIT_REFUSED
        assert not (dest / psh.MANIFEST_NAME).exists()
        assert re.search(r"REFUSED: .*not marked ok.*BBB", _log(caplog))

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
        script = {"AAA": "empty", "BBB": "empty", "CCC": "empty"}
        assert _run(_window(dest), StubFetcher(script), live) == psh.EXIT_INCOMPLETE
        # Every ticker now confirmed missing: still nothing to freeze.
        assert _run(_resume(dest), StubFetcher(script), live) == psh.EXIT_INCOMPLETE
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
