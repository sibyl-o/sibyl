"""Independent Heston/Bates price oracle: adaptive SciPy integration.

Run manually with NumPy/SciPy installed. Prints references used by
 test_pricing.ml; never writes fixtures or calls the OCaml implementation.
See docs/audits/2026-09-15-dx-pricing-math.md for formula sources.
"""

import cmath
import json
from pathlib import Path

import numpy as np
from scipy.integrate import quad

r = Path(__file__).resolve().parents[2]


def price(p, bates=False):
    T = p["tte_days"] / 365
    r = p["rate"]
    S = p["spot"]
    K = p["strike"]
    v = p["v0"]
    k = p["kappa"]
    th = p["theta"]
    sig = p["sigma"]
    rho = p["rho"]

    def phi(u):
        jump = 1 + 0j
        rate = r
        if bates:
            la = p["intensity"]
            mu = p["jump_mean"]
            sj = p["jump_vol"]
            rate -= la * np.expm1(mu + 0.5 * sj * sj)
            jump = cmath.exp(la * T * (cmath.exp(1j * u * mu - 0.5 * u * u * sj * sj) - 1))
        a = k - rho * sig * 1j * u
        d = cmath.sqrt(a * a + sig * sig * (u * u + 1j * u))
        g = (a - d) / (a + d)
        e = cmath.exp(-d * T)
        C = rate * 1j * u * T + k * th / (sig * sig) * (
            (a - d) * T - 2 * cmath.log((1 - g * e) / (1 - g))
        )
        D = (a - d) / (sig * sig) * (1 - e) / (1 - g * e)
        return cmath.exp(C + D * v) * jump

    integral, err = quad(
        lambda u: (cmath.exp(-1j * u * np.log(K / S)) * phi(u - 0.5j)).real / (u * u + 0.25),
        0,
        np.inf,
        epsabs=1e-12,
        epsrel=1e-12,
        limit=500,
    )
    c = S - np.sqrt(S * K) * np.exp(-r * T) / np.pi * integral
    return c - S + K * np.exp(-r * T) if p["is_put"] else c


for kind in ["heston", "bates"]:
    data = json.loads((r / f"tests/shared_test_vectors/{kind}_reference.json").read_text())
    for j, row in enumerate(data["vectors"]):
        ref = price(row["inputs"], kind == "bates")
        actual = row["expected"]["price"]
        print(
            kind,
            j,
            "scipy",
            format(ref, ".14g"),
            "OCaml",
            format(actual, ".14g"),
            "err",
            actual - ref,
        )
