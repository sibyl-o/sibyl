"""Tests for the options chain service universe resolution (#46).

The service is a freestanding script under scripts/, not a package module.
Tests load it via importlib so we don't need to add scripts/ to sys.path
in the normal test run.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

# Load scripts/options_chain_service.py as the module
# `options_chain_service` for these tests only.
_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "scripts" / "options_chain_service.py"


@pytest.fixture(scope="module")
def chain_service():
    spec = importlib.util.spec_from_file_location("options_chain_service", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["options_chain_service"] = module
    spec.loader.exec_module(module)
    return module


class TestLoadUniverseFile:
    def test_missing_file_returns_empty(self, chain_service, tmp_path):
        assert chain_service._load_universe_file(tmp_path / "nope.txt") == []

    def test_skips_blank_lines_and_comments(self, chain_service, tmp_path):
        f = tmp_path / "uni.txt"
        f.write_text("# header\n\nAAPL\n  msft  \n# inline\nNVDA\n")
        assert chain_service._load_universe_file(f) == ["AAPL", "MSFT", "NVDA"]

    def test_uppercases_lowercase_input(self, chain_service, tmp_path):
        # Symmetric with the Alpaca chain endpoint which is case-sensitive
        # on the underlying ticker — guarantees the producer never asks
        # for "aapl" by accident.
        f = tmp_path / "uni.txt"
        f.write_text("nvda\nMSFT\nGoogl\n")
        assert chain_service._load_universe_file(f) == ["NVDA", "MSFT", "GOOGL"]

    def test_repo_universe_loads(self, chain_service):
        # End-to-end check against the in-repo file. Light guard against
        # accidental deletion / truncation of configs/festina_universe.txt
        # (the universe is the operator-facing source of truth for what
        # the OCaml strategies score against).
        loaded = chain_service._load_universe_file(chain_service.FESTINA_UNIVERSE_FILE)
        assert len(loaded) > 50, (
            "festina_universe.txt should hold the Festina trading universe "
            f"(found {len(loaded)} entries)"
        )
        for t in loaded:
            assert t.isupper(), f"loader should uppercase, got {t!r}"
