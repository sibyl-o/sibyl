# ingestion

Market-data capture: connects to exchange public WebSocket feeds (or polls public REST), normalizes raw order-book and trade frames into a common event shape, and persists them to per-day parquet files. These files are the input corpus for `sibyl.execution.lob_replay` (LOBReplayEngine), `sibyl.execution.queue_position_model` (QueuePositionModel), and the crypto plugin's latest-book context slice (`sibyl.domains.crypto.data.lob_store`, S5b). The parquet schema is stable across exchanges so replay/queue models need no per-exchange branches.

## Components

| Module | Purpose |
|--------|---------|
| `lob_capture.py` | Core capture layer. `CaptureConfig` (what to capture), `LOBCapturer` async orchestrator (connect → subscribe → buffer → timed flush to parquet), the `ExchangeAdapter` Protocol, and the `NormalizedBookEvent` / `NormalizedTradeEvent` frozen event records + stable parquet schemas. |
| `exchange_adapters/__init__.py` | `build_adapter(config)` factory mapping `config.exchange` (`bybit`/`bybit-rest`/`kraken`/`kraken-rest`/`alpaca`) to an adapter instance. |
| `exchange_adapters/bybit_lob.py` | `BybitLOBAdapter` — Bybit v5 public feed; subscribes to `orderbook.<depth>.<symbol>` + `publicTrade.<symbol>` (real L2, no auth). **Geo-blocked from US IPs** (CDN 403) — non-US deployments only. |
| `exchange_adapters/bybit_rest_lob.py` | `BybitRestLOBAdapter` (S5b) — Bybit v5 public REST poller (no auth): full orderbook **snapshots** + recent trades every `poll_interval_s` (default 5s), execId-deduped, exponential backoff on errors. Snapshot-only rows make latest-book reconstruction trivial (no delta replay). **Geo-blocked from US IPs** — non-US deployments only. |
| `exchange_adapters/kraken_lob.py` | `KrakenLOBAdapter` — Kraken v2 public feed; subscribes to `book` (depth 10/25/100/500) + `trade` (real L2). |
| `exchange_adapters/kraken_rest_lob.py` | `KrakenRestLOBAdapter` (S5b production venue) — Kraken public Depth/Trades REST poller (no auth, US-accessible; Kraken spot is a CF Benchmarks settlement-index constituent): full orderbook **snapshots** + `since`-cursor incremental trades every `poll_interval_s` (default 10s ≈ 0.4 req/s, inside Kraken's ~1 req/s public limit), exponential backoff on errors. Handles the canonical-alias result key (request `XBTUSD` → key `XXBTZUSD`). Runner: `scripts/run_lob_capture.py --venue kraken`; unit: `deploy/systemd-user/sibyl-lob-capture.service`. |
| `exchange_adapters/alpaca_lob.py` | `AlpacaLOBAdapter` — Alpaca public feed; top-of-book quotes + trade prints only (no true L2), emitted as depth-1 bid/ask book events. |

## Notes

- Each adapter is an async iterator that yields `Normalized{Book,Trade}Event` records; the capturer is exchange-agnostic past `build_adapter`.
- Parquet files land at `<output_dir>/<symbol>_<YYYY-MM-DD>_{book,trades}.parquet`, rotating at UTC midnight when `rotate_daily=True`.
- `flush_interval_s` (default 30s) trades disk IO against the data-loss window on SIGKILL.
- Alpaca's retail feed has no L2 depth — use Bybit/Kraken adapters for microstructure models that need real book depth.
