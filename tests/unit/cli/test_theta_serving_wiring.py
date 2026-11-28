"""RSI S3: the factory attaches the weather θ serving sidecar only on an explicit opt-in.

``[domains.weather] serve_registry_theta = true`` (a literal true) on a PAPER book whose
strategy applies it. A live book, or a strategy that cannot apply it, refuses to boot: a
sidecar that cannot change what is traded would make the capability file claim θ while
the book traded the incumbent. A registry that cannot be read is NOT a refusal: the book
starts in HOLD. Any book without the opt-in (the ensemble book) is untouched.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from sibyl.cli.factory import _wire_theta_serving
from sibyl.config.schema import DomainConfig, RiskConfig, SibylConfig, TraderConfig
from sibyl.domains.weather import theta_serving as ts


def _cfg(extra: dict[str, Any]) -> SibylConfig:
    return SibylConfig(
        risk=RiskConfig(bankroll_cents=50_000),
        domains={"weather": DomainConfig(enabled=True, model_dir="models/weather_v2", extra=extra)},
        trader=TraderConfig(mode="paper", contract_ids=[]),
    )


class _Trader:
    def __init__(self, accepts: bool = True) -> None:
        self.accepts = accepts
        self.server: Any = None
        self._strategy = SimpleNamespace(name="weather_fed:directional")

    def set_theta_server(self, server: Any) -> bool:
        if self.accepts:
            self.server = server
        return self.accepts


class _EmptyTier:
    def get_paper_active(self, domain: str) -> None:  # noqa: ARG002
        return None


def _registry(monkeypatch: pytest.MonkeyPatch, factory: Any) -> None:
    monkeypatch.setattr("sibyl.models.registry.ModelRegistry", factory)


def _opt_in(tmp_path: Path, **more: Any) -> dict[str, Any]:
    return {ts.CONFIG_KEY: True, ts.CAPABILITY_PATH_KEY: str(tmp_path / "cap.json"), **more}


@pytest.mark.parametrize("extra", [{}, {ts.CONFIG_KEY: "true"}, {ts.CONFIG_KEY: 1}])
def test_without_a_literal_true_opt_in_nothing_is_wired(extra, monkeypatch) -> None:
    def boom(*_a: Any, **_k: Any) -> None:
        raise AssertionError("the registry must not be read")

    _registry(monkeypatch, boom)
    trader = _Trader()
    _wire_theta_serving(trader, _cfg(extra), ["weather"], paper=True)
    assert trader.server is None


def test_the_opt_in_wires_a_server_that_reads_the_registry_at_boot(tmp_path, monkeypatch) -> None:
    _registry(monkeypatch, lambda *a, **k: _EmptyTier())
    trader = _Trader()
    _wire_theta_serving(trader, _cfg(_opt_in(tmp_path)), ["weather"], paper=True)
    assert isinstance(trader.server, ts.ThetaServer)
    assert trader.server.mode is ts.Mode.INCUMBENT
    assert ts.read_capability(tmp_path / "cap.json")["mode"] == "incumbent"


def test_an_unreadable_registry_at_boot_holds_and_does_not_refuse(tmp_path, monkeypatch) -> None:
    def down(*_a: Any, **_k: Any) -> None:
        raise OSError("registry backend unavailable")

    _registry(monkeypatch, down)
    trader = _Trader()
    _wire_theta_serving(trader, _cfg(_opt_in(tmp_path)), ["weather"], paper=True)
    assert trader.server.mode is ts.Mode.HOLD
    assert trader.server.resolution.code == "registry_unreadable"


def test_a_live_book_refuses(tmp_path, monkeypatch) -> None:
    _registry(monkeypatch, lambda *a, **k: _EmptyTier())
    with pytest.raises(ValueError, match="LIVE book"):
        _wire_theta_serving(_Trader(), _cfg(_opt_in(tmp_path)), ["weather"], paper=False)


def test_a_strategy_that_cannot_apply_it_refuses(tmp_path, monkeypatch) -> None:
    _registry(monkeypatch, lambda *a, **k: _EmptyTier())
    with pytest.raises(ValueError, match="cannot apply a served"):
        _wire_theta_serving(
            _Trader(accepts=False), _cfg(_opt_in(tmp_path)), ["weather"], paper=True
        )


def test_a_book_with_a_strategy_selector_refuses(tmp_path, monkeypatch) -> None:
    _registry(monkeypatch, lambda *a, **k: _EmptyTier())
    trader = _Trader()
    trader._strategy_selector = object()
    with pytest.raises(ValueError, match="strategy selector"):
        _wire_theta_serving(trader, _cfg(_opt_in(tmp_path)), ["weather"], paper=True)


def test_another_domains_book_is_untouched(tmp_path) -> None:
    trader = _Trader()
    _wire_theta_serving(trader, _cfg(_opt_in(tmp_path)), ["crypto"], paper=True)
    assert trader.server is None


def test_the_directional_strategy_under_the_weather_wrapper_applies_it() -> None:
    from sibyl.domains.weather.strategy_wrapper import WeatherStrategyWrapper
    from sibyl.trading.directional import DirectionalConfig, DirectionalStrategy

    child = DirectionalStrategy(config=DirectionalConfig())
    wrapper = WeatherStrategyWrapper(child, feeder=None, registry=None)
    server = ts.ThetaServer(registry_factory=lambda: None, capability_path=None)
    assert wrapper.set_theta_server(server) is True
    assert child._theta_server is server
    assert WeatherStrategyWrapper(SimpleNamespace(), None, None).set_theta_server(server) is False
