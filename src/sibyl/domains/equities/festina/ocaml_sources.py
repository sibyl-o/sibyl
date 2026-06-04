"""Festina adapters for OCaml-DX-derived options-engine signals.

Three thin FileBackedSource subclasses that consume pre-computed
per-ticker scores from JSON artifacts produced by the OCaml derivatives
engine (the writers ship and run on gmk via the sibyl-dx-festina-writer
timer; the `--stub` path of the `sibyl score-ocaml-*` CLIs is for off-LAN
dev). The adapters don't care *how* the artifact was made, only that its
shape matches FileBackedSource's contract.

The three sources cover orthogonal slices of the OCaml engine:

    vol_term         — short-vs-long IV term-structure signal. A pricing
                       surface fit (SVI / SABR) yields a per-ticker
                       front-month-vs-back-month vol skew. Persists on
                       a multi-week scale because regime shifts in
                       implied vol move slowly. (halflife = 21d)
    vrp              — variance risk premium: realized vol vs implied
                       vol differential. Decays on a days-to-weeks
                       horizon as new realized data arrives daily but
                       the IV surface re-fits more slowly. (halflife = 14d)
    stress_headroom  — Bates jump-diffusion tail-risk headroom (SVI
                       left-wing proxy as fallback): how much downside is
                       the surface pricing in relative to historical
                       baselines. Rapid decay because tail-risk perception
                       moves on a days horizon around catalysts. (halflife = 7d)

All three emit readings as signed [-1, +1] magnitudes (default
FileBackedSource normalization). The OCaml-side scoring pipeline emits raw
per-ticker scalar values; the adapter min-max normalizes cross-sectionally.

These sources carry non-zero weight in the Festina DEFAULT_WEIGHTS
(vol_term 0.05, vrp 0.05, stress_headroom 0.10 = 20% of the composite) —
they are live inputs, not placeholders, though gmk currently routes the
scored output to a shadow soak (FESTINA_OCAML_MODE) pending sign-off.
"""

from __future__ import annotations

from sibyl.trading.festina.sources._file_backed import FileBackedSource


class OcamlVolTermSource(FileBackedSource):
    """Vol term-structure signal from the OCaml SVI / SABR surface fitter.

    Scoring job (``sibyl score-ocaml-vol-term``,
    src/sibyl/cli/score_ocaml_festina_cli.py:_vol_term_primary) reads the
    OCaml-side ``${IPC_BASE_DIR:-/tmp/sibyl-dx}/vol_term.json`` artifact
    when ``--live`` is requested. In ``--stub`` mode (default) it emits
    deterministic per-ticker scalars seeded by a sha256 hash so the
    downstream Festina pipeline can be exercised offline.

    Wired to ``sibyl-festina-ocaml-scoring.timer`` (22:30 ET daily,
    matching ``sibyl-festina-uw-scoring.timer`` cadence).
    """

    name = "vol_term"
    halflife_days = 21.0


class OcamlVrpSource(FileBackedSource):
    """Variance risk premium signal from the OCaml realized-vs-implied calculator.

    Scoring job (``sibyl score-ocaml-vrp``,
    src/sibyl/cli/score_ocaml_festina_cli.py:_vrp_primary) reads the
    OCaml-side ``${IPC_BASE_DIR:-/tmp/sibyl-dx}/vrp.json`` artifact when
    ``--live`` is requested. The signal is realized minus implied vol
    over a rolling window — positive = premium being earned by short-vol
    side, negative = premium being paid.
    """

    name = "vrp"
    halflife_days = 14.0


class OcamlStressHeadroomSource(FileBackedSource):
    """Tail-risk headroom signal from the OCaml Heston / Rough Heston tail.

    Scoring job (``sibyl score-ocaml-stress-headroom``,
    src/sibyl/cli/score_ocaml_festina_cli.py:_stress_headroom_primary)
    reads the OCaml-side ``${IPC_BASE_DIR:-/tmp/sibyl-dx}/stress_headroom.json``
    artifact when ``--live`` is requested. The signal is normalized
    headroom in tail-loss budget: positive = surface implies less tail
    risk than baseline, negative = more.

    Decays fastest of the three because tail-risk perception moves on a
    days horizon around catalysts (earnings, macro prints, geopolitics).
    """

    name = "stress_headroom"
    halflife_days = 7.0
