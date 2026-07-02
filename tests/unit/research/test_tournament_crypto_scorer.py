"""Tests for score_round_for_crypto_challenger — Brier-skill on validator outcomes."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sibyl.research.tournament import score_round_for_crypto_challenger


def _row(
    *,
    domain: str = "crypto",
    settled_at: datetime,
    predicted_prob: float,
    outcome: bool,
    yes_prob: float | None = ...,  # type: ignore[assignment]
) -> dict:
    row = {
        "decided_at": settled_at.isoformat(),
        "settled_at": settled_at.isoformat(),
        "contract_id": f"KXBTC-{settled_at.isoformat()}",
        "domain": domain,
        "decision": "approve",
        "decision_confidence": 0.7,
        "decision_reasoning": "test",
        "suggested_quantity": 5,
        "signal_quantity": 5,
        "side": "yes",
        "signal_predicted_prob": predicted_prob,
        "actual_outcome_yes": outcome,
        "outcome_correct": True,
        "realized_pnl_cents": 100 if outcome else -100,
        "from_cache": False,
    }
    # ADR-021 #24: the scorer reads yes_prob (fail-closed). Default mirrors the
    # yes-side convention (yes_prob == signal_predicted_prob); pass None to
    # build a LEGACY row lacking the field.
    if yes_prob is ...:
        row["yes_prob"] = predicted_prob
    elif yes_prob is not None:
        row["yes_prob"] = yes_prob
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


class TestPredictionSpread:
    """D2 degeneracy-guard: the scorer measures prediction std so a hollow
    expert (pinned preds → deceptive Brier IC ~0.75) can be rejected."""

    def test_hollow_predictions_yield_zero_std(self, tmp_path: Path):
        # Every prediction pinned at 0.5 → population std exactly 0.0.
        now = datetime(2026, 4, 30, tzinfo=UTC)
        outcomes_path = tmp_path / "validator_outcomes.jsonl"
        rows = [
            _row(settled_at=now - timedelta(days=i % 25), predicted_prob=0.5, outcome=(i % 2 == 0))
            for i in range(40)
        ]
        _write(outcomes_path, rows)
        result = score_round_for_crypto_challenger(
            challenger_name="hollow",
            as_of=now.isoformat(),
            window_days=30,
            outcomes_path=str(outcomes_path),
        )
        assert result.pred_std == 0.0
        # A hollow expert still scores a deceptively-good Brier IC...
        assert result.ic is not None
        assert result.ic == pytest.approx(0.75, abs=0.01)  # 1 - (0.5-o)^2 = 0.75
        # ...but distinct fraction collapses to 1/n.
        assert result.pred_distinct_frac == pytest.approx(1 / 40)

    def test_varied_predictions_yield_healthy_std(self, tmp_path: Path):
        now = datetime(2026, 4, 30, tzinfo=UTC)
        outcomes_path = tmp_path / "validator_outcomes.jsonl"
        # Spread predictions across [0.05, 0.95] → std well above 0.05 floor.
        rows = []
        for i in range(40):
            p = 0.05 + (i % 19) * 0.05
            rows.append(
                _row(settled_at=now - timedelta(days=i % 25), predicted_prob=p, outcome=(p > 0.5))
            )
        _write(outcomes_path, rows)
        result = score_round_for_crypto_challenger(
            challenger_name="healthy",
            as_of=now.isoformat(),
            window_days=30,
            outcomes_path=str(outcomes_path),
        )
        assert result.pred_std is not None
        assert result.pred_std > 0.05
        assert result.pred_distinct_frac is not None
        assert result.pred_distinct_frac > 0.3

    def test_insufficient_data_leaves_std_none(self, tmp_path: Path):
        now = datetime(2026, 4, 30, tzinfo=UTC)
        outcomes_path = tmp_path / "validator_outcomes.jsonl"
        _write(outcomes_path, [_row(settled_at=now, predicted_prob=0.6, outcome=True)])  # n=1
        result = score_round_for_crypto_challenger(
            challenger_name="thin",
            as_of=now.isoformat(),
            window_days=30,
            outcomes_path=str(outcomes_path),
        )
        assert result.ic is None  # n<2
        assert result.pred_std is None
        assert result.pred_distinct_frac is None


class TestYesProbCoherence:
    """ADR-021 #24: the scorer reads yes_prob (the calibrated P(YES)) fail-closed.

    Legacy rows carrying only the SIDE-RELATIVE signal_predicted_prob are
    EXCLUDED from scoring and counted in the notes — never guessed at.
    """

    def test_legacy_rows_without_yes_prob_are_excluded_and_counted(self, tmp_path: Path):
        now = datetime(2026, 4, 30, tzinfo=UTC)
        outcomes_path = tmp_path / "validator_outcomes.jsonl"
        rows = [
            # 10 modern rows with yes_prob.
            _row(settled_at=now - timedelta(days=i % 20), predicted_prob=0.8, outcome=True)
            for i in range(10)
        ] + [
            # 7 legacy rows lacking yes_prob — would otherwise be scoreable.
            _row(
                settled_at=now - timedelta(days=i % 20),
                predicted_prob=0.8,
                outcome=True,
                yes_prob=None,
            )
            for i in range(7)
        ]
        _write(outcomes_path, rows)
        result = score_round_for_crypto_challenger(
            challenger_name="test",
            as_of=now.isoformat(),
            window_days=30,
            outcomes_path=str(outcomes_path),
        )
        assert result.n_observations == 10  # legacy rows are NOT scored
        assert "legacy_rows_excluded=7" in result.notes

    def test_all_legacy_window_reports_exclusion_not_bare_zero(self, tmp_path: Path):
        now = datetime(2026, 4, 30, tzinfo=UTC)
        outcomes_path = tmp_path / "validator_outcomes.jsonl"
        rows = [
            _row(
                settled_at=now - timedelta(days=i % 20),
                predicted_prob=0.8,
                outcome=True,
                yes_prob=None,
            )
            for i in range(5)
        ]
        _write(outcomes_path, rows)
        result = score_round_for_crypto_challenger(
            challenger_name="test",
            as_of=now.isoformat(),
            window_days=30,
            outcomes_path=str(outcomes_path),
        )
        assert result.ic is None
        assert result.n_observations == 0
        assert "legacy_rows_excluded=5" in result.notes

    def test_scores_yes_prob_not_signal_predicted_prob(self, tmp_path: Path):
        # A side='no' book: signal_predicted_prob is the bet-side confidence
        # (0.8) while the true P(YES) is 0.2 and the outcome is NO. Scoring
        # yes_prob yields Brier=(0.2-0)^2=0.04 → ic=0.96; scoring the legacy
        # field would have yielded Brier=0.64 → ic=0.36 (the live corruption).
        now = datetime(2026, 4, 30, tzinfo=UTC)
        outcomes_path = tmp_path / "validator_outcomes.jsonl"
        rows = [
            _row(
                settled_at=now - timedelta(days=i % 20),
                predicted_prob=0.8,
                outcome=False,
                yes_prob=0.2,
            )
            for i in range(10)
        ]
        _write(outcomes_path, rows)
        result = score_round_for_crypto_challenger(
            challenger_name="test",
            as_of=now.isoformat(),
            window_days=30,
            outcomes_path=str(outcomes_path),
        )
        assert result.ic == pytest.approx(0.96, abs=1e-9)
        assert "legacy_rows_excluded" not in result.notes
