"""The bulk ingester must request the CONSOLIDATED tape and record which tape it got.

`scripts/ingest_alpaca_prices.py` writes `data/equities/prices/*.parquet` — the
trainer's source of truth. So the feed IT requests decides the volume basis of every
future equities model, independently of what the serving fetcher does.

PR #1635 moved the SERVING fetcher (`price_fetcher.py`) to the consolidated tape but
left this script on a hardcoded `"feed": "iex"`. The two halves therefore disagreed,
and the remediation plan — "re-ingest full history to fix the IEX volume defect" —
would have faithfully rewritten the defect across all 899 tickers. The bug survived
its own fix because nobody checked the OTHER writer.

`volume` and `vwap` are FEED-SCOPED (Alpaca derives both from the trades the selected
feed reports), and IEX is ~3-8% of consolidated with the share varying 2.6x across
tickers — so a mixed store is a single column carrying two different units.
"""

from __future__ import annotations

import importlib.util
import logging
from pathlib import Path

import pytest

from sibyl.domains.equities.data.price_fetcher import (
    FEED_CONSOLIDATED,
    FEED_IEX_SINGLE_EXCHANGE,
    PRICE_FEED_ENV_VAR,
)

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "ingest_alpaca_prices.py"


def _source() -> str:
    return _SCRIPT.read_text()


def test_the_script_exists_so_this_file_cannot_pass_vacuously():
    assert _SCRIPT.is_file(), _SCRIPT


def test_the_feed_is_not_hardcoded():
    """The exact regression: a literal feed string in the request params.

    Asserted on SOURCE rather than behaviour because the script is a __main__
    module with no importable seam — and a source assertion is the one that
    actually reddens if someone re-hardcodes it.
    """
    src = _source()
    assert '"feed": "iex"' not in src, "the bulk ingester is pinned to a single exchange again"
    assert '"feed": "sip"' not in src, (
        "hardcoding even the CORRECT feed re-creates the second convention — "
        "route through resolve_price_feed() so the operator override still works"
    )
    assert '"feed": feed' in src


def test_the_feed_is_resolved_through_the_shared_resolver():
    src = _source()
    assert "resolve_price_feed()" in src
    assert "volume_basis_for_feed(" in src, (
        "the basis label must come from the same module that owns the mapping"
    )


def test_the_written_rows_carry_their_volume_basis():
    """A half-finished re-ingest must be READABLE, not merely inferable.

    `detect_volume_basis_seam` can spot a boundary after the fact; a per-row basis
    records the fact itself, so an interrupted run leaves a store you can query
    rather than one you have to reconstruct.
    """
    src = _source()
    assert '"volume_basis": basis' in src
    assert "volume_basis" in src.split("columns=")[1][:200], (
        "the empty-DataFrame branch must carry the same schema, or a no-data "
        "ticker silently writes a frame missing the column"
    )


def test_default_resolution_is_the_consolidated_tape(monkeypatch):
    """Behavioural half: with no override, the resolver the script calls yields SIP."""
    from sibyl.domains.equities.data.price_fetcher import resolve_price_feed

    monkeypatch.delenv(PRICE_FEED_ENV_VAR, raising=False)
    assert resolve_price_feed() == FEED_CONSOLIDATED


def test_an_operator_can_still_deliberately_downgrade(monkeypatch):
    """The escape hatch must survive — a lapsed SIP entitlement needs a way out."""
    from sibyl.domains.equities.data.price_fetcher import resolve_price_feed

    monkeypatch.setenv(PRICE_FEED_ENV_VAR, FEED_IEX_SINGLE_EXCHANGE)
    assert resolve_price_feed() == FEED_IEX_SINGLE_EXCHANGE


def test_the_script_still_compiles():
    """Cheap guard: the edits above are in a module nothing imports, so a syntax
    error would otherwise surface only when someone runs a multi-hour ingest."""
    spec = importlib.util.spec_from_file_location("_ingest_alpaca_prices", _SCRIPT)
    assert spec is not None and spec.loader is not None
    compile(_source(), str(_SCRIPT), "exec")


@pytest.mark.parametrize("literal", ['feed": "iex', "feed='iex'", 'feed="iex"'])
def test_no_iex_literal_anywhere_in_the_request_path(literal):
    assert literal not in _source()


def test_the_parquet_write_is_atomic():
    """Live paper-equities services read this store WHILE a re-ingest runs.

    `df.to_parquet(path)` truncates the destination before it finishes writing, so
    a crash, an OOM, or a reader arriving mid-write sees a partial file rather than
    either the old one or the new one. A same-directory temp + `os.replace` makes
    the swap a single rename.

    This matters specifically because the remediation is a 899-ticker rewrite of the
    trainer's source of truth, executed against a running fleet.
    """
    src = _source()
    assert "os.replace(" in src, "the parquet swap must be a rename, not a truncating write"
    assert ".tmp-" in src, "write to a same-directory temp so the rename stays atomic"
    # ...and the direct write must be gone from the destination path.
    assert "df.to_parquet(path" not in src


def test_the_startup_log_names_the_feed_it_actually_uses():
    """A log line asserting the wrong feed is how this defect stayed invisible.

    The banner said "from Alpaca IEX" for as long as the request said `"feed":
    "iex"` — and would have kept saying it after the fix, which is worse: an
    operator reading the journal would have had positive confirmation of the wrong
    thing.
    """
    src = _source()
    assert "from Alpaca IEX" not in src
    assert "feed=%s" in src and "basis=%s" in src


def test_credentials_come_from_the_canonical_factory():
    """It read `APCA_API_KEY_ID`/`APCA_API_SECRET_KEY` — names that exist NOWHERE in
    this deployment. `.env` and `/etc/sibyl/env` both carry `ALPACA_API_KEY`/
    `ALPACA_API_SECRET`, which is what `AlpacaAuth.from_env()` and every live service
    use. So the script exited at its own guard having done nothing, printing a
    message naming variables no one had ever set: operational-looking and inert.

    Four sibling scripts still read the APCA_* names (ingest_alpaca_etfs.py,
    audits/paper_trading_audit.py, ingestion/exchange_adapters/alpaca_lob.py,
    monitoring/portal_routes.py) — reported, not fixed here.
    """
    src = _source()
    # Assert on the READ, not on any mention — the comment above the fix names the
    # old variables deliberately, and a bare substring check would forbid recording
    # why the change exists.
    for name in ("APCA_API_KEY_ID", "APCA_API_SECRET_KEY"):
        assert f'environ.get("{name}"' not in src, f"{name} is being read again"
        assert f'environ["{name}"]' not in src, f"{name} is being read again"
    assert "AlpacaAuth.from_env()" in src


def test_the_end_date_is_not_today():
    """SIP is entitlement-gated on RECENCY, and the failure is silent-by-default.

    `end=today` returns 403 "subscription does not permit querying recent SIP data"
    for EVERY ticker. The script catches per-ticker and continues, so such a run
    walks all 899 tickers, writes nothing, and exits reporting completion — it looks
    like a successful ingest and is a no-op. Measured 2026-08-02: T-0 fails, T-1..T-7
    succeed with the full 1,653-bar history.
    """
    src = _source()
    assert "timedelta(days=1)" in src, "END_DATE must back off from today for SIP"
    assert "END_DATE = datetime.now(UTC).date().isoformat()" not in src


def test_no_iex_fallback_for_the_recent_tail():
    """Filling the SIP-gated tail from IEX would put two volume bases in one column
    — the exact defect the re-ingest exists to remove. A one-day gap is the honest
    cost."""
    src = _source()
    body = src.split("END_DATE")[1][:600]
    assert "iex" not in body.lower()


# ── the SIBLING ingester writes the SAME directory ───────────────────────────
#
# `ingest_alpaca_etfs.py` writes `data/equities/prices/` too — SPY/QQQ/GLD/TLT/AGG
# plus the 11 sector SPDRs. The SIP re-ingest could not fix those 16 files because
# they are not in the equity universe the price ingester iterates, so they sat in a
# repaired store still holding single-exchange volume.
#
# They surfaced only because the new `volume_basis` column was ABSENT from exactly
# those files. That is the column earning its keep on its first run: a mixed-basis
# store announced itself instead of waiting to be inferred from a seam.

_ETF_SCRIPT = _SCRIPT.parent / "ingest_alpaca_etfs.py"


def _etf_source() -> str:
    return _ETF_SCRIPT.read_text()


def test_the_etf_ingester_exists():
    assert _ETF_SCRIPT.is_file(), _ETF_SCRIPT


def test_the_etf_ingester_shares_the_price_store():
    """If it ever stops writing the same directory this coupling test is moot —
    and so is the mixed-basis hazard it guards."""
    assert 'DATA_DIR = "data/equities/prices"' in _etf_source()


def test_the_etf_ingester_does_not_hardcode_the_feed():
    src = _etf_source()
    assert '"feed": "iex"' not in src
    assert '"feed": feed' in src
    assert "resolve_price_feed()" in src


def test_the_etf_ingester_stamps_the_basis():
    src = _etf_source()
    assert '"volume_basis": basis' in src
    assert "volume_basis" in src.split("columns=")[1][:200]


def test_the_etf_ingester_writes_atomically():
    src = _etf_source()
    assert "os.replace(" in src
    assert "df.to_parquet(path" not in src


# ── the sibling's properties were guarded ONE-WAY ────────────────────────────
#
# The three tests below existed for `ingest_alpaca_prices.py` only, so when the ETF
# script was moved onto the same resolver it inherited the feed switch WITHOUT the
# two preconditions that make the feed switch safe. Both defects were live in the
# merge candidate and neither was caught, because every guard named one file.
#
# The lesson this PR keeps re-learning: a test guards what it NAMES. Coupling two
# scripts to one resolver couples them to one set of preconditions too.


def test_the_etf_ingester_does_not_default_its_end_date_to_today():
    """SIP is entitlement-gated on RECENCY, and this script now resolves SIP.

    `--end` defaulted to today UTC, which was harmless while the request was
    hardcoded to IEX. Switching the feed turned a fine default into a guaranteed
    total failure: every ticker 403s, the per-ticker handler swallows it, and the
    run walks all 16 ETFs writing nothing. Neither change is wrong alone — the
    defect lives in the COUPLING, which is why it needs its own test.
    """
    src = _etf_source()
    assert "timedelta(days=1)" in src, "ETF --end must back off from today for SIP"
    assert "default=today_utc" not in src, "the ETF end date defaults to today again"


def test_the_etf_startup_log_names_the_feed_it_actually_uses():
    """The banner said "from Alpaca IEX" while the request resolved SIP.

    That is worse than no banner: an operator reading the journal gets positive
    confirmation of the wrong thing. The identical assertion has guarded the sibling
    script since the first round of this PR — it simply never named this file.

    Asserted on STRING LITERALS via AST, not on any mention. Written as a bare
    substring check first, and it went red against the COMMENT that quotes the old
    banner to explain the fix — the third time in this PR that a test forbade
    recording why a change exists. A test must name the USE, not the word.
    """
    import ast

    literals = [
        n.value
        for n in ast.walk(ast.parse(_etf_source()))
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    ]
    offenders = [s for s in literals if "Alpaca IEX" in s]
    assert not offenders, f"a log/doc string still asserts the IEX feed: {offenders}"
    src = _etf_source()
    assert "feed=%s" in src and "basis=%s" in src


def test_the_etf_banner_cannot_name_an_unresolved_feed():
    """Ordering, not text: the banner interpolates `feed`/`basis`, so resolution must
    happen ABOVE it or the line raises NameError. Wrote it the wrong way round first
    — the script is a `__main__` module nothing imports, so only a real multi-minute
    ingest would have surfaced it."""
    src = _etf_source()
    assert "feed = resolve_price_feed()" in src
    assert src.index("feed = resolve_price_feed()") < src.index(
        '"Ingesting %d ETF tickers from Alpaca feed=%s'
    ), "the banner reads `feed` before it is assigned"


def test_the_etf_script_still_compiles():
    """Same cheap guard the sibling has: these edits live in a module nothing
    imports, so a NameError or syntax error would otherwise surface only mid-ingest."""
    compile(_etf_source(), str(_ETF_SCRIPT), "exec")


# ── panel-review round 2 ─────────────────────────────────────────────────────


def test_the_feed_is_resolved_once_per_run_not_per_ticker():
    """Per-ticker resolution re-read the env on every one of 439 calls, so a mid-run
    change would split the store across two volume bases — and the startup banner,
    resolved separately, would still have named only the first. One resolution
    guarantees the banner describes the data."""
    src = _source()
    assert "feed: str," in src and "basis: str," in src, "fetch_bars must be given the feed"
    body = src[src.index("async def fetch_bars") : src.index("async def main")]
    assert "resolve_price_feed()" not in body, "resolution must not happen per ticker"


def test_orphaned_temp_files_are_swept_at_start():
    """The write path's `finally` covers an exception; it cannot cover a SIGKILL
    between `to_parquet` and `os.replace`, and nothing else ever removes those."""
    for src in (_source(), _etf_source()):
        assert '"*.parquet.tmp-*"' in src


def test_something_actually_CONSUMES_the_volume_basis_column():
    """A column nobody reads records drift without anyone noticing.

    This is the same "written but never read" trap the ledger's `quote_observed_at`
    fell into — stamped into metadata that was never persisted. A panel leg asked
    the right question: what CHECKS this? `_report_store_basis` is the answer.
    """
    src = _source()
    assert "def _report_store_basis(" in src
    # NOT a substring count. `src.count("_report_store_basis()")` matches the `def`
    # line itself, so the original version of this assertion passed even with the
    # CALL deleted — a mutation proved it. Assert the call is in `main`, and
    # exercise the function for real in TestStoreBasisReportBehaviour below.
    main_body = src[src.index("async def main(") :]
    assert "_report_store_basis()" in main_body, "main must actually call it"


def test_the_comment_no_longer_claims_899_tickers():
    """The universe is 439; 899 was the FILE count (it includes .lock files). A wrong
    number in a comment has caused two bad fixes in this codebase already."""
    src = _source()
    assert "walks all 899 tickers" not in src


class TestShadowContractIntrospection:
    """B2/B3 from the second panel pass."""

    def _check(self, forecaster, caplog, level=logging.WARNING):
        from sibyl.execution.live_trader import LiveTrader

        lt = LiveTrader.__new__(LiveTrader)
        with caplog.at_level(level):
            lt._assert_shadow_ladder_contract(forecaster)
        self.last_verdict = lt._shadow_contract_error
        return [r.getMessage() for r in caplog.records]

    def test_positional_only_params_are_reported_as_broken(self, caplog):
        """`(self, event_ticker, snapshot, quotes, /)` HAS both names, so a bare
        membership test certifies it — and then every keyword call raises. The call
        site passes both by keyword, so positional-only is as broken as absent."""

        class _PosOnly:
            def record_event_ladder(self, event_ticker, snapshot=None, quotes=None, /):
                return 0

        msgs = self._check(_PosOnly(), caplog, logging.ERROR)
        assert any("POSITIONAL-ONLY" in m for m in msgs)

    def test_kwargs_collaborator_is_still_checked_per_parameter(self, caplog):
        """An earlier revision returned early on `**kwargs` and therefore checked
        NOTHING. It must warn per missing parameter and keep going."""

        class _Kwargs:
            def record_event_ladder(self, event_ticker, **kwargs):
                return 0

        msgs = self._check(_Kwargs(), caplog)
        assert sum("absorbs it via **kwargs" in m for m in msgs) == 2, (
            "both `snapshot` and `quotes` must be reported, not just the first"
        )

    def test_a_mock_is_marked_UNVERIFIED_not_healthy(self, caplog):
        """The panel's blocking finding: skipping is right, labelling it "" is not.

        "" means "parameters walked, all callable" — a CLAIM. A skip has no grounds
        to make it, and a test asserting `shadow_contract_error == ""` as a health
        gate would then pass against a double that verified nothing. That is the
        "manufactured confidence" the skip exists to avoid, reintroduced by the
        diagnostic itself.
        """
        from unittest.mock import MagicMock

        self._check(MagicMock(), caplog)
        assert self.last_verdict is not None
        assert self.last_verdict.startswith("unverified:")
        assert self.last_verdict != ""

    def test_an_unintrospectable_callable_is_also_UNVERIFIED(self, caplog):
        """Same argument for the unintrospectable path — it also returned "" before.

        NB: `len` does NOT work as the double here. `inspect.signature(len)` succeeds
        on modern CPython, so the first draft of this test walked the parameters and
        reported "quotes not accepted" instead of exercising the path at all — the
        test caught my wrong assumption about builtins. A bad `__signature__` is a
        reliable way to make `inspect.signature` raise.
        """

        def _m(self, event_ticker, snapshot=None, quotes=None):
            return 0

        _m.__signature__ = "not a Signature object"

        class _Unintrospectable:
            record_event_ladder = _m

        self._check(_Unintrospectable(), caplog)
        assert self.last_verdict is not None and self.last_verdict.startswith("unverified:")

    def test_an_async_collaborator_is_caught(self, caplog):
        """`async def` passes every signature check and then returns an unawaited
        coroutine on every call — nothing raises, the catch-all never fires, and the
        shadow records nothing. Exactly the silent outage this check exists for,
        sailing straight through it. The identical mistake was made in this codebase
        earlier the same day (a sync wrapper around an async test)."""

        class _Async:
            async def record_event_ladder(self, event_ticker, snapshot=None, quotes=None):
                return 0

        msgs = self._check(_Async(), caplog, logging.ERROR)
        assert any("async def" in m for m in msgs)
        assert self.last_verdict and "async" in self.last_verdict

    def test_two_broken_parameters_BOTH_survive_in_the_verdict(self, caplog):
        """Last-write-wins lost the first reason — and worse, a later WARNING could
        overwrite an earlier ERROR and silently downgrade the recorded severity."""

        class _BothPositional:
            def record_event_ladder(self, event_ticker, snapshot=None, quotes=None, /):
                return 0

        self._check(_BothPositional(), caplog, logging.ERROR)
        assert "snapshot" in self.last_verdict and "quotes" in self.last_verdict

    def test_detaching_the_shadow_clears_the_verdict(self, caplog):
        """A book that attached a healthy shadow and then detached kept reporting ""
        — asserting a healthy contract for a leg that no longer exists."""
        from sibyl.execution.live_trader import LiveTrader

        class _Good:
            def record_event_ladder(self, event_ticker, snapshot=None, quotes=None):
                return 0

        lt = LiveTrader.__new__(LiveTrader)
        lt._strategy = object()
        lt.set_shadow_forecaster(_Good())
        assert lt._shadow_contract_error == ""
        lt.set_shadow_forecaster(None)
        assert lt._shadow_contract_error is None

    def test_a_correct_collaborator_is_silent(self, caplog):
        class _Good:
            def record_event_ladder(self, event_ticker, snapshot=None, quotes=None):
                return 0

        assert self._check(_Good(), caplog) == []
        assert self.last_verdict == "", "a healthy contract must record an empty verdict"

    def test_the_verdict_is_RECORDED_not_only_logged(self, caplog):
        """The panel's actual advice was "keep no-raise AND add a flag/probe, don't
        rely on the log alone". An ERROR into journald has no consumer; `get_stats()`
        does. This is the half I under-adopted on the first pass."""

        class _Broken:
            def record_event_ladder(self, event_ticker, snapshot=None):
                return 0

        self._check(_Broken(), caplog, logging.ERROR)
        assert self.last_verdict and "quotes" in self.last_verdict


def _load_ingest_module(tmp_dir):
    """Import the __main__-style script as a module with DATA_DIR redirected."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("_ingest_under_test", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.DATA_DIR = str(tmp_dir)
    return mod


def _write(tmp_dir, name, basis):
    import pandas as pd

    df = pd.DataFrame({"date": [1, 2], "volume": [1.0, 2.0]})
    if basis is not None:
        df["volume_basis"] = basis
    df.to_parquet(tmp_dir / f"{name}.parquet", index=False)


class TestStoreBasisReportBehaviour:
    """The BEHAVIOUR of the volume_basis consumer, not its source text.

    Two mutations — deleting the call, and neutering the mixed-basis branch —
    survived a source-only suite. Writing a source assertion to prove "something
    consumes this column" is the same trap the column exists to close, one level up.
    """

    def test_a_single_basis_store_reports_consistent(self, tmp_path, caplog):
        mod = _load_ingest_module(tmp_path)
        _write(tmp_path, "AAA", "consolidated")
        _write(tmp_path, "BBB", "consolidated")
        with caplog.at_level(logging.INFO):
            mod._report_store_basis()
        msgs = [r.getMessage() for r in caplog.records]
        assert any("single basis" in m for m in msgs)
        assert not any("MIXES" in m for m in msgs)

    def test_a_MIXED_basis_store_is_reported_as_an_error(self, tmp_path, caplog):
        mod = _load_ingest_module(tmp_path)
        _write(tmp_path, "AAA", "consolidated")
        _write(tmp_path, "BBB", "single_exchange_iex")
        with caplog.at_level(logging.ERROR):
            mod._report_store_basis()
        errs = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
        assert errs and "STORE MIXES VOLUME BASES" in errs[0]

    def test_a_file_MISSING_the_column_is_reported(self, tmp_path, caplog):
        """Exactly how the 16 ETF files surfaced: absent column, not a wrong value."""
        mod = _load_ingest_module(tmp_path)
        _write(tmp_path, "AAA", "consolidated")
        _write(tmp_path, "OLD", None)
        with caplog.at_level(logging.ERROR):
            mod._report_store_basis()
        errs = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
        assert errs and "no basis column" in errs[0]

    def test_the_report_never_raises_on_a_broken_store(self, tmp_path, caplog):
        """A diagnostic must not fail an ingest whose rows already landed."""
        mod = _load_ingest_module(tmp_path)
        (tmp_path / "GARBAGE.parquet").write_bytes(b"not a parquet file")
        with caplog.at_level(logging.ERROR):
            mod._report_store_basis()  # must not raise
