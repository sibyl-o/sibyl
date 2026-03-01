// Single-regime distributional model for per-indicator economics contracts.
//
// Simplified variant of regime_switching_distributional.stan:
//   - K=1: no HMM, no transition matrix, no label-switching concerns
//   - Linear regression for location: mu = X @ beta_mu + alpha_mu
//   - Constant scale: sigma = exp(log_sigma)
//   - Emission: y ~ Normal(mu, sigma)
//
// Designed for indicators with fewer observations (e.g. monthly CPI: ~72 obs)
// where a 2-regime model would be over-parameterized.
//
// Parameters:  alpha_mu (1) + beta_mu (P) + log_sigma (1) = P + 2
// For P=6, N=72: ~8 obs/param — adequate with regularizing priors.
//
// Usage:
//   Fit with cmdstanr: model$sample(data = list(N=..., P=..., y=..., X=...))
//   Extract: beta_mu, alpha_mu, log_sigma

data {
  int<lower=1> N;           // Number of observations
  int<lower=1> P;           // Number of features
  vector[N] y;              // Continuous outcome (indicator value, e.g. CPI YoY%)
  matrix[N, P] X;           // Standardized feature matrix
}

parameters {
  vector[P] beta_mu;        // Feature coefficients for location
  real alpha_mu;             // Intercept for location
  real<lower=-5> log_sigma;  // Log-scale (constant across observations)
}

model {
  // Priors — weakly informative, appropriate for ~6 features
  beta_mu ~ normal(0, 1);
  alpha_mu ~ normal(0, 2);
  log_sigma ~ normal(0, 1);

  // Likelihood
  {
    real sigma = exp(log_sigma);
    vector[N] mu = alpha_mu + X * beta_mu;
    y ~ normal(mu, sigma);
  }
}

generated quantities {
  // Posterior predictive samples for model checking
  vector[N] y_rep;
  {
    real sigma = exp(log_sigma);
    vector[N] mu = alpha_mu + X * beta_mu;
    for (n in 1:N) {
      y_rep[n] = normal_rng(mu[n], sigma);
    }
  }
}
