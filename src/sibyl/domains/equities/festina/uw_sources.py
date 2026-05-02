"""Festina adapters for Unusual Whales-driven equity signals.

Three thin FileBackedSource subclasses that consume pre-computed
per-ticker scores from JSON artifacts. Scoring jobs that hit the UW API
and produce these artifacts are a separate follow-up — the adapters
don't care *how* the artifact was made, only that its shape matches
FileBackedSource's contract.

Half-life choices reflect the physics of each signal:

    insider        — officer/director buys stay informative for weeks,
                     so decay is slow (28d).
    dark_pool      — institutional flow prints move on a shorter cycle
                     but persist longer than intraday options (14d).
    options_flow   — unusual options activity is typically short-horizon
                     positioning around catalysts (7d).

All three emit readings as signed [-1, +1] magnitudes (default
FileBackedSource normalization). A production scoring job would produce
raw per-ticker signal values (e.g. net insider dollar flow, dark pool
accumulation score, options gamma-delta) that get min-max normalized
cross-sectionally by the adapter.
"""

from __future__ import annotations

from sibyl.trading.festina.sources._file_backed import FileBackedSource


class UWInsiderSource(FileBackedSource):
    """Officer/director net buying pressure from UW insider endpoint.

    Scoring job (``sibyl score-uw-insider``,
    src/sibyl/cli/score_uw_cli.py:_insider_primary) emits per-ticker
    net insider dollar flow = ``buy_value - sell_value`` over a
    trailing window. Positive values indicate net buying.

    Wired to ``sibyl-festina-uw-scoring.timer`` (21:00 ET daily). The
    timer also writes ``dark_pool.json`` and ``options_flow.json``
    sequentially to respect UW rate limits.
    """

    name = "insider"
    halflife_days = 28.0


class UWDarkPoolSource(FileBackedSource):
    """Dark-pool accumulation signal from UW dark pool endpoint.

    Scoring job (``sibyl score-uw-dark-pool``,
    src/sibyl/cli/score_uw_cli.py:_dark_pool_primary) emits per-ticker
    dark-pool buy pressure = ``dp_buy_volume_ratio - 0.5`` so the
    output is centered on zero. Read as institutional positioning
    ahead of public-market moves.
    """

    name = "dark_pool"
    halflife_days = 14.0


class UWOptionsFlowSource(FileBackedSource):
    """Unusual options activity signal from UW options flow endpoint.

    Scoring job (``sibyl score-uw-options-flow``,
    src/sibyl/cli/score_uw_cli.py:_options_flow_primary) emits per-ticker
    call/put premium skew = ``uw_flow_call_put_premium_ratio - 1.0``,
    centered so neutral = 0. Decays fastest of the three because it's
    driven by catalysts (earnings, macro) on a days-to-weeks horizon.
    """

    name = "options_flow"
    halflife_days = 7.0
