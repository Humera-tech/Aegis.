"""95% confidence intervals without scipy.

- proportions: Wilson score interval (behaves well for small n and for rates near 0 or 1);
- means: Student t interval (t quantiles tabulated for df <= 30, normal 1.96 beyond).
"""

from __future__ import annotations

import math
from typing import Iterable

Z95 = 1.959963984540054
# two-sided 97.5% quantiles of Student's t, df = 1..30
_T975 = [12.706, 4.303, 3.182, 2.776, 2.571, 2.447, 2.365, 2.306, 2.262, 2.228, 2.201, 2.179, 2.160, 2.145,
         2.131, 2.120, 2.110, 2.101, 2.093, 2.086, 2.080, 2.074, 2.069, 2.064, 2.060, 2.056, 2.052, 2.048,
         2.045, 2.042]


def t975(df: int) -> float:
    if df < 1:
        raise ValueError("df must be >= 1")
    return _T975[df - 1] if df <= 30 else Z95


def wilson(successes: int, n: int) -> dict:
    """{"rate", "ci_low", "ci_high", "k", "n"}; rate and CI are None when n == 0."""
    if n == 0:
        return {"rate": None, "ci_low": None, "ci_high": None, "k": 0, "n": 0}
    if not 0 <= successes <= n:
        raise ValueError("need 0 <= successes <= n")
    p = successes / n
    z2 = Z95 * Z95
    centre = (p + z2 / (2 * n)) / (1 + z2 / n)
    half = Z95 * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n)) / (1 + z2 / n)
    return {"rate": p, "ci_low": max(0.0, centre - half), "ci_high": min(1.0, centre + half), "k": successes, "n": n}


def mean_ci(values: Iterable[float | None]) -> dict:
    """{"mean", "ci_low", "ci_high", "sd", "n"} over the non-None values (CI needs n >= 2)."""
    xs = [float(v) for v in values if v is not None]
    n = len(xs)
    if n == 0:
        return {"mean": None, "ci_low": None, "ci_high": None, "sd": None, "n": 0}
    m = sum(xs) / n
    if n == 1:
        return {"mean": m, "ci_low": None, "ci_high": None, "sd": None, "n": 1}
    sd = math.sqrt(sum((x - m) ** 2 for x in xs) / (n - 1))
    half = t975(n - 1) * sd / math.sqrt(n)
    return {"mean": m, "ci_low": m - half, "ci_high": m + half, "sd": sd, "n": n}


def proportion(flags: Iterable[bool | None]) -> dict:
    """Wilson interval over the non-None booleans."""
    xs = [bool(f) for f in flags if f is not None]
    return wilson(sum(xs), len(xs))


def median(values: Iterable[float | None]) -> float | None:
    xs = sorted(float(v) for v in values if v is not None)
    if not xs:
        return None
    mid = len(xs) // 2
    return xs[mid] if len(xs) % 2 else (xs[mid - 1] + xs[mid]) / 2
