"""Isolation tests for tournament ``model_id_filter`` (plan item #570).

The companion suite ``test_tournament_model_id_filter.py`` proves the
filter restricts the row set, that ``None`` is legacy "all rows", and
that the registry adapter / crypto alias forward it. This suite focuses
on the *isolation invariant* the v17 cohort depends on: when two
challengers score the **same** outcomes file with **different** filters,
neither one's Brier score can be perturbed by the other's rows.

That invariant is what lets TFT/Mamba/iTransformer/KAN/WaveNet share one
``validator_outcomes.jsonl`` yet land at distinct leaderboard positions.

Covered:
  * A filter selects only matching-``model_id`` outcomes (and the score
    reflects that subset alone).
  * ``model_id_filter=None`` consumes every domain row.
  * Two challengers with different filters scoring the same file stay
    isolated — each sees only its own rows, and adding a third model's
    rows moves neither score.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sibyl.research.tournament import score_round_for_binary_challenger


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
        "contract_id": f"KX{domain.upper()}-{model_id or 'legacy'}-{settled_at.isoformat()}",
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


def _score(outcomes_path: Path, *, name: str, as_of: datetime, model_id_filter: str | None):
    return score_round_for_binary_challenger(
        challenger_name=name,
        as_of=as_of.isoformat(),
        domain="crypto",
        outcomes_path=str(outcomes_path),
        model_id_filter=model_id_filter,
    )


class TestFilterSelectsMatchingOutcomes:
    def test_filter_keeps_only_matching_model_id(self, tmp_path: Path):
        now = datetime(2026, 4, 30, tzinfo=UTC)
        outcomes_path = tmp_path / "validator_outcomes.jsonl"
        # 3 perfectly-calibrated TFT rows + 5 anti-calibrated Mamba rows.
        rows = [
            _row(
                settled_at=now - timedelta(days=i + 1),
                predicted_prob=1.0,
                outcome=True,
                model_id="crypto_tft_v17",
            )
            for i in range(3)
        ]
        rows += [
            _row(
                settled_at=now - timedelta(days=i + 1),
                predicted_prob=0.0,
                outcome=True,
                model_id="crypto_mamba_v17",
            )
            for i in range(5)
        ]
        _write(outcomes_path, rows)

        result = _score(
            outcomes_path, name="crypto_tft_v17", as_of=now, model_id_filter="crypto_tft_v17"
        )
        # Only the 3 TFT rows count; perfect calibration → Brier=0 → ic=1.0.
        assert result.n_observations == 3
        assert result.ic == 1.0
        assert "model_id=crypto_tft_v17" in (result.notes or "")


class TestNoneConsumesAllRows:
    def test_none_filter_scores_every_domain_row(self, tmp_path: Path):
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
                predicted_prob=0.0,
                outcome=True,
                model_id="crypto_mamba_v17",
            ),
            _row(
                settled_at=now - timedelta(days=3),
                predicted_prob=0.5,
                outcome=False,
                # legacy producer — no model_id
            ),
        ]
        _write(outcomes_path, rows)

        result = _score(outcomes_path, name="crypto_v16b_baseline", as_of=now, model_id_filter=None)
        # All three rows scored regardless of model_id.
        assert result.n_observations == 3
        # Brier = mean(0, 1, 0.25) = 0.4167 → ic ≈ 0.5833, distinct from
        # either single-model subset, confirming the union was scored.
        assert result.ic is not None
        assert abs(result.ic - (1.0 - (0.0 + 1.0 + 0.25) / 3)) < 1e-9


class TestTwoChallengersStayIsolated:
    def test_distinct_filters_score_disjoint_subsets(self, tmp_path: Path):
        now = datetime(2026, 4, 30, tzinfo=UTC)
        outcomes_path = tmp_path / "validator_outcomes.jsonl"
        # TFT: 4 perfect rows → ic 1.0. Mamba: 4 maximally-wrong rows → ic 0.0.
        rows = [
            _row(
                settled_at=now - timedelta(days=i + 1),
                predicted_prob=1.0,
                outcome=True,
                model_id="crypto_tft_v17",
            )
            for i in range(4)
        ]
        rows += [
            _row(
                settled_at=now - timedelta(days=i + 1),
                predicted_prob=1.0,
                outcome=False,
                model_id="crypto_mamba_v17",
            )
            for i in range(4)
        ]
        _write(outcomes_path, rows)

        tft = _score(
            outcomes_path, name="crypto_tft_v17", as_of=now, model_id_filter="crypto_tft_v17"
        )
        mamba = _score(
            outcomes_path,
            name="crypto_mamba_v17",
            as_of=now,
            model_id_filter="crypto_mamba_v17",
        )

        # Each challenger sees only its own 4 rows — no cross-contamination.
        assert tft.n_observations == 4
        assert mamba.n_observations == 4
        # Disjoint subsets → opposite scores from the same file.
        assert tft.ic == 1.0
        assert mamba.ic == 0.0

    def test_third_model_rows_do_not_perturb_either_score(self, tmp_path: Path):
        now = datetime(2026, 4, 30, tzinfo=UTC)
        outcomes_path = tmp_path / "validator_outcomes.jsonl"
        tft_rows = [
            _row(
                settled_at=now - timedelta(days=i + 1),
                predicted_prob=0.8,
                outcome=True,
                model_id="crypto_tft_v17",
            )
            for i in range(3)
        ]
        kan_rows = [
            _row(
                settled_at=now - timedelta(days=i + 1),
                predicted_prob=0.2,
                outcome=True,
                model_id="crypto_kan_v17",
            )
            for i in range(3)
        ]

        # Baseline file: just TFT + KAN.
        _write(outcomes_path, tft_rows + kan_rows)
        tft_before = _score(
            outcomes_path, name="crypto_tft_v17", as_of=now, model_id_filter="crypto_tft_v17"
        )
        kan_before = _score(
            outcomes_path, name="crypto_kan_v17", as_of=now, model_id_filter="crypto_kan_v17"
        )

        # Inject a noisy third model (WaveNet) into the same file.
        wavenet_rows = [
            _row(
                settled_at=now - timedelta(days=i + 1),
                predicted_prob=0.0,
                outcome=True,
                model_id="crypto_wavenet_v17",
            )
            for i in range(10)
        ]
        _write(outcomes_path, tft_rows + kan_rows + wavenet_rows)
        tft_after = _score(
            outcomes_path, name="crypto_tft_v17", as_of=now, model_id_filter="crypto_tft_v17"
        )
        kan_after = _score(
            outcomes_path, name="crypto_kan_v17", as_of=now, model_id_filter="crypto_kan_v17"
        )

        # Neither TFT nor KAN moved when WaveNet's rows landed in the file.
        assert tft_after.n_observations == tft_before.n_observations == 3
        assert kan_after.n_observations == kan_before.n_observations == 3
        assert tft_after.ic == tft_before.ic
        assert kan_after.ic == kan_before.ic
        # And the two challengers remain distinct from each other.
        assert tft_after.ic != kan_after.ic
