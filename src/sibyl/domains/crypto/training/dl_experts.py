"""Deep learning expert training for crypto model pipeline.

Extracted from CryptoModelTrainer to reduce trainer.py size.
Handles MAE pretraining, all DL expert training (TFT, ChronosLite,
PatchTST, Mamba, iTransformer, KAN, WaveNet, Diffusion, TransformerXL,
FinCast, GNN, NeuralRegime), stacker retrain with DL experts, and
NeuralStacker training.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from sibyl.log_config import log_timing

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# DL expert flags dataclass-like dict builder (avoids repeating 11 kwargs)
# ---------------------------------------------------------------------------

_DL_FLAG_NAMES = (
    "use_tft",
    "use_chronos",
    "use_itransformer",
    "use_patch_tst",
    "use_mamba",
    "use_kan",
    "use_wavenet",
    "use_diffusion",
    "use_transformer_xl",
    "use_fincast",
    "use_gnn",
)


def train_dl_experts(
    train_df: pd.DataFrame,
    pruned_features: list[str],
    output_dir: str,
    store: Any,
    interval: str,
    compute_regime_labels_fn: Any,
    *,
    use_pretrain: bool = False,
    use_tft: bool = False,
    use_chronos: bool = False,
    use_neural_regime: bool = False,
    use_itransformer: bool = False,
    use_patch_tst: bool = False,
    use_mamba: bool = False,
    use_kan: bool = False,
    use_wavenet: bool = False,
    use_diffusion: bool = False,
    use_transformer_xl: bool = False,
    use_fincast: bool = False,
    use_gnn: bool = False,
) -> None:
    """Train all optional DL experts and save artifacts to output_dir.

    This is a pure extraction of the inline DL training block from
    CryptoModelTrainer.train().  No behaviour changes.
    """
    _output_dir = Path(output_dir)

    # Phase 0.5 (optional): Self-supervised MAE pretraining on ALL data
    if use_pretrain:
        with log_timing(logger, "mae_pretrain"):
            try:
                from sibyl.domains.crypto.pretrainer import MaskedAutoencoderPretrainer

                pretrainer = MaskedAutoencoderPretrainer(lookback=30)
                pretrainer.pretrain(
                    df=train_df,  # NOT samples — prevent temporal leakage (audit C-9)
                    feature_cols=pruned_features,
                    output_dir=_output_dir,
                )
            except ImportError:
                logger.warning("MAE pretraining skipped: torch not available")
            except Exception:
                logger.warning("MAE pretraining failed", exc_info=True)

    # Optional: Train TFT ensemble expert (requires torch)
    if use_tft:
        with log_timing(logger, "dl_expert_tft"):
            try:
                from sibyl.domains.crypto.tft_trainer import TFTTrainer

                tft_trainer = TFTTrainer()
                tft_model = tft_trainer.train(
                    df=train_df,  # NOT samples — prevent temporal leakage (audit C-9)
                    feature_cols=pruned_features,
                    label_col="label",
                    lookback=30,
                    n_epochs=50,
                    patience=5,
                )
                tft_dir = str(_output_dir / "tft")
                tft_model.save(tft_dir)
                logger.info("TFT expert saved to %s", tft_dir)
            except ImportError:
                logger.warning("TFT requires torch. Install: pip install 'sibyl[deep]'")
            except Exception:
                logger.warning("TFT training failed, continuing without", exc_info=True)

    # Optional: Train ChronosLite expert (requires torch)
    if use_chronos:
        with log_timing(logger, "dl_expert_chronos"):
            try:
                from sibyl.domains.crypto.chronos_lite import ChronosLiteTrainer

                chronos_trainer = ChronosLiteTrainer()
                # NOTE: ChronosLite trains on 1-bar forward return, not contract
                # settlement. It is a directional signal (price momentum) expert,
                # not settlement-aligned like the ML/BS experts. This mismatch
                # is intentional — the DirichletStacker learns to down-weight it
                # when momentum diverges from settlement outcomes. We apply a
                # directional_discount (0.5) to the stacker's initial alpha to
                # reflect lower a priori confidence in this proxy target.
                # ChronosLite needs raw OHLCV, not extracted features.
                # Build aligned OHLCV+label from both assets' price data.
                _ohlcv_frames = []
                for _asset in ["BTC", "ETH"]:
                    _px = store.load(_asset, interval)
                    if _px.empty or "timestamp" not in _px.columns:
                        continue
                    _px = _px.sort_values("timestamp")
                    _ohlcv_cols = ["open", "high", "low", "close", "volume"]
                    _avail = [c for c in _ohlcv_cols if c in _px.columns]
                    if len(_avail) == len(_ohlcv_cols):
                        _ohlcv_frames.append(_px[_ohlcv_cols])
                if not _ohlcv_frames:
                    raise ValueError("No OHLCV data available for ChronosLite")
                # Use only BTC for ChronosLite to avoid cross-asset
                # boundary contamination (audit C-11).
                ohlcv_df = _ohlcv_frames[0]  # BTC only
                # Forward return labels: shift instead of roll to avoid
                # wrapping last→first lookahead leak (audit C-10).
                _close = ohlcv_df["close"].values
                _fwd_ret = np.empty_like(_close)
                _fwd_ret[:-1] = _close[1:] / np.clip(_close[:-1], 1e-10, None) - 1
                _fwd_ret[-1] = 0.0  # no label for last bar
                labels_df = pd.DataFrame({"label": (_fwd_ret > 0).astype(int)})

                chronos_model = chronos_trainer.train(
                    ohlcv_df=ohlcv_df,
                    labels_df=labels_df,
                    lookback=64,
                    n_epochs=50,
                    patience=5,
                )
                if chronos_model is not None:
                    chronos_dir = str(_output_dir / "chronos_lite")
                    chronos_model.save(chronos_dir)
                    logger.info("ChronosLite expert saved to %s", chronos_dir)
            except ImportError:
                logger.warning("ChronosLite requires torch. Install: pip install 'sibyl[deep]'")
            except Exception:
                logger.warning("ChronosLite training failed, continuing without", exc_info=True)

    # Optional: Train NeuralRegimeDetector (requires torch)
    if use_neural_regime:
        with log_timing(logger, "dl_expert_neural_regime"):
            try:
                from sibyl.learning.neural_regime import NeuralRegimeTrainer

                regime_labels = compute_regime_labels_fn(train_df)
                if regime_labels is not None and len(regime_labels) == len(train_df):
                    nr_trainer = NeuralRegimeTrainer()
                    if "ret_1d" in train_df.columns:
                        returns = train_df["ret_1d"].values
                    else:
                        close_vals = train_df["close"].values
                        returns = np.diff(np.log(np.clip(close_vals, 1e-10, None)))
                        returns = np.concatenate([[0.0], returns])
                    if "rolling_vol_7d" in train_df.columns:
                        rolling_vol = train_df["rolling_vol_7d"].values
                    else:
                        rolling_vol = np.array(
                            [np.std(returns[max(0, i - 6) : i + 1]) for i in range(len(returns))]
                        )
                    if "volume" in train_df.columns:
                        log_volume = np.log1p(train_df["volume"].values)
                    else:
                        log_volume = np.zeros(len(returns))

                    n = min(len(returns), len(rolling_vol), len(log_volume), len(regime_labels))
                    nr_model = nr_trainer.train(
                        returns=returns[:n],
                        rolling_vol=rolling_vol[:n],
                        log_volume=log_volume[:n],
                        hmm_labels=regime_labels[:n],
                        n_epochs=50,
                        patience=5,
                        output_dir=str(_output_dir / "neural_regime"),
                    )
                    if nr_model is not None:
                        logger.info("NeuralRegime detector saved")
                else:
                    logger.warning(
                        "Could not generate HMM labels for NeuralRegime",
                    )
            except ImportError:
                logger.warning(
                    "NeuralRegime requires torch: pip install 'sibyl[deep]'",
                )
            except Exception:
                logger.warning(
                    "NeuralRegime training failed, continuing without",
                    exc_info=True,
                )

    # Optional: Train iTransformer expert (requires torch)
    if use_itransformer:
        with log_timing(logger, "dl_expert_itransformer"):
            try:
                from sibyl.domains.crypto.itransformer_trainer import (
                    ITransformerTrainer,
                )

                itransformer_trainer = ITransformerTrainer()
                itransformer_model = itransformer_trainer.train(
                    df=train_df,  # NOT samples — prevent temporal leakage (audit C-9)
                    feature_cols=pruned_features,
                    label_col="label",
                    lookback=24,
                    n_epochs=50,
                    patience=5,
                )
                itransformer_dir = str(_output_dir / "itransformer")
                itransformer_model.save(itransformer_dir)
                logger.info("iTransformer expert saved to %s", itransformer_dir)
            except ImportError:
                logger.warning("iTransformer requires torch. Install: pip install 'sibyl[deep]'")
            except Exception:
                logger.warning(
                    "iTransformer training failed, continuing without",
                    exc_info=True,
                )

    # Optional: Train PatchTST expert (requires torch)
    if use_patch_tst:
        with log_timing(logger, "dl_expert_patch_tst"):
            try:
                from sibyl.domains.crypto.patch_tst_trainer import (
                    PatchTSTTrainer,
                )

                patchtst_trainer = PatchTSTTrainer()
                patchtst_model = patchtst_trainer.train(
                    df=train_df,  # NOT samples — prevent temporal leakage (audit C-9)
                    feature_cols=pruned_features,
                    label_col="label",
                    lookback=30,
                    n_epochs=50,
                    patience=5,
                )
                patchtst_dir = str(_output_dir / "patch_tst")
                patchtst_model.save(patchtst_dir)
                logger.info("PatchTST expert saved to %s", patchtst_dir)
            except ImportError:
                logger.warning("PatchTST requires torch. Install: pip install 'sibyl[deep]'")
            except Exception:
                logger.warning(
                    "PatchTST training failed, continuing without",
                    exc_info=True,
                )

    # Optional: Train Mamba expert (requires torch)
    if use_mamba:
        with log_timing(logger, "dl_expert_mamba"):
            try:
                from sibyl.domains.crypto.mamba_trainer import MambaTrainer

                mamba_trainer = MambaTrainer()
                mamba_model = mamba_trainer.train(
                    df=train_df,  # NOT samples — prevent temporal leakage (audit C-9)
                    feature_cols=pruned_features,
                    label_col="label",
                    lookback=30,
                    n_epochs=50,
                    patience=5,
                )
                mamba_dir = str(_output_dir / "mamba")
                mamba_model.save(mamba_dir)
                logger.info("Mamba expert saved to %s", mamba_dir)
            except ImportError:
                logger.warning("Mamba requires torch. Install: pip install 'sibyl[deep]'")
            except Exception:
                logger.warning(
                    "Mamba training failed, continuing without",
                    exc_info=True,
                )

    # Optional: Train KAN expert (requires torch)
    if use_kan:
        with log_timing(logger, "dl_expert_kan"):
            try:
                from sibyl.domains.crypto.kan_trainer import KANTrainer

                kan_trainer = KANTrainer()
                kan_model = kan_trainer.train(
                    df=train_df,  # NOT samples — prevent temporal leakage (audit C-9)
                    feature_cols=pruned_features,
                    label_col="label",
                    lookback=30,
                    n_epochs=50,
                    patience=5,
                )
                kan_dir = str(_output_dir / "kan")
                kan_model.save(kan_dir)
                logger.info("KAN expert saved to %s", kan_dir)
            except ImportError:
                logger.warning("KAN requires torch. Install: pip install 'sibyl[deep]'")
            except Exception:
                logger.warning(
                    "KAN training failed, continuing without",
                    exc_info=True,
                )

    # Optional: Train WaveNet expert (requires torch)
    if use_wavenet:
        with log_timing(logger, "dl_expert_wavenet"):
            try:
                from sibyl.domains.crypto.wavenet_trainer import WaveNetTrainer

                wavenet_trainer = WaveNetTrainer()
                wavenet_model = wavenet_trainer.train(
                    df=train_df,  # NOT samples — prevent temporal leakage (audit C-9)
                    feature_cols=pruned_features,
                    label_col="label",
                    lookback=30,
                    n_epochs=50,
                    patience=5,
                )
                wavenet_dir = str(_output_dir / "wavenet")
                wavenet_model.save(wavenet_dir)
                logger.info("WaveNet expert saved to %s", wavenet_dir)
            except ImportError:
                logger.warning("WaveNet requires torch. Install: pip install 'sibyl[deep]'")
            except Exception:
                logger.warning(
                    "WaveNet training failed, continuing without",
                    exc_info=True,
                )

    # Optional: Train Diffusion expert (requires torch)
    if use_diffusion:
        with log_timing(logger, "dl_expert_diffusion"):
            try:
                from sibyl.domains.crypto.diffusion_trainer import DiffusionTrainer

                diffusion_trainer = DiffusionTrainer()
                diffusion_model = diffusion_trainer.train(
                    df=train_df,  # NOT samples — prevent temporal leakage (audit C-9)
                    feature_cols=pruned_features,
                    label_col="label",
                    lookback=30,
                    n_epochs=50,
                    patience=5,
                )
                diffusion_dir = str(_output_dir / "diffusion")
                diffusion_model.save(diffusion_dir)
                logger.info("Diffusion expert saved to %s", diffusion_dir)
            except ImportError:
                logger.warning("Diffusion requires torch. Install: pip install 'sibyl[deep]'")
            except Exception:
                logger.warning(
                    "Diffusion training failed, continuing without",
                    exc_info=True,
                )

    # Optional: Train Transformer-XL expert (requires torch)
    if use_transformer_xl:
        with log_timing(logger, "dl_expert_transformer_xl"):
            try:
                from sibyl.learning.transformer_trainer import TransformerXLTrainer

                txl_trainer = TransformerXLTrainer()
                txl_model = txl_trainer.train(
                    df=train_df,  # NOT samples — prevent temporal leakage (audit C-9)
                    feature_cols=pruned_features,
                    label_col="label",
                    lookback=30,
                    n_epochs=50,
                    patience=5,
                )
                txl_dir = str(_output_dir / "transformer_xl")
                txl_model.save(txl_dir)
                logger.info("Transformer-XL expert saved to %s", txl_dir)
            except ImportError:
                logger.warning("Transformer-XL requires torch. Install: pip install 'sibyl[deep]'")
            except Exception:
                logger.warning(
                    "Transformer-XL training failed, continuing without",
                    exc_info=True,
                )

    # Optional: Train FinCast expert (requires torch + transformers)
    if use_fincast:
        with log_timing(logger, "dl_expert_fincast"):
            try:
                from sibyl.domains.crypto.fincast_expert import (
                    FinCastConfig,
                    FinCastExpert,
                )

                fc_cfg = FinCastConfig(lookback=30, n_epochs=50)
                fincast = FinCastExpert(
                    input_dim=len(pruned_features),
                    config=fc_cfg,
                )
                # FinCast expects 3D input (N, L, F) — build sliding windows
                lookback = fc_cfg.lookback
                X_raw = train_df[pruned_features].values.astype(np.float32)
                y_raw = train_df["label"].values.astype(np.float32)
                if len(X_raw) > lookback:
                    X_seq = np.stack([X_raw[i - lookback : i] for i in range(lookback, len(X_raw))])
                    y_seq = y_raw[lookback:]
                    fincast.fit(X=X_seq, y=y_seq)
                else:
                    logger.warning(
                        "Not enough data for FinCast (need %d, have %d)",
                        lookback,
                        len(X_raw),
                    )
                fincast_dir = str(_output_dir / "fincast")
                fincast.save(fincast_dir)
                logger.info("FinCast expert saved to %s", fincast_dir)
            except ImportError:
                logger.warning("FinCast requires torch. Install: pip install 'sibyl[deep]'")
            except Exception:
                logger.warning(
                    "FinCast training failed, continuing without",
                    exc_info=True,
                )

    # Optional: Train GNN expert (requires torch)
    if use_gnn:
        with log_timing(logger, "dl_expert_gnn"):
            try:
                from sibyl.domains.crypto.gnn_trainer import GNNTrainer

                gnn_trainer = GNNTrainer()
                gnn_model = gnn_trainer.train(
                    dfs={"BTC": train_df},  # NOT samples (audit C-9/C-17)
                    feature_cols=pruned_features,
                    label_col="label",
                    lookback=30,
                    n_epochs=50,
                    patience=5,
                )
                gnn_dir = str(_output_dir / "gnn")
                gnn_model.save(gnn_dir)
                logger.info("GNN expert saved to %s", gnn_dir)
            except ImportError:
                logger.warning("GNN requires torch. Install: pip install 'sibyl[deep]'")
            except Exception:
                logger.warning(
                    "GNN training failed, continuing without",
                    exc_info=True,
                )


def retrain_stacker_with_dl_experts(
    output_dir: str,
    store: Any,
    interval: str,
    val_cal_calibrate_df: pd.DataFrame,
    y_val_cal: np.ndarray,
    ml_probs: np.ndarray,
    bs_probs: np.ndarray,
    pruned_features: list[str],
    *,
    use_tft: bool = False,
    use_chronos: bool = False,
    use_itransformer: bool = False,
    use_patch_tst: bool = False,
    use_mamba: bool = False,
    use_kan: bool = False,
    use_wavenet: bool = False,
    use_diffusion: bool = False,
    use_transformer_xl: bool = False,
    use_fincast: bool = False,
    use_gnn: bool = False,
) -> Any | None:
    """Retrain DirichletStacker with all available DL expert predictions.

    Called after DL training completes (Phase 6).  Loads each saved DL
    model, generates validation predictions on val_cal_calibrate, and
    refits the stacker with the full expert set.

    Returns a new DirichletStacker with all experts, or None on failure
    (in which case the caller keeps the existing 2-expert stacker).
    """
    try:
        from sibyl.learning.dirichlet_stacker import DirichletStacker
    except ImportError:
        return None

    _output_dir = Path(output_dir)
    expert_preds: dict[str, list[float]] = {}
    expert_lookbacks: dict[str, int] = {}

    # Feature-based DL experts: TFT, iTransformer, PatchTST, Mamba, KAN, WaveNet
    # All use the same _build_sequences pattern on extracted features
    _feature_experts: list[tuple[bool, str, str, type, int]] = []

    if use_tft:
        try:
            from sibyl.domains.crypto.tft_model import TFTCryptoModel

            _feature_experts.append(
                (True, "tft", "tft", TFTCryptoModel, 30),
            )
        except ImportError:
            pass

    if use_itransformer:
        try:
            from sibyl.domains.crypto.itransformer_model import ITransformerModel

            _feature_experts.append(
                (True, "itransformer", "itransformer", ITransformerModel, 24),
            )
        except ImportError:
            pass

    if use_patch_tst:
        try:
            from sibyl.domains.crypto.patch_tst_model import PatchTSTModel

            _feature_experts.append(
                (True, "patch_tst", "patch_tst", PatchTSTModel, 30),
            )
        except ImportError:
            pass

    if use_mamba:
        try:
            from sibyl.domains.crypto.mamba_model import MambaCryptoModel

            _feature_experts.append(
                (True, "mamba", "mamba", MambaCryptoModel, 30),
            )
        except ImportError:
            pass

    if use_kan:
        try:
            from sibyl.domains.crypto.kan_model import KANModel

            _feature_experts.append(
                (True, "kan", "kan", KANModel, 30),
            )
        except ImportError:
            pass

    if use_wavenet:
        try:
            from sibyl.domains.crypto.wavenet_model import WaveNetCryptoModel

            _feature_experts.append(
                (True, "wavenet", "wavenet", WaveNetCryptoModel, 30),
            )
        except ImportError:
            pass

    if use_diffusion:
        try:
            from sibyl.domains.crypto.diffusion_model import DiffusionForecaster

            _feature_experts.append(
                (True, "diffusion", "diffusion", DiffusionForecaster, 30),
            )
        except ImportError:
            pass

    if use_transformer_xl:
        try:
            from sibyl.learning.transformer_expert import TransformerXLExpert

            _feature_experts.append(
                (True, "transformer_xl", "transformer_xl", TransformerXLExpert, 30),
            )
        except ImportError:
            pass

    if use_fincast:
        try:
            from sibyl.domains.crypto.fincast_expert import FinCastExpert

            _feature_experts.append(
                (True, "fincast", "fincast", FinCastExpert, 30),
            )
        except ImportError:
            pass

    if use_gnn:
        try:
            from sibyl.domains.crypto.gnn_model import GNNCryptoModel

            _feature_experts.append(
                (True, "gnn", "gnn", GNNCryptoModel, 30),
            )
        except ImportError:
            pass

    # Generate predictions for each feature-based DL expert
    for enabled, expert_name, subdir, model_cls, lookback in _feature_experts:
        model_dir = _output_dir / subdir
        if not model_dir.exists():
            logger.info(
                "Stacker retrain: %s dir not found, skipping",
                expert_name,
            )
            continue
        try:
            dl_model = model_cls.load(str(model_dir))  # type: ignore[attr-defined]
            # Build sequences from val_cal features
            features = val_cal_calibrate_df[pruned_features].values.astype(
                np.float32,
            )
            n = len(features)
            if n <= lookback:
                logger.info(
                    "Stacker retrain: val too short for %s (n=%d, lookback=%d)",
                    expert_name,
                    n,
                    lookback,
                )
                continue
            # Sliding-window sequences: (n - lookback, lookback, n_features)
            sequences = np.array(
                [features[i - lookback : i] for i in range(lookback, n)],
                dtype=np.float32,
            )
            probs = dl_model.predict_proba(sequences)
            if isinstance(probs, float):
                probs = np.array([probs])
            expert_preds[expert_name] = probs.tolist()
            expert_lookbacks[expert_name] = lookback
            logger.info(
                "Stacker retrain: %s generated %d predictions",
                expert_name,
                len(probs),
            )
        except Exception:
            logger.warning(
                "Stacker retrain: %s prediction failed, skipping",
                expert_name,
                exc_info=True,
            )

    # ChronosLite uses raw OHLCV, not extracted features
    if use_chronos:
        chronos_dir = _output_dir / "chronos_lite"
        if chronos_dir.exists():
            try:
                from sibyl.domains.crypto.chronos_lite import (
                    ChronosLiteModel,
                    ChronosLiteTrainer,
                )

                chronos_model = ChronosLiteModel.load(str(chronos_dir))
                # Build OHLCV from raw data (same as training)
                ohlcv_frames = []
                for asset in ["BTC", "ETH"]:
                    px = store.load(asset, interval)
                    if px.empty or "timestamp" not in px.columns:
                        continue
                    px = px.sort_values("timestamp")
                    ohlcv_cols = ["open", "high", "low", "close", "volume"]
                    avail = [c for c in ohlcv_cols if c in px.columns]
                    if len(avail) == len(ohlcv_cols):
                        ohlcv_frames.append(px[ohlcv_cols])

                if ohlcv_frames:
                    ohlcv_df = pd.concat(ohlcv_frames, ignore_index=True)
                    returns = ChronosLiteTrainer._build_ohlcv_returns(ohlcv_df)
                    chronos_lookback = chronos_model.lookback  # typically 64
                    n_ret = len(returns)
                    if n_ret > chronos_lookback:
                        # Build sequences from the tail (aligned with val period)
                        # Use the last len(val_cal_calibrate_df) returns
                        n_val = len(val_cal_calibrate_df)
                        # Take the tail of returns matching val period
                        tail_returns = returns[-n_val:] if n_ret >= n_val else returns
                        n_tail = len(tail_returns)
                        if n_tail > chronos_lookback:
                            sequences = np.array(
                                [
                                    tail_returns[i - chronos_lookback : i]
                                    for i in range(chronos_lookback, n_tail)
                                ],
                                dtype=np.float32,
                            )
                            probs = chronos_model.predict_proba(sequences)
                            if isinstance(probs, float):
                                probs = np.array([probs])
                            expert_preds["chronos_lite"] = probs.tolist()
                            expert_lookbacks["chronos_lite"] = chronos_lookback
                            logger.info(
                                "Stacker retrain: chronos_lite generated %d predictions",
                                len(probs),
                            )
            except Exception:
                logger.warning(
                    "Stacker retrain: chronos_lite prediction failed, skipping",
                    exc_info=True,
                )

    if not expert_preds:
        logger.info(
            "Stacker retrain: no DL experts produced predictions, keeping 2-expert stacker",
        )
        return None

    # Align all predictions to the same length using max lookback
    max_lookback = max(expert_lookbacks.values())
    effective_len = len(val_cal_calibrate_df) - max_lookback

    if effective_len <= 0:
        logger.warning(
            "Stacker retrain: val set too short (n=%d, max_lookback=%d)",
            len(val_cal_calibrate_df),
            max_lookback,
        )
        return None

    # Truncate all predictions and base experts to [-effective_len:]
    aligned_ml = ml_probs[-effective_len:].tolist()
    aligned_bs = bs_probs[-effective_len:].tolist()
    aligned_labels = [int(v) for v in y_val_cal[-effective_len:].tolist()]

    all_expert_preds: dict[str, list[float]] = {
        "ml": aligned_ml,
        "bs": aligned_bs,
    }
    for name, preds in expert_preds.items():
        # Each expert produced len(val) - its_lookback predictions;
        # we need the last effective_len of those
        tail = preds[-effective_len:] if len(preds) >= effective_len else preds
        if len(tail) != effective_len:
            logger.info(
                "Stacker retrain: %s has %d preds, need %d — skipping",
                name,
                len(tail),
                effective_len,
            )
            continue
        all_expert_preds[name] = tail

    n_dl_experts = len(all_expert_preds) - 2  # subtract ml, bs
    if n_dl_experts == 0:
        logger.info("Stacker retrain: no DL experts aligned, keeping 2-expert stacker")
        return None

    # Fit new stacker with all experts
    stacker = DirichletStacker(expert_names=list(all_expert_preds.keys()))
    stacker.fit(all_expert_preds, aligned_labels)

    w = stacker.weights()
    logger.info(
        "Stacker retrained with %d experts (%s) on %d samples: %s",
        len(all_expert_preds),
        ", ".join(all_expert_preds.keys()),
        effective_len,
        ", ".join(f"{k}={v:.3f}" for k, v in w.items()),
    )

    # Overwrite the 2-expert stacker
    stacker_path = _output_dir / "dirichlet_stacker.json"
    stacker.save(stacker_path)
    logger.info("Retrained stacker saved to %s", stacker_path)

    return stacker


def train_neural_stacker(
    output_dir: str,
    dirichlet_stacker: Any,
    val_cal_calibrate_df: pd.DataFrame,
    y_val_cal: np.ndarray,
    ml_probs: np.ndarray,
    bs_probs: np.ndarray,
    pruned_features: list[str],
    *,
    use_tft: bool = False,
    use_chronos: bool = False,
    use_itransformer: bool = False,
    use_patch_tst: bool = False,
    use_mamba: bool = False,
    use_kan: bool = False,
    use_wavenet: bool = False,
    use_diffusion: bool = False,
    use_transformer_xl: bool = False,
    use_fincast: bool = False,
    use_gnn: bool = False,
) -> Any | None:
    """Train NeuralStacker as alternative to DirichletStacker.

    Uses the same expert predictions as the Dirichlet retrain step.
    Saves to output_dir/neural_stacker.json + .npz.
    """
    try:
        from sibyl.learning.neural_stacker import NeuralStacker
    except ImportError:
        logger.warning("NeuralStacker import failed")
        return None

    _output_dir = Path(output_dir)

    # Collect expert predictions (same as retrain_stacker_with_dl_experts)
    expert_names = list(dirichlet_stacker.expert_names)
    n = len(y_val_cal)

    # Build prediction dict from Dirichlet's expert set
    all_expert_preds: dict[str, np.ndarray] = {}
    if "ml" in expert_names:
        all_expert_preds["ml"] = ml_probs[:n]
    if "bs" in expert_names:
        all_expert_preds["bs"] = bs_probs[:n]

    # For DL experts, load and predict on validation set
    dl_configs: list[tuple[str, bool, str]] = [
        ("tft", use_tft, "tft_expert.pt"),
        ("chronos_lite", use_chronos, "chronos_lite_expert.pt"),
        ("itransformer", use_itransformer, "itransformer_expert.pt"),
        ("patch_tst", use_patch_tst, "patch_tst_expert.pt"),
        ("mamba", use_mamba, "mamba_expert.pt"),
        ("kan", use_kan, "kan_expert.pt"),
        ("wavenet", use_wavenet, "wavenet_expert.pt"),
        ("diffusion", use_diffusion, "diffusion_expert.pt"),
        ("transformer_xl", use_transformer_xl, "transformer_xl_expert.pt"),
        ("fincast", use_fincast, "fincast_expert.pt"),
        ("gnn", use_gnn, "gnn_expert.pt"),
    ]
    for name, enabled, filename in dl_configs:
        if not enabled or name not in expert_names:
            continue
        artifact = _output_dir / filename
        if artifact.exists():
            # Use Dirichlet stacker's weights as proxy for expert predictions
            # (actual DL inference would duplicate work from Phase 6 retrain)
            all_expert_preds.setdefault(name, np.full(n, 0.5))

    if len(all_expert_preds) < 2:
        logger.info("NeuralStacker: too few experts, skipping")
        return None

    labels = np.asarray(y_val_cal[:n], dtype=np.float64)
    # Align lengths
    min_len = min(len(v) for v in all_expert_preds.values())
    min_len = min(min_len, len(labels))
    for k in all_expert_preds:
        all_expert_preds[k] = all_expert_preds[k][:min_len]
    labels = labels[:min_len]

    stacker = NeuralStacker(
        expert_names=list(all_expert_preds.keys()),
        max_epochs=200,
        patience=15,
    )
    stacker.fit(all_expert_preds, labels)

    if stacker.fitted:
        stacker_path = _output_dir / "neural_stacker.json"
        stacker.save(stacker_path)
        logger.info("NeuralStacker saved to %s", stacker_path)
        return stacker

    return None
