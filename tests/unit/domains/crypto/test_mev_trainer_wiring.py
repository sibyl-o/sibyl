"""Locks the crypto trainer ↔ MEVCache wiring.

When the operator passes `use_mev_features=True` to `CryptoModelTrainer.train`,
the trainer must:

1. Load `data/crypto/mev_dex.parquet` into an `MEVCache`.
2. Thread that cache through `_generate_samples` → `generate_samples` →
   the inner extractor.extract() call as `mev_signals` (PIT-sliced per
   `as_of`).

When the flag is False (default), `mev_signals=None` everywhere and the
extractor's NaN defaults take over — preserves byte-identical retrains
for v16b and any caller that doesn't opt in.

These tests pin the wiring contract at the function-signature level
rather than exercising the full pipeline (which would need a real
parquet store and is covered by integration tests).
"""

from __future__ import annotations

import inspect
from pathlib import Path


def test_crypto_trainer_train_accepts_use_mev_features_flag() -> None:
    """`CryptoModelTrainer.train(use_mev_features=...)` is the operator
    entrypoint. Default False so v16b production retrains stay
    byte-identical."""
    from sibyl.domains.crypto.trainer import CryptoModelTrainer

    sig = inspect.signature(CryptoModelTrainer.train)
    assert "use_mev_features" in sig.parameters
    assert sig.parameters["use_mev_features"].default is False


def test_crypto_trainer_internal_generate_samples_passes_cache() -> None:
    """`_generate_samples` accepts mev_cache and forwards to the helper."""
    from sibyl.domains.crypto.trainer import CryptoModelTrainer

    sig = inspect.signature(CryptoModelTrainer._generate_samples)
    assert "mev_cache" in sig.parameters
    assert sig.parameters["mev_cache"].default is None


def test_sample_generation_helpers_thread_mev_cache() -> None:
    """All three sample-generation entry points (top-level + duckdb +
    pandas) accept mev_cache. Pre-fix the duckdb path silently dropped
    it, which would have produced NaN MEV columns whenever DuckDB was
    available — the production fast path."""
    from sibyl.domains.crypto.training import sample_generation

    for fn_name in ("generate_samples", "_generate_samples_duckdb", "_generate_samples_pandas"):
        fn = getattr(sample_generation, fn_name)
        sig = inspect.signature(fn)
        assert "mev_cache" in sig.parameters, f"{fn_name} missing mev_cache kwarg"
        assert sig.parameters["mev_cache"].default is None


def test_extractor_extract_call_passes_mev_signals_in_both_paths() -> None:
    """Both the duckdb and pandas inner loops must call
    `extractor.extract(..., mev_signals=...)`. Static check via source —
    catches a future refactor that adds a 3rd path or drops the kwarg."""
    src = (
        Path(__file__).resolve().parents[4]
        / "src/sibyl/domains/crypto/training/sample_generation.py"
    ).read_text()
    # Both paths compute mev_signals via cache.latest_at(as_of) and
    # pass to extract(...). Two occurrences expected (one per path).
    assert src.count("mev_signals=mev_signals") == 2
    assert src.count("mev_cache.latest_at(as_of)") == 2


def test_train_impl_threads_use_mev_features_to_train_crypto() -> None:
    """The CLI dispatcher (train_impl) must pass use_mev_features into
    _train_crypto. Static check on source."""
    src = (Path(__file__).resolve().parents[4] / "src/sibyl/cli/training.py").read_text()
    assert "use_mev_features=use_mev_features" in src
    # And _train_crypto must forward it into trainer.train kwargs.
    assert "use_mev_features: bool = False" in src


def test_cli_typer_command_exposes_use_mev_features_flag() -> None:
    """`sibyl train --use-mev-features` is accepted at the typer layer."""
    src = (Path(__file__).resolve().parents[4] / "src/sibyl/cli/__init__.py").read_text()
    assert "--use-mev-features" in src
    assert "use_mev_features" in src
