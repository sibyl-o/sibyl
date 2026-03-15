// 2-regime switching logistic regression for equities sector rotation.
//
// Architecture:
//   - 2 latent regimes: risk_on (bullish rotation) and risk_off (defensive)
//   - HMM transition matrix between regimes
//   - Within each regime: logistic regression on 12 macro/sector features
//   - Priors: weakly informative on all features
//
// Data: N observations with P features, binary outcome y.
// Output: per-regime coefficients, transition matrix, regime assignments.

functions {
  vector one_hot(int k, int K) {
    vector[K] v = rep_vector(0.0, K);
    v[k] = 1.0;
    return v;
  }
}

data {
  int<lower=1> N;               // Number of observations
  int<lower=1> P;               // Number of features
  array[N] int<lower=0, upper=1> y;   // Binary outcome (1 = outperformed)
  matrix[N, P] X;               // Feature matrix (standardized)
  int<lower=1> K;               // Number of regimes (fixed at 2)
}

parameters {
  // Per-regime logistic regression coefficients
  array[K] vector[P] beta;      // Coefficients for each regime
  ordered[K] alpha;              // Ordered intercepts (breaks label switching)

  // HMM transition probabilities
  // transition[k] is the probability of transitioning FROM regime k
  array[K] simplex[K] transition;

  // Initial regime probabilities
  simplex[K] pi_init;
}

model {
  // Priors on regression coefficients
  for (k in 1:K) {
    alpha[k] ~ normal(0, 2);

    // Weakly informative priors — let the data speak
    beta[k] ~ normal(0, 1);
  }

  // Risk-on regime (k=1): expect positive coefficients on momentum/breadth
  // Risk-off regime (k=2): expect positive coefficients on VIX/credit spread
  // Encoded via ordered intercepts and data, not hard constraints.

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
  // Viterbi-decoded most likely regime sequence (proper forward-backtrace)
  array[N] int<lower=1, upper=K> regime;

  {
    matrix[N, K] log_omega;
    for (k in 1:K) {
      for (n in 1:N) {
        real eta = alpha[k] + dot_product(X[n], beta[k]);
        log_omega[n, k] = bernoulli_logit_lpmf(y[n] | eta);
      }
    }

    // Viterbi forward pass with delta trellis + backpointers
    matrix[N, K] delta;
    array[N, K] int psi;

    // t=1: initialize from initial state probs
    for (k in 1:K) {
      delta[1, k] = log(pi_init[k]) + log_omega[1, k];
      psi[1, k] = 0;
    }

    // t=2..N: forward pass
    for (t in 2:N) {
      for (k in 1:K) {
        real max_val = negative_infinity();
        int best_j = 1;
        for (j in 1:K) {
          real val = delta[t-1, j] + log(transition[j, k]);
          if (val > max_val) {
            max_val = val;
            best_j = j;
          }
        }
        delta[t, k] = max_val + log_omega[t, k];
        psi[t, k] = best_j;
      }
    }

    // Backtrace: find best final state, then follow backpointers
    {
      real max_final = negative_infinity();
      regime[N] = 1;
      for (k in 1:K) {
        if (delta[N, k] > max_final) {
          max_final = delta[N, k];
          regime[N] = k;
        }
      }
      for (t_rev in 1:(N-1)) {
        int t = N - t_rev;
        regime[t] = psi[t+1, regime[t+1]];
      }
    }
  }
}
