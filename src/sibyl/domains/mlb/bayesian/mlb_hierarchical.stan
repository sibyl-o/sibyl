// Hierarchical logistic regression for MLB home-win prediction.
//
// Architecture:
//   - Binary outcome: 1 = home win, 0 = home loss
//   - Fixed effects: K rolling game-level features (standardized)
//     Typical features (8-10): starter ERA diff, starter WHIP diff,
//     team OPS diff, bullpen ERA diff, Glicko rating diff, rest days diff,
//     recent win% diff, home/away splits diff
//   - Random effects (non-centered parameterization):
//     1. Home team  (~30 teams)   — captures home-field advantage heterogeneity
//     2. Away team  (~30 teams)   — captures road performance heterogeneity
//     3. Home starter (~150-200)  — individual pitcher quality (home)
//     4. Away starter (~150-200)  — individual pitcher quality (away)
//   - Non-centered parameterization (z * sigma) avoids funnel geometry
//     that arises with ~200 pitcher-level random effects
//
// Data format:
//   - X:  N x K matrix of standardized rolling features
//   - y:  length-N binary outcome vector
//   - home_team, away_team: integer-coded team indices (1..N_home_team, 1..N_away_team)
//   - starter_home, starter_away: integer-coded pitcher indices
//
// Recommended sampling settings (cmdstanr):
//   chains = 4
//   iter_sampling = 2000  (4000 total draws)
//   iter_warmup = 2000
//   adapt_delta = 0.97    (high — needed for hierarchical pitcher effects)
//   max_treedepth = 14    (deep — non-centered + many random effects)
//   seed = 42
//
// Expected diagnostics targets:
//   - 0 divergences
//   - Rhat < 1.01 for all parameters
//   - ESS_bulk > 400 per parameter
//   - Treedepth saturation < 5%
//
// Model comparison:
//   - generated quantities block computes log_lik for LOO-CV via loo::loo()
//   - Compare against flat logistic (no random effects) and team-only model

data {
  int<lower=0> N;                      // number of games
  int<lower=0> K;                      // number of fixed-effect features
  int<lower=0> N_home_team;            // number of unique home teams
  int<lower=0> N_away_team;            // number of unique away teams
  int<lower=0> N_starter_home;         // number of unique home starters
  int<lower=0> N_starter_away;         // number of unique away starters

  array[N] int<lower=0, upper=1> y;    // outcome: 1=home win, 0=home loss
  matrix[N, K] X;                      // fixed-effect design matrix (standardized)

  array[N] int<lower=1, upper=N_home_team> home_team;
  array[N] int<lower=1, upper=N_away_team> away_team;
  array[N] int<lower=1, upper=N_starter_home> starter_home;
  array[N] int<lower=1, upper=N_starter_away> starter_away;

  // Per-observation likelihood weights (typically exponential decay
  // 0.5^((current_season - season) / half_life)). Pass a vector of 1.0s
  // to disable reweighting; the prior on every parameter is unaffected.
  vector<lower=0>[N] weights;
}

parameters {
  real alpha;                            // global intercept (home-field advantage baseline)
  vector[K] beta;                        // fixed-effect coefficients

  // Hierarchical standard deviations (one per group)
  real<lower=0> sigma_home_team;
  real<lower=0> sigma_away_team;
  real<lower=0> sigma_starter_home;
  real<lower=0> sigma_starter_away;

  // Non-centered raw parameters (standard normal)
  vector[N_home_team] z_home_team;
  vector[N_away_team] z_away_team;
  vector[N_starter_home] z_starter_home;
  vector[N_starter_away] z_starter_away;
}

transformed parameters {
  // Non-centered parameterization: re = sigma * z
  // Avoids Neal's funnel — critical for ~200 pitcher random effects
  vector[N_home_team] re_home_team = sigma_home_team * z_home_team;
  vector[N_away_team] re_away_team = sigma_away_team * z_away_team;
  vector[N_starter_home] re_starter_home = sigma_starter_home * z_starter_home;
  vector[N_starter_away] re_starter_away = sigma_starter_away * z_starter_away;
}

model {
  // --- Priors ---

  // Global intercept: weakly informative, centered at 0
  // (home-field advantage is ~54% in MLB, so logit(0.54) ~ 0.16;
  //  prior allows the data to find this)
  alpha ~ normal(0, 2);

  // Fixed-effect coefficients: weakly informative
  // Features are standardized, so unit-scale prior is appropriate
  beta ~ normal(0, 1);

  // Group-level standard deviations:
  // Teams: Exp(2) → mean 0.5, concentrates near 0
  //   Team-level variance is modest (~30 teams, relatively homogeneous)
  sigma_home_team ~ exponential(2);
  sigma_away_team ~ exponential(2);

  // Pitchers: Exp(1) → mean 1.0, wider prior
  //   Individual pitcher quality varies substantially more than team-level
  //   effects — an ace vs. a #5 starter is a large difference
  sigma_starter_home ~ exponential(1);
  sigma_starter_away ~ exponential(1);

  // Non-centered random effects: standard normal base
  z_home_team ~ std_normal();
  z_away_team ~ std_normal();
  z_starter_home ~ std_normal();
  z_starter_away ~ std_normal();

  // --- Likelihood ---

  // Construct linear predictor: global + fixed + 4 random effect groups.
  // Per-observation `weights[n]` multiplies each row's log-likelihood
  // contribution (exponential decay across seasons by default). When all
  // weights are 1.0 this reduces exactly to the vectorized form
  // `y ~ bernoulli_logit(eta)`.
  {
    vector[N] eta = alpha + X * beta;
    for (n in 1:N) {
      eta[n] += re_home_team[home_team[n]]
              + re_away_team[away_team[n]]
              + re_starter_home[starter_home[n]]
              + re_starter_away[starter_away[n]];
      target += weights[n] * bernoulli_logit_lpmf(y[n] | eta[n]);
    }
  }
}

generated quantities {
  // Pointwise log-likelihood for LOO-CV (loo::loo() in R)
  vector[N] log_lik;

  // Posterior predictive probabilities (home win probability per game)
  vector[N] p_home_win;

  {
    vector[N] eta = alpha + X * beta;
    for (n in 1:N) {
      eta[n] += re_home_team[home_team[n]]
              + re_away_team[away_team[n]]
              + re_starter_home[starter_home[n]]
              + re_starter_away[starter_away[n]];
    }
    for (n in 1:N) {
      log_lik[n] = bernoulli_logit_lpmf(y[n] | eta[n]);
      p_home_win[n] = inv_logit(eta[n]);
    }
  }
}
