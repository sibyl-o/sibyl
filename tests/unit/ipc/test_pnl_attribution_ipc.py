"""Tests for the Greeks-decomposed P&L attribution IPC reader (ADR-012 D4).

OCaml's ``trading/pnl_attribution.ml`` publishes ``pnl_attribution.json``; the
Python ML layer reads it as a book-level feature (theta-carry vs directional vs
vol). The OCaml write side + accumulator are covered by
``ocaml/test/test_pnl_attribution.ml``.
"""

from __future__ import annotations

import json

from sibyl.ipc.bridge import DXBridge
from sibyl.ipc.message import PnlAttributionIPC, pnl_attribution_ipc_from_json

_SAMPLE = {
    "date": "2026-05-29",
    "total_pnl_cents": 100,
    "delta_pnl_cents": 60,
    "gamma_pnl_cents": 10,
    "theta_pnl_cents": 20,
    "vega_pnl_cents": 5,
    "residual_cents": 5,
    "cumulative_delta_cents": 60,
    "cumulative_gamma_cents": 10,
    "cumulative_theta_cents": 20,
    "cumulative_vega_cents": 5,
    "n_days": 1,
    "updated_at": "2026-05-29T00:00:00Z",
}


def test_from_json_parses_all_fields() -> None:
    m = pnl_attribution_ipc_from_json(_SAMPLE)
    assert isinstance(m, PnlAttributionIPC)
    assert m.total_pnl_cents == 100
    assert m.theta_pnl_cents == 20
    assert m.cumulative_theta_cents == 20
    assert m.n_days == 1
    assert m.date == "2026-05-29"


def test_read_pnl_attribution_roundtrip(tmp_path) -> None:
    (tmp_path / "pnl_attribution.json").write_text(json.dumps(_SAMPLE))
    bridge = DXBridge(base_dir=str(tmp_path))
    m = bridge.read_pnl_attribution()
    assert m is not None
    assert m.total_pnl_cents == 100
    assert m.residual_cents == 5
    assert m.cumulative_delta_cents == 60


def test_read_pnl_attribution_absent_returns_none(tmp_path) -> None:
    bridge = DXBridge(base_dir=str(tmp_path))
    assert bridge.read_pnl_attribution() is None
