"""Options market data writer — assembles UW/FMP signals into IPC for OCaml.

Reads the latest UW and FMP data from the parquet store, combines with
model conviction scores, and writes a structured OptionsMarketDataQueue
to IPC for the OCaml strategies to consume.

This replaces the 12 placeholder values in OCaml strategies with real data.

Usage:
    writer = OptionsDataWriter(bridge, store)
    await writer.write_once(tickers)  # single pass
    await writer.run(tickers)          # periodic loop
"""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

from sibyl.ipc.bridge import DXBridge
from sibyl.ipc.message import OptionsMarketData, OptionsMarketDataQueue

logger = logging.getLogger(__name__)

NAN = float("nan")


class _FestinaMiss(Exception):
    """Sentinel — raised when Festina conviction IPC is absent or has no row
    for a ticker. Used internally by `_build_options_market_data` to fall
    through to the v7 score file without writing a generic error log."""


class OptionsDataWriter:
    """Assemble UW + FMP data per ticker → write to IPC for OCaml."""

    def __init__(
        self,
        bridge: DXBridge | None = None,
        data_dir: str = "data/equities",
        *,
        interval_seconds: float = 900.0,  # 15 minutes
    ) -> None:
        self._bridge = bridge or DXBridge()
        self._data_dir = data_dir
        self._interval = interval_seconds
        self._running = False
        self._warned_scores_missing = False

    async def run(self, tickers: list[str]) -> None:
        """Periodic loop: write options market data every interval."""
        self._running = True
        logger.info(
            "Options data writer started (%d tickers, %.0fs interval)", len(tickers), self._interval
        )
        while self._running:
            try:
                await self.write_once(tickers)
            except Exception:
                logger.error("Options data writer error", exc_info=True)
            await asyncio.sleep(self._interval)

    def stop(self) -> None:
        self._running = False

    async def write_once(self, tickers: list[str]) -> int:
        """Single pass: read all data sources, write IPC file.

        Returns number of tickers written.
        """
        from sibyl.domains.equities.data.store import EquityDataStore

        store = EquityDataStore(self._data_dir)

        entries: list[OptionsMarketData] = []
        for ticker in tickers:
            try:
                entry = self._build_entry(store, ticker)
                entries.append(entry)
            except Exception:
                logger.debug("Failed to build options data for %s", ticker, exc_info=True)

        if entries:
            now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            queue = OptionsMarketDataQueue(tickers=entries, updated_at=now)
            self._bridge.write_options_market_data(queue)
            logger.info("Wrote options market data for %d/%d tickers", len(entries), len(tickers))

        return len(entries)

    def _build_entry(self, store, ticker: str) -> OptionsMarketData:
        """Build OptionsMarketData for a single ticker from parquet store."""
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

        # Spot price from latest prices
        spot_cents = 0
        try:
            prices = store.load_prices(ticker)
            if not prices.empty:
                spot_cents = int(float(prices.iloc[-1].get("close", 0)) * 100)
        except Exception as _exc:
            # Production options pipeline — silent fallbacks here used to
            # mask UW outages, leading the OCaml CSP strategy to think IV
            # was 0 (won't trade) or gex_sign was 0 (no skew). Log at DEBUG
            # so the failure is visible in `journalctl -p debug` without
            # spamming INFO-level operator alerts.
            logger.debug("UW/parquet lookup failed: %s", _exc)

        # UW Volatility
        iv_30d, rv_30d, iv_rank, iv_rv_spread = 0.30, 0.22, 0.0, 0.0
        try:
            vol = store.load_uw_volatility(ticker)
            if not vol.empty:
                latest = vol.iloc[-1]
                iv_30d = _get(latest, "uw_iv_current", 0.30)
                rv_30d = _get(latest, "uw_rv_current", 0.22)
                iv_rank = _get(latest, "uw_iv_rank", 0.0)
                iv_rv_spread = _get(latest, "uw_iv_rv_spread", 0.0)
        except Exception as _exc:
            # Production options pipeline — silent fallbacks here used to
            # mask UW outages, leading the OCaml CSP strategy to think IV
            # was 0 (won't trade) or gex_sign was 0 (no skew). Log at DEBUG
            # so the failure is visible in `journalctl -p debug` without
            # spamming INFO-level operator alerts.
            logger.debug("UW/parquet lookup failed: %s", _exc)

        # UW Greeks/GEX
        gex_sign, gex_zscore = 0, 0.0
        try:
            greeks = store.load_uw_greeks(ticker)
            if not greeks.empty:
                latest = greeks.iloc[-1]
                gex_sign = int(_get(latest, "uw_gex_sign", 0))
                gex_zscore = _get(latest, "uw_gex_zscore", 0.0)
        except Exception as _exc:
            # Production options pipeline — silent fallbacks here used to
            # mask UW outages, leading the OCaml CSP strategy to think IV
            # was 0 (won't trade) or gex_sign was 0 (no skew). Log at DEBUG
            # so the failure is visible in `journalctl -p debug` without
            # spamming INFO-level operator alerts.
            logger.debug("UW/parquet lookup failed: %s", _exc)

        # UW Max Pain
        max_pain_cents = 0
        try:
            mp_path = store._dir / "uw_max_pain" / f"{ticker.upper()}.parquet"
            if mp_path.exists():
                df = pd.read_parquet(mp_path)
                if not df.empty:
                    dist = _get(df.iloc[-1], "uw_max_pain_distance", 0.0)
                    if spot_cents > 0 and dist != 0:
                        max_pain_cents = int(spot_cents * (1 - dist))
        except Exception as _exc:
            # Production options pipeline — silent fallbacks here used to
            # mask UW outages, leading the OCaml CSP strategy to think IV
            # was 0 (won't trade) or gex_sign was 0 (no skew). Log at DEBUG
            # so the failure is visible in `journalctl -p debug` without
            # spamming INFO-level operator alerts.
            logger.debug("UW/parquet lookup failed: %s", _exc)

        # UW Shorts
        si_float_pct, squeeze_score = 0.0, 0.0
        try:
            shorts = store.load_uw_shorts(ticker)
            if not shorts.empty:
                latest = shorts.iloc[-1]
                si_float_pct = _get(latest, "uw_si_float_pct", 0.0)
                squeeze_score = _get(latest, "uw_squeeze_score", 0.0)
        except Exception as _exc:
            # Production options pipeline — silent fallbacks here used to
            # mask UW outages, leading the OCaml CSP strategy to think IV
            # was 0 (won't trade) or gex_sign was 0 (no skew). Log at DEBUG
            # so the failure is visible in `journalctl -p debug` without
            # spamming INFO-level operator alerts.
            logger.debug("UW/parquet lookup failed: %s", _exc)

        # UW Options Volume
        pc_ratio = 1.0
        try:
            ov_path = store._dir / "uw_options_volume" / f"{ticker.upper()}.parquet"
            if ov_path.exists():
                df = pd.read_parquet(ov_path)
                if not df.empty:
                    pc_ratio = _get(df.iloc[-1], "uw_pc_ratio", 1.0)
        except Exception as _exc:
            # Production options pipeline — silent fallbacks here used to
            # mask UW outages, leading the OCaml CSP strategy to think IV
            # was 0 (won't trade) or gex_sign was 0 (no skew). Log at DEBUG
            # so the failure is visible in `journalctl -p debug` without
            # spamming INFO-level operator alerts.
            logger.debug("UW/parquet lookup failed: %s", _exc)

        # UW Institutional Ownership
        inst_net_buying = 0.0
        try:
            io_path = store._dir / "uw_inst_ownership" / f"{ticker.upper()}.parquet"
            if io_path.exists():
                df = pd.read_parquet(io_path)
                if not df.empty:
                    inst_net_buying = _get(df.iloc[-1], "uw_inst_net_buying", 0.0)
        except Exception as _exc:
            # Production options pipeline — silent fallbacks here used to
            # mask UW outages, leading the OCaml CSP strategy to think IV
            # was 0 (won't trade) or gex_sign was 0 (no skew). Log at DEBUG
            # so the failure is visible in `journalctl -p debug` without
            # spamming INFO-level operator alerts.
            logger.debug("UW/parquet lookup failed: %s", _exc)

        # UW Insider
        insider_conviction = 0.0
        try:
            insider = store.load_uw_insider(ticker)
            if not insider.empty:
                insider_conviction = _get(insider.iloc[-1], "uw_insider_conviction", 0.0)
        except Exception as _exc:
            # Production options pipeline — silent fallbacks here used to
            # mask UW outages, leading the OCaml CSP strategy to think IV
            # was 0 (won't trade) or gex_sign was 0 (no skew). Log at DEBUG
            # so the failure is visible in `journalctl -p debug` without
            # spamming INFO-level operator alerts.
            logger.debug("UW/parquet lookup failed: %s", _exc)

        # UW Analysts
        analyst_consensus = 0.0
        try:
            an_path = store._dir / "uw_analysts" / f"{ticker.upper()}.parquet"
            if an_path.exists():
                df = pd.read_parquet(an_path)
                if not df.empty:
                    analyst_consensus = _get(df.iloc[-1], "uw_analyst_consensus", 0.0)
        except Exception as _exc:
            # Production options pipeline — silent fallbacks here used to
            # mask UW outages, leading the OCaml CSP strategy to think IV
            # was 0 (won't trade) or gex_sign was 0 (no skew). Log at DEBUG
            # so the failure is visible in `journalctl -p debug` without
            # spamming INFO-level operator alerts.
            logger.debug("UW/parquet lookup failed: %s", _exc)

        # UW Seasonality
        seasonal_return = 0.0
        try:
            se_path = store._dir / "uw_seasonality" / f"{ticker.upper()}.parquet"
            if se_path.exists():
                df = pd.read_parquet(se_path)
                if not df.empty:
                    seasonal_return = _get(df.iloc[-1], "uw_seasonal_return", 0.0)
        except Exception as _exc:
            # Production options pipeline — silent fallbacks here used to
            # mask UW outages, leading the OCaml CSP strategy to think IV
            # was 0 (won't trade) or gex_sign was 0 (no skew). Log at DEBUG
            # so the failure is visible in `journalctl -p debug` without
            # spamming INFO-level operator alerts.
            logger.debug("UW/parquet lookup failed: %s", _exc)

        # FMP DCF upside
        dcf_upside = 0.0
        try:
            fv_path = store._dir / "fmp_value" / f"{ticker.upper()}.parquet"
            if fv_path.exists():
                df = pd.read_parquet(fv_path)
                if not df.empty:
                    dcf_upside = _get(df.iloc[-1], "fmp_dcf_upside", 0.0)
        except Exception as _exc:
            # Production options pipeline — silent fallbacks here used to
            # mask UW outages, leading the OCaml CSP strategy to think IV
            # was 0 (won't trade) or gex_sign was 0 (no skew). Log at DEBUG
            # so the failure is visible in `journalctl -p debug` without
            # spamming INFO-level operator alerts.
            logger.debug("UW/parquet lookup failed: %s", _exc)

        # Model conviction — prefer the Festina composite (multi-source
        # blend that already feeds CSP). Falls back to the v7 score file
        # (rank-normalized to [0,1]) if Festina hasn't run yet. Finally
        # 0.5 if neither is available. ADR-002: iron_condor and covered_call
        # gate on this field; previously it was ~0.5 for everyone making
        # those gates vacuous.
        conviction = 0.5
        scores_missing = False
        try:
            fest = self._bridge.read_festina_conviction()
            if fest is not None:
                for fc in fest.tickers:
                    if fc.ticker == ticker.upper():
                        # Map composite ∈ [-1, 1] → conviction ∈ [0, 1]
                        # linearly: 0 = strong short signal, 0.5 = neutral,
                        # 1 = strong long signal. Strategies then gate on
                        # conviction >= 0.60 (CSP/CC long-side bias) or
                        # |conviction-0.5| >= 0.15 (iron condor edge).
                        conviction = max(0.0, min(1.0, (float(fc.composite) + 1.0) / 2.0))
                        break
                else:
                    # Ticker not in Festina set — fall through to v7 scores.
                    raise _FestinaMiss()
            else:
                raise _FestinaMiss()
        except _FestinaMiss:
            try:
                scores_path = Path(self._data_dir).parent / "equities_scores_latest.json"
                if scores_path.exists():
                    import json as _json

                    scores_data = _json.loads(scores_path.read_text())
                    raw = scores_data.get("scores", {}).get(ticker.upper())
                    if raw is not None:
                        # LambdaRank scores are unbounded ranks. Normalize to [0,1]
                        # conviction via min/max scaling of the full score vector.
                        vec = list(scores_data.get("scores", {}).values())
                        if vec:
                            lo, hi = min(vec), max(vec)
                            if hi > lo:
                                conviction = (float(raw) - lo) / (hi - lo)
                            else:
                                conviction = 0.5
                else:
                    scores_missing = True
            except Exception:
                logger.debug("conviction lookup failed for %s", ticker, exc_info=True)
        except Exception:
            logger.debug("conviction lookup failed for %s", ticker, exc_info=True)

        if scores_missing and not self._warned_scores_missing:
            logger.warning(
                "Neither festina_conviction.json nor equities_scores_latest.json "
                "found — all options strategies receive neutral conviction 0.5. "
                "Run `sibyl festina execute` first."
            )
            self._warned_scores_missing = True

        # Portfolio shares held — read from equities paper state
        shares_held = 0
        try:
            state_path = Path(self._data_dir).parent / "paper_equities_state.json"
            if state_path.exists():
                import json as _json

                state = _json.loads(state_path.read_text())
                pos = state.get("positions", {}).get(ticker.upper(), {})
                qty_str = pos.get("qty", "0")
                shares_held = int(float(qty_str))
        except Exception as _exc:
            # Production options pipeline — silent fallbacks here used to
            # mask UW outages, leading the OCaml CSP strategy to think IV
            # was 0 (won't trade) or gex_sign was 0 (no skew). Log at DEBUG
            # so the failure is visible in `journalctl -p debug` without
            # spamming INFO-level operator alerts.
            logger.debug("UW/parquet lookup failed: %s", _exc)

        return OptionsMarketData(
            ticker=ticker.upper(),
            spot_price_cents=spot_cents,
            iv_30d=iv_30d,
            rv_30d=rv_30d,
            iv_rank=iv_rank,
            iv_rv_spread=iv_rv_spread,
            gex_sign=gex_sign,
            gex_zscore=gex_zscore,
            max_pain_cents=max_pain_cents,
            si_float_pct=si_float_pct,
            squeeze_score=squeeze_score,
            pc_ratio=pc_ratio,
            inst_net_buying=inst_net_buying,
            insider_conviction=insider_conviction,
            analyst_consensus=analyst_consensus,
            seasonal_return=seasonal_return,
            dcf_upside=dcf_upside,
            conviction=conviction,
            shares_held=shares_held,
            updated_at=now,
        )


def _get(row, key: str, default: float = 0.0) -> float:
    """Safely get a float from a DataFrame row."""
    try:
        val = float(row.get(key, default))
        return val if not math.isnan(val) else default
    except (ValueError, TypeError):
        return default
