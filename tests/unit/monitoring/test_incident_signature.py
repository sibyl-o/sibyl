"""Tests for incident signature normalization (pure)."""

from __future__ import annotations

import pytest

from sibyl.monitoring.incident_signature import (
    canonical_scope,
    compute_signature,
    template_reason,
)


def test_canonical_scope_folds_case_and_trims():
    assert canonical_scope("  IBKR ") == "ibkr"
    assert canonical_scope(None) == ""
    assert canonical_scope("Alpaca") == "alpaca"


def test_template_reason_strips_volatile_tokens():
    # Numbers, percentages, and ids collapse so recurrences share a signature.
    a = template_reason("drawdown -8.1% (equity: $92000)")
    b = template_reason("drawdown -8.4% (equity: $88123)")
    assert a == b
    assert "<n>" in a  # magnitudes replaced by <n> placeholder


def test_template_reason_strips_uuid_and_hex():
    a = template_reason("order 3f2a9c1e-0b7d-4a11-9c2e-aaaa failed")
    b = template_reason("order 91bc77de-1111-2222-3333-bbbb failed")
    assert a == b


def test_signature_stable_across_volatile_recurrence():
    h1, _ = compute_signature("ledger_drift", "crypto", "kraken", "drift 3.50 at 12:01:02")
    h2, _ = compute_signature("ledger_drift", "crypto", "Kraken", "drift 4.10 at 13:59:59")
    assert h1 == h2  # entity case-folded + magnitudes/time stripped


def test_signature_distinguishes_entity_and_type():
    h_kraken, _ = compute_signature("broker_connectivity", "crypto", "kraken", "down")
    h_ibkr, _ = compute_signature("broker_connectivity", "futures", "ibkr", "down")
    assert h_kraken != h_ibkr


def test_signature_debug_is_human_readable():
    _, dbg = compute_signature("ledger_drift", "crypto", "kraken", "drift 3.50")
    assert "ledger_drift" in dbg and "crypto" in dbg and "kraken" in dbg


def test_signature_distinguishes_event_type_alone():
    # Same domain/entity/reason; only event_type differs -> different hash.
    h1, _ = compute_signature("ledger_drift", "crypto", "kraken", "problem")
    h2, _ = compute_signature("broker_connectivity", "crypto", "kraken", "problem")
    assert h1 != h2


def test_signature_stable_across_large_digit_magnitudes():
    # A 7-digit and an 8-digit all-numeric magnitude must template identically
    # (cents values >= $100k are >=8 digits — they must still dedupe).
    a = template_reason("equity=9200000")  # 7 digits
    b = template_reason("equity=92000000")  # 8 digits
    assert a == b


@pytest.mark.parametrize(
    "a,b",
    [
        ("equity=9200000", "equity=99999999"),  # 7- vs 8-digit cents magnitude (>=$100k)
        ("id 3f2a9c1e-0b7d-4a11-9c2e-aaaa done", "id 91bc77de-1111-2222-3333-bbbb done"),  # UUID
        ("pid 12345 crashed", "pid 98 crashed"),  # PID
        ("at 2026-07-24 13:01:02", "at 2026-01-01 09:59:59"),  # date + time
        ("hash a1b2c3d4e5 ok", "hash ffffffffff ok"),  # pure-hex >=8 (has letters)
        ("count 42 items", "count 7 items"),  # pure-digit <8
    ],
)
def test_template_reason_collapses_volatile_token_families(a, b):
    assert template_reason(a) == template_reason(b)


@pytest.mark.parametrize(
    "a,b",
    [
        ("disk full", "network down"),
        ("broker kraken down", "broker alpaca down"),
    ],
)
def test_template_reason_keeps_structurally_distinct_messages_distinct(a, b):
    assert template_reason(a) != template_reason(b)


# --- OPS 2026-07: coalescing fixes (the 48-issue flood) --------------------


def test_kalshi_contract_clause_collapses():
    # Two liquidity-block breaches differing ONLY by contract must share a
    # signature (the per-contract slug previously survived redaction and forked
    # a new issue per contract — 14 liquidity-block issues that should be 1).
    a = template_reason(
        "liquidity block: spread_too_wide (12 > 8) (contract: kxmlbgame25jul27ladnym-lad)"
    )
    b = template_reason("liquidity block: spread_too_wide (9 > 5) (contract: kxhighlax25jul27-b58)")
    assert a == b
    assert "<contract>" in a


def test_kalshi_inline_ticker_collapses():
    # The position-limit message embeds the ticker inline (no `contract:` clause).
    a = template_reason("position limit: kxhighmia25jul27-b58 would be 80 (12), max 60 (8)")
    b = template_reason("position limit: kxhighlax25jul27-b3 would be 70 (9), max 60 (8)")
    assert a == b


def test_non_kalshi_tokens_are_not_collapsed():
    # Regression guard: only kx-prefixed Kalshi tickers collapse — broker names
    # (kraken/alpaca) must still keep structurally distinct messages distinct.
    assert template_reason("broker kraken down") != template_reason("broker alpaca down")
    assert "<contract>" not in template_reason("broker kraken down")


def test_unit_liveness_enumeration_is_order_and_count_independent():
    # The growing-tail bug: the failed-unit list varies in order/length each
    # audit run. The SAME set of failed units (any order, any leading count)
    # must collapse to ONE signature.
    a = template_reason(
        "unit liveness: 3 critical finding(s) user-scope unit sibyl-db-backup.service is in "
        "failed state user-scope unit sibyl-daily-digest.service is in failed state"
    )
    b = template_reason(
        "unit liveness: 2 critical finding(s) user-scope unit sibyl-daily-digest.service is in "
        "failed state user-scope unit sibyl-db-backup.service is in failed state"
    )
    assert a == b


def test_unit_liveness_distinct_failed_sets_now_coalesce():
    # B-4 (2026-08-31): membership churn — including a DIFFERENT failed-unit
    # set entirely — must no longer fork the signature. This inverts the
    # pre-B-4 assertion here (distinct sets used to stay distinct, which was
    # exactly the defect: the live 6-issue flood was one incident's set
    # forking a new signature every audit run). See
    # test_incident_signature_liveness.py for the full B-4 coverage
    # (canonical_liveness, the wildcard family key, the supersede-sweep guard).
    a = template_reason(
        "unit liveness: 1 critical finding(s) user-scope unit sibyl-db-backup.service is in failed state"
    )
    c = template_reason(
        "unit liveness: 1 critical finding(s) user-scope unit sibyl-anomaly-triage.service is in failed state"
    )
    assert a == c == "unit liveness failed_units=*"


def test_unit_liveness_dedupes_repeated_unit_mentions():
    # A unit mentioned twice in one message must not fork from the single-mention form.
    a = template_reason(
        "unit liveness: 2 finding(s) unit sibyl-db-backup.service is in failed state "
        "unit sibyl-db-backup.service is in failed state"
    )
    b = template_reason(
        "unit liveness: 1 finding(s) unit sibyl-db-backup.service is in failed state"
    )
    assert a == b


# --- Panel-review hardening (#1544): the set-key rewrite must NOT apply to
# every message that merely MENTIONS a .service unit. -----------------------


def test_non_liveness_message_mentioning_a_service_is_not_rewritten():
    """A non-liveness alert that happens to name a unit keeps its own signature.

    The set-key rewrite discards ALL non-service text, so applying it to any
    message containing a `.service` token collapsed unrelated faults that merely
    named the same unit into ONE incident — hiding a genuine incident. Gate it on
    the message actually BEING a unit-liveness alert.
    """
    a = template_reason("watchdog restarted sibyl-executor.service after OOM kill")
    b = template_reason("failed to start sibyl-executor.service: port conflict")
    assert a != b, "unrelated faults naming the same unit must NOT share a signature"
    # ...and neither is rewritten into the liveness set-key form.
    assert "failed_units=" not in a
    assert "failed_units=" not in b


def test_liveness_units_with_digits_are_not_corrupted_in_the_detail_payload():
    """Digit-bearing unit names must survive canonicalization distinctly.

    Pre-B-4 this asserted the SIGNATURE KEY stayed distinct per digit-bearing
    unit name (`redis-6379.service` vs `redis-6380.service`). B-4 makes the
    key membership-free for the whole family — both now collapse to the same
    wildcard key, by design (test_incident_signature_liveness.py covers that).
    What must NOT regress here: the volatile-token number rule still must not
    reach into `canonical_liveness`'s `detail` payload and corrupt a
    digit-bearing unit name — that's the "not corrupted by the number rule"
    guarantee, now checked on `detail` rather than the key it used to live in.
    """
    from sibyl.monitoring.incident_signature import canonical_liveness

    a = template_reason("unit liveness: 1 finding(s) unit redis-6379.service is in failed state")
    b = template_reason("unit liveness: 1 finding(s) unit redis-6380.service is in failed state")
    assert a == b == "unit liveness failed_units=*", "B-4: the key is membership-free"
    _, detail_a = canonical_liveness(
        "unit liveness: 1 finding(s) unit redis-6379.service is in failed state"
    )
    _, detail_b = canonical_liveness(
        "unit liveness: 1 finding(s) unit redis-6380.service is in failed state"
    )
    assert detail_a != detail_b, "distinct digit-bearing units must not collapse in the detail"
    assert "6379" in detail_a and "6380" in detail_b, "unit names must not be number-redacted"


def test_kalshi_ticker_with_dot_or_underscore_separator_collapses():
    """Belt-and-suspenders: separator variants still collapse to <contract>."""
    a = template_reason("liquidity block on kxinfl-23dec.t12 vs cap")
    b = template_reason("liquidity block on kxinfl-23dec.t99 vs cap")
    assert a == b
    c = template_reason("liquidity block on kxbtc_usd-1 vs cap")
    d = template_reason("liquidity block on kxbtc_usd-2 vs cap")
    assert c == d


# --- Follow-up: parse the failed-unit set back out of a liveness signature ---


def test_parse_failed_units_returns_none_for_the_new_wildcard_signature():
    """B-4: compute_signature on a liveness reason now yields a WILDCARD tail
    (the family key is membership-free), so parse_failed_units — the
    supersede sweep's inverse — must return None rather than mis-parsing the
    literal `*` as a one-member unit set. Pre-B-4 this asserted a real
    round-trip through compute_signature; that round-trip no longer exists
    because the signature itself no longer carries the set (it carries a
    wildcard — see test_incident_signature_liveness.py for the B-4 coverage,
    and test_parse_failed_units_tolerates_padding_and_empties below for a
    LEGACY row, constructed directly rather than through compute_signature,
    which still round-trips a real set).
    """
    from sibyl.monitoring.incident_signature import compute_signature, parse_failed_units

    _, dbg = compute_signature(
        "system",
        None,
        None,
        "unit liveness: 2 finding(s) unit b.service failed unit a.service failed",
    )
    assert dbg.endswith("unit liveness failed_units=*")
    assert parse_failed_units(dbg) is None


def test_parse_failed_units_is_none_for_non_liveness_signatures():
    from sibyl.monitoring.incident_signature import compute_signature, parse_failed_units

    _, dbg = compute_signature("ledger_drift", "crypto", "kraken", "fold mismatch 3.50")
    assert parse_failed_units(dbg) is None
    assert parse_failed_units("") is None


def test_parse_failed_units_tolerates_padding_and_empties():
    from sibyl.monitoring.incident_signature import parse_failed_units

    assert parse_failed_units("system|||unit liveness failed_units=a.service, b.service ,") == (
        frozenset({"a.service", "b.service"})
    )
    # A marker with no units yields None, not an empty set that would look like a
    # subset of every other set (and get everything superseded).
    assert parse_failed_units("system|||unit liveness failed_units=") is None


class TestPaperDaemonCanonicalization:
    """The watchdog message embeds volatile per-unit STATES — the same
    down-condition must not fork a signature per state transition, and a
    transient `activating` blip must share its signature with the later
    `inactive` re-fire so recovery/re-bump can find it (id 3501, 2026-07-30)."""

    def test_states_do_not_fork_the_signature(self):
        from sibyl.monitoring.incident_signature import compute_signature

        h1, _ = compute_signature(
            "paper_daemon_down",
            None,
            None,
            "Paper daemon(s) not active: sibyl-paper-mlb=activating",
        )
        h2, _ = compute_signature(
            "paper_daemon_down",
            None,
            None,
            "Paper daemon(s) not active: sibyl-paper-mlb=inactive",
        )
        assert h1 == h2

    def test_unit_set_is_order_insensitive_and_sorted(self):
        from sibyl.monitoring.incident_signature import compute_signature

        h1, d1 = compute_signature(
            "paper_daemon_down",
            None,
            None,
            "Paper daemon(s) not active: sibyl-paper-nhl=failed, sibyl-paper-mlb=inactive",
        )
        h2, _ = compute_signature(
            "paper_daemon_down",
            None,
            None,
            "Paper daemon(s) not active: sibyl-paper-mlb=activating, sibyl-paper-nhl=inactive",
        )
        assert h1 == h2
        assert "units=sibyl-paper-mlb,sibyl-paper-nhl" in d1

    def test_different_unit_sets_stay_distinct(self):
        from sibyl.monitoring.incident_signature import compute_signature

        h1, _ = compute_signature(
            "paper_daemon_down",
            None,
            None,
            "Paper daemon(s) not active: sibyl-paper-mlb=inactive",
        )
        h2, _ = compute_signature(
            "paper_daemon_down",
            None,
            None,
            "Paper daemon(s) not active: sibyl-paper-nhl=inactive",
        )
        assert h1 != h2

    def test_quoting_free_text_does_not_trigger_the_rewrite(self):
        """Anchored-prefix discipline: a message MENTIONING a watchdog line
        must not be collapsed into the watchdog family (same guard the
        unit-liveness canonicalizer carries)."""
        from sibyl.monitoring.incident_signature import template_reason

        quoted = "digest said: Paper daemon(s) not active: sibyl-paper-mlb=inactive"
        assert "units=" not in template_reason(quoted)

    def test_unparseable_tail_falls_through_to_volatile_rules(self):
        from sibyl.monitoring.incident_signature import template_reason

        out = template_reason("Paper daemon(s) not active: (no unit detail)")
        assert "units=" not in out  # no unit=state tokens -> not canonicalized
