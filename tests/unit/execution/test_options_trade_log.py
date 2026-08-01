"""Round-trip tests for the shared options trade-log writer (+ Phase-5 W1-C NBBO fields)."""

import json

from sibyl.execution.options_trade_log import append_trade_log_entry
from sibyl.trading.sleeves.options_sleeve import OptionsSleeveLedger, load_trade_log

_LEGS = [{"symbol": "SPY260821P00450000", "side": "sell", "qty": 2, "limit_price_cents": 185}]


def _append(path, **kw):
    append_trade_log_entry(
        path,
        request_id="r1",
        strategy="vrp_harvest",
        underlying="SPY",
        legs=_LEGS,
        status="filled",
        fill_price_cents=185,
        filled_quantity=2,
        order_id="o1",
        **kw,
    )


def test_quote_fields_default_null(tmp_path):
    p = tmp_path / "t.jsonl"
    _append(p)
    e = json.loads(p.read_text())
    assert e["bid_cents"] is None
    assert e["ask_cents"] is None
    assert e["quote_ts"] is None


def test_quote_fields_round_trip(tmp_path):
    p = tmp_path / "t.jsonl"
    _append(p, bid_cents=180, ask_cents=190, quote_ts="2026-07-08T15:30:00.000000Z")
    e = json.loads(p.read_text())
    assert e["bid_cents"] == 180
    assert e["ask_cents"] == 190
    assert e["quote_ts"] == "2026-07-08T15:30:00.000000Z"


def test_ledger_replay_tolerates_quote_fields(tmp_path):
    # The sleeve replay reads via dict.get and must IGNORE the new keys.
    p = tmp_path / "t.jsonl"
    _append(p, bid_cents=180, ask_cents=190, quote_ts="2026-07-08T15:30:00.000000Z")
    states = OptionsSleeveLedger().replay(load_trade_log(p))
    assert states["vrp_harvest"].positions == {"SPY260821P00450000": -2}


def test_ledger_replay_tolerates_absent_quote_fields(tmp_path):
    # Pre-W1-C lines (no quote keys at all) keep replaying byte-identically.
    p = tmp_path / "t.jsonl"
    _append(p)
    entry = json.loads(p.read_text())
    for k in ("bid_cents", "ask_cents", "quote_ts"):
        entry.pop(k)
    p.write_text(json.dumps(entry) + "\n")
    states = OptionsSleeveLedger().replay(load_trade_log(p))
    assert states["vrp_harvest"].positions == {"SPY260821P00450000": -2}


def test_entry_carries_build_sha(tmp_path, monkeypatch):
    """The line records WHICH BUILD wrote it (2026-07-31).

    This file is the only genuinely append-only link in the causal chain
    feeding the 2026-08-19 look, and the daemons above it are Restart=always —
    6 unattended restarts fired in the week of 2026-07-27 alone. Provenance
    that lives only in a deploy log cannot survive that; it has to be in the
    row.
    """
    monkeypatch.setenv("SIBYL_BUILD_SHA", "deadbeefcafe")
    p = tmp_path / "t.jsonl"
    _append(p)
    assert json.loads(p.read_text())["build_sha"] == "deadbeefcafe"


def test_build_sha_is_null_not_fabricated_when_unknown(tmp_path, monkeypatch):
    """Null = honestly unknown. A guessed sha silently corrupts the audit
    trail the field exists to provide, which is worse than no field."""
    import sibyl.build as build_mod

    monkeypatch.delenv("SIBYL_BUILD_SHA", raising=False)
    monkeypatch.setattr(build_mod, "_from_stamp", lambda: None)
    monkeypatch.setattr(build_mod, "_from_git", lambda: None)
    p = tmp_path / "t.jsonl"
    _append(p)
    assert json.loads(p.read_text())["build_sha"] is None


def test_ledger_replay_tolerates_build_sha(tmp_path, monkeypatch):
    """Same contract as the W1-C quote fields above: additive metadata only,
    accounting untouched. This is what keeps the addition compatible with the
    pre-registration's booking freeze."""
    monkeypatch.setenv("SIBYL_BUILD_SHA", "deadbeefcafe")
    p = tmp_path / "t.jsonl"
    _append(p)
    states = OptionsSleeveLedger().replay(load_trade_log(p))
    assert states["vrp_harvest"].positions == {"SPY260821P00450000": -2}


def test_a_provenance_failure_cannot_throw_into_the_order_path(tmp_path, monkeypatch, caplog):
    """PR review #2, as a behaviour rather than a specific cause.

    The provenance lookup used to be evaluated in the dict literal ABOVE the
    try, so anything it raised propagated into OptionsOrderProxy/FillTracker
    AFTER the order was placed and broker state had already moved. The
    docstring promised best-effort; the structure did not enforce it. Assert the
    boundary directly, so it survives whatever the lookup is made of later.
    """
    import sibyl.execution.options_trade_log as mod

    def _boom() -> str | None:
        raise AttributeError("'list' object has no attribute 'get'")

    monkeypatch.setattr(mod, "build_sha_pinned", _boom)
    path = tmp_path / "trades.jsonl"

    _append(path)  # must NOT raise

    assert "Trade log write FAILED" in caplog.text


def test_build_sha_is_exec_pinned_only(tmp_path, monkeypatch):
    """PR review #3. A stamp file describes the CHECKOUT, not this process, so
    a daemon still running the old build would start writing the new sha the
    moment a deploy rewrote it. Null is the honest answer for an unwired
    process — and it is exactly what the OCaml writer emits into this same
    file."""
    monkeypatch.delenv("SIBYL_BUILD_SHA", raising=False)
    import sibyl.build as build_mod

    monkeypatch.setattr(build_mod, "_from_stamp", lambda: "STAMP_SHA")
    monkeypatch.setattr(build_mod, "_from_git", lambda: "GIT_SHA")

    path = tmp_path / "trades.jsonl"
    _append(path)
    row = json.loads(path.read_text().splitlines()[0])
    assert row["build_sha"] is None, "the row resolved the checkout, not the process"
