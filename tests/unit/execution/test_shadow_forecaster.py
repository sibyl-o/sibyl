"""Phase 1 Task 1: ``ShadowForecaster`` core — identity, fail-soft observe, explicit
mint+record.

Fakes only (no PG, no disk, no network) — the plan's injected-ports contract:
``ledger`` / ``registry_fetch`` / ``model_loader`` are all test doubles. Task 1
does not exercise ``maybe_reload()`` (Task 2) — tests set ``_entry``/``_model``
directly, exactly as ``maybe_reload`` will do once it lands.

The mis-attribution regression test (a) is THE most important test in this
phase: a shadow prediction must carry the SHADOW's explicit
``(model_id, model_version)``, never anything inferred from config/registry
state at record time.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime
from typing import Any

import pandas as pd
from structlog.testing import capture_logs

from sibyl.domains.crypto import bracket_scan
from sibyl.execution.shadow_forecaster import ShadowForecaster
from sibyl.models.registry import ModelEntry
from sibyl.trading.signal import Signal


class _FakeLedger:
    """Captures ``record_prediction`` calls; always returns a fixed prediction id."""

    def __init__(self, *, return_value: str | None = "pid-1") -> None:
        self.calls: list[Signal] = []
        self.call_kwargs: list[dict[str, Any]] = []
        self._return_value = return_value

    def record_prediction(
        self, signal: Signal, *, market_price_cents: int | None = None, **kwargs: Any
    ) -> str | None:
        self.calls.append(signal)
        self.call_kwargs.append({"market_price_cents": market_price_cents, **kwargs})
        return self._return_value


class _FakeModel:
    """Fake ``CryptoPredictionModel``-shaped model: ``predict_full`` returns the
    real ``probability``/``confidence`` key shape (verify-note 2).

    ``latest_partition_result`` (Task 5 shape, P1b) optionally stubs
    ``latest_partition(event_ticker) -> dict[str, float] | None`` for the
    ``record_event_ladder`` tests — ``None`` (default) mirrors a cold memo."""

    def __init__(
        self,
        *,
        probability: float = 0.65,
        confidence: float = 0.8,
        raise_error: bool = False,
        latest_partition_result: dict[str, float] | None = None,
    ) -> None:
        self.probability = probability
        self.confidence = confidence
        self.raise_error = raise_error
        self.calls: list[tuple[str, Any, dict[str, Any]]] = []
        self.latest_partition_result = latest_partition_result
        self.latest_partition_calls: list[str] = []

    def predict_full(self, contract_id: str, metadata: Any, **context: Any) -> dict[str, Any]:
        self.calls.append((contract_id, metadata, context))
        if self.raise_error:
            raise RuntimeError("boom: predict_full exploded")
        return {"probability": self.probability, "confidence": self.confidence}

    def latest_partition(self, event_ticker: str) -> dict[str, float] | None:
        self.latest_partition_calls.append(event_ticker)
        return self.latest_partition_result


def _entry(
    *, model_id: str = "crypto_v14_shadow", version: int = 3, path: str = "/models/crypto_v14"
) -> ModelEntry:
    return ModelEntry(
        model_id=model_id,
        domain="crypto",
        version=version,
        path=path,
        status="shadow_production",
        trained_at="2026-07-01T00:00:00Z",
        registered_at="2026-07-01T00:00:00Z",
        n_features=53,
    )


def _forecaster(
    ledger: Any,
    *,
    entry: ModelEntry | None = None,
    model: Any = None,
) -> ShadowForecaster:
    """Build a forecaster with (optionally) a pre-loaded model+entry — the state
    ``maybe_reload()`` (Task 2) will populate; Task 1 sets it directly."""
    fc = ShadowForecaster(
        ledger,
        registry_fetch=lambda: None,
        model_loader=lambda path: None,
    )
    fc._entry = entry
    fc._model = model
    return fc


def _context() -> dict[str, Any]:
    return {"spot_price": 62000.0, "data_freshness": {}}


# (a) THE mis-attribution regression test ------------------------------------


def test_observe_records_one_row_with_explicit_shadow_identity():
    ledger = _FakeLedger()
    entry = _entry(model_id="crypto_v14_shadow", version=3, path="/models/crypto_v14")
    model = _FakeModel(probability=0.65, confidence=0.8)
    fc = _forecaster(ledger, entry=entry, model=model)

    fc.observe("KXBTC-26JUL0508-B62000", metadata={}, context=_context(), market_price_cents=55)

    assert len(ledger.calls) == 1
    sig = ledger.calls[0]
    # The keystone assertion: identity is the SHADOW's, minted explicitly —
    # never inferred from any config/registry lookup inside the record path.
    assert sig.metadata["model_id"] == "crypto_v14_shadow"
    assert sig.metadata["model_version"] == 3
    assert sig.metadata["model_dir"] == "/models/crypto_v14"
    assert sig.metadata["forecast_prob"] == 0.65
    assert sig.contract_id == "KXBTC-26JUL0508-B62000"
    assert fc.recorded == 1
    assert fc.errors == 0


# (b) own seen-set: second observe on the same contract does not double-record


def test_observe_same_contract_twice_records_once():
    ledger = _FakeLedger()
    fc = _forecaster(ledger, entry=_entry(), model=_FakeModel())

    fc.observe("KXBTC-26JUL0508-B62000", metadata={}, context=_context(), market_price_cents=55)
    fc.observe("KXBTC-26JUL0508-B62000", metadata={}, context=_context(), market_price_cents=55)

    assert len(ledger.calls) == 1


# (c) independent dedup state: a production-side seen-set must NOT block the shadow


def test_observe_not_blocked_by_production_forecast_seen():
    ledger = _FakeLedger()
    fc = _forecaster(ledger, entry=_entry(), model=_FakeModel())

    # Simulate LiveTrader._forecast_seen-style state that ALREADY contains this
    # contract for the production identity — the forecaster keeps its OWN
    # dedup set and must not consult (or share) this one.
    production_forecast_seen = {"KXBTC-26JUL0508-B62000"}

    fc.observe("KXBTC-26JUL0508-B62000", metadata={}, context=_context(), market_price_cents=55)

    assert len(ledger.calls) == 1  # shadow recorded despite production's seen-set
    assert "KXBTC-26JUL0508-B62000" in production_forecast_seen  # untouched, unread
    assert fc._seen == {"KXBTC-26JUL0508-B62000"}  # forecaster's OWN state


# (d) fail-soft: predict_full raising must never propagate


def test_observe_predict_full_raises_is_swallowed():
    ledger = _FakeLedger()
    model = _FakeModel(raise_error=True)
    fc = _forecaster(ledger, entry=_entry(), model=model)

    fc.observe("KXBTC-26JUL0508-B62000", metadata={}, context=_context(), market_price_cents=55)

    assert ledger.calls == []
    assert fc.errors == 1
    assert fc.recorded == 0
    # Not marked seen — a failed observe must be retryable next cycle.
    assert "KXBTC-26JUL0508-B62000" not in fc._seen


# (e) idle when no model loaded — not an error


def test_observe_with_no_model_loaded_is_idle_not_error():
    ledger = _FakeLedger()
    fc = _forecaster(ledger, entry=None, model=None)

    fc.observe("KXBTC-26JUL0508-B62000", metadata={}, context=_context(), market_price_cents=55)

    assert ledger.calls == []
    assert fc.errors == 0
    assert fc.recorded == 0


# --- Fix wave (panel review): context non-mutation regression ---------------
#
# The panel's worry: observe() unpacks the SAME context dict into the shadow's
# predict_full that production's own predict_full just used. If either
# mutated a context VALUE in-place (e.g. writing columns into the `prices`
# DataFrame), the other side's cached objects would leak state across calls
# sharing one context. Code-inspection verdict (evidence in the commit):
# CryptoFeatureExtractor.extract (src/sibyl/domains/crypto/features/
# extractor.py:195) filters+``.copy()``s `prices` before touching it — grep
# across extractor.py and model.py's predict path (_predict_ml/_predict_
# baseline/_predict_between) turned up zero `df[...] = `/`.loc[...] = `/
# `inplace=True` writes back into any context-supplied DataFrame. This test
# locks the SEAM's own non-mutation contract (observe() itself must never
# touch a context value) independent of that inspection.


def test_observe_does_not_mutate_context():
    ledger = _FakeLedger()

    class _RecordingModel:
        """Records the exact context object(s) it received; mutates nothing."""

        def __init__(self) -> None:
            self.received: dict[str, Any] | None = None

        def predict_full(self, contract_id: str, metadata: Any, **context: Any) -> dict[str, Any]:
            self.received = context
            return {"probability": 0.6, "confidence": 0.7}

    model = _RecordingModel()
    fc = _forecaster(ledger, entry=_entry(), model=model)

    prices = pd.DataFrame({"close": [100.0, 101.0, 102.0], "volume": [10.0, 11.0, 12.0]})
    nested = {"macro": {"VIXCLS": 15.2}, "history": [1, 2, 3]}
    context: dict[str, Any] = {"prices": prices, "nested": nested, "spot_price": 62000.0}
    prices_before = prices.copy(deep=True)
    nested_before = deepcopy(nested)

    fc.observe("KXBTC-26JUL0508-B62000", metadata={}, context=context, market_price_cents=55)

    assert model.received is not None  # predict_full really ran
    assert prices.equals(prices_before)  # no in-place DataFrame mutation
    assert nested == nested_before  # no in-place dict mutation
    assert context["prices"] is prices  # same object identity, not silently swapped


# --- Task 2: maybe_reload() + loud-absence semantics -------------------------
#
# Fakes reused from Task 1 (_FakeLedger, _entry). New fakes below drive
# registry_fetch/model_loader as scripted call sequences and give tests full
# control of the injected clock (no real time.monotonic() dependence).


class _FakeRegistryFetch:
    """Callable ``registry_fetch`` stub. Returns ``entries`` one per call (the
    last entry repeats once the script is exhausted); ``raise_error`` makes
    every call raise instead."""

    def __init__(
        self, *, entries: list[ModelEntry | None] | None = None, raise_error: bool = False
    ) -> None:
        self._entries: list[ModelEntry | None] = entries if entries is not None else [None]
        self.raise_error = raise_error
        self.calls = 0

    def __call__(self) -> ModelEntry | None:
        self.calls += 1
        if self.raise_error:
            raise RuntimeError("boom: registry_fetch exploded")
        idx = min(self.calls - 1, len(self._entries) - 1)
        return self._entries[idx]


class _FakeModelLoader:
    """Callable ``model_loader`` stub. Records every ``path`` it was called
    with; ``raise_error`` makes every call raise instead of returning a model."""

    def __init__(self, *, raise_error: bool = False) -> None:
        self.raise_error = raise_error
        self.calls: list[str] = []

    def __call__(self, path: str) -> Any:
        self.calls.append(path)
        if self.raise_error:
            raise RuntimeError("boom: model_loader exploded")
        return _FakeModel()


class _FakeClock:
    """Controllable ``clock: Callable[[], float]`` — advances only when told."""

    def __init__(self, start: float = 0.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def test_maybe_reload_absence_increments_counter_and_rate_limits_warning():
    ledger = _FakeLedger()
    clock = _FakeClock(start=1_000.0)
    fetch = _FakeRegistryFetch(entries=[None])
    loader = _FakeModelLoader()
    fc = ShadowForecaster(ledger, registry_fetch=fetch, model_loader=loader, clock=clock)

    # First cycle: absent -> counter increments, WARNING fires exactly once,
    # message names both "no shadow_production model" and the cycle count.
    with capture_logs() as cap:
        fc.maybe_reload()
    assert fc.cycles_without_shadow == 1
    assert fc._entry is None
    assert fc._model is None
    warnings = [
        e for e in cap if e["log_level"] == "warning" and "no shadow_production model" in e["event"]
    ]
    assert len(warnings) == 1
    assert "cycle 1" in warnings[0]["event"]

    # Still within the 3600s window -> counter keeps incrementing, but the
    # log line stays silent.
    clock.advance(10.0)
    with capture_logs() as cap:
        fc.maybe_reload()
    assert fc.cycles_without_shadow == 2
    assert [e for e in cap if "no shadow_production model" in e["event"]] == []

    # Past the 3600s window since the LAST warning -> warns again.
    clock.advance(3_600.0)
    with capture_logs() as cap:
        fc.maybe_reload()
    assert fc.cycles_without_shadow == 3
    warnings = [
        e for e in cap if e["log_level"] == "warning" and "no shadow_production model" in e["event"]
    ]
    assert len(warnings) == 1
    assert "cycle 3" in warnings[0]["event"]


def test_maybe_reload_absence_after_loaded_model_drops_model_and_entry():
    ledger = _FakeLedger()
    entry = _entry()
    fetch = _FakeRegistryFetch(entries=[entry, None])
    loader = _FakeModelLoader()
    fc = ShadowForecaster(ledger, registry_fetch=fetch, model_loader=loader)

    fc.maybe_reload()
    assert fc._model is not None
    assert fc._entry == entry

    # A demotion (shadow un-registered) must drop the loaded model — it must
    # not keep recording rows under a now-stale identity.
    fc.maybe_reload()
    assert fc._model is None
    assert fc._entry is None
    assert fc.cycles_without_shadow == 1


def test_maybe_reload_identity_change_triggers_loader_swap_and_clears_seen():
    ledger = _FakeLedger()
    entry_v3 = _entry(version=3, path="/models/crypto_v14")
    entry_v4 = _entry(version=4, path="/models/crypto_v15")
    fetch = _FakeRegistryFetch(entries=[entry_v3, entry_v4])
    loader = _FakeModelLoader()
    fc = ShadowForecaster(ledger, registry_fetch=fetch, model_loader=loader)

    fc.maybe_reload()
    assert fc.reloads == 1
    assert loader.calls == ["/models/crypto_v14"]
    fc._seen.add("KXBTC-26JUL0508-B62000")  # simulate rows recorded under v3

    fc.maybe_reload()  # registry now reports v4 -> identity changed
    assert fc.reloads == 2
    assert loader.calls == ["/models/crypto_v14", "/models/crypto_v15"]
    assert fc._entry == entry_v4
    assert fc._seen == set()  # new identity -> new natural key, seen cleared


def test_maybe_reload_same_identity_is_noop():
    ledger = _FakeLedger()
    entry = _entry()
    fetch = _FakeRegistryFetch(entries=[entry, entry, entry])
    loader = _FakeModelLoader()
    fc = ShadowForecaster(ledger, registry_fetch=fetch, model_loader=loader)

    fc.maybe_reload()
    assert loader.calls == ["/models/crypto_v14"]
    assert fc.reloads == 1

    fc.maybe_reload()  # unchanged identity
    assert loader.calls == ["/models/crypto_v14"]  # loader NOT called again
    assert fc.reloads == 1


def test_maybe_reload_loader_raise_drops_model_and_entry():
    """Fix wave (T2 round 2): a load-failure must NOT keep recording under a
    stale identity. Scenario: shadow v3 gets PROMOTED to production, v4
    registers as the new shadow, and v4's artifact fails to load — if the
    forecaster kept v3's model+entry, it would keep recording rows under
    v3's identity, which is now production's (a mis-attribution leak), not
    a shadow row at all. The fix: drop to idle instead."""
    ledger = _FakeLedger()
    entry_v3 = _entry(version=3, path="/models/crypto_v14")
    entry_v4 = _entry(version=4, path="/models/crypto_v15")
    fetch = _FakeRegistryFetch(entries=[entry_v3, entry_v4])
    good_loader = _FakeModelLoader()
    fc = ShadowForecaster(ledger, registry_fetch=fetch, model_loader=good_loader)

    fc.maybe_reload()
    assert fc._entry == entry_v3

    bad_loader = _FakeModelLoader(raise_error=True)
    fc._model_loader = bad_loader

    with capture_logs() as cap:
        fc.maybe_reload()  # registry reports v4, but the artifact load fails

    assert fc._model is None  # dropped — never keep recording under stale v3 identity
    assert fc._entry is None  # dropped
    assert fc.errors == 1
    assert fc.reloads == 1  # unchanged: the swap never happened
    assert bad_loader.calls == ["/models/crypto_v15"]
    assert any(e["log_level"] == "warning" and "model_loader failed" in e["event"] for e in cap)

    # observe() is now a no-op (idle) — no recording under v3's identity.
    fc.observe("KXBTC-26JUL0508-B62000", metadata={}, context=_context(), market_price_cents=55)
    assert ledger.calls == []


# --- Fix wave (T2 round 2): failed-identity cooldown -------------------------
#
# Without a cooldown, a persistently-broken artifact would have model_loader
# re-attempted (and re-warned) every single poll cycle forever — a
# multi-second load on a 30-60s cycle is a real stall, not just log noise.


def test_maybe_reload_same_failed_identity_not_retried_within_cooldown():
    ledger = _FakeLedger()
    entry_v4 = _entry(version=4, path="/models/crypto_v15")
    clock = _FakeClock(start=1_000.0)
    # Every poll reports the SAME broken v4 identity.
    fetch = _FakeRegistryFetch(entries=[entry_v4])
    bad_loader = _FakeModelLoader(raise_error=True)
    fc = ShadowForecaster(ledger, registry_fetch=fetch, model_loader=bad_loader, clock=clock)

    fc.maybe_reload()  # first attempt: fails, starts the cooldown
    assert fc.errors == 1
    assert fc._model is None
    assert fc._entry is None
    assert bad_loader.calls == ["/models/crypto_v15"]

    # Still well within the 1800s cooldown -> loader is NOT called again.
    clock.advance(60.0)
    fc.maybe_reload()
    assert bad_loader.calls == ["/models/crypto_v15"]  # unchanged: no retry
    assert fc.errors == 1  # no new error either — it was never attempted
    assert fc.cycles_without_shadow == 1  # treated as absence this cycle

    clock.advance(600.0)
    fc.maybe_reload()
    assert bad_loader.calls == ["/models/crypto_v15"]  # still cooling down
    assert fc.cycles_without_shadow == 2

    # Past the 1800s cooldown since the failure -> retried.
    clock.advance(1_800.0)
    fc.maybe_reload()
    assert bad_loader.calls == ["/models/crypto_v15", "/models/crypto_v15"]  # retried
    assert fc.errors == 2  # failed again, cooldown restarts


def test_maybe_reload_different_new_identity_during_cooldown_is_attempted_immediately():
    ledger = _FakeLedger()
    entry_v4 = _entry(version=4, path="/models/crypto_v15")
    entry_v5 = _entry(version=5, path="/models/crypto_v16")
    clock = _FakeClock(start=1_000.0)
    fetch = _FakeRegistryFetch(entries=[entry_v4, entry_v5])
    bad_loader = _FakeModelLoader(raise_error=True)
    fc = ShadowForecaster(ledger, registry_fetch=fetch, model_loader=bad_loader, clock=clock)

    fc.maybe_reload()  # v4 fails, cooldown starts for v4
    assert bad_loader.calls == ["/models/crypto_v15"]
    assert fc.errors == 1

    clock.advance(1.0)  # nowhere near v4's cooldown expiry
    good_loader = _FakeModelLoader()
    fc._model_loader = good_loader
    fc.maybe_reload()  # registry now reports v5 — a DIFFERENT new identity

    # v5 is attempted immediately, cooldown-or-not — it was never the
    # identity that failed.
    assert good_loader.calls == ["/models/crypto_v16"]
    assert fc._entry == entry_v5
    assert fc.reloads == 1


def test_maybe_reload_registry_fetch_raise_keeps_state():
    ledger = _FakeLedger()
    entry = _entry()
    fc = ShadowForecaster(
        ledger,
        registry_fetch=_FakeRegistryFetch(entries=[entry]),
        model_loader=_FakeModelLoader(),
    )
    fc.maybe_reload()
    model_before = fc._model
    entry_before = fc._entry

    fc._registry_fetch = _FakeRegistryFetch(raise_error=True)
    with capture_logs() as cap:
        fc.maybe_reload()

    assert fc._model is model_before
    assert fc._entry is entry_before
    assert fc.errors == 1
    assert fc.cycles_without_shadow == 0  # the absence branch was never taken
    assert any(e["log_level"] == "warning" and "registry_fetch failed" in e["event"] for e in cap)


def test_maybe_reload_never_raises_under_any_failure_mode():
    ledger = _FakeLedger()

    def blowing_up_fetch() -> ModelEntry | None:
        raise RuntimeError("boom: registry_fetch exploded")

    fc = ShadowForecaster(ledger, registry_fetch=blowing_up_fetch, model_loader=lambda p: None)
    fc.maybe_reload()  # must not raise
    assert fc.errors == 1

    def blowing_up_loader(path: str) -> Any:
        raise RuntimeError("boom: model_loader exploded")

    fc2 = ShadowForecaster(ledger, registry_fetch=lambda: _entry(), model_loader=blowing_up_loader)
    fc2.maybe_reload()  # must not raise
    assert fc2.errors == 1

    fc3 = ShadowForecaster(ledger, registry_fetch=lambda: None, model_loader=lambda p: None)
    fc3.maybe_reload()  # absence path must not raise either
    assert fc3.cycles_without_shadow == 1


def test_maybe_reload_outer_wrap_catches_failures_outside_the_two_named_calls():
    """T2-carried finding: the ENTIRE maybe_reload() body — not just the
    registry_fetch/model_loader calls — must be fail-soft. This exercises a
    failure in the absence branch's clock() call, a code path the two inner
    try/excepts never covered before the outer wrap was added."""
    ledger = _FakeLedger()

    def blowing_up_clock() -> float:
        raise RuntimeError("boom: clock exploded")

    fc = ShadowForecaster(
        ledger, registry_fetch=lambda: None, model_loader=lambda p: None, clock=blowing_up_clock
    )
    fc.maybe_reload()  # must not raise
    assert fc.errors == 1
    # The absence counter still incremented before the clock() call blew up —
    # a partial-mutation-then-caught outcome is fine; the contract is "never
    # raises", not "never mutates before failing".
    assert fc.cycles_without_shadow == 1


# --- Step 0 (hard prerequisite): bracket geometry forwarding ----------------
#
# Shadow rows with NULL floor_strike/cap_strike/strike_type produce silently
# WRONG RPS (scoreboard.py's _bracket_sort_key defaults a missing floor to
# -inf, degrading the bracket sort to arbitrary order instead of raising).
# observe() must forward whatever geometry kwargs it is given, verbatim, to
# record_prediction — the seam (directional.py/hybrid.py) is responsible for
# deriving them exactly as production does.


def test_observe_forwards_bracket_geometry_kwargs_to_record_prediction():
    ledger = _FakeLedger()
    fc = _forecaster(ledger, entry=_entry(), model=_FakeModel())

    fc.observe(
        "KXBTC-26JUN0508-T62000",
        metadata={},
        context=_context(),
        market_price_cents=55,
        event_ticker="KXBTC-26JUN0508",
        strike_type="greater",
        floor_strike=62000.0,
        cap_strike=None,
        horizon_bucket="1-4h",
    )

    assert len(ledger.calls) == 1
    kwargs = ledger.call_kwargs[0]
    # The keystone assertion: floor_strike is non-None (the field
    # _bracket_sort_key orders on) for a "greater" tail bracket.
    assert kwargs["floor_strike"] == 62000.0
    assert kwargs["strike_type"] == "greater"
    assert kwargs["event_ticker"] == "KXBTC-26JUN0508"
    assert kwargs["horizon_bucket"] == "1-4h"
    assert kwargs["cap_strike"] is None


def test_observe_geometry_kwargs_default_to_none_backward_compatible():
    """Callers that don't pass geometry (e.g. non-bracket domains, or the
    Task-1 tests above) get the pre-Step-0 behavior: all-None geometry
    forwarded, never a TypeError from a newly-required kwarg."""
    ledger = _FakeLedger()
    fc = _forecaster(ledger, entry=_entry(), model=_FakeModel())

    fc.observe("KXBTC-26JUL0508-B62000", metadata={}, context=_context(), market_price_cents=55)

    kwargs = ledger.call_kwargs[0]
    assert kwargs["event_ticker"] is None
    assert kwargs["strike_type"] is None
    assert kwargs["floor_strike"] is None
    assert kwargs["cap_strike"] is None
    assert kwargs["horizon_bucket"] is None


# --- Task 6 (P1b): warm() — the compute-only half of observe() --------------
#
# warm() runs predict_full (which, for crypto, populates
# CryptoPredictionModel._ladder_cache as a side effect via
# _coherent_partition_for_event) but records NOTHING: no ledger call, no
# _seen mutation. This is deliberately additive — observe() itself is
# untouched (see the full Task-1/Step-0 suite above, which still exercises
# observe() end to end and must keep passing byte-for-byte).


def test_warm_calls_predict_full_and_records_nothing():
    ledger = _FakeLedger()
    model = _FakeModel(probability=0.65, confidence=0.8)
    fc = _forecaster(ledger, entry=_entry(), model=model)

    fc.warm("KXBTC-26JUL0508-B62000", metadata={}, spot_price=62000.0, data_freshness={})

    assert len(model.calls) == 1
    assert model.calls[0][0] == "KXBTC-26JUL0508-B62000"
    assert model.calls[0][2] == {"spot_price": 62000.0, "data_freshness": {}}
    assert ledger.calls == []
    assert fc._seen == set()
    assert fc.recorded == 0
    assert fc.errors == 0


def test_warm_with_no_model_loaded_is_idle_not_error():
    ledger = _FakeLedger()
    fc = _forecaster(ledger, entry=None, model=None)

    fc.warm("KXBTC-26JUL0508-B62000", metadata={}, spot_price=62000.0)

    assert ledger.calls == []
    assert fc.errors == 0


def test_warm_predict_full_raises_is_swallowed():
    ledger = _FakeLedger()
    model = _FakeModel(raise_error=True)
    fc = _forecaster(ledger, entry=_entry(), model=model)

    fc.warm("KXBTC-26JUL0508-B62000", metadata={}, spot_price=62000.0)

    assert ledger.calls == []
    assert fc.errors == 1
    assert fc.recorded == 0


def test_warm_ignores_seen_state_and_never_touches_it():
    """warm() has no dedup notion of its own — it's a fresh compute every
    call (the point is to keep the ladder memo fresh at THIS cycle's
    context), and it must never read or write ``_seen`` (that set is
    reserved for actual ledger-recording dedup in observe()/
    record_event_ladder())."""
    ledger = _FakeLedger()
    model = _FakeModel()
    fc = _forecaster(ledger, entry=_entry(), model=model)
    fc._seen.add("KXBTC-26JUL0508-B62000")  # simulate an already-recorded contract

    fc.warm("KXBTC-26JUL0508-B62000", metadata={}, spot_price=62000.0)

    assert len(model.calls) == 1  # still computed, not skipped
    assert fc._seen == {"KXBTC-26JUL0508-B62000"}  # untouched


# --- Task 6 (P1b): record_event_ladder() — full-ladder record-only writer ---
#
# Reads model.latest_partition(event_ticker) (Task 5 shape: {ticker: p_yes}
# or None on a cold memo) and records one record_only=True row per bracket,
# resolving geometry per-ticker via crypto_bracket_fields exactly as the
# directional.py/hybrid.py seam does for a single contract in observe().

_LADDER_EVENT = "KXBTC-26JUL0508"


def _ladder_markets() -> list[dict[str, Any]]:
    return [
        {
            "ticker": f"{_LADDER_EVENT}-L",
            "strike_type": "less",
            "cap_strike": 60000.0,
            "event_ticker": _LADDER_EVENT,
        },
        {
            "ticker": f"{_LADDER_EVENT}-B60000",
            "strike_type": "between",
            "floor_strike": 60000.0,
            "cap_strike": 61000.0,
            "event_ticker": _LADDER_EVENT,
        },
        {
            "ticker": f"{_LADDER_EVENT}-G",
            "strike_type": "greater",
            "floor_strike": 61000.0,
            "event_ticker": _LADDER_EVENT,
        },
    ]


class _PartialFailLedger:
    """Like ``_FakeLedger`` but returns ``None`` (write failure) for one
    specific contract_id — lets a test verify that a single bad/failed
    bracket doesn't abort recording the rest of the partition."""

    def __init__(self, *, fail_contract_id: str) -> None:
        self.fail_contract_id = fail_contract_id
        self.calls: list[Signal] = []
        self.call_kwargs: list[dict[str, Any]] = []

    def record_prediction(
        self, signal: Signal, *, market_price_cents: int | None = None, **kwargs: Any
    ) -> str | None:
        self.calls.append(signal)
        self.call_kwargs.append({"market_price_cents": market_price_cents, **kwargs})
        if signal.contract_id == self.fail_contract_id:
            return None
        return f"pid-{signal.contract_id}"


class _RaisingLedger:
    """Ledger whose ``record_prediction`` always raises — for the fail-soft
    "ledger misbehaves" regression."""

    def record_prediction(self, *args: Any, **kwargs: Any) -> str | None:
        raise RuntimeError("boom: ledger exploded")


class _RaisingModel:
    """Model whose ``latest_partition`` always raises — for the fail-soft
    "model misbehaves" regression."""

    def latest_partition(self, event_ticker: str) -> dict[str, float] | None:
        raise RuntimeError("boom: model exploded")


def test_record_event_ladder_records_one_row_per_bracket_with_forecast_prob():
    bracket_scan.clear_scanned_markets()
    bracket_scan.register_scanned_markets(_ladder_markets())
    try:
        ledger = _FakeLedger()
        partition = {
            f"{_LADDER_EVENT}-L": 0.1,
            f"{_LADDER_EVENT}-B60000": 0.6,
            f"{_LADDER_EVENT}-G": 0.3,
        }
        model = _FakeModel(latest_partition_result=partition)
        fc = _forecaster(ledger, entry=_entry(), model=model)

        count = fc.record_event_ladder(_LADDER_EVENT)

        assert count == 3
        assert len(ledger.calls) == 3
        by_ticker = dict(zip((s.contract_id for s in ledger.calls), ledger.calls, strict=True))
        kwargs_by_ticker = dict(
            zip((s.contract_id for s in ledger.calls), ledger.call_kwargs, strict=True)
        )
        for ticker, p in partition.items():
            sig = by_ticker[ticker]
            kwargs = kwargs_by_ticker[ticker]
            assert sig.metadata["forecast_prob"] == p
            # Explicit shadow identity — same keystone guarantee as observe().
            assert sig.metadata["model_id"] == "crypto_v14_shadow"
            assert sig.metadata["model_version"] == 3
            assert sig.metadata["model_dir"] == "/models/crypto_v14"
            assert sig.quantity == 0
            assert kwargs["record_only"] is True
            assert kwargs["event_ticker"] == _LADDER_EVENT
        # Per-bracket geometry resolved from the scanned-market cache.
        between_kwargs = kwargs_by_ticker[f"{_LADDER_EVENT}-B60000"]
        assert between_kwargs["strike_type"] == "between"
        assert between_kwargs["floor_strike"] == 60000.0
        assert between_kwargs["cap_strike"] == 61000.0
        greater_kwargs = kwargs_by_ticker[f"{_LADDER_EVENT}-G"]
        assert greater_kwargs["strike_type"] == "greater"
        assert greater_kwargs["floor_strike"] == 61000.0
        assert fc._seen == set(partition)
        assert fc.recorded == 3
        assert fc.errors == 0
    finally:
        bracket_scan.clear_scanned_markets()


def test_record_event_ladder_cold_memo_records_nothing():
    ledger = _FakeLedger()
    model = _FakeModel(latest_partition_result=None)
    fc = _forecaster(ledger, entry=_entry(), model=model)

    count = fc.record_event_ladder("KXBTC-NEVER-SCORED")

    assert count == 0
    assert ledger.calls == []
    assert fc._seen == set()
    assert fc.recorded == 0


def test_record_event_ladder_explicit_snapshot_stamps_every_created_at():
    # P1b hardening: the caller (LiveTrader._record_crypto_full_ladders) passes the
    # SAME snapshot it stamped on the production identity's rows — every synthesized
    # shadow bracket signal must carry it verbatim, so all rows of BOTH identities'
    # partitions share ONE predicted_at and the paired comparator's `since`
    # predicate can never bisect a partition.
    ledger = _FakeLedger()
    partition = {
        f"{_LADDER_EVENT}-L": 0.1,
        f"{_LADDER_EVENT}-B60000": 0.6,
        f"{_LADDER_EVENT}-G": 0.3,
    }
    model = _FakeModel(latest_partition_result=partition)
    fc = _forecaster(ledger, entry=_entry(), model=model)
    ts = datetime(2026, 7, 5, 12, 34, 56, tzinfo=UTC)

    count = fc.record_event_ladder(_LADDER_EVENT, snapshot=ts)

    assert count == 3
    created_ats = [s.created_at for s in ledger.calls]
    assert set(created_ats) == {ts}  # every row carries the caller's snapshot
    assert len(set(created_ats)) == 1


def test_record_event_ladder_default_snapshot_is_single_method_entry_timestamp():
    # Default (snapshot=None): ONE now() computed at method entry — never a fresh
    # per-bracket now(), which would split one partition's predicted_at across rows.
    ledger = _FakeLedger()
    partition = {
        f"{_LADDER_EVENT}-L": 0.1,
        f"{_LADDER_EVENT}-B60000": 0.6,
        f"{_LADDER_EVENT}-G": 0.3,
    }
    model = _FakeModel(latest_partition_result=partition)
    fc = _forecaster(ledger, entry=_entry(), model=model)

    count = fc.record_event_ladder(_LADDER_EVENT)

    assert count == 3
    created_ats = [s.created_at for s in ledger.calls]
    assert len(set(created_ats)) == 1  # single snapshot even on the default path


def test_record_event_ladder_with_no_model_loaded_is_idle_not_error():
    ledger = _FakeLedger()
    fc = _forecaster(ledger, entry=None, model=None)

    count = fc.record_event_ladder("KXBTC-ANY")

    assert count == 0
    assert ledger.calls == []
    assert fc.errors == 0


def test_record_event_ladder_seen_dedup_second_call_records_nothing_new():
    bracket_scan.clear_scanned_markets()
    bracket_scan.register_scanned_markets(_ladder_markets())
    try:
        ledger = _FakeLedger()
        partition = {
            f"{_LADDER_EVENT}-L": 0.1,
            f"{_LADDER_EVENT}-B60000": 0.6,
            f"{_LADDER_EVENT}-G": 0.3,
        }
        model = _FakeModel(latest_partition_result=partition)
        fc = _forecaster(ledger, entry=_entry(), model=model)

        first = fc.record_event_ladder(_LADDER_EVENT)
        second = fc.record_event_ladder(_LADDER_EVENT)

        assert first == 3
        assert second == 0
        assert len(ledger.calls) == 3
    finally:
        bracket_scan.clear_scanned_markets()


def test_record_event_ladder_partial_failure_still_records_the_others():
    """A single bracket whose ledger write fails (record_prediction returns
    None) must not abort the rest of the partition — the others still get
    recorded, and only the failed ticker is left out of ``_seen`` (so it is
    retried next cycle, never orphaned)."""
    bracket_scan.clear_scanned_markets()
    bracket_scan.register_scanned_markets(_ladder_markets())
    try:
        partition = {
            f"{_LADDER_EVENT}-L": 0.1,
            f"{_LADDER_EVENT}-B60000": 0.6,
            f"{_LADDER_EVENT}-G": 0.3,
        }
        model = _FakeModel(latest_partition_result=partition)
        ledger = _PartialFailLedger(fail_contract_id=f"{_LADDER_EVENT}-B60000")
        fc = _forecaster(ledger, entry=_entry(), model=model)

        count = fc.record_event_ladder(_LADDER_EVENT)

        assert count == 2
        assert len(ledger.calls) == 3  # all three attempted
        assert f"{_LADDER_EVENT}-L" in fc._seen
        assert f"{_LADDER_EVENT}-G" in fc._seen
        assert f"{_LADDER_EVENT}-B60000" not in fc._seen  # failed write not marked seen
    finally:
        bracket_scan.clear_scanned_markets()


def test_record_event_ladder_never_raises_when_ledger_misbehaves():
    bracket_scan.clear_scanned_markets()
    bracket_scan.register_scanned_markets(_ladder_markets())
    try:
        model = _FakeModel(latest_partition_result={f"{_LADDER_EVENT}-L": 0.2})
        fc = _forecaster(_RaisingLedger(), entry=_entry(), model=model)

        count = fc.record_event_ladder(_LADDER_EVENT)

        assert count == 0
        assert fc.errors >= 1
    finally:
        bracket_scan.clear_scanned_markets()


def test_record_event_ladder_never_raises_when_model_misbehaves():
    ledger = _FakeLedger()
    fc = _forecaster(ledger, entry=_entry(), model=_RaisingModel())

    count = fc.record_event_ladder("KXBTC-ANY")

    assert count == 0
    assert fc.errors == 1
    assert ledger.calls == []


# ── the shadow half of the paired comparison ─────────────────────────────────
#
# An adversarial verifier found that when the PRODUCTION ladder started stamping
# a real two-sided touch, `record_event_ladder` was left on `market_price_cents=
# None`. `scoreboard._market_rps_for_event` returns None if ANY bracket of an
# event has a NULL price, so the shadow identity's `rps_skill` would have been
# None for every event forever — edge-vs-market, the ADR-027 objective this whole
# ledger arc is for, computable for exactly one of the two identities compared.
#
# The existing ladder tests could not catch it: `_ladder_markets()` carries no
# bid/ask, so every bracket takes the no-quote branch. These use a quoted fixture.


def _side():
    from sibyl.markets.base import Side

    return Side


def _quoted_ladder_markets() -> list[dict[str, Any]]:
    """`_ladder_markets()` plus a genuine two-sided touch on every bracket."""
    quotes = {"-L": (8, 12), "-B60000": (55, 59), "-G": (28, 32)}
    markets = _ladder_markets()
    for m in markets:
        bid, ask = quotes[m["ticker"].removeprefix(_LADDER_EVENT)]
        m["yes_bid"], m["yes_ask"] = bid, ask
    return markets


def _record_quoted_ladder(partition: dict[str, float]):
    from sibyl.domains.crypto import bracket_scan as bs

    bs.clear_scanned_markets()
    bs.register_scanned_markets(_quoted_ladder_markets())
    try:
        ledger = _FakeLedger()
        fc = _forecaster(
            ledger, entry=_entry(), model=_FakeModel(latest_partition_result=partition)
        )
        fc.record_event_ladder(_LADDER_EVENT)
        return ledger
    finally:
        bs.clear_scanned_markets()


def test_shadow_ladder_stamps_the_real_traded_side_quote_not_null():
    """The regression itself: a quoted bracket must reach the ledger with a price."""
    ledger = _record_quoted_ladder({f"{_LADDER_EVENT}-B60000": 0.6})

    kwargs = ledger.call_kwargs[0]
    assert kwargs["market_price_cents"] is not None, (
        "a quoted shadow bracket recorded NULL — _market_rps_for_event drops the "
        "whole event, so rps_skill is None for the shadow identity forever"
    )
    # model 60c vs mid 57c -> YES, pays the ask.
    assert kwargs["market_price_cents"] == 59
    assert ledger.calls[0].side is _side().YES
    assert ledger.calls[0].edge_cents == 60 - 59


def test_shadow_ladder_no_side_records_the_cost_of_NO_not_the_ask():
    """Polarity: `market_price_cents` is the TRADED-SIDE price (#1606)."""
    ledger = _record_quoted_ladder({f"{_LADDER_EVENT}-B60000": 0.20})

    kwargs = ledger.call_kwargs[0]
    assert ledger.calls[0].side is _side().NO
    assert kwargs["market_price_cents"] == 100 - 55
    assert ledger.calls[0].edge_cents == 55 - 20


def test_shadow_ladder_matches_the_production_ladder_bracket_for_bracket():
    """Both identities must derive the price from ONE implementation.

    This is the property that actually matters — not that the shadow has *a*
    price, but that it has the SAME price the production row for that ticker
    would carry. A second, drifting implementation would produce a paired
    comparison whose difference is partly just the two code paths.
    """
    from sibyl.execution import live_trader as lt

    partition = {
        f"{_LADDER_EVENT}-L": 0.1,
        f"{_LADDER_EVENT}-B60000": 0.6,
        f"{_LADDER_EVENT}-G": 0.3,
    }
    ledger = _record_quoted_ladder(partition)

    from sibyl.domains.crypto import bracket_scan as bs

    bs.clear_scanned_markets()
    bs.register_scanned_markets(_quoted_ladder_markets())
    try:
        for sig, kwargs in zip(ledger.calls, ledger.call_kwargs, strict=True):
            quote = lt._scanned_quote_cents(sig.contract_id)
            assert quote is not None
            bid, ask, _ = quote
            side, price, edge = lt._traded_side_quote(
                round(partition[sig.contract_id] * 100), bid, ask
            )
            assert (kwargs["market_price_cents"], sig.side, sig.edge_cents) == (
                price,
                side,
                edge,
            ), f"shadow and production disagree on {sig.contract_id}"
    finally:
        bs.clear_scanned_markets()


def test_shadow_ladder_unquoted_bracket_still_declares_unknown_never_a_sentinel():
    """Absence stays absence — the whole point of the quarantine that preceded this."""
    from sibyl.domains.crypto import bracket_scan as bs
    from sibyl.execution.shadow_forecaster import MARKET_PRICE_UNKNOWN_KEY

    bs.clear_scanned_markets()
    bs.register_scanned_markets(_ladder_markets())  # geometry, but NO bid/ask
    try:
        ledger = _FakeLedger()
        fc = _forecaster(
            ledger,
            entry=_entry(),
            model=_FakeModel(latest_partition_result={f"{_LADDER_EVENT}-B60000": 0.6}),
        )
        fc.record_event_ladder(_LADDER_EVENT)

        assert ledger.call_kwargs[0]["market_price_cents"] is None
        assert ledger.calls[0].metadata[MARKET_PRICE_UNKNOWN_KEY] is True
        assert "quote_observed_at" not in ledger.calls[0].metadata
    finally:
        bs.clear_scanned_markets()


def test_shadow_ladder_quoted_bracket_persists_the_raw_touch_and_its_timestamp():
    """The raw two-sided touch and its observation time must reach LEDGER COLUMNS.

    Deliberately asserts the `record_prediction` kwargs, not `Signal.metadata`. An
    earlier version of this test checked metadata and passed while the values went
    NOWHERE: `record_prediction` builds its INSERT from a fixed `_INSERT_COLUMNS`
    tuple and never persists metadata, so a metadata-only assertion is green whether
    or not the data is stored (migration 061 added the columns).

    The bid/ask are the RAW touch, NOT side-relative — that is what lets a market
    baseline be independent of the side this model chose, so production and shadow
    are scored against the SAME market.
    """
    ledger = _record_quoted_ladder({f"{_LADDER_EVENT}-B60000": 0.6})

    kwargs = ledger.call_kwargs[0]
    assert (kwargs["quote_bid_cents"], kwargs["quote_ask_cents"]) == (55, 59), (
        "the stored touch must be the raw YES bid/ask, not the traded side"
    )
    assert kwargs["quote_observed_at"] is not None

    from sibyl.execution.shadow_forecaster import MARKET_PRICE_UNKNOWN_KEY

    assert MARKET_PRICE_UNKNOWN_KEY not in ledger.calls[0].metadata


def test_shadow_ladder_no_side_still_stores_the_unflipped_bid_and_ask():
    """The side taken must not change the RAW touch that is stored."""
    ledger = _record_quoted_ladder({f"{_LADDER_EVENT}-B60000": 0.20})

    kwargs = ledger.call_kwargs[0]
    assert ledger.calls[0].side is _side().NO
    assert kwargs["market_price_cents"] == 100 - 55  # traded side: cost of NO
    assert (kwargs["quote_bid_cents"], kwargs["quote_ask_cents"]) == (55, 59)


def test_shadow_ladder_unquoted_bracket_stores_no_touch_at_all():
    from sibyl.domains.crypto import bracket_scan as bs

    bs.clear_scanned_markets()
    bs.register_scanned_markets(_ladder_markets())  # geometry, but NO bid/ask
    try:
        ledger = _FakeLedger()
        fc = _forecaster(
            ledger,
            entry=_entry(),
            model=_FakeModel(latest_partition_result={f"{_LADDER_EVENT}-B60000": 0.6}),
        )
        fc.record_event_ladder(_LADDER_EVENT)
        kwargs = ledger.call_kwargs[0]
        assert kwargs["quote_bid_cents"] is None
        assert kwargs["quote_ask_cents"] is None
        assert kwargs["quote_observed_at"] is None
    finally:
        bs.clear_scanned_markets()


def test_shadow_ladder_uses_the_PINNED_map_not_the_live_cache():
    """Handed a pin, the shadow must read IT — not re-read the scan cache.

    A mutation replacing the pinned lookup with `None` survived every other test
    here: they all arrange for the pin and the cache to agree, so reading either
    gives the same answer. The pin only earns its keep when they DISAGREE, which is
    exactly the mid-partition-refresh race it exists for. So this test makes them
    disagree and asserts the shadow follows the pin.
    """
    from sibyl.domains.crypto import bracket_scan as bs
    from sibyl.execution import live_trader as lt

    ticker = f"{_LADDER_EVENT}-B60000"
    bs.clear_scanned_markets()
    bs.register_scanned_markets(_quoted_ladder_markets())  # bid/ask = 55/59
    pin = lt._PinnedQuotes()
    pinned = pin.get(ticker)
    assert pinned is not None and pinned[:2] == (55, 59)

    # The refresher moves the market between production's write and the shadow's.
    bs.clear_scanned_markets()
    moved = _quoted_ladder_markets()
    for m in moved:
        m["yes_bid"], m["yes_ask"] = 10, 14
    bs.register_scanned_markets(moved)
    try:
        ledger = _FakeLedger()
        fc = _forecaster(
            ledger, entry=_entry(), model=_FakeModel(latest_partition_result={ticker: 0.6})
        )
        fc.record_event_ladder(_LADDER_EVENT, quotes=pin)

        kwargs = ledger.call_kwargs[0]
        assert (kwargs["quote_bid_cents"], kwargs["quote_ask_cents"]) == (55, 59), (
            "the shadow re-read the live cache instead of the pinned map — the two "
            "identities would be scored against different markets"
        )
    finally:
        bs.clear_scanned_markets()


def test_shadow_ladder_without_a_pin_still_reads_the_cache():
    """Standalone callers pass no pin; that path must keep working."""
    ledger = _record_quoted_ladder({f"{_LADDER_EVENT}-B60000": 0.6})
    assert ledger.call_kwargs[0]["quote_bid_cents"] == 55
