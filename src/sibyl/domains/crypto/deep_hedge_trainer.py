"""Deep hedging trainer — learns optimal hedging policy under market frictions.

Implements Bühler et al. (2019) deep hedging with CVaR loss.
Trains an MLP policy on simulated Heston paths, exports weights JSON
for OCaml inference engine.

Requires: ``torch>=2.0`` (optional dep, ``pip install 'sibyl[deep]'``).
"""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

try:
    import torch
    import torch.nn as nn
except ImportError:
    torch = None  # type: ignore[assignment]
    nn = None  # type: ignore[assignment]

from sibyl.learning.device import get_device  # noqa: E402

_BaseModule = nn.Module if nn is not None else object


class HedgePolicy(_BaseModule):  # type: ignore[valid-type, misc]
    """MLP: (batch, input_dim) → (batch, 1) via tanh output."""

    def __init__(self, input_dim: int, hidden1: int = 64, hidden2: int = 32) -> None:
        super().__init__()
        self.net = nn.Sequential(
            nn.Linear(input_dim, hidden1),
            nn.ReLU(),
            nn.Linear(hidden1, hidden2),
            nn.ReLU(),
            nn.Linear(hidden2, 1),
            nn.Tanh(),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        result: torch.Tensor = self.net(x)
        return result


class DeepHedgeTrainer:
    """Train a deep hedging policy on simulated Heston paths.

    The policy learns *when and how much* to hedge by minimizing
    CVaR of total hedge P&L including transaction costs.

    Example::

        trainer = DeepHedgeTrainer()
        result = trainer.train(
            n_paths=50000,
            n_steps=60,
            spot=95000,
            strike=100000,
            cost_bps=5.0,
        )
        # Weights exported to result["weights_path"]
    """

    def simulate_heston_paths(
        self,
        n_paths: int,
        n_steps: int,
        spot: float,
        v0: float,
        kappa: float,
        theta: float,
        sigma: float,
        rho: float,
        rate: float,
        dt: float,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Simulate Heston stochastic volatility paths via Euler-Maruyama.

        Uses full truncation scheme for variance process.

        Returns:
            spots: (n_paths, n_steps+1) spot prices
            vols: (n_paths, n_steps+1) instantaneous variance
        """
        spots = np.zeros((n_paths, n_steps + 1))
        vols = np.zeros((n_paths, n_steps + 1))
        spots[:, 0] = spot
        vols[:, 0] = v0

        sqrt_dt = math.sqrt(dt)

        for t in range(n_steps):
            z1 = np.random.standard_normal(n_paths)
            z2 = rho * z1 + math.sqrt(1.0 - rho * rho) * np.random.standard_normal(n_paths)

            v_pos = np.maximum(vols[:, t], 0.0)
            sqrt_v = np.sqrt(v_pos)

            # Spot: geometric Brownian motion with stochastic vol
            spots[:, t + 1] = spots[:, t] * np.exp(
                (rate - 0.5 * v_pos) * dt + sqrt_v * sqrt_dt * z1
            )

            # Variance: CIR with full truncation
            vols[:, t + 1] = (
                vols[:, t] + kappa * (theta - v_pos) * dt + sigma * sqrt_v * sqrt_dt * z2
            )

        return spots, vols

    def build_features(
        self,
        spots: np.ndarray,
        vols: np.ndarray,
        positions: np.ndarray,
        strike: float,
        tte_initial: float,
        max_lots: int,
        window_size: int,
        dt: float,
    ) -> np.ndarray:
        """Build per-tick feature vectors matching OCaml's 8-feature format.

        Features per tick:
            1. Log-return from path start: ln(S_t / S_0)
            2. ATM implied vol: sqrt(v_t)
            3. Time-to-expiry fraction: remaining_tte / tte_initial
            4. Current hedge ratio: position / max_lots
            5. Portfolio gamma (approximation): 1/(S*sqrt(v)*sqrt(2*pi*tte))
            6. Portfolio vega (approximation): S*sqrt(tte)*phi(d1)
            7. Regime indicator: 0.5 (neutral default in simulation)
            8. Bid-ask spread: 0.001 default (negligible in simulation)

        Returns:
            features: (n_paths, n_steps, 8 * window_size)
        """
        n_paths, n_steps_plus_1 = spots.shape
        n_steps = n_steps_plus_1 - 1
        n_features = 8

        # Per-tick features (n_paths, n_steps, 8)
        tick_features = np.zeros((n_paths, n_steps, n_features))

        for t in range(n_steps):
            s_t = spots[:, t + 1]
            s_0 = spots[:, 0]
            v_t = np.maximum(vols[:, t + 1], 1e-8)
            remaining_tte = max(tte_initial - (t + 1) * dt, 1e-8)
            pos_t = positions[:, t] if t < positions.shape[1] else np.zeros(n_paths)

            # Feature 1: log-return
            tick_features[:, t, 0] = np.log(s_t / s_0)
            # Feature 2: ATM implied vol
            tick_features[:, t, 1] = np.sqrt(v_t)
            # Feature 3: TTE fraction
            tick_features[:, t, 2] = remaining_tte / tte_initial
            # Feature 4: hedge ratio
            tick_features[:, t, 3] = pos_t / max(max_lots, 1)
            # Feature 5: gamma proxy
            tick_features[:, t, 4] = np.clip(
                1.0 / (s_t * np.sqrt(v_t) * math.sqrt(2 * math.pi * remaining_tte)),
                -10.0,
                10.0,
            )
            # Feature 6: vega proxy
            tick_features[:, t, 5] = (
                np.clip(
                    s_t * math.sqrt(remaining_tte) * 0.3989,  # phi(0) ≈ 0.3989
                    0.0,
                    1e6,
                )
                / 1e5
            )  # normalize to O(1)
            # Feature 7: regime (neutral)
            tick_features[:, t, 6] = 0.5
            # Feature 8: spread
            tick_features[:, t, 7] = 0.001

        # Build windowed features (n_paths, n_steps, 8 * window_size)
        windowed = np.zeros((n_paths, n_steps, n_features * window_size))
        for t in range(n_steps):
            for w in range(window_size):
                src_t = t - w
                if src_t >= 0:
                    start_col = w * n_features
                    windowed[:, t, start_col : start_col + n_features] = tick_features[:, src_t, :]
                # else: zero-padded (cold start)

        return windowed

    def compute_hedge_pnl(
        self,
        spots: np.ndarray,
        positions: np.ndarray,
        strike: float,
        cost_bps: float,
    ) -> np.ndarray:
        """Compute total P&L = -option_payoff + hedge_gains - costs.

        Args:
            spots: (n_paths, n_steps+1) spot prices
            positions: (n_paths, n_steps) hedge positions (in lots)
            strike: option strike price
            cost_bps: transaction cost in basis points

        Returns:
            pnl: (n_paths,) total P&L per path
        """
        n_paths, n_steps = positions.shape

        # Option payoff (short call)
        final_spot = spots[:, -1]
        option_payoff = np.maximum(final_spot - strike, 0.0)

        # Hedge gains: position[t] earns from price change spots[t+1] - spots[t]
        price_changes = spots[:, 1:] - spots[:, :-1]  # (n_paths, n_steps)
        hedge_gains = np.sum(positions * price_changes, axis=1)

        # Transaction costs from position changes
        position_changes = np.abs(np.diff(positions, axis=1))
        # Also count initial position
        initial_cost = np.abs(positions[:, 0]) * spots[:, 1] * cost_bps / 10000.0
        subsequent_costs = np.sum(
            position_changes * spots[:, 2 : n_steps + 1] * cost_bps / 10000.0, axis=1
        )
        total_costs = initial_cost + subsequent_costs

        pnl: np.ndarray = -option_payoff + hedge_gains - total_costs
        return pnl

    @staticmethod
    def cvar_loss(pnl: torch.Tensor, alpha: float = 0.95) -> torch.Tensor:
        """Differentiable CVaR loss (Rockafellar-Uryasev formulation).

        Minimizes the expected shortfall at confidence level alpha.
        """
        n = pnl.shape[0]
        sorted_pnl, _ = torch.sort(pnl)
        cutoff = int(math.ceil(n * (1.0 - alpha)))
        cutoff = max(cutoff, 1)
        # CVaR = negative mean of worst (1-alpha) fraction
        tail = sorted_pnl[:cutoff]
        return -tail.mean()

    def train(
        self,
        n_paths: int = 50000,
        n_steps: int = 60,
        spot: float = 95000.0,
        strike: float = 100000.0,
        tte: float = 30.0 / 365.0,
        v0: float = 0.04,
        kappa: float = 2.0,
        theta: float = 0.04,
        sigma: float = 0.3,
        rho: float = -0.7,
        rate: float = 0.05,
        cost_bps: float = 5.0,
        max_lots: int = 10,
        window_size: int = 10,
        hidden1: int = 64,
        hidden2: int = 32,
        n_epochs: int = 100,
        batch_size: int = 256,
        lr: float = 1e-3,
        alpha: float = 0.95,
        output_dir: str = "models/deep_hedge",
    ) -> dict[str, Any]:
        """Full training loop: simulate → train → export weights JSON.

        Returns:
            dict with keys: weights_path, normalizer_path, final_cvar,
            n_epochs_run, device
        """
        if torch is None:
            raise ImportError("torch required for deep hedge training")

        device = get_device()
        dt = tte / n_steps
        input_dim = 8 * window_size

        logger.info(
            "Simulating %d Heston paths (%d steps, dt=%.4f)",
            n_paths,
            n_steps,
            dt,
        )

        # Simulate paths
        spots, vols = self.simulate_heston_paths(
            n_paths=n_paths,
            n_steps=n_steps,
            spot=spot,
            v0=v0,
            kappa=kappa,
            theta=theta,
            sigma=sigma,
            rho=rho,
            rate=rate,
            dt=dt,
        )

        # Initialize policy
        policy = HedgePolicy(input_dim, hidden1, hidden2).to(device)
        optimizer = torch.optim.Adam(policy.parameters(), lr=lr)

        # Training loop: differentiable simulation
        logger.info(
            "Training deep hedge policy (%d epochs, device=%s)",
            n_epochs,
            device,
        )
        best_cvar = float("inf")
        positions_np = np.zeros((n_paths, n_steps))

        for epoch in range(n_epochs):
            # Build features from current positions
            features = self.build_features(
                spots,
                vols,
                positions_np,
                strike,
                tte,
                max_lots,
                window_size,
                dt,
            )

            # Convert to tensors
            features_t = torch.tensor(features, dtype=torch.float32, device=device)
            spots_t = torch.tensor(spots, dtype=torch.float32, device=device)

            # Forward pass: policy outputs positions for all steps
            all_positions = []
            for t in range(n_steps):
                feat_t = features_t[:, t, :]  # (n_paths, input_dim)
                pos_t = policy(feat_t).squeeze(-1)  # (n_paths,) in [-1, 1]
                pos_scaled = pos_t * max_lots  # scale to lots
                all_positions.append(pos_scaled)

            positions_tensor = torch.stack(all_positions, dim=1)  # (n_paths, n_steps)

            # Compute P&L (differentiable)
            final_spot = spots_t[:, -1]
            option_payoff = torch.relu(final_spot - strike)

            price_changes = spots_t[:, 1:] - spots_t[:, :-1]  # (n_paths, n_steps)
            hedge_gains = (positions_tensor * price_changes).sum(dim=1)

            pos_changes = torch.abs(torch.diff(positions_tensor, dim=1))
            initial_cost = torch.abs(positions_tensor[:, 0]) * spots_t[:, 1] * cost_bps / 10000.0
            subsequent_costs = (pos_changes * spots_t[:, 2 : n_steps + 1] * cost_bps / 10000.0).sum(
                dim=1
            )

            pnl = -option_payoff + hedge_gains - initial_cost - subsequent_costs

            # CVaR loss
            loss = self.cvar_loss(pnl, alpha)

            optimizer.zero_grad()
            loss.backward()
            optimizer.step()

            cvar_val = loss.item()
            if cvar_val < best_cvar:
                best_cvar = cvar_val

            # Update numpy positions for next epoch's feature building
            positions_np = positions_tensor.detach().cpu().numpy()

            if (epoch + 1) % 10 == 0:
                logger.info(
                    "Epoch %d/%d: CVaR=%.2f (best=%.2f)",
                    epoch + 1,
                    n_epochs,
                    cvar_val,
                    best_cvar,
                )

        # Export weights
        out_path = Path(output_dir)
        out_path.mkdir(parents=True, exist_ok=True)
        weights_path = str(out_path / "hedge_weights.json")
        normalizer_path = str(out_path / "hedge_normalizer.json")

        # Compute feature statistics for normalization
        final_features = self.build_features(
            spots,
            vols,
            positions_np,
            strike,
            tte,
            max_lots,
            window_size,
            dt,
        )
        feature_means = np.mean(final_features.reshape(-1, input_dim), axis=0)
        feature_stds = np.std(final_features.reshape(-1, input_dim), axis=0)
        feature_stds = np.maximum(feature_stds, 1e-8)

        self.export_weights(
            policy,
            weights_path,
            normalizer_path,
            feature_means,
            feature_stds,
        )

        logger.info(
            "Deep hedge training complete: CVaR=%.2f, weights=%s",
            best_cvar,
            weights_path,
        )

        return {
            "weights_path": weights_path,
            "normalizer_path": normalizer_path,
            "final_cvar": best_cvar,
            "n_epochs_run": n_epochs,
            "device": str(device),
        }

    def export_weights(
        self,
        model: Any,
        output_path: str,
        normalizer_path: str,
        feature_means: np.ndarray,
        feature_stds: np.ndarray,
    ) -> None:
        """Export model weights to JSON matching OCaml Nn_inference.load schema.

        Schema: ``{ "layers": [{ "weights": [[...]], "biases": [...],
        "activation": "relu"|"tanh"|"linear" }] }``
        """
        layers = []
        # Walk Sequential layers
        activation_map = {
            "ReLU": "relu",
            "Tanh": "tanh",
        }

        pending_linear = None
        for module in model.net:  # type: ignore[union-attr]
            if isinstance(module, nn.Linear):
                pending_linear = module
            elif type(module).__name__ in activation_map:
                if pending_linear is not None:
                    w = pending_linear.weight.detach().cpu().numpy()
                    b = pending_linear.bias.detach().cpu().numpy()
                    layers.append(
                        {
                            "weights": w.tolist(),
                            "biases": b.tolist(),
                            "activation": activation_map[type(module).__name__],
                        }
                    )
                    pending_linear = None

        # Handle trailing linear without explicit activation (treat as linear)
        if pending_linear is not None:
            w = pending_linear.weight.detach().cpu().numpy()
            b = pending_linear.bias.detach().cpu().numpy()
            layers.append(
                {
                    "weights": w.tolist(),
                    "biases": b.tolist(),
                    "activation": "linear",
                }
            )

        weights_json = {"layers": layers}

        with open(output_path, "w") as f:
            json.dump(weights_json, f)

        # Export normalizer
        normalizer = {
            "means": feature_means.tolist(),
            "stds": feature_stds.tolist(),
        }
        with open(normalizer_path, "w") as f:
            json.dump(normalizer, f)
