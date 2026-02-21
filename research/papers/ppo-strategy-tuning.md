# PPO Dynamic Config Tuning

## Summary

Use Proximal Policy Optimization (PPO) to dynamically tune strategy configuration
parameters (min_edge, kelly_fraction_cap, max_position_size) in response to market
conditions. The RL agent observes market state and P&L, then adjusts config params
to maximize long-term trading performance.

## Key Paper

- Schulman et al. (2017), "Proximal Policy Optimization Algorithms"
- PPO is the de facto standard for continuous-action RL due to its stability and simplicity

## Why It Works for Sibyl

Strategy parameters like `min_edge=0.05` and `kelly_fraction_cap=0.25` are currently
static. Optimal values depend on market regime — tighter edges in volatile markets,
larger Kelly in trending markets. PPO can learn these mappings from historical P&L
without manual regime classification.

## Implementation Sketch

```python
from stable_baselines3 import PPO

class PPOStrategyTuner:
    def __init__(self, param_bounds: dict[str, tuple[float, float]]):
        self.param_bounds = param_bounds
        self.model = PPO("MlpPolicy", env=self._make_env(), verbose=0)

    def _make_env(self):
        # Custom gym env where:
        #   observation = [recent_pnl, volatility, win_rate, exposure]
        #   action = [min_edge_delta, kelly_cap_delta]
        #   reward = sharpe_ratio_over_window
        ...

    def suggest_params(self, market_state: dict) -> dict:
        action, _ = self.model.predict(self._state_to_obs(market_state))
        return {name: self._clip(action[i], *bounds)
                for i, (name, bounds) in enumerate(self.param_bounds.items())}
```

## Effort: High

- Requires RL environment design (state/action/reward definition)
- Training requires 6+ months of simulated or historical trading data
- Hyperparameter sensitivity — PPO itself needs tuning (learning rate, clip ratio)
- Validation is hard — RL overfitting to historical patterns is a real risk

## Expected Impact

- Dynamic parameter adaptation could improve Sharpe ratio 10-30%
- Removes manual config tuning burden (currently trial-and-error)
- Captures regime-dependent optimal behavior without explicit regime detection

## Sibyl-Specific Considerations

- thompson-strategy (P1) is the prerequisite — PPO tunes ON TOP of strategy selection
- Action space should be small (2-3 continuous params) to keep learning tractable
- Reward signal: use rolling Sharpe ratio (not raw P&L) to encourage consistency
- Train on paper trading history first, validate with walk-forward backtesting
- stable-baselines3 is a heavy dependency (~torch + gym) — make optional
- Consider starting with simpler bandits (Thompson) before full PPO
