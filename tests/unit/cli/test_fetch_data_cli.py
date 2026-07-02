"""fetch-data: per-source isolation + --all coverage (ADR-021 visibility).

gmk's daily crypto-ingest timer runs `sibyl fetch-data --all`; a single failing
source aborted the whole monolithic fetch coroutine, so a FRED hiccup (or any
earlier source failure) left the macro parquet empty and SILENTLY starved the
economics settler. Panel-approved 2026-07-02: EVERY source (not just macro) is
isolated — a failure warns + continues, per-source ok/fail is collected into a
summary, and the exit code is meaningful for cron: 0 all-ok, 3 on partial
failure (EXIT_PARTIAL_FAILURE), 1 reserved for infra errors.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import typer
from structlog.testing import capture_logs

from sibyl.cli.fetch_data_cli import EXIT_PARTIAL_FAILURE, fetch_data_impl


def _impl_kwargs(**overrides):
    """All-off baseline for fetch_data_impl's positional flag jungle."""
    kw = dict(
        assets="BTC",
        start="2026-01-01",
        ohlcv=False,
        derivatives=False,
        iv=False,
        macro=False,
        fear_greed=False,
        onchain=False,
        defi=False,
        options=False,
        network_health=False,
        exchange_flows=False,
        all_sources=False,
        data_dir="data/crypto",
    )
    kw.update(overrides)
    return kw


@patch("sibyl.domains.crypto.data.store.CryptoDataStore")
@patch("sibyl.domains.crypto.data.fear_greed_fetcher.FearGreedFetcher")
@patch("sibyl.domains.crypto.data.macro_fetcher.MacroFetcher")
def test_macro_failure_warns_and_continues(mock_macro_cls, mock_fg_cls, mock_store_cls) -> None:
    """A FRED failure logs a WARNING and the later sources still run."""
    mf = MagicMock()
    mf.fetch_all = AsyncMock(side_effect=ConnectionError("FRED unreachable"))
    mock_macro_cls.return_value = mf

    fg = MagicMock()
    fg.fetch = AsyncMock(return_value=[{"value": 50}])
    fg.close = AsyncMock()
    mock_fg_cls.return_value = fg

    store = MagicMock()
    store.save_fear_greed.return_value = 1
    mock_store_cls.return_value = store

    with capture_logs() as cap, pytest.raises(typer.Exit) as excinfo:
        fetch_data_impl(**_impl_kwargs(macro=True, fear_greed=True))

    # Visible-not-silent: the failure is a WARNING, not a swallowed pass.
    assert any("FRED macro fetch failed" in e["event"] and e["log_level"] == "warning" for e in cap)
    # ...and it did NOT abort the fetches after macro.
    fg.fetch.assert_awaited()
    store.save_fear_greed.assert_called_once()
    # Partial failure is a DISTINCT non-zero exit so cron can alert.
    assert excinfo.value.exit_code == EXIT_PARTIAL_FAILURE


@patch("sibyl.domains.crypto.data.store.CryptoDataStore")
@patch("sibyl.domains.crypto.data.cryptoquant_fetcher.CryptoQuantFetcher")
@patch("sibyl.domains.crypto.data.coinmetrics_fetcher.CoinMetricsFetcher")
@patch("sibyl.domains.crypto.data.options_fetcher.OptionsFetcher")
@patch("sibyl.domains.crypto.data.defi_fetcher.DeFiFetcher")
@patch("sibyl.domains.crypto.data.onchain_fetcher.OnChainFetcher")
@patch("sibyl.domains.crypto.data.macro_fetcher.MacroFetcher")
def test_all_sources_forces_macro(
    mock_macro_cls,
    mock_onchain_cls,
    mock_defi_cls,
    mock_options_cls,
    mock_cm_cls,
    mock_cq_cls,
    mock_store_cls,
) -> None:
    """--all must include the FRED macro fetch even when macro=False reaches the
    impl — the shared macro parquet feeds economics settlement."""
    mf = MagicMock()  # raise-fast, isolated — no store.save_macro plumbing needed
    mf.fetch_all = AsyncMock(side_effect=ConnectionError("FRED unreachable"))
    mock_macro_cls.return_value = mf

    for cls, methods in (
        (mock_onchain_cls, {"fetch_all": AsyncMock(return_value={})}),
        (
            mock_defi_cls,
            {
                "fetch_stablecoin_supply": AsyncMock(return_value=[]),
                "fetch_tvl": AsyncMock(return_value=[]),
            },
        ),
        (mock_options_cls, {"fetch_options_chain": AsyncMock(return_value=None)}),
        (mock_cm_cls, {"fetch_all": AsyncMock(return_value={})}),
        (mock_cq_cls, {"fetch_all": AsyncMock(return_value={})}),
    ):
        inst = MagicMock()
        for name, meth in methods.items():
            setattr(inst, name, meth)
        inst.close = AsyncMock()
        cls.return_value = inst

    store = MagicMock()
    for save in (
        "save_stablecoin_supply",
        "save_tvl",
    ):
        getattr(store, save).return_value = 0
    mock_store_cls.return_value = store

    with pytest.raises(typer.Exit) as excinfo:  # macro failed → partial-failure exit
        fetch_data_impl(**_impl_kwargs(macro=False, all_sources=True))

    # macro path ran (constructed the fetcher) despite macro=False.
    assert mock_macro_cls.called
    # ...and its (deliberate) failure didn't abort the --all sources after it.
    mock_onchain_cls.return_value.fetch_all.assert_awaited()
    mock_cq_cls.return_value.fetch_all.assert_awaited()
    assert excinfo.value.exit_code == EXIT_PARTIAL_FAILURE


@patch("sibyl.domains.crypto.data.store.CryptoDataStore")
@patch("sibyl.domains.crypto.data.macro_fetcher.MacroFetcher")
@patch("sibyl.domains.crypto.data.fetcher.CryptoDataFetcher")
def test_early_source_failure_does_not_abort_later_sources(
    mock_ohlcv_cls, mock_macro_cls, mock_store_cls
) -> None:
    """Panel-approved 2026-07-02: EVERY source is isolated, not just macro. An
    ohlcv failure previously aborted the chain BEFORE macro ever ran (starving
    the economics settler); now it warns + continues and macro still runs."""
    of = MagicMock()
    of.fetch_klines = AsyncMock(side_effect=ConnectionError("binance down"))
    mock_ohlcv_cls.return_value = of

    mf = MagicMock()
    mf.fetch_all = AsyncMock(return_value={"DGS10": [{"value": 4.2}]})
    mock_macro_cls.return_value = mf

    store = MagicMock()
    store.save_macro.return_value = 1
    mock_store_cls.return_value = store

    with capture_logs() as cap, pytest.raises(typer.Exit) as excinfo:
        fetch_data_impl(**_impl_kwargs(ohlcv=True, macro=True))

    # The ohlcv failure is a WARNING, not a chain abort...
    assert any(
        "ohlcv fetch failed" in e["event"] and e["log_level"] == "warning" for e in cap
    )
    # ...macro STILL ran after it...
    mf.fetch_all.assert_awaited()
    store.save_macro.assert_called_once()
    # ...and the exit code flags the partial failure for cron.
    assert excinfo.value.exit_code == EXIT_PARTIAL_FAILURE
    # The final summary line carries per-source status.
    assert any(
        "summary" in e["event"] and "ohlcv=failed" in e["event"] and "macro=ok" in e["event"]
        for e in cap
    )


@patch("sibyl.domains.crypto.data.store.CryptoDataStore")
@patch("sibyl.domains.crypto.data.fear_greed_fetcher.FearGreedFetcher")
def test_all_sources_ok_exits_zero(mock_fg_cls, mock_store_cls) -> None:
    """Every requested source succeeding exits 0 (no typer.Exit raised)."""
    fg = MagicMock()
    fg.fetch = AsyncMock(return_value=[{"value": 50}])
    fg.close = AsyncMock()
    mock_fg_cls.return_value = fg
    store = MagicMock()
    store.save_fear_greed.return_value = 1
    mock_store_cls.return_value = store

    fetch_data_impl(**_impl_kwargs(fear_greed=True))  # no raise → exit 0
