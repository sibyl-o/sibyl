// Regime-switching distributional model for economics indicators.
//
// 2-regime HMM where each regime has:
//   - Linear regression for location: mu_k = X @ beta_mu_k + alpha_mu_k
//   - Constant scale per regime: sigma_k = exp(log_sigma_k)
//   - Emission: y ~ Normal(mu_k, sigma_k)
//
// This replaces the binary logistic model (regime_switching.stan) with
// a continuous distributional model that can price ANY bracket via CDF.
//
// Sigma is constant per regime (not feature-dependent) to improve
// MCMC geometry and avoid funnel-shaped posteriors.
//
// The regime transition matrix uses sticky Dirichlet priors to encourage
// persistence within regimes.
//
// Usage:
//   Fit with cmdstanr: model$sample(data = list(N=..., P=..., K=2, y=..., X=...))
//   Extract: beta_mu, alpha_mu, log_sigma, transition

data {
  int<lower=1> N;           // Number of observations
  int<lower=1> P;           // Number of features
  int<lower=2> K;           // Number of regimes (fixed at 2)
  vector[N] y;              // Continuous outcome (indicator value)
  matrix[N, P] X;           // Standardized feature matrix
}

parameters {
  // Per-regime location coefficients
  matrix[K, P] beta_mu;
  ordered[K] alpha_mu;      // Ordered intercepts prevent label switching

  // Per-regime scale (constant, no feature regression)
  vector<lower=-5>[K] log_sigma;  // Lower bound prevents exp() underflow

  // HMM transition matrix
  array[K] simplex[K] transition;
}

model {
  // Priors — regularized for high-dimensional regime (P=32, N~300)
  to_vector(beta_mu) ~ normal(0, 0.5);     // Tighter than default for 32 features
  alpha_mu ~ normal(0, 2);

  log_sigma ~ normal(0, 1);                // Prior on log-scale

  // Sticky Dirichlet prior: self-transition probability ~0.9
  for (k in 1:K) {
    vector[K] sticky_alpha;
    for (j in 1:K) {
      sticky_alpha[j] = (k == j) ? 9.0 : 1.0;
    }
    transition[k] ~ dirichlet(sticky_alpha);
  }

  // Forward algorithm for HMM likelihood
  {
    array[N] vector[K] log_omega;

    // Precompute sigma per regime (constant across observations)
    vector[K] sigma;
    for (k in 1:K) {
      sigma[k] = exp(log_sigma[k]);
    }

    // Initialize with uniform regime probs
    for (k in 1:K) {
      real mu_k = alpha_mu[k] + X[1] * beta_mu[k]';
      log_omega[1][k] = log(1.0 / K) + normal_lpdf(y[1] | mu_k, sigma[k]);
    }

    // Forward pass
    for (t in 2:N) {
      for (k in 1:K) {
        real mu_k = alpha_mu[k] + X[t] * beta_mu[k]';
        real emission_lp = normal_lpdf(y[t] | mu_k, sigma[k]);

        vector[K] log_trans;
        for (j in 1:K) {
          log_trans[j] = log_omega[t-1][j] + log(transition[j][k]);
        }
        log_omega[t][k] = log_sum_exp(log_trans) + emission_lp;
      }
    }

    // Marginal likelihood
    target += log_sum_exp(log_omega[N]);
  }
}

generated quantities {
  // Viterbi-decoded regime sequence (simplified: per-observation argmax)
  array[N] int<lower=1, upper=K> regime;
  {
    array[N] vector[K] log_omega_gq;

    vector[K] sigma_gq;
    for (k in 1:K) {
      sigma_gq[k] = exp(log_sigma[k]);
    }

    for (k in 1:K) {
      real mu_k = alpha_mu[k] + X[1] * beta_mu[k]';
      log_omega_gq[1][k] = log(1.0 / K) + normal_lpdf(y[1] | mu_k, sigma_gq[k]);
    }

    for (t in 2:N) {
      for (k in 1:K) {
        real mu_k = alpha_mu[k] + X[t] * beta_mu[k]';
        real emission_lp = normal_lpdf(y[t] | mu_k, sigma_gq[k]);

        vector[K] log_trans;
        for (j in 1:K) {
          log_trans[j] = log_omega_gq[t-1][j] + log(transition[j][k]);
        }
        log_omega_gq[t][k] = log_sum_exp(log_trans) + emission_lp;
      }
    }

    for (t in 1:N) {
      regime[t] = 1;
      for (k in 2:K) {
        if (log_omega_gq[t][k] > log_omega_gq[t][regime[t]]) {
          regime[t] = k;
        }
      }
    }
  }
}
