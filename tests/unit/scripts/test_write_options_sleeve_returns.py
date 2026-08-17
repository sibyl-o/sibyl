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
from datetime import date
from pathlib import Path

import pytest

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
    assert summary["legs_mid_booked"] == 0
    assert summary["legs_limit_booked"] == 1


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
    _seed_trade_log(
        tmp_path / "options_trades.jsonl", ["dispersion"]
    )  # admit: the gate requires a producer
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


def test_pre_registered_sleeves_do_NOT_accrue_before_first_trade(tmp_path):
    """POLICY REVERSAL, 2026-08-17. Replaces
    ``test_pre_registered_sleeves_accrue_before_first_trade``, which asserted
    the opposite and was the codified form of the bug.

    The old policy — "a manifest-active arm with NO trades still produces an
    isolated series" — is exactly what generated 40 days of phantom evidence:
    9 of 11 arms accrued 29 rows each, every row the seeded capital base
    restated, while `sibyl-strat@` sat disabled with ZERO instances ever
    started. M2's ">=30 rows" counted them as if they were measurements.

    An arm that has never traded is UNMEASURED, not measured-as-flat. It is
    still seeded (so it can be admitted the day it trades) but it accrues
    nothing: no mark, no NAV point, no returns file, no score.
    """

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
    assert summary["sleeves_processed"] == [], summary
    assert not (tmp_path / "sleeves" / "history_dispersion.jsonl").exists()
    assert not (tmp_path / "returns" / "ocaml_dispersion.jsonl").exists()
    # The checkpoint IS still written, so replay survives and the arm starts
    # accruing the day it actually trades.
    assert (tmp_path / "sleeves").exists()


def test_an_arm_accrues_from_the_moment_it_has_traded(tmp_path):
    """The other half of the reversal: admission is a low bar, not a wall.

    One order — of any status — is enough. The gate refuses phantoms, not
    quiet-but-real producers.
    """

    async def _no_quotes(symbols):
        return {}

    _seed_trade_log(tmp_path / "options_trades.jsonl", ["dispersion"])
    summary = asyncio.run(
        run_once(
            trade_log=tmp_path / "options_trades.jsonl",
            sleeves_dir=tmp_path / "sleeves",
            out_dir=tmp_path / "returns",
            state_path=str(tmp_path / "state.json"),
            as_of="2026-07-07",
            snapshot_fn=_no_quotes,
            db=None,
            pre_registered=["dispersion", "butterfly"],
        )
    )
    assert summary["sleeves_processed"] == ["dispersion"], summary
    assert (tmp_path / "sleeves" / "history_dispersion.jsonl").exists()
    # butterfly never traded -> still refused, in the same run.
    assert not (tmp_path / "sleeves" / "history_butterfly.jsonl").exists()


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
    _seed_trade_log(
        tmp_path / "options_trades.jsonl", ["dispersion"]
    )  # admit: the gate requires a producer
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


def _seed_trade_log(path, strategies):
    """Give an arm ONE filled order so the admission gate lets it accrue.

    After 2026-08-17 a sleeve must have traded at least once before this writer
    will mark it or score it — an arm that never produced anything is unmeasured,
    not measured-as-flat. Tests that assert scoring behaviour therefore have to
    supply a producer, exactly as production now must.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {
            "timestamp": "2026-06-30T14:00:00Z",
            "request_id": f"seed-{s}",
            "strategy": s,
            "underlying": "AAPL",
            "status": "filled",
            "legs": [
                {
                    "symbol": "AAPL260731C00310000",
                    "side": "buy",
                    "qty": 1,
                    "filled_qty": 1,
                    "price_cents": 100,
                }
            ],
        }
        for s in strategies
    ]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def _write_series(path, dates_returns):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps({"date": d, "return": r}) for d, r in dates_returns) + "\n"
    )


def test_compute_control_1n_shared_dates_equal_weight(tmp_path):
    from write_options_sleeve_returns import compute_control_1n

    out_dir = tmp_path / "returns"
    _write_series(
        out_dir / "ocaml_a.jsonl",
        [("2026-07-01", 0.01), ("2026-07-02", 0.02), ("2026-07-03", 0.03)],
    )
    _write_series(
        out_dir / "ocaml_b.jsonl",
        [("2026-07-02", -0.02), ("2026-07-03", 0.01)],  # no 07-01 -> dropped from control
    )
    rows = compute_control_1n(out_dir, ["ocaml_a", "ocaml_b", "vrp_harvest_paper"])
    # vrp file absent -> fail-soft skipped; SHARED dates of a∩b only.
    assert [r["date"] for r in rows] == ["2026-07-02", "2026-07-03"]
    assert rows[0]["return"] == 0.0  # (0.02 + -0.02) / 2
    assert rows[1]["return"] == 0.02  # (0.03 + 0.01) / 2
    assert all(r["n_strategies"] == 2 for r in rows)
    on_disk = [json.loads(x) for x in (out_dir / "control_1n.jsonl").read_text().splitlines() if x]
    assert on_disk == rows


def test_compute_control_1n_no_series_writes_nothing(tmp_path):
    from write_options_sleeve_returns import compute_control_1n

    out_dir = tmp_path / "returns"
    out_dir.mkdir()
    assert compute_control_1n(out_dir, ["ocaml_a", "ocaml_b"]) == []
    assert not (out_dir / "control_1n.jsonl").exists()


class _CaptureDb:
    """Captures every execute; enough for persist_strategy_series_point."""

    def __init__(self):
        self.executed = []

    def execute(self, sql, params=None):
        self.executed.append((sql, params))


def test_run_once_persists_control_point_with_sim_suffix_and_no_trials(tmp_path):
    """control_1n gets a :sim PSR point once >=30 shared dates accrue, and the
    oneshot NEVER touches strategy_trials for it (excluded from n_trials)."""
    out_dir = tmp_path / "returns"
    dates = []
    from datetime import date, timedelta

    d = date(2026, 3, 2)  # a Monday
    while len(dates) < 31:
        if d.weekday() < 5:
            dates.append(d.isoformat())
        d += timedelta(days=1)
    _write_series(out_dir / "ocaml_a.jsonl", [(x, 0.001) for x in dates])
    _write_series(out_dir / "ocaml_b.jsonl", [(x, 0.003) for x in dates])

    async def _no_quotes(symbols):
        return {}

    db = _CaptureDb()
    summary = asyncio.run(
        run_once(
            trade_log=tmp_path / "options_trades.jsonl",  # absent -> no trades
            sleeves_dir=tmp_path / "sleeves",
            out_dir=out_dir,
            state_path=str(tmp_path / "state.json"),
            as_of=dates[-1],
            snapshot_fn=_no_quotes,
            db=db,
            control_stems=["ocaml_a", "ocaml_b"],
            data_root=tmp_path / "data",
        )
    )
    assert summary["control_points"] == 31
    control_inserts = [
        (sql, params)
        for sql, params in db.executed
        if params and str(params[0]).startswith("control_1n")
    ]
    assert len(control_inserts) == 1
    sql, params = control_inserts[0]
    assert "INSERT INTO model_performance_series" in sql
    assert params[0] == "control_1n:sim"  # the :sim discriminator IS the identity
    assert all("strategy_trials" not in sql for sql, _ in db.executed)  # never a trial


def test_pre_registered_injection_never_creates_a_control_sleeve(tmp_path):
    _seed_trade_log(
        tmp_path / "options_trades.jsonl", ["dispersion"]
    )  # admit: the gate requires a producer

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
            pre_registered=["dispersion", "control_1n"],  # hostile input — must be ignored
        )
    )
    assert summary["sleeves_processed"] == ["dispersion"]
    assert not (tmp_path / "sleeves" / "options_control_1n.json").exists()


def test_run_once_writes_paired_vs_control_artifact(tmp_path):
    out_dir = tmp_path / "returns"
    dates = []
    from datetime import date, timedelta

    d = date(2026, 3, 2)
    while len(dates) < 40:
        if d.weekday() < 5:
            dates.append(d.isoformat())
        d += timedelta(days=1)
    _write_series(out_dir / "ocaml_a.jsonl", [(x, 0.002) for x in dates])
    _write_series(out_dir / "ocaml_b.jsonl", [(x, -0.001) for x in dates[:10]])  # short arm

    async def _no_quotes(symbols):
        return {}

    asyncio.run(
        run_once(
            trade_log=tmp_path / "options_trades.jsonl",
            sleeves_dir=tmp_path / "sleeves",
            out_dir=out_dir,
            state_path=str(tmp_path / "state.json"),
            as_of=dates[-1],
            snapshot_fn=_no_quotes,
            db=None,
            control_stems=["ocaml_a", "ocaml_b"],
        )
    )
    artifact = json.loads((tmp_path / "paired_vs_control.json").read_text())
    assert artifact["control"] == "control_1n"
    a = artifact["strategies"]["ocaml_a"]
    # control exists only on the 10 SHARED dates -> both arms pair on 10 units
    assert a["n_obs"] == 10 and a["published"] is False  # 10 < 30 -> recorded, not published
    assert set(a) >= {"delta_mean", "ci_low", "ci_high", "p_value", "n_obs", "block_len"}
    assert "control_1n" not in artifact["strategies"]  # never paired against itself


# --- Task-4 review rider R2: control_1n exclusion-3 pin (self-reference guard) ---


def test_run_once_excludes_stale_control_1n_from_its_own_stems(tmp_path):
    """Hostile control_stems including 'control_1n' itself, with a stale
    control_1n.jsonl already on disk from a prior run — the recomputed
    control must be the mean of the OTHER series only, never self-referencing
    (run_once strips CONTROL_MODEL_ID from control_stems before computing)."""
    out_dir = tmp_path / "returns"
    _write_series(
        out_dir / "ocaml_a.jsonl",
        [("2026-07-01", 0.01), ("2026-07-02", 0.02)],
    )
    _write_series(
        out_dir / "ocaml_b.jsonl",
        [("2026-07-01", 0.03), ("2026-07-02", 0.04)],
    )
    # stale control_1n.jsonl from a prior run — wildly different values that
    # would corrupt the mean if the loop ever read itself back in.
    _write_series(
        out_dir / "control_1n.jsonl",
        [("2026-07-01", 99.0), ("2026-07-02", 99.0)],
    )

    async def _no_quotes(symbols):
        return {}

    asyncio.run(
        run_once(
            trade_log=tmp_path / "options_trades.jsonl",
            sleeves_dir=tmp_path / "sleeves",
            out_dir=out_dir,
            state_path=str(tmp_path / "state.json"),
            as_of="2026-07-02",
            snapshot_fn=_no_quotes,
            db=None,
            control_stems=["ocaml_a", "ocaml_b", "control_1n"],  # hostile: includes itself
        )
    )
    rows = [json.loads(x) for x in (out_dir / "control_1n.jsonl").read_text().splitlines() if x]
    assert rows[0]["return"] == 0.02  # (0.01 + 0.03) / 2 — NOT contaminated by the stale 99.0
    assert rows[1]["return"] == 0.03  # (0.02 + 0.04) / 2
    assert all(r["n_strategies"] == 2 for r in rows)


# --- Phase-5 W1-F: observe-only kill-criteria evaluator ---


def test_run_once_kill_evaluator_is_observe_only(tmp_path):
    """A blown-out sleeve gets a RECOMMENDATION (summary key + artifact + it
    keeps processing normally) — nothing is disabled (ADR-005)."""
    from sibyl.trading.sleeves.manifest import ManifestRow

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

    class _Snap:  # the short put blew out to $25.00 -> mark 250_000c/contract
        bid_price, ask_price, last_price = 24.90, 25.10, 25.00

    async def blown_out(symbols):
        return {s: _Snap() for s in symbols}

    row = ManifestRow(
        name="csp",
        runner="ocaml",
        domain="options",
        status="active",
        thesis="t",
        benchmark="b",
        cost_model="c",
        min_sample=30,
        kill_criteria="PSR < 0.2 after 60 daily obs, or sleeve drawdown > 20% of the $10k base",
        psr_floor=0.2,
        kill_min_obs=60,
        max_drawdown_pct=20.0,
    )
    summary = asyncio.run(
        run_once(
            trade_log=trade_log,
            sleeves_dir=tmp_path / "sleeves",
            out_dir=tmp_path / "returns",
            state_path=str(tmp_path / "state.json"),
            as_of="2026-07-01",
            snapshot_fn=blown_out,
            db=None,
            kill_rows={"csp": row},
        )
    )
    # NAV ≈ 1_000_000 + (30_000 − cost) − 250_000 ≈ 779_600 -> dd ≈ 22% of base
    assert summary["kill_recommended"] == ["csp"]
    assert summary["sleeves_processed"] == ["csp"]  # still processed — observe-only
    artifact = json.loads((tmp_path / "kill_recommendations.json").read_text())
    verdict = next(v for v in artifact["verdicts"] if v["strategy"] == "csp")
    assert verdict["kill_recommended"] is True
    assert any("drawdown" in r for r in verdict["reasons"])


def test_kill_recommendation_logs_dry_run_actuation_line(tmp_path, caplog):
    """W2-F: the exact actuation the machine WOULD take is logged DRY-RUN —
    and only logged; the machine never disables sibyl-strat@ units (ADR-005)."""
    import logging

    from sibyl.trading.sleeves.manifest import ManifestRow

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

    class _Snap:
        bid_price, ask_price, last_price = 24.90, 25.10, 25.00

    async def blown_out(symbols):
        return {s: _Snap() for s in symbols}

    row = ManifestRow(
        name="csp",
        runner="ocaml",
        domain="options",
        status="active",
        thesis="t",
        benchmark="b",
        cost_model="c",
        min_sample=30,
        kill_criteria="drawdown > 20% of the $10k base",
        max_drawdown_pct=20.0,
    )
    with caplog.at_level(logging.WARNING):
        summary = asyncio.run(
            run_once(
                trade_log=trade_log,
                sleeves_dir=tmp_path / "sleeves",
                out_dir=tmp_path / "returns",
                state_path=str(tmp_path / "state.json"),
                as_of="2026-07-01",
                snapshot_fn=blown_out,
                db=None,
                kill_rows={"csp": row},
            )
        )
    assert summary["kill_recommended"] == ["csp"]
    assert (
        "DRY-RUN (operator-gated per ADR-005; staged policy ADR-023 §3-D4): would disable sibyl-strat@csp"
        in caplog.text
    )


def test_run_once_no_kill_rows_keeps_summary_empty(tmp_path):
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
            pre_registered=["dispersion"],
        )
    )
    assert summary["kill_recommended"] == []
    assert not (tmp_path / "kill_recommendations.json").exists()


# --- Phase-5 W2-C: observe-only PBO sidecar ---


def test_contiguous_block_sharpes_drops_oldest_remainder():
    from write_options_sleeve_returns import _contiguous_block_sharpes

    from sibyl.research.strategy_tournament import per_period_sharpe

    rets = [float(i) for i in range(32)]  # 32 % 6 = 2 -> drop the 2 OLDEST
    sharpes = _contiguous_block_sharpes(rets, 6)
    assert len(sharpes) == 6
    assert all(s > 0 for s in sharpes)
    # TRIM-DIRECTION DISCRIMINATOR (reviewer-mandated): the first block must be
    # EXACTLY rets[2:7] = [2..6] — dropping the 2 OLDEST. A regression that
    # drops the NEWEST instead would make block 0 = [0..4] (sharpe of a
    # different window) and fail these exact-value pins.
    assert sharpes[0] == per_period_sharpe([2.0, 3.0, 4.0, 5.0, 6.0])
    assert sharpes[5] == per_period_sharpe([27.0, 28.0, 29.0, 30.0, 31.0])


def _seed_sleeve_history(sleeves_dir, strategy, dates, start_nav=1_000_000, step=500):
    """Write a NAV history so run_once emits >=len(dates)-1 returns for it."""
    sleeves_dir.mkdir(parents=True, exist_ok=True)
    lines = []
    nav = start_nav
    for i, d in enumerate(dates):
        nav = start_nav + i * step + (i % 3) * 40  # non-constant -> non-degenerate sharpe
        lines.append(json.dumps({"date": d, "nav_cents": nav}))
    (sleeves_dir / f"history_{strategy}.jsonl").write_text("\n".join(lines) + "\n")


def _bday_strings(n, start="2026-03-02"):
    from datetime import date, timedelta

    d = date.fromisoformat(start)
    out = []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def test_run_once_writes_pbo_sidecar_above_floor(tmp_path):
    _seed_trade_log(
        tmp_path / "options_trades.jsonl", ["dispersion"]
    )  # admit: the gate requires a producer
    dates = _bday_strings(40)
    _seed_sleeve_history(tmp_path / "sleeves", "dispersion", dates)

    async def _no_quotes(symbols):
        return {}

    summary = asyncio.run(
        run_once(
            trade_log=tmp_path / "options_trades.jsonl",  # absent -> no trades
            sleeves_dir=tmp_path / "sleeves",
            out_dir=tmp_path / "returns",
            state_path=str(tmp_path / "state.json"),
            as_of=dates[-1],
            snapshot_fn=_no_quotes,
            db=None,
            pre_registered=["dispersion"],
        )
    )
    art = json.loads((tmp_path / "pbo_scoreboard.json").read_text())
    entry = art["sleeves"]["ocaml_dispersion"]
    assert entry["n_obs"] >= 30
    assert entry["n_blocks"] == 6
    assert len(entry["fold_sharpes"]) == 6
    assert entry["pbo"] is not None and 0.0 <= entry["pbo"] <= 1.0
    assert summary["pbo_recorded"] == 1


def test_run_once_pbo_below_floor_is_recorded_not_computed(tmp_path):
    _seed_trade_log(
        tmp_path / "options_trades.jsonl", ["dispersion"]
    )  # admit: the gate requires a producer
    dates = _bday_strings(10)  # 9 returns < 30
    _seed_sleeve_history(tmp_path / "sleeves", "dispersion", dates)

    async def _no_quotes(symbols):
        return {}

    asyncio.run(
        run_once(
            trade_log=tmp_path / "options_trades.jsonl",
            sleeves_dir=tmp_path / "sleeves",
            out_dir=tmp_path / "returns",
            state_path=str(tmp_path / "state.json"),
            as_of=dates[-1],
            snapshot_fn=_no_quotes,
            db=None,
            pre_registered=["dispersion"],
        )
    )
    art = json.loads((tmp_path / "pbo_scoreboard.json").read_text())
    entry = art["sleeves"]["ocaml_dispersion"]
    assert entry["pbo"] is None
    assert entry["reason"] == "insufficient_obs"
    assert entry["n_blocks"] is None and entry["fold_sharpes"] is None


# --- Phase-5 W2-D: per-run BH-FDR annotation ---


def test_paired_artifact_carries_bh_annotation(tmp_path):
    from write_options_sleeve_returns import write_paired_artifact

    out_dir = tmp_path / "returns"
    dates = _bday_strings(40)
    # ocaml_a: strong positive edge vs a flat control -> tiny p; ocaml_b: noise.
    _write_series(
        out_dir / "ocaml_a.jsonl", [(d, 0.002 + 0.0001 * (i % 3)) for i, d in enumerate(dates)]
    )
    _write_series(
        out_dir / "ocaml_b.jsonl", [(d, 0.0001 * ((-1) ** i)) for i, d in enumerate(dates)]
    )
    _write_series(out_dir / "control_1n.jsonl", [(d, 0.0) for d in dates])

    payload = write_paired_artifact(
        out_dir, tmp_path / "paired_vs_control.json", ["ocaml_a", "ocaml_b"], dates[-1]
    )
    assert payload["bh_scope"] == "per-run"
    assert payload["bh_q"] == 0.10
    a, b = payload["strategies"]["ocaml_a"], payload["strategies"]["ocaml_b"]
    # both published (40 shared dates >= 30) with p-values -> both in the family
    assert a["q_value"] is not None and isinstance(a["bh_significant"], bool)
    assert b["q_value"] is not None and isinstance(b["bh_significant"], bool)
    assert a["bh_significant"] is True  # uniform positive deltas -> p ~ 0 -> q ~ 0
    # BH q-value is never below its own p-value
    assert a["q_value"] >= a["p_value"]


def test_paired_artifact_unpublished_entries_get_null_bh(tmp_path):
    from write_options_sleeve_returns import write_paired_artifact

    out_dir = tmp_path / "returns"
    dates = _bday_strings(10)  # 10 < 30 -> published False
    _write_series(out_dir / "ocaml_a.jsonl", [(d, 0.001) for d in dates])
    _write_series(out_dir / "control_1n.jsonl", [(d, 0.0) for d in dates])

    payload = write_paired_artifact(
        out_dir, tmp_path / "paired_vs_control.json", ["ocaml_a"], dates[-1]
    )
    a = payload["strategies"]["ocaml_a"]
    assert a["published"] is False
    assert a["q_value"] is None and a["bh_significant"] is None
    # metadata still present even when the family is empty
    assert payload["bh_scope"] == "per-run" and payload["bh_q"] == 0.10


# --- Phase-5 W2-E: paired-vs-benchmark (put-write) for the pre-registered arms ---


def test_paired_artifact_benchmarks_key_for_putwrite_arms(tmp_path):
    from write_options_sleeve_returns import write_paired_artifact

    out_dir = tmp_path / "returns"
    dates = _bday_strings(40)
    _write_series(out_dir / "ocaml_vrp_harvest.jsonl", [(d, 0.002) for d in dates])
    _write_series(out_dir / "vrp_harvest_paper.jsonl", [(d, 0.001) for d in dates])
    _write_series(out_dir / "ocaml_dispersion.jsonl", [(d, 0.0005) for d in dates])
    _write_series(out_dir / "control_1n.jsonl", [(d, 0.0) for d in dates])
    _write_series(out_dir / "benchmark_putwrite.jsonl", [(d, 0.0002) for d in dates])

    payload = write_paired_artifact(
        out_dir,
        tmp_path / "paired_vs_control.json",
        ["ocaml_vrp_harvest", "vrp_harvest_paper", "ocaml_dispersion"],
        dates[-1],
    )
    pw = payload["benchmarks"]["putwrite"]
    assert pw["control"] == "benchmark_putwrite"
    assert pw["available"] is True
    assert sorted(pw["arms"]) == ["ocaml_vrp_harvest", "vrp_harvest_paper"]
    # ONLY the pre-registered arms — dispersion pre-registered a straddle, not put-write
    assert set(pw["strategies"]) == {"ocaml_vrp_harvest", "vrp_harvest_paper"}
    e = pw["strategies"]["ocaml_vrp_harvest"]
    assert set(e) >= {
        "delta_mean",
        "ci_low",
        "ci_high",
        "p_value",
        "n_obs",
        "block_len",
        "published",
    }
    assert e["n_obs"] == 40 and e["published"] is True
    assert e["delta_mean"] == pytest.approx(0.0018, abs=1e-6)
    # benchmark family carries NO BH keys (different family than control_1n)
    assert "q_value" not in e and "bh_significant" not in e
    # and the benchmark deltas never leak into the control_1n strategies dict
    assert "benchmark_putwrite" not in payload["strategies"]


def test_paired_artifact_benchmark_absent_is_failsoft(tmp_path):
    from write_options_sleeve_returns import write_paired_artifact

    out_dir = tmp_path / "returns"
    dates = _bday_strings(35)
    _write_series(out_dir / "ocaml_vrp_harvest.jsonl", [(d, 0.001) for d in dates])
    _write_series(out_dir / "control_1n.jsonl", [(d, 0.0) for d in dates])
    payload = write_paired_artifact(
        out_dir, tmp_path / "paired_vs_control.json", ["ocaml_vrp_harvest"], dates[-1]
    )
    pw = payload["benchmarks"]["putwrite"]
    assert pw["available"] is False and pw["strategies"] == {}


def test_run_once_strips_benchmark_stem_from_control_stems(tmp_path):
    # Hostile control_stems including the benchmark: it must never enter the
    # 1/N mean (mirror of the control_1n self-reference guard, rider R2).
    out_dir = tmp_path / "returns"
    _write_series(out_dir / "ocaml_a.jsonl", [("2026-07-01", 0.01), ("2026-07-02", 0.02)])
    _write_series(out_dir / "ocaml_b.jsonl", [("2026-07-01", 0.03), ("2026-07-02", 0.04)])
    _write_series(
        out_dir / "benchmark_putwrite.jsonl", [("2026-07-01", 55.0), ("2026-07-02", 55.0)]
    )

    async def _no_quotes(symbols):
        return {}

    asyncio.run(
        run_once(
            trade_log=tmp_path / "options_trades.jsonl",
            sleeves_dir=tmp_path / "sleeves",
            out_dir=out_dir,
            state_path=str(tmp_path / "state.json"),
            as_of="2026-07-02",
            snapshot_fn=_no_quotes,
            db=None,
            control_stems=["ocaml_a", "ocaml_b", "benchmark_putwrite"],  # hostile
        )
    )
    rows = [json.loads(x) for x in (out_dir / "control_1n.jsonl").read_text().splitlines() if x]
    assert rows[0]["return"] == 0.02  # (0.01+0.03)/2 — benchmark NOT in the mean
    assert all(r["n_strategies"] == 2 for r in rows)


# ---------------------------------------------------------------------------
# 2026-08-05 hardening: kill-loop per-arm isolation, board cap, exit honesty
# (the Aug-04 gmk crash: an 11th family arm hit max_active=10 inside the kill
# loop, the family-level except discarded ALL verdicts, and the oneshot still
# exited 0 — kill_recommendations.json silently never written.)
# ---------------------------------------------------------------------------

from sibyl.trading.sleeves.manifest import ManifestRow  # noqa: E402


def _mrow(**kw):
    base = dict(
        name="covered_call",
        runner="ocaml",
        domain="options",
        status="active",
        thesis="t",
        benchmark="b",
        cost_model="c",
        min_sample=30,
        kill_criteria="PSR < 0.2 after 60 daily obs",
        reason="",
        psr_floor=0.2,
        kill_min_obs=60,
        max_drawdown_pct=20.0,
    )
    base.update(kw)
    return ManifestRow(**base)


def _covered_call_fixture(tmp_path):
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

    return trade_log, fake_snapshots


def test_kill_loop_completes_past_failing_arm_and_writes_all_verdicts(tmp_path, monkeypatch):
    """One arm's scoring failure must not abort the FAMILY: every other arm's
    verdict is still computed, kill_recommendations.json is still written, the
    failing arm appears as an explicit non_evaluable verdict (visible — per §5
    it blocks the FALSIFIED branch), and the summary reports degradation."""
    import write_options_sleeve_returns as wosr

    trade_log, fake_snapshots = _covered_call_fixture(tmp_path)
    out_dir = tmp_path / "returns"
    out_dir.mkdir()
    # The python arm's returns series exists on disk (written by its own
    # oneshot) but its scoring will raise — the Aug-04 crash class.
    (out_dir / "pyarm.jsonl").write_text(json.dumps({"date": "2026-07-01", "return": 0.001}) + "\n")

    real = wosr.score_sleeve

    def boom(tournament, *, strategy, returns_path, as_of, n_trials, **kw):
        if strategy == "pyarm":
            raise ValueError("max_active=10 challengers already registered")
        return real(
            tournament,
            strategy=strategy,
            returns_path=returns_path,
            as_of=as_of,
            n_trials=n_trials,
            **kw,
        )

    monkeypatch.setattr(wosr, "score_sleeve", boom)

    kill_rows = {
        "covered_call": _mrow(),
        "pyarm": _mrow(name="pyarm", runner="python", max_drawdown_pct=None),
    }
    summary = asyncio.run(
        run_once(
            trade_log=trade_log,
            sleeves_dir=tmp_path / "sleeves",
            out_dir=out_dir,
            state_path=str(tmp_path / "state.json"),
            as_of="2026-07-01",
            snapshot_fn=fake_snapshots,
            db=None,
            kill_rows=kill_rows,
        )
    )

    kill_path = tmp_path / "kill_recommendations.json"
    assert kill_path.exists(), "one bad arm must not lose the family's verdict artifact"
    data = json.loads(kill_path.read_text())
    strategies = data["strategies"]
    assert "ocaml_covered_call" in strategies and "pyarm" in strategies
    assert strategies["pyarm"]["non_evaluable"] is True
    assert any("scoring failed" in r for r in strategies["pyarm"]["reasons"])
    assert not strategies["ocaml_covered_call"].get("non_evaluable")
    assert any("pyarm" in d for d in summary["degraded"])


def test_kill_loop_healthy_run_reports_no_degradation(tmp_path):
    trade_log, fake_snapshots = _covered_call_fixture(tmp_path)
    summary = asyncio.run(
        run_once(
            trade_log=trade_log,
            sleeves_dir=tmp_path / "sleeves",
            out_dir=tmp_path / "returns",
            state_path=str(tmp_path / "state.json"),
            as_of="2026-07-01",
            snapshot_fn=fake_snapshots,
            db=None,
            kill_rows={"covered_call": _mrow()},
        )
    )
    assert summary["degraded"] == []
    data = json.loads((tmp_path / "kill_recommendations.json").read_text())
    assert not data["strategies"]["ocaml_covered_call"].get("non_evaluable")


def test_board_cap_covers_manifest_family():
    """The root cause: the default 10-slot board cannot hold an 11-arm family.
    The cap follows the family (+slack), never shrinks below the default."""
    from write_options_sleeve_returns import _board_cap

    assert _board_cap(None) == 10
    assert _board_cap(0) == 10
    assert _board_cap(5) == 10
    assert _board_cap(11) == 13
    assert _board_cap(20) == 22


def test_exit_code_matrix():
    """Exit honesty: degraded runs and should-have-written runs exit nonzero;
    the sub-30-obs honesty-floor period (points REFUSED by design) stays 0."""
    from write_options_sleeve_returns import exit_code_from_summary

    floor = {"degraded": [], "points_written": 0, "max_scored_n_obs": 19}
    assert exit_code_from_summary(floor) == 0  # honesty floor: expected zero
    assert exit_code_from_summary({**floor, "degraded": ["pyarm: boom"]}) == 1
    assert exit_code_from_summary({**floor, "max_scored_n_obs": 30}) == 1  # silent-zero class
    assert (
        exit_code_from_summary({"degraded": [], "points_written": 3, "max_scored_n_obs": 31}) == 0
    )
    assert exit_code_from_summary({"points_written": 0}) == 0  # missing keys fail-safe


# ── Settlement price port (#1858 wiring; RCA carry-forward #2) ───────────────


class _FakeStore:
    """Stands in for the equities PIT parquet store."""

    def __init__(self, rows: dict[str, list[tuple[str, float]]]):
        self._rows = rows

    def load_prices(self, ticker, start=None, end=None):
        import pandas as pd

        data = self._rows.get(ticker.upper())
        if data is None:
            raise FileNotFoundError(ticker)
        df = pd.DataFrame(data, columns=["date", "close"])
        df["date"] = pd.to_datetime(df["date"])
        if start is not None:
            df = df[df["date"] >= pd.Timestamp(start)]
        if end is not None:
            df = df[df["date"] <= pd.Timestamp(end)]
        return df


def _port(rows):
    from write_options_sleeve_returns import _settlement_price_port

    return _settlement_price_port(_FakeStore(rows))


def test_settlement_port_returns_the_close_on_the_expiry_date_in_cents():
    fn = _port({"AAPL": [("2026-07-30", 300.00), ("2026-07-31", 315.00)]})
    assert asyncio.run(fn("AAPL", date(2026, 7, 31))) == 31_500


def test_settlement_port_returns_an_INT_not_a_float():
    """`mark_sleeve` rejects a non-int outright: dollars-as-float truncates to a
    24x intrinsic overstatement and drives NAV negative — the control_1n
    condition. The port must convert, not pass through."""
    fn = _port({"AAPL": [("2026-07-31", 315.07)]})
    px = asyncio.run(fn("AAPL", date(2026, 7, 31)))
    assert isinstance(px, int) and not isinstance(px, bool)
    assert px == 31_507


def test_settlement_port_never_substitutes_a_NEARBY_day():
    """The intrinsic must come from the contract's OWN expiry date. Silently
    settling against the previous close is a wrong number with no error — worse
    than withholding, which is recoverable."""
    fn = _port({"AAPL": [("2026-07-30", 300.00), ("2026-08-03", 320.00)]})
    assert asyncio.run(fn("AAPL", date(2026, 7, 31))) is None


def test_settlement_port_is_None_for_an_unknown_root():
    fn = _port({"AAPL": [("2026-07-31", 315.00)]})
    assert asyncio.run(fn("NOPE", date(2026, 7, 31))) is None


@pytest.mark.parametrize("bad", [0.0, -1.0, float("nan")])
def test_settlement_port_treats_a_bad_close_as_unavailable(bad):
    """Never a $0 settlement: that books a total loss on a possibly deep-ITM leg."""
    fn = _port({"AAPL": [("2026-07-31", bad)]})
    assert asyncio.run(fn("AAPL", date(2026, 7, 31))) is None


# ── Wave-3b successor control (§9 amendment 2026-08-16) ──────────────────────


def _write_w3b_series(out_dir: Path, stem: str, rows: list[tuple[str, float]]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"{stem}.jsonl").write_text(
        "".join(json.dumps({"date": d, "return": r}) + "\n" for d, r in rows)
    )


def _control_evaluable(out_dir, stems):
    from write_options_sleeve_returns import compute_control_evaluable_per_date

    return compute_control_evaluable_per_date(out_dir, stems)


def test_successor_control_is_NOT_frozen_by_one_dead_member(tmp_path):
    """The Wave-3 defect, made impossible.

    ``compute_control_1n`` intersects dates across ALL members, so butterfly
    emitting nothing after 2026-07-16 froze the control at 6 rows for every
    member -- 30 days of accrual lost campaign-wide to one arm. Here a dead
    member removes itself from LATER dates instead of removing every date from
    everyone.
    """
    alive = [("2026-08-01", 0.01), ("2026-08-02", 0.02), ("2026-08-03", 0.03)]
    dead = [("2026-08-01", 0.05)]  # stops after day 1
    _write_w3b_series(tmp_path, "a", alive)
    _write_w3b_series(tmp_path, "b", alive)
    _write_w3b_series(tmp_path, "c", dead)

    rows = _control_evaluable(tmp_path, ["a", "b", "c"])

    assert [r["date"] for r in rows] == ["2026-08-01", "2026-08-02", "2026-08-03"]
    # Wave-3's intersection would have produced exactly one row here.
    assert len(rows) == 3


def test_successor_control_records_the_per_date_member_count(tmp_path):
    """``n_strategies`` must vary with the date, so a shrinking family is VISIBLE
    in the series rather than inferred later. A control whose membership silently
    changed would be a different yardstick each day with no record of it."""
    _write_w3b_series(tmp_path, "a", [("2026-08-01", 0.10), ("2026-08-02", 0.20)])
    _write_w3b_series(tmp_path, "b", [("2026-08-01", 0.30)])

    rows = _control_evaluable(tmp_path, ["a", "b"])

    by_date = {r["date"]: r for r in rows}
    assert by_date["2026-08-01"]["n_strategies"] == 2
    assert by_date["2026-08-02"]["n_strategies"] == 1
    # Equal-weight mean over the members present ON THAT DATE.
    assert by_date["2026-08-01"]["return"] == 0.20
    assert by_date["2026-08-02"]["return"] == 0.20


def test_successor_control_is_empty_when_nothing_accrued(tmp_path):
    assert _control_evaluable(tmp_path, ["nope"]) == []


def test_successor_control_skips_corrupt_lines_without_dropping_the_date(tmp_path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "a.jsonl").write_text(
        json.dumps({"date": "2026-08-01", "return": 0.10}) + "\nNOT JSON\n"
    )
    _write_w3b_series(tmp_path, "b", [("2026-08-01", 0.30)])
    rows = _control_evaluable(tmp_path, ["a", "b"])
    assert len(rows) == 1
    assert rows[0]["n_strategies"] == 2


def test_wave3_control_1n_is_untouched_by_the_successor(tmp_path):
    """The frozen yardstick keeps INTERSECTION semantics. Changing it would be
    redefining Wave 3's measure mid-campaign -- the one thing the protocol
    forbids outright."""
    from write_options_sleeve_returns import compute_control_1n

    _write_w3b_series(tmp_path, "a", [("2026-08-01", 0.01), ("2026-08-02", 0.02)])
    _write_w3b_series(tmp_path, "b", [("2026-08-01", 0.03)])

    frozen = compute_control_1n(tmp_path, ["a", "b"])

    assert [r["date"] for r in frozen] == ["2026-08-01"], "intersection semantics changed"
