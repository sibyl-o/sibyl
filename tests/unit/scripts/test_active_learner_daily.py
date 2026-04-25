"""Unit tests for scripts/active_learner_daily.py.

Synthetic predictions → entropy → top-K extraction → JSONL output.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = REPO_ROOT / "scripts" / "active_learner_daily.py"

spec = importlib.util.spec_from_file_location("active_learner_daily", SCRIPT_PATH)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
# dataclasses(frozen=True) consults sys.modules during decoration; the
# module must be registered before exec_module or we get a cryptic
# AttributeError on Python 3.13.
sys.modules["active_learner_daily"] = mod
try:
    spec.loader.exec_module(mod)
except ImportError as exc:  # noqa: BLE001
    pytest.skip(f"active_learner_daily import failed: {exc}", allow_module_level=True)


# ── FillRecord ───────────────────────────────────────────────────────────


class TestFillRecord:
    def test_from_dict_valid(self) -> None:
        rec = mod.FillRecord.from_dict(
            {
                "trade_id": "T1",
                "timestamp": "2026-04-24T10:00:00",
                "contract": "KXBTC-2026APR25",
                "predicted_prob": 0.55,
            }
        )
        assert rec is not None
        assert rec.trade_id == "T1"
        assert rec.predicted_prob == pytest.approx(0.55)

    def test_from_dict_aliases(self) -> None:
        """contract_id, ts, model_prob aliases recognized."""
        rec = mod.FillRecord.from_dict(
            {
                "trade_id": "T2",
                "ts": "2026-04-24T10:00:00",
                "contract_id": "KXETH-X",
                "model_prob": 0.5,
            }
        )
        assert rec is not None
        assert rec.contract == "KXETH-X"
        assert rec.timestamp == "2026-04-24T10:00:00"

    @pytest.mark.parametrize(
        "raw",
        [
            {"trade_id": "T", "timestamp": "ts", "contract": "C"},  # no prob
            {"trade_id": "T", "timestamp": "ts", "contract": "C", "predicted_prob": 1.5},
            {"trade_id": "T", "timestamp": "ts", "contract": "C", "predicted_prob": -0.1},
            {"timestamp": "ts", "contract": "C", "predicted_prob": 0.5},  # no id
            {"trade_id": "T", "contract": "C", "predicted_prob": 0.5},  # no ts
            {"trade_id": "T", "timestamp": "ts", "predicted_prob": 0.5},  # no contract
        ],
    )
    def test_from_dict_invalid(self, raw: dict) -> None:
        assert mod.FillRecord.from_dict(raw) is None


# ── load_fills ───────────────────────────────────────────────────────────


class TestLoadFills:
    def test_loads_jsonl(self, tmp_path: Path) -> None:
        f = tmp_path / "fills.jsonl"
        f.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "trade_id": "T1",
                            "timestamp": "ts1",
                            "contract": "C1",
                            "predicted_prob": 0.5,
                        }
                    ),
                    json.dumps(
                        {
                            "trade_id": "T2",
                            "timestamp": "ts2",
                            "contract": "C2",
                            "predicted_prob": 0.9,
                        }
                    ),
                ]
            )
        )
        fills = mod._load_fills(f)
        assert len(fills) == 2
        assert {fill.trade_id for fill in fills} == {"T1", "T2"}

    def test_loads_json_list(self, tmp_path: Path) -> None:
        f = tmp_path / "fills.json"
        f.write_text(
            json.dumps(
                [
                    {
                        "trade_id": "T1",
                        "timestamp": "ts1",
                        "contract": "C1",
                        "predicted_prob": 0.5,
                    }
                ]
            )
        )
        fills = mod._load_fills(f)
        assert len(fills) == 1

    def test_skips_malformed(self, tmp_path: Path) -> None:
        f = tmp_path / "fills.jsonl"
        f.write_text(
            "\n".join(
                [
                    "not-json",
                    json.dumps(
                        {
                            "trade_id": "T1",
                            "timestamp": "ts1",
                            "contract": "C1",
                            "predicted_prob": 0.5,
                        }
                    ),
                    json.dumps({"trade_id": "T_bad", "predicted_prob": 0.5}),  # missing fields
                ]
            )
        )
        fills = mod._load_fills(f)
        assert len(fills) == 1
        assert fills[0].trade_id == "T1"

    def test_missing_file(self, tmp_path: Path) -> None:
        assert mod._load_fills(tmp_path / "absent.jsonl") == []

    def test_empty_file(self, tmp_path: Path) -> None:
        f = tmp_path / "empty.jsonl"
        f.write_text("")
        assert mod._load_fills(f) == []


# ── select_top_k_uncertain ───────────────────────────────────────────────


class TestSelectTopK:
    def _mk_fills(self, probs: list[float]) -> list:
        return [
            mod.FillRecord(
                trade_id=f"T{i}",
                timestamp=f"ts{i}",
                contract=f"C{i}",
                predicted_prob=p,
            )
            for i, p in enumerate(probs)
        ]

    def test_top_k_is_most_uncertain(self) -> None:
        # probs near 0.5 are highest-entropy.
        fills = self._mk_fills([0.05, 0.5, 0.95, 0.49, 0.99])
        out = mod.select_top_k_uncertain(fills, k=2)
        assert len(out) == 2
        # The top-2 should be the two near 0.5 (T1, T3) — order by
        # uncertainty descending.
        ids = {q["trade_id"] for q in out}
        assert ids == {"T1", "T3"}

    def test_uncertainty_score_is_entropy(self) -> None:
        fills = self._mk_fills([0.5])
        out = mod.select_top_k_uncertain(fills, k=1)
        assert len(out) == 1
        # H(0.5) = ln 2 ≈ 0.6931
        assert out[0]["uncertainty_score"] == pytest.approx(0.6931, abs=1e-3)

    def test_k_larger_than_pool(self) -> None:
        fills = self._mk_fills([0.4, 0.6])
        out = mod.select_top_k_uncertain(fills, k=10)
        assert len(out) == 2

    def test_empty_pool(self) -> None:
        assert mod.select_top_k_uncertain([], k=5) == []

    def test_operator_label_null(self) -> None:
        fills = self._mk_fills([0.5])
        out = mod.select_top_k_uncertain(fills, k=1)
        assert out[0]["operator_label"] is None

    def test_descending_order(self) -> None:
        # Confidence: 0.5 > 0.4 > 0.3 > 0.1 in entropy
        fills = self._mk_fills([0.1, 0.3, 0.4, 0.5])
        out = mod.select_top_k_uncertain(fills, k=4)
        scores = [q["uncertainty_score"] for q in out]
        assert scores == sorted(scores, reverse=True)


# ── write_queue ──────────────────────────────────────────────────────────


class TestWriteQueue:
    def test_writes_jsonl_atomically(self, tmp_path: Path) -> None:
        queries = [
            {
                "trade_id": "T1",
                "timestamp": "ts",
                "contract": "C",
                "predicted_prob": 0.5,
                "uncertainty_score": 0.69,
                "operator_label": None,
            }
        ]
        artifact = mod.write_queue(queries, tmp_path, "2026-04-24")
        assert artifact == tmp_path / "queries_2026-04-24.jsonl"
        assert artifact.exists()
        rows = [json.loads(line) for line in artifact.read_text().splitlines() if line.strip()]
        assert rows == queries
        # Tmp file cleaned up.
        assert not (tmp_path / "queries_2026-04-24.jsonl.tmp").exists()

    def test_creates_output_dir(self, tmp_path: Path) -> None:
        nested = tmp_path / "nested" / "out"
        artifact = mod.write_queue([], nested, "2026-04-24")
        assert artifact.parent == nested
        assert artifact.exists()


# ── run_daily integration ────────────────────────────────────────────────


class TestRunDaily:
    def test_end_to_end(self, tmp_path: Path) -> None:
        fills_file = tmp_path / "fills.jsonl"
        # 5 fills, vary uncertainty; top-3 should be around 0.5
        rows = [
            {
                "trade_id": f"T{i}",
                "timestamp": "2026-04-24T10:00:00",
                "contract": f"KXBTC-{i}",
                "predicted_prob": p,
            }
            for i, p in enumerate([0.05, 0.45, 0.55, 0.95, 0.50])
        ]
        fills_file.write_text("\n".join(json.dumps(r) for r in rows))

        out_dir = tmp_path / "queries"
        now = datetime(2026, 4, 24, tzinfo=UTC)
        summary = mod.run_daily(fills_file, out_dir, top_k=3, now=now)

        assert summary["status"] == "ok"
        assert summary["fills_loaded"] == 5
        assert summary["queries_written"] == 3
        assert summary["date"] == "2026-04-24"

        artifact = Path(summary["artifact"])
        assert artifact.exists()
        lines = [json.loads(line) for line in artifact.read_text().splitlines() if line]
        assert len(lines) == 3
        # All have null operator_label and required keys.
        for q in lines:
            assert q["operator_label"] is None
            assert set(q.keys()) >= {
                "trade_id",
                "timestamp",
                "contract",
                "predicted_prob",
                "uncertainty_score",
                "operator_label",
            }

    def test_no_fills_writes_empty_artifact(self, tmp_path: Path) -> None:
        empty = tmp_path / "empty.jsonl"
        empty.write_text("")
        out_dir = tmp_path / "queries"
        now = datetime(2026, 4, 24, tzinfo=UTC)
        summary = mod.run_daily(empty, out_dir, top_k=10, now=now)
        assert summary["queries_written"] == 0
        artifact = Path(summary["artifact"])
        assert artifact.exists()
        assert artifact.read_text() == ""
