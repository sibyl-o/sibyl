# Glicko-2 Dynamic Ratings

## Summary
Extension of Elo with rating deviation (RD) and volatility (σ). RD increases when a team hasn't played recently, decreasing confidence. Volatility captures inconsistency. Rating deviation feeds directly into Kelly sizing uncertainty.

## Key Paper
- Glickman (2013), "Example of the Glicko-2 System"
- "Empirical parameterization of Elo" (2025) — https://arxiv.org/html/2512.18013

## Why It Works for Sibyl
Current NFL Elo has fixed K-factor. Glicko-2 adapts: teams with high RD (e.g., start of season) have more volatile ratings. The RD parameter is exactly what Kelly sizing needs — high RD → high uncertainty → smaller bets. Shared module benefits NFL, MLB, and NHL.

## Implementation Sketch
```python
class Glicko2Ratings:
    def __init__(self, initial_rating=1500, initial_rd=350, initial_vol=0.06):
        self.ratings = {}  # team -> (rating, rd, vol)

    def update(self, winner, loser, margin=None):
        r_w, rd_w, vol_w = self.ratings.get(winner, (1500, 350, 0.06))
        r_l, rd_l, vol_l = self.ratings.get(loser, (1500, 350, 0.06))
        # Convert to Glicko-2 scale
        mu_w, phi_w = (r_w - 1500) / 173.7178, rd_w / 173.7178
        mu_l, phi_l = (r_l - 1500) / 173.7178, rd_l / 173.7178
        # ... (full algorithm ~50 lines)

    def win_probability(self, team_a, team_b) -> tuple[float, float]:
        """Returns (win_prob, uncertainty) — uncertainty from combined RD."""
        # ... returns both prediction AND confidence
```

## Effort: Low
- Well-documented algorithm, ~100 LOC
- New file: `src/sibyl/domains/shared/ratings.py` (Glicko2Ratings class)
- `src/sibyl/domains/nfl/futures/elo.py` — option to use Glicko-2 backend
- No new dependencies

## Expected Impact
- Adaptive uncertainty propagates to Kelly sizing (high RD early-season → smaller bets)
- Shared module reduces duplication across NFL, MLB, NHL rating systems
- Volatility parameter σ handles inconsistent teams better than fixed K-factor

## Sibyl-Specific Considerations
- NFL Elo currently uses K=20 with HFA adjustment and regression; Glicko-2 replaces fixed K with adaptive learning rate based on RD
- Initial RD=350 means "very uncertain" at season start; after 17 NFL games, RD drops to ~50-100 (high confidence)
- MLB with 162 games/team reaches very low RD by mid-season, making late-season predictions much more confident
- The volatility parameter σ captures teams like the 2024 Bengals who beat good teams and lose to bad ones
- NHL has 82 regular season games — RD convergence similar to MLB, faster than NFL
