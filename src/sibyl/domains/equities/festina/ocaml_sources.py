"""Festina source adapters fed by OCaml DX outputs.

OCaml DX (``ocaml/lib/pricing/``, ``ocaml/lib/trading/``) computes vol-surface
fits, vol-risk-premium estimates, and Heston / Rough-Heston stress
simulations as part of its always-on derivatives infrastructure. These three
FileBackedSource subclasses turn those outputs into Festina ``SignalSource``
adapters so the conviction composite can blend them alongside Equities v7,
accumulation, and the UW signals.

OCaml-side emission contract (one JSON file per source, typically written
nightly by an OCaml batch job that reads the production vol surfaces):

    {
      "as_of": "2026-05-09T22:00:00+00:00",
      "source": "vol_term",
      "scores": {"AAPL": 0.42, "MSFT": -0.13, ...}
    }

OCaml MUST pre-flip raw scores so positive = bullish for the ticker under
Festina convention (matches UW source convention: ``buy_value - sell_value``,
``dp_buy_volume_ratio - 0.5``, etc.). The adapters apply default
min-max-to-signed normalization on top.

Half-life choices reflect the physics of each signal — see per-class
docstrings. Ordering is enforced by `test_halflife_ordering`:
``vol_term (3d) < vrp (5d) < stress_headroom (7d)``.
"""

from __future__ import annotations

from sibyl.trading.festina.sources._file_backed import FileBackedSource


class OcamlVolTermSource(FileBackedSource):
    """Vol term-structure slope signal from OCaml SVI fits.

    Raw OCaml score: ``-(front_month_iv - second_month_iv)`` per ticker.
    Negative slope (contango) is calm-market and Festina-bullish; OCaml
    flips the sign before emitting so positive = bullish here.

    Half-life 3 days — vol term structure moves daily but with multi-day
    persistence. Slower than raw IV, faster than dark-pool flow.
    """

    name = "vol_term"
    halflife_days = 3.0


class OcamlVrpSource(FileBackedSource):
    """Vol risk premium signal from OCaml IV vs realized-vol comparison.

    Raw OCaml score: ``-(implied_vol - realized_vol)`` per ticker.
    Negative VRP (cheap options / low event risk) is Festina-bullish; OCaml
    flips the sign before emitting.

    Half-life 5 days — VRP regimes persist days to weeks. Slower decay than
    vol-term because VRP captures slower-moving event-risk pricing rather
    than next-day surface curvature.
    """

    name = "vrp"
    halflife_days = 5.0


class OcamlStressHeadroomSource(FileBackedSource):
    """Stress-test headroom signal from OCaml Heston tail simulation.

    Raw OCaml score: ``1.0 - tail_cvar_95`` per ticker, where ``tail_cvar_95``
    is the 95th-percentile loss from a Heston / Rough-Heston tail simulation.
    High headroom = ticker can absorb stress = bullish.

    Half-life 7 days — stress regimes (volatility-of-volatility, correlation
    breakdowns) persist about a week. Decay matched to the weekly Festina
    cadence so a stressed-week reading still carries meaningful weight at
    the next decision gate.
    """

    name = "stress_headroom"
    halflife_days = 7.0
