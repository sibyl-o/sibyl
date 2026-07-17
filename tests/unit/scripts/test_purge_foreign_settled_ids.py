"""Purge script for foreign settled-set ids (#1268 item 2) — pure partition."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "purge_foreign_settled_ids.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("purge_foreign_settled_ids", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_partition_native_vs_foreign():
    mod = _load_module()
    ids = ["KXBTC-1", "KXETH-2", "KXCPI-3", "KXHIGHDEN-4"]
    native, foreign = mod._partition(ids, ("KXBTC", "KXETH"))
    assert native == ["KXBTC-1", "KXETH-2"]
    assert foreign == ["KXCPI-3", "KXHIGHDEN-4"]


def test_purge_dry_run_does_not_write(tmp_path):
    mod = _load_module()
    p = tmp_path / "paper_crypto_state_settled_contracts.json"
    p.write_text(json.dumps({"settled": ["KXBTC-1", "KXCPI-2"]}))
    n = mod._purge_one(p, ("KXBTC", "KXETH"), apply=False)
    assert n == 1  # one foreign
    # unchanged on dry-run
    assert json.loads(p.read_text())["settled"] == ["KXBTC-1", "KXCPI-2"]


def test_purge_apply_writes_native_only(tmp_path):
    mod = _load_module()
    p = tmp_path / "paper_crypto_state_settled_contracts.json"
    p.write_text(json.dumps({"settled": ["KXCPI-2", "KXBTC-1", "KXETH-3"]}))
    mod._purge_one(p, ("KXBTC", "KXETH"), apply=True)
    assert json.loads(p.read_text())["settled"] == ["KXBTC-1", "KXETH-3"]  # sorted native


def test_purge_no_foreign_is_noop(tmp_path):
    mod = _load_module()
    p = tmp_path / "s.json"
    p.write_text(json.dumps({"settled": ["KXBTC-1"]}))
    assert mod._purge_one(p, ("KXBTC",), apply=True) == 0
