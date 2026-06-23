"""Unit tests for the festina live-equity high-water-mark (ADR-020 Item ②).

The HWM persists across one-shot `festina execute --live` invocations under
SIBYL_DATA_DIR, so every test points SIBYL_DATA_DIR at a tmp dir to stay
hermetic (never touches the real data/ tree).
"""

from __future__ import annotations

import json

import pytest

from sibyl.trading.festina import live_hwm
from sibyl.trading.festina.live_hwm import (
    hwm_path,
    load_hwm,
    update_live_drawdown,
)


@pytest.fixture(autouse=True)
def _isolate_data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path))
    return tmp_path


class TestUpdateLiveDrawdown:
    def test_cold_start_records_hwm_and_zero_drawdown(self):
        # No prior HWM → the first NAV becomes the peak; you cannot be below a
        # peak you've never recorded, so drawdown is 0.0.
        dd, hwm = update_live_drawdown(1_000_000)
        assert dd == 0.0
        assert hwm == 1_000_000
        assert hwm_path().exists()
        assert load_hwm() == 1_000_000

    def test_drawdown_when_below_persisted_peak(self):
        update_live_drawdown(1_000_000)  # establish the peak
        dd, hwm = update_live_drawdown(800_000)  # 20% below
        assert hwm == 1_000_000  # HWM unchanged (monotonic)
        assert dd == pytest.approx(0.20)

    def test_new_peak_advances_hwm_and_resets_drawdown(self):
        update_live_drawdown(1_000_000)
        update_live_drawdown(800_000)
        dd, hwm = update_live_drawdown(1_200_000)  # new high
        assert hwm == 1_200_000
        assert dd == 0.0
        assert load_hwm() == 1_200_000

    def test_hwm_is_monotonic_non_decreasing(self):
        update_live_drawdown(1_000_000)
        update_live_drawdown(500_000)  # big dip
        # A dip must never lower the recorded peak.
        assert load_hwm() == 1_000_000
        update_live_drawdown(700_000)
        assert load_hwm() == 1_000_000

    def test_non_positive_nav_does_not_reset_peak_or_manufacture_drawdown(self):
        update_live_drawdown(1_000_000)
        dd, hwm = update_live_drawdown(0)  # transient zero-equity read
        assert dd == 0.0  # NOT 100%
        assert hwm == 1_000_000  # peak preserved
        assert load_hwm() == 1_000_000

    def test_negative_nav_on_cold_start_is_safe(self):
        dd, hwm = update_live_drawdown(-5)
        assert dd == 0.0
        assert hwm == 0
        assert load_hwm() is None  # nothing persisted

    def test_persisted_payload_shape(self):
        update_live_drawdown(1_234_567)
        payload = json.loads(hwm_path().read_text())
        assert payload["hwm_cents"] == 1_234_567
        assert payload["nav_cents"] == 1_234_567
        assert "updated_at" in payload

    def test_persist_false_computes_without_writing(self):
        # Read-only mode (dry-run): compute the drawdown from the stored HWM but
        # never touch the file. Cold start → no file created.
        dd, hwm = update_live_drawdown(1_000_000, persist=False)
        assert dd == 0.0
        assert hwm == 1_000_000
        assert not hwm_path().exists()

    def test_persist_false_does_not_advance_existing_hwm(self):
        update_live_drawdown(1_000_000)  # establish + write peak
        dd, hwm = update_live_drawdown(1_200_000, persist=False)  # new high, read-only
        assert dd == 0.0
        assert hwm == 1_200_000  # reported, ...
        assert load_hwm() == 1_000_000  # ... but NOT persisted


class TestLoadHwmFailSoft:
    def test_missing_file_returns_none(self):
        assert load_hwm() is None

    def test_corrupt_json_returns_none_not_raise(self):
        hwm_path().parent.mkdir(parents=True, exist_ok=True)
        hwm_path().write_text("{ not json")
        assert load_hwm() is None

    def test_missing_key_returns_none(self):
        hwm_path().parent.mkdir(parents=True, exist_ok=True)
        hwm_path().write_text(json.dumps({"nav_cents": 100}))
        assert load_hwm() is None

    def test_non_positive_stored_value_returns_none(self):
        hwm_path().parent.mkdir(parents=True, exist_ok=True)
        hwm_path().write_text(json.dumps({"hwm_cents": 0}))
        assert load_hwm() is None

    def test_corrupt_file_is_treated_as_cold_start_by_update(self):
        hwm_path().parent.mkdir(parents=True, exist_ok=True)
        hwm_path().write_text("garbage")
        dd, hwm = update_live_drawdown(900_000)
        # Cold-start semantics: corrupt prior → NAV becomes the new peak.
        assert dd == 0.0
        assert hwm == 900_000

    def test_atomic_write_leaves_no_tmp_file(self):
        update_live_drawdown(1_000_000)
        leftovers = list(hwm_path().parent.glob("*.tmp"))
        assert leftovers == []

    def test_data_dir_honors_sibyl_data_dir_env(self, tmp_path):
        # The fixture set SIBYL_DATA_DIR=tmp_path; the HWM file lands there.
        update_live_drawdown(1_000_000)
        assert hwm_path() == tmp_path / "festina_live_hwm.json"
        assert live_hwm._data_dir() == tmp_path
