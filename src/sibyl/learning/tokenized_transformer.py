"""Tokenized Transformer pipeline for calibrated prediction markets.

Wraps a quantile-based discrete tokenizer with a Transformer model and
post-hoc temperature scaling to produce calibrated probabilities.  The
pipeline converts continuous feature vectors into discrete token sequences,
trains a lightweight Transformer to predict binary outcomes, then fits a
temperature parameter on held-out data to correct for miscalibration.

This mirrors the "discretize-then-predict" paradigm that powers modern
tabular-to-sequence approaches, where continuous features are binned into
a finite vocabulary and processed by attention-based architectures.

Usage::

    from sibyl.learning.tokenized_transformer import (
        TokenizedTransformerPipeline,
        TokenizedTransformerConfig,
    )

    pipe = TokenizedTransformerPipeline(TokenizedTransformerConfig(vocab_size=128))
    pipe.fit(X_train, y_train)
    results = pipe.predict(X_test)
    probs   = pipe.predict_proba(X_test)

References:
    Guo, C. et al. (2017). "On Calibration of Modern Neural Networks."
    ICML 2017.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import structlog

logger = structlog.get_logger(__name__)

try:
    import torch
    import torch.nn as nn
except ImportError:
    torch = None  # type: ignore[assignment]
    nn = None  # type: ignore[assignment]

_EPS = 1e-7


def _check_torch() -> None:
    """Raise RuntimeError if PyTorch is not available."""
    if torch is None:
        raise RuntimeError(
            "TokenizedTransformerPipeline requires PyTorch. Install with: pip install 'sibyl[deep]'"
        )


def _logit(p: float) -> float:
    """Logit (log-odds) with clamping for numerical safety."""
    p = max(_EPS, min(1.0 - _EPS, p))
    return math.log(p / (1.0 - p))


def _sigmoid(x: float) -> float:
    """Numerically stable sigmoid."""
    if x >= 0:
        return 1.0 / (1.0 + math.exp(-x))
    exp_x = math.exp(x)
    return exp_x / (1.0 + exp_x)


# ---------------------------------------------------------------------------
# Configuration & Result
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TokenizedTransformerConfig:
    """Configuration for the tokenized transformer pipeline.

    Attributes:
        vocab_size: Number of discrete token buckets per feature.
        tokenizer_method: Binning method -- ``"quantile"``, ``"kmeans"``,
            or ``"vqvae"``.
        calibration_method: Post-hoc calibration -- ``"temperature"``,
            ``"platt"``, or ``"none"``.
        sequence_length: Number of tokens per input sequence fed to the
            transformer.
        d_model: Transformer hidden dimension.
        n_heads: Number of attention heads.
        n_layers: Number of transformer encoder layers.
        temperature: Initial temperature for calibration scaling.
    """

    vocab_size: int = 256
    tokenizer_method: str = "quantile"
    calibration_method: str = "temperature"
    sequence_length: int = 64
    d_model: int = 64
    n_heads: int = 4
    n_layers: int = 2
    temperature: float = 1.0


@dataclass
class TokenizedTransformerResult:
    """Result from a single prediction.

    Attributes:
        raw_prob: Probability before calibration.
        calibrated_prob: Probability after temperature scaling.
        token_sequence: Integer token IDs for this sample.
        calibration_temperature: The temperature value applied.
        n_tokens: Number of tokens in the sequence.
    """

    raw_prob: float = 0.0
    calibrated_prob: float = 0.0
    token_sequence: list[int] = field(default_factory=list)
    calibration_temperature: float = 1.0
    n_tokens: int = 0


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------


class TokenizedTransformerPipeline:
    """Calibrated prediction pipeline: tokenize -> transform -> calibrate.

    Converts continuous features into discrete token sequences via quantile
    binning, feeds them through a lightweight Transformer encoder, and
    applies post-hoc temperature scaling for calibrated probabilities.

    Parameters
    ----------
    config : TokenizedTransformerConfig or None
        Pipeline configuration.  Defaults are used if *None*.
    """

    def __init__(self, config: TokenizedTransformerConfig | None = None) -> None:
        self.config = config or TokenizedTransformerConfig()

        # Basic config validation
        if self.config.vocab_size < 2:
            raise ValueError(f"vocab_size must be >= 2, got {self.config.vocab_size}")
        if self.config.d_model < 1:
            raise ValueError(f"d_model must be >= 1, got {self.config.d_model}")
        if self.config.n_heads < 1:
            raise ValueError(f"n_heads must be >= 1, got {self.config.n_heads}")
        if self.config.d_model % self.config.n_heads != 0:
            raise ValueError(
                f"d_model ({self.config.d_model}) must be divisible "
                f"by n_heads ({self.config.n_heads})"
            )
        if self.config.n_layers < 1:
            raise ValueError(f"n_layers must be >= 1, got {self.config.n_layers}")
        if self.config.temperature <= 0:
            raise ValueError(f"temperature must be > 0, got {self.config.temperature}")

        # Lazy torch availability
        self._torch_available = torch is not None

        # Tokenizer state (pure numpy -- no coupling to DiscreteTokenizer)
        self._boundaries: np.ndarray | None = None  # (n_features, vocab_size+1)
        self._tokenizer_fitted = False

        # Model state (torch)
        self._model: Any = None
        self._fitted = False

        # Calibration
        self._temperature: float = self.config.temperature

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def fit(
        self,
        X: np.ndarray,
        y: np.ndarray,
    ) -> TokenizedTransformerPipeline:
        """Fit the full pipeline: tokenizer, transformer, calibration.

        Parameters
        ----------
        X : np.ndarray
            Feature matrix ``(n_samples, n_features)``.
        y : np.ndarray
            Binary labels ``(n_samples,)`` with values in {0, 1}.

        Returns
        -------
        TokenizedTransformerPipeline
            ``self`` for method chaining.
        """
        _check_torch()
        X = np.asarray(X, dtype=np.float64)
        y = np.asarray(y, dtype=np.float64).ravel()

        # Shape validation: 1D input is ambiguous (single sample with N features
        # or N samples with 1 feature). We treat it as N samples x 1 feature
        # which is the standard convention for single-feature datasets.
        if X.ndim == 1:
            logger.info(
                "1D input (len=%d) reshaped to (%d, 1) — treating as single feature",
                len(X),
                len(X),
            )
            X = X.reshape(-1, 1)
        elif X.ndim != 2:
            raise ValueError(f"Expected 2D input, got {X.ndim}D (shape={X.shape})")

        # Learning C2: Split BEFORE fitting tokenizer to prevent data leakage.
        # Tokenizer boundaries must be learned from training data only.
        n = len(X)
        split = max(1, int(n * 0.8))
        X_train, X_val = X[:split], X[split:]
        train_y, val_y = y[:split], y[split:]

        # 1) Fit tokenizer on TRAINING data only
        self._fit_tokenizer(X_train)

        # 2) Tokenize both sets using train-fitted boundaries
        train_tokens = self._tokenize(X_train)
        val_tokens = self._tokenize(X_val)

        # 4) Build and train transformer — use max of actual feature count
        #    and config.sequence_length so pos_embedding is always large enough.
        self._n_features = train_tokens.shape[1]
        self._build_model(max(train_tokens.shape[1], self.config.sequence_length))
        self._train_model(train_tokens, train_y)

        # 5) Calibrate temperature on validation set
        if len(val_tokens) > 0 and self.config.calibration_method != "none":
            val_logits = self._forward_logits(val_tokens)
            self._temperature = self._calibrate_temperature(val_logits, val_y)
        else:
            self._temperature = self.config.temperature

        self._fitted = True
        logger.info(
            "pipeline_fitted",
            n_samples=n,
            n_features=X.shape[1],
            temperature=round(self._temperature, 4),
            calibration=self.config.calibration_method,
        )
        return self

    def predict(self, X: np.ndarray) -> list[TokenizedTransformerResult]:
        """Predict with full result objects.

        Parameters
        ----------
        X : np.ndarray
            Feature matrix ``(n_samples, n_features)``.

        Returns
        -------
        list[TokenizedTransformerResult]
            One result per sample.
        """
        _check_torch()
        if not self._fitted:
            raise RuntimeError("Pipeline not fitted. Call fit() first.")

        X = np.asarray(X, dtype=np.float64)
        if X.ndim == 1:
            X = X.reshape(1, -1)

        tokens = self._tokenize(X)
        logits = self._forward_logits(tokens)

        results: list[TokenizedTransformerResult] = []
        for i in range(len(X)):
            raw_p = _sigmoid(float(logits[i]))
            cal_p = self._apply_calibration(raw_p)
            tok_list = tokens[i].tolist()
            results.append(
                TokenizedTransformerResult(
                    raw_prob=raw_p,
                    calibrated_prob=cal_p,
                    token_sequence=tok_list,
                    calibration_temperature=self._temperature,
                    n_tokens=len(tok_list),
                )
            )
        return results

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        """Return calibrated probabilities only.

        Parameters
        ----------
        X : np.ndarray
            Feature matrix ``(n_samples, n_features)``.

        Returns
        -------
        np.ndarray
            Calibrated probabilities ``(n_samples,)``.
        """
        results = self.predict(X)
        return np.array([r.calibrated_prob for r in results], dtype=np.float64)

    # ------------------------------------------------------------------
    # Tokenizer (pure numpy, no coupling to DiscreteTokenizer)
    # ------------------------------------------------------------------

    def _fit_tokenizer(self, X: np.ndarray) -> None:
        """Fit quantile-based per-feature tokenizer.

        Computes ``vocab_size + 1`` quantile boundaries for each feature
        column independently.  Edge values are clamped to the first/last
        bin.

        Parameters
        ----------
        X : np.ndarray
            ``(n_samples, n_features)`` feature matrix.
        """
        n_features = X.shape[1]
        quantiles = np.linspace(0, 100, self.config.vocab_size + 1)

        # Store per-feature boundaries: (n_features, vocab_size+1)
        boundaries = np.empty((n_features, len(quantiles)), dtype=np.float64)
        for col in range(n_features):
            edges = np.percentile(X[:, col], quantiles)
            boundaries[col] = edges

        self._boundaries = boundaries
        self._tokenizer_fitted = True
        logger.debug(
            "tokenizer_fitted",
            n_features=n_features,
            vocab_size=self.config.vocab_size,
        )

    def _tokenize(self, X: np.ndarray) -> np.ndarray:
        """Convert features to per-feature token IDs.

        Parameters
        ----------
        X : np.ndarray
            ``(n_samples, n_features)`` feature matrix.

        Returns
        -------
        np.ndarray
            Integer token IDs ``(n_samples, n_features)`` in
            ``[0, vocab_size)``.
        """
        if not self._tokenizer_fitted or self._boundaries is None:
            raise RuntimeError("Tokenizer not fitted.")

        n_samples, n_features = X.shape
        tokens = np.empty((n_samples, n_features), dtype=np.int64)
        max_token = self.config.vocab_size - 1

        for col in range(n_features):
            edges = self._boundaries[col]
            col_tokens = np.searchsorted(edges, X[:, col], side="right") - 1
            tokens[:, col] = np.clip(col_tokens, 0, max_token)

        return tokens

    # ------------------------------------------------------------------
    # Model (torch)
    # ------------------------------------------------------------------

    def _build_model(self, seq_len: int) -> None:
        """Build a lightweight transformer encoder for token classification."""
        _check_torch()

        cfg = self.config
        model = _TokenTransformerNetwork(
            vocab_size=cfg.vocab_size,
            seq_len=seq_len,
            d_model=cfg.d_model,
            n_heads=cfg.n_heads,
            n_layers=cfg.n_layers,
        )
        self._model = model

    def _train_model(
        self,
        tokens: np.ndarray,
        y: np.ndarray,
        n_epochs: int = 30,
        lr: float = 1e-3,
    ) -> np.ndarray:
        """Train the transformer and return final training logits."""
        _check_torch()

        model = self._model
        model.train()

        tok_tensor = torch.from_numpy(tokens.astype(np.int64))
        y_tensor = torch.from_numpy(y.astype(np.float32))

        optimizer = torch.optim.Adam(model.parameters(), lr=lr)
        criterion = nn.BCEWithLogitsLoss()

        for epoch in range(n_epochs):
            optimizer.zero_grad()
            logits = model(tok_tensor).squeeze(-1)
            loss = criterion(logits, y_tensor)
            loss.backward()
            optimizer.step()

            if (epoch + 1) % 10 == 0:
                logger.debug(
                    "train_epoch",
                    epoch=epoch + 1,
                    loss=round(loss.item(), 4),
                )

        model.eval()
        with torch.no_grad():
            final_logits = model(tok_tensor).squeeze(-1).numpy()
        return np.asarray(final_logits)

    def _forward_logits(self, tokens: np.ndarray) -> np.ndarray:
        """Run forward pass and return raw logits."""
        _check_torch()

        model = self._model
        model.eval()
        tok_tensor = torch.from_numpy(tokens.astype(np.int64))
        with torch.no_grad():
            logits = model(tok_tensor).squeeze(-1).numpy()
        return np.asarray(logits)

    # ------------------------------------------------------------------
    # Calibration
    # ------------------------------------------------------------------

    def _calibrate_temperature(
        self,
        logits: np.ndarray,
        y: np.ndarray,
    ) -> float:
        """Optimize temperature on validation data via grid search.

        Minimizes negative log-likelihood (NLL) over a temperature grid.

        Parameters
        ----------
        logits : np.ndarray
            Raw model logits ``(n_samples,)``.
        y : np.ndarray
            Binary labels ``(n_samples,)``.

        Returns
        -------
        float
            Optimal temperature.
        """
        best_t = self.config.temperature
        best_nll = float("inf")

        for t_candidate in np.linspace(0.1, 5.0, 50):
            scaled = logits / t_candidate
            probs = 1.0 / (1.0 + np.exp(-np.clip(scaled, -30, 30)))
            probs = np.clip(probs, _EPS, 1.0 - _EPS)
            nll = -np.mean(y * np.log(probs) + (1 - y) * np.log(1 - probs))
            if nll < best_nll:
                best_nll = nll
                best_t = float(t_candidate)

        logger.debug(
            "temperature_calibrated",
            temperature=round(best_t, 4),
            nll=round(best_nll, 4),
        )
        return best_t

    def _apply_calibration(self, raw_prob: float) -> float:
        """Apply temperature scaling to a raw probability.

        Parameters
        ----------
        raw_prob : float
            Uncalibrated probability in ``(0, 1)``.

        Returns
        -------
        float
            Calibrated probability.
        """
        if self.config.calibration_method == "none":
            return raw_prob

        logit_val = _logit(raw_prob)
        scaled = logit_val / self._temperature
        return _sigmoid(scaled)


# ---------------------------------------------------------------------------
# Internal torch model
# ---------------------------------------------------------------------------


class _TokenTransformerNetwork:
    """Lightweight transformer encoder operating on token IDs.

    This is defined as a plain class wrapping torch.nn.Module so that the
    module can be imported even when torch is not installed (the constructor
    raises RuntimeError).
    """

    def __new__(cls, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        _check_torch()

        class _Net(nn.Module):
            def __init__(
                self,
                vocab_size: int,
                seq_len: int,
                d_model: int,
                n_heads: int,
                n_layers: int,
            ) -> None:
                super().__init__()
                self.embedding = nn.Embedding(vocab_size, d_model)
                self.pos_embedding = nn.Embedding(seq_len, d_model)
                encoder_layer = nn.TransformerEncoderLayer(
                    d_model=d_model,
                    nhead=n_heads,
                    dim_feedforward=d_model * 2,
                    batch_first=True,
                    dropout=0.1,
                )
                self.encoder = nn.TransformerEncoder(
                    encoder_layer,
                    num_layers=n_layers,
                )
                self.output_head = nn.Linear(d_model, 1)
                self._seq_len = seq_len

            def forward(self, x: Any) -> Any:
                # x: (B, seq_len) integer token IDs
                pos_ids = torch.arange(x.size(1), device=x.device)
                h = self.embedding(x) + self.pos_embedding(pos_ids)
                h = self.encoder(h)
                # Pool: mean over sequence
                h = h.mean(dim=1)
                return self.output_head(h)

        return _Net(*args, **kwargs)
