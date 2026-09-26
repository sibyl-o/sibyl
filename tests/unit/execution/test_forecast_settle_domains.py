"""#2346: sibyl-paper-weather-ensemble never ran its own forecast sweep.

Its checkpoint stem names the BOOK (``paper_weather_ensemble_state.json`` ->
``weather_ensemble``), and ``_forecast_settle_domains`` treated that name as a market
domain: ``{"weather_ensemble"} & _RESULT_RESOLVABLE_DOMAINS`` is empty, so every cycle
logged ``signal settle: skipped (reason=no_resolvable_domain)`` (gmk, 3 starts in 14 days,
2026-09-26). The name stays the book's paper-ledger identity (its fills and settlements
are filed under it, deliberately: ``_shadow_ledger_settlement``); only the SWEEP, which
needs a market, now falls back to the book's registered plugins when the derived name is
not a resolvable market. A DECLARED ``ledger_domain`` is still honoured strictly.

Every book here is built from its committed config (``configs/<book>.toml``): the real
checkpoint path, and the plugins its ``[domains.*]`` sections (else ``[trader].domain``)
register. ``_process_ledger_domain`` is never mocked, so the real derivation
(``paper_ledger.domain_from_checkpoint_path``) runs. The ensemble's live config on gmk
(``/etc/sibyl/paper_weather_ensemble.toml``) carries the same checkpoint path and one
``[domains.weather]`` section (read 2026-09-26T08:5xZ).
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

import pytest

from sibyl.execution.live_trader import _RESULT_RESOLVABLE_DOMAINS

from .test_live_trader import _make_bare_trader

REPO = Path(__file__).resolve().parents[3]


def _book(name: str) -> tuple[str, set[str]]:
    """``(checkpoint_path, plugin domains)`` from ``configs/<name>.toml``."""
    cfg = tomllib.loads((REPO / "configs" / f"{name}.toml").read_text())
    plugins = set(cfg.get("domains", {})) or {cfg["trader"]["domain"]}
    return cfg["trader"].get("checkpoint_path", ""), plugins


def _registry(plugins: set[str]) -> Any:
    """The shape the sweep reads: ``DomainRegistry._plugins`` keyed by domain."""
    return type("R", (), {"_plugins": {p: object() for p in plugins}})()


def _trader(checkpoint: str, plugins: set[str], *, ledger_domain: str = "") -> Any:
    trader = _make_bare_trader("PaperMarketClient", "paper")
    trader._config.checkpoint_path = checkpoint
    trader._config.ledger_domain = ledger_domain
    trader._domain_registry = _registry(plugins)
    return trader


def test_the_ensemble_book_sweeps_weather():
    """RED on f167f2e53: the ensemble's real checkpoint path derives ``weather_ensemble``,
    and the sweep covered no domain at all."""
    checkpoint, plugins = _book("paper_weather_ensemble")
    assert (checkpoint, plugins) == ("data/paper_weather_ensemble_state.json", {"weather"})
    trader = _trader(checkpoint, plugins)
    assert trader._process_ledger_domain() == "weather_ensemble", "the book's own name"
    assert trader._forecast_settle_domains() == {"weather"}


def test_the_ensembles_money_identity_does_not_move():
    """The fix is the SWEEP's market leg only. The paper-ledger identity (whose money
    moved) stays ``weather_ensemble``: re-filing the ensemble's fills under ``weather``
    would mix two books' money (the 2026-08-04 split this identity was aligned to end)."""
    checkpoint, plugins = _book("paper_weather_ensemble")
    trader = _trader(checkpoint, plugins)
    assert trader._ledger_domain_for("KXHIGHNY-26SEP26-B69.5") == "weather_ensemble"


def test_the_ensembles_sweep_settles_its_weather_rows_and_captures_its_determinations():
    """Through ``_settle_signal_forecasts`` itself: the weather rows are read and settled,
    and the venue-determination capture is offered the book's contracts, so its held
    positions no longer depend on sibyl-paper-weather's sweep running."""
    from sibyl.learning.settlement_bus import SettlementBus

    checkpoint, plugins = _book("paper_weather_ensemble")
    trader = _trader(checkpoint, plugins)
    trader._settlement_bus = SettlementBus()
    trader._config.tournament_model_id = ""
    trader._config.production_model_id = ""
    cid = "KXHIGHNY-26SEP26-B69.5"
    asked: list[str] = []
    settled: list[tuple[str, str, bool]] = []
    captured: list[tuple[str, set[str]]] = []

    class _Ledger:
        def open_forecast_rows_for_domain(self, d: str) -> list[dict[str, Any]]:
            asked.append(d)
            return [
                {
                    "contract_id": cid,
                    "prediction_id": "p1",
                    "model_id": "weather_v2",
                    "model_version": 2,
                    "regime_id": "1",
                    "predicted_prob": 0.6,
                }
            ]

        def mark_settled_forecasts(self, *, contract_id: str, model_id: str, outcome: bool,
                                   **kw: Any) -> int:  # fmt: skip
            settled.append((contract_id, model_id, outcome))
            return 1

    trader._alpha_ledger = _Ledger()
    trader._pnl_tracker.open_position_ids = set()
    trader._capture_venue_determinations = lambda d, cids: captured.append((d, set(cids)))  # type: ignore[method-assign]
    trader._contract_settler = lambda cids: [(c, True, 70.0) for c in cids]
    trader._settle_signal_forecasts()
    assert asked == ["weather"]
    assert settled == [(cid, "weather_v2", True)]
    assert captured and captured[0][0] == "weather" and cid in captured[0][1]
    assert "no_resolvable_domain" not in trader._signal_settle_skips


@pytest.mark.parametrize(
    ("book", "want"),
    [
        ("paper_weather", {"weather"}),  # nonconforming stem: None, then the plugins
        ("paper_nfl", {"nfl"}),  # no checkpoint_path: None, then the plugins (round 1, S2)
        ("paper_mlb", {"mlb"}),
        ("paper_nhl", {"nhl"}),
        ("paper_economics", {"economics"}),
        ("paper_crypto", set()),  # its own Kalshi-public path
        ("paper_futures", set()),
        ("paper_futures_commodity", set()),  # 'futures_commodity', a futures plugin
        ("paper_equities_30d", set()),
    ],
)
def test_control_every_other_book_sweeps_what_it_did(book, want):
    """MUST SURVIVE (passes on f167f2e53): each committed book's sweep domains, from its
    real checkpoint path and plugins. Only the ensemble moves."""
    checkpoint, plugins = _book(book)
    assert _trader(checkpoint, plugins)._forecast_settle_domains() == want


def test_a_declared_non_resolvable_domain_never_falls_through():
    """MUST SURVIVE. A DECLARED ``ledger_domain`` is honoured strictly: a book that
    declares crypto sweeps nothing on this path even with a resolvable plugin
    registered (crypto settles via its own Kalshi-public path)."""
    trader = _trader("data/paper_crypto_state.json", {"weather"}, ledger_domain="crypto")
    assert trader._forecast_settle_domains() == set()


def test_a_declared_resolvable_domain_is_the_sweep():
    trader = _trader("data/paper_weather_ensemble_state.json", {"weather", "nhl"},
                     ledger_domain="nhl")  # fmt: skip
    assert trader._forecast_settle_domains() == {"nhl"}


def test_a_derived_name_that_is_a_resolvable_market_is_kept():
    """MUST SURVIVE. The checkpoint stem stays first when it IS a resolvable market."""
    trader = _trader("data/paper_mlb_state.json", {"mlb"})
    assert trader._forecast_settle_domains() == {"mlb"}


def test_the_plugins_decide_only_within_the_resolvable_set():
    """A derived book name falls back to the plugins, never beyond what is resolvable."""
    trader = _trader("data/paper_weather_ensemble_state.json", {"weather", "crypto"})
    assert trader._forecast_settle_domains() == {"weather"} & _RESULT_RESOLVABLE_DOMAINS
    assert _trader("data/paper_widgets_state.json", {"crypto"})._forecast_settle_domains() == set()


# ── round 1 (tau's adjudication 2026-09-26): three pins the verify stage proved missing ──


def test_s1_a_none_ledger_domain_is_not_a_declaration():
    """``_config.ledger_domain`` = None is unset, not declared: it takes the derived path.
    (``if declared != ""`` would treat it as a declaration and sweep nothing.)"""
    checkpoint, plugins = _book("paper_weather_ensemble")
    trader = _trader(checkpoint, plugins)
    trader._config.ledger_domain = None
    assert trader._forecast_settle_domains() == {"weather"}


@pytest.mark.parametrize(
    ("plugins", "want"), [({"nfl"}, {"nfl"}), ({"nhl", "crypto"}, {"nhl"}), ({"mlb"}, {"mlb"})]
)
def test_s2_the_plugin_fallback_is_the_plugins_not_weather(plugins, want):
    """A derived book name that is not a market falls back to WHATEVER plugins the book
    registers, intersected with the resolvable set: not a hard-coded weather."""
    trader = _trader("data/paper_widgets_state.json", plugins)
    assert trader._process_ledger_domain() in (None, "widgets")
    assert trader._forecast_settle_domains() == want


def test_s3_a_resolvable_derived_market_is_the_whole_answer():
    """Exclusivity: a derived resolvable stem is EXACTLY the sweep, never unioned with the
    book's other resolvable plugins."""
    trader = _trader("data/paper_mlb_state.json", {"weather"})
    assert trader._process_ledger_domain() == "mlb"
    assert trader._forecast_settle_domains() == {"mlb"}
