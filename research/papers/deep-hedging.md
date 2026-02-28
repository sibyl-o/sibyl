# Deep Hedging Under Market Frictions

## Summary
Classical delta hedging assumes continuous rebalancing, zero transaction costs, and liquid markets. Deep hedging replaces the analytical hedge ratio with a neural network that learns an optimal hedging policy directly from data, accounting for real-world frictions: discrete rebalancing intervals, transaction costs, bid-ask spreads, and illiquidity. The network optimizes a risk measure (CVaR, entropic risk) rather than replicating the payoff exactly.

## Key Papers
- **Bühler, Gonon, Teichmann & Wood 2019** — "Deep Hedging" — https://doi.org/10.1080/14697688.2019.1571683
  - Formulation: min_π E[ρ(-Z_T(π))] where Z_T is terminal P&L, ρ is a convex risk measure
  - Architecture: recurrent neural network processes market state at each time step
  - Input: (t, S_t, σ_t, Δ_{t-1}, position) → output: hedge ratio Δ_t
  - Training: simulate paths under realistic dynamics (local vol + jumps + costs)
  - Result: outperforms Black-Scholes delta hedge by 15-30% in P&L variance under frictions

- **Buehler, Gonon, Teichmann, Wood, Mohan & Kochems 2022** — "Deep Hedging: RL Extension"
  - Reinforcement learning formulation: state = (S, σ, Δ, t), action = new Δ
  - Policy gradient methods (PPO) for non-differentiable cost structures
  - Multi-asset extension: jointly hedge a book of options

## Why It Works for Sibyl-DX
The current delta hedge strategy in `ocaml/lib/trading/delta_hedge.ml` rebalances when |net_delta| > tolerance, using analytical Black-Scholes Greeks. This ignores:
1. **Transaction costs**: Each rebalance incurs Deribit taker fee (0.05%) + spread
2. **Discrete rebalancing**: We check on each tick, not continuously
3. **Gamma risk**: BS delta doesn't account for large moves between rebalances
4. **Regime dependence**: Optimal hedge frequency varies with vol regime

A deep hedging network learns when and how much to hedge given *all* these frictions simultaneously.

## Architecture
```
Input features per timestep:
  - Spot price S_t (normalized)
  - Implied vol σ_t
  - Time to expiry τ_t
  - Current hedge position Δ_{t-1}
  - Portfolio Greeks (gamma, vega)
  - Regime indicator (from HMM/IPC)
  - Recent P&L
  - Transaction cost estimate

Network: LSTM(hidden=64) → Linear(64) → Linear(1) → tanh → scale by max_delta
Loss: CVaR_α(-(payoff + hedge_PnL - costs)) at α = 0.05
```

## OCaml Implementation Notes
- **Training in Python**: PyTorch training loop simulates 100K paths with realistic dynamics (Heston + jumps + costs), trains LSTM policy network.
- **Inference in OCaml**: Export trained model to ONNX or use `ocaml-torch` (libtorch bindings) for native inference. ~1ms per hedge decision.
- **Hybrid approach**: Use analytical BS delta as warm start, then neural correction. This gives a baseline that's never worse than BS.

## Implementation Sketch (Python Training)
```python
class DeepHedgePolicy(nn.Module):
    def __init__(self, n_features=8, hidden=64):
        super().__init__()
        self.lstm = nn.LSTM(n_features, hidden, batch_first=True)
        self.fc = nn.Sequential(
            nn.Linear(hidden, hidden), nn.ReLU(),
            nn.Linear(hidden, 1), nn.Tanh()
        )

    def forward(self, features, hidden=None):
        # features: (batch, time_steps, n_features)
        output, hidden = self.lstm(features, hidden)
        delta = self.fc(output)  # hedge ratio at each time step
        return delta, hidden

def cvar_loss(pnl, alpha=0.05):
    """CVaR at alpha: expected loss in worst alpha% of scenarios."""
    sorted_pnl, _ = torch.sort(pnl)
    n_tail = max(1, int(alpha * len(pnl)))
    return -sorted_pnl[:n_tail].mean()

def train_step(policy, option_payoffs, price_paths, costs_per_trade):
    deltas, _ = policy(price_paths)
    hedge_pnl = (deltas[:, :-1] * (price_paths[:, 1:, 0] - price_paths[:, :-1, 0])).sum(dim=1)
    trade_costs = (costs_per_trade * torch.abs(deltas[:, 1:] - deltas[:, :-1])).sum(dim=1)
    total_pnl = -option_payoffs + hedge_pnl - trade_costs
    return cvar_loss(total_pnl)
```

## Effort: High
- New files: `src/sibyl/domains/crypto/deep_hedge_trainer.py` (Python, ~300 lines), `ocaml/lib/trading/deep_hedge.ml` (OCaml inference, ~100 lines)
- Modify: `delta_hedge.ml` to support `hedge_mode = Analytical | Neural` config switch
- Depends on: `stoch-vol-calibration` (Heston paths for realistic training data)
- New dep: `ocaml-torch` for native inference (or ONNX runtime)

## Expected Impact
- 15-30% reduction in hedging P&L variance under realistic frictions (Bühler et al. benchmark)
- Adaptive rebalancing frequency: hedge more in high-vol regimes, less in low-vol
- Transaction cost-aware: avoids over-hedging when costs dominate gamma risk
- Foundation for multi-asset deep hedging (jointly hedge a portfolio of options)

## Recommended Reading
- Bühler et al. 2019 (the original paper — clear exposition with code)
- Bergomi — *Stochastic Volatility Modeling* (Chapter 11 on hedging under stoch vol)
- Taleb — *Dynamic Hedging* (practical gamma trading, complements the neural approach)
