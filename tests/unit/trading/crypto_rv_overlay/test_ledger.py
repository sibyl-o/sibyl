from __future__ import annotations

import json
import math
from pathlib import Path

from sibyl.trading.crypto_rv_overlay.ledger import SoakEvent, append_soak_event, load_soak_events


def _event(**overrides) -> SoakEvent:
    base = dict(
        event_ticker="KXBTC-1EVT",
        density_variant="v18",
        cycle_id="cycle-0001",
        traded=True,
        side="yes",
        entry_price_cents=45,
        n_contracts=10,
        fee_cents=3,
        picked_off=False,
        as_halted=False,
        skip_reason=None,
        opened_at="2026-07-22T00:00:00+00:00",
        settled_at="2026-07-22T01:00:00+00:00",
        outcome_yes=True,
        event_pnl_cents=550,
    )
    base.update(overrides)
    return SoakEvent(**base)


class TestAppendSoakEvent:
    def test_writes_one_jsonl_line(self, tmp_path: Path):
        path = tmp_path / "soak" / "events.jsonl"
        append_soak_event(path, _event())
        lines = path.read_text().strip().splitlines()
        assert len(lines) == 1
        row = json.loads(lines[0])
        assert row["event_ticker"] == "KXBTC-1EVT"
        assert row["density_variant"] == "v18"

    def test_creates_parent_dirs(self, tmp_path: Path):
        path = tmp_path / "a" / "b" / "c" / "events.jsonl"
        append_soak_event(path, _event())
        assert path.exists()

    def test_appends_not_overwrites(self, tmp_path: Path):
        path = tmp_path / "events.jsonl"
        append_soak_event(path, _event(event_ticker="EVT1"))
        append_soak_event(path, _event(event_ticker="EVT2"))
        lines = path.read_text().strip().splitlines()
        assert len(lines) == 2

    def test_non_finite_floats_are_sanitized_to_none(self, tmp_path: Path):
        path = tmp_path / "events.jsonl"
        append_soak_event(path, _event(event_pnl_cents=math.nan))  # type: ignore[arg-type]
        row = json.loads(path.read_text().strip())
        assert row["event_pnl_cents"] is None

    def test_write_failure_never_raises(self, tmp_path: Path, monkeypatch):
        # Point at a path whose parent can't be created (a file, not a dir)
        blocker = tmp_path / "blocker"
        blocker.write_text("x")
        bad_path = blocker / "events.jsonl"
        append_soak_event(bad_path, _event())  # must not raise


class TestLoadSoakEvents:
    def test_round_trips(self, tmp_path: Path):
        path = tmp_path / "events.jsonl"
        e1 = _event(event_ticker="EVT1")
        e2 = _event(event_ticker="EVT2", density_variant="lognormal")
        append_soak_event(path, e1)
        append_soak_event(path, e2)
        loaded = load_soak_events(path)
        assert len(loaded) == 2
        assert {e.event_ticker for e in loaded} == {"EVT1", "EVT2"}
        assert {e.density_variant for e in loaded} == {"v18", "lognormal"}

    def test_missing_file_returns_empty_list(self, tmp_path: Path):
        assert load_soak_events(tmp_path / "nope.jsonl") == []

    def test_skips_malformed_lines(self, tmp_path: Path):
        path = tmp_path / "events.jsonl"
        append_soak_event(path, _event())
        with open(path, "a") as f:
            f.write("not json\n")
        loaded = load_soak_events(path)
        assert len(loaded) == 1


class TestSkipInstrumentationFields:
    def test_new_fields_round_trip(self, tmp_path):
        path = tmp_path / "soak.jsonl"
        append_soak_event(
            path,
            _event(
                traded=False,
                skip_reason="spread_out_of_band",
                spread_cents=12,
                net_edge_cents=None,
                side=None,
                entry_price_cents=None,
                n_contracts=None,
                fee_cents=None,
                opened_at=None,
                settled_at=None,
                outcome_yes=None,
                event_pnl_cents=None,
            ),
        )
        rows = load_soak_events(path)
        assert rows[0].spread_cents == 12
        assert rows[0].net_edge_cents is None

    def test_pre_instrumentation_rows_still_load(self, tmp_path):
        # Rows written before 2026-08-13 lack the two fields entirely.
        import json as _json

        path = tmp_path / "soak.jsonl"
        legacy = {
            "event_ticker": "KXBTC-1EVT",
            "density_variant": "v18",
            "cycle_id": "c1",
            "traded": False,
            "side": None,
            "entry_price_cents": None,
            "n_contracts": None,
            "fee_cents": None,
            "picked_off": False,
            "as_halted": False,
            "skip_reason": "edge_below_threshold",
            "opened_at": None,
            "settled_at": None,
            "outcome_yes": None,
            "event_pnl_cents": None,
        }
        path.write_text(_json.dumps(legacy) + "\n", encoding="utf-8")
        rows = load_soak_events(path)
        assert rows[0].spread_cents is None
        assert rows[0].net_edge_cents is None
