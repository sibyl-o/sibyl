"""ADR-013 cutover bug: the fill producer tagged every book's fills 'unknown'.

``TraderConfig`` has no ``domain`` field, so ``_shadow_ledger_fill`` read an
always-empty ``self._config.domain`` and dumped crypto/economics/nhl/futures
fills into a single ``"unknown"`` bucket the per-domain soak never reconciled.
These pin the per-contract resolution (registry → static prefix → "unknown")
and that the producer actually writes the resolved domain.
"""

from __future__ import annotations

import logging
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


# ── one book must not have two ledger identities (2026-08-04) ────────────────
#
# `_shadow_ledger_fill` tags with the PROCESS-level domain (the checkpoint stem),
# falling back to per-contract resolution. The settlement producer was passed the
# PLUGIN/market domain instead — the right identity for the settlement record and
# the bus event ("whose model predicted this"), and the wrong one for the ledger
# ("whose money moved").
#
# Measured on live gmk: `sibyl-paper-weather-ensemble` (checkpoint
# `paper_weather_ensemble_state.json`, launched with `--domain weather`) wrote 26
# fills under `weather_ensemble` and every settlement under `weather`. Confirmed to
# the cent across all 10 of its contracts — a `weather` settlement row equal to
# exactly -(ensemble cost basis) on a loss, or (qty*100 - cost) on a win.
#
# It cost twice: the ensemble read as settlement-starved while fully settled, and
# `weather`'s own settlement series was contaminated with another book's P&L.
# Invisible on the plain weather book because its two identities coincide — which
# is precisely why nothing caught it for the book where they don't.


class _CapturingLedger:
    """Records what domain each event_type was written under."""

    def __init__(self):
        self.events = []

    def __call__(self, event):
        self.events.append(event)

    def domains_by_type(self) -> dict[str, set[str]]:
        out: dict[str, set[str]] = {}
        for e in self.events:
            out.setdefault(e.event_type, set()).add(e.domain)
        return out


def _book(monkeypatch, checkpoint: str, plugin_domain: str, contract: str):
    """A trader whose CHECKPOINT stem and PLUGIN domain deliberately disagree."""
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    t = LiveTrader.__new__(LiveTrader)
    t._domain_registry = _FakeRegistry({contract: plugin_domain})
    t._config = SimpleNamespace(checkpoint_path=checkpoint)
    t._ledger_account = lambda: "paper"
    return t


def test_fill_and_settlement_agree_when_stem_and_plugin_DISAGREE(monkeypatch):
    """THE regression. One book, one ledger identity — for every event type."""
    contract = "KXHIGHMIA-26AUG02-B90.5"
    cap = _CapturingLedger()
    monkeypatch.setattr("sibyl.learning.paper_ledger.append_event", cap)

    t = _book(monkeypatch, "data/paper_weather_ensemble_state.json", "weather", contract)

    order = SimpleNamespace(
        contract_id=contract, side="yes", quantity=205, order_id="o-1", fee_cents=0
    )
    t._shadow_ledger_fill(order, 50, quantity=205)
    # The fill producer is fail-soft: a missing attribute is swallowed and the
    # event silently never lands. Assert it landed BEFORE asserting anything
    # about domains, or this test passes while measuring nothing.
    assert any(e.event_type == "fill" for e in cap.events), (
        "no fill event was appended — the fixture is wrong, not the code"
    )
    # No domain argument: the writer resolves it, so the plugin domain the
    # settlement RECORD legitimately carries cannot leak into the ledger.
    t._shadow_ledger_settlement(contract, False, -10285)

    by_type = cap.domains_by_type()
    assert by_type.get("fill") == {"weather_ensemble"}, by_type
    assert by_type.get("settlement") == {"weather_ensemble"}, (
        "the settlement was filed under the PLUGIN domain — this book's fills and "
        f"settlements now live under two different identities: {by_type}"
    )
    assert len(set().union(*by_type.values())) == 1, (
        f"one book wrote under more than one ledger domain: {by_type}"
    )


def test_the_plain_weather_books_stem_parse_DECLINES(monkeypatch):
    """NOT a regression test — it pins the assumption my production analysis rested on.

    Renamed and re-scoped after a panel leg read my own mutation output more
    carefully than I did: under the mutation that recreates the bug's mechanism
    (settlement resolving per-contract only) the harness reported "1 failed, 8
    passed" — and the 8 included this test. It passes whether the fix is right or
    wrong, so calling it "unaffected by the fix" overclaimed.

    What it does prove, and what is worth keeping: `paper_state_weather_v2.json`
    is `paper_state_<X>`, not `paper_<X>_state`, so the stem parse DECLINES and
    per-contract resolution supplies "weather". That is why the plain book's two
    identities coincide, which is the whole reason the split went unseen — and it
    is also the interaction surface with the `domain_from_checkpoint_path()` fix
    shipped the same day.
    """
    contract = "KXHIGHNY-26AUG05-B80.5"
    cap = _CapturingLedger()
    monkeypatch.setattr("sibyl.learning.paper_ledger.append_event", cap)

    # `paper_state_weather_v2.json` is `paper_state_<X>`, not `paper_<X>_state`,
    # so the stem parse declines and per-contract resolution wins.
    t = _book(monkeypatch, "data/paper_state_weather_v2.json", "weather", contract)
    assert t._process_ledger_domain() is None

    order = SimpleNamespace(
        contract_id=contract, side="yes", quantity=50, order_id="o-2", fee_cents=0
    )
    t._shadow_ledger_fill(order, 40, quantity=50)
    assert any(e.event_type == "fill" for e in cap.events), "fixture wrong: no fill appended"
    t._shadow_ledger_settlement(contract, True, 3000)

    by_type = cap.domains_by_type()
    assert by_type.get("fill") == {"weather"}
    assert by_type.get("settlement") == {"weather"}


def test_the_domain_is_not_hardcoded_to_the_first_test_fixture(monkeypatch):
    """A DIFFERENT stem/plugin pair, because two mutations survive a single one.

    `domain = self._process_ledger_domain() or "weather_ensemble"` — or any other
    constant that happens to match the regression fixture — passes the test above.
    Running a second, unrelated book through the same assertion kills that class.
    """
    contract = "KXBTC-26AUG05-B65000"
    cap = _CapturingLedger()
    monkeypatch.setattr("sibyl.learning.paper_ledger.append_event", cap)

    t = _book(monkeypatch, "data/paper_crypto_mom_state.json", "crypto", contract)

    order = SimpleNamespace(
        contract_id=contract, side="yes", quantity=10, order_id="o-3", fee_cents=0
    )
    t._shadow_ledger_fill(order, 60, quantity=10)
    assert any(e.event_type == "fill" for e in cap.events), "fixture wrong: no fill appended"
    t._shadow_ledger_settlement(contract, True, 400)

    by_type = cap.domains_by_type()
    assert by_type.get("fill") == {"crypto_mom"}, by_type
    assert by_type.get("settlement") == {"crypto_mom"}, by_type


def test_a_RAISING_registry_still_lands_the_settlement(monkeypatch):
    """Fail-soft must degrade the VALUE, not drop the EVENT.

    Moving domain resolution inside the writer's catch-all `try` could have turned
    "registry raised -> warn, write under a degraded domain" into "registry raised
    -> event silently dropped". A fill present with its settlement missing is
    exactly the settlement-starved signature this whole investigation chased, so
    the difference matters more than usual. Pinned rather than assumed, because
    `_resolve_ledger_domain`'s fail-softness was documented, not proven.
    """
    contract = "KXHIGHNY-26AUG05-B80.5"
    cap = _CapturingLedger()
    monkeypatch.setattr("sibyl.learning.paper_ledger.append_event", cap)

    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    t = LiveTrader.__new__(LiveTrader)
    t._domain_registry = _FakeRegistry(raises=True)  # get_plugin explodes
    t._config = SimpleNamespace(checkpoint_path="data/paper_state_weather_v2.json")
    t._ledger_account = lambda: "paper"

    t._shadow_ledger_settlement(contract, True, 3000)

    settlements = [e for e in cap.events if e.event_type == "settlement"]
    assert settlements, "a raising registry DROPPED the settlement event entirely"
    assert settlements[0].domain, "the event landed with an empty domain"


def test_a_multi_domain_book_falls_back_per_contract_for_BOTH_writers(monkeypatch):
    """The >1-plugin branch of `_process_ledger_domain` had no coverage at all,
    so any mutation confined to it survived — both writers call it identically, so
    agreement assertions stay green no matter what it returns."""
    c_btc, c_wx = "KXBTC-26AUG05-B65000", "KXHIGHNY-26AUG05-B80.5"
    cap = _CapturingLedger()
    monkeypatch.setattr("sibyl.learning.paper_ledger.append_event", cap)

    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    reg = _FakeRegistry({c_btc: "crypto", c_wx: "weather"})
    reg._plugins = {"crypto": object(), "weather": object()}  # >1 -> multi-domain
    t = LiveTrader.__new__(LiveTrader)
    t._domain_registry = reg
    # A stem that WOULD parse — proving the multi-domain guard wins over it.
    t._config = SimpleNamespace(checkpoint_path="data/paper_crypto_state.json")
    t._ledger_account = lambda: "paper"
    assert t._process_ledger_domain() is None, "the >1-plugin guard did not engage"

    for cid, dom in ((c_btc, "crypto"), (c_wx, "weather")):
        order = SimpleNamespace(
            contract_id=cid, side="yes", quantity=1, order_id=f"o-{cid}", fee_cents=0
        )
        t._shadow_ledger_fill(order, 50, quantity=1)
        t._shadow_ledger_settlement(cid, True, 100)
        got = {e.domain for e in cap.events if e.contract_id == cid}
        assert got == {dom}, f"{cid} split across domains: {got}"


def test_a_RAISING_process_domain_still_lands_the_event(monkeypatch, caplog):
    """The helper must be TOTAL — a raise here drops the ROW, not just the label.

    Four review legs flagged this independently and they were right: both writers
    call the helper INSIDE their catch-all `except Exception`, so anything that
    escapes it means no row is written at all. `_resolve_ledger_domain` swallows
    its own errors, but `_process_ledger_domain` touches `self._config` and
    `self._domain_registry` directly and does not.

    My earlier raising-registry test did NOT cover this: it made `get_plugin`
    explode, which `_resolve_ledger_domain` catches internally. This one breaks the
    other dependency.
    """
    contract = "KXHIGHNY-26AUG05-B80.5"
    cap = _CapturingLedger()
    monkeypatch.setattr("sibyl.learning.paper_ledger.append_event", cap)
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")

    class _ExplodingConfig:
        @property
        def ledger_domain(self):
            raise RuntimeError("config boom")

    t = LiveTrader.__new__(LiveTrader)
    t._domain_registry = _FakeRegistry({contract: "weather"})
    t._config = _ExplodingConfig()
    t._ledger_account = lambda: "paper"

    import sibyl.execution.live_trader as lt_mod

    monkeypatch.setattr(lt_mod, "_LEDGER_DOMAIN_RESOLUTION_WARNED", False)
    with caplog.at_level(logging.WARNING):
        t._shadow_ledger_settlement(contract, True, 3000)
        order = SimpleNamespace(
            contract_id=contract, side="yes", quantity=1, order_id="o-x", fee_cents=0
        )
        t._shadow_ledger_fill(order, 50, quantity=1)

    kinds = {e.event_type for e in cap.events}
    assert kinds == {"settlement", "fill"}, (
        f"a raising _process_ledger_domain DROPPED rows entirely, got {kinds}"
    )
    # FALL-THROUGH, not bail-to-unknown. Only the step that raised is skipped, so
    # the registry still supplies the CORRECT domain during the broken window.
    # Bailing would tag early events "unknown" and later ones "weather" — one
    # book, two identities, split by time instead of by event type, which is this
    # module's own bug wearing a different hat.
    assert all(e.domain == "weather" for e in cap.events), (
        f"expected per-contract resolution to still work, got {[e.domain for e in cap.events]}"
    )
    # LATCHED: loud once, quiet after. Without this assertion the throttle ships
    # unpinned and a mutation deleting the log stays green.
    warns = [r for r in caplog.records if "ledger domain resolution raised" in r.getMessage()]
    assert len(warns) == 1, (
        f"expected exactly ONE warning across two events, got {len(warns)} — the "
        "latch is not holding, and this path runs ~2x per traded contract forever"
    )


def test_an_explicit_config_ledger_domain_wins(monkeypatch):
    """`_process_ledger_domain` prefers `config.ledger_domain` over the checkpoint
    stem, and nothing exercised that branch — a mutation ignoring `explicit` and
    always using the stem stayed green. It is also the documented escape hatch for
    a book whose filename cannot express its identity, so it needs to work."""
    contract = "KXHIGHNY-26AUG05-B80.5"
    cap = _CapturingLedger()
    monkeypatch.setattr("sibyl.learning.paper_ledger.append_event", cap)
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")

    t = LiveTrader.__new__(LiveTrader)
    t._domain_registry = _FakeRegistry({contract: "weather"})
    # Plugin says "weather"; explicit config must beat it. (Deliberately NOT
    # claiming what the stem would parse to — this test never executes that
    # parse, and an unverified comment is the genre being corrected upstream.)
    t._config = SimpleNamespace(
        checkpoint_path="data/paper_weather_ensemble_state.json",
        ledger_domain="weather_ensemble_v2",
    )
    t._ledger_account = lambda: "paper"

    order = SimpleNamespace(
        contract_id=contract, side="yes", quantity=1, order_id="o-y", fee_cents=0
    )
    t._shadow_ledger_fill(order, 50, quantity=1)
    t._shadow_ledger_settlement(contract, True, 100)

    assert {e.domain for e in cap.events} == {"weather_ensemble_v2"}, (
        f"explicit config.ledger_domain was ignored: {[e.domain for e in cap.events]}"
    )
