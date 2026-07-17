"""Settled-set contamination audit (#1268 item 2) — report-only, no write path."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "audit_settled_id_contamination.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("audit_settled_id_contamination", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_partition_native_vs_foreign():
    mod = _load_module()
    ids = ["KXBTC-1", "KXETH-2", "KXCPI-3", "KXHIGHDEN-4"]
    native, foreign = mod._partition(ids, ("KXBTC", "KXETH"))
    assert native == ["KXBTC-1", "KXETH-2"]
    assert foreign == ["KXCPI-3", "KXHIGHDEN-4"]


def test_audit_all_counts_foreign_and_never_writes(tmp_path, capsys):
    mod = _load_module()
    crypto = tmp_path / "paper_crypto_state_settled_contracts.json"
    payload = {"settled": ["KXBTC-1", "KXETH-2", "KXCPI-3", "KXHIGHDEN-4"]}
    crypto.write_text(json.dumps(payload))
    clean = tmp_path / "paper_mlb_state_settled_contracts.json"
    clean.write_text(json.dumps({"settled": ["KXMLBGAME-1"]}))

    total = mod.audit_all(tmp_path)
    assert total == 2  # KXCPI + KXHIGHDEN in the crypto book; mlb clean
    # report-only: the files are unchanged
    assert json.loads(crypto.read_text()) == payload
    out = capsys.readouterr().out
    assert "FOREIGN CONTAMINATION" in out and "paper_mlb" in out


def test_audit_unknown_domain_token_is_skipped(tmp_path, capsys):
    mod = _load_module()
    (tmp_path / "paper_futures_commodity_state_settled_contracts.json").write_text(
        json.dumps({"settled": ["MESM26"]})
    )
    total = mod.audit_all(tmp_path)
    assert total == 0  # no known family for 'futures_commodity' → skipped, not counted
    assert "no known native family" in capsys.readouterr().out


def test_script_has_no_write_path():
    # #1268 review: a prefix-based --apply could drop a native id (double-book);
    # the guard self-heals, so the tool is report-only by design.
    mod = _load_module()
    assert not hasattr(mod, "_purge_one")
    src = _SCRIPT.read_text()
    assert "--apply" not in src and "write_text" not in src
