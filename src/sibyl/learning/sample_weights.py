"""Sample uniqueness weights and sequential bootstrap (De Prado AFML Ch.4).

Prediction market labels often overlap in time (e.g., "BTC > $95K by Friday"
and "BTC > $95K by Saturday" share price information).  Overlapping samples
get lower weight to prevent overfitting to correlated observations.

Usage::

    from sibyl.learning.sample_weights import compute_uniqueness

    weights = compute_uniqueness(label_start, label_end)
    # Multiply with decay weights before passing to XGBoost
    final_weights = decay_weights * weights
"""

from __future__ import annotations

import logging

import numpy as np

logger = logging.getLogger(__name__)


def compute_uniqueness(
    label_start: np.ndarray,
    label_end: np.ndarray,
) -> np.ndarray:
    """Compute average uniqueness per sample (AFML Eq. 4.2).

    For each sample i with label span [start_i, end_i], count concurrent
    samples at each discrete time step within the span.  Uniqueness_i is
    the inverse of the average concurrency across the span.

    Args:
        label_start: Integer timestamps (or indices) for label start.
        label_end: Integer timestamps (or indices) for label end.
            Must be > label_start element-wise.

    Returns:
        Array of uniqueness weights, shape (n,), normalized so sum = n.

    Raises:
        ValueError: If arrays are empty or mismatched.
    """
    if len(label_start) == 0:
        raise ValueError("label_start must have at least 1 element")
    if len(label_start) != len(label_end):
        raise ValueError(
            f"label_start and label_end must have same length, "
            f"got {len(label_start)} and {len(label_end)}"
        )

    n = len(label_start)
    starts = np.asarray(label_start, dtype=np.int64)
    ends = np.asarray(label_end, dtype=np.int64)

    # Build concurrency array: for each time unit, how many labels are active
    t_min = int(starts.min())
    t_max = int(ends.max())
    timeline_len = t_max - t_min + 1

    # Count active samples at each time step
    concurrency = np.zeros(timeline_len, dtype=np.float64)
    for i in range(n):
        s = int(starts[i]) - t_min
        e = int(ends[i]) - t_min
        concurrency[s:e] += 1.0

    # Average uniqueness per sample = mean(1/concurrency) over its span
    uniqueness = np.zeros(n, dtype=np.float64)
    for i in range(n):
        s = int(starts[i]) - t_min
        e = int(ends[i]) - t_min
        span = concurrency[s:e]
        if len(span) > 0:
            uniqueness[i] = np.mean(1.0 / np.maximum(span, 1.0))
        else:
            uniqueness[i] = 1.0

    # Normalize so sum = n
    total = uniqueness.sum()
    if total > 0:
        uniqueness = uniqueness * (n / total)

    return uniqueness


def effective_sample_size(
    label_start: np.ndarray,
    label_end: np.ndarray,
) -> float:
    """Concurrency-adjusted effective sample size (AFML Ch.4).

    The UN-normalized sum of average-uniqueness over overlapping label spans.
    Unlike :func:`compute_uniqueness` (which renormalizes the weights to sum=n
    for use as training weights), this returns the effective number of
    independent observations: ``n`` for disjoint labels, ``-> 1`` as they all
    overlap. Use it to de-inflate the sample size fed to selection-bias gates
    (DSR / PSR) when labels overlap in time.
    """
    if len(label_start) == 0:
        return 0.0
    if len(label_start) != len(label_end):
        raise ValueError(
            f"label_start and label_end must have same length, "
            f"got {len(label_start)} and {len(label_end)}"
        )
    starts = np.asarray(label_start, dtype=np.int64)
    ends = np.asarray(label_end, dtype=np.int64)
    t_min = int(starts.min())
    t_max = int(ends.max())
    concurrency = np.zeros(t_max - t_min + 1, dtype=np.float64)
    for i in range(len(starts)):
        concurrency[int(starts[i]) - t_min : int(ends[i]) - t_min] += 1.0
    total = 0.0
    for i in range(len(starts)):
        span = concurrency[int(starts[i]) - t_min : int(ends[i]) - t_min]
        total += float(np.mean(1.0 / np.maximum(span, 1.0))) if len(span) > 0 else 1.0
    return total


def sequential_bootstrap(
    label_start: np.ndarray,
    label_end: np.ndarray,
    n_samples: int | None = None,
    random_state: int = 42,
) -> np.ndarray:
    """Draw IID-like bootstrap samples weighted by uniqueness (AFML Eq. 4.5).

    Standard bootstrap draws correlated samples together.  Sequential
    bootstrap draws one sample at a time, weighting each candidate by
    how unique it would be *given the samples already drawn*.

    Args:
        label_start: Integer timestamps for label start.
        label_end: Integer timestamps for label end.
        n_samples: Number of samples to draw.  None = same as input size.
        random_state: Random seed for reproducibility.

    Returns:
        Array of bootstrap indices, shape (n_samples,).
    """
    n = len(label_start)
    if n_samples is None:
        n_samples = n

    rng = np.random.RandomState(random_state)
    starts = np.asarray(label_start, dtype=np.int64)
    ends = np.asarray(label_end, dtype=np.int64)

    drawn: list[int] = []

    for _ in range(n_samples):
        # For each candidate, compute average uniqueness if added to drawn set
        probs = np.zeros(n, dtype=np.float64)
        for j in range(n):
            trial = drawn + [j]
            trial_starts = starts[trial]
            trial_ends = ends[trial]
            probs[j] = _uniqueness_of_last(trial_starts, trial_ends)

        # Normalize to probability distribution
        total = probs.sum()
        if total > 0:
            probs /= total
        else:
            probs = np.ones(n) / n

        chosen = rng.choice(n, p=probs)
        drawn.append(int(chosen))

    return np.array(drawn, dtype=np.intp)


def _uniqueness_of_last(
    starts: np.ndarray,
    ends: np.ndarray,
) -> float:
    """Compute uniqueness of the last element in the set."""
    n = len(starts)
    if n == 1:
        return 1.0

    last_s = int(starts[-1])
    last_e = int(ends[-1])

    concurrent = 0.0
    span_len = max(last_e - last_s, 1)

    for t in range(last_s, last_e):
        c = 0
        for i in range(n):
            if int(starts[i]) <= t < int(ends[i]):
                c += 1
        concurrent += 1.0 / max(c, 1)

    return concurrent / span_len
