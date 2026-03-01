// Regime-switching distributional model for economics indicators.
//
// 2-regime HMM where each regime has:
//   - Linear regression for location: mu_k = X @ beta_mu_k + alpha_mu_k
//   - Log-linear regression for scale: log(sigma_k) = X @ beta_sigma_k + alpha_sigma_k
//   - Emission: y ~ Normal(mu_k, sigma_k)
//
// This replaces the binary logistic model (regime_switching.stan) with
// a continuous distributional model that can price ANY bracket via CDF.
//
// The regime transition matrix uses sticky Dirichlet priors to encourage
// persistence within regimes.
//
// Usage:
//   Fit with cmdstanr: model$sample(data = list(N=..., P=..., K=2, y=..., X=...))
//   Extract: beta_mu, beta_sigma, alpha_mu, alpha_sigma, transition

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

  // Per-regime scale coefficients (log-linear)
  matrix[K, P] beta_sigma;
  vector[K] alpha_sigma;

  // HMM transition matrix
  array[K] simplex[K] transition;
}

model {
  // Priors
  to_vector(beta_mu) ~ normal(0, 1);
  alpha_mu ~ normal(0, 5);

  to_vector(beta_sigma) ~ normal(0, 0.5);  // Tighter prior on scale coefficients
  alpha_sigma ~ normal(0, 2);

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

    // Initialize with uniform regime probs
    for (k in 1:K) {
      real mu_k = alpha_mu[k] + X[1] * beta_mu[k]';
      real sigma_k = exp(alpha_sigma[k] + X[1] * beta_sigma[k]');
      log_omega[1][k] = log(1.0 / K) + normal_lpdf(y[1] | mu_k, sigma_k);
    }

    // Forward pass
    for (t in 2:N) {
      for (k in 1:K) {
        real mu_k = alpha_mu[k] + X[t] * beta_mu[k]';
        real sigma_k = exp(alpha_sigma[k] + X[t] * beta_sigma[k]');
        real emission_lp = normal_lpdf(y[t] | mu_k, sigma_k);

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

    for (k in 1:K) {
      real mu_k = alpha_mu[k] + X[1] * beta_mu[k]';
      real sigma_k = exp(alpha_sigma[k] + X[1] * beta_sigma[k]');
      log_omega_gq[1][k] = log(1.0 / K) + normal_lpdf(y[1] | mu_k, sigma_k);
    }

    for (t in 2:N) {
      for (k in 1:K) {
        real mu_k = alpha_mu[k] + X[t] * beta_mu[k]';
        real sigma_k = exp(alpha_sigma[k] + X[t] * beta_sigma[k]');
        real emission_lp = normal_lpdf(y[t] | mu_k, sigma_k);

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
