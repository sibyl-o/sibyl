"""Tests for scripts/write_options_sleeve_returns.py.

Drives the pure ``run_once`` orchestration function directly with injected
ports (a fake ``snapshot_fn``, ``db=None``) — no network, no real DB. Covers
the happy path (one strategy, marked and scored) and the per-sleeve
fail-soft withhold-on-unmarkable path (checkpoint still saved, no NAV point
appended, no returns file written).
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

from write_options_sleeve_returns import run_once  # noqa: E402


def test_run_once_end_to_end(tmp_path):
    trade_log = tmp_path / "options_trades.jsonl"
    trade_log.write_text(
        json.dumps(
            {
                "timestamp": "2026-07-01T15:00:00+00:00",
                "request_id": "r1",
                "strategy": "covered_call",
                "underlying": "AAPL",
                "legs": [
                    {
                        "symbol": "AAPL270117C00230000",
                        "side": "sell",
                        "qty": 1,
                        "limit_price_cents": 450,
                    }
                ],
                "status": "filled",
                "fill_price_cents": 450,
                "filled_quantity": 1,
                "order_id": "o1",
                "error": None,
            }
        )
        + "\n"
    )

    class _Snap:
        bid_price, ask_price, last_price = 4.40, 4.60, 4.50

    async def fake_snapshots(symbols):
        return {s: _Snap() for s in symbols}

    summary = asyncio.run(
        run_once(
            trade_log=trade_log,
            sleeves_dir=tmp_path / "sleeves",
            out_dir=tmp_path / "returns",
            state_path=str(tmp_path / "state.json"),
            as_of="2026-07-01",
            snapshot_fn=fake_snapshots,
            db=None,
        )
    )
    assert summary["sleeves_processed"] == ["covered_call"]
    assert (tmp_path / "sleeves" / "options_covered_call.json").exists()

    from sibyl.execution.strategy_cost_presets import cost_model_for

    hist = (tmp_path / "sleeves" / "history_covered_call.jsonl").read_text()
    cost = cost_model_for("spy_option", price_cents=450).per_side_cost_cents(450) * 1 * 100
    # 45_000 credit − cost debit − 45_000 marked short (Phase-5 W1-A: net-of-cost)
    assert json.loads(hist)["nav_cents"] == 1_000_000 - cost


def test_run_once_withholds_on_unmarkable(tmp_path):
    trade_log = tmp_path / "options_trades.jsonl"
    trade_log.write_text(
        json.dumps(
            {
                "timestamp": "2026-07-01T15:00:00+00:00",
                "request_id": "r1",
                "strategy": "csp",
                "underlying": "AAPL",
                "legs": [
                    {
                        "symbol": "AAPL270117P00200000",
                        "side": "sell",
                        "qty": 1,
                        "limit_price_cents": 300,
                    }
                ],
                "status": "filled",
                "fill_price_cents": 300,
                "filled_quantity": 1,
                "order_id": "o1",
                "error": None,
            }
        )
        + "\n"
    )

    async def no_quotes(symbols):
        return {}

    summary = asyncio.run(
        run_once(
            trade_log=trade_log,
            sleeves_dir=tmp_path / "sleeves",
            out_dir=tmp_path / "returns",
            state_path=str(tmp_path / "state.json"),
            as_of="2026-07-01",
            snapshot_fn=no_quotes,
            db=None,
        )
    )
    assert summary["sleeves_withheld"] == ["csp"]
    # checkpoint still saved (replay is not lost); NO nav point appended
    assert (tmp_path / "sleeves" / "options_csp.json").exists()
    assert not (tmp_path / "sleeves" / "history_csp.jsonl").exists()


def test_run_once_per_sleeve_mark_error_is_withheld_not_fatal(tmp_path):
    """A transient (non-SleeveMarkUnavailable) mark error must withhold only the
    failing sleeve's point, not abort the whole oneshot — the other sleeve's
    quotes are available and must still be processed and scored.
    """
    trade_log = tmp_path / "options_trades.jsonl"
    trade_log.write_text(
        "\n".join(
            json.dumps(entry)
            for entry in [
                {
                    "timestamp": "2026-07-01T15:00:00+00:00",
                    "request_id": "r1",
                    "strategy": "flaky",
                    "underlying": "TSLA",
                    "legs": [
                        {
                            "symbol": "TSLA270117P00200000",
                            "side": "sell",
                            "qty": 1,
                            "limit_price_cents": 300,
                        }
                    ],
                    "status": "filled",
                    "fill_price_cents": 300,
                    "filled_quantity": 1,
                    "order_id": "o1",
                    "error": None,
                },
                {
                    "timestamp": "2026-07-01T15:00:00+00:00",
                    "request_id": "r2",
                    "strategy": "covered_call",
                    "underlying": "AAPL",
                    "legs": [
                        {
                            "symbol": "AAPL270117C00230000",
                            "side": "sell",
                            "qty": 1,
                            "limit_price_cents": 450,
                        }
                    ],
                    "status": "filled",
                    "fill_price_cents": 450,
                    "filled_quantity": 1,
                    "order_id": "o2",
                    "error": None,
                },
            ]
        )
        + "\n"
    )

    class _Snap:
        bid_price, ask_price, last_price = 4.40, 4.60, 4.50

    async def flaky_snapshots(symbols):
        if any(s.startswith("TSLA") for s in symbols):
            raise RuntimeError("boom")
        return {s: _Snap() for s in symbols}

    summary = asyncio.run(
        run_once(
            trade_log=trade_log,
            sleeves_dir=tmp_path / "sleeves",
            out_dir=tmp_path / "returns",
            state_path=str(tmp_path / "state.json"),
            as_of="2026-07-01",
            snapshot_fn=flaky_snapshots,
            db=None,
        )
    )
    assert summary["sleeves_withheld"] == ["flaky"]
    assert summary["sleeves_processed"] == ["covered_call"]
    # both checkpoints survive (replay is not lost for either sleeve)
    assert (tmp_path / "sleeves" / "options_flaky.json").exists()
    assert (tmp_path / "sleeves" / "options_covered_call.json").exists()


def test_run_once_n_trials_is_full_ledger_family_size(tmp_path, monkeypatch):
    """n_trials must be the FAMILY size (every sleeve in the ledger), not the
    subset that scored today — a sleeve withheld today for a marking failure
    must not shrink the multiple-testing penalty for a sleeve that DID mark.
    """
    trade_log = tmp_path / "options_trades.jsonl"
    trade_log.write_text(
        "\n".join(
            json.dumps(entry)
            for entry in [
                {
                    "timestamp": "2026-07-01T15:00:00+00:00",
                    "request_id": "r1",
                    "strategy": "flaky",
                    "underlying": "TSLA",
                    "legs": [
                        {
                            "symbol": "TSLA270117P00200000",
                            "side": "sell",
                            "qty": 1,
                            "limit_price_cents": 300,
                        }
                    ],
                    "status": "filled",
                    "fill_price_cents": 300,
                    "filled_quantity": 1,
                    "order_id": "o1",
                    "error": None,
                },
                {
                    "timestamp": "2026-07-01T15:00:00+00:00",
                    "request_id": "r2",
                    "strategy": "covered_call",
                    "underlying": "AAPL",
                    "legs": [
                        {
                            "symbol": "AAPL270117C00230000",
                            "side": "sell",
                            "qty": 1,
                            "limit_price_cents": 450,
                        }
                    ],
                    "status": "filled",
                    "fill_price_cents": 450,
                    "filled_quantity": 1,
                    "order_id": "o2",
                    "error": None,
                },
            ]
        )
        + "\n"
    )

    class _Snap:
        bid_price, ask_price, last_price = 4.40, 4.60, 4.50

    async def flaky_snapshots(symbols):
        if any(s.startswith("TSLA") for s in symbols):
            raise RuntimeError("boom")
        return {s: _Snap() for s in symbols}

    import write_options_sleeve_returns as wosr

    captured: dict[str, int] = {}
    real_score_sleeve = wosr.score_sleeve

    def spy_score_sleeve(tournament, *, strategy, returns_path, as_of, n_trials):
        captured["n_trials"] = n_trials
        return real_score_sleeve(
            tournament,
            strategy=strategy,
            returns_path=returns_path,
            as_of=as_of,
            n_trials=n_trials,
        )

    monkeypatch.setattr(wosr, "score_sleeve", spy_score_sleeve)

    kwargs = dict(
        trade_log=trade_log,
        sleeves_dir=tmp_path / "sleeves",
        out_dir=tmp_path / "returns",
        state_path=str(tmp_path / "state.json"),
        snapshot_fn=flaky_snapshots,
        db=None,
    )
    # Day 1: covered_call marks + appends its first history point (no return
    # yet — needs a second point); flaky is withheld (unmarkable).
    asyncio.run(run_once(as_of="2026-07-01", **kwargs))
    # Day 2 (next business day): covered_call now has 2 points -> a return is
    # written -> `scored` == [covered_call] (length 1). But the ledger holds
    # BOTH sleeves (flaky is still there, just withheld again) -> family size 2.
    summary = asyncio.run(run_once(as_of="2026-07-02", **kwargs))

    assert summary["sleeves_withheld"] == ["flaky"]
    assert summary["sleeves_processed"] == ["covered_call"]
    assert summary["rounds_scored"] == 1
    assert captured["n_trials"] == 2  # NOT 1 (len(scored)) — the full ledger family


def test_family_size_floor_raises_but_never_lowers_n_trials(tmp_path, monkeypatch):
    """The DOMAIN-scoped manifest family (11 = 10 OCaml arms + vrp_harvest_paper)
    can only RAISE the PSR deflation above the observed ledger count, never
    lower it — conservative direction."""

    async def _no_quotes(symbols):
        return {}

    import write_options_sleeve_returns as wosr

    captured: dict[str, int] = {}
    real_score_sleeve = wosr.score_sleeve

    def spy_score_sleeve(tournament, *, strategy, returns_path, as_of, n_trials):
        captured["n_trials"] = n_trials
        return real_score_sleeve(
            tournament,
            strategy=strategy,
            returns_path=returns_path,
            as_of=as_of,
            n_trials=n_trials,
        )

    monkeypatch.setattr(wosr, "score_sleeve", spy_score_sleeve)

    kwargs = dict(
        trade_log=tmp_path / "options_trades.jsonl",  # absent -> no trades
        sleeves_dir=tmp_path / "sleeves",
        out_dir=tmp_path / "returns",
        state_path=str(tmp_path / "state.json"),
        snapshot_fn=_no_quotes,
        db=None,
        pre_registered=["dispersion", "butterfly"],
    )
    # Two days so the 2-point NAV history yields a return -> score_sleeve runs.
    asyncio.run(run_once(as_of="2026-07-06", family_size=11, **kwargs))
    asyncio.run(run_once(as_of="2026-07-07", family_size=11, **kwargs))
    assert captured["n_trials"] == 11  # manifest family RAISES above the 2-sleeve ledger

    asyncio.run(run_once(as_of="2026-07-08", family_size=1, **kwargs))
    assert captured["n_trials"] == 2  # NEVER lowered below the observed ledger count


def test_pre_registered_sleeves_accrue_before_first_trade(tmp_path):
    """A manifest-active arm with NO trades still produces an isolated series
    and joins the PSR family (n_trials covers pre-registered hypotheses)."""

    async def _no_quotes(symbols):
        return {}

    summary = asyncio.run(
        run_once(
            trade_log=tmp_path / "options_trades.jsonl",  # absent -> no trades
            sleeves_dir=tmp_path / "sleeves",
            out_dir=tmp_path / "returns",
            state_path=str(tmp_path / "state.json"),
            as_of="2026-07-07",
            snapshot_fn=_no_quotes,
            db=None,
            pre_registered=["dispersion", "butterfly"],
        )
    )
    assert sorted(summary["sleeves_processed"]) == ["butterfly", "dispersion"]
    # Day-one NAV point at the $10k base, per sleeve.
    hist = (tmp_path / "sleeves" / "history_dispersion.jsonl").read_text().strip()
    assert json.loads(hist) == {"date": "2026-07-07", "nav_cents": 1_000_000}
    # Returns file exists (empty on day one: needs two NAV points).
    assert (tmp_path / "returns" / "ocaml_dispersion.jsonl").exists()


def test_pre_registered_none_preserves_old_behavior(tmp_path):
    async def _no_quotes(symbols):
        return {}

    summary = asyncio.run(
        run_once(
            trade_log=tmp_path / "options_trades.jsonl",
            sleeves_dir=tmp_path / "sleeves",
            out_dir=tmp_path / "returns",
            state_path=str(tmp_path / "state.json"),
            as_of="2026-07-07",
            snapshot_fn=_no_quotes,
            db=None,
        )
    )
    assert summary["sleeves_processed"] == []


def test_run_once_threads_global_dsr_into_persist(tmp_path, monkeypatch):
    """run_once computes the GLOBAL-counter DSR per scored sleeve and forwards it
    to persist_sleeve_point (dsr=None fail-soft is global_deflated_sharpe's own
    contract, unit-tested in tests/unit/research/test_strategy_tournament.py)."""
    import write_options_sleeve_returns as wosr

    async def _no_quotes(symbols):
        return {}

    monkeypatch.setattr(wosr, "global_deflated_sharpe", lambda **kw: 0.37)
    captured: dict[str, object] = {}

    def spy_persist(db, **kw):
        captured.update(kw)
        return None  # refusal is fine — we only assert the forwarded kwarg

    monkeypatch.setattr(wosr, "persist_sleeve_point", spy_persist)

    kwargs = dict(
        trade_log=tmp_path / "options_trades.jsonl",  # absent -> no trades
        sleeves_dir=tmp_path / "sleeves",
        out_dir=tmp_path / "returns",
        state_path=str(tmp_path / "state.json"),
        snapshot_fn=_no_quotes,
        db=object(),  # non-None so the persist branch runs; spy intercepts first
        pre_registered=["dispersion"],
        data_root=tmp_path / "data",
    )
    # score_round_for_strategy_pnl needs >=2 daily returns to compute a PSR
    # (per_period_sharpe needs 2 points); 3 NAV marks -> 2 returns -> a round.
    asyncio.run(run_once(as_of="2026-07-01", **kwargs))
    asyncio.run(run_once(as_of="2026-07-02", **kwargs))
    asyncio.run(run_once(as_of="2026-07-03", **kwargs))
    assert captured.get("dsr") == 0.37
