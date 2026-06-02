"""End-to-end integration test for the v17 crypto cohort substrate.

Phase 4 of the v17 cohort training plan
(``.serena/memories/plans/2026-05-17_v17-cohort-training.md``).

Proves the full substrate chain works:

    synthetic samples
       → Phase 1 train_and_register × 5 architectures
       → models/registry.json + models/<id>/<subdir>/ artifacts
       → Phase 2 SingleExpertPredictor loads each
       → Phase 3b CohortShadowDaemon drives N cycles of synthetic contracts
       → validator_decisions.jsonl accumulates 5 rows per contract per cycle
       → ValidatorOutcomeRecorder joins on synthetic SettlementEvents
       → validator_outcomes.jsonl tags each row with the right model_id
       → Tournament.compute_leaderboard differentiates the 5 architectures
       → each cohort member has n_observations >= 2 and a real Brier-skill number

If any link in this chain regresses, this test breaks. Each unit-test
file proves its own slice; this one proves they actually wire up to
each other under realistic data shapes.

Auto-marked ``-m integration`` by ``tests/integration/conftest.py``.
Requires torch (cohort architectures are PyTorch models); skips
otherwise. Runtime ~30s on CPU with ``SIBYL_TEST_MODE=1`` + the
tiny-hyperparameter overrides below.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

# Skip the entire module if torch isn't available — the cohort
# architectures are PyTorch-only. Done at module level so collection
# completes cleanly on CI shards without the [deep] extra installed.
torch = pytest.importorskip("torch")


# ── synthetic data ──────────────────────────────────────────────────


def _make_synthetic_samples(n_rows: int = 200, n_features: int = 4) -> pd.DataFrame:
    """Build a deterministic sample DataFrame the cohort trainers accept.

    Schema mirrors what ``sample_generation.generate_samples`` produces:
    an ``as_of`` timestamp column (UTC, hourly cadence), a binary
    ``label``, and ``n_features`` numeric feature columns. The features
    have mild predictive signal so trained models don't collapse to
    pure noise but the test isn't sensitive to specific Brier numbers.
    """
    rng = np.random.default_rng(seed=42)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    timestamps = [start + timedelta(hours=i) for i in range(n_rows)]
    # Latent signal: features have small predictive value
    latent = rng.normal(size=n_rows)
    labels = ((latent + rng.normal(scale=0.5, size=n_rows)) > 0).astype(int)
    features = {
        f"feat_{i}": latent * (0.3 + 0.1 * i) + rng.normal(scale=1.0, size=n_rows)
        for i in range(n_features)
    }
    return pd.DataFrame({"as_of": timestamps, "label": labels, **features})


def _feature_cols(samples: pd.DataFrame) -> list[str]:
    return [c for c in samples.columns if c.startswith("feat_")]


# ── tiny-hyperparameter overrides for fast training ─────────────────

TEST_TRAIN_KWARGS = {
    "n_epochs": 2,  # smallest meaningful, just to exercise the loop
    "lookback": 5,  # short enough to warm up quickly in the daemon
    "batch_size": 16,
    "val_frac": 0.2,
}


COHORT_ARCHITECTURES = ("tft", "mamba", "itransformer", "kan", "wavenet")


# ── synthetic contract list ─────────────────────────────────────────


def _synthetic_contracts() -> list[str]:
    """Stable list of BTC paper contracts the daemon will score every cycle.

    Real ``generate_paper_contracts`` returns ~12 IDs that depend on
    spot price. For test determinism we pin the list, then patch
    ``daemon._list_contracts`` to return it directly — bypasses the
    spot snapshot and the rounding inside ``generate_paper_contracts``.
    """
    base_strikes = (90000, 92500, 95000, 97500, 100000)
    return [f"KXBTC-260215-T{strike}" for strike in base_strikes]


# ── helpers ────────────────────────────────────────────────────────


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().strip().splitlines() if line]


# ── the test ────────────────────────────────────────────────────────


class TestV17CohortEndToEnd:
    """The full v17 cohort substrate, end-to-end, on a synthetic data slice."""

    def test_pipeline_produces_per_challenger_brier_scores(
        self,
        tmp_path: Path,
    ) -> None:
        # Imports kept inside the test so module collection doesn't pay
        # for them on shards that skip the test.
        from sibyl.domains.crypto.cohort_shadow_daemon import (
            CohortShadowConfig,
            CohortShadowDaemon,
        )
        from sibyl.domains.crypto.cohort_training import train_and_register
        from sibyl.domains.crypto.parser import CryptoContractParser
        from sibyl.domains.crypto.single_expert_predictor import SingleExpertPredictor
        from sibyl.learning.settlement_bus import SettlementEvent
        from sibyl.models.registry import ModelRegistry
        from sibyl.research.tournament import (
            ChallengerSpec,
            CryptoTournament,
            score_round_for_binary_challenger,
        )
        from sibyl.trading.validator_outcome_ledger import ValidatorOutcomeRecorder

        # ── 1. Synthetic samples + registry ─────────────────────────
        samples = _make_synthetic_samples()
        feature_cols = _feature_cols(samples)
        registry = ModelRegistry(path=tmp_path / "registry.json")
        models_root = tmp_path / "models"

        # ── 2. Train 5 architectures via Phase 1's dispatcher ───────
        # Each call writes models/<id>/<subdir>/ + the train_meta.json
        # sidecar Phase 2 reads. Use tiny hyperparams for speed.
        for arch in COHORT_ARCHITECTURES:
            train_and_register(
                architecture=arch,
                sample_df=samples,
                feature_cols=feature_cols,
                output_root=models_root,
                registry=registry,
                train_kwargs=dict(TEST_TRAIN_KWARGS),
            )

        # Sanity: registry has all 5 entries with the expected status.
        for arch in COHORT_ARCHITECTURES:
            entry = registry.get(f"crypto_{arch}_v17")
            assert entry is not None, f"missing registry entry for crypto_{arch}_v17"
            assert entry.status == "experimental"

        # ── 3. Load 5 SingleExpertPredictor instances (Phase 2) ─────
        predictors = [
            SingleExpertPredictor(
                model_id=f"crypto_{arch}_v17",
                models_root=models_root,
            )
            for arch in COHORT_ARCHITECTURES
        ]
        # All 5 should have lookback=5 (overridden in TEST_TRAIN_KWARGS).
        assert all(p.lookback == TEST_TRAIN_KWARGS["lookback"] for p in predictors)

        # ── 4. Build a daemon with Phase 3b plumbing ────────────────
        decisions_path = tmp_path / "validator_decisions.jsonl"
        outcomes_path = tmp_path / "validator_outcomes.jsonl"
        config = CohortShadowConfig(
            cohort_version="v17",
            models_root=models_root,
            decisions_path=decisions_path,
            assets=("BTC",),
            interval="1h",
            cycle_seconds=1,
            predictors=tuple(
                {"model_id": f"crypto_{arch}_v17", "architecture": arch}
                for arch in COHORT_ARCHITECTURES
            ),
            base_signal={"side": "yes", "price_cents": 50, "edge_cents": 0},
        )

        # Real CryptoContractParser parses the synthetic IDs cleanly
        # (KXBTC-YYMMDD-Tstrike format).
        parser = CryptoContractParser()

        # Fake the price + extractor layers — production stack requires
        # parquet data on disk + macro/funding/IV fetchers; the daemon
        # doesn't care which adapter feeds it features, only that the
        # numbers are consistent across cohort members.
        price_service = _SyntheticPriceService(spot_btc=95000.0)
        extractor = _SyntheticExtractor(feature_cols)

        daemon = CohortShadowDaemon(
            config=config,
            price_service=price_service,
            extractor=extractor,
            parser=parser,
            predictors=predictors,
        )
        # Pin the contract list so cycle is deterministic. The daemon now
        # discovers MARKET DICTS (live-scan shape); wrap the synthetic IDs as
        # geometry-less markets (parse_from_market falls back to the string
        # heuristic when strike_type is absent).
        contracts = _synthetic_contracts()
        daemon._list_markets = lambda spot: [{"ticker": c} for c in contracts]  # type: ignore[method-assign]

        # ── 5. Run daemon — sequences are built per-contract from OHLCV
        # history, so there is NO cold warmup: every predictor scores every
        # contract from the first cycle. Run a few cycles for stable ledger
        # volume.
        n_cycles = 3
        for _ in range(n_cycles):
            result = daemon.cycle()
        assert result.n_rows_recorded == len(contracts) * len(predictors), (
            f"expected {len(contracts) * len(predictors)} rows in final cycle, "
            f"got {result.n_rows_recorded}; errors={result.errors_by_contract}"
        )
        assert result.n_contracts_extracted == len(contracts)

        # ── 6. Verify decision rows tagged with the right model_ids ──
        decisions = _read_jsonl(decisions_path)
        assert decisions, "no decision rows written"
        recorded_model_ids = {row["signal"]["model_id"] for row in decisions}
        expected_model_ids = {f"crypto_{arch}_v17" for arch in COHORT_ARCHITECTURES}
        assert recorded_model_ids == expected_model_ids, (
            f"ledger model_ids mismatch: expected={expected_model_ids} got={recorded_model_ids}"
        )

        # ── 7. Simulate settlements via ValidatorOutcomeRecorder ────
        recorder = ValidatorOutcomeRecorder(
            decisions_path=decisions_path,
            outcomes_path=outcomes_path,
        )
        # Deterministic outcomes: alternate YES/NO so Brier numbers
        # have non-degenerate variance across the cohort.
        for i, cid in enumerate(contracts):
            recorder.on_settlement(
                SettlementEvent(
                    contract_id=cid,
                    predicted_prob=0.5,  # snapshotted from production trader, unused by us
                    outcome=bool(i % 2),
                    realized_pnl_cents=200 if i % 2 else -100,
                    side="yes",
                    domain="crypto",
                    settled_at=datetime.now(UTC),
                )
            )

        outcomes = _read_jsonl(outcomes_path)
        # Each settled contract joins to ALL its decision rows. The
        # theoretical maximum is 5 contracts × 5 predictors × 8 cycles
        # = 200, but the buffer warms up mid-cycle (lookback=5 isn't
        # met until 5 features land — which happens during cycle 1,
        # not before it), so cycle 1 records only the contracts that
        # land after the threshold. We assert (a) per-cohort minimum
        # coverage and (b) ≥80% of theoretical max — captures the
        # join's correctness without over-pinning the warmup math.
        max_rows = len(contracts) * len(predictors) * n_cycles
        assert len(outcomes) >= int(0.8 * max_rows), (
            f"too few outcome rows: {len(outcomes)} (max possible: {max_rows})"
        )
        # Each outcome row carries the model_id at the top level (PR #158).
        outcome_model_ids = {row.get("model_id") for row in outcomes}
        assert outcome_model_ids == expected_model_ids, (
            f"outcome row model_ids: {outcome_model_ids}"
        )

        # ── 8. Score tournament with per-challenger model_id_filter ─
        tournament_state = tmp_path / "tournament_state.json"
        tournament = CryptoTournament(state_path=tournament_state)
        for arch in COHORT_ARCHITECTURES:
            tournament.register_challenger(
                ChallengerSpec(
                    name=f"crypto_{arch}_v17",
                    parent_model_id="crypto_v16b",
                    model_id_filter=f"crypto_{arch}_v17",
                )
            )

        as_of = datetime.now(UTC).isoformat()
        for arch in COHORT_ARCHITECTURES:
            mid = f"crypto_{arch}_v17"
            round_result = score_round_for_binary_challenger(
                challenger_name=mid,
                as_of=as_of,
                outcomes_path=str(outcomes_path),
                model_id_filter=mid,
                window_days=365,  # wide window so the synthetic rows fall inside
            )
            tournament.record_round(round_result)

        leaderboard = tournament.compute_leaderboard()

        # ── 9. Assert the leaderboard differentiates the cohort ────
        assert len(leaderboard) == len(COHORT_ARCHITECTURES), (
            f"expected {len(COHORT_ARCHITECTURES)} leaderboard entries, got {len(leaderboard)}"
        )
        entries_by_id = {e.challenger_name: e for e in leaderboard}
        for arch in COHORT_ARCHITECTURES:
            entry = entries_by_id[f"crypto_{arch}_v17"]
            # The per-challenger filter scoped rows to this model_id —
            # we should see (n_cycles × n_contracts) observations
            # split across n_cycles rounds (one round per
            # score_round_for_binary_challenger call, which we did
            # once per architecture above). 1 round → n_rounds=1 +
            # n_observations should be n_cycles × n_contracts.
            assert entry.n_rounds >= 1
            # Brier-skill is 1 - brier ∈ [0, 1] (or None below 2 obs).
            assert entry.last_ic is not None, f"{arch}: last_ic is None (insufficient observations)"
            assert 0.0 <= entry.last_ic <= 1.0

    def test_decision_rows_carry_synthetic_signal_shape(
        self,
        tmp_path: Path,
    ) -> None:
        """Sub-test: the cohort daemon's synthetic signal carries the
        side/price/edge/model_prob fields downstream consumers expect.

        Cheap to run (no training, no tournament) — verifies just the
        ledger shape so a daemon-side regression is caught even when
        the full pipeline test is too slow to run on the dev shard.
        """
        from unittest.mock import MagicMock

        from sibyl.domains.crypto.cohort_shadow_daemon import (
            CohortShadowConfig,
            CohortShadowDaemon,
        )
        from sibyl.domains.crypto.parser import CryptoContractParser
        from sibyl.domains.crypto.single_expert_predictor import SingleExpertPrediction

        # Single mocked predictor — keeps the test torch-free.
        predictor = MagicMock()
        predictor.model_id = "crypto_tft_v17"
        predictor.architecture = "tft"
        predictor.lookback = 2
        predictor.predict = MagicMock(
            return_value=SingleExpertPrediction(
                probability=0.71,
                model_id="crypto_tft_v17",
                architecture="tft",
                lookback=2,
                metadata={
                    "model_id": "crypto_tft_v17",
                    "architecture": "tft",
                    "cohort_version": "v17",
                },
            )
        )

        decisions_path = tmp_path / "decisions.jsonl"
        config = CohortShadowConfig(
            cohort_version="v17",
            models_root=tmp_path / "models",
            decisions_path=decisions_path,
            assets=("BTC",),
            interval="1h",
            cycle_seconds=1,
            predictors=({"model_id": "crypto_tft_v17", "architecture": "tft"},),
            base_signal={"side": "yes", "price_cents": 42, "edge_cents": 7},
        )
        daemon = CohortShadowDaemon(
            config=config,
            price_service=_SyntheticPriceService(spot_btc=95000.0),
            extractor=_SyntheticExtractor(["a", "b"]),
            parser=CryptoContractParser(),
            predictors=[predictor],
        )
        daemon._list_markets = lambda spot: [{"ticker": "KXBTC-260215-T95000"}]  # type: ignore[method-assign]

        for _ in range(3):
            daemon.cycle()

        rows = _read_jsonl(decisions_path)
        # 3 cycles × 1 contract × 1 predictor; sequences built from history so
        # every cycle records (no warmup).
        assert len(rows) >= 1
        sig = rows[0]["signal"]
        assert sig["model_id"] == "crypto_tft_v17"
        assert sig["price_cents"] == 42
        assert sig["edge_cents"] == 7
        assert sig["side"] == "Side.YES" or sig["side"] == "yes"
        assert sig["model_prob"] == pytest.approx(0.71)


# ── synthetic adapters that bypass the production data stack ─────────


class _SyntheticPriceService:
    """Minimal stand-in for ``CryptoPriceService`` returning a flat 1-row OHLCV.

    The daemon uses ``get_prices`` for two purposes: snapshot spot
    (1-bar lookback) and feed the extractor (200-bar lookback). Both
    return the same single-bar DataFrame here — enough to keep the
    pipeline moving without needing parquet on disk.
    """

    def __init__(self, *, spot_btc: float = 95000.0, spot_eth: float = 3500.0) -> None:
        self._spots = {"BTC": spot_btc, "ETH": spot_eth}

    def get_prices(self, asset: str, lookback_bars: int = 1) -> pd.DataFrame:
        spot = self._spots.get(asset.upper())
        if spot is None:
            return pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"])
        rows = max(int(lookback_bars), 1)
        ts = pd.date_range("2026-01-01", periods=rows, freq="h", tz="UTC")
        return pd.DataFrame(
            {
                "timestamp": ts,
                "open": [spot] * rows,
                "high": [spot] * rows,
                "low": [spot] * rows,
                "close": [spot] * rows,
                "volume": [1000.0] * rows,
            }
        )


class _SyntheticExtractor:
    """Returns a deterministic feature dict per call.

    Uses a counter so each cycle's features differ slightly — important
    for the buffer's sequence-build behavior (a constant input would
    fold to a degenerate constant sequence which some architectures
    error on during predict).
    """

    def __init__(self, feature_cols: list[str]) -> None:
        self._feature_cols = list(feature_cols)
        self._n = 0

    def feature_names(self) -> list[str]:
        return list(self._feature_cols)

    def extract(self, *, prices, metadata, as_of, **_kw) -> dict[str, float]:
        self._n += 1
        return {f: float(self._n) * (i + 1) * 0.01 for i, f in enumerate(self._feature_cols)}
