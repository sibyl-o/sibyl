"""ADR-009 cutover bug: the fill producer tagged every book's fills 'unknown'.

``TraderConfig`` has no ``domain`` field, so ``_shadow_ledger_fill`` read an
always-empty ``self._config.domain`` and dumped crypto/economics/nhl/futures
fills into a single ``"unknown"`` bucket the per-domain soak never reconciled.
These pin the per-contract resolution (registry → static prefix → "unknown")
and that the producer actually writes the resolved domain.
"""

from __future__ import annotations

from types import SimpleNamespace

from sibyl.execution.live_trader import LiveTrader


class _FakePlugin:
    def __init__(self, name: str):
        self.name = name


class _FakeRegistry:
    def __init__(self, mapping: dict[str, str] | None = None, raises: bool = False):
        self._mapping = mapping or {}
        self._raises = raises

    def get_plugin(self, contract_id: str):
        if self._raises:
            raise RuntimeError("registry boom")
        name = self._mapping.get(contract_id)
        return _FakePlugin(name) if name else None


def _bare_trader(registry) -> LiveTrader:
    t = LiveTrader.__new__(LiveTrader)  # skip __init__
    t._domain_registry = registry
    return t


def test_resolves_domain_via_registry():
    t = _bare_trader(_FakeRegistry({"KXBTC-26JUN-B65": "crypto"}))
    assert t._resolve_ledger_domain("KXBTC-26JUN-B65") == "crypto"


def test_falls_back_to_static_resolver(monkeypatch):
    # Registry returns None → static ticker resolver wins.
    monkeypatch.setattr(
        "sibyl.learning.ticker_domain_resolver.resolve_domain_from_ticker",
        lambda cid: "economics" if cid.startswith("KXFED") else None,
    )
    t = _bare_trader(_FakeRegistry({}))
    assert t._resolve_ledger_domain("KXFED-26JUN") == "economics"


def test_registry_exception_falls_through_to_static(monkeypatch):
    monkeypatch.setattr(
        "sibyl.learning.ticker_domain_resolver.resolve_domain_from_ticker",
        lambda cid: "nhl",
    )
    t = _bare_trader(_FakeRegistry(raises=True))
    assert t._resolve_ledger_domain("KXNHL-X") == "nhl"


def test_unknown_when_nothing_resolves(monkeypatch):
    monkeypatch.setattr(
        "sibyl.learning.ticker_domain_resolver.resolve_domain_from_ticker",
        lambda cid: None,
    )
    t = _bare_trader(_FakeRegistry({}))
    assert t._resolve_ledger_domain("MYSTERY-1") == "unknown"


def test_no_registry_uses_static_only(monkeypatch):
    monkeypatch.setattr(
        "sibyl.learning.ticker_domain_resolver.resolve_domain_from_ticker",
        lambda cid: "crypto",
    )
    t = _bare_trader(None)
    assert t._resolve_ledger_domain("KXBTC-X") == "crypto"


def test_shadow_fill_writes_resolved_domain_not_unknown(monkeypatch):
    """The producer end-to-end: a fill on a crypto contract is logged under
    'crypto', NOT the old always-empty config.domain → 'unknown'."""
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    captured = []
    monkeypatch.setattr(
        "sibyl.learning.paper_ledger.append_event",
        lambda ev, **k: (captured.append(ev), True)[1],
    )
    t = _bare_trader(_FakeRegistry({"KXBTC-26JUN-B65": "crypto"}))
    t._config = SimpleNamespace(mode="paper")  # _ledger_account reads .mode; no .domain
    order = SimpleNamespace(
        contract_id="KXBTC-26JUN-B65",
        side=SimpleNamespace(value="yes"),
        filled_quantity=50,
        order_id="abc-123",
    )
    t._shadow_ledger_fill(order, fill_price=41)

    assert len(captured) == 1
    ev = captured[0]
    assert ev.domain == "crypto"
    assert ev.account == "paper"
    assert ev.event_type == "fill"
    assert ev.quantity == 50
    assert ev.price_cents == 41


def test_shadow_fill_noop_when_shadow_off(monkeypatch):
    monkeypatch.delenv("SIBYL_PAPER_LEDGER_SHADOW", raising=False)
    captured = []
    monkeypatch.setattr(
        "sibyl.learning.paper_ledger.append_event",
        lambda ev, **k: (captured.append(ev), True)[1],
    )
    t = _bare_trader(_FakeRegistry({"X": "crypto"}))
    t._config = SimpleNamespace(mode="paper")
    order = SimpleNamespace(
        contract_id="X", side=SimpleNamespace(value="yes"), filled_quantity=1, order_id="o"
    )
    t._shadow_ledger_fill(order, fill_price=50)
    assert captured == []
