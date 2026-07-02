"""Tests for the model_id_filter substrate (plan item #2).

The binary scorer used to consume every outcome in the domain — so all
crypto challengers got the same Brier score. With model_id_filter, each
challenger scores only rows whose ``model_id`` matches its filter, which
is the substrate the v17 cohort (TFT/Mamba/iTransformer/KAN/WaveNet)
needs to differentiate from each other on the leaderboard.

These tests cover:
  * The filter restricts the row set as expected.
  * filter=None preserves legacy "all rows in the domain" behavior.
  * Rows missing model_id are dropped when a filter is set (only models
    that explicitly tagged their predictions can attribute outcomes).
  * The registry adapter forwards the filter from payload.
  * The crypto backwards-compat alias forwards the filter too.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sibyl.research.tournament import (
    ChallengerSpec,
    score_round_for_binary_challenger,
    score_round_for_crypto_challenger,
)
from sibyl.research.tournament_registry import get_scorer


def _row(
    *,
    domain: str = "crypto",
    settled_at: datetime,
    predicted_prob: float,
    outcome: bool,
    model_id: str | None = None,
) -> dict:
    row = {
        "settled_at": settled_at.isoformat(),
        "contract_id": f"KX{domain.upper()}-{settled_at.isoformat()}",
        "domain": domain,
        "side": "yes",
        "signal_predicted_prob": predicted_prob,
        # ADR-021 #24: the scorer reads yes_prob fail-closed; yes-side rows
        # carry yes_prob == signal_predicted_prob.
        "yes_prob": predicted_prob,
        "actual_outcome_yes": outcome,
        "realized_pnl_cents": 100 if outcome else -100,
    }
    if model_id is not None:
        row["model_id"] = model_id
    return row


def _write(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as fh:
        for r in rows:
            fh.write(json.dumps(r, default=str) + "\n")


class TestChallengerSpecModelIdFilter:
    def test_default_is_none(self):
        spec = ChallengerSpec(name="crypto_v16b_baseline")
        assert spec.model_id_filter is None

    def test_round_trips_on_construction(self):
        spec = ChallengerSpec(name="crypto_tft_v17", model_id_filter="crypto_tft_v17")
        assert spec.model_id_filter == "crypto_tft_v17"


class TestModelIdFilter:
    def test_filter_excludes_other_model_ids(self, tmp_path: Path):
        now = datetime(2026, 4, 30, tzinfo=UTC)
        outcomes_path = tmp_path / "validator_outcomes.jsonl"
        rows = []
        # 4 well-calibrated rows from TFT
        for i in range(4):
            rows.append(
                _row(
                    settled_at=now - timedelta(days=i + 1),
                    predicted_prob=1.0,
                    outcome=True,
                    model_id="crypto_tft_v17",
                )
            )
        # 4 badly-calibrated rows from Mamba (should NOT pollute TFT's score)
        for i in range(4):
            rows.append(
                _row(
                    settled_at=now - timedelta(days=i + 1),
                    predicted_prob=0.0,
                    outcome=True,
                    model_id="crypto_mamba_v17",
                )
            )
        _write(outcomes_path, rows)

        result = score_round_for_binary_challenger(
            challenger_name="crypto_tft_v17",
            as_of=now.isoformat(),
            domain="crypto",
            outcomes_path=str(outcomes_path),
            model_id_filter="crypto_tft_v17",
        )
        # TFT scored alone, perfect calibration → Brier=0 → ic=1.0
        assert result.n_observations == 4
        assert result.ic == 1.0
        assert "model_id=crypto_tft_v17" in (result.notes or "")

    def test_no_filter_consumes_all_domain_rows(self, tmp_path: Path):
        now = datetime(2026, 4, 30, tzinfo=UTC)
        outcomes_path = tmp_path / "validator_outcomes.jsonl"
        rows = [
            _row(
                settled_at=now - timedelta(days=1),
                predicted_prob=1.0,
                outcome=True,
                model_id="crypto_tft_v17",
            ),
            _row(
                settled_at=now - timedelta(days=2),
                predicted_prob=0.5,
                outcome=True,
                model_id="crypto_mamba_v17",
            ),
            _row(
                settled_at=now - timedelta(days=3),
                predicted_prob=0.5,
                outcome=False,
                # No model_id — legacy producer
            ),
        ]
        _write(outcomes_path, rows)

        result = score_round_for_binary_challenger(
            challenger_name="crypto_v16b_baseline",
            as_of=now.isoformat(),
            domain="crypto",
            outcomes_path=str(outcomes_path),
            model_id_filter=None,
        )
        # All 3 rows scored regardless of model_id
        assert result.n_observations == 3

    def test_filter_drops_rows_missing_model_id(self, tmp_path: Path):
        now = datetime(2026, 4, 30, tzinfo=UTC)
        outcomes_path = tmp_path / "validator_outcomes.jsonl"
        # Only legacy rows (no model_id field)
        rows = [
            _row(settled_at=now - timedelta(days=i + 1), predicted_prob=0.5, outcome=True)
            for i in range(5)
        ]
        _write(outcomes_path, rows)

        result = score_round_for_binary_challenger(
            challenger_name="crypto_tft_v17",
            as_of=now.isoformat(),
            domain="crypto",
            outcomes_path=str(outcomes_path),
            model_id_filter="crypto_tft_v17",
        )
        # No rows match the filter → degenerate
        assert result.n_observations == 0
        assert result.ic is None


class TestCryptoAliasForwardsFilter:
    def test_alias_passes_filter_through(self, tmp_path: Path):
        now = datetime(2026, 4, 30, tzinfo=UTC)
        outcomes_path = tmp_path / "validator_outcomes.jsonl"
        rows = [
            _row(
                settled_at=now - timedelta(days=i + 1),
                predicted_prob=1.0,
                outcome=True,
                model_id="crypto_tft_v17",
            )
            for i in range(3)
        ]
        # Add a noise row from a different model the filter must drop
        rows.append(
            _row(
                settled_at=now - timedelta(days=1),
                predicted_prob=0.0,
                outcome=True,
                model_id="crypto_other",
            )
        )
        _write(outcomes_path, rows)

        result = score_round_for_crypto_challenger(
            challenger_name="crypto_tft_v17",
            as_of=now.isoformat(),
            outcomes_path=str(outcomes_path),
            model_id_filter="crypto_tft_v17",
        )
        assert result.n_observations == 3
        assert result.ic == 1.0


class TestRegistryAdapterForwardsFilter:
    def test_crypto_adapter_picks_up_payload_filter(self, tmp_path: Path):
        now = datetime(2026, 4, 30, tzinfo=UTC)
        outcomes_path = tmp_path / "validator_outcomes.jsonl"
        rows = [
            _row(
                settled_at=now - timedelta(days=i + 1),
                predicted_prob=1.0,
                outcome=True,
                model_id="crypto_kan_v17",
            )
            for i in range(3)
        ]
        rows.append(
            _row(
                settled_at=now - timedelta(days=1),
                predicted_prob=0.0,
                outcome=True,
                model_id="crypto_wavenet_v17",
            )
        )
        _write(outcomes_path, rows)

        scorer = get_scorer("crypto")
        payload = {
            "challenger_name": "crypto_kan_v17",
            "outcomes_path": str(outcomes_path),
            "model_id_filter": "crypto_kan_v17",
        }
        result = scorer(payload, now.isoformat())
        # Only KAN rows; perfect calibration
        assert result.n_observations == 3
        assert result.ic == 1.0

    def test_crypto_adapter_omits_filter_when_absent(self, tmp_path: Path):
        # Without model_id_filter in payload, baseline scoring consumes all rows.
        now = datetime(2026, 4, 30, tzinfo=UTC)
        outcomes_path = tmp_path / "validator_outcomes.jsonl"
        rows = [
            _row(
                settled_at=now - timedelta(days=i + 1),
                predicted_prob=0.7,
                outcome=True,
                model_id="crypto_tft_v17",
            )
            for i in range(2)
        ]
        rows.extend(
            [
                _row(
                    settled_at=now - timedelta(days=i + 1),
                    predicted_prob=0.7,
                    outcome=True,
                    model_id="crypto_mamba_v17",
                )
                for i in range(2)
            ]
        )
        _write(outcomes_path, rows)

        scorer = get_scorer("crypto")
        payload = {
            "challenger_name": "crypto_v16b_baseline",
            "outcomes_path": str(outcomes_path),
        }
        result = scorer(payload, now.isoformat())
        # 4 rows total, all from any model_id
        assert result.n_observations == 4
