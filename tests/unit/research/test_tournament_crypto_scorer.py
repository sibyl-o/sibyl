"""Tests for score_round_for_crypto_challenger — Brier-skill on validator outcomes."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sibyl.research.tournament import (
    score_round_for_binary_challenger,
    score_round_for_crypto_challenger,
)


def _row(
    *,
    domain: str = "crypto",
    settled_at: datetime,
    predicted_prob: float,
    outcome: bool,
    model_id: str | None = None,
) -> dict:
    row: dict = {
        "decided_at": settled_at.isoformat(),
        "settled_at": settled_at.isoformat(),
        "contract_id": f"KXBTC-{settled_at.isoformat()}",
        "domain": domain,
        "decision": "approve",
        "decision_confidence": 0.7,
        "decision_reasoning": "test",
        "suggested_quantity": 5,
        "signal_quantity": 5,
        "signal_predicted_prob": predicted_prob,
        "actual_outcome_yes": outcome,
        "outcome_correct": True,
        "realized_pnl_cents": 100 if outcome else -100,
        "from_cache": False,
    }
    if model_id is not None:
        row["model_id"] = model_id
    return row


def _write(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as fh:
        for row in rows:
            fh.write(json.dumps(row, default=str) + "\n")


class TestCryptoScorer:
    def test_perfect_calibration_yields_high_skill(self, tmp_path: Path):
        # All predictions match outcomes exactly → Brier=0 → ic=1.0
        now = datetime(2026, 4, 30, tzinfo=UTC)
        outcomes_path = tmp_path / "validator_outcomes.jsonl"
        rows = []
        for i in range(50):
            rows.append(
                _row(
                    settled_at=now - timedelta(days=i % 25),
                    predicted_prob=1.0 if i % 2 == 0 else 0.0,
                    outcome=(i % 2 == 0),
                )
            )
        _write(outcomes_path, rows)

        result = score_round_for_crypto_challenger(
            challenger_name="test",
            as_of=now.isoformat(),
            window_days=30,
            outcomes_path=str(outcomes_path),
        )
        assert result.ic is not None
        assert result.ic > 0.99  # essentially 1.0 for perfect calibration
        assert result.n_observations == 50
        # n_tickers = unique contract_ids; deterministic values means each
        # iteration gets a unique-by-timestamp contract_id
        assert result.n_tickers > 0

    def test_anti_calibrated_yields_low_skill(self, tmp_path: Path):
        # Predict 1.0 when outcome is 0 and vice versa → Brier=1 → ic=0
        now = datetime(2026, 4, 30, tzinfo=UTC)
        outcomes_path = tmp_path / "validator_outcomes.jsonl"
        rows = []
        for i in range(50):
            rows.append(
                _row(
                    settled_at=now - timedelta(days=i % 25),
                    predicted_prob=0.0 if i % 2 == 0 else 1.0,
                    outcome=(i % 2 == 0),  # opposite of the prediction
                )
            )
        _write(outcomes_path, rows)

        result = score_round_for_crypto_challenger(
            challenger_name="test",
            as_of=now.isoformat(),
            window_days=30,
            outcomes_path=str(outcomes_path),
        )
        assert result.ic is not None
        assert result.ic < 0.01  # essentially 0 for fully anti-calibrated

    def test_skips_non_crypto_domain(self, tmp_path: Path):
        now = datetime(2026, 4, 30, tzinfo=UTC)
        outcomes_path = tmp_path / "validator_outcomes.jsonl"
        # Equities + crypto rows mixed; crypto scorer should ignore equities
        rows = [
            _row(
                domain="equities",
                settled_at=now - timedelta(days=5),
                predicted_prob=0.6,
                outcome=True,
            )
            for _ in range(20)
        ] + [
            _row(
                domain="crypto",
                settled_at=now - timedelta(days=5),
                predicted_prob=0.7,
                outcome=True,
            )
            for _ in range(10)
        ]
        _write(outcomes_path, rows)

        result = score_round_for_crypto_challenger(
            challenger_name="test",
            as_of=now.isoformat(),
            window_days=30,
            outcomes_path=str(outcomes_path),
        )
        assert result.n_observations == 10  # only the crypto rows

    def test_window_filter_drops_old_rows(self, tmp_path: Path):
        now = datetime(2026, 4, 30, tzinfo=UTC)
        outcomes_path = tmp_path / "validator_outcomes.jsonl"
        # 5 rows in window, 5 rows out of window
        rows = [
            _row(settled_at=now - timedelta(days=i), predicted_prob=0.6, outcome=True)
            for i in range(5)
        ] + [
            _row(settled_at=now - timedelta(days=i + 60), predicted_prob=0.6, outcome=True)
            for i in range(5)
        ]
        _write(outcomes_path, rows)

        result = score_round_for_crypto_challenger(
            challenger_name="test",
            as_of=now.isoformat(),
            window_days=30,
            outcomes_path=str(outcomes_path),
        )
        assert result.n_observations == 5

    def test_too_few_observations_returns_none_ic(self, tmp_path: Path):
        now = datetime(2026, 4, 30, tzinfo=UTC)
        outcomes_path = tmp_path / "validator_outcomes.jsonl"
        # Only 1 row in window — below the n>=2 floor
        rows = [_row(settled_at=now - timedelta(days=5), predicted_prob=0.6, outcome=True)]
        _write(outcomes_path, rows)
        result = score_round_for_crypto_challenger(
            challenger_name="test",
            as_of=now.isoformat(),
            window_days=30,
            outcomes_path=str(outcomes_path),
        )
        assert result.ic is None
        assert result.n_observations == 1

    def test_missing_outcomes_file_returns_zero(self, tmp_path: Path):
        result = score_round_for_crypto_challenger(
            challenger_name="test",
            as_of="2026-04-30T00:00:00+00:00",
            outcomes_path=str(tmp_path / "no_such_file.jsonl"),
        )
        assert result.ic is None
        assert result.n_observations == 0
        assert "missing" in result.notes

    def test_invalid_as_of_returns_zero(self, tmp_path: Path):
        outcomes_path = tmp_path / "validator_outcomes.jsonl"
        outcomes_path.write_text("")
        result = score_round_for_crypto_challenger(
            challenger_name="test",
            as_of="not-a-timestamp",
            outcomes_path=str(outcomes_path),
        )
        assert result.ic is None
        assert "invalid as_of" in result.notes

    def test_model_id_filter_isolates_challenger(self, tmp_path: Path):
        """When model_id_filter is set, only rows tagged with that id count."""
        now = datetime(2026, 4, 30, tzinfo=UTC)
        outcomes_path = tmp_path / "validator_outcomes.jsonl"
        rows = []
        # 10 rows from challenger A (perfectly calibrated)
        for i in range(10):
            rows.append(
                _row(
                    settled_at=now - timedelta(days=i),
                    predicted_prob=1.0,
                    outcome=True,
                    model_id="crypto_v17_macro",
                )
            )
        # 10 rows from challenger B (perfectly anti-calibrated)
        for i in range(10):
            rows.append(
                _row(
                    settled_at=now - timedelta(days=i),
                    predicted_prob=0.0,
                    outcome=True,
                    model_id="crypto_v17_price_only",
                )
            )
        _write(outcomes_path, rows)

        # Score with filter for challenger A — should see only its 10 rows
        result_a = score_round_for_binary_challenger(
            challenger_name="crypto_v17_macro",
            as_of=now.isoformat(),
            domain="crypto",
            window_days=30,
            outcomes_path=str(outcomes_path),
            model_id_filter="crypto_v17_macro",
        )
        assert result_a.n_observations == 10
        assert result_a.ic is not None
        assert result_a.ic > 0.99  # perfectly calibrated → Brier ≈ 0

        # Score with filter for challenger B — sees only its 10 rows
        result_b = score_round_for_binary_challenger(
            challenger_name="crypto_v17_price_only",
            as_of=now.isoformat(),
            domain="crypto",
            window_days=30,
            outcomes_path=str(outcomes_path),
            model_id_filter="crypto_v17_price_only",
        )
        assert result_b.n_observations == 10
        assert result_b.ic is not None
        assert result_b.ic < 0.01  # anti-calibrated → Brier ≈ 1

    def test_model_id_filter_skips_untagged_rows(self, tmp_path: Path):
        """Outcomes lacking model_id are excluded when filter is set."""
        now = datetime(2026, 4, 30, tzinfo=UTC)
        outcomes_path = tmp_path / "validator_outcomes.jsonl"
        rows = [
            _row(settled_at=now - timedelta(days=i), predicted_prob=0.7, outcome=True)
            for i in range(5)
        ]
        _write(outcomes_path, rows)

        result = score_round_for_binary_challenger(
            challenger_name="crypto_v17_macro",
            as_of=now.isoformat(),
            domain="crypto",
            window_days=30,
            outcomes_path=str(outcomes_path),
            model_id_filter="crypto_v17_macro",
        )
        assert result.n_observations == 0
        assert result.ic is None  # insufficient observations

    def test_no_filter_preserves_legacy_behavior(self, tmp_path: Path):
        """Backwards-compat: model_id_filter=None counts all rows regardless of tag."""
        now = datetime(2026, 4, 30, tzinfo=UTC)
        outcomes_path = tmp_path / "validator_outcomes.jsonl"
        rows = []
        rows.extend(
            _row(settled_at=now - timedelta(days=i), predicted_prob=0.7, outcome=True)
            for i in range(5)
        )
        rows.extend(
            _row(
                settled_at=now - timedelta(days=i),
                predicted_prob=0.7,
                outcome=True,
                model_id="crypto_v17_macro",
            )
            for i in range(5)
        )
        _write(outcomes_path, rows)

        result = score_round_for_binary_challenger(
            challenger_name="any",
            as_of=now.isoformat(),
            domain="crypto",
            window_days=30,
            outcomes_path=str(outcomes_path),
            # model_id_filter omitted → None → no filter
        )
        assert result.n_observations == 10  # all rows count

    def test_malformed_rows_silently_skipped(self, tmp_path: Path):
        now = datetime(2026, 4, 30, tzinfo=UTC)
        outcomes_path = tmp_path / "validator_outcomes.jsonl"
        # Mix of valid + invalid JSON + missing fields
        with outcomes_path.open("w") as fh:
            fh.write("not valid json\n")
            for i in range(5):
                fh.write(
                    json.dumps(
                        _row(settled_at=now - timedelta(days=i), predicted_prob=0.7, outcome=True),
                        default=str,
                    )
                    + "\n"
                )
            fh.write("{}\n")  # empty object — missing all fields
            fh.write(json.dumps({"domain": "crypto", "settled_at": "bad"}) + "\n")

        result = score_round_for_crypto_challenger(
            challenger_name="test",
            as_of=now.isoformat(),
            window_days=30,
            outcomes_path=str(outcomes_path),
        )
        # Only the 5 well-formed crypto rows count
        assert result.n_observations == 5
        assert result.ic is not None
