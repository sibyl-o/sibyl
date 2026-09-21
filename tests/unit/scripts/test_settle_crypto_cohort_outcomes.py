"""Tests for scripts/settle_crypto_cohort_outcomes.py.

Offline (no torch, no real parquet): a fake CryptoDataStore returns crafted
OHLCV so we can pin the look-ahead-safe spot selection + outcome math, and the
real ValidatorOutcomeRecorder writes to a tmp outcomes file we read back.
Covers the adversarial-review checklist: future-expiry skip, look-ahead spot
(end-filter picks the last bar <= expiry, not the latest), above/below outcome
correctness, idempotent re-run, missing-parquet skip leaves contract unsettled.
"""

from __future__ import annotations

import importlib.util
import json
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = REPO_ROOT / "scripts" / "settle_crypto_cohort_outcomes.py"

spec = importlib.util.spec_from_file_location("settle_crypto_cohort_outcomes", SCRIPT_PATH)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


# ── Fakes ────────────────────────────────────────────────────────────────


class _FakeStore:
    """Returns a BTC price series; honors the end= cutoff like the real store."""

    def __init__(self, frame: pd.DataFrame) -> None:
        self._frame = frame

    def load(self, asset, interval, start=None, end=None):  # noqa: ARG002
        df = self._frame
        if end is not None:
            df = df[df["timestamp"] <= end]
        return df


def _price_frame(rows: list[tuple[str, float]]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "timestamp": [pd.Timestamp(t, tz="UTC") for t, _ in rows],
            "close": [c for _, c in rows],
        }
    )


def _write_decisions(path: Path, contract_ids: list[str], strategy="v17_cohort_shadow") -> None:
    """Write cohort decision rows (one per (cid, model) — replays don't matter
    since the settler dedups by contract_id)."""
    with path.open("w") as fh:
        for cid in contract_ids:
            for model_id in ("crypto_tft_v17", "crypto_mamba_v17"):
                fh.write(
                    json.dumps(
                        {
                            "contract_id": cid,
                            "decision": "approve",
                            "reasoning": "shadow_record",
                            "signal": {
                                "strategy": strategy,
                                "model_id": model_id,
                                "model_prob": 0.4,
                                "side": "yes",
                            },
                        }
                    )
                    + "\n"
                )


def _patch_store(monkeypatch, frame: pd.DataFrame) -> None:
    monkeypatch.setattr(
        "sibyl.domains.crypto.data.store.CryptoDataStore",
        lambda *a, **k: _FakeStore(frame),
    )


# A BTC series spanning Jan 2026; the bar AT expiry (2026-01-10) closes 50000,
# a LATER bar closes 99999 — the latter must NOT be used (look-ahead).
_FRAME = _price_frame(
    [
        ("2026-01-08T23:59:00", 48000.0),
        ("2026-01-10T23:59:00", 50000.0),  # the expiry bar
        ("2026-01-12T23:59:00", 99999.0),  # post-expiry — leak trap
    ]
)
# Expiry 2026-01-10 for both. The DIRECTION is not in the ticker — since #2283
# the settler reads it from the venue's `strike_type` (published into the scan
# cache by `_venue_geometry` below), because the `T`/`B` letter names the rung,
# not the side that settles YES.
_CID_ABOVE = "KXBTC-260110-T49000"  # strike_type greater; spot 50000 > 49000 → YES
_CID_BELOW = "KXBTC-260110-B49000"  # strike_type less; spot 50000 not < 49000 → NO
# Both of the above have letter AGREEING with venue type (T=greater, B=less), so
# together they cannot tell a venue-reader from a letter-reader. This one
# disagrees: a `T` the venue calls `less`. Under the deleted heuristic it is
# "above" and spot 50000 > 51000 is NO; read from the venue it is "below" and
# spot 50000 < 51000 is YES. Opposite answers from the same inputs.
#
# It is also the majority shape: of the live ledger's `T` rows, 11,197 are
# `less` against 8,855 `greater`.
_CID_T_LESS = "KXBTC-260110-T51000"  # strike_type less; spot 50000 < 51000 → YES
_AFTER_EXPIRY = datetime(2026, 2, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _no_stale_geometry():
    """No test starts with geometry it did not ask for (the cache is global)."""
    from sibyl.domains.crypto.bracket_scan import clear_scanned_markets

    clear_scanned_markets()
    yield
    clear_scanned_markets()


@pytest.fixture
def _venue_geometry(_no_stale_geometry):
    """Publish both contracts' venue geometry into the process-global scan cache.

    Depends on ``_no_stale_geometry`` explicitly so the clear provably runs
    BEFORE this registration rather than by autouse-ordering luck.
    """
    from sibyl.domains.crypto.bracket_scan import register_scanned_markets

    register_scanned_markets(
        [
            {"ticker": _CID_ABOVE, "strike_type": "greater", "floor_strike": 49000},
            {"ticker": _CID_BELOW, "strike_type": "less", "cap_strike": 49000},
            {"ticker": _CID_T_LESS, "strike_type": "less", "cap_strike": 51000},
        ]
    )


def test_the_fixtures_include_a_letter_type_disagreement():
    """Without one, this file cannot tell the venue from the ticker letter.

    ``_CID_ABOVE``/``_CID_BELOW`` both have the letter agreeing with the venue
    type, so a settler that had gone back to reading the letter would satisfy
    both. That is the #2283 defect passing its own regression test.
    """
    letter_of = {"T": "greater", "B": "less"}
    fixtures = {_CID_ABOVE: "greater", _CID_BELOW: "less", _CID_T_LESS: "less"}
    disagreements = [
        cid for cid, st in fixtures.items() if letter_of[cid.rsplit("-", 1)[1][0]] != st
    ]
    assert disagreements, "every fixture's letter agrees with its venue strike_type"


def _outcomes(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(ln) for ln in path.read_text().splitlines() if ln.strip()]


class TestSettle:
    def test_without_venue_geometry_nothing_settles(self, tmp_path, monkeypatch):
        """#2283: an expired contract whose direction is unknown is NOT settled.

        Settling it would mean writing an outcome derived from the ticker letter
        into the append-only outcomes file, which is the defect: a guessed
        direction scores a different event than the venue settled. The contract
        stays unsettled and is counted, so the gap is visible in the summary.
        """
        _patch_store(monkeypatch, _FRAME)
        dec = tmp_path / "d.jsonl"
        out = tmp_path / "o.jsonl"
        ckpt = tmp_path / "c.json"
        _write_decisions(dec, [_CID_ABOVE])

        counts = mod.settle(
            data_dir="x",
            decisions_path=dec,
            outcomes_path=out,
            checkpoint_path=ckpt,
            now=_AFTER_EXPIRY,
        )
        assert counts["settled_now"] == 0
        assert counts["unparseable"] == 1
        assert _outcomes(out) == []

    def test_above_outcome_yes_lookahead_safe(self, tmp_path, monkeypatch, _venue_geometry):
        _patch_store(monkeypatch, _FRAME)
        dec = tmp_path / "decisions.jsonl"
        out = tmp_path / "outcomes.jsonl"
        ckpt = tmp_path / "ckpt.json"
        _write_decisions(dec, [_CID_ABOVE])

        counts = mod.settle(
            data_dir="x",
            decisions_path=dec,
            outcomes_path=out,
            checkpoint_path=ckpt,
            now=_AFTER_EXPIRY,
        )
        assert counts["settled_now"] == 1
        rows = _outcomes(out)
        # One outcome row per decision row for the contract (2 model_ids).
        assert len(rows) == 2
        # spot=50000 (the expiry bar, NOT the 99999 post-expiry bar) > 49000 → YES.
        assert all(r["actual_outcome_yes"] is True for r in rows)
        assert {r["model_id"] for r in rows} == {"crypto_tft_v17", "crypto_mamba_v17"}

    def test_a_T_ticker_the_venue_calls_less_settles_on_the_venue(
        self, tmp_path, monkeypatch, _venue_geometry
    ):
        """The disagreement case — the only one here with discriminating power.

        `_CID_T_LESS` prints `T` and the venue calls it `less`, cap 51000. The
        expiry spot is 50000, which is BELOW the cap, so it settles YES. A
        settler reading the letter would call it "above", ask 50000 > 51000, and
        write NO — the exact complement, into an append-only outcomes file the
        tournament scorer reads.
        """
        _patch_store(monkeypatch, _FRAME)
        dec = tmp_path / "d.jsonl"
        out = tmp_path / "o.jsonl"
        ckpt = tmp_path / "c.json"
        _write_decisions(dec, [_CID_T_LESS])
        counts = mod.settle(
            data_dir="x",
            decisions_path=dec,
            outcomes_path=out,
            checkpoint_path=ckpt,
            now=_AFTER_EXPIRY,
        )
        assert counts["settled_now"] == 1
        rows = _outcomes(out)
        assert rows, "nothing settled, so the assertion below would be vacuous"
        assert all(r["actual_outcome_yes"] is True for r in rows), (
            "spot 50000 is below the venue cap 51000, so a `less` tail settles YES; "
            "NO means the direction came from the `T` letter"
        )

    def test_below_outcome_no(self, tmp_path, monkeypatch, _venue_geometry):
        _patch_store(monkeypatch, _FRAME)
        dec = tmp_path / "d.jsonl"
        out = tmp_path / "o.jsonl"
        ckpt = tmp_path / "c.json"
        _write_decisions(dec, [_CID_BELOW])
        mod.settle(
            data_dir="x",
            decisions_path=dec,
            outcomes_path=out,
            checkpoint_path=ckpt,
            now=_AFTER_EXPIRY,
        )
        rows = _outcomes(out)
        assert rows and all(r["actual_outcome_yes"] is False for r in rows)

    def test_future_expiry_skipped(self, tmp_path, monkeypatch, _venue_geometry):
        _patch_store(monkeypatch, _FRAME)
        dec = tmp_path / "d.jsonl"
        out = tmp_path / "o.jsonl"
        ckpt = tmp_path / "c.json"
        _write_decisions(dec, [_CID_ABOVE])
        # now is BEFORE the 2026-01-10 expiry → must not settle.
        counts = mod.settle(
            data_dir="x",
            decisions_path=dec,
            outcomes_path=out,
            checkpoint_path=ckpt,
            now=datetime(2026, 1, 1, tzinfo=UTC),
        )
        assert counts["future_expiry"] == 1
        assert counts["settled_now"] == 0
        assert _outcomes(out) == []

    def test_idempotent_rerun_writes_zero_new(self, tmp_path, monkeypatch, _venue_geometry):
        _patch_store(monkeypatch, _FRAME)
        dec = tmp_path / "d.jsonl"
        out = tmp_path / "o.jsonl"
        ckpt = tmp_path / "c.json"
        _write_decisions(dec, [_CID_ABOVE])
        first = mod.settle(
            data_dir="x",
            decisions_path=dec,
            outcomes_path=out,
            checkpoint_path=ckpt,
            now=_AFTER_EXPIRY,
        )
        n_after_first = len(_outcomes(out))
        second = mod.settle(
            data_dir="x",
            decisions_path=dec,
            outcomes_path=out,
            checkpoint_path=ckpt,
            now=_AFTER_EXPIRY,
        )
        assert first["settled_now"] == 1
        assert second["settled_now"] == 0
        assert second["already_settled"] == 1
        assert len(_outcomes(out)) == n_after_first  # no duplicate rows

    def test_missing_spot_leaves_unsettled(self, tmp_path, monkeypatch, _venue_geometry):
        # Store has NO bar at/before the expiry → no spot → skip, not checkpoint.
        empty_frame = _price_frame([("2026-03-01T00:00:00", 60000.0)])  # all AFTER expiry
        _patch_store(monkeypatch, empty_frame)
        dec = tmp_path / "d.jsonl"
        out = tmp_path / "o.jsonl"
        ckpt = tmp_path / "c.json"
        _write_decisions(dec, [_CID_ABOVE])
        counts = mod.settle(
            data_dir="x",
            decisions_path=dec,
            outcomes_path=out,
            checkpoint_path=ckpt,
            now=_AFTER_EXPIRY,
        )
        assert counts["no_spot"] == 1
        assert counts["settled_now"] == 0
        # NOT checkpointed → a later run (once data lands) can still settle it.
        assert not ckpt.exists() or _CID_ABOVE not in mod._load_checkpoint(ckpt)

    def test_non_cohort_decisions_ignored(self, tmp_path, monkeypatch):
        _patch_store(monkeypatch, _FRAME)
        dec = tmp_path / "d.jsonl"
        out = tmp_path / "o.jsonl"
        ckpt = tmp_path / "c.json"
        # Production (non-cohort) strategy must be skipped.
        _write_decisions(dec, [_CID_ABOVE], strategy="directional")
        counts = mod.settle(
            data_dir="x",
            decisions_path=dec,
            outcomes_path=out,
            checkpoint_path=ckpt,
            now=_AFTER_EXPIRY,
        )
        assert counts["cohort_contracts"] == 0
        assert counts["settled_now"] == 0


class TestCheckpoint:
    def test_round_trip(self, tmp_path):
        p = tmp_path / "ck.json"
        mod._save_checkpoint(p, {"a", "b"})
        assert mod._load_checkpoint(p) == {"a", "b"}

    def test_corrupt_checkpoint_starts_fresh(self, tmp_path):
        p = tmp_path / "ck.json"
        p.write_text("{not json")
        assert mod._load_checkpoint(p) == set()
