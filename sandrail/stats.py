"""Small, dependency-free statistics for benchmark results."""

from __future__ import annotations

import math
import random
from typing import Sequence


def wilson_interval(successes: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """Wilson score interval for a binomial proportion (95% by default).

    Better behaved than the normal approximation at small ``n`` and at rates
    near 0 or 1, which is exactly where small benchmarks live.
    """
    if n <= 0:
        return (0.0, 1.0)
    if not 0 <= successes <= n:
        raise ValueError("successes must be between 0 and n")
    p = successes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


def pass_at_k(n: int, c: int, k: int) -> float:
    """Unbiased estimate of pass@k from ``n`` samples with ``c`` correct.

    The probability that at least one of ``k`` samples drawn without
    replacement from the ``n`` is correct: ``1 - C(n-c, k) / C(n, k)``.
    """
    if not 0 <= c <= n:
        raise ValueError("c must be between 0 and n")
    if k < 1 or k > n:
        raise ValueError("k must be between 1 and n")
    if n - c < k:
        return 1.0
    return 1.0 - math.comb(n - c, k) / math.comb(n, k)


def mixed_group_rate(p: float, k: int) -> float:
    """Chance that ``k`` attempts, each passing with probability ``p``, include a pass and a fail."""
    if not 0 <= p <= 1:
        raise ValueError("p must be between 0 and 1")
    if k < 1:
        raise ValueError("k must be at least 1")
    return max(0.0, 1.0 - p**k - (1.0 - p) ** k)


def mixed_group_range(lo: float, hi: float, k: int) -> tuple[float, float]:
    """Lowest and highest ``mixed_group_rate`` for any ``p`` from ``lo`` to ``hi``.

    The rate rises up to ``p = 0.5`` and falls after it.
    """
    ends = mixed_group_rate(lo, k), mixed_group_rate(hi, k)
    return min(ends), mixed_group_rate(0.5, k) if lo <= 0.5 <= hi else max(ends)


def mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def paired_bootstrap_ci(
    a: Sequence[float],
    b: Sequence[float],
    iterations: int = 10_000,
    confidence: float = 0.95,
    seed: int = 0,
) -> tuple[float, float, float]:
    """Mean of ``b - a`` over paired items, with a percentile bootstrap CI.

    Items (tasks) are resampled with replacement, keeping each pair together,
    so the interval reflects task-to-task variation. Deterministic for a seed.
    """
    if len(a) != len(b):
        raise ValueError("paired samples must have the same length")
    if not a:
        return (0.0, 0.0, 0.0)
    diffs = [y - x for x, y in zip(a, b)]
    observed = mean(diffs)
    rng = random.Random(seed)
    n = len(diffs)
    samples = sorted(mean([diffs[rng.randrange(n)] for _ in range(n)]) for _ in range(iterations))
    lo_idx = int((1 - confidence) / 2 * iterations)
    hi_idx = min(iterations - 1, int((1 + confidence) / 2 * iterations))
    return (observed, samples[lo_idx], samples[hi_idx])
