"""tests/unit/scripts/test_write_python_strat_returns.py"""

import json
import sys
from datetime import date, timedelta
from pathlib import Path

from sibyl.markets.continuous_series import ContinuousPoint

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

from write_python_strat_returns import (  # noqa: E402
    mop_daily_return,
    upsert_return_row,
    vrp_nav_point,
)

_D0 = date(2025, 1, 1)


def _pt(d, cents):
    return ContinuousPoint(
        observation_date=d if isinstance(d, date) else date.fromisoformat(d),
        adjusted_settle_cents=cents,
        raw_settle_cents=cents,
        front_month="U26",
    )


# ── VRP tap ──────────────────────────────────────────────────────────────


def test_vrp_nav_point_reads_last_history_entry():
    state = {
        "pnl_history": [
            {"ts": "2026-07-06T20:00:00+00:00", "equity_cents": 501_000},
            {"ts": "2026-07-07T20:00:00+00:00", "equity_cents": 502_500},
        ]
    }
    assert vrp_nav_point(state) == ("2026-07-07", 502_500)


def test_vrp_nav_point_none_on_empty_or_malformed():
    assert vrp_nav_point({}) is None
    assert vrp_nav_point({"pnl_history": []}) is None
    assert vrp_nav_point({"pnl_history": [{"ts": "", "equity_cents": 1}]}) is None
    assert vrp_nav_point({"pnl_history": [{"ts": "2026-07-07T20:00:00+00:00"}]}) is None


# ── MOP challenger ───────────────────────────────────────────────────────


def test_mop_daily_return_is_pit_and_signed():
    # 400 rising days -> 21/63/252d blends all positive on prices[:-1];
    # the last day RISES 1% -> long signal x +1% > 0.
    pts = [_pt(_D0 + timedelta(days=i), 100_000 + 100 * i) for i in range(400)]
    last_day = _D0 + timedelta(days=400)
    up = _pt(last_day, int(pts[-1].adjusted_settle_cents * 1.01))
    r = mop_daily_return(pts + [up])
    assert r is not None and r > 0
    # PIT: a last-day CRASH must not flip the signal (it's excluded from the
    # signal window) -> long signal x negative day = NEGATIVE return.
    crash = _pt(last_day, int(pts[-1].adjusted_settle_cents * 0.90))
    r2 = mop_daily_return(pts + [crash])
    assert r2 is not None and r2 < 0


def test_mop_daily_return_none_on_short_series():
    assert mop_daily_return([]) is None
    assert mop_daily_return([_pt(date(2026, 7, 7), 100_000)]) is None


# ── returns ledger ───────────────────────────────────────────────────────


def test_upsert_return_row_is_idempotent_and_sorted(tmp_path):
    p = tmp_path / "mop.jsonl"
    upsert_return_row(p, "2026-07-07", 0.001, 5)
    upsert_return_row(p, "2026-07-04", -0.002, 5)
    upsert_return_row(p, "2026-07-07", 0.003, 5)  # same date -> overwrite
    rows = [json.loads(x) for x in p.read_text().splitlines()]
    assert [r["date"] for r in rows] == ["2026-07-04", "2026-07-07"]
    assert rows[1]["return"] == 0.003
    assert all(r["n_families"] == 5 for r in rows)


# ── tournament-state isolation (W1-G) ────────────────────────────────────


def test_vrp_tournament_state_is_isolated_from_the_sleeves_writer():
    """W1-G race fix: the 22:30 VRP tap must not RMW the same tournament state
    file as the 22:15 options-sleeves oneshot (load->record->save is not atomic
    across processes; last-writer-wins clobbered rounds). PG scoreboard stays
    the SoT; tournament state is per-writer bookkeeping."""
    from write_python_strat_returns import VRP_STATE_PATH

    from sibyl.research.tournament import default_state_path

    assert VRP_STATE_PATH == str(default_state_path("options_python"))
    assert VRP_STATE_PATH != str(default_state_path("options"))
    assert VRP_STATE_PATH.endswith("tournament_state_options_python.json")


# ── Wave-3: MOP vs vanilla-book paired artifact (protocol §3 Family B #3) ──


class TestFuturesPairedArtifact:
    @staticmethod
    def _series(path: Path, start_ret: float, n: int = 8) -> None:
        # Contiguous business days from 2026-07-06 (Mon); simple varying returns.
        d0 = date(2026, 7, 6)
        rows = []
        d = d0
        i = 0
        while len(rows) < n:
            if d.weekday() < 5:
                rows.append({"date": d.isoformat(), "return": start_ret + i * 1e-4})
                i += 1
            d += timedelta(days=1)
        path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")

    def test_artifact_written_with_comparison(self, tmp_path) -> None:
        from write_python_strat_returns import write_futures_paired_artifact

        mop = tmp_path / "mop.jsonl"
        vanilla = tmp_path / "vanilla.jsonl"
        self._series(mop, 0.001)
        self._series(vanilla, 0.0005)
        artifact = tmp_path / "futures_paired.json"
        payload = write_futures_paired_artifact(
            as_of="2026-07-16",
            mop_path=str(mop),
            vanilla_path=str(vanilla),
            artifact_path=str(artifact),
        )
        assert payload["available"] is True
        assert payload["informational_only"] is True  # futures ≠ fast domain
        cmp_ = payload["comparison"]
        assert cmp_["n_obs"] == 8
        assert cmp_["published"] is False  # below the 30-obs floor
        assert cmp_["p_value"] is not None
        on_disk = json.loads(artifact.read_text())
        assert on_disk["control"] == "futures_paper_book:sim"

    def test_missing_vanilla_records_unavailable(self, tmp_path) -> None:
        from write_python_strat_returns import write_futures_paired_artifact

        mop = tmp_path / "mop.jsonl"
        self._series(mop, 0.001)
        artifact = tmp_path / "futures_paired.json"
        payload = write_futures_paired_artifact(
            as_of="2026-07-16",
            mop_path=str(mop),
            vanilla_path=str(tmp_path / "nope.jsonl"),
            artifact_path=str(artifact),
        )
        assert payload["available"] is False
        assert payload["comparison"] is None
        assert artifact.exists()  # absence is recorded, never silent

    def test_last_date_fields_expose_lagging_control(self, tmp_path) -> None:
        # Panel-adopted (#1242): a stale vanilla producer stays statistically
        # valid (shared-date pairing) but must be VISIBLE in the artifact.
        from write_python_strat_returns import write_futures_paired_artifact

        mop = tmp_path / "mop.jsonl"
        vanilla = tmp_path / "vanilla.jsonl"
        self._series(mop, 0.001, n=9)  # one extra day — control lags
        self._series(vanilla, 0.0005, n=8)
        artifact = tmp_path / "futures_paired.json"
        payload = write_futures_paired_artifact(
            as_of="2026-07-17",
            mop_path=str(mop),
            vanilla_path=str(vanilla),
            artifact_path=str(artifact),
        )
        assert payload["challenger_last_date"] > payload["control_last_date"]
        assert payload["comparison"]["n_obs"] == 8  # shared dates only

    def test_comparison_exception_records_error_not_stale_artifact(
        self, tmp_path, monkeypatch
    ) -> None:
        # Panel-adopted (#1242): a mid-comparison exception must rewrite the
        # artifact as available:false + error — never leave yesterday's file
        # masquerading as today's.
        import write_python_strat_returns as mod

        mop = tmp_path / "mop.jsonl"
        vanilla = tmp_path / "vanilla.jsonl"
        self._series(mop, 0.001)
        self._series(vanilla, 0.0005)
        artifact = tmp_path / "futures_paired.json"
        artifact.write_text(json.dumps({"as_of": "2026-07-15", "available": True}))

        import sibyl.monitoring.scoreboard_pairs as pairs

        def _boom(**_kw):
            raise ValueError("synthetic pairing failure")

        monkeypatch.setattr(pairs, "strategy_paired_daily", _boom)
        payload = mod.write_futures_paired_artifact(
            as_of="2026-07-16",
            mop_path=str(mop),
            vanilla_path=str(vanilla),
            artifact_path=str(artifact),
        )
        assert payload["available"] is False
        assert "synthetic pairing failure" in payload["error"]
        on_disk = json.loads(artifact.read_text())
        assert on_disk["as_of"] == "2026-07-16"  # rewritten, not stale
        assert on_disk["available"] is False


class TestRefreshControl1n:
    """The 22:30 oneshot re-derives control_1n after writing vrp_harvest_paper, so
    the control includes the day this run just completed (was: perpetually one day
    stale because the 22:15 sleeves oneshot computed the every-series intersection
    before vrp had today's row)."""

    def _write(self, path, days_returns):
        import json as _json

        path.write_text(
            "\n".join(_json.dumps({"date": d, "return": r}) for d, r in days_returns) + "\n"
        )

    def test_control_picks_up_the_day_vrp_just_wrote(self, tmp_path, monkeypatch):
        import json as _json
        from types import SimpleNamespace

        out = tmp_path / "options_sleeve_returns"
        out.mkdir()
        # an OCaml sleeve already has today; vrp (this oneshot) JUST wrote today.
        self._write(out / "ocaml_alpha.jsonl", [("2026-07-13", 0.01), ("2026-07-14", 0.02)])
        self._write(out / "vrp_harvest_paper.jsonl", [("2026-07-13", 0.0), ("2026-07-14", 0.01)])

        # frozen membership: one ocaml arm + the python arm
        def _fake_load(path=None):
            return [
                SimpleNamespace(name="alpha", runner="ocaml", domain="options", status="active"),
                SimpleNamespace(
                    name="vrp_harvest_paper", runner="python", domain="options", status="active"
                ),
            ]

        def _fake_active(rows, runner=None, domain=None):
            return [r for r in rows if (runner is None or r.runner == runner)]

        import sibyl.trading.sleeves.manifest as manifest

        monkeypatch.setattr(manifest, "load_manifest", _fake_load)
        monkeypatch.setattr(manifest, "get_active", _fake_active)

        import write_python_strat_returns as wpsr

        n, today_present = wpsr.refresh_control_1n(
            "2026-07-14", out_dir=out, artifact_path=tmp_path / "paired.json"
        )
        assert n == 2  # both shared days, INCLUDING today
        assert today_present is True
        rows = [
            _json.loads(line)
            for line in (out / "control_1n.jsonl").read_text().splitlines()
            if line.strip()
        ]
        assert rows[-1]["date"] == "2026-07-14"  # the freshness fix: today present
        assert rows[-1]["n_strategies"] == 2
        assert (tmp_path / "paired.json").exists()  # paired artifact regenerated too

    def test_refresh_failure_is_fail_soft_in_main_path(self, tmp_path):
        # An empty directory (no series at all) → 0 rows, no exception.
        import write_python_strat_returns as wpsr

        n, today_present = wpsr.refresh_control_1n(
            "2026-07-14", out_dir=tmp_path, artifact_path=tmp_path / "paired.json"
        )
        assert n == 0 and today_present is False
