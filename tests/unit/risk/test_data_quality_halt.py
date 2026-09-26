"""#1080-A scoped data-quality halt — module + RiskManager reader.

Verifies the rewrite's safety properties vs the original global #1080 halt:
per-domain scoping (no cross-domain blast radius), TTL auto-expiry (a missed
clear can't hang the book), operator override, per-env namespace, and an
observe-first / opt-in reader that never blocks during soak by default.
"""

from __future__ import annotations

import pytest

from sibyl.markets.base import Side
from sibyl.risk import data_quality_halt as H
from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig
from sibyl.trading.signal import Signal


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    """Write halts under a temp dir and clear the override for every test."""
    monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("SIBYL_DATA_QUALITY_OVERRIDE", raising=False)


def _signal(domain: str) -> Signal:
    return Signal(
        contract_id="TEST-01",
        side=Side.YES,
        quantity=10,
        price_cents=50,
        edge_cents=5,
        model_prob=0.55,
        confidence=0.8,
        strategy="test",
        domain=domain,
    )


# --- module: set / clear / is_halted / scoping -----------------------------


def test_set_is_clear_and_per_domain_scoping():
    assert H.is_halted("equities") is False
    assert H.set_halt("equities", reason="bad fetcher") is True  # newly halted
    assert H.is_halted("equities") is True
    assert H.is_halted("crypto") is False  # SCOPED — no cross-domain blast radius
    assert H.set_halt("equities", reason="still bad") is False  # refresh, not newly
    assert H.clear_halt("equities") is True
    assert H.is_halted("equities") is False


def test_ttl_auto_expires():
    H.set_halt("equities", reason="x", ttl_s=-1)  # expires in the past
    assert H.is_halted("equities") is False  # a missed clear-run cannot hang the book


def test_operator_override(monkeypatch):
    H.set_halt("equities", reason="x")
    assert H.is_halted("equities") is True
    monkeypatch.setenv("SIBYL_DATA_QUALITY_OVERRIDE", "1")
    assert H.is_halted("equities") is False  # operator escape


def test_per_env_namespace():
    H.set_halt("equities", env="paper", reason="x")
    assert H.is_halted("equities", env="paper") is True
    assert H.is_halted("equities", env="live") is False


def test_active_halts_lists_unexpired():
    H.set_halt("equities", reason="a")
    H.set_halt("crypto", reason="b")
    H.set_halt("nfl", reason="c", ttl_s=-1)  # expired — excluded
    domains = {h["domain"] for h in H.active_halts()}
    assert domains == {"equities", "crypto"}


# --- RiskManager reader: observe-first, opt-in, scoped ----------------------


def test_reader_observe_only_by_default():
    H.set_halt("equities", env="paper", reason="x")
    rm = RiskManager(bankroll_cents=100_000)  # enforce_data_quality_halt defaults False
    assert rm._check_kill_switch(_signal("equities")) is None  # observed, NOT blocked


def test_reader_blocks_only_scoped_domain_when_enforced():
    H.set_halt("equities", env="paper", reason="x")
    rm = RiskManager(
        bankroll_cents=100_000,
        config=RiskManagerConfig(enforce_data_quality_halt=True),
    )
    blocked = rm._check_kill_switch(_signal("equities"))
    assert blocked is not None
    assert blocked.approved is False
    assert blocked.layer == "kill_switch"
    # a DIFFERENT domain is NOT blocked — the cross-domain detonator is fixed
    assert rm._check_kill_switch(_signal("crypto")) is None


def test_reader_default_config_is_false():
    assert RiskManagerConfig().enforce_data_quality_halt is False
    assert RiskManagerConfig().data_quality_env == "paper"


# --- queryable halt-period audit trail (promotion-gate hardening) -----------

from datetime import UTC, datetime  # noqa: E402


def _dt(s: str) -> datetime:
    return (
        datetime.fromisoformat(s).replace(tzinfo=UTC) if "+" not in s else datetime.fromisoformat(s)
    )


class _FakeEventDb:
    """Fake DB serving the sibyl_events halt query for was_halted_during."""

    def __init__(self, rows: list[dict] | None = None, *, raise_on_query: bool = False) -> None:
        self._rows = rows or []
        self._raise = raise_on_query
        self.last_params: tuple | None = None

    def fetch_all_dicts(self, query: str, params: tuple | None = None) -> list[dict]:
        if self._raise:
            raise RuntimeError("pg down")
        self.last_params = params
        return list(self._rows)


def _halt_row(halted_at: str, expires_at: str) -> dict:
    return {
        "payload": {"halted_at": halted_at, "expires_at": expires_at},
        "created_at": _dt(halted_at),
    }


def test_to_utc_coerces_str_and_naive_and_none():
    assert H._to_utc(None) is None
    assert H._to_utc("not-a-date") is None
    aware = H._to_utc("2026-06-01T00:00:00+00:00")
    assert aware is not None and aware.tzinfo is not None
    naive = H._to_utc("2026-06-01T00:00:00")  # naive → assumed UTC
    assert naive is not None and naive.tzinfo == UTC


def test_halt_started_overlaps_boundaries():
    start, end = _dt("2026-06-10T00:00:00"), _dt("2026-06-20T00:00:00")
    # halt fully inside the window → overlap
    assert H._halt_started_overlaps(
        {"halted_at": "2026-06-15T00:00:00", "expires_at": "2026-06-15T06:00:00"}, None, start, end
    )
    # halt ends before the window starts → no overlap
    assert not H._halt_started_overlaps(
        {"halted_at": "2026-06-01T00:00:00", "expires_at": "2026-06-01T06:00:00"}, None, start, end
    )
    # halt straddles the window start → overlap
    assert H._halt_started_overlaps(
        {"halted_at": "2026-06-09T22:00:00", "expires_at": "2026-06-10T04:00:00"}, None, start, end
    )
    # missing expires_at → cannot judge → no overlap (not a crash)
    assert not H._halt_started_overlaps({"halted_at": "2026-06-15T00:00:00"}, None, start, end)


def test_was_halted_during_true_false_and_failopen():
    start, end = _dt("2026-06-10T00:00:00"), _dt("2026-06-20T00:00:00")
    # a halt inside the window
    db_hit = _FakeEventDb([_halt_row("2026-06-15T00:00:00", "2026-06-15T06:00:00")])
    assert H.was_halted_during(db_hit, domain="equities", start=start, end=end) is True
    # a halt well outside → no overlap
    db_miss = _FakeEventDb([_halt_row("2026-05-01T00:00:00", "2026-05-01T06:00:00")])
    assert H.was_halted_during(db_miss, domain="equities", start=start, end=end) is False
    # empty trail → fail-open False
    assert H.was_halted_during(_FakeEventDb([]), domain="equities", start=start, end=end) is False
    # query error → fail-open False
    assert (
        H.was_halted_during(
            _FakeEventDb(raise_on_query=True), domain="equities", start=start, end=end
        )
        is False
    )
    # None db / None bounds → False
    assert H.was_halted_during(None, domain="equities", start=start, end=end) is False


def test_a_strict_read_never_reads_unknown_as_no_halt():
    """The single-look live gate's read (its decision is final): every way the history
    cannot be KNOWN raises HaltHistoryUnreadable instead of answering False."""
    start, end = _dt("2026-06-10T00:00:00"), _dt("2026-06-20T00:00:00")
    kw = {"domain": "weather", "start": start, "end": end, "strict": True}
    unparseable = _FakeEventDb([{"payload": "{not json", "created_at": _dt("2026-06-15T00:00:00")}])
    with pytest.raises(H.HaltHistoryUnreadable, match="query failed"):
        H.was_halted_during(_FakeEventDb(raise_on_query=True), **kw)
    with pytest.raises(H.HaltHistoryUnreadable, match="no DB handle"):
        H.was_halted_during(None, **kw)
    with pytest.raises(H.HaltHistoryUnreadable, match="unparseable"):
        H.was_halted_during(unparseable, **kw)
    # CONTROLS: strictly, an empty trail is still no halt and a real halt is still one...
    assert H.was_halted_during(_FakeEventDb([]), **kw) is False
    hit = _FakeEventDb([_halt_row("2026-06-15T00:00:00", "2026-06-15T06:00:00")])
    assert H.was_halted_during(hit, **kw) is True
    # ...and the default read stays fail-open on the same three faults.
    loose = {k: v for k, v in kw.items() if k != "strict"}
    assert H.was_halted_during(_FakeEventDb(raise_on_query=True), **loose) is False
    assert H.was_halted_during(None, **loose) is False
    assert H.was_halted_during(unparseable, **loose) is False


_IN = "2026-06-15T00:00:00"  # inside the window below


@pytest.mark.parametrize(
    ("row", "match"),
    [
        ({"payload": {"halted_at": _IN}, "created_at": _dt(_IN)}, "no readable span"),
        (
            {"payload": {"halted_at": _IN, "expires_at": "soon"}, "created_at": _dt(_IN)},
            "no readable span",
        ),
        (
            {"payload": {"expires_at": "2026-06-15T06:00:00"}, "created_at": None},
            "no readable span",
        ),
        ({"payload": None, "created_at": _dt(_IN)}, "no readable span"),
        ({"payload": '["halted"]', "created_at": _dt(_IN)}, "is a list, not a JSON object"),
        ({"payload": ["halted"], "created_at": _dt(_IN)}, "is a list, not a JSON object"),
        ({"payload": '"halted"', "created_at": _dt(_IN)}, "is a str, not a JSON object"),
    ],
    ids=[
        "no-expires-at",
        "unparseable-expires-at",
        "no-start-at-all",
        "no-payload",
        "json-list",
        "jsonb-array",
        "json-string",
    ],
)
def test_a_strict_read_raises_on_a_halt_row_it_cannot_interpret(row: dict, match: str):
    """S2' round-3 verify: a halt_started row whose span cannot be read used to be "no
    overlap", i.e. "no halt"; a payload that is not an object raised AttributeError. Both
    are an unreadable history for a strict caller."""
    start, end = _dt("2026-06-10T00:00:00"), _dt("2026-06-20T00:00:00")
    kw = {"domain": "weather", "start": start, "end": end}
    with pytest.raises(H.HaltHistoryUnreadable, match=match):
        H.was_halted_during(_FakeEventDb([row]), strict=True, **kw)
    if isinstance(row["payload"], dict | None):
        # The default read is unchanged: an unreadable span is still no overlap.
        assert H.was_halted_during(_FakeEventDb([row]), **kw) is False


def test_a_strict_read_is_order_free():
    """The halt query has no ORDER BY. A readable halt that overlaps answers True whatever
    order the rows come in; an unreadable row raises only when no readable one overlaps."""
    start, end = _dt("2026-06-10T00:00:00"), _dt("2026-06-20T00:00:00")
    kw = {"domain": "weather", "start": start, "end": end, "strict": True}
    garbage = {"payload": {"halted_at": _IN}, "created_at": _dt(_IN)}
    halt = _halt_row(_IN, "2026-06-15T06:00:00")
    outside = _halt_row("2026-05-01T00:00:00", "2026-05-01T06:00:00")
    assert H.was_halted_during(_FakeEventDb([garbage, halt]), **kw) is True
    assert H.was_halted_during(_FakeEventDb([halt, garbage]), **kw) is True
    for rows in ([garbage, outside], [outside, garbage]):
        with pytest.raises(H.HaltHistoryUnreadable, match="no readable span"):
            H.was_halted_during(_FakeEventDb(rows), **kw)


def test_control_a_strict_read_keeps_the_created_at_fallback():
    """CONTROL (must pass before and after): the documented fallback is kept. An unreadable
    halted_at with a readable created_at is a readable span, and a readable non-overlapping
    halt is still no halt."""
    start, end = _dt("2026-06-10T00:00:00"), _dt("2026-06-20T00:00:00")
    kw = {"domain": "weather", "start": start, "end": end, "strict": True}
    fallback = {
        "payload": {"halted_at": "garbage", "expires_at": "2026-06-15T06:00:00"},
        "created_at": _dt(_IN),
    }
    assert H.was_halted_during(_FakeEventDb([fallback]), **kw) is True
    outside = _halt_row("2026-05-01T00:00:00", "2026-05-01T06:00:00")
    assert H.was_halted_during(_FakeEventDb([outside]), **kw) is False


def test_set_and_clear_halt_publish_audit_events(monkeypatch):
    published: list[dict] = []

    class _Bus:
        def publish_data_quality_halt(self, **kw):
            published.append(kw)

    import sibyl.learning.pg_event_bus as bus_mod

    monkeypatch.setattr(bus_mod, "get_pg_event_bus", lambda: _Bus())
    assert H.set_halt("equities", reason="bad feed") is True  # transition → halt_started
    # A refresh MUST also republish: it advances expires_at, and the promotion veto
    # ORs the per-event spans to reconstruct a long halt's true active window.
    assert H.set_halt("equities", reason="bad feed") is False  # refresh → halt_started again
    assert H.clear_halt("equities") is True  # publishes halt_cleared
    kinds = [p["event_type"] for p in published]
    assert kinds == ["halt_started", "halt_started", "halt_cleared"]
    assert published[0]["domain"] == "equities" and "expires_at" in published[0]["extra"]


def test_publish_failure_never_breaks_halt(monkeypatch):
    import sibyl.learning.pg_event_bus as bus_mod

    def _boom():
        raise RuntimeError("bus construction failed")

    monkeypatch.setattr(bus_mod, "get_pg_event_bus", _boom)
    # A failing audit side-channel must not stop the halt from being set/cleared.
    assert H.set_halt("crypto", reason="x") is True
    assert H.is_halted("crypto") is True
    assert H.clear_halt("crypto") is True


def test_was_halted_during_detects_refreshed_long_halt():
    """A long halt kept alive by refreshes publishes multiple halt_started events;
    the reader ORs their spans, so a window on a LATER day is still caught even
    though the FIRST event's single TTL span would not reach it (the false-negative
    the promotion veto must not have)."""
    start, end = _dt("2026-06-12T00:00:00"), _dt("2026-06-12T12:00:00")
    rows = [
        _halt_row("2026-06-10T00:00:00", "2026-06-10T06:00:00"),  # day-1: stale 6h span, no overlap
        _halt_row("2026-06-12T02:00:00", "2026-06-12T08:00:00"),  # a refresh that DOES overlap
    ]
    assert H.was_halted_during(_FakeEventDb(rows), domain="equities", start=start, end=end) is True
