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
