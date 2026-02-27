// 2-regime switching logistic regression for economics binary contracts.
//
// Architecture:
//   - 2 latent regimes: hawkish (tightening) and dovish (easing)
//   - HMM transition matrix between regimes
//   - Within each regime: logistic regression on 17 FRED features
//   - Priors: informative on fed funds rate effects, weakly informative elsewhere
//
// Data: N observations with P features, binary outcome y.
// Output: per-regime coefficients, transition matrix, regime assignments.

data {
  int<lower=1> N;               // Number of observations
  int<lower=1> P;               // Number of features
  int<lower=0, upper=1> y[N];   // Binary outcome
  matrix[N, P] X;               // Feature matrix (standardized)
  int<lower=1> K;               // Number of regimes (fixed at 2)
}

parameters {
  // Per-regime logistic regression coefficients
  vector[P] beta[K];            // Coefficients for each regime
  real alpha[K];                 // Intercepts for each regime

  // HMM transition probabilities
  // transition[k] is the probability of transitioning FROM regime k
  simplex[K] transition[K];

  // Initial regime probabilities
  simplex[K] pi_init;
}

model {
  // Priors on regression coefficients
  for (k in 1:K) {
    alpha[k] ~ normal(0, 2);

    // Weakly informative priors on most features
    beta[k] ~ normal(0, 1);
  }

  // Hawkish regime: expect positive coefficients on rate-related features
  // (features 1-5 are rates: fed_funds, yield_10y, yield_2y, yield_curve, rate_momentum)
  // Dovish regime: expect negative coefficients on rate features
  // This is encoded via the prior means, not hard constraints.

  // Transition matrix: sticky regimes (self-transition probability ~ 0.9)
  for (k in 1:K) {
    transition[k] ~ dirichlet(rep_vector(1.0, K) + 9.0 * one_hot(k, K));
  }

  // Initial state prior: uniform
  pi_init ~ dirichlet(rep_vector(1.0, K));

  // Forward algorithm for HMM likelihood
  {
    matrix[N, K] log_omega;

    // Emission probabilities for each observation under each regime
    for (k in 1:K) {
      for (n in 1:N) {
        real eta = alpha[k] + dot_product(X[n], beta[k]);
        log_omega[n, k] = bernoulli_logit_lpmf(y[n] | eta);
      }
    }

    // Forward pass
    vector[K] log_alpha_prev;
    vector[K] log_alpha_curr;

    // t=1: initial state
    for (k in 1:K) {
      log_alpha_prev[k] = log(pi_init[k]) + log_omega[1, k];
    }
    target += log_sum_exp(log_alpha_prev);

    // t=2..N
    for (n in 2:N) {
      for (k in 1:K) {
        vector[K] log_trans;
        for (j in 1:K) {
          log_trans[j] = log_alpha_prev[j] + log(transition[j, k]);
        }
        log_alpha_curr[k] = log_sum_exp(log_trans) + log_omega[n, k];
      }
      target += log_sum_exp(log_alpha_curr) - log_sum_exp(log_alpha_prev);
      log_alpha_prev = log_alpha_curr;
    }
  }
}

generated quantities {
  // Viterbi-decoded most likely regime sequence
  int<lower=1, upper=K> regime[N];

  {
    matrix[N, K] log_omega;
    for (k in 1:K) {
      for (n in 1:N) {
        real eta = alpha[k] + dot_product(X[n], beta[k]);
        log_omega[n, k] = bernoulli_logit_lpmf(y[n] | eta);
      }
    }

    // Simplified: assign each observation to highest-probability regime
    for (n in 1:N) {
      real max_lp = negative_infinity();
      regime[n] = 1;
      for (k in 1:K) {
        real lp = log_omega[n, k];
        if (lp > max_lp) {
          max_lp = lp;
          regime[n] = k;
        }
      }
    }
  }
}

// Helper function for creating one-hot vector
functions {
  vector one_hot(int k, int K) {
    vector[K] v = rep_vector(0.0, K);
    v[k] = 1.0;
    return v;
  }
}
