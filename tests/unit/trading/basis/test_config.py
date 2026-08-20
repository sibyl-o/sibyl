"""tests/unit/trading/basis/test_config.py"""

from pathlib import Path

import pytest

from sibyl.trading.basis.config import load_basis_config


class TestLoadConfig:
    def test_repo_toml_loads_and_validates(self) -> None:
        cfg = load_basis_config()  # default: configs/basis_harvest.toml
        assert cfg.entry_buffer_bps == 150
        assert cfg.brr_gate_bps == 20
        assert cfg.spot_taker_fee_bps == 26
        assert cfg.dd_stop_entries_pct == 7.0
        assert cfg.dd_flatten_pct == 10.0
        assert cfg.sleeve_equity_usd == 100_000.0
        assert cfg.brr_max_age_s == 129_600.0  # RR-type (BRR): once-daily print
        assert cfg.rti_max_age_s == 3600.0  # RTI soft budget: WARN only (provisional)
        assert cfg.rti_max_age_hard_s == 10_800.0  # RTI hard budget: SKIP (rti_stale)
        assert cfg.brr_sanity_band == 0.20  # amendment #1908: 20% for once-daily print
        assert cfg.deadman_error_skip_threshold == 3
        assert set(cfg.contracts) == {"MBT", "MET"}
        assert cfg.contracts["MBT"].contract_size_coin == 0.1
        assert cfg.contracts["MBT"].slippage_cents_per_contract == 50
        assert cfg.contracts["MBT"].futures_fee_per_side_cents > 0

    def test_zero_fee_fails_closed(self, tmp_path: Path) -> None:
        bad = tmp_path / "bad.toml"
        bad.write_text(
            "[basis_harvest]\nentry_buffer_bps = 150\n"
            '[basis_harvest.contracts.MBT]\nkraken_symbol = "XBTUSD"\n'
            "contract_size_coin = 0.1\ntick_cents_per_contract = 50\n"
            "slippage_cents_per_contract = 50\nfutures_fee_per_side_cents = 0\n"
        )
        with pytest.raises(ValueError, match="futures_fee_per_side_cents"):
            load_basis_config(bad)

    def test_slippage_below_tick_fails_closed(self, tmp_path: Path) -> None:
        bad = tmp_path / "bad.toml"
        bad.write_text(
            "[basis_harvest]\nentry_buffer_bps = 150\n"
            '[basis_harvest.contracts.MBT]\nkraken_symbol = "XBTUSD"\n'
            "contract_size_coin = 0.1\ntick_cents_per_contract = 50\n"
            "slippage_cents_per_contract = 49\nfutures_fee_per_side_cents = 100\n"
        )
        with pytest.raises(ValueError, match="slippage below one tick"):
            load_basis_config(bad)

    def test_missing_contracts_fails_closed(self, tmp_path: Path) -> None:
        bad = tmp_path / "bad.toml"
        bad.write_text("[basis_harvest]\nentry_buffer_bps = 150\n")
        with pytest.raises(ValueError, match="config has no"):
            load_basis_config(bad)


_MBT_BLOCK = (
    '[basis_harvest.contracts.MBT]\nkraken_symbol = "XBTUSD"\n'
    "contract_size_coin = 0.1\ntick_cents_per_contract = 50\n"
    "slippage_cents_per_contract = 50\nfutures_fee_per_side_cents = 100\n"
)


class TestGuardKnobValidation:
    """Fail-loud validation of the silent-outage guard knobs (panel #1789)."""

    def test_zero_deadman_threshold_fails_closed(self, tmp_path: Path) -> None:
        bad = tmp_path / "bad.toml"
        bad.write_text(f"[basis_harvest]\ndeadman_error_skip_threshold = 0\n{_MBT_BLOCK}")
        with pytest.raises(ValueError, match="deadman_error_skip_threshold"):
            load_basis_config(bad)

    def test_nonpositive_rti_budget_fails_closed(self, tmp_path: Path) -> None:
        bad = tmp_path / "bad.toml"
        bad.write_text(f"[basis_harvest]\nrti_max_age_s = 0.0\n{_MBT_BLOCK}")
        with pytest.raises(ValueError, match="rti_max_age_s"):
            load_basis_config(bad)

    def test_rti_hard_below_soft_fails_closed(self, tmp_path: Path) -> None:
        """The WARN tier must sit inside the SKIP tier."""
        bad = tmp_path / "bad.toml"
        bad.write_text(
            f"[basis_harvest]\nrti_max_age_s = 3600.0\nrti_max_age_hard_s = 600.0\n{_MBT_BLOCK}"
        )
        with pytest.raises(ValueError, match="rti_max_age_hard_s"):
            load_basis_config(bad)

    def test_zero_brr_sanity_band_fails_closed(self, tmp_path: Path) -> None:
        """brr_sanity_band = 0 is unusable — a 0% tolerance rejects every BRR."""
        bad = tmp_path / "bad.toml"
        bad.write_text(f"[basis_harvest]\nbrr_sanity_band = 0.0\n{_MBT_BLOCK}")
        with pytest.raises(ValueError, match="brr_sanity_band"):
            load_basis_config(bad)

    def test_brr_sanity_band_at_or_above_1_fails_closed(self, tmp_path: Path) -> None:
        """brr_sanity_band >= 1 would allow any value (no sanity left)."""
        bad = tmp_path / "bad.toml"
        bad.write_text(f"[basis_harvest]\nbrr_sanity_band = 1.0\n{_MBT_BLOCK}")
        with pytest.raises(ValueError, match="brr_sanity_band"):
            load_basis_config(bad)
