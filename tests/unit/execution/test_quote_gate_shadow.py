"""Measure before enforcing: the quote gate in shadow mode.

Enabling `require_real_quotes` for weather would arm a gate that has never
evaluated a real weather quote, on a book whose real-quote availability rate is
unknown. Weather books go one-sided routinely near resolution and `update_quote`
rejects one-sided quotes, so "no fresh real quote" may be the common case — and
enforcing immediately could silence the domain almost entirely, which would look
identical to a broken wire.

Shadow mode evaluates the gate and LOGS the verdict without blocking, so the
would-have-blocked rate is measured first and the threshold is set from data
rather than from a guess borrowed off crypto.
"""

from __future__ import annotations

from types import SimpleNamespace

from sibyl.execution import live_trader as lt


def _trader(*, domains, shadow_domains, require=True, quote=None):
    t = lt.LiveTrader.__new__(lt.LiveTrader)
    t._config = SimpleNamespace(
        quote_quality_require_real=require,
        quote_quality_domains=domains,
        quote_quality_shadow_domains=shadow_domains,
        quote_quality_max_age_s=240.0,
        quote_quality_max_spread_cents=20,
    )
    t._resolve_signal_domain = lambda sig: "weather"
    # the verdict checks the client exposes a quote surface before consulting it
    t._client = SimpleNamespace(quote_quality=lambda cid: quote)
    t._quote_quality_info = lambda cid: quote
    return t


def _sig():
    return SimpleNamespace(contract_id="KXHIGHNY-26AUG27-B84.5", metadata={})


BAD = {
    "source": "model_seed",
    "age_s": 9999.0,
    "bid_cents": None,
    "ask_cents": None,
    "spread_cents": None,
    "fresh": False,
}
GOOD = {
    "source": "kalshi_live",
    "age_s": 3.0,
    "bid_cents": 40,
    "ask_cents": 44,
    "spread_cents": 4,
    "fresh": True,
}


def test_an_enforcing_domain_is_blocked():
    t = _trader(domains=["weather"], shadow_domains=[], quote=BAD)
    assert t._quote_quality_rejects(_sig()) is not None


def test_a_shadow_domain_is_NOT_blocked(caplog):
    """The whole point: the verdict is computed, the trade proceeds."""
    t = _trader(domains=[], shadow_domains=["weather"], quote=BAD)
    assert t._quote_quality_rejects(_sig()) is None


def test_a_shadow_domain_still_records_the_verdict(caplog):
    """A shadow gate that does not report is just a disabled gate — the
    would-have-blocked rate is the entire deliverable."""
    import logging

    t = _trader(domains=[], shadow_domains=["weather"], quote=BAD)
    with caplog.at_level(logging.INFO):
        t._quote_quality_rejects(_sig())
    assert any("quote_quality shadow" in r.message for r in caplog.records)


def test_a_shadow_domain_with_a_good_quote_reports_a_pass(caplog):
    """Both verdicts must be recorded, or the rate has no denominator."""
    import logging

    t = _trader(domains=[], shadow_domains=["weather"], quote=GOOD)
    with caplog.at_level(logging.INFO):
        assert t._quote_quality_rejects(_sig()) is None
    msgs = [r.message for r in caplog.records if "quote_quality shadow" in r.message]
    assert msgs and "pass" in msgs[-1]


def test_a_domain_outside_both_lists_is_untouched():
    t = _trader(domains=["crypto"], shadow_domains=[], quote=BAD)
    assert t._quote_quality_rejects(_sig()) is None


def test_a_domain_in_BOTH_lists_still_enforces():
    """Shadow is for domains not yet trusted to enforce. It must never become a
    way to silently disarm one that already is — otherwise adding a domain to
    the shadow list would quietly turn its live gate off."""
    t = _trader(domains=["weather"], shadow_domains=["weather"], quote=BAD)
    assert t._quote_quality_rejects(_sig()) is not None


def test_shadow_domains_is_plumbed_from_config_to_trader():
    """The gate reads `quote_quality_shadow_domains` off LiveTraderConfig, which
    the factory must populate from the TOML block. A shadow list that never
    reaches the trader is a config knob with no consumer — the failure mode this
    repo has shipped six times."""
    import inspect

    from sibyl.cli import factory
    from sibyl.config.schema import QuoteQualityConfig
    from sibyl.execution.live_trader import LiveTraderConfig

    assert hasattr(QuoteQualityConfig(), "shadow_domains")
    assert hasattr(LiveTraderConfig(), "quote_quality_shadow_domains")
    assert "quote_quality_shadow_domains=" in inspect.getsource(factory)


def test_shadow_works_with_enforcement_OFF(caplog):
    """The natural operator action is `shadow_domains: ["weather"]` with
    `require_real_quotes` left alone — measure first, promote later.

    That produced TOTAL SILENCE: the gate short-circuited on the master switch
    before ever reaching the shadow path, so a configured shadow list emitted
    nothing and looked identical to "everything passes". Given this repo's
    history — an un-failable census, a gate found inert only at deploy — a
    silently-inert shadow mode is precisely the wrong failure.
    """
    import logging

    t = _trader(domains=[], shadow_domains=["weather"], require=False, quote=BAD)
    with caplog.at_level(logging.INFO):
        assert t._quote_quality_rejects(_sig()) is None
    assert any("quote_quality shadow" in r.message for r in caplog.records), (
        "shadow produced no observation with enforcement off"
    )


def test_enforcement_off_still_blocks_nothing_outside_shadow():
    """The master switch keeps its meaning for non-shadow domains."""
    t = _trader(domains=["weather"], shadow_domains=[], require=False, quote=BAD)
    assert t._quote_quality_rejects(_sig()) is None


def test_both_lists_with_enforcement_OFF_still_shadows(caplog):
    """The mid-transition config: an operator has added the domain to `domains`
    in preparation but has not flipped `require_real` yet, and left it in
    `shadow_domains`.

    That produced SILENCE — no enforcement (correct, the switch is off) and no
    shadow observation either (surprising, since shadow was explicitly asked
    for). Shadow now yields only to ACTIVE enforcement, so the informative
    behaviour is the default and silence requires asking for neither.
    """
    import logging

    t = _trader(domains=["weather"], shadow_domains=["weather"], require=False, quote=BAD)
    with caplog.at_level(logging.INFO):
        assert t._quote_quality_rejects(_sig()) is None
    assert any("quote_quality shadow" in r.message for r in caplog.records)


def test_shadow_observes_exempt_exits(caplog):
    """Exits fire when books go stale or one-sided, so they are exactly the
    quote-starved cohort. Returning early skipped them from shadow, which
    systematically undercounted the would-have-blocked rate in the case that most
    justifies measuring it — and left the exemption's own correctness unverifiable
    from shadow data, since shadow never saw an exit."""
    import logging
    from types import SimpleNamespace

    t = _trader(domains=[], shadow_domains=["weather"], require=False, quote=BAD)
    sig = _sig()
    sig.side = "yes"
    held = SimpleNamespace(contract_id=sig.contract_id, quantity=10, side="no")

    with caplog.at_level(logging.INFO):
        assert t._quote_quality_rejects(sig, positions=[held]) is None
    msgs = [r.message for r in caplog.records if "quote_quality shadow" in r.message]
    assert msgs, "an exempt exit produced no shadow observation"
    assert "exit-exempt" in msgs[-1], "the exemption must be visible in the record"


def test_enforcement_still_exempts_exits():
    """Never trap a position open because the quote went stale."""
    from types import SimpleNamespace

    t = _trader(domains=["weather"], shadow_domains=[], require=True, quote=BAD)
    sig = _sig()
    sig.side = "yes"
    held = SimpleNamespace(contract_id=sig.contract_id, quantity=10, side="no")
    assert t._quote_quality_rejects(sig, positions=[held]) is None
    assert t._quote_quality_rejects(sig, positions=[]) is not None
