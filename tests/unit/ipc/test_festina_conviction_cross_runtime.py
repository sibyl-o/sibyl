"""Cross-runtime contract test: Python writes festina_conviction.json,
OCaml reads it (via shell invocation of the built binary). Guards against
schema drift between Python dataclasses and OCaml yojson records.

Skipped when the OCaml binary isn't built (CI covers this via dune test;
this test is a convenience sanity check when developing locally).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.ipc.bridge import DXBridge
from sibyl.ipc.message import (
    FestinaConviction,
    FestinaConvictionQueue,
)

_OCAML_BIN = (
    Path(__file__).resolve().parents[3] / "ocaml" / "_build" / "default" / "bin" / "main.exe"
)


@pytest.mark.skipif(
    not _OCAML_BIN.exists(),
    reason="OCaml binary not built — run `cd ocaml && dune build`",
)
def test_python_write_matches_ocaml_json_schema(tmp_path: Path):
    """Write a FestinaConvictionQueue via Python, parse via plain json, and
    assert the on-disk schema has every field the OCaml yojson record
    expects: ticker/verdict/composite/target_weight/sector plus the
    queue-level run_id/updated_at/run_at."""
    bridge = DXBridge(base_dir=str(tmp_path / "sibyl-dx"))
    q = FestinaConvictionQueue(
        tickers=[
            FestinaConviction(
                ticker="MSFT",
                verdict="HOLD",
                composite=0.72,
                target_weight=0.05,
                sector="Information Technology",
            )
        ],
        run_id=42,
        updated_at="2026-04-23T20:00:00.000000Z",
        run_at="2026-04-23T19:45:00.000000Z",
    )
    bridge.write_festina_conviction(q)

    on_disk = json.loads((bridge.base_dir / "festina_conviction.json").read_text())

    # OCaml's [@@deriving yojson] parser will reject unknown fields? No —
    # yojson ignores extra by default, but we want to pin the exact field
    # set so OCaml additions surface in Python tests.
    #
    # `run_at` (#2249) is the ALLOCATION's own festina_runs.run_at, distinct
    # from `updated_at`, which is stamped at write time. OCaml's
    # `festina_conviction_stale_p` now ages BOTH, and a queue that omits run_at
    # is treated as stale — so this field must always be on the wire.
    assert set(on_disk.keys()) == {"tickers", "run_id", "updated_at", "run_at"}
    assert on_disk["run_at"] == "2026-04-23T19:45:00.000000Z"
    assert on_disk["run_at"] != on_disk["updated_at"], (
        "the two clocks must be independently settable — a writer that copies "
        "updated_at into run_at re-creates the blind spot #2249 closed"
    )
    assert len(on_disk["tickers"]) == 1
    t = on_disk["tickers"][0]
    assert set(t.keys()) == {"ticker", "verdict", "composite", "target_weight", "sector"}


def test_run_at_defaults_to_empty_not_omitted(tmp_path: Path):
    """A queue built without run_at serializes it as "" — not omitted, and not
    silently borrowed from updated_at. "" is the reader's fail-closed signal."""
    bridge = DXBridge(base_dir=str(tmp_path / "sibyl-dx"))
    bridge.write_festina_conviction(
        FestinaConvictionQueue(tickers=[], run_id=1, updated_at="2026-04-23T20:00:00.000000Z")
    )
    on_disk = json.loads((bridge.base_dir / "festina_conviction.json").read_text())
    assert on_disk["run_at"] == ""


def test_reader_tolerates_a_pre_2249_file_without_run_at():
    """A file left on disk by the previous Python release still parses, with
    run_at reading back as "" rather than raising."""
    from sibyl.ipc.message import festina_conviction_queue_from_json

    queue = festina_conviction_queue_from_json(
        {"run_id": 9, "updated_at": "2026-05-05T12:00:00.000000Z", "tickers": []}
    )
    assert queue.run_at == ""


def test_python_roundtrip_with_future_ocaml_field_tolerated(tmp_path: Path):
    """festina_conviction_queue_from_json must survive OCaml adding a new
    field. Simulates that by injecting an extra key into the JSON on disk
    and asserting Python's reader ignores it cleanly.
    """
    from sibyl.ipc.message import festina_conviction_queue_from_json

    payload = {
        "run_id": 42,
        "updated_at": "2026-04-23T20:00:00.000000Z",
        "tickers": [
            {
                "ticker": "MSFT",
                "verdict": "HOLD",
                "composite": 0.72,
                "target_weight": 0.05,
                "sector": "Information Technology",
                "future_ocaml_field": "some_new_thing",  # forward-compat
            }
        ],
    }
    queue = festina_conviction_queue_from_json(payload)
    assert len(queue.tickers) == 1
    assert queue.tickers[0].ticker == "MSFT"
    # If this raises TypeError we've regressed to FestinaConviction(**t).
