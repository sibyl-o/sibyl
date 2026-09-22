"""Independent fractional Adams PECE oracle, separate from the OCaml
implicit endpoint scheme. Run manually with NumPy/SciPy installed. Prints
1000/2000-step convergence and existing regression pins; never writes files.
"""

import json
from pathlib import Path

import numpy as np
from scipy.special import gamma, ndtr

root = Path(__file__).resolve().parents[2]


def rough_ref(p, N):
    alpha = p["h"] + 0.5
    T = p["tte_days"] / 365
    r = p["rate"]
    v0 = p["v0"]
    k = p["kappa"]
    th = p["theta"]
    sig = p["sigma"]
    rho = p["rho"]
    S = p["spot"]
    K = p["strike"]
    dt = T / N
    x, w = np.polynomial.laguerre.laggauss(64)
    u = x - 0.5j
    c0 = -0.5 * (u * u + 1j * u)
    lin = 1j * u * rho * sig - k
    q = 0.5 * sig * sig

    def F(d):
        return c0 + lin * d + q * d * d

    d = np.zeros((N + 1, 64), dtype=complex)
    f = d.copy()
    f[0] = c0
    a = dt**alpha / gamma(alpha + 2)
    b = dt**alpha / gamma(alpha + 1)
    indices = np.arange(N + 1, dtype=float)
    rect = np.diff(indices**alpha) * b
    for n in range(1, N + 1):
        pred = np.sum(rect[:n, None][::-1] * f[:n], axis=0)
        js = np.arange(1, n)
        z = n - js
        weights = (z + 1.0) ** (alpha + 1) + (z - 1.0) ** (alpha + 1) - 2 * z ** (alpha + 1)
        w0 = (n - 1.0) ** (alpha + 1) - (n - 1 - alpha) * n**alpha
        d[n] = a * (F(pred) + w0 * f[0] + np.sum(weights[:, None] * f[1:n], axis=0))
        f[n] = F(d[n])
    integral_d = dt * (np.sum(d[1:N], axis=0) + 0.5 * d[N])
    integral_f = dt * (0.5 * f[0] + np.sum(f[1:N], axis=0) + 0.5 * f[N])
    phi = np.exp(1j * u * r * T + k * th * integral_d + v0 * integral_f)
    var = v0 * T
    bsphi = np.exp(1j * u * r * T - 0.5 * (u * u + 1j * u) * var)
    integral = np.sum(
        w * np.exp(x) * np.real(np.exp(-1j * x * np.log(K / S)) * (phi - bsphi)) / (x * x + 0.25)
    )
    st = np.sqrt(var)
    d1 = (np.log(S / K) + r * T + 0.5 * var) / st
    d2 = d1 - st
    price = (
        S * ndtr(d1)
        - K * np.exp(-r * T) * ndtr(d2)
        - np.sqrt(S * K) * np.exp(-r * T) / np.pi * integral
    )
    if p["is_put"]:
        price -= S - K * np.exp(-r * T)
    return price


if __name__ == "__main__":
    d = json.loads((root / "tests/shared_test_vectors/rough_heston_reference.json").read_text())
    for j, v in enumerate(d["vectors"]):
        a = rough_ref(v["inputs"], 1000)
        b = rough_ref(v["inputs"], 2000)
        print(j, "Adams1000", a, "Adams2000", b, "OCaml200", v["expected"]["price"], flush=True)
