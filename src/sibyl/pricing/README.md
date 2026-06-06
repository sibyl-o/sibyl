# Pricing

Canonical Black-Scholes pricer for Sibyl — the single Python source of truth for BS pricing, Greeks, and risk-neutral ITM probability. Replaces 7+ implementations that previously drifted independently across `execution/`, `domains/crypto/`, `domains/weather/`, and `backtesting/`.

## Components

| Module | Purpose |
|--------|---------|
| `bs.py` | `norm_cdf`/`norm_pdf`, `d1_d2`, `bs_price` (call/put), `bs_greeks` (`Greeks` dataclass: delta/gamma/theta-per-day/vega-per-1%/rho), and `prob_itm` (N(d2) / N(-d2)). |

## Notes

- All rates/vols are annualized decimals; `tte` is in years; money in same units as `spot`.
- Uses `math.erfc` for the normal CDF (no scipy dependency) to match OCaml's `ocaml/lib/pricing/black_scholes.ml` exactly.
- `d1_d2` raises `ValueError` on any non-positive `spot`/`strike`/`tte`/`vol`.
- Shared test vectors (`tests/unit/pricing/test_bs_vectors.py`) validate both this module and the OCaml implementation, preventing cross-language drift.
