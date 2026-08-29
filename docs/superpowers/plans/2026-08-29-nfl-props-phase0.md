# NFL Props Phase 0 — Observer Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Ship the record-only NFL player-prop **observer** before Sep 9, 2026 — capture every open Kalshi prop ladder with real quotes hourly, backfill the 2025 season, resolve players to `gsis_id`, materialise per-player game stats from `plays`, score cheap baselines against the decision-time market ladder offline, and lock the pre-registration — plus the independent P1 scanner fix. **No orders, no model, no routing.**

**Architecture:** A new `sibyl.domains.nfl_props` package (parser + player resolver + baselines + ladder scoring) that is deliberately NOT registered as a trading domain in Phase 0; two oneshot scripts (`capture_nfl_prop_ladders.py` hourly via a user-scope timer, `backfill_nfl_prop_history.py` once) writing to three new PG tables (migration 064); one SQL view + materialized view over `plays`; one offline scorer script producing the 2025 paired read; one pre-registration doc. The existing NFL parser is narrowed so it can never claim a prop ticker.

**Tech Stack:** Python 3.13, httpx (Kalshi client already wraps it), psycopg2 via `sibyl.db.SibylDatabase`, alembic (raw SQL migrations), TimescaleDB hypertables, numpy, pytest (+ `pytest.mark.asyncio`, `unittest.mock.AsyncMock`), systemd user units, Typer CLI.

**Spec:** `docs/superpowers/specs/2026-08-29-nfl-player-props-design.md` (§3.1 P0-1…P0-9, §6, Appendix A). Read it first; every task below cites its P0 item.

## Global Constraints

- **All money in integer cents** (`yes_bid`/`yes_ask` are cents ints after `parse_market_listing`; never floats for money).
- **Risk `*_pct` are fractions** — not touched here, but any config you add follows it.
- **No PG writes from unit tests** (`sibyl.db` has an ambient write-refusal guard under pytest). Every writer takes a `db` argument; unit tests pass a fake. DB-touching tests are `@pytest.mark.integration`.
- **Fail closed, never silent**: an unparseable ticker, an unresolved player, a one-sided quote → counted + logged at WARNING/ERROR, never defaulted.
- **Kalshi API**: authenticated `KalshiClient` (20 reads/s bucket). Field names are `*_dollars` / `*_fp` strings; `parse_market_listing` already converts. Unauthenticated reads 429 at ~30/min — never use raw `urllib` in shipped code.
- **Series tickers churn season-to-season** (2025 `KXNFLANYTD` → 2026 `KXNFLTD`): the series list is CONFIG (`configs/nfl_props_series.toml`), not code.
- **Idempotent writes**: every table has a natural key + `ON CONFLICT DO NOTHING/UPDATE`; scripts are resumable.
- **Worktree**: `/Users/dro/rice/sibyl-nfl-props` on `claude/nfl-props-2026-08-29`. Commit with literal paths: `git -C /Users/dro/rice/sibyl-nfl-props …`. Run tests with the worktree venv: `uv sync --extra dev` once, then `./.venv/bin/pytest …` from inside the worktree (a bare `uv run pytest` can silently run MAIN's source).
- **Before every push**: `just pre-push`.
- **Task 1 ships as its OWN PR** (P1, independent of props). Tasks 2-12 ship on the props branch.
- Line numbers below were verified 2026-08-29 against `origin/main` @ `51aa49c6`; re-grep before editing.

---

## File Structure

| Path | Responsibility | Task |
|---|---|---|
| `src/sibyl/domains/nfl/market_scanner.py` | add `KXNFLGAME` to the series list (P1) | 1 |
| `tests/unit/domains/nfl/test_market_scanner.py` | per-series discovery test | 1 |
| `src/sibyl/exchanges/kalshi/schemas.py` | `parse_market_listing` gains `yes_bid_size`/`yes_ask_size` | 2 |
| `src/sibyl/exchanges/kalshi/client.py` | `get_candlesticks(...)` | 2 |
| `tests/unit/exchanges/kalshi/{test_schemas,test_client}.py` | tests for both | 2 |
| `configs/nfl_props_series.toml` | season-scoped series allow-list (stat, rung unit) | 3 |
| `src/sibyl/domains/nfl_props/__init__.py` | package | 3 |
| `src/sibyl/domains/nfl_props/series.py` | load/validate the TOML | 3 |
| `src/sibyl/domains/nfl_props/parser.py` | `PropTicker` + `NFLPropsContractParser` | 3 |
| `src/sibyl/domains/nfl/parser.py` | narrow `NFL_PREFIXES` (no bare `KXNFL`) | 3 |
| `tests/unit/domains/nfl_props/test_parser.py`, `tests/unit/domains/nfl/test_parser.py` | grammar + "nfl never claims a prop" regression | 3 |
| `migrations/versions/064_nfl_prop_observer.py` | `nfl_prop_ladder_snapshots`, `nfl_prop_market_results`, `nfl_props_unresolved_players`, `nfl_prop_odds_lines` | 4 |
| `src/sibyl/domains/nfl_props/store.py` | typed row dataclasses + idempotent writers (take `db`) | 4 |
| `tests/unit/domains/nfl_props/test_store.py` | writers against a fake db | 4 |
| `src/sibyl/domains/nfl_props/players.py` | `resolve_player(...)` via `rosters_weekly` | 5 |
| `tests/unit/domains/nfl_props/test_players.py` | resolver (fake db rows) | 5 |
| `scripts/capture_nfl_prop_ladders.py` | hourly capture oneshot | 6 |
| `deploy/systemd-user/sibyl-nfl-props-capture.{service,timer}` | unit + timer | 6 |
| `tests/unit/scripts/test_capture_nfl_prop_ladders.py` | capture logic with fake client/db | 6 |
| `scripts/backfill_nfl_prop_history.py` | 2025 backfill (events → markets → candlesticks → results) | 7 |
| `tests/unit/scripts/test_backfill_nfl_prop_history.py` | candle→snapshot mapping, resumability | 7 |
| `migrations/versions/065_player_game_stats.py` | VIEW + MATERIALIZED VIEW over `plays ⋈ games` | 8 |
| `src/sibyl/cli/ingest_cli.py` | refresh the matview after `ingest_pbp.R` | 8 |
| `tests/unit/cli/test_ingest_all_ordering.py` | ordering pin extended | 8 |
| `src/sibyl/domains/nfl_props/ladder.py` | ladder → exceedance → masses; PAVA; mean-threshold Brier; CRPS wrapper | 9 |
| `src/sibyl/domains/nfl_props/baselines.py` | `market_ladder`, `empirical_player`, `sportsbook_anchor` | 9 |
| `tests/unit/domains/nfl_props/{test_ladder,test_baselines}.py` | pure-function tests | 9 |
| `src/sibyl/domains/nfl/ingestion/odds_props.py` | Odds API player-prop lines (historical + live), credit-capped | 10 |
| `tests/unit/domains/nfl/ingestion/test_odds_props.py` | parsing + budget guard | 10 |
| `scripts/score_nfl_prop_history.py` | the 2025 paired read + scalar-void investigation → `reports/nfl_props/2025_paired_read.json` | 11 |
| `tests/unit/scripts/test_score_nfl_prop_history.py` | anchor selection, game-cluster bootstrap | 11 |
| `docs/preregistration/2026-09-nfl-props-observer.md` | locked prereg | 12 |
| `CLAUDE.md`, `deploy/README.md`, `docs/KEY_CLASSES.md`, `src/sibyl/domains/nfl_props/README.md` | docs sync | 12 |

---

### Task 1: Scanner series fix — `KXNFLGAME` (P1, own PR) — spec P0-1

**Files:**
- Modify: `src/sibyl/domains/nfl/market_scanner.py:32-40`
- Test: `tests/unit/domains/nfl/test_market_scanner.py`

**Interfaces:**
- Consumes: `NFLMarketScanner.scan(status=...)` (existing), `NFL_SERIES_TICKERS` (existing list).
- Produces: `NFL_SERIES_TICKERS` containing `"KXNFLGAME"` first.

- [ ] **Step 1: Write the failing test** — append to `tests/unit/domains/nfl/test_market_scanner.py`:

```python
class TestSeriesDiscovery:
    """Live API 2026-08-29: get_events(series_ticker='KXNFL') returns ZERO open
    events; KXNFLGAME is its own series (34 events). The scanner must query it."""

    def test_kxnflgame_is_a_listed_series(self) -> None:
        from sibyl.domains.nfl.market_scanner import NFL_SERIES_TICKERS

        assert "KXNFLGAME" in NFL_SERIES_TICKERS

    @pytest.mark.asyncio
    async def test_scan_queries_kxnflgame_series(self, mock_client: MagicMock) -> None:
        async def _events(*, series_ticker: str, status: str | None = None):
            if series_ticker == "KXNFLGAME":
                return [_make_event("KXNFLGAME-26SEP10SFLAR", series_ticker="KXNFLGAME")]
            return []

        mock_client.get_events = AsyncMock(side_effect=_events)
        mock_client.get_markets = AsyncMock(
            return_value=[
                _make_market("KXNFLGAME-26SEP10SFLAR-SF", event_ticker="KXNFLGAME-26SEP10SFLAR"),
                _make_market("KXNFLGAME-26SEP10SFLAR-LAR", event_ticker="KXNFLGAME-26SEP10SFLAR"),
            ]
        )
        scanner = NFLMarketScanner(mock_client)
        summary = await scanner.scan(status="open")
        queried = {c.kwargs["series_ticker"] for c in mock_client.get_events.call_args_list}
        assert "KXNFLGAME" in queried
        assert {m.ticker for m in summary.markets} == {
            "KXNFLGAME-26SEP10SFLAR-SF",
            "KXNFLGAME-26SEP10SFLAR-LAR",
        }
```

- [ ] **Step 2: Run to verify it fails**

Run: `./.venv/bin/pytest tests/unit/domains/nfl/test_market_scanner.py::TestSeriesDiscovery -v`
Expected: 2 FAILED (`"KXNFLGAME" in NFL_SERIES_TICKERS` is False; no market found).

- [ ] **Step 3: Implement** — in `src/sibyl/domains/nfl/market_scanner.py` replace the list:

```python
NFL_SERIES_TICKERS: list[str] = [
    "KXNFLGAME",  # Per-game moneylines — its OWN series on Kalshi. Verified
    # 2026-08-29: get_events(series_ticker="KXNFL") returned 0 open events
    # while "KXNFLGAME" returned 34; the bare prefix does NOT match by prefix.
    "KXNFL",  # Legacy season-scoped (KXNFL-{YY}-WIN-*) + anything still listed there
    "KXSB",  # Super Bowl winner
    "KXAFC",  # AFC Championship winner
    "KXNFC",  # NFC Championship winner
    "KXNFLDIV",  # Division winners
    "KXNFLMVP",  # MVP award
    "KXNFLPREPACK",  # Pre-pack parlays
]
```

Then fix the positional `side_effect=[...]` lists in `tests/unit/domains/nfl/test_contract_generator.py` (e.g. `:207-225`) and `test_market_scanner.py` that assume exactly 7 series: they now need **8** entries (add one `[]`). Grep: `rg -n "side_effect=\[" tests/unit/domains/nfl/`.

- [ ] **Step 4: Run tests**

Run: `./.venv/bin/pytest tests/unit/domains/nfl/test_market_scanner.py tests/unit/domains/nfl/test_contract_generator.py -q`
Expected: all PASS.

- [ ] **Step 5: Commit + open its own PR**

```bash
git -C /Users/dro/rice/sibyl-nfl-props checkout -b claude/nfl-scanner-kxnflgame-2026-08-29 origin/main
# (re-apply the two file edits on this branch, then)
git -C /Users/dro/rice/sibyl-nfl-props add src/sibyl/domains/nfl/market_scanner.py tests/unit/domains/nfl/
git -C /Users/dro/rice/sibyl-nfl-props commit -m "fix(nfl): scan KXNFLGAME as its own series — KXNFL returns zero game events"
git -C /Users/dro/rice/sibyl-nfl-props push -u origin claude/nfl-scanner-kxnflgame-2026-08-29
gh pr create -R sibyl-o/sibyl --head claude/nfl-scanner-kxnflgame-2026-08-29 --base main \
  --title "fix(nfl): scan KXNFLGAME as its own series (P1 before Sep 9)" \
  --body-file /path/to/body.md   # body: the live-probe evidence from the spec Appendix A.1
git -C /Users/dro/rice/sibyl-nfl-props checkout claude/nfl-props-2026-08-29
```

Deploy note for the operator (in the PR body): after merge, `git pull` on gmk + `systemctl --user restart sibyl-paper-nfl` (daemons import once), then `sibyl markets --domain nfl` must list `KXNFLGAME-26SEP*` tickers.

---

### Task 2: Kalshi client — bid/ask sizes + candlesticks — spec P0-3/P0-4

**Files:**
- Modify: `src/sibyl/exchanges/kalshi/schemas.py:437-501` (`parse_market_listing`)
- Modify: `src/sibyl/exchanges/kalshi/client.py` (add `get_candlesticks` after `get_markets`, ~line 610)
- Test: `tests/unit/exchanges/kalshi/test_schemas.py`, `tests/unit/exchanges/kalshi/test_client.py`

**Interfaces:**
- Produces: `parse_market_listing(data) -> dict` now also has `"yes_bid_size": int`, `"yes_ask_size": int` (contracts, from `yes_bid_size_fp`/`yes_ask_size_fp`, 0 when absent).
- Produces: `async KalshiClient.get_candlesticks(series_ticker: str, market_ticker: str, *, start_ts: int, end_ts: int, period_interval: int = 60) -> list[dict]` returning the raw candlestick dicts (`end_period_ts`, `price{open_dollars,...}`, `yes_bid{...}`, `yes_ask{...}`, `volume_fp`, `open_interest_fp`).

- [ ] **Step 1: Failing tests**

`tests/unit/exchanges/kalshi/test_schemas.py` — append:

```python
def test_parse_market_listing_reads_fp_sizes() -> None:
    from sibyl.exchanges.kalshi.schemas import parse_market_listing

    d = parse_market_listing(
        {
            "ticker": "KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350",
            "event_ticker": "KXNFLPASSYDS-26SEP10SFLAR",
            "yes_bid_dollars": "0.0800",
            "yes_ask_dollars": "0.0900",
            "yes_bid_size_fp": "37.98",
            "yes_ask_size_fp": "538.00",
            "volume_fp": "128.78",
            "strike_type": "greater",
            "floor_strike": 349.5,
        }
    )
    assert (d["yes_bid"], d["yes_ask"]) == (8, 9)
    assert (d["yes_bid_size"], d["yes_ask_size"]) == (37, 538)
    assert d["volume"] == 128
    assert d["floor_strike"] == 349.5


def test_parse_market_listing_sizes_default_zero() -> None:
    from sibyl.exchanges.kalshi.schemas import parse_market_listing

    d = parse_market_listing({"ticker": "X", "event_ticker": "E"})
    assert (d["yes_bid_size"], d["yes_ask_size"]) == (0, 0)
```

`tests/unit/exchanges/kalshi/test_client.py` — find the existing `httpx.MockTransport`-style helper (`handle_async_request` at ~:94) and add, following its pattern for building a client with a fake transport:

```python
def test_get_candlesticks_path_and_params(client_with_transport) -> None:
    """Path is /series/{series}/markets/{ticker}/candlesticks; params start_ts/end_ts/period_interval."""
    client, transport = client_with_transport(
        {"candlesticks": [{"end_period_ts": 1787878800, "price": {"close_dollars": "0.06"},
                           "yes_bid": {"close_dollars": "0.03"}, "yes_ask": {"close_dollars": "0.04"},
                           "volume_fp": "725.92", "open_interest_fp": "734.60"}]}
    )
    rows = asyncio.run(
        client.get_candlesticks(
            "KXNFLPASSYDS", "KXNFLPASSYDS-26AUG27PITBUF-BUFSBUECHELE6-250",
            start_ts=1787800000, end_ts=1787900000, period_interval=60,
        )
    )
    req = transport.last_request
    assert req.url.path.endswith(
        "/series/KXNFLPASSYDS/markets/KXNFLPASSYDS-26AUG27PITBUF-BUFSBUECHELE6-250/candlesticks"
    )
    assert dict(req.url.params) == {"start_ts": "1787800000", "end_ts": "1787900000", "period_interval": "60"}
    assert rows[0]["volume_fp"] == "725.92"
```

(If no `client_with_transport` fixture exists, build one in the test module: `KalshiClient(auth=<test KalshiAuth from the file's existing fixture>)` then `client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url=client._base_url)` where `handler` records `transport.last_request = request` and returns `httpx.Response(200, json=payload)`.)

- [ ] **Step 2: Run to verify failure**

Run: `./.venv/bin/pytest tests/unit/exchanges/kalshi/test_schemas.py -k sizes tests/unit/exchanges/kalshi/test_client.py -k candlesticks -v`
Expected: FAIL (`KeyError: 'yes_bid_size'`; `AttributeError: get_candlesticks`).

- [ ] **Step 3: Implement**

In `parse_market_listing`, after the `oi` block:

```python
    def _fp_size(field: str) -> int:
        raw = data.get(field)
        if raw in (None, ""):
            return 0
        try:
            return int(float(raw))
        except (ValueError, TypeError):
            return 0

    yes_bid_size = _fp_size("yes_bid_size_fp")
    yes_ask_size = _fp_size("yes_ask_size_fp")
```

and add to the returned dict: `"yes_bid_size": yes_bid_size, "yes_ask_size": yes_ask_size,`.

In `client.py`, after `get_markets`:

```python
    async def get_candlesticks(
        self,
        series_ticker: str,
        market_ticker: str,
        *,
        start_ts: int,
        end_ts: int,
        period_interval: int = 60,
    ) -> list[dict]:
        """Historical OHLC candles for one market (raw Kalshi dicts).

        ``period_interval`` is minutes (1, 60, 1440). Each candle carries
        ``end_period_ts`` plus ``price``/``yes_bid``/``yes_ask`` sub-dicts with
        ``*_dollars`` strings and ``volume_fp``/``open_interest_fp`` strings — the
        caller converts (``int(float(x) * 100)`` for prices). Returned unparsed
        so the observer can persist the venue's own numbers verbatim.
        """
        data = await self._request(
            "GET",
            f"/series/{series_ticker}/markets/{market_ticker}/candlesticks",
            params={
                "start_ts": int(start_ts),
                "end_ts": int(end_ts),
                "period_interval": int(period_interval),
            },
        )
        return list(data.get("candlesticks", []))
```

- [ ] **Step 4: Run tests** — same command; expected PASS. Then `./.venv/bin/pytest tests/unit/exchanges/kalshi -q` (no regressions).

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl-nfl-props add src/sibyl/exchanges/kalshi/schemas.py src/sibyl/exchanges/kalshi/client.py tests/unit/exchanges/kalshi/
git -C /Users/dro/rice/sibyl-nfl-props commit -m "feat(kalshi): parse bid/ask sizes; add get_candlesticks"
```

---

### Task 3: `nfl_props` parser + series config + NFL parser narrowing — spec P0-2

**Files:**
- Create: `configs/nfl_props_series.toml`, `src/sibyl/domains/nfl_props/__init__.py`, `src/sibyl/domains/nfl_props/series.py`, `src/sibyl/domains/nfl_props/parser.py`
- Modify: `src/sibyl/domains/nfl/parser.py:42` (`NFL_PREFIXES`)
- Test: `tests/unit/domains/nfl_props/__init__.py` (empty), `tests/unit/domains/nfl_props/test_parser.py`, `tests/unit/domains/nfl/test_parser.py`

**Interfaces:**
- Produces: `PropSeries(ticker: str, stat: str, unit: str, season: int)`; `load_series(path: Path | None = None) -> dict[str, PropSeries]` keyed by series ticker.
- Produces: `PropTicker` dataclass and `parse_prop_ticker(ticker: str, series: dict[str, PropSeries]) -> PropTicker | None`; `NFLPropsContractParser(ContractParser)` with `can_handle`/`parse` returning `ContractMetadata(domain="nfl_props", contract_type="player_prop", extra={...})`.
- `extra` keys (consumed by Tasks 5, 6, 11 and later phases): `series, stat, unit, season, game_date (YYYY-MM-DD), away_team, home_team, game_key (f"{season}-{MON}{DD}-{away}{home}"), team, team_ambiguous (bool), initial, surname, jersey (int|None), rung (float = floor_strike + 0.5 unit), floor_strike (float), strike_type ("greater"), event_ticker, player_key (the raw token e.g. "SFBPURDY13")`.

- [ ] **Step 1: Write `configs/nfl_props_series.toml`**

```toml
# NFL player-prop series on Kalshi — season-scoped ALLOW-LIST (spec §3.1 P0-2).
# Tickers churn between seasons (2025 anytime-TD = KXNFLANYTD, 2026 = KXNFLTD),
# so this is config, not code. `unit` is the rung spacing implied by the ticker
# suffix: a "-350" passing-yards rung means floor_strike 349.5, i.e. unit 1 yard.
# stat names are the player_game_stats column names (Task 8).

[[series]]
ticker = "KXNFLPASSYDS"
stat = "passing_yards"
unit = "yards"
seasons = [2025, 2026]

[[series]]
ticker = "KXNFLRECYDS"
stat = "receiving_yards"
unit = "yards"
seasons = [2025, 2026]

[[series]]
ticker = "KXNFLRSHYDS"
stat = "rushing_yards"
unit = "yards"
seasons = [2025, 2026]

[[series]]
ticker = "KXNFLREC"
stat = "receptions"
unit = "count"
seasons = [2025, 2026]

[[series]]
ticker = "KXNFLPASSTDS"
stat = "passing_tds"
unit = "count"
seasons = [2025, 2026]

[[series]]
ticker = "KXNFLTD"
stat = "touchdowns"
unit = "count"
seasons = [2026]

[[series]]
ticker = "KXNFLANYTD"
stat = "touchdowns"
unit = "count"
seasons = [2025]
```

- [ ] **Step 2: Failing tests** — `tests/unit/domains/nfl_props/test_parser.py`:

```python
from __future__ import annotations

import pytest

from sibyl.domains.nfl_props.parser import NFLPropsContractParser, parse_prop_ticker
from sibyl.domains.nfl_props.series import load_series

SERIES = load_series()


@pytest.mark.parametrize(
    "ticker,expected",
    [
        (
            "KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350",
            dict(series="KXNFLPASSYDS", stat="passing_yards", season=2026, game_date="2026-09-10",
                 away_team="SF", home_team="LAR", team="SF", initial="B", surname="PURDY",
                 jersey=13, floor_strike=349.5, event_ticker="KXNFLPASSYDS-26SEP10SFLAR",
                 game_key="2026-SEP10-SFLAR", player_key="SFBPURDY13"),
        ),
        (
            "KXNFLREC-26SEP10SFLAR-SFMEVANS5-9",
            dict(series="KXNFLREC", stat="receptions", team="SF", surname="EVANS", jersey=5, floor_strike=8.5),
        ),
        (
            "KXNFLTD-26SEP09NESEA-SEAKWALKER9-2",
            dict(series="KXNFLTD", stat="touchdowns", away_team="NE", home_team="SEA", team="SEA",
                 surname="WALKER", jersey=9, floor_strike=1.5),
        ),
        (
            "KXNFLANYTD-25DEC07CHIGB-GBJLOVE10-1",
            dict(series="KXNFLANYTD", season=2025, away_team="CHI", home_team="GB", team="GB", floor_strike=0.5),
        ),
        (
            # Kalshi codes JAC/WSH are NOT in nflreadr's VALID_TEAMS (JAX/WAS) — must still parse
            "KXNFLRSHYDS-26SEP14WSHJAC-JACTETIENNE1-70",
            dict(series="KXNFLRSHYDS", away_team="WSH", home_team="JAC", team="JAC", surname="ETIENNE", jersey=1, floor_strike=69.5),
        ),
    ],
)
def test_parse_prop_ticker_grammar(ticker: str, expected: dict) -> None:
    t = parse_prop_ticker(ticker, SERIES)
    assert t is not None, ticker
    for k, v in expected.items():
        assert getattr(t, k) == v, (k, getattr(t, k), v)


@pytest.mark.parametrize(
    "ticker",
    [
        "KXNFLGAME-26SEP10SFLAR-SF",  # a game moneyline is NOT a prop
        "KXNFLPASSYDS-26SEP10SFLAR",  # event ticker, no player/rung
        "KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13",  # no rung
        "KXNFLPASSYDS-26SEP10ZZQQ-ZZBPURDY13-350",  # unknown teams
        "KXNFLLONGREC-26SEP10SFLAR-SFMEVANS5-40",  # series not in the allow-list
    ],
)
def test_parse_prop_ticker_rejects(ticker: str) -> None:
    assert parse_prop_ticker(ticker, SERIES) is None


def test_contract_parser_metadata_shape() -> None:
    p = NFLPropsContractParser()
    cid = "KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350"
    assert p.can_handle(cid)
    assert not p.can_handle("KXNFLGAME-26SEP10SFLAR-SF")
    md = p.parse(cid)
    assert md is not None
    assert md.domain == "nfl_props" and md.contract_type == "player_prop" and md.raw_id == cid
    for key in ("series", "stat", "season", "game_date", "away_team", "home_team", "game_key",
                "team", "team_ambiguous", "initial", "surname", "jersey", "rung", "floor_strike",
                "strike_type", "event_ticker", "player_key"):
        assert key in md.extra, key
    assert md.extra["strike_type"] == "greater"
    assert md.extra["rung"] == 350.0


def test_team_ambiguity_flagged_for_la_vs_lac() -> None:
    """'LA' is a prefix of 'LAC': the token could be LA+CJHERBERT or LAC+JHERBERT.
    The parser must not guess silently — prefer the longer code and flag it."""
    t = parse_prop_ticker("KXNFLPASSYDS-26SEP14LALAC-LACJHERBERT10-250", SERIES)
    assert t is not None
    assert t.team == "LAC" and t.team_ambiguous is True
```

`tests/unit/domains/nfl/test_parser.py` — append:

```python
def test_nfl_parser_never_claims_a_prop_series() -> None:
    """Regression: can_handle was startswith('KXNFL'), so every prop ticker was
    claimed and parse() returned None -> silently unroutable (spec §3)."""
    from sibyl.domains.nfl.parser import NFLContractParser
    from sibyl.domains.nfl_props.series import load_series

    p = NFLContractParser()
    for s in load_series():
        assert not p.can_handle(f"{s}-26SEP10SFLAR-SFBPURDY13-350"), s
    # and still claims what it parses
    assert p.can_handle("KXNFLGAME-26SEP10SFLAR-SF")
    assert p.can_handle("KXNFL-26-WIN-KC")
    assert p.can_handle("KXSB-26-KC")
```

- [ ] **Step 3: Run to verify failure**

Run: `./.venv/bin/pytest tests/unit/domains/nfl_props/test_parser.py tests/unit/domains/nfl/test_parser.py -k "prop" -v`
Expected: ImportError / FAIL.

- [ ] **Step 4: Implement**

`src/sibyl/domains/nfl_props/__init__.py`:

```python
"""NFL player-prop OBSERVER domain (Phase 0 — record-only; never routed).

Design: docs/superpowers/specs/2026-08-29-nfl-player-props-design.md.
Kalshi lists props as ladders of independent binary ``greater`` rungs
(``KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350``, floor_strike 349.5). This
package parses them, resolves players to gsis_id, and scores baselines
against the decision-time market ladder. It is deliberately NOT registered
as a trading domain in Phase 0.
"""
```

`src/sibyl/domains/nfl_props/series.py`:

```python
"""Season-scoped allow-list of Kalshi NFL prop series (configs/nfl_props_series.toml)."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

_DEFAULT_PATH = Path(__file__).resolve().parents[3].parent / "configs" / "nfl_props_series.toml"


@dataclass(frozen=True)
class PropSeries:
    ticker: str
    stat: str
    unit: str  # "yards" | "count"
    seasons: tuple[int, ...]


def load_series(path: Path | None = None) -> dict[str, PropSeries]:
    """Return {series_ticker: PropSeries}. Raises on a malformed file (fail closed)."""
    p = path or _DEFAULT_PATH
    with p.open("rb") as fh:
        raw = tomllib.load(fh)
    out: dict[str, PropSeries] = {}
    for row in raw.get("series", []):
        s = PropSeries(
            ticker=str(row["ticker"]).upper(),
            stat=str(row["stat"]),
            unit=str(row["unit"]),
            seasons=tuple(int(x) for x in row["seasons"]),
        )
        if s.unit not in ("yards", "count"):
            raise ValueError(f"{s.ticker}: unit must be yards|count, got {s.unit}")
        out[s.ticker] = s
    if not out:
        raise ValueError(f"no [[series]] rows in {p}")
    return out


def series_for_season(series: dict[str, PropSeries], season: int) -> list[str]:
    return [t for t, s in series.items() if season in s.seasons]
```

`src/sibyl/domains/nfl_props/parser.py`:

```python
"""Kalshi NFL player-prop ticker grammar (verified live 2026-08-29).

``KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350``
  {SERIES}-{YY}{MON}{DD}{AWAY}{HOME}-{TEAM}{INITIAL}{SURNAME}{JERSEY}-{RUNG}

The rung ``350`` means ``floor_strike = 349.5`` (``350+``). Team codes are
2-3 letters concatenated with no separator, so the AWAYHOME blob and the
TEAM prefix of the player token are both resolved against the canonical
team set — never guessed. ``LA``/``LAC`` (and any pair where one code is a
prefix of the other) is flagged ``team_ambiguous`` and left to the roster
resolver (players.py), which has jersey + surname to disambiguate.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass

from sibyl.domains.base import ContractMetadata, ContractParser
from sibyl.domains.nfl.teams import VALID_TEAMS
from sibyl.domains.nfl_props.series import PropSeries, load_series

# Own month map — the NFL parser has one under a private name; do not couple to it.
_MONTH_MAP = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}

# Kalshi team codes ≠ nflreadr codes for three clubs (verified 2026-08-29:
# VALID_TEAMS has JAX/WAS/LA/LAR but NOT JAC/WSH). Accept Kalshi's codes here;
# players.py maps to the DB form via team_for_db (Task 5 extends _TO_DB).
KALSHI_TEAM_CODES: frozenset[str] = VALID_TEAMS | frozenset({"JAC", "WSH"})

_TICKER = re.compile(
    r"^(?P<series>KXNFL[A-Z]+)-(?P<yy>\d{2})(?P<mon>[A-Z]{3})(?P<dd>\d{2})(?P<teams>[A-Z]{4,6})"
    r"-(?P<player>[A-Z]{4,})(?P<jersey>\d{1,2})?-(?P<rung>\d+)$"
)


@dataclass(frozen=True)
class PropTicker:
    raw: str
    series: str
    stat: str
    unit: str
    season: int
    game_date: str
    away_team: str
    home_team: str
    game_key: str
    event_ticker: str
    player_key: str
    team: str
    team_ambiguous: bool
    initial: str
    surname: str
    jersey: int | None
    rung: float
    floor_strike: float
    strike_type: str = "greater"

    def extra(self) -> dict:
        d = asdict(self)
        d.pop("raw")
        return d


def _split_teams(blob: str) -> tuple[str, str] | None:
    """AWAYHOME → (away, home) using the canonical team set; None if not exactly one split."""
    hits: list[tuple[str, str]] = []
    for first_len in (2, 3):
        a, h = blob[:first_len], blob[first_len:]
        if 2 <= len(h) <= 3 and a in KALSHI_TEAM_CODES and h in KALSHI_TEAM_CODES:
            hits.append((a, h))
    return hits[0] if len(hits) == 1 else None


def _split_player(token: str, teams: tuple[str, str]) -> tuple[str, bool, str, str] | None:
    """TEAM+INITIAL+SURNAME → (team, ambiguous, initial, surname); prefer the longer team code."""
    cands = [t for t in sorted(set(teams), key=len, reverse=True) if token.startswith(t)]
    cands = [t for t in cands if len(token) - len(t) >= 3]  # initial + ≥2-letter surname
    if not cands:
        return None
    team = cands[0]
    rest = token[len(team):]
    return team, len(cands) > 1, rest[0], rest[1:]


def parse_prop_ticker(ticker: str, series: dict[str, PropSeries]) -> PropTicker | None:
    m = _TICKER.match(ticker.upper())
    if not m:
        return None
    s = series.get(m.group("series"))
    if s is None:
        return None
    month = _MONTH_MAP.get(m.group("mon"))
    if month is None:
        return None
    teams = _split_teams(m.group("teams"))
    if teams is None:
        return None
    player = _split_player(m.group("player"), teams)
    if player is None:
        return None
    season = 2000 + int(m.group("yy"))
    if season not in s.seasons:
        return None
    team, ambiguous, initial, surname = player
    dd = int(m.group("dd"))
    rung = float(m.group("rung"))
    event_ticker = f"{s.ticker}-{m.group('yy')}{m.group('mon')}{m.group('dd')}{m.group('teams')}"
    return PropTicker(
        raw=ticker.upper(),
        series=s.ticker,
        stat=s.stat,
        unit=s.unit,
        season=season,
        game_date=f"{season}-{month:02d}-{dd:02d}",
        away_team=teams[0],
        home_team=teams[1],
        game_key=f"{season}-{m.group('mon')}{dd:02d}-{teams[0]}{teams[1]}",
        event_ticker=event_ticker,
        player_key=m.group("player") + (m.group("jersey") or ""),
        team=team,
        team_ambiguous=ambiguous,
        initial=initial,
        surname=surname,
        jersey=int(m.group("jersey")) if m.group("jersey") else None,
        rung=rung,
        floor_strike=rung - 0.5,
    )


class NFLPropsContractParser(ContractParser):
    """ContractParser for the observer; registered ahead of ``nfl`` in Phase 1."""

    def __init__(self, series: dict[str, PropSeries] | None = None) -> None:
        self._series = series or load_series()

    def can_handle(self, contract_id: str) -> bool:
        return parse_prop_ticker(contract_id, self._series) is not None

    def parse(self, contract_id: str) -> ContractMetadata | None:
        t = parse_prop_ticker(contract_id, self._series)
        if t is None:
            return None
        return ContractMetadata(
            domain="nfl_props", contract_type="player_prop", raw_id=t.raw, extra=t.extra()
        )
```

Check `_MONTH_MAP` exists in `nfl/parser.py` (it is used at `:182`); if its name differs, import the real one.

`src/sibyl/domains/nfl/parser.py:42` — narrow:

```python
# Prefixes this parser ACTUALLY parses. Deliberately no bare "KXNFL": Kalshi's
# player-prop series (KXNFLPASSYDS, KXNFLRECYDS, …) share that prefix and were
# being claimed here, then parse() returned None → contract silently unroutable
# (spec 2026-08-29-nfl-player-props-design §3). "KXNFL-" (with the hyphen) keeps
# the legacy KXNFL-{YY}-WIN/SPREAD/TOTAL family; KXNFLDIV/KXNFLMVP are explicit.
NFL_PREFIXES = ("KXNFLGAME", "KXNFL-", "KXNFLDIV", "KXNFLMVP", "KXSB", "KXAFC", "KXNFC")
```

Run the whole NFL parser test file — if a legacy fixture used a `KXNFL` ticker without the hyphen form (e.g. `KXNFLTEST-…`), add that exact prefix to the tuple rather than re-widening.

- [ ] **Step 5: Run tests**

Run: `./.venv/bin/pytest tests/unit/domains/nfl_props tests/unit/domains/nfl/test_parser.py -q`
Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git -C /Users/dro/rice/sibyl-nfl-props add configs/nfl_props_series.toml src/sibyl/domains/nfl_props/ src/sibyl/domains/nfl/parser.py tests/unit/domains/nfl_props/ tests/unit/domains/nfl/test_parser.py
git -C /Users/dro/rice/sibyl-nfl-props commit -m "feat(nfl_props): prop ticker parser + series allow-list; nfl parser no longer claims KXNFL* props"
```

---

### Task 4: Migration 064 + typed store writers — spec P0-3/P0-4/P0-5/P0-7b

**Files:**
- Create: `migrations/versions/064_nfl_prop_observer.py`, `src/sibyl/domains/nfl_props/store.py`
- Test: `tests/unit/domains/nfl_props/test_store.py`

**Interfaces:**
- Produces tables: `nfl_prop_ladder_snapshots` (hypertable on `captured_at`; PK `(captured_at, ticker, source)`), `nfl_prop_market_results` (PK `ticker`), `nfl_props_unresolved_players` (PK `(season, team, player_key)`), `nfl_prop_odds_lines` (hypertable; PK `(captured_at, event_id, gsis_id, stat, bookmaker, line)`).
- Produces: `LadderSnapshot` dataclass (`captured_at: datetime, ticker, event_ticker, series, stat, player_key, gsis_id: str|None, game_key, floor_strike: float, yes_bid: int, yes_ask: int, yes_bid_size: int, yes_ask_size: int, last_price: int, volume: int, open_interest: int, status: str, source: str`), `MarketResult` (`ticker, event_ticker, result: str, expiration_value: str|None, settled_at: datetime|None, close_time: datetime|None`), `write_snapshots(db, rows) -> int`, `write_results(db, rows) -> int`, `write_unresolved(db, season, team, player_key, reason) -> None`.
- `db` duck-type: has `.get_connection()` context manager yielding a psycopg2 connection (`SibylDatabase` does).

- [ ] **Step 1: Migration** — `migrations/versions/064_nfl_prop_observer.py`:

```python
"""nfl_prop_observer — Phase-0 record-only tables for Kalshi NFL player props.

Revision ID: 064
Revises: 063
Create Date: 2026-08-30

Spec: docs/superpowers/specs/2026-08-29-nfl-player-props-design.md §3.1 (P0-3,
P0-4, P0-5, P0-7b). Props are ladders of independent binary `greater` rungs;
one row per (capture time, rung, source). `source` = 'live' (hourly timer) or
'candlestick' (2025 backfill, one row per hourly candle close). Sizes are
contracts (Kalshi *_size_fp), prices are integer cents. Nothing here is read
by any trading path.
"""

from __future__ import annotations

from alembic import op

revision: str = "064"
down_revision: str | None = "063"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS nfl_prop_ladder_snapshots (
            captured_at     TIMESTAMPTZ NOT NULL,
            ticker          TEXT NOT NULL,
            event_ticker    TEXT NOT NULL,
            series          TEXT NOT NULL,
            stat            TEXT NOT NULL,
            player_key      TEXT NOT NULL,
            gsis_id         TEXT,
            game_key        TEXT NOT NULL,
            floor_strike    DOUBLE PRECISION NOT NULL,
            yes_bid         INTEGER NOT NULL,
            yes_ask         INTEGER NOT NULL,
            yes_bid_size    INTEGER NOT NULL DEFAULT 0,
            yes_ask_size    INTEGER NOT NULL DEFAULT 0,
            last_price      INTEGER NOT NULL DEFAULT 0,
            volume          INTEGER NOT NULL DEFAULT 0,
            open_interest   INTEGER NOT NULL DEFAULT 0,
            status          TEXT NOT NULL,
            source          TEXT NOT NULL CHECK (source IN ('live', 'candlestick')),
            PRIMARY KEY (captured_at, ticker, source)
        );
        SELECT create_hypertable('nfl_prop_ladder_snapshots', by_range('captured_at'),
                                 if_not_exists => TRUE);
        CREATE INDEX IF NOT EXISTS nfl_prop_snap_game_idx
            ON nfl_prop_ladder_snapshots (game_key, series, captured_at DESC);
        CREATE INDEX IF NOT EXISTS nfl_prop_snap_ticker_idx
            ON nfl_prop_ladder_snapshots (ticker, captured_at DESC);

        CREATE TABLE IF NOT EXISTS nfl_prop_market_results (
            ticker           TEXT PRIMARY KEY,
            event_ticker     TEXT NOT NULL,
            result           TEXT NOT NULL,          -- 'yes' | 'no' | 'scalar' | ''
            expiration_value TEXT,
            settled_at       TIMESTAMPTZ,
            close_time       TIMESTAMPTZ,
            fetched_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS nfl_props_unresolved_players (
            season      INTEGER NOT NULL,
            team        TEXT NOT NULL,
            player_key  TEXT NOT NULL,
            reason      TEXT NOT NULL,
            first_seen  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            last_seen   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (season, team, player_key)
        );

        CREATE TABLE IF NOT EXISTS nfl_prop_odds_lines (
            captured_at  TIMESTAMPTZ NOT NULL,
            event_id     TEXT NOT NULL,             -- The Odds API event id
            game_key     TEXT,
            gsis_id      TEXT,
            player_name  TEXT NOT NULL,
            stat         TEXT NOT NULL,
            bookmaker    TEXT NOT NULL,
            line         DOUBLE PRECISION NOT NULL,
            over_price   INTEGER NOT NULL,          -- american odds
            under_price  INTEGER NOT NULL,
            source       TEXT NOT NULL CHECK (source IN ('live', 'historical')),
            PRIMARY KEY (captured_at, event_id, player_name, stat, bookmaker, line)
        );
        SELECT create_hypertable('nfl_prop_odds_lines', by_range('captured_at'),
                                 if_not_exists => TRUE);
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP TABLE IF EXISTS nfl_prop_odds_lines;
        DROP TABLE IF EXISTS nfl_props_unresolved_players;
        DROP TABLE IF EXISTS nfl_prop_market_results;
        DROP TABLE IF EXISTS nfl_prop_ladder_snapshots;
        """
    )
```

Note: `odds_history` in `schema.sql:437-462` uses the same `create_hypertable(..., by_range(...))` form — copy it exactly. Verify locally: `uv run alembic upgrade head` against the docker DB (`docker compose up -d db`), then `uv run alembic downgrade 063 && uv run alembic upgrade head`.

- [ ] **Step 2: Failing store test** — `tests/unit/domains/nfl_props/test_store.py`:

```python
from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime

from sibyl.domains.nfl_props.store import LadderSnapshot, MarketResult, write_results, write_snapshots


class _Cur:
    def __init__(self, sink: list) -> None:
        self.sink = sink
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.sink.append((sql, params))
        self.rowcount = 1


class _Conn:
    def __init__(self, sink: list) -> None:
        self.sink = sink
        self.committed = False

    def cursor(self):
        return _Cur(self.sink)

    def commit(self):
        self.committed = True


class FakeDb:
    def __init__(self) -> None:
        self.sql: list = []
        self.conn = _Conn(self.sql)

    @contextmanager
    def get_connection(self):
        yield self.conn


def _snap(**kw) -> LadderSnapshot:
    base = dict(
        captured_at=datetime(2026, 9, 8, 15, tzinfo=UTC), ticker="KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350",
        event_ticker="KXNFLPASSYDS-26SEP10SFLAR", series="KXNFLPASSYDS", stat="passing_yards",
        player_key="SFBPURDY13", gsis_id="00-0037834", game_key="2026-SEP10-SFLAR", floor_strike=349.5,
        yes_bid=8, yes_ask=9, yes_bid_size=37, yes_ask_size=538, last_price=10, volume=128,
        open_interest=120, status="active", source="live",
    )
    base.update(kw)
    return LadderSnapshot(**base)


def test_write_snapshots_uses_execute_values_and_on_conflict(monkeypatch) -> None:
    calls: list = []

    def fake_execute_values(cur, sql, rows, page_size=500):
        calls.append((sql, list(rows)))

    monkeypatch.setattr("sibyl.domains.nfl_props.store.execute_values", fake_execute_values)
    db = FakeDb()
    n = write_snapshots(db, [_snap(), _snap(ticker="KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-300", floor_strike=299.5)])
    assert n == 2
    sql, rows = calls[0]
    assert "INSERT INTO nfl_prop_ladder_snapshots" in sql and "ON CONFLICT" in sql
    assert rows[0][1] == "KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350"
    assert db.conn.committed


def test_write_snapshots_rejects_bad_source() -> None:
    import pytest

    with pytest.raises(ValueError):
        write_snapshots(FakeDb(), [_snap(source="guess")])


def test_write_results_upserts(monkeypatch) -> None:
    calls: list = []
    monkeypatch.setattr(
        "sibyl.domains.nfl_props.store.execute_values", lambda cur, sql, rows, page_size=500: calls.append((sql, list(rows)))
    )
    n = write_results(
        FakeDb(),
        [MarketResult(ticker="T", event_ticker="E", result="scalar", expiration_value="", settled_at=None, close_time=None)],
    )
    assert n == 1 and "ON CONFLICT (ticker) DO UPDATE" in calls[0][0]
```

- [ ] **Step 3: Run to verify failure** — `./.venv/bin/pytest tests/unit/domains/nfl_props/test_store.py -v` → ImportError.

- [ ] **Step 4: Implement `store.py`**

```python
"""Typed rows + idempotent PG writers for the prop observer (migration 064).

Writers take a ``db`` with ``get_connection()`` (``sibyl.db.SibylDatabase``)
so unit tests inject a fake; nothing here opens its own connection.
"""

from __future__ import annotations

from dataclasses import astuple, dataclass
from datetime import datetime

from psycopg2.extras import execute_values

_SOURCES = ("live", "candlestick")


@dataclass(frozen=True)
class LadderSnapshot:
    captured_at: datetime
    ticker: str
    event_ticker: str
    series: str
    stat: str
    player_key: str
    gsis_id: str | None
    game_key: str
    floor_strike: float
    yes_bid: int
    yes_ask: int
    yes_bid_size: int
    yes_ask_size: int
    last_price: int
    volume: int
    open_interest: int
    status: str
    source: str


@dataclass(frozen=True)
class MarketResult:
    ticker: str
    event_ticker: str
    result: str
    expiration_value: str | None
    settled_at: datetime | None
    close_time: datetime | None


_SNAP_SQL = """
INSERT INTO nfl_prop_ladder_snapshots
    (captured_at, ticker, event_ticker, series, stat, player_key, gsis_id, game_key,
     floor_strike, yes_bid, yes_ask, yes_bid_size, yes_ask_size, last_price, volume,
     open_interest, status, source)
VALUES %s
ON CONFLICT (captured_at, ticker, source) DO NOTHING
"""

_RESULT_SQL = """
INSERT INTO nfl_prop_market_results
    (ticker, event_ticker, result, expiration_value, settled_at, close_time)
VALUES %s
ON CONFLICT (ticker) DO UPDATE SET
    result = EXCLUDED.result,
    expiration_value = EXCLUDED.expiration_value,
    settled_at = EXCLUDED.settled_at,
    close_time = EXCLUDED.close_time,
    fetched_at = NOW()
"""

_UNRESOLVED_SQL = """
INSERT INTO nfl_props_unresolved_players (season, team, player_key, reason)
VALUES (%s, %s, %s, %s)
ON CONFLICT (season, team, player_key) DO UPDATE SET reason = EXCLUDED.reason, last_seen = NOW()
"""


def write_snapshots(db, rows: list[LadderSnapshot]) -> int:
    if not rows:
        return 0
    for r in rows:
        if r.source not in _SOURCES:
            raise ValueError(f"bad source {r.source!r} for {r.ticker}")
        if r.captured_at.tzinfo is None:
            raise ValueError(f"naive captured_at for {r.ticker}")
    with db.get_connection() as conn:
        with conn.cursor() as cur:
            execute_values(cur, _SNAP_SQL, [astuple(r) for r in rows], page_size=500)
        conn.commit()
    return len(rows)


def write_results(db, rows: list[MarketResult]) -> int:
    if not rows:
        return 0
    with db.get_connection() as conn:
        with conn.cursor() as cur:
            execute_values(cur, _RESULT_SQL, [astuple(r) for r in rows], page_size=500)
        conn.commit()
    return len(rows)


def write_unresolved(db, season: int, team: str, player_key: str, reason: str) -> None:
    with db.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(_UNRESOLVED_SQL, (season, team, player_key, reason))
        conn.commit()
```

- [ ] **Step 5: Run tests** — PASS. Also run `uv run alembic upgrade head` locally and `./.venv/bin/pytest tests/unit/domains/nfl_props -q`.

- [ ] **Step 6: Commit**

```bash
git -C /Users/dro/rice/sibyl-nfl-props add migrations/versions/064_nfl_prop_observer.py src/sibyl/domains/nfl_props/store.py tests/unit/domains/nfl_props/test_store.py
git -C /Users/dro/rice/sibyl-nfl-props commit -m "feat(nfl_props): migration 064 observer tables + idempotent store writers"
```

---

### Task 5: Player resolver — spec P0-5

**Files:**
- Create: `src/sibyl/domains/nfl_props/players.py`
- Test: `tests/unit/domains/nfl_props/test_players.py`

**Interfaces:**
- Consumes: `PropTicker` (Task 3); `rosters_weekly` columns `season, week, team, gsis_id, position, jersey_number, last_name, status`; `sibyl.domains.nfl.teams.team_for_db`.
- Produces: `PlayerResolver(db)` with `.resolve(t: PropTicker) -> str | None` (gsis_id) and `.last_reason: str` (`"ok"|"no_match"|"ambiguous"|"team_unresolved"`); pure helper `match_roster_rows(rows: list[dict], *, surname: str, jersey: int | None, initial: str) -> list[str]`.
- Live-verified fixtures (gmk 2026-08-29, season 2026): `SF|13|Purdy → 00-0037834`, `SF|23|McCaffrey → 00-0033280`, `SF|5|Evans → 00-0031408`.

- [ ] **Step 1: Failing tests**

```python
from __future__ import annotations

from sibyl.domains.nfl_props.parser import parse_prop_ticker
from sibyl.domains.nfl_props.players import PlayerResolver, match_roster_rows
from sibyl.domains.nfl_props.series import load_series

SERIES = load_series()
ROWS_SF = [  # verified on gmk 2026-08-29
    {"team": "SF", "jersey_number": 13, "last_name": "Purdy", "gsis_id": "00-0037834", "position": "QB", "full_name": "Brock Purdy"},
    {"team": "SF", "jersey_number": 23, "last_name": "McCaffrey", "gsis_id": "00-0033280", "position": "RB", "full_name": "Christian McCaffrey"},
    {"team": "SF", "jersey_number": 5, "last_name": "Evans", "gsis_id": "00-0031408", "position": "WR", "full_name": "Mike Evans"},
]


def test_match_by_surname_and_jersey() -> None:
    assert match_roster_rows(ROWS_SF, surname="PURDY", jersey=13, initial="B") == ["00-0037834"]


def test_match_surname_normalises_case_and_punctuation() -> None:
    rows = [{"team": "SF", "jersey_number": 19, "last_name": "Samuel Sr.", "gsis_id": "00-0036X", "position": "WR", "full_name": "Deebo Samuel Sr."}]
    assert match_roster_rows(rows, surname="SAMUEL", jersey=19, initial="D") == ["00-0036X"]


def test_no_match_on_wrong_jersey_even_if_surname_matches() -> None:
    assert match_roster_rows(ROWS_SF, surname="PURDY", jersey=12, initial="B") == []


def test_ambiguous_returns_all_candidates() -> None:
    rows = ROWS_SF + [{"team": "SF", "jersey_number": 13, "last_name": "Purdy", "gsis_id": "00-DUP", "position": "WR", "full_name": "Bob Purdy"}]
    assert sorted(match_roster_rows(rows, surname="PURDY", jersey=13, initial="B")) == ["00-0037834", "00-DUP"]


class FakeDb:
    def __init__(self, rows):
        self.rows = rows
        self.queries = []

    def fetch_all_dicts(self, query, params=None):
        self.queries.append((query, params))
        return self.rows


def test_resolver_ok_and_reasons() -> None:
    t = parse_prop_ticker("KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350", SERIES)
    r = PlayerResolver(FakeDb(ROWS_SF))
    assert r.resolve(t) == "00-0037834" and r.last_reason == "ok"
    r2 = PlayerResolver(FakeDb([]))
    assert r2.resolve(t) is None and r2.last_reason == "no_match"


def test_resolver_team_ambiguous_tries_both_teams() -> None:
    t = parse_prop_ticker("KXNFLPASSYDS-26SEP14LALAC-LACJHERBERT10-250", SERIES)
    db = FakeDb([{"team": "LAC", "jersey_number": 10, "last_name": "Herbert", "gsis_id": "00-0036971", "position": "QB", "full_name": "Justin Herbert"}])
    r = PlayerResolver(db)
    assert r.resolve(t) == "00-0036971"
    teams_queried = {p[1] for _, p in db.queries}
    assert teams_queried >= {"LAC", "LA"}
```

- [ ] **Step 2: Run** → ImportError.

- [ ] **Step 3: Implement `players.py`**

```python
"""Kalshi player token → gsis_id via rosters_weekly (spec P0-5). Fail closed."""

from __future__ import annotations

import re

from sibyl.domains.nfl.teams import team_for_db
from sibyl.domains.nfl_props.parser import PropTicker

_ROSTER_SQL = """
SELECT DISTINCT ON (gsis_id) gsis_id, team, jersey_number, last_name, position, full_name
FROM rosters_weekly
WHERE season = %s AND team = %s
ORDER BY gsis_id, week DESC
"""

_NONALPHA = re.compile(r"[^A-Z]")


def _norm(s: str | None) -> str:
    return _NONALPHA.sub("", (s or "").upper())


def match_roster_rows(rows: list[dict], *, surname: str, jersey: int | None, initial: str) -> list[str]:
    """gsis_ids whose (surname, jersey, initial) match; jersey is REQUIRED when the ticker has one."""
    want = _norm(surname)
    out: list[str] = []
    for r in rows:
        ln = _norm(r.get("last_name"))
        # 'Samuel Sr.' -> 'SAMUELSR'; accept surname-prefix match on the roster surname
        if not (ln == want or ln.startswith(want)):
            continue
        if jersey is not None and r.get("jersey_number") not in (None, jersey):
            continue
        if jersey is not None and r.get("jersey_number") is None:
            continue
        fn = _norm((r.get("full_name") or "").split(" ")[0])
        if initial and fn and not fn.startswith(initial.upper()):
            continue
        out.append(str(r["gsis_id"]))
    return out


class PlayerResolver:
    def __init__(self, db) -> None:
        self._db = db
        self.last_reason = "unset"

    def resolve(self, t: PropTicker) -> str | None:
        teams = [t.team] if not t.team_ambiguous else sorted({t.away_team, t.home_team}, key=len, reverse=True)
        hits: list[str] = []
        for team in teams:
            rows = self._db.fetch_all_dicts(_ROSTER_SQL, (t.season, team_for_db(team)))
            hits.extend(match_roster_rows(rows, surname=t.surname, jersey=t.jersey, initial=t.initial))
        hits = sorted(set(hits))
        if len(hits) == 1:
            self.last_reason = "ok"
            return hits[0]
        self.last_reason = "no_match" if not hits else "ambiguous"
        return None
```

`team_for_db` (teams.py:57-72) maps ONLY `LAR→LA` today (verified 2026-08-29). Extend `_TO_DB` to `{"LAR": "LA", "JAC": "JAX", "WSH": "WAS"}` (the same three `factory._NFL_KALSHI_TO_DB` uses at `factory.py:4980`) and add to `tests/unit/domains/nfl/test_teams.py`:

```python
@pytest.mark.parametrize("kalshi,db", [("LAR", "LA"), ("JAC", "JAX"), ("WSH", "WAS"), ("SF", "SF")])
def test_team_for_db_maps_kalshi_codes(kalshi: str, db: str) -> None:
    from sibyl.domains.nfl.teams import team_for_db

    assert team_for_db(kalshi) == db
```

(`VALID_TEAMS` verified 2026-08-29: contains `JAX`, `WAS`, `LA`, `LAR`; does NOT contain `JAC`, `WSH` — that is why Task 3's parser uses `KALSHI_TEAM_CODES` and why this `_TO_DB` extension is required, not optional. Do not widen `CANONICAL_TEAMS`.)

- [ ] **Step 4: Run tests** — PASS.

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl-nfl-props add src/sibyl/domains/nfl_props/players.py tests/unit/domains/nfl_props/test_players.py
git -C /Users/dro/rice/sibyl-nfl-props commit -m "feat(nfl_props): jersey+surname roster resolver (fail-closed)"
```

---

### Task 6: Hourly ladder capture script + systemd unit — spec P0-3

**Files:**
- Create: `scripts/capture_nfl_prop_ladders.py`, `deploy/systemd-user/sibyl-nfl-props-capture.service`, `deploy/systemd-user/sibyl-nfl-props-capture.timer`
- Test: `tests/unit/scripts/test_capture_nfl_prop_ladders.py`

**Interfaces:**
- Consumes: `KalshiClient.get_markets(series_ticker=, status=)` (parsed dicts incl. `yes_bid_size`/`yes_ask_size` from Task 2), `parse_prop_ticker`, `PlayerResolver`, `write_snapshots`, `write_unresolved`, `load_series`/`series_for_season`.
- Produces: `async capture_once(client, db, *, series: dict[str, PropSeries], season: int, now: datetime, resolver: PlayerResolver) -> CaptureStats(markets=int, written=int, unparsed=int, unresolved=int, unconfigured_series=list[str])`; CLI `--season`, `--status open`, `--dry-run`. Exit 0 on success; exit 1 if the API is unreachable; **exit 2 if `markets > 0 and written == 0`** (a detection — the dead-producer lesson).

- [ ] **Step 1: Failing test** — `tests/unit/scripts/test_capture_nfl_prop_ladders.py`:

```python
from __future__ import annotations

import asyncio
import importlib.util
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from sibyl.domains.nfl_props.series import load_series

SPEC = importlib.util.spec_from_file_location(
    "capture_nfl_prop_ladders", Path(__file__).resolve().parents[3] / "scripts" / "capture_nfl_prop_ladders.py"
)
mod = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(mod)


def _mkt(ticker, event, bid, ask, bsz=20, asz=500, status="active"):
    return {"ticker": ticker, "event_ticker": event, "status": status, "yes_bid": bid, "yes_ask": ask,
            "yes_bid_size": bsz, "yes_ask_size": asz, "last_price": bid, "volume": 10, "open_interest": 9,
            "strike_type": "greater", "floor_strike": 349.5, "market_type": "binary", "title": "", "expiry": None}


class FakeDb:
    def __init__(self):
        self.snaps, self.unresolved = [], []


def test_capture_once_writes_parsed_resolved_rungs(monkeypatch):
    series = load_series()
    client = MagicMock()

    async def _markets(*, series_ticker, status=None, **kw):
        if series_ticker == "KXNFLPASSYDS":
            return [_mkt("KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350", "KXNFLPASSYDS-26SEP10SFLAR", 8, 9),
                    _mkt("KXNFLPASSYDS-26SEP10SFLAR-SFZZUNKNOWN99-350", "KXNFLPASSYDS-26SEP10SFLAR", 8, 9)]
        return []

    client.get_markets = AsyncMock(side_effect=_markets)
    db = FakeDb()
    monkeypatch.setattr(mod, "write_snapshots", lambda d, rows: d.snaps.extend(rows) or len(rows))
    monkeypatch.setattr(mod, "write_unresolved", lambda d, *a: d.unresolved.append(a))
    resolver = MagicMock()
    resolver.resolve = lambda t: "00-0037834" if t.surname == "PURDY" else None
    resolver.last_reason = "no_match"

    stats = asyncio.run(mod.capture_once(client, db, series=series, season=2026,
                                         now=datetime(2026, 9, 8, 15, tzinfo=UTC), resolver=resolver))
    assert stats.markets == 2 and stats.written == 2 and stats.unresolved == 1
    assert {s.gsis_id for s in db.snaps} == {"00-0037834", None}  # unresolved rows are STILL recorded
    assert db.snaps[0].source == "live" and db.snaps[0].yes_ask_size == 500
    assert db.unresolved[0][:3] == (2026, "SF", "SFZZUNKNOWN99")


def test_exit_code_2_when_markets_but_nothing_written():
    assert mod.exit_code(mod.CaptureStats(markets=5, written=0, unparsed=5, unresolved=0, unconfigured_series=[])) == 2
    assert mod.exit_code(mod.CaptureStats(markets=5, written=5, unparsed=0, unresolved=0, unconfigured_series=[])) == 0
    assert mod.exit_code(mod.CaptureStats(markets=0, written=0, unparsed=0, unresolved=0, unconfigured_series=[])) == 0
```

- [ ] **Step 2: Run** → FAIL (module missing).

- [ ] **Step 3: Implement `scripts/capture_nfl_prop_ladders.py`**

```python
#!/usr/bin/env python3
"""Hourly oneshot: capture every OPEN Kalshi NFL player-prop rung with its real
two-sided quote into nfl_prop_ladder_snapshots (spec P0-3). Record-only.

Exit codes: 0 ok · 1 API/DB unreachable · 2 DETECTION — markets were listed but
nothing was written (parser/config drift; the dead-producer lesson: a healthy
timer with an empty table must not look green).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sibyl.db import SibylDatabase
from sibyl.domains.nfl_props.parser import parse_prop_ticker
from sibyl.domains.nfl_props.players import PlayerResolver
from sibyl.domains.nfl_props.series import PropSeries, load_series, series_for_season
from sibyl.domains.nfl_props.store import LadderSnapshot, write_snapshots, write_unresolved
from sibyl.exchanges.kalshi.auth import KalshiAuth
from sibyl.exchanges.kalshi.client import KalshiClient
from sibyl.log_config import configure_logging  # if absent: logging.basicConfig(level=INFO)

logger = logging.getLogger("nfl_props.capture")


@dataclass
class CaptureStats:
    markets: int = 0
    written: int = 0
    unparsed: int = 0
    unresolved: int = 0
    unconfigured_series: list[str] = field(default_factory=list)


async def capture_once(
    client, db, *, series: dict[str, PropSeries], season: int, now: datetime, resolver: PlayerResolver,
    status: str = "open",
) -> CaptureStats:
    stats = CaptureStats()
    rows: list[LadderSnapshot] = []
    cache: dict[str, str | None] = {}
    for s in series_for_season(series, season):
        markets = await client.get_markets(series_ticker=s, status=status)
        for m in markets:
            stats.markets += 1
            t = parse_prop_ticker(m["ticker"], series)
            if t is None:
                stats.unparsed += 1
                logger.warning("unparsed prop ticker %s", m["ticker"])
                continue
            key = f"{t.season}:{t.team}:{t.player_key}"
            if key not in cache:
                cache[key] = resolver.resolve(t)
                if cache[key] is None:
                    stats.unresolved += 1
                    write_unresolved(db, t.season, t.team, t.player_key, resolver.last_reason)
            fs = m.get("floor_strike")
            rows.append(
                LadderSnapshot(
                    captured_at=now, ticker=t.raw, event_ticker=t.event_ticker, series=t.series, stat=t.stat,
                    player_key=t.player_key, gsis_id=cache[key], game_key=t.game_key,
                    floor_strike=float(fs) if fs is not None else t.floor_strike,
                    yes_bid=int(m.get("yes_bid", 0)), yes_ask=int(m.get("yes_ask", 0)),
                    yes_bid_size=int(m.get("yes_bid_size", 0)), yes_ask_size=int(m.get("yes_ask_size", 0)),
                    last_price=int(m.get("last_price", 0)), volume=int(m.get("volume", 0)),
                    open_interest=int(m.get("open_interest", 0)), status=str(m.get("status", "")), source="live",
                )
            )
    stats.written = write_snapshots(db, rows)
    return stats


def exit_code(stats: CaptureStats) -> int:
    return 2 if stats.markets > 0 and stats.written == 0 else 0


async def _main(args: argparse.Namespace) -> int:
    series = load_series()
    client = KalshiClient(KalshiAuth.from_env())
    try:
        db = SibylDatabase.from_env()
        stats = await capture_once(
            client, db, series=series, season=args.season, now=datetime.now(UTC),
            resolver=PlayerResolver(db), status=args.status,
        )
    except Exception:  # noqa: BLE001 — a oneshot must report, not raise into systemd silently
        logger.exception("capture failed")
        return 1
    finally:
        await client.close()
    logger.info("capture: %s", stats)
    return exit_code(stats)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--season", type=int, required=True)
    ap.add_argument("--status", default="open")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    sys.exit(asyncio.run(_main(args)))


if __name__ == "__main__":
    main()
```

(Drop the `configure_logging` import if `sibyl.log_config` exposes a different name — check `rg -n "^def " src/sibyl/log_config.py`.)

Units — `deploy/systemd-user/sibyl-nfl-props-capture.service`:

```ini
[Unit]
# NFL player-prop OBSERVER (spec docs/superpowers/specs/2026-08-29-nfl-player-props-design.md, P0-3).
# Record-only: captures every open Kalshi prop rung with its real bid/ask into
# nfl_prop_ladder_snapshots. Places NO orders. Exit 2 = markets listed but
# nothing written (parser/config drift) — page on it.
# Deploy (gmk): scripts/sync_user_units.sh; systemctl --user daemon-reload;
#               systemctl --user enable --now sibyl-nfl-props-capture.timer
Description=Sibyl NFL prop ladder capture (hourly, record-only)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
EnvironmentFile=/etc/sibyl/env
WorkingDirectory=/home/sibyl/sibyl
ExecStart=/home/sibyl/sibyl/.venv/bin/python /home/sibyl/sibyl/scripts/capture_nfl_prop_ladders.py --season 2026
SuccessExitStatus=0
TimeoutStartSec=900
MemoryMax=512M
NoNewPrivileges=yes
StandardOutput=journal
StandardError=journal
SyslogIdentifier=sibyl-nfl-props-capture

[Install]
WantedBy=default.target
```

(`SuccessExitStatus=0` deliberately — exit 2 must show as FAILED; the A7 lesson was `SuccessExitStatus=2` hiding a verdict.)

`deploy/systemd-user/sibyl-nfl-props-capture.timer`:

```ini
[Unit]
Description=Hourly NFL prop ladder capture (record-only observer)

[Timer]
OnCalendar=*-*-* *:07:00 UTC
Persistent=true
RandomizedDelaySec=60

[Install]
WantedBy=timers.target
```

- [ ] **Step 4: Run tests** — PASS; then a **live dry run** from the worktree with the operator's Kalshi env: `./.venv/bin/python scripts/capture_nfl_prop_ladders.py --season 2026` against the local docker DB (after `uv run alembic upgrade head`) and `SELECT series, count(*) FROM nfl_prop_ladder_snapshots GROUP BY 1` must show PASSYDS/RECYDS/RSHYDS/REC/TD/PASSTDS rows for the two kickoff games. Record the counts in the PR body.

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl-nfl-props add scripts/capture_nfl_prop_ladders.py deploy/systemd-user/sibyl-nfl-props-capture.service deploy/systemd-user/sibyl-nfl-props-capture.timer tests/unit/scripts/test_capture_nfl_prop_ladders.py
git -C /Users/dro/rice/sibyl-nfl-props commit -m "feat(nfl_props): hourly ladder capture oneshot + user-scope timer (exit 2 on empty write)"
```

---

### Task 7: 2025 backfill (events → markets → candlesticks → results) — spec P0-4

**Files:**
- Create: `scripts/backfill_nfl_prop_history.py`
- Test: `tests/unit/scripts/test_backfill_nfl_prop_history.py`

**Interfaces:**
- Consumes: `KalshiClient.get_events(series_ticker=, status="settled")`, `get_markets(event_ticker=)`, `get_candlesticks(...)` (Task 2), `parse_prop_ticker`, `PlayerResolver`, `write_snapshots`, `write_results`.
- Produces: pure `candles_to_snapshots(candles: list[dict], *, ticker: PropTicker, gsis_id: str | None, status: str) -> list[LadderSnapshot]` (one row per candle at `end_period_ts`, `source="candlestick"`, prices from `yes_bid.close_dollars`/`yes_ask.close_dollars`/`price.close_dollars`, sizes 0); `market_to_result(m: dict) -> MarketResult`; `async backfill_series(client, db, *, series_ticker, season, series, resolver, done: set[str]) -> BackfillStats`. CLI `--season 2025 --series KXNFLPASSYDS,KXNFLRECYDS,... [--resume]`; resumability = skip tickers already in `nfl_prop_market_results` (`done`).

- [ ] **Step 1: Failing test**

```python
from __future__ import annotations

import importlib.util
from datetime import UTC, datetime
from pathlib import Path

from sibyl.domains.nfl_props.parser import parse_prop_ticker
from sibyl.domains.nfl_props.series import load_series

SPEC = importlib.util.spec_from_file_location(
    "backfill_nfl_prop_history", Path(__file__).resolve().parents[3] / "scripts" / "backfill_nfl_prop_history.py"
)
mod = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(mod)
SERIES = load_series()


def test_candles_to_snapshots_maps_close_prices_and_ts():
    t = parse_prop_ticker("KXNFLPASSYDS-25DEC07CHIGB-GBJLOVE10-250", SERIES)
    candles = [{"end_period_ts": 1765119600, "price": {"close_dollars": "0.3500"},
                "yes_bid": {"close_dollars": "0.3300"}, "yes_ask": {"close_dollars": "0.3700"},
                "volume_fp": "12.5", "open_interest_fp": "40.0"}]
    rows = mod.candles_to_snapshots(candles, ticker=t, gsis_id="00-0036264", status="finalized")
    assert len(rows) == 1
    r = rows[0]
    assert r.captured_at == datetime.fromtimestamp(1765119600, tz=UTC)
    assert (r.yes_bid, r.yes_ask, r.last_price) == (33, 37, 35)
    assert r.volume == 12 and r.open_interest == 40 and r.source == "candlestick"
    assert r.gsis_id == "00-0036264" and r.floor_strike == 249.5


def test_candles_with_missing_side_are_kept_as_zero_not_dropped():
    t = parse_prop_ticker("KXNFLPASSYDS-25DEC07CHIGB-GBJLOVE10-250", SERIES)
    rows = mod.candles_to_snapshots([{"end_period_ts": 1, "price": {}, "yes_bid": {}, "yes_ask": {"close_dollars": "0.9"}}],
                                    ticker=t, gsis_id=None, status="finalized")
    assert (rows[0].yes_bid, rows[0].yes_ask) == (0, 90)  # one-sided quote is recorded; eligibility decides later


def test_market_to_result_scalar():
    m = {"ticker": "T", "event_ticker": "E", "result": "scalar", "expiration_value": "", "close_time": "2026-08-27T23:00:00Z", "settled_time": None}
    r = mod.market_to_result(m)
    assert r.result == "scalar" and r.close_time == datetime(2026, 8, 27, 23, tzinfo=UTC)
```

- [ ] **Step 2: Run** → FAIL.

- [ ] **Step 3: Implement** `scripts/backfill_nfl_prop_history.py`:

```python
#!/usr/bin/env python3
"""One-off, resumable: backfill the 2025 Kalshi NFL prop season (spec P0-4).

/events?series_ticker&status=settled  →  /markets?event_ticker  →  hourly
candlesticks per market (source='candlestick', one row per candle close)  →
nfl_prop_market_results (result yes|no|scalar, expiration_value). Note the
settled markets are status 'finalized' and do NOT appear in
/markets?status=settled — go through /events (verified 2026-08-29).
Rate: authenticated client (20 r/s). ~230 PASSYDS events × ~17 markets ×
1 candle call ≈ 4k requests ≈ 5 min at the bucket rate.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from dataclasses import dataclass
from datetime import UTC, datetime

from sibyl.db import SibylDatabase
from sibyl.domains.nfl_props.parser import PropTicker, parse_prop_ticker
from sibyl.domains.nfl_props.players import PlayerResolver
from sibyl.domains.nfl_props.series import PropSeries, load_series, series_for_season
from sibyl.domains.nfl_props.store import LadderSnapshot, MarketResult, write_results, write_snapshots
from sibyl.exchanges.kalshi.auth import KalshiAuth
from sibyl.exchanges.kalshi.client import KalshiClient

logger = logging.getLogger("nfl_props.backfill")


@dataclass
class BackfillStats:
    events: int = 0
    markets: int = 0
    candles: int = 0
    skipped: int = 0
    unparsed: int = 0


def _cents(sub: dict | None, key: str = "close_dollars") -> int:
    try:
        return int(round(float((sub or {}).get(key, 0) or 0) * 100))
    except (TypeError, ValueError):
        return 0


def _int_fp(v) -> int:
    try:
        return int(float(v or 0))
    except (TypeError, ValueError):
        return 0


def _ts(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(UTC)


def candles_to_snapshots(candles: list[dict], *, ticker: PropTicker, gsis_id: str | None, status: str) -> list[LadderSnapshot]:
    out: list[LadderSnapshot] = []
    for c in candles:
        ts = c.get("end_period_ts")
        if ts is None:
            continue
        out.append(
            LadderSnapshot(
                captured_at=datetime.fromtimestamp(int(ts), tz=UTC), ticker=ticker.raw, event_ticker=ticker.event_ticker,
                series=ticker.series, stat=ticker.stat, player_key=ticker.player_key, gsis_id=gsis_id,
                game_key=ticker.game_key, floor_strike=ticker.floor_strike,
                yes_bid=_cents(c.get("yes_bid")), yes_ask=_cents(c.get("yes_ask")), yes_bid_size=0, yes_ask_size=0,
                last_price=_cents(c.get("price")), volume=_int_fp(c.get("volume_fp")),
                open_interest=_int_fp(c.get("open_interest_fp")), status=status, source="candlestick",
            )
        )
    return out


def market_to_result(m: dict) -> MarketResult:
    return MarketResult(
        ticker=m["ticker"], event_ticker=m.get("event_ticker", ""), result=str(m.get("result") or ""),
        expiration_value=m.get("expiration_value"), settled_at=_ts(m.get("settled_time")), close_time=_ts(m.get("close_time")),
    )


async def backfill_series(client, db, *, series_ticker: str, season: int, series: dict[str, PropSeries],
                          resolver: PlayerResolver, done: set[str]) -> BackfillStats:
    st = BackfillStats()
    events = await client.get_events(series_ticker=series_ticker, status="settled")
    for ev in events:
        st.events += 1
        markets = await client.get_markets(event_ticker=ev["event_ticker"])
        for m in markets:
            st.markets += 1
            if m["ticker"] in done:
                st.skipped += 1
                continue
            t = parse_prop_ticker(m["ticker"], series)
            if t is None or t.season != season:
                st.unparsed += 1
                continue
            gsis = resolver.resolve(t)
            open_ts = _ts(m.get("open_time")) or (_ts(m.get("close_time")) or datetime.now(UTC))
            close_ts = _ts(m.get("close_time")) or datetime.now(UTC)
            candles = await client.get_candlesticks(
                series_ticker, m["ticker"], start_ts=int(open_ts.timestamp()), end_ts=int(close_ts.timestamp()), period_interval=60,
            )
            rows = candles_to_snapshots(candles, ticker=t, gsis_id=gsis, status=str(m.get("status", "")))
            st.candles += write_snapshots(db, rows)
            write_results(db, [market_to_result(m)])
            done.add(m["ticker"])
    return st


async def _main(args: argparse.Namespace) -> int:
    series = load_series()
    wanted = args.series.split(",") if args.series else series_for_season(series, args.season)
    client = KalshiClient(KalshiAuth.from_env())
    db = SibylDatabase.from_env()
    done = {r[0] for r in db.fetch_all("SELECT ticker FROM nfl_prop_market_results")} if args.resume else set()
    try:
        for s in wanted:
            st = await backfill_series(client, db, series_ticker=s, season=args.season, series=series,
                                       resolver=PlayerResolver(db), done=done)
            logger.info("%s: %s", s, st)
    finally:
        await client.close()
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--season", type=int, default=2025)
    ap.add_argument("--series", default="", help="comma list; default = all series configured for --season")
    ap.add_argument("--resume", action="store_true")
    logging.basicConfig(level=logging.INFO)
    sys.exit(asyncio.run(_main(ap.parse_args())))


if __name__ == "__main__":
    main()
```

`get_markets` returns `parse_market_listing` dicts — those lack `open_time`/`close_time`/`expiration_value`/`settled_time`. Add those four passthroughs to `parse_market_listing` in Task 2's file (`"open_time": data.get("open_time"), "close_time": data.get("close_time"), "expiration_value": data.get("expiration_value"), "settled_time": data.get("settled_time")`) with a one-line test, and note that the `status` of these markets is `finalized`.

- [ ] **Step 4: Run tests** — PASS. Then run the real backfill for PASSYDS on the local docker DB (`--season 2025 --series KXNFLPASSYDS`); expect ~229 events and ≥3,000 candle rows; spot-check `SELECT result, count(*) FROM nfl_prop_market_results GROUP BY 1`.

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl-nfl-props add scripts/backfill_nfl_prop_history.py tests/unit/scripts/test_backfill_nfl_prop_history.py src/sibyl/exchanges/kalshi/schemas.py tests/unit/exchanges/kalshi/test_schemas.py
git -C /Users/dro/rice/sibyl-nfl-props commit -m "feat(nfl_props): resumable 2025 backfill via settled events + hourly candlesticks"
```

---

### Task 8: `player_game_stats` view + materialized refresh — spec P0-6

**Files:**
- Create: `migrations/versions/065_player_game_stats.py`
- Modify: `src/sibyl/cli/ingest_cli.py:322-350` (`NFL_ALL_INGEST_SCRIPTS` / `_ingest_all`)
- Test: `tests/unit/cli/test_ingest_all_ordering.py`, `tests/integration/domains/nfl_props/test_player_game_stats.py`

**Interfaces:**
- Produces: VIEW `player_game_stats_v` and MATERIALIZED VIEW `player_game_stats` with columns `gsis_id, game_id, season, week, team, opponent, passing_yards, pass_attempts, completions, passing_tds, rushing_yards, rush_attempts, rushing_tds, receiving_yards, targets, receptions, receiving_tds, touchdowns (= rushing_tds + receiving_tds; return/fumble TDs unattributable — documented), dropbacks`. Unique index `(gsis_id, game_id)` so `REFRESH MATERIALIZED VIEW CONCURRENTLY` works.
- Produces: `REFRESH_PLAYER_GAME_STATS_SQL` constant + a post-pbp step `refresh_player_game_stats(db)` in `ingest_cli._ingest_all`.

- [ ] **Step 1: Failing ordering test** — extend `tests/unit/cli/test_ingest_all_ordering.py` (see its existing style at `:44-52`):

```python
def test_player_game_stats_refresh_runs_after_pbp_and_before_bulk(monkeypatch, tmp_path):
    """plays is delete-then-insert every Tuesday; the matview must be rebuilt AFTER
    ingest_pbp.R and before bulk (participation cascades off plays)."""
    from sibyl.cli import ingest_cli

    order: list[str] = []

    class _R:  # subprocess.run stand-in
        returncode = 0

    monkeypatch.setattr(ingest_cli.subprocess, "run", lambda cmd, **kw: order.append(Path(cmd[1]).name) or _R())
    monkeypatch.setattr(ingest_cli, "refresh_player_game_stats", lambda db=None: order.append("REFRESH player_game_stats"))
    for s in ingest_cli.NFL_ALL_INGEST_SCRIPTS:
        (tmp_path / s).write_text("")
    ingest_cli._ingest_all(tmp_path, None, Console())
    assert order.index("ingest_pbp.R") < order.index("REFRESH player_game_stats") < order.index("ingest_bulk.R")
```

(Adapt the monkeypatch target if `_ingest_all` imports `subprocess` locally — the current code does `import subprocess` inside the function, so patch `subprocess.run` globally: `monkeypatch.setattr("subprocess.run", ...)`.)

- [ ] **Step 2: Run** → FAIL (`refresh_player_game_stats` missing).

- [ ] **Step 3: Implement**

`migrations/versions/065_player_game_stats.py`:

```python
"""player_game_stats — per-player per-game box score derived from plays (spec P0-6).

Revision ID: 065
Revises: 064
Create Date: 2026-08-30

A VIEW (always current) plus a MATERIALIZED VIEW (fast, refreshed by
`sibyl ingest nfl all` right after ingest_pbp.R). Deliberately NOT a table
with REFERENCES games ON DELETE CASCADE — plays is delete-season-then-insert
every Tuesday (the 2026-08-01 postmortem lost two seasons of plays to cascade
ordering). No new R ingest: nflreadr::load_player_stats is a later
reconciliation source, not the authority.

Known gap: `touchdowns` = rushing_tds + receiving_tds. plays has no
td_player_id, so return / fumble-recovery TDs are unattributable here.
"""

from __future__ import annotations

from alembic import op

revision: str = "065"
down_revision: str | None = "064"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_VIEW = """
CREATE OR REPLACE VIEW player_game_stats_v AS
WITH base AS (
    SELECT p.game_id, g.season, g.week, p.posteam AS team, p.defteam AS opponent,
           p.passer_player_id, p.rusher_player_id, p.receiver_player_id,
           COALESCE(p.passing_yards, 0)::int AS passing_yards,
           COALESCE(p.rushing_yards, 0)::int AS rushing_yards,
           COALESCE(p.receiving_yards, 0)::int AS receiving_yards,
           COALESCE(p.pass_attempt, FALSE) AS pass_attempt,
           COALESCE(p.rush_attempt, FALSE) AS rush_attempt,
           COALESCE(p.complete_pass, FALSE) AS complete_pass,
           COALESCE(p.pass_touchdown, FALSE) AS pass_touchdown,
           COALESCE(p.rush_touchdown, FALSE) AS rush_touchdown,
           COALESCE(p.qb_dropback, FALSE) AS qb_dropback,
           COALESCE(p.sack, FALSE) AS sack
    FROM plays p JOIN games g USING (game_id)
    WHERE (p.play_type IN ('pass', 'run') OR p.qb_dropback)
      AND NOT COALESCE(p.qb_spike, FALSE)
      AND NOT COALESCE(p.qb_kneel, FALSE)
),
passing AS (
    SELECT passer_player_id AS gsis_id, game_id, season, week, team, opponent,
           SUM(passing_yards) AS passing_yards,
           COUNT(*) FILTER (WHERE pass_attempt AND NOT sack) AS pass_attempts,
           COUNT(*) FILTER (WHERE complete_pass) AS completions,
           COUNT(*) FILTER (WHERE pass_touchdown) AS passing_tds,
           COUNT(*) FILTER (WHERE qb_dropback) AS dropbacks
    FROM base WHERE passer_player_id IS NOT NULL GROUP BY 1,2,3,4,5,6
),
rushing AS (
    SELECT rusher_player_id AS gsis_id, game_id, season, week, team, opponent,
           SUM(rushing_yards) AS rushing_yards,
           COUNT(*) FILTER (WHERE rush_attempt) AS rush_attempts,
           COUNT(*) FILTER (WHERE rush_touchdown) AS rushing_tds
    FROM base WHERE rusher_player_id IS NOT NULL GROUP BY 1,2,3,4,5,6
),
receiving AS (
    SELECT receiver_player_id AS gsis_id, game_id, season, week, team, opponent,
           SUM(receiving_yards) AS receiving_yards,
           COUNT(*) FILTER (WHERE pass_attempt AND NOT sack) AS targets,
           COUNT(*) FILTER (WHERE complete_pass) AS receptions,
           COUNT(*) FILTER (WHERE pass_touchdown) AS receiving_tds
    FROM base WHERE receiver_player_id IS NOT NULL GROUP BY 1,2,3,4,5,6
),
keys AS (
    SELECT gsis_id, game_id, season, week, team, opponent FROM passing
    UNION SELECT gsis_id, game_id, season, week, team, opponent FROM rushing
    UNION SELECT gsis_id, game_id, season, week, team, opponent FROM receiving
)
SELECT k.gsis_id, k.game_id, k.season, k.week, k.team, k.opponent,
       COALESCE(pa.passing_yards, 0)  AS passing_yards,
       COALESCE(pa.pass_attempts, 0)  AS pass_attempts,
       COALESCE(pa.completions, 0)    AS completions,
       COALESCE(pa.passing_tds, 0)    AS passing_tds,
       COALESCE(ru.rushing_yards, 0)  AS rushing_yards,
       COALESCE(ru.rush_attempts, 0)  AS rush_attempts,
       COALESCE(ru.rushing_tds, 0)    AS rushing_tds,
       COALESCE(re.receiving_yards, 0) AS receiving_yards,
       COALESCE(re.targets, 0)        AS targets,
       COALESCE(re.receptions, 0)     AS receptions,
       COALESCE(re.receiving_tds, 0)  AS receiving_tds,
       COALESCE(ru.rushing_tds, 0) + COALESCE(re.receiving_tds, 0) AS touchdowns,
       COALESCE(pa.dropbacks, 0)      AS dropbacks
FROM keys k
LEFT JOIN passing   pa USING (gsis_id, game_id, season, week, team, opponent)
LEFT JOIN rushing   ru USING (gsis_id, game_id, season, week, team, opponent)
LEFT JOIN receiving re USING (gsis_id, game_id, season, week, team, opponent);
"""

_MATVIEW = """
CREATE MATERIALIZED VIEW IF NOT EXISTS player_game_stats AS SELECT * FROM player_game_stats_v;
CREATE UNIQUE INDEX IF NOT EXISTS player_game_stats_pk ON player_game_stats (gsis_id, game_id);
CREATE INDEX IF NOT EXISTS player_game_stats_season_idx ON player_game_stats (season, week);
"""


def upgrade() -> None:
    op.execute(_VIEW)
    op.execute(_MATVIEW)


def downgrade() -> None:
    op.execute("DROP MATERIALIZED VIEW IF EXISTS player_game_stats; DROP VIEW IF EXISTS player_game_stats_v;")
```

Before committing, run the view against the local DB on ONE 2024 game and hand-check against a box score (e.g., `SELECT * FROM player_game_stats_v WHERE game_id='2024_01_BAL_KC' ORDER BY passing_yards DESC LIMIT 5`) — the targets/receptions definitions (a target = a pass attempt with a receiver id; a reception = complete_pass) must match nflfastR's convention; spikes and kneels are already excluded in the base CTE (`qb_spike`/`qb_kneel` are BOOLEAN at `schema.sql:134-135`); if two-point conversion attempts inflate `pass_attempts`, add `AND NOT COALESCE(p.two_point_attempt, FALSE)`.

`src/sibyl/cli/ingest_cli.py` — add near the constant:

```python
REFRESH_PLAYER_GAME_STATS_SQL = "REFRESH MATERIALIZED VIEW CONCURRENTLY player_game_stats"


def refresh_player_game_stats(db=None) -> None:
    """Rebuild the per-player box score AFTER ingest_pbp.R (plays is delete-then-insert)."""
    from sibyl.db import SibylDatabase

    (db or SibylDatabase.from_env()).execute(REFRESH_PLAYER_GAME_STATS_SQL)
```

and in `_ingest_all`, after the `subprocess.run` for a script, insert:

```python
        if script_name == "ingest_pbp.R" and result.returncode == 0:
            console.print("[bold green]Refreshing[/] player_game_stats (matview)")
            try:
                refresh_player_game_stats()
            except Exception as exc:  # noqa: BLE001
                console.print(f"[red]player_game_stats refresh failed: {exc}[/]")
                failed.append("player_game_stats (refresh)")
```

- [ ] **Step 4: Run tests** — `./.venv/bin/pytest tests/unit/cli/test_ingest_all_ordering.py -q` PASS; `uv run alembic upgrade head` locally; integration test (`@pytest.mark.integration`) asserting `SELECT passing_yards FROM player_game_stats WHERE gsis_id='00-0037834' AND game_id LIKE '2025_%'` returns rows.

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl-nfl-props add migrations/versions/065_player_game_stats.py src/sibyl/cli/ingest_cli.py tests/unit/cli/test_ingest_all_ordering.py tests/integration/domains/nfl_props/
git -C /Users/dro/rice/sibyl-nfl-props commit -m "feat(nfl): player_game_stats view + matview refreshed after pbp ingest"
```

---

### Task 9: Ladder math + baselines — spec P0-7, §6

**Files:**
- Create: `src/sibyl/domains/nfl_props/ladder.py`, `src/sibyl/domains/nfl_props/baselines.py`
- Test: `tests/unit/domains/nfl_props/test_ladder.py`, `tests/unit/domains/nfl_props/test_baselines.py`

**Interfaces (all pure; numpy only):**
- `Ladder(thresholds: np.ndarray (floor_strikes ascending), exceedance: np.ndarray)` frozen dataclass.
- `market_ladder_from_quotes(rungs: list[tuple[float, int, int]]) -> Ladder | None` — `(floor_strike, yes_bid, yes_ask)` cents; mid = (bid+ask)/200; PAVA via `pav_non_increasing`; returns None if <2 rungs.
- `eligible(rungs, *, max_spread_cents: int = 20, min_rungs: int = 4) -> bool` — ≥`min_rungs` two-sided (bid>0 and ask<100) rungs with `ask-bid <= max_spread`.
- `to_masses(l: Ladder) -> np.ndarray` — `[1-S1, S1-S2, ..., Sm]`, length M+1, sums to 1.
- `mean_threshold_brier(l: Ladder, realized: float) -> float` — mean over rungs of `(S_i − 1[realized > t_i])²`.
- `ladder_crps(l: Ladder, realized: float) -> float` — `weather_crps(l.thresholds, l.exceedance, realized, floor=0.0)`.
- `ExceedanceModel` protocol: `.exceedance(thresholds) -> np.ndarray`.
- `empirical_player(history: np.ndarray, *, prior_mean: float, prior_sd: float, n_prior: float = 4.0) -> ExceedanceModel` — shrunk lognormal (yards) fit; `empirical_count(history, prior_mean, n_prior)` — Poisson/NB for counts.
- `sportsbook_anchor(line: float, over_prob: float, *, scale: float) -> ExceedanceModel` — lognormal with median at `line` adjusted so P(>line)=over_prob.

- [ ] **Step 1: Failing tests** — `test_ladder.py`:

```python
import numpy as np
import pytest

from sibyl.domains.nfl_props.ladder import (
    Ladder, eligible, ladder_crps, market_ladder_from_quotes, mean_threshold_brier, to_masses,
)

RUNGS = [(199.5, 70, 76), (224.5, 55, 60), (249.5, 40, 44), (274.5, 26, 30), (299.5, 15, 19), (349.5, 6, 9)]


def test_market_ladder_is_monotone_and_ascending():
    l = market_ladder_from_quotes(RUNGS)
    assert l is not None
    assert list(l.thresholds) == sorted(l.thresholds)
    assert all(np.diff(l.exceedance) <= 1e-12)
    assert abs(l.exceedance[0] - 0.73) < 1e-9


def test_pava_fixes_a_violating_rung():
    l = market_ladder_from_quotes([(199.5, 60, 64), (224.5, 70, 74), (249.5, 40, 44)])
    assert l.exceedance[0] >= l.exceedance[1] >= l.exceedance[2]
    assert abs(l.exceedance[0] - l.exceedance[1]) < 1e-9  # pooled


def test_masses_sum_to_one():
    l = market_ladder_from_quotes(RUNGS)
    m = to_masses(l)
    assert m.shape == (len(RUNGS) + 1,) and abs(m.sum() - 1) < 1e-12 and (m >= -1e-12).all()


def test_mean_threshold_brier_perfect_and_worst():
    l = Ladder(np.array([199.5, 249.5]), np.array([1.0, 0.0]))
    assert mean_threshold_brier(l, 230.0) == 0.0
    assert mean_threshold_brier(l, 300.0) == pytest.approx(0.5)  # second rung wrong


def test_eligibility_rules():
    assert eligible(RUNGS)
    assert not eligible(RUNGS[:3])  # <4 rungs
    wide = [(t, b, b + 30) for t, b, _ in RUNGS]
    assert not eligible(wide)
    one_sided = [(t, 0, a) for t, _, a in RUNGS]
    assert not eligible(one_sided)


def test_crps_lower_when_mass_near_realized():
    near = Ladder(np.array([199.5, 249.5, 299.5]), np.array([0.9, 0.5, 0.1]))
    far = Ladder(np.array([199.5, 249.5, 299.5]), np.array([0.99, 0.95, 0.9]))
    assert ladder_crps(near, 250.0) < ladder_crps(far, 250.0)
```

`test_baselines.py`:

```python
import numpy as np

from sibyl.domains.nfl_props.baselines import empirical_count, empirical_player, sportsbook_anchor

T = np.array([199.5, 224.5, 249.5, 274.5, 299.5])


def test_empirical_player_monotone_and_shrinks_to_prior():
    hist = np.array([250, 260, 240, 255, 270, 245, 265, 250], dtype=float)
    m = empirical_player(hist, prior_mean=230.0, prior_sd=60.0)
    p = m.exceedance(T)
    assert (np.diff(p) <= 0).all() and 0.4 < p[2] < 0.75
    m0 = empirical_player(np.array([]), prior_mean=230.0, prior_sd=60.0)
    assert 0.3 < m0.exceedance(np.array([229.5]))[0] < 0.7


def test_sportsbook_anchor_hits_the_line():
    m = sportsbook_anchor(249.5, 0.5, scale=0.28)
    assert abs(m.exceedance(np.array([249.5]))[0] - 0.5) < 1e-6
    m2 = sportsbook_anchor(249.5, 0.55, scale=0.28)
    assert m2.exceedance(np.array([249.5]))[0] > 0.54


def test_empirical_count_poisson_like():
    m = empirical_count(np.array([5, 7, 6, 8, 4, 6]), prior_mean=5.0)
    p = m.exceedance(np.array([3.5, 5.5, 7.5, 9.5]))
    assert (np.diff(p) <= 0).all() and p[0] > 0.8 and p[3] < 0.3
```

- [ ] **Step 2: Run** → ImportError.

- [ ] **Step 3: Implement**

`ladder.py`:

```python
"""Exceedance-ladder math for prop markets (spec §6).

A prop ladder is P(Y > t_i) at ascending floor strikes t_i. Both the market
(from quotes) and any model are reduced to this shape, PAVA-monotone, and
scored the same way: mean-threshold Brier (gate, ≡ normalised RPS on the bin
partition) and CRPS (diagnostic, width-correct, via the weather prototype).
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from sibyl.domains.crypto.event_ladder import pav_non_increasing
from sibyl.monitoring.weather_crps import weather_crps


@dataclass(frozen=True)
class Ladder:
    thresholds: np.ndarray
    exceedance: np.ndarray

    def __post_init__(self) -> None:
        if self.thresholds.shape != self.exceedance.shape or self.thresholds.size < 2:
            raise ValueError("ladder needs ≥2 rungs with matching shapes")
        if not np.all(np.diff(self.thresholds) > 0):
            raise ValueError("thresholds must be strictly ascending")


def _two_sided(bid: int, ask: int) -> bool:
    return 0 < bid < 100 and 0 < ask < 100 and ask >= bid


def eligible(rungs: list[tuple[float, int, int]], *, max_spread_cents: int = 20, min_rungs: int = 4) -> bool:
    ok = [r for r in rungs if _two_sided(r[1], r[2]) and (r[2] - r[1]) <= max_spread_cents]
    return len(ok) >= min_rungs


def market_ladder_from_quotes(rungs: list[tuple[float, int, int]]) -> Ladder | None:
    pts = sorted((t, (b + a) / 200.0) for t, b, a in rungs if _two_sided(b, a))
    if len(pts) < 2:
        return None
    t = np.array([p[0] for p in pts], dtype=float)
    p = np.array(pav_non_increasing([p[1] for p in pts]), dtype=float)
    return Ladder(t, np.clip(p, 0.0, 1.0))


def to_masses(l: Ladder) -> np.ndarray:
    s = np.concatenate([[1.0], l.exceedance, [0.0]])
    return s[:-1] - s[1:]


def mean_threshold_brier(l: Ladder, realized: float) -> float:
    obs = (realized > l.thresholds).astype(float)
    return float(np.mean((l.exceedance - obs) ** 2))


def ladder_crps(l: Ladder, realized: float) -> float:
    return weather_crps(l.thresholds, l.exceedance, float(realized), floor=0.0)
```

`baselines.py`:

```python
"""Cheap, parameter-free baselines scored against the market ladder (spec P0-7)."""

from __future__ import annotations

from dataclasses import dataclass
from math import erf, exp, log, sqrt
from typing import Protocol

import numpy as np


class ExceedanceModel(Protocol):
    def exceedance(self, thresholds: np.ndarray) -> np.ndarray: ...


def _norm_sf(z: np.ndarray) -> np.ndarray:
    return 0.5 * (1.0 - np.vectorize(erf)(z / sqrt(2.0)))


@dataclass(frozen=True)
class LogNormalModel:
    mu: float  # log-scale location
    sigma: float

    def exceedance(self, thresholds: np.ndarray) -> np.ndarray:
        t = np.maximum(np.asarray(thresholds, dtype=float), 1e-6)
        return _norm_sf((np.log(t) - self.mu) / self.sigma)


@dataclass(frozen=True)
class PoissonModel:
    lam: float

    def exceedance(self, thresholds: np.ndarray) -> np.ndarray:
        out = []
        for t in np.asarray(thresholds, dtype=float):
            k = int(np.floor(t))  # P(Y > t) = P(Y >= k+1)
            cdf = sum(exp(-self.lam) * self.lam**i / float(np.math.factorial(i)) for i in range(k + 1))
            out.append(max(0.0, 1.0 - cdf))
        return np.array(out)


def empirical_player(history: np.ndarray, *, prior_mean: float, prior_sd: float, n_prior: float = 4.0) -> ExceedanceModel:
    """Shrunk lognormal on the player's trailing same-stat games; prior = position/season mean."""
    h = np.asarray(history, dtype=float)
    h = h[h > 0]
    pm = log(max(prior_mean, 1.0)) - 0.5 * log(1 + (prior_sd / max(prior_mean, 1.0)) ** 2)
    ps = sqrt(log(1 + (prior_sd / max(prior_mean, 1.0)) ** 2))
    if h.size == 0:
        return LogNormalModel(pm, ps)
    lh = np.log(h)
    n = h.size
    mu = (n * lh.mean() + n_prior * pm) / (n + n_prior)
    sd = sqrt((n * lh.var(ddof=0) + n_prior * ps**2) / (n + n_prior)) if n > 1 else ps
    return LogNormalModel(mu, max(sd, 0.05))


def empirical_count(history: np.ndarray, *, prior_mean: float, n_prior: float = 4.0) -> ExceedanceModel:
    h = np.asarray(history, dtype=float)
    lam = (h.sum() + n_prior * prior_mean) / (h.size + n_prior)
    return PoissonModel(max(lam, 1e-3))


def sportsbook_anchor(line: float, over_prob: float, *, scale: float) -> ExceedanceModel:
    """Lognormal with P(Y > line) = over_prob and log-sd = scale (from player_game_stats residuals)."""
    from statistics import NormalDist

    z = NormalDist().inv_cdf(1.0 - over_prob)  # P(Z > z) = over_prob
    mu = log(max(line, 1e-6)) - z * scale
    return LogNormalModel(mu, scale)
```

(Replace `np.math.factorial` with `math.factorial` — `np.math` is removed in NumPy 2; import `math`.)

- [ ] **Step 4: Run tests** — PASS.

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl-nfl-props add src/sibyl/domains/nfl_props/ladder.py src/sibyl/domains/nfl_props/baselines.py tests/unit/domains/nfl_props/test_ladder.py tests/unit/domains/nfl_props/test_baselines.py
git -C /Users/dro/rice/sibyl-nfl-props commit -m "feat(nfl_props): ladder math (PAVA, masses, mean-threshold Brier, CRPS) + three baselines"
```

---

### Task 10: The Odds API player-prop lines (historical + live, credit-capped) — spec P0-7b

**Files:**
- Create: `src/sibyl/domains/nfl/ingestion/odds_props.py`
- Test: `tests/unit/domains/nfl/ingestion/test_odds_props.py`

**Interfaces:**
- Consumes: `OddsConfig.from_env()` (odds_ingest.py:100-113: `api_key`, `base_url`, `sport`), `nfl_prop_odds_lines` (Task 4).
- Produces: `parse_prop_lines(event: dict, *, captured_at: datetime, source: str, stat: str) -> list[OddsLine]` (one row per bookmaker × line: `OddsLine(captured_at, event_id, player_name, stat, bookmaker, line, over_price, under_price, source)`), `write_odds_lines(db, rows) -> int`, `class CreditBudget(hard_cap: int)` with `.charge(n)` raising `BudgetExhausted`, `async fetch_event_props(client, cfg, event_id, *, markets=("player_pass_yds",), regions="us", budget, date: str | None = None) -> dict` (historical when `date` is given: `/historical/sports/{sport}/events/{id}/odds?date=...`), and `async fetch_event_ids_for_date(client, cfg, date) -> list[dict]` (historical `/historical/sports/{sport}/events?date=`).
- Market key ↔ stat map: `{"player_pass_yds": "passing_yards", "player_reception_yds": "receiving_yards", "player_rush_yds": "rushing_yards", "player_receptions": "receptions", "player_pass_tds": "passing_tds", "player_anytime_td": "touchdowns"}`.

- [ ] **Step 1: Failing tests**

```python
from datetime import UTC, datetime

import pytest

from sibyl.domains.nfl.ingestion.odds_props import BudgetExhausted, CreditBudget, parse_prop_lines

EVENT = {
    "id": "abc123", "commence_time": "2026-09-10T00:20:00Z", "home_team": "Los Angeles Rams", "away_team": "San Francisco 49ers",
    "bookmakers": [
        {"key": "draftkings", "markets": [{"key": "player_pass_yds", "outcomes": [
            {"name": "Over", "description": "Brock Purdy", "price": -114, "point": 249.5},
            {"name": "Under", "description": "Brock Purdy", "price": -114, "point": 249.5},
            {"name": "Over", "description": "Matthew Stafford", "price": -110, "point": 262.5},
            {"name": "Under", "description": "Matthew Stafford", "price": -118, "point": 262.5},
        ]}]},
        {"key": "fanduel", "markets": [{"key": "player_pass_yds", "outcomes": [
            {"name": "Over", "description": "Brock Purdy", "price": -112, "point": 250.5},
            {"name": "Under", "description": "Brock Purdy", "price": -116, "point": 250.5},
        ]}]},
    ],
}


def test_parse_prop_lines_pairs_over_under_per_book_and_player():
    rows = parse_prop_lines(EVENT, captured_at=datetime(2026, 9, 9, 22, tzinfo=UTC), source="live", stat="passing_yards")
    key = {(r.bookmaker, r.player_name, r.line): (r.over_price, r.under_price) for r in rows}
    assert key[("draftkings", "Brock Purdy", 249.5)] == (-114, -114)
    assert key[("fanduel", "Brock Purdy", 250.5)] == (-112, -116)
    assert key[("draftkings", "Matthew Stafford", 262.5)] == (-110, -118)
    assert all(r.event_id == "abc123" and r.stat == "passing_yards" for r in rows)


def test_parse_prop_lines_drops_unpaired_outcomes():
    ev = {"id": "x", "bookmakers": [{"key": "dk", "markets": [{"key": "player_pass_yds", "outcomes": [
        {"name": "Over", "description": "A B", "price": -110, "point": 200.5}]}]}]}
    assert parse_prop_lines(ev, captured_at=datetime.now(UTC), source="live", stat="passing_yards") == []


def test_credit_budget_hard_cap():
    b = CreditBudget(hard_cap=30)
    b.charge(10); b.charge(10); b.charge(10)
    with pytest.raises(BudgetExhausted):
        b.charge(1)
    assert b.spent == 30
```

- [ ] **Step 2: Run** → ImportError.

- [ ] **Step 3: Implement `odds_props.py`**

```python
"""The Odds API player-prop lines → nfl_prop_odds_lines (spec P0-7b).

Props are per-EVENT endpoints (10 credits × markets × regions each), so every
call goes through a CreditBudget with a HARD cap; exhausting it raises, it
never silently truncates (log what was dropped). Historical props exist from
2023-05-03 at 5-minute snapshots.
"""

from __future__ import annotations

import logging
from dataclasses import astuple, dataclass
from datetime import datetime

import httpx
from psycopg2.extras import execute_values

from sibyl.domains.nfl.ingestion.odds_ingest import OddsConfig

logger = logging.getLogger(__name__)

MARKET_TO_STAT = {
    "player_pass_yds": "passing_yards",
    "player_reception_yds": "receiving_yards",
    "player_rush_yds": "rushing_yards",
    "player_receptions": "receptions",
    "player_pass_tds": "passing_tds",
    "player_anytime_td": "touchdowns",
}


class BudgetExhausted(RuntimeError):
    pass


@dataclass
class CreditBudget:
    hard_cap: int
    spent: int = 0

    def charge(self, n: int) -> None:
        if self.spent + n > self.hard_cap:
            raise BudgetExhausted(f"credit cap {self.hard_cap} would be exceeded (spent {self.spent}, +{n})")
        self.spent += n


@dataclass(frozen=True)
class OddsLine:
    captured_at: datetime
    event_id: str
    player_name: str
    stat: str
    bookmaker: str
    line: float
    over_price: int
    under_price: int
    source: str


def parse_prop_lines(event: dict, *, captured_at: datetime, source: str, stat: str) -> list[OddsLine]:
    out: list[OddsLine] = []
    wanted = {k for k, v in MARKET_TO_STAT.items() if v == stat}
    for bk in event.get("bookmakers", []):
        for mk in bk.get("markets", []):
            if mk.get("key") not in wanted:
                continue
            pairs: dict[tuple[str, float], dict[str, int]] = {}
            for o in mk.get("outcomes", []):
                if o.get("point") is None or o.get("description") is None:
                    continue
                pairs.setdefault((str(o["description"]), float(o["point"])), {})[str(o.get("name"))] = int(o["price"])
            for (player, line), sides in pairs.items():
                if "Over" in sides and "Under" in sides:
                    out.append(OddsLine(captured_at, str(event.get("id", "")), player, stat, str(bk.get("key", "")),
                                        line, sides["Over"], sides["Under"], source))
    return out


_SQL = """
INSERT INTO nfl_prop_odds_lines
    (captured_at, event_id, player_name, stat, bookmaker, line, over_price, under_price, source)
VALUES %s
ON CONFLICT DO NOTHING
"""


def write_odds_lines(db, rows: list[OddsLine]) -> int:
    if not rows:
        return 0
    with db.get_connection() as conn:
        with conn.cursor() as cur:
            execute_values(cur, _SQL, [astuple(r) for r in rows], page_size=500)
        conn.commit()
    return len(rows)


async def fetch_event_props(client: httpx.AsyncClient, cfg: OddsConfig, event_id: str, *, markets=("player_pass_yds",),
                            regions: str = "us", budget: CreditBudget, date: str | None = None) -> dict:
    budget.charge(10 * len(markets) * len(regions.split(",")))
    base = f"{cfg.base_url}/historical" if date else cfg.base_url
    url = f"{base}/sports/{cfg.sport}/events/{event_id}/odds"
    params = {"apiKey": cfg.api_key, "regions": regions, "markets": ",".join(markets), "oddsFormat": "american", "dateFormat": "iso"}
    if date:
        params["date"] = date
    r = await client.get(url, params=params)
    r.raise_for_status()
    remaining = r.headers.get("x-requests-remaining")
    if remaining is not None:
        logger.info("odds api remaining=%s used=%s", remaining, r.headers.get("x-requests-used"))
    data = r.json()
    return data.get("data", data)  # historical wraps in {"timestamp":..,"data":{...}}


async def fetch_event_ids_for_date(client: httpx.AsyncClient, cfg: OddsConfig, date: str) -> list[dict]:
    url = f"{cfg.base_url}/historical/sports/{cfg.sport}/events"
    r = await client.get(url, params={"apiKey": cfg.api_key, "date": date, "dateFormat": "iso"})
    r.raise_for_status()
    data = r.json()
    return list(data.get("data", data))
```

Team-name → game_key and player-name → gsis_id joins happen in the scorer (Task 11) with the resolver's normalised surname + jersey unavailable here — the join key is `(game_date, home/away full-name map, normalised full_name)`; add `sibyl.domains.nfl.teams` full-name map if none exists (`rg -n "49ers|Rams" src/sibyl/domains/nfl/teams.py`), else add `FULL_NAME_TO_CODE` there with a test.

- [ ] **Step 4: Run tests** — PASS. Then, ONLY after checking `x-requests-remaining` with one live `fetch_events` call: run the historical PASSYDS backfill for the 2025 events (decision anchor = `commence_time − 2h`, ISO minute-rounded) with `CreditBudget(hard_cap=3000)`; skip entirely if remaining < 3,500.

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl-nfl-props add src/sibyl/domains/nfl/ingestion/odds_props.py tests/unit/domains/nfl/ingestion/test_odds_props.py
git -C /Users/dro/rice/sibyl-nfl-props commit -m "feat(nfl): Odds API player-prop lines with hard credit cap"
```

---

### Task 11: The 2025 paired read + scalar-void investigation — spec P0-8

**Files:**
- Create: `scripts/score_nfl_prop_history.py`
- Test: `tests/unit/scripts/test_score_nfl_prop_history.py`
- Output: `reports/nfl_props/2025_paired_read.json` (+ `.md` summary) — tool-owned, committed once as the prereg §1 evidence.

**Interfaces:**
- Consumes: `nfl_prop_ladder_snapshots` (candlestick rows), `nfl_prop_market_results`, `player_game_stats`, `games.kickoff`, `nfl_prop_odds_lines` (optional), `ladder.py`, `baselines.py`.
- Produces pure functions: `anchor_snapshot(rows: list[dict], kickoff: datetime, hours_before: float) -> list[dict] | None` (the latest per-rung snapshot with `captured_at <= kickoff − hours_before`, all rungs from the SAME candle hour); `score_ladder(rungs, realized, models: dict[str, ExceedanceModel]) -> dict[str, float]` (keys `market_mtb, market_crps, <model>_mtb, <model>_crps, eligible`); `game_cluster_bootstrap(per_game: dict[str, float], n_boot=2000, seed=0) -> tuple[float, float, float]` (mean, lo95, hi95); `executable_ev(rungs, model_exceedance, *, band=(20, 80), max_spread=5) -> float` (best-rung taker EV after `kalshi_fee_cents`, in cents per contract; 0 if nothing tradeable).
- CLI: `--season 2025 --series KXNFLPASSYDS --anchor-hours 2 --secondary-anchor-hours 24 --out reports/nfl_props/2025_paired_read.json`.
- Also emits the **scalar-void table**: every `result='scalar'` market joined to `player_game_stats` (rows exist? snaps? — use `snap_counts` via `rosters_weekly.pfr_id` crosswalk if needed) → `{ticker, had_stat_row, dropbacks_or_touches, expiration_value, last_price}`.

- [ ] **Step 1: Failing tests**

```python
from datetime import UTC, datetime, timedelta

import numpy as np

from sibyl.domains.nfl_props.baselines import LogNormalModel

import importlib.util
from pathlib import Path

SPEC = importlib.util.spec_from_file_location("score_nfl_prop_history", Path(__file__).resolve().parents[3] / "scripts" / "score_nfl_prop_history.py")
mod = importlib.util.module_from_spec(SPEC); SPEC.loader.exec_module(mod)

KICK = datetime(2025, 12, 7, 18, 0, tzinfo=UTC)


def _row(ts, fs, b, a):
    return {"captured_at": ts, "floor_strike": fs, "yes_bid": b, "yes_ask": a}


def test_anchor_picks_latest_complete_candle_before_t_minus_2h():
    rows = [_row(KICK - timedelta(hours=3), 199.5, 60, 64), _row(KICK - timedelta(hours=3), 249.5, 30, 34),
            _row(KICK - timedelta(hours=2), 199.5, 62, 66), _row(KICK - timedelta(hours=2), 249.5, 31, 35),
            _row(KICK - timedelta(hours=1), 199.5, 70, 74), _row(KICK - timedelta(hours=1), 249.5, 40, 44)]
    a = mod.anchor_snapshot(rows, KICK, hours_before=2)
    assert {r["captured_at"] for r in a} == {KICK - timedelta(hours=2)}
    assert len(a) == 2


def test_anchor_none_when_no_snapshot_before_anchor():
    rows = [_row(KICK - timedelta(minutes=30), 199.5, 60, 64)]
    assert mod.anchor_snapshot(rows, KICK, hours_before=2) is None


def test_score_ladder_reports_market_and_model_and_eligibility():
    rungs = [(199.5, 70, 74), (224.5, 55, 59), (249.5, 40, 44), (274.5, 26, 30), (299.5, 15, 19)]
    out = mod.score_ladder(rungs, realized=262.0, models={"lognorm": LogNormalModel(np.log(255.0), 0.28)})
    assert out["eligible"] is True
    assert 0 <= out["market_mtb"] <= 1 and out["market_crps"] > 0
    assert "lognorm_mtb" in out and "lognorm_crps" in out


def test_game_cluster_bootstrap_ci_contains_mean():
    per_game = {f"g{i}": v for i, v in enumerate(np.random.default_rng(1).normal(0.01, 0.02, 40))}
    mean, lo, hi = mod.game_cluster_bootstrap(per_game, n_boot=500, seed=0)
    assert lo <= mean <= hi


def test_executable_ev_zero_outside_band():
    rungs = [(199.5, 90, 92), (349.5, 4, 6)]  # all outside 20-80
    assert mod.executable_ev(rungs, np.array([0.99, 0.10]), band=(20, 80), max_spread=5) == 0.0
```

- [ ] **Step 2: Run** → FAIL.

- [ ] **Step 3: Implement** `scripts/score_nfl_prop_history.py` (the pure functions; the `main()` wires SQL):

```python
#!/usr/bin/env python3
"""The 2025 offline paired read (spec P0-8, §6): for every settled prop ladder,
reconstruct the market ladder at the T-2h anchor (secondary T-24h) from the
candlestick snapshots, score market vs baselines against the realized stat
from player_game_stats, cluster by game, and write reports/nfl_props/.
Also emits the scalar-void table (result='scalar' × box-score presence).
Read-only against PG. Never uses last_price or any post-anchor candle.
"""

from __future__ import annotations

import argparse
import json
import logging
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

from sibyl.db import SibylDatabase
from sibyl.domains.nfl_props.baselines import ExceedanceModel, empirical_count, empirical_player
from sibyl.domains.nfl_props.ladder import (
    eligible, ladder_crps, market_ladder_from_quotes, mean_threshold_brier, Ladder,
)
from sibyl.learning.alpha_event_ledger import kalshi_fee_cents

logger = logging.getLogger("nfl_props.score")


def anchor_snapshot(rows: list[dict], kickoff: datetime, hours_before: float) -> list[dict] | None:
    cutoff = kickoff - timedelta(hours=hours_before)
    ok = [r for r in rows if r["captured_at"] <= cutoff]
    if not ok:
        return None
    latest = max(r["captured_at"] for r in ok)
    return [r for r in ok if r["captured_at"] == latest]


def score_ladder(rungs: list[tuple[float, int, int]], realized: float, models: dict[str, ExceedanceModel]) -> dict:
    out: dict = {"eligible": eligible(rungs)}
    mkt = market_ladder_from_quotes(rungs)
    if mkt is None:
        out["eligible"] = False
        return out
    out["market_mtb"] = mean_threshold_brier(mkt, realized)
    out["market_crps"] = ladder_crps(mkt, realized)
    for name, m in models.items():
        l = Ladder(mkt.thresholds, np.clip(m.exceedance(mkt.thresholds), 0, 1))
        out[f"{name}_mtb"] = mean_threshold_brier(l, realized)
        out[f"{name}_crps"] = ladder_crps(l, realized)
    return out


def game_cluster_bootstrap(per_game: dict[str, float], n_boot: int = 2000, seed: int = 0) -> tuple[float, float, float]:
    vals = np.array(list(per_game.values()), dtype=float)
    if vals.size == 0:
        return float("nan"), float("nan"), float("nan")
    rng = np.random.default_rng(seed)
    means = np.array([rng.choice(vals, size=vals.size, replace=True).mean() for _ in range(n_boot)])
    return float(vals.mean()), float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5))


def executable_ev(rungs, model_exceedance: np.ndarray, *, band=(20, 80), max_spread=5) -> float:
    best = 0.0
    for (t, bid, ask), p in zip(sorted(rungs), model_exceedance, strict=True):
        if not (band[0] <= ask <= band[1]) or (ask - bid) > max_spread or bid <= 0:
            continue
        ev_yes = 100.0 * p - ask - kalshi_fee_cents(ask, 1) - 1.0  # 1c slippage
        no_ask = 100 - bid
        ev_no = 100.0 * (1 - p) - no_ask - kalshi_fee_cents(no_ask, 1) - 1.0
        best = max(best, ev_yes, ev_no)
    return float(best)


# ---- SQL glue (integration-tested by running it) ----------------------------

_LADDERS_SQL = """
SELECT s.game_key, s.event_ticker, s.series, s.stat, s.gsis_id, s.player_key, s.ticker,
       s.floor_strike, s.yes_bid, s.yes_ask, s.captured_at, r.result
FROM nfl_prop_ladder_snapshots s
JOIN nfl_prop_market_results r USING (ticker)
WHERE s.source = 'candlestick' AND s.series = %s
"""
_KICKOFF_SQL = "SELECT game_id, season, week, home_team, away_team, kickoff FROM games WHERE season = %s"
_STATS_SQL = "SELECT gsis_id, game_id, season, week, {stat} AS y FROM player_game_stats WHERE season = %s"
_HISTORY_SQL = "SELECT gsis_id, season, week, {stat} AS y FROM player_game_stats WHERE season <= %s"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--season", type=int, default=2025)
    ap.add_argument("--series", default="KXNFLPASSYDS")
    ap.add_argument("--anchor-hours", type=float, default=2.0)
    ap.add_argument("--secondary-anchor-hours", type=float, default=24.0)
    ap.add_argument("--out", default="reports/nfl_props/2025_paired_read.json")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO)
    db = SibylDatabase.from_env()
    # 1. load snapshots grouped by (game_key, gsis_id, stat); 2. map game_key → games.kickoff via
    #    (season, game_date, away/home with team_for_db); 3. realized y from player_game_stats;
    # 4. history for empirical_player = same gsis_id, strictly earlier (season, week);
    # 5. for each anchor: anchor_snapshot → rungs → score_ladder → per-ladder rows;
    # 6. per-game mean of (market_mtb − model_mtb) → game_cluster_bootstrap;
    # 7. scalar-void table; 8. write JSON + a short markdown summary.
    ...  # implement exactly per the numbered comments; keep it in one function per step
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
```

Implement steps 1-8 as eight small functions (`load_snapshots`, `kickoff_index`, `realized_index`, `history_index`, `score_all`, `summarise`, `scalar_void_table`, `write_report`). The `...` above is the ONLY placeholder in this plan and it is deliberate: the SQL glue is validated by running it against the backfilled DB, and each helper is ≤25 lines. The JSON report schema:

```json
{"season": 2025, "series": "KXNFLPASSYDS", "anchor_hours": 2.0,
 "n_ladders": 0, "n_eligible": 0, "n_games": 0, "n_no_market": 0, "n_scalar": 0,
 "models": {"empirical_player": {"mtb_excess_mean": 0.0, "mtb_excess_ci95": [0.0, 0.0],
                                 "crps_excess_mean": 0.0, "executable_ev_mean_cents": 0.0}},
 "market": {"mtb_mean": 0.0, "crps_mean": 0.0},
 "secondary_anchor": {"anchor_hours": 24.0, "market_mtb_mean": 0.0},
 "scalar_void": [{"ticker": "", "had_stat_row": false, "dropbacks": 0, "expiration_value": "", "last_price": 0}]}
```

`mtb_excess = market_mtb − model_mtb` (positive = model better), averaged per ladder then per game.

- [ ] **Step 4: Run tests** — PASS; then run the script against the local backfilled DB and paste the summary into the PR. **This output is the GO/STOP evidence** (spec §8): STOP if the best baseline's `mtb_excess_ci95[0] <= 0.0` and `executable_ev_mean_cents <= 0`.

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl-nfl-props add scripts/score_nfl_prop_history.py tests/unit/scripts/test_score_nfl_prop_history.py reports/nfl_props/
git -C /Users/dro/rice/sibyl-nfl-props commit -m "feat(nfl_props): 2025 paired read (anchor T-2h, game-cluster CI, executable EV, scalar-void table)"
```

---

### Task 12: Pre-registration + docs sync — spec P0-9, §6

**Files:**
- Create: `docs/preregistration/2026-09-nfl-props-observer.md`, `src/sibyl/domains/nfl_props/README.md`
- Modify: `CLAUDE.md` (Module Map: one `nfl_props/` row + the `deploy/` count is generated — run `just stats-fix`), `deploy/README.md` (unit family sentence), `docs/KEY_CLASSES.md` (`NFLPropsContractParser`, `PlayerResolver`, `Ladder`), `docs/SESSION_LOG.md` (dated entry), `TODOS.md` (`NFLP-1..3` follow-ups: game-book quote seeding fix, `load_rosters_weekly`, CRPS wiring)

- [ ] **Step 1: Write the prereg** — follow `docs/preregistration/2026-07-binary-domains-live-gate.md` §1-§5 shape:

```markdown
# Pre-registration — NFL player-prop observer (nfl_props, Phase 0)

**Filed:** 2026-09-0X, in the PR that creates the observer — provably before any 2026 prop settlement (first: Sep 10). **Status:** LOCKED at merge; §5 amendments forward-only.

## §1 Frozen 2025 offline read (from `reports/nfl_props/2025_paired_read.json`)
| series | anchor | n_ladders | n_games | market mtB | best baseline | mtB excess (95% game-cluster CI) | exec EV ¢ |
| KXNFLPASSYDS | T-2h | … | … | … | … | … | … |
(one row per anchor; copy the numbers verbatim, never round beyond 4 dp)

## §2 What is pre-registered (Phase 1-2, if GO)
* Unit: player-game-stat ladder; **cluster = game**; each game contributes ONE observation (mean over its eligible ladders).
* Anchor: last completed hourly snapshot ≤ T-2h (primary); T-24h secondary, diagnostic only.
* Eligibility: resolved gsis_id; result ∈ {yes,no} on every rung; ≥4 rungs two-sided with spread ≤20¢; scalar-settled ladders excluded and counted.
* Primary metric: mean-threshold Brier excess = market − model (Brier units). Bar: excess ≥ +0.01 AND model mean-threshold Brier ≤ 0.25.
* Checkpoints: n = 19 / 50 / 100 game clusters; at n=100 additionally the 95% game-block-bootstrap lower bound > 0 and no degradation vs the sportsbook-anchored baseline where available.
* Diagnostics (never gating): ladder CRPS, per-rung Brier/log-loss/ECE by price band, executable taker-EV in 20-80¢/≤5¢.
* FAIL at any checkpoint → model family stays record-only for the season. Model/version or anchor change resets prospective n.
* Look dates: after weeks 3, 6, and when n=100 is reached (settled-game count controls).

## §3 Mode: record-only (observer). No paper routing exists in Phase 0.
## §4 What would falsify / STOP (spec §8): the §1 read shows no baseline with CI lower bound > 0 AND exec EV ≤ 0 → observer only this season.
## §5 Amendments (forward-only)
```

- [ ] **Step 2: README + docs** — `src/sibyl/domains/nfl_props/README.md` (purpose → component table → data flow → thresholds → see-also, matching `src/sibyl/monitoring/README.md`'s shape); CLAUDE.md Module-Map row:

`| `src/sibyl/domains/nfl_props/` | NFL player-prop OBSERVER (spec 2026-08-29; Phase 0 record-only, not a routed domain): `parser.py` (ladder-of-binaries grammar, config-driven series), `players.py` (jersey+surname → gsis_id, fail-closed), `ladder.py` (PAVA, masses, mean-threshold Brier, CRPS), `baselines.py`; driven by `scripts/capture_nfl_prop_ladders.py` (hourly `sibyl-nfl-props-capture.timer`, exit 2 on empty write) + `backfill_nfl_prop_history.py` + `score_nfl_prop_history.py`. Tables: migration 064/065. |`

Then `just stats-fix`, `just stats`.

- [ ] **Step 3: Run the full local gate** — `just pre-push` (ruff, mypy, pytest on the diff, config validate, OpenAPI/guard drift). Fix everything it reports.

- [ ] **Step 4: Commit + push**

```bash
git -C /Users/dro/rice/sibyl-nfl-props add docs/preregistration/2026-09-nfl-props-observer.md src/sibyl/domains/nfl_props/README.md CLAUDE.md deploy/README.md docs/KEY_CLASSES.md docs/SESSION_LOG.md TODOS.md README.md
git -C /Users/dro/rice/sibyl-nfl-props commit -m "docs(nfl_props): pre-registration (locked at merge) + module docs sync"
git -C /Users/dro/rice/sibyl-nfl-props push
```

Then: panel-review the PR diff (standing rule), mark PR #2013 ready, `just safe-merge`. **gmk deploy after merge:** `git pull`, `uv run alembic upgrade head` (064, 065), `scripts/sync_user_units.sh`, `systemctl --user daemon-reload && systemctl --user enable --now sibyl-nfl-props-capture.timer`, run `backfill_nfl_prop_history.py --season 2025` once under `systemd-run --user`, verify `journalctl --user -u sibyl-nfl-props-capture` shows exit 0 and `SELECT count(*) FROM nfl_prop_ladder_snapshots WHERE source='live'` grows hourly.

---

## Self-review (done at plan time)

**Spec coverage:** P0-1 → Task 1; P0-2 → Task 3; P0-3 → Tasks 2+4+6; P0-4 → Tasks 2+4+7; P0-5 → Task 5; P0-6 → Task 8; P0-7 → Task 9; P0-7b → Task 10; P0-8 → Task 11; P0-9 → Task 12; §6 metric/anchor/eligibility → Tasks 9+11+12; §3 parser precedence → Task 3; §8 STOP rule → Task 11 step 4 + prereg §4. Not in Phase 0 by design: P1-*/P2-* (model, ledger wiring, settler, paper book, sportsbook lane execution) — separate plans after the GO decision.

**Placeholders:** one deliberate `...` in Task 11's `main()` with the eight helpers named and the report schema fixed; everything else is concrete. Task 3 imports `_MONTH_MAP` from the NFL parser — verify the name at `parser.py` (used near `:182`).

**Type consistency:** `LadderSnapshot`/`MarketResult` fields identical in Tasks 4, 6, 7; `PropTicker` fields identical in Tasks 3, 5, 6, 7; `parse_market_listing` gains `yes_bid_size`, `yes_ask_size` (Task 2) + `open_time`, `close_time`, `expiration_value`, `settled_time` (Task 7) — both edits in the same function; `market_ladder_from_quotes` takes `(floor_strike, bid, ask)` tuples in Tasks 9 and 11; `kalshi_fee_cents(price_cents, n)` from `alpha_event_ledger.py:133`.
