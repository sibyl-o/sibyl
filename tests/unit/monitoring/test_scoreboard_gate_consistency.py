"""ADR-021 PR-3b: invariant guard for the TWO independent fan-out gates.

A domain must appear in BOTH ``live_trader._LEDGER_DOMAINS`` (which turns on
open-row recording + provenance mint, so the settlement event carries identity)
AND the matching ``ScoreboardConfig`` tuple (which computes + persists the series
point). The two are independent module-level constants with no shared source, so a
one-sided add is a SILENT no-op:

  * in _LEDGER_DOMAINS only  → open rows accrue, but no series point is ever
    computed (``rows-with-no-series``);
  * in ScoreboardConfig only → settlements arrive with no open row to attribute,
    counted as ``skipped_no_identity`` (``series-with-no-rows``).

Neither raises. This test fails loudly the moment the two gates drift — the top
risk the fan-out grounding flagged.
"""

from __future__ import annotations

from sibyl.execution.live_trader import (
    _LEDGER_DOMAINS,
    _RESULT_RESOLVABLE_DOMAINS,
    RECORD_ONLY_DOMAINS,
)
from sibyl.monitoring.scoreboard import ScoreboardConfig


def test_ledger_domains_and_scoreboard_routing_agree():
    cfg = ScoreboardConfig()
    # CRPS (weather) is the third routing class (ADR-021 #52-weather); it must be in
    # the scored set so a future ``crps_domains`` add stays paired with _LEDGER_DOMAINS.
    scored = set(cfg.domains) | set(cfg.scalar_bracket_domains) | set(cfg.crps_domains)

    # Every domain we RECORD must also be SCORED, else open rows accrue forever with no
    # series point (the silent rows-with-no-series failure) — EXCEPT any deliberate
    # RECORD_ONLY domains (empty since WS-3 promoted economics to the interim
    # binary-strikes series; the mechanism stays for the next deferred domain).
    unscored = set(_LEDGER_DOMAINS) - scored - RECORD_ONLY_DOMAINS
    assert not unscored, (
        f"domains in _LEDGER_DOMAINS but neither routed by ScoreboardConfig nor "
        f"RECORD_ONLY-exempt (rows-with-no-series): {sorted(unscored)}"
    )

    # A RECORD_ONLY domain MUST be recorded (else the exemption is meaningless) and
    # MUST NOT be scored (else it should be a normal routed domain, not record-only).
    assert RECORD_ONLY_DOMAINS <= set(_LEDGER_DOMAINS)
    assert not (RECORD_ONLY_DOMAINS & scored), (
        f"RECORD_ONLY domain is also scored — route it normally instead: "
        f"{sorted(RECORD_ONLY_DOMAINS & scored)}"
    )

    # And every subscriber-SCORED domain must be RECORDED, else its series can
    # never populate (equities is excluded by design — it is persisted via the
    # separate persist_equities_rank_ic_point path, not the settlement bus).
    unrecorded = scored - set(_LEDGER_DOMAINS)
    assert not unrecorded, (
        f"domains routed by ScoreboardConfig but not in _LEDGER_DOMAINS "
        f"(series-with-no-rows): {sorted(unrecorded)}"
    )


def test_scored_domains_are_result_resolvable():
    # THE THIRD FROZENSET pair-lock (2026-07-02, closing the xdomain-audit gap): a
    # domain can be recorded AND routed by ScoreboardConfig yet still starve if it
    # is missing from live_trader._RESULT_RESOLVABLE_DOMAINS — the sweep never calls
    # its settler, so open rows accrue forever and the series never populates
    # (exactly how nhl/economics starved by omission). Every binary (Brier) and
    # CRPS domain must be settler-resolvable. crypto is LEGITIMATELY excluded via
    # scalar_bracket_domains: it settles through its own Kalshi-public path
    # (_settle_crypto_brackets), not the general settler sweep.
    cfg = ScoreboardConfig()
    sweep_scored = set(cfg.domains) | set(cfg.crps_domains)
    unresolvable = sweep_scored - _RESULT_RESOLVABLE_DOMAINS
    assert not unresolvable, (
        f"domains scored by ScoreboardConfig (binary/CRPS) but missing from "
        f"_RESULT_RESOLVABLE_DOMAINS — their un-traded signals can never settle "
        f"(rows-accrue-forever starvation): {sorted(unresolvable)}"
    )
    # And the crypto exception stays an exception: it must route scalar-bracket,
    # never through the general sweep's resolvable set requirement above.
    assert "crypto" in cfg.scalar_bracket_domains
    assert "crypto" not in cfg.domains and "crypto" not in cfg.crps_domains


def test_binary_and_scalar_routing_are_disjoint():
    # A domain in BOTH tuples routes scalar-only (the binary branch is
    # unreachable for it), so a binary domain accidentally added to
    # scalar_bracket_domains would be silently mis-scored. Keep them disjoint.
    cfg = ScoreboardConfig()
    overlap = set(cfg.domains) & set(cfg.scalar_bracket_domains)
    assert not overlap, f"domain in BOTH binary + scalar routing: {sorted(overlap)}"


def test_routing_classes_are_mutually_disjoint():
    # The three routing classes (binary / scalar-bracket / CRPS) dispatch in a
    # cascade; a domain in two tuples routes by whichever branch wins first, silently
    # mis-scoring it. All three must be pairwise disjoint.
    cfg = ScoreboardConfig()
    binary, scalar, crps = (
        set(cfg.domains),
        set(cfg.scalar_bracket_domains),
        set(cfg.crps_domains),
    )
    assert not (binary & crps), f"domain in BOTH binary + crps routing: {sorted(binary & crps)}"
    assert not (scalar & crps), f"domain in BOTH scalar + crps routing: {sorted(scalar & crps)}"


def test_weather_is_routed_crps_and_recorded():
    # ADR-021 #52-weather ACTIVATED for paper soak: weather routes via the CRPS class
    # AND is recorded (in _LEDGER_DOMAINS) — the two MUST stay paired (the routing-agree
    # test above enforces it). Weather is NOT binary (Brier) nor a partition (RPS).
    cfg = ScoreboardConfig()
    assert "weather" in cfg.crps_domains
    assert "weather" in _LEDGER_DOMAINS
    assert "weather" not in cfg.domains
    assert "weather" not in cfg.scalar_bracket_domains


def test_mlb_is_routed_binary_not_scalar():
    # MLB games are pure binary (win/spread/total, deduped one-event-one-binary);
    # they must score via compute_scoreboard (Brier/rank-IC), never the RPS path.
    cfg = ScoreboardConfig()
    assert "mlb" in cfg.domains
    assert "mlb" not in cfg.scalar_bracket_domains
    assert "mlb" in _LEDGER_DOMAINS


def test_economics_is_routed_binary_and_recorded():
    # WS-3 (master measurement plan 2026-08-05): the interim binary-strikes series.
    # Economics threshold strikes (KXGDP/KXCPI/KXPAYROLLS/KXRATECUTCOUNT) route via
    # compute_scoreboard (Brier); the Fed partition (KXFEDDECISION) is excluded by
    # the scoreboard's ticker-prefix guard, NOT by domain routing — so economics
    # must be in the binary tuple, recorded, settler-resolvable, and OUT of
    # RECORD_ONLY_DOMAINS (a scored domain cannot also claim the exemption).
    from sibyl.monitoring.scoreboard import _BINARY_GAME_TICKER_PREFIXES, _SERIES_EPOCH

    cfg = ScoreboardConfig()
    assert "economics" in cfg.domains
    assert "economics" not in cfg.scalar_bracket_domains
    assert "economics" not in cfg.crps_domains
    assert "economics" in _LEDGER_DOMAINS
    assert "economics" in _RESULT_RESOLVABLE_DOMAINS
    assert "economics" not in RECORD_ONLY_DOMAINS
    # The two guards that make the interim series honest must exist: the partition
    # excluded by prefix, and the pre-#1161 flipped-prob history excluded by epoch.
    econ_prefixes = _BINARY_GAME_TICKER_PREFIXES["economics"]
    assert not any(p.startswith("KXFEDDECISION") for p in econ_prefixes)
    assert "economics" in _SERIES_EPOCH


def test_nhl_is_routed_binary_and_recorded():
    # NHL (2026-07-01 cross-domain fan-out) is pure-binary moneyline like MLB — routed
    # via compute_scoreboard (Brier), recorded in _LEDGER_DOMAINS, and settle-able (in
    # live_trader._RESULT_RESOLVABLE_DOMAINS with _make_nhl_settler wired). It was
    # starved SOLELY by absence from these two enums; both added together (pair-locked).
    cfg = ScoreboardConfig()
    assert "nhl" in cfg.domains
    assert "nhl" not in cfg.scalar_bracket_domains
    assert "nhl" not in cfg.crps_domains
    assert "nhl" in _LEDGER_DOMAINS
