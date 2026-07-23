from __future__ import annotations

import json
from datetime import UTC, datetime

from sibyl.trading.crypto_rv_overlay.open_leg_store import (
    dump_legs,
    load_from,
    load_legs,
    save_to,
)
from sibyl.trading.crypto_rv_overlay.settlement import OpenLeg


def _leg(event_ticker, variant, opened_at, expiry, side="yes"):
    return OpenLeg(
        contract_id=f"{event_ticker}-C",
        event_ticker=event_ticker,
        side=side,
        entry_price_cents=45,
        n_contracts=10,
        fee_cents=3,
        density_variant=variant,
        opened_at=opened_at,
        expiry=expiry,
    )


class TestDumpLoadLegsRoundTrip:
    def test_round_trips_two_legs_distinct_variants(self):
        legs = {
            ("KXBTC-1EVT", "v18"): _leg(
                "KXBTC-1EVT",
                "v18",
                datetime(2026, 7, 22, 12, 0, tzinfo=UTC),
                datetime(2026, 7, 23, 12, 0, tzinfo=UTC),
            ),
            ("KXETH-2EVT", "lognormal"): _leg(
                "KXETH-2EVT",
                "lognormal",
                datetime(2026, 7, 22, 13, 30, tzinfo=UTC),
                datetime(2026, 7, 24, 0, 0, tzinfo=UTC),
                side="no",
            ),
        }
        text = dump_legs(legs)
        assert load_legs(text) == legs

    def test_empty_dict_round_trips(self):
        assert dump_legs({}) == "[]"
        assert load_legs("[]") == {}

    def test_corrupt_text_returns_empty_dict(self):
        assert load_legs("not json at all") == {}

    def test_one_malformed_record_does_not_wipe_the_rest(self):
        # Per-record recovery: a single bad record (missing a required
        # field) is skipped+logged, not fatal to the whole load.
        good = _leg(
            "KXBTC-1EVT",
            "v18",
            datetime(2026, 7, 22, tzinfo=UTC),
            datetime(2026, 7, 23, tzinfo=UTC),
        )
        good_record = json.loads(dump_legs({("KXBTC-1EVT", "v18"): good}))[0]
        bad_record = dict(good_record)
        del bad_record["contract_id"]  # missing required field -> OpenLeg(**kwargs) raises
        text = json.dumps([good_record, bad_record])
        assert load_legs(text) == {("KXBTC-1EVT", "v18"): good}

    def test_one_record_with_bad_datetime_does_not_wipe_the_rest(self):
        good = _leg(
            "KXETH-2EVT",
            "lognormal",
            datetime(2026, 7, 22, tzinfo=UTC),
            datetime(2026, 7, 23, tzinfo=UTC),
        )
        good_record = json.loads(dump_legs({("KXETH-2EVT", "lognormal"): good}))[0]
        bad_record = dict(good_record)
        bad_record["opened_at"] = "not-a-datetime"
        text = json.dumps([bad_record, good_record])
        assert load_legs(text) == {("KXETH-2EVT", "lognormal"): good}

    def test_missing_picked_off_key_loads_with_default_false(self):
        # Back-compat regression: a sidecar written before OpenLeg.picked_off
        # existed has records with NO picked_off key at all (not a null, an
        # absent key). OpenLeg.picked_off's `= False` default (settlement.py)
        # must let `OpenLeg(**kwargs)` construct from that old-format record
        # instead of raising a missing-argument TypeError, which -- via
        # load_legs's per-record fail-soft path -- would silently drop the
        # leg (and, at file-load granularity, wipe the whole recovered book).
        leg = _leg(
            "KXBTC-1EVT",
            "v18",
            datetime(2026, 7, 22, tzinfo=UTC),
            datetime(2026, 7, 23, tzinfo=UTC),
        )
        record = json.loads(dump_legs({("KXBTC-1EVT", "v18"): leg}))[0]
        assert "picked_off" in record  # sanity: the current format DOES emit it
        del record["picked_off"]
        text = json.dumps([record])
        loaded = load_legs(text)
        assert loaded == {("KXBTC-1EVT", "v18"): leg}
        assert loaded[("KXBTC-1EVT", "v18")].picked_off is False

    def test_records_carry_event_ticker_and_density_variant(self):
        # Design decision: the dict key is DERIVABLE from each record's own
        # event_ticker + density_variant fields, not stored as a fragile
        # composite-key string.
        legs = {
            ("KXBTC-1EVT", "v18"): _leg(
                "KXBTC-1EVT",
                "v18",
                datetime(2026, 7, 22, tzinfo=UTC),
                datetime(2026, 7, 23, tzinfo=UTC),
            )
        }
        records = json.loads(dump_legs(legs))
        assert len(records) == 1
        assert records[0]["event_ticker"] == "KXBTC-1EVT"
        assert records[0]["density_variant"] == "v18"
        assert records[0]["opened_at"] == "2026-07-22T00:00:00+00:00"


class TestSaveLoadFromDisk:
    def test_save_then_load_round_trips(self, tmp_path):
        path = tmp_path / "sub" / "open_legs.json"
        legs = {
            ("KXBTC-1EVT", "v18"): _leg(
                "KXBTC-1EVT",
                "v18",
                datetime(2026, 7, 22, tzinfo=UTC),
                datetime(2026, 7, 23, tzinfo=UTC),
            )
        }
        save_to(path, legs)
        assert path.exists()
        assert load_from(path) == legs

    def test_missing_file_returns_empty_dict(self, tmp_path):
        assert load_from(tmp_path / "nope.json") == {}

    def test_save_is_atomic_no_tmp_file_left_behind(self, tmp_path):
        path = tmp_path / "open_legs.json"
        save_to(path, {})
        assert not (tmp_path / "open_legs.json.tmp").exists()

    def test_corrupt_file_returns_empty_dict(self, tmp_path):
        path = tmp_path / "open_legs.json"
        path.write_text("{not valid json")
        assert load_from(path) == {}

    def test_non_utf8_file_returns_empty_dict(self, tmp_path):
        path = tmp_path / "open_legs.json"
        path.write_bytes(b"\xff\xfe\x00\x01not utf-8 at all")
        assert load_from(path) == {}
