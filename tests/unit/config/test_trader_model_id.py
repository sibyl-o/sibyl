"""S2 — TraderConfig.model_id field for A/B tournament + autopilot canary."""

from __future__ import annotations

from pathlib import Path

from sibyl.config.loader import load_config
from sibyl.config.schema import TraderConfig


def test_model_id_default_is_empty_string():
    """Default preserves existing behavior (load production entry for domain)."""
    cfg = TraderConfig()
    assert cfg.model_id == ""


def test_model_id_accepts_explicit_override():
    cfg = TraderConfig(domain="crypto", model_id="crypto_v16b")
    assert cfg.model_id == "crypto_v16b"
    assert cfg.domain == "crypto"


def test_model_id_round_trips_through_toml(tmp_path: Path):
    """Operator-written [trader] model_id must reach the loaded config."""
    cfg_file = tmp_path / "trader.toml"
    cfg_file.write_text(
        """
[trader]
domain = "crypto"
model_id = "crypto_v17_candidate"
mode = "paper"
""".strip()
    )
    loaded = load_config(cfg_file)
    assert loaded.trader.model_id == "crypto_v17_candidate"
    assert loaded.trader.domain == "crypto"


def test_model_id_absent_in_toml_falls_back_to_default(tmp_path: Path):
    cfg_file = tmp_path / "trader_no_model_id.toml"
    cfg_file.write_text(
        """
[trader]
domain = "equities"
mode = "paper"
""".strip()
    )
    loaded = load_config(cfg_file)
    assert loaded.trader.model_id == ""
    assert loaded.trader.domain == "equities"
