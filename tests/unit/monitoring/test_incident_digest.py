"""Tests for :mod:`sibyl.monitoring.incident_digest`.

Builder coverage constructs ``DigestSnapshot`` directly (no DB); the
release-clock population helpers are exercised against tmp_path fixtures and
injected ``run_cmd`` fakes (no systemctl). ``load_snapshot`` is a thin
read-only PG loader exercised by Task 7's script tests (a fake loader is
injected there); real-PG integration coverage would live under
``tests/integration/`` and is deliberately out of scope here.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import sibyl.monitoring.incident_digest as incident_digest
from sibyl.monitoring.incident_digest import (
    DigestSnapshot,
    _is_active,
    _load_arms_down_clock,
    _load_dead_producer_clock,
    _load_kalshi_clock,
    _load_m2_clock,
    _load_m4_clock,
    _release_clock_lines,
    _unit_state,
    build_digest,
    load_release_clocks,
)

SIG = "risk_breach|||liquidity block: ..."


def _snap(**kw: Any) -> DigestSnapshot:
    base: dict[str, Any] = dict(
        as_of=datetime(2026, 7, 29, 13, 0, tzinfo=UTC),
        open_by_severity={"critical": 1, "warning": 3},
        top_open=[
            {
                "signature_debug": SIG,
                "severity": "warning",
                "occurrence_count": 716,
                "first_seen_at": datetime(2026, 7, 26, 1, 0, tzinfo=UTC),
                "last_seen_at": datetime(2026, 7, 29, 12, 59, tzinfo=UTC),
                "muted_until": None,
            }
        ],
        opened_24h=2,
        escalated_24h=1,
        mutes_expiring=[],
    )
    base.update(kw)
    return DigestSnapshot(**base)


class TestBuildDigest:
    def test_full_digest_shape(self) -> None:
        out = build_digest(_snap())
        assert out is not None
        text, blocks = out
        assert "4 open" in text  # 1 critical + 3 warning
        assert "716" in str(blocks)  # top-open occurrence
        assert "1 escalation" in str(blocks)  # escalations section
        # Finding B (spec §3.2): each top-open line carries its age range.
        assert "07-26 01:00Z" in str(blocks)  # first_seen_at
        assert "07-29 12:59Z" in str(blocks)  # last_seen_at

        # A missing first_seen_at (defensive -- the loader's column is NOT
        # NULL today, but this builder shouldn't rely on that) must render as
        # "?" rather than crash.
        snap_none_first = _snap(top_open=[{**_snap().top_open[0], "first_seen_at": None}])
        out2 = build_digest(snap_none_first)
        assert out2 is not None
        _, blocks2 = out2
        assert "(first ? → last 07-29 12:59Z)" in str(blocks2)

    def test_empty_day_suppressed(self) -> None:
        assert (
            build_digest(
                _snap(
                    open_by_severity={},
                    top_open=[],
                    opened_24h=0,
                    escalated_24h=0,
                    mutes_expiring=[],
                )
            )
            is None
        )

    def test_open_but_quiet_day_still_posts(self) -> None:
        # something open => post even if nothing new in the last 24h
        out = build_digest(_snap(opened_24h=0, escalated_24h=0))
        assert out is not None

    def test_muted_incident_listed_with_mute(self) -> None:
        snap = _snap(
            top_open=[
                {
                    **_snap().top_open[0],
                    "muted_until": datetime(2026, 7, 30, 13, 0, tzinfo=UTC),
                }
            ]
        )
        out = build_digest(snap)
        assert out is not None
        _, blocks = out
        assert "muted" in str(blocks).lower()

    def test_signature_is_redact_escaped(self) -> None:
        # signature text passes redact() then mrkdwn-escape (reuse incident_slack helpers)
        snap = _snap(
            top_open=[
                {
                    **_snap().top_open[0],
                    "signature_debug": "a & b <c> TOKEN=" + "x" * 45,
                }
            ]
        )
        out = build_digest(snap)
        assert out is not None
        _, blocks = out
        s = str(blocks)
        assert "&amp;" in s
        assert "TOKEN=" not in s

    def test_no_open_incidents_line_present_when_top_open_empty_but_posting(self) -> None:
        # opened_24h alone must be enough to post even with an empty top_open list
        snap = _snap(top_open=[], open_by_severity={}, opened_24h=1, escalated_24h=0)
        out = build_digest(snap)
        assert out is not None
        _, blocks = out
        assert "no open incidents" in str(blocks).lower()

    def test_mutes_expiring_only_still_posts(self) -> None:
        # a mute expiring today is on its own enough to break empty-day suppression
        snap = _snap(
            open_by_severity={},
            top_open=[],
            opened_24h=0,
            escalated_24h=0,
            mutes_expiring=[
                {
                    "signature_debug": "some_sig",
                    "muted_until": datetime(2026, 7, 29, 18, 0, tzinfo=UTC),
                }
            ],
        )
        out = build_digest(snap)
        assert out is not None
        _, blocks = out
        assert "mutes expiring" in str(blocks).lower()


# --- Release-clock watchdog (ADR-026) ---------------------------------------

# 2026-08-01 is a Saturday; the 5-business-day dead-producer window reaches
# back to Monday 2026-07-27 and the 2-business-day M2 freeze bound to
# Thursday 2026-07-30.
AS_OF = datetime(2026, 8, 1, 13, 0, tzinfo=UTC)


def _clocks(**kw: Any) -> dict[str, Any]:
    """An all-healthy release_clocks dict; override per-clock in tests."""
    base: dict[str, Any] = {
        "kalshi": {
            "age_h": 2.0,
            "error": None,
            "unit_state": "active (running)",
            "unit_error": None,
        },
        "m2": {
            "rows": 31,
            "last_date": "2026-07-31",
            "frozen_bdays": 0,
            "max_member_rows": 34,
            "max_member_stem": "vrp_harvest",
            "error": None,
        },
        "m4": {
            "n_used": 12,
            "n_target": 100,
            "delta": 0.008,
            "bound": 0.01,
            "verdict": "INSUFFICIENT_N",
            "source": "watch_adr025.json",
            "sidecar_age_h": 3.2,
            "error": None,
            "unit_state": "active (running)",
            "unit_error": None,
        },
        "look_defects": "<not yet filed>",
        "dead_producers": {"dead": [], "n_checked": 3, "trades_recent": True, "error": None},
        "arms_down": {"active": [], "error": None},
        "options_writer": {
            "age_h": 2.0,
            "non_evaluable": [],
            "n_strategies": 11,
            "error": None,
        },
        "improvement_loop": {
            "dispatch_state": "active (running)",
            "dispatch_error": None,
            "ksi_newest_age_h": 6.0,
            "ksi_error": None,
            "resolver_age_h": 20.0,
            "resolver_error": None,
        },
        "rv_soak": {
            "n": 12,
            "verdict": "CONTINUE",
            "taker_age_h": 0.3,
            "scorer_age_h": 2.0,
            "error": None,
        },
    }
    base.update(kw)
    return base


def _clock_text(clocks: dict[str, Any]) -> str:
    return "\n".join(_release_clock_lines(clocks))


class TestReleaseClockBuilder:
    def test_section_absent_when_clocks_none(self) -> None:
        out = build_digest(_snap())
        assert out is not None
        _, blocks = out
        assert len(blocks) == 2
        assert "Release clocks" not in str(blocks)

    def test_clocks_present_appends_section_with_all_six_lines(self) -> None:
        out = build_digest(_snap(release_clocks=_clocks()))
        assert out is not None
        _, blocks = out
        assert len(blocks) == 3
        s = blocks[2]["text"]["text"]
        assert "Release clocks (ADR-026)" in s
        for needle in (
            "Kalshi settle stream",
            "M2 control_1n",
            "M4 MLB live-secondary",
            "Look-integrity",
            "Dead-producer",
            "Arms-down",
            "Options writer",
            "Improvement loop",
            "RV soak",
        ):
            assert needle in s
        # the Kalshi (real-money) line comes first in the section
        assert s.index("Kalshi") < s.index("M2 control_1n")

    def test_clocks_force_post_on_empty_incident_day(self) -> None:
        # empty-day suppression must NOT swallow the watchdog: a stalled clock
        # nobody sees for 16 days is the exact failure this section prevents.
        snap = _snap(
            open_by_severity={},
            top_open=[],
            opened_24h=0,
            escalated_24h=0,
            mutes_expiring=[],
            release_clocks=_clocks(),
        )
        out = build_digest(snap)
        assert out is not None
        assert "Release clocks" in str(out[1])

    def test_empty_day_still_suppressed_without_clocks(self) -> None:
        snap = _snap(
            open_by_severity={},
            top_open=[],
            opened_24h=0,
            escalated_24h=0,
            mutes_expiring=[],
        )
        assert build_digest(snap) is None

    # -- (a) Kalshi settle stream --------------------------------------------
    def test_kalshi_healthy(self) -> None:
        s = _clock_text(_clocks())
        assert "Kalshi settle stream: OK — settle cache 2.0h old" in s
        assert "sibyl-paper-crypto active (running)" in s

    def test_kalshi_stalled_by_age(self) -> None:
        s = _clock_text(_clocks(kalshi={**_clocks()["kalshi"], "age_h": 30.5}))
        assert "Kalshi settle stream: STALLED (>24h) — settle cache 30.5h old" in s

    def test_kalshi_stalled_by_unit_not_active(self) -> None:
        s = _clock_text(_clocks(kalshi={**_clocks()["kalshi"], "unit_state": "inactive (dead)"}))
        assert "Kalshi settle stream: STALLED (unit not active)" in s
        assert "sibyl-paper-crypto inactive (dead)" in s

    def test_kalshi_unknown_when_cache_missing(self) -> None:
        s = _clock_text(
            _clocks(
                kalshi={
                    "age_h": None,
                    "error": "settled_crypto_results.jsonl missing under data",
                    "unit_state": "active (running)",
                    "unit_error": None,
                }
            )
        )
        assert "Kalshi settle stream: UNKNOWN (settled_crypto_results.jsonl missing" in s
        assert "Kalshi settle stream: OK" not in s

    def test_kalshi_unit_unknown_rendered_distinctly(self) -> None:
        s = _clock_text(
            _clocks(
                kalshi={
                    **_clocks()["kalshi"],
                    "unit_state": None,
                    "unit_error": "systemctl: not found",
                }
            )
        )
        assert "sibyl-paper-crypto UNKNOWN (systemctl: not found)" in s

    def test_kalshi_unit_unqueryable_headline_is_unknown_never_ok(self) -> None:
        # never-OK-when-UNKNOWN: a fresh cache + an UNQUERYABLE unit must not
        # fabricate an OK headline — the scope that could know never answered.
        s = _clock_text(
            _clocks(
                kalshi={
                    **_clocks()["kalshi"],
                    "unit_state": None,
                    "unit_error": "systemctl: not found",
                }
            )
        )
        assert "Kalshi settle stream: UNKNOWN (unit unqueryable)" in s
        assert "Kalshi settle stream: OK" not in s
        assert "settle cache 2.0h old" in s  # the data bit itself still renders

    def test_kalshi_not_found_unit_with_fresh_data_stays_ok(self) -> None:
        # "not-found" is an ANSWERED fact (unit absent on this host), not an
        # error — with fresh data the headline may remain OK; the unit-bit
        # shows the fact.
        s = _clock_text(_clocks(kalshi={**_clocks()["kalshi"], "unit_state": "not-found"}))
        assert "Kalshi settle stream: OK — settle cache 2.0h old" in s
        assert "sibyl-paper-crypto not-found" in s

    def test_kalshi_activating_unit_is_not_active(self) -> None:
        # "activating" is a transition, not a running unit — the stall check
        # must not accept it via a startswith("active") prefix match.
        s = _clock_text(_clocks(kalshi={**_clocks()["kalshi"], "unit_state": "activating (start)"}))
        assert "Kalshi settle stream: STALLED (unit not active)" in s
        assert "Kalshi settle stream: OK" not in s

    def test_kalshi_empty_cache_renders_unknown(self) -> None:
        s = _clock_text(
            _clocks(
                kalshi={
                    "age_h": None,
                    "error": "settle cache empty",
                    "unit_state": "active (running)",
                    "unit_error": None,
                }
            )
        )
        assert "Kalshi settle stream: UNKNOWN (settle cache empty)" in s
        assert "Kalshi settle stream: OK" not in s

    # -- (b) M2 control_1n ----------------------------------------------------
    def test_m2_healthy(self) -> None:
        s = _clock_text(_clocks())
        assert "M2 control_1n: OK — 31/30 rows, last 2026-07-31" in s
        assert "max member vrp_harvest 34 rows" in s

    def test_m2_below_floor(self) -> None:
        s = _clock_text(_clocks(m2={**_clocks()["m2"], "rows": 21}))
        assert "M2 control_1n: BELOW FLOOR — 21/30 rows" in s

    def test_m2_frozen_takes_precedence_over_floor(self) -> None:
        # the 2026-08-01 audit case: control frozen at 2026-07-16 because a
        # member NAV went negative — FROZEN outranks BELOW FLOOR.
        s = _clock_text(
            _clocks(
                m2={
                    **_clocks()["m2"],
                    "rows": 21,
                    "last_date": "2026-07-16",
                    "frozen_bdays": 11,
                }
            )
        )
        assert "M2 control_1n: FROZEN since 2026-07-16 — 21/30 rows" in s
        assert "BELOW FLOOR" not in s

    def test_m2_unknown(self) -> None:
        s = _clock_text(_clocks(m2={"rows": None, "error": "control_1n.jsonl missing"}))
        assert "M2 control_1n: UNKNOWN (control_1n.jsonl missing)" in s
        assert "M2 control_1n: OK" not in s

    # -- (c) M4 MLB live-secondary -------------------------------------------
    def test_m4_healthy(self) -> None:
        s = _clock_text(_clocks())
        assert "M4 MLB live-secondary: OK — 12/100 paired" in s
        assert "delta +0.0080 vs +0.0100 bound" in s
        assert "sibyl-paper-mlb active (running)" in s

    def test_m4_over_bound(self) -> None:
        s = _clock_text(_clocks(m4={**_clocks()["m4"], "delta": 0.02}))
        assert "M4 MLB live-secondary: OVER BOUND — 12/100 paired" in s
        assert "delta +0.0200 vs +0.0100 bound" in s

    def test_m4_delta_none_renders_na_not_healthy_number(self) -> None:
        s = _clock_text(_clocks(m4={**_clocks()["m4"], "delta": None}))
        assert "delta n/a vs +0.0100 bound" in s

    def test_m4_unknown_when_no_sidecar(self) -> None:
        s = _clock_text(
            _clocks(
                m4={
                    "n_used": None,
                    "error": "no readable watch_*.json",
                    "unit_state": "active (running)",
                    "unit_error": None,
                }
            )
        )
        assert "M4 MLB live-secondary: UNKNOWN (no readable watch_*.json)" in s
        assert "M4 MLB live-secondary: OK" not in s

    def test_m4_unknown_when_sidecar_lacks_n_used(self) -> None:
        # a readable-but-malformed sidecar must not fabricate a healthy line
        s = _clock_text(_clocks(m4={**_clocks()["m4"], "n_used": None, "error": None}))
        assert "M4 MLB live-secondary: UNKNOWN (sidecar watch_adr025.json lacks n_used)" in s

    def test_m4_unit_unqueryable_headline_is_unknown_never_ok(self) -> None:
        # never-OK-when-UNKNOWN: healthy sidecar data + an UNQUERYABLE unit
        # must not fabricate an OK headline.
        s = _clock_text(
            _clocks(m4={**_clocks()["m4"], "unit_state": None, "unit_error": "bus down"})
        )
        assert "M4 MLB live-secondary: UNKNOWN (unit unqueryable)" in s
        assert "M4 MLB live-secondary: OK" not in s
        assert "12/100 paired" in s  # the data bits still render

    def test_m4_fresh_sidecar_age_rendered(self) -> None:
        s = _clock_text(_clocks())
        assert "M4 MLB live-secondary: OK — 12/100 paired" in s
        assert "sidecar 3.2h old" in s

    def test_m4_stale_sidecar_never_renders_current_verdict(self) -> None:
        # a days-old sidecar must not render a current OK
        s = _clock_text(_clocks(m4={**_clocks()["m4"], "sidecar_age_h": 60.0}))
        assert "M4 MLB live-secondary: STALE (sidecar 60.0h old)" in s
        assert "M4 MLB live-secondary: OK" not in s

    def test_m4_stale_sidecar_beats_over_bound(self) -> None:
        # OVER BOUND computed from 60h-old data is not a current verdict either
        s = _clock_text(_clocks(m4={**_clocks()["m4"], "sidecar_age_h": 60.0, "delta": 0.02}))
        assert "STALE (sidecar 60.0h old)" in s
        assert "OVER BOUND" not in s

    # -- (d) Look-integrity ---------------------------------------------------
    def test_look_defects_default_placeholder(self) -> None:
        s = _clock_text(_clocks())
        assert "Look-integrity: look-defect fixes (defects 2/3/4): " in s
        assert "not yet filed" in s

    def test_look_defects_ops_set_value(self) -> None:
        s = _clock_text(_clocks(look_defects="#1700 merged, #1701 open"))
        assert "#1700 merged, #1701 open" in s

    # -- (e) Dead-producer ----------------------------------------------------
    def test_dead_producer_none_flagged(self) -> None:
        s = _clock_text(_clocks())
        assert "Dead-producer: OK — none flagged (3 sleeve histories checked)" in s

    def test_dead_producer_flagged(self) -> None:
        s = _clock_text(
            _clocks(
                dead_producers={
                    "dead": ["vrp_harvest", "gamma_scalp"],
                    "n_checked": 3,
                    "trades_recent": False,
                    "error": None,
                }
            )
        )
        assert "vrp_harvest: DEAD-PRODUCER" in s
        assert "gamma_scalp: DEAD-PRODUCER" in s
        assert "flat NAV + no trades" in s
        assert "Dead-producer: OK" not in s

    def test_dead_producer_unknown(self) -> None:
        s = _clock_text(_clocks(dead_producers={"dead": None, "error": "no history_*.jsonl"}))
        assert "Dead-producer: UNKNOWN (no history_*.jsonl)" in s

    def test_dead_producer_list_render_capped_at_ten(self) -> None:
        # 14 dead stems: exactly 10 render, the rest collapse to "+4 more" so
        # a mass die-off cannot blow the Slack section past its limit.
        stems = [f"sleeve_{i:02d}" for i in range(14)]
        s = _clock_text(
            _clocks(
                dead_producers={
                    "dead": stems,
                    "n_checked": 14,
                    "trades_recent": False,
                    "error": None,
                }
            )
        )
        assert "sleeve_09: DEAD-PRODUCER" in s
        assert "sleeve_10" not in s
        assert "… +4 more" in s

    # -- (f) Arms-down --------------------------------------------------------
    def test_arms_down_ok(self) -> None:
        s = _clock_text(_clocks())
        assert "Arms-down: OK — 0 sibyl-strat@ instances active (expected 0)" in s

    def test_arms_down_red_on_any_active(self) -> None:
        s = _clock_text(_clocks(arms_down={"active": ["sibyl-strat@vrp.service"], "error": None}))
        assert "Arms-down: RED — 1 sibyl-strat@ instance(s) ACTIVE" in s
        assert "sibyl-strat@vrp.service" in s
        assert "Arms-down: OK" not in s

    def test_arms_down_unknown(self) -> None:
        s = _clock_text(_clocks(arms_down={"active": None, "error": "systemctl: rc=127"}))
        assert "Arms-down: UNKNOWN (systemctl: rc=127)" in s

    def test_arms_down_activating_instance_is_red(self) -> None:
        # an arm stuck "activating" is NOT arms-down — the loader counts it as
        # up, and any up instance renders RED.
        fake = _FakeSystemctl(
            list_units=(
                0,
                "sibyl-strat@vrp.service loaded activating start Sibyl strategy arm\n",
                "",
            )
        )
        out = _load_arms_down_clock(fake)
        s = _clock_text(_clocks(arms_down=out))
        assert "Arms-down: RED — 1 sibyl-strat@ instance(s) ACTIVE" in s
        assert "Arms-down: OK" not in s

    # -- cross-cutting contract ----------------------------------------------
    def test_crashed_loader_dicts_render_unknown_never_ok(self) -> None:
        # load_release_clocks degrades a crashed sub-loader to {"error": ...} —
        # every such clock must render UNKNOWN, and no line may claim OK.
        crashed = {"error": "loader crashed: RuntimeError('x')"}
        lines = _release_clock_lines(
            {
                "kalshi": dict(crashed),
                "m2": dict(crashed),
                "m4": dict(crashed),
                "look_defects": "<not yet filed>",
                "dead_producers": dict(crashed),
                "arms_down": dict(crashed),
                "options_writer": dict(crashed),
                "improvement_loop": dict(crashed),
                "rv_soak": dict(crashed),
            }
        )
        assert len(lines) == 9
        for line in lines:
            if "Look-integrity" in line:
                continue
            assert "UNKNOWN" in line
            assert ": OK" not in line

    def test_error_text_is_mrkdwn_escaped(self) -> None:
        s = _clock_text(_clocks(arms_down={"active": None, "error": "a & <!channel> b"}))
        assert "&amp;" in s
        assert "<!channel>" not in s

    def test_unit_unqueryable_never_renders_ok(self) -> None:
        # never-OK-when-UNKNOWN, unit edition: fully healthy DATA on both
        # unit-backed clocks + an unqueryable unit — neither headline may
        # claim OK; both must say UNKNOWN (unit unqueryable).
        clocks = _clocks()
        clocks["kalshi"] = {**clocks["kalshi"], "unit_state": None, "unit_error": "bus down"}
        clocks["m4"] = {**clocks["m4"], "unit_state": None, "unit_error": "bus down"}
        unit_lines = [
            line for line in _release_clock_lines(clocks) if "Kalshi" in line or "M4" in line
        ]
        assert len(unit_lines) == 2
        for line in unit_lines:
            assert "UNKNOWN (unit unqueryable)" in line
            assert ": OK" not in line

    def test_is_active_exact_token(self) -> None:
        assert _is_active("active") is True
        assert _is_active("active (running)") is True
        # transitions and terminal states are NOT active
        assert _is_active("activating (start)") is False
        assert _is_active("activating") is False
        assert _is_active("deactivating (stop)") is False
        assert _is_active("inactive (dead)") is False
        assert _is_active("failed (Result=exit-code)") is False
        assert _is_active("not-found") is False
        assert _is_active(None) is False

    def test_release_clock_section_truncated_below_slack_limit(self) -> None:
        # Slack rejects section texts over 3000 chars — an oversized clocks
        # section must truncate VISIBLY, not fail the whole post. (The
        # arms-down active list is the one un-capped enumeration.)
        arms = {
            "active": [f"sibyl-strat@{'x' * 80}_{i:02d}.service" for i in range(40)],
            "error": None,
        }
        out = build_digest(_snap(release_clocks=_clocks(arms_down=arms)))
        assert out is not None
        _, blocks = out
        section = blocks[2]["text"]["text"]
        assert len(section) <= 2800
        assert section.endswith("…truncated")

    def test_release_clock_section_not_truncated_when_small(self) -> None:
        out = build_digest(_snap(release_clocks=_clocks()))
        assert out is not None
        _, blocks = out
        assert "…truncated" not in blocks[2]["text"]["text"]


class _FakeSystemctl:
    """CmdRunner fake: ``show`` answers from a per-scope map; ``list-units``
    from canned stdout."""

    def __init__(
        self,
        user_show: tuple[int, str, str] = (
            0,
            "LoadState=loaded\nActiveState=active\nSubState=running\nResult=success\n",
            "",
        ),
        system_show: tuple[int, str, str] = (
            0,
            "LoadState=not-found\nActiveState=inactive\nSubState=dead\n",
            "",
        ),
        list_units: tuple[int, str, str] = (0, "", ""),
    ) -> None:
        self.user_show = user_show
        self.system_show = system_show
        self.list_units = list_units
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str]) -> tuple[int, str, str]:
        self.calls.append(argv)
        if "list-units" in argv:
            return self.list_units
        return self.user_show if "--user" in argv else self.system_show


class TestUnitState:
    def test_active_at_user_scope(self) -> None:
        state, err = _unit_state("sibyl-paper-crypto.service", _FakeSystemctl())
        assert state == "active (running)"
        assert err is None

    def test_falls_back_to_system_scope(self) -> None:
        fake = _FakeSystemctl(
            user_show=(0, "LoadState=not-found\nActiveState=inactive\nSubState=dead\n", ""),
            system_show=(0, "LoadState=loaded\nActiveState=active\nSubState=running\n", ""),
        )
        state, err = _unit_state("sibyl-paper-crypto.service", fake)
        assert state == "active (running)"
        assert err is None
        assert len(fake.calls) == 2

    def test_not_found_in_both_scopes_is_a_fact_not_an_error(self) -> None:
        fake = _FakeSystemctl(
            user_show=(0, "LoadState=not-found\n", ""),
            system_show=(0, "LoadState=not-found\n", ""),
        )
        state, err = _unit_state("nope.service", fake)
        assert state == "not-found"
        assert err is None

    def test_failed_unit_reports_systemd_result(self) -> None:
        fake = _FakeSystemctl(
            user_show=(
                0,
                "LoadState=loaded\nActiveState=failed\nSubState=failed\nResult=exit-code\n",
                "",
            )
        )
        state, err = _unit_state("x.service", fake)
        assert state == "failed (Result=exit-code)"
        assert err is None

    def test_no_scope_queryable_is_unknown(self) -> None:
        fake = _FakeSystemctl(
            user_show=(127, "", "systemctl: not found"),
            system_show=(127, "", "systemctl: not found"),
        )
        state, err = _unit_state("x.service", fake)
        assert state is None
        assert err is not None and "systemctl" in err

    # -- scope-error vs not-found matrix (a fabricated "not-found" is worse
    # -- than an honest UNKNOWN: the scope that could know never answered) ----
    def test_scope_error_plus_not_found_is_unknown_not_fabricated(self) -> None:
        fake = _FakeSystemctl(
            user_show=(1, "", "Failed to connect to user scope bus"),
            system_show=(0, "LoadState=not-found\n", ""),
        )
        state, err = _unit_state("x.service", fake)
        assert state is None
        assert err is not None and "Failed to connect" in err

    def test_not_found_plus_scope_error_is_unknown(self) -> None:
        fake = _FakeSystemctl(
            user_show=(0, "LoadState=not-found\n", ""),
            system_show=(1, "", "system bus down"),
        )
        state, err = _unit_state("x.service", fake)
        assert state is None
        assert err is not None and "system bus down" in err

    def test_positive_find_wins_despite_other_scope_error(self) -> None:
        fake = _FakeSystemctl(
            user_show=(1, "", "user bus down"),
            system_show=(0, "LoadState=loaded\nActiveState=active\nSubState=running\n", ""),
        )
        state, err = _unit_state("x.service", fake)
        assert state == "active (running)"
        assert err is None

    def test_rc0_empty_output_is_a_scope_error_not_a_state(self) -> None:
        # rc=0 with no parseable ActiveState must never surface a "?" state
        fake = _FakeSystemctl(user_show=(0, "", ""), system_show=(0, "\n", ""))
        state, err = _unit_state("x.service", fake)
        assert state is None
        assert err is not None and "no ActiveState" in err

    def test_rc0_empty_output_plus_not_found_is_unknown(self) -> None:
        # one scope gave an empty answer (an ERROR, not an answer); the other
        # answered not-found — still UNKNOWN, never a fabricated "not-found"
        fake = _FakeSystemctl(
            user_show=(0, "", ""),
            system_show=(0, "LoadState=not-found\n", ""),
        )
        state, err = _unit_state("x.service", fake)
        assert state is None
        assert err is not None and "no ActiveState" in err


def _touch(path: Path, *, mtime: datetime, text: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    os.utime(path, (mtime.timestamp(), mtime.timestamp()))


class TestKalshiClockPopulation:
    def test_fresh_cache(self, tmp_path: Path) -> None:
        _touch(
            tmp_path / "data" / "settled_crypto_results.jsonl",
            mtime=AS_OF - timedelta(hours=3),
            text='{"contract_id": "KXBTCD-X", "result": "yes"}\n',
        )
        out = _load_kalshi_clock(tmp_path, AS_OF, _FakeSystemctl())
        assert out["age_h"] == 3.0
        assert out["error"] is None
        assert out["unit_state"] == "active (running)"

    def test_missing_cache_is_explicit_error(self, tmp_path: Path) -> None:
        out = _load_kalshi_clock(tmp_path, AS_OF, _FakeSystemctl())
        assert out["age_h"] is None
        assert out["error"] is not None
        assert "settled_crypto_results.jsonl missing" in out["error"]

    def test_empty_cache_is_explicit_error_even_when_fresh(self, tmp_path: Path) -> None:
        # a zero-byte cache with a fresh mtime is a writer that touched the
        # file but captured nothing — UNKNOWN, never a fresh-looking OK
        _touch(
            tmp_path / "data" / "settled_crypto_results.jsonl",
            mtime=AS_OF - timedelta(minutes=30),
            text="",
        )
        out = _load_kalshi_clock(tmp_path, AS_OF, _FakeSystemctl())
        assert out["age_h"] is None
        assert out["error"] == "settle cache empty"


class TestM2ClockPopulation:
    def _write_returns(self, tmp_path: Path, stem: str, n: int, start: str = "2026-07-01") -> None:
        d = datetime.strptime(start, "%Y-%m-%d")  # noqa: DTZ007 — date-only fixture
        rows = [
            json.dumps({"date": (d + timedelta(days=i)).strftime("%Y-%m-%d"), "return": 0.001})
            for i in range(n)
        ]
        p = tmp_path / "data" / "research" / "options_sleeve_returns" / f"{stem}.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("\n".join(rows) + "\n")

    def test_rows_last_date_and_max_member(self, tmp_path: Path) -> None:
        self._write_returns(tmp_path, "control_1n", 21, start="2026-06-26")  # last 2026-07-16
        self._write_returns(tmp_path, "vrp_harvest", 34)
        self._write_returns(tmp_path, "gamma_scalp", 5)
        self._write_returns(tmp_path, "benchmark_putwrite", 99)  # yardstick — excluded
        out = _load_m2_clock(tmp_path, AS_OF)
        assert out["rows"] == 21
        assert out["last_date"] == "2026-07-16"
        assert out["frozen_bdays"] > 2  # frozen: 2026-07-16 → 2026-08-01
        assert out["max_member_rows"] == 34
        assert out["max_member_stem"] == "vrp_harvest"
        assert out["error"] is None

    def test_recent_last_row_not_frozen(self, tmp_path: Path) -> None:
        self._write_returns(tmp_path, "control_1n", 31, start="2026-07-01")  # last 2026-07-31
        out = _load_m2_clock(tmp_path, AS_OF)
        assert out["last_date"] == "2026-07-31"
        assert out["frozen_bdays"] == 0  # Fri → Sat = zero business days

    def test_missing_control_is_explicit_error(self, tmp_path: Path) -> None:
        out = _load_m2_clock(tmp_path, AS_OF)
        assert out["rows"] is None
        assert "control_1n.jsonl missing" in out["error"]


class TestM4ClockPopulation:
    def _sidecar(self, n_used: int) -> str:
        return json.dumps(
            {
                "verdict": "INSUFFICIENT_N",
                "n_used": n_used,
                "n_target": 100,
                "delta": 0.008,
                "tolerance": 0.01,
            }
        )

    def test_newest_watch_sidecar_wins(self, tmp_path: Path) -> None:
        _touch(
            tmp_path / "data" / "research" / "watch_old.json",
            mtime=AS_OF - timedelta(days=2),
            text=self._sidecar(5),
        )
        _touch(
            tmp_path / "data" / "research" / "watch_new.json",
            mtime=AS_OF - timedelta(hours=1),
            text=self._sidecar(12),
        )
        out = _load_m4_clock(tmp_path, AS_OF, _FakeSystemctl())
        assert out["n_used"] == 12
        assert out["source"] == "watch_new.json"
        assert out["bound"] == 0.01
        assert out["unit_state"] == "active (running)"

    def test_falls_back_to_adr025_artifact(self, tmp_path: Path) -> None:
        _touch(
            tmp_path / "data" / "research" / "adr025_mlb_look1_latest.json",
            mtime=AS_OF - timedelta(hours=4),
            text=self._sidecar(7),
        )
        out = _load_m4_clock(tmp_path, AS_OF, _FakeSystemctl())
        assert out["n_used"] == 7
        assert out["source"] == "adr025_mlb_look1_latest.json"

    def test_corrupt_watch_falls_through_to_next_candidate(self, tmp_path: Path) -> None:
        _touch(
            tmp_path / "data" / "research" / "watch_bad.json",
            mtime=AS_OF - timedelta(minutes=5),
            text="{not json",
        )
        _touch(
            tmp_path / "data" / "research" / "watch_good.json",
            mtime=AS_OF - timedelta(hours=6),
            text=self._sidecar(9),
        )
        out = _load_m4_clock(tmp_path, AS_OF, _FakeSystemctl())
        assert out["n_used"] == 9
        assert out["source"] == "watch_good.json"

    def test_no_sidecar_is_explicit_error(self, tmp_path: Path) -> None:
        (tmp_path / "data" / "research").mkdir(parents=True)
        out = _load_m4_clock(tmp_path, AS_OF, _FakeSystemctl())
        assert out["n_used"] is None
        assert "no readable watch_*.json" in out["error"]
        assert out["sidecar_age_h"] is None

    def test_chosen_sidecar_age_recorded(self, tmp_path: Path) -> None:
        _touch(
            tmp_path / "data" / "research" / "watch_a.json",
            mtime=AS_OF - timedelta(hours=6),
            text=self._sidecar(12),
        )
        out = _load_m4_clock(tmp_path, AS_OF, _FakeSystemctl())
        assert out["sidecar_age_h"] == 6.0
        assert out["source"] == "watch_a.json"


class TestDeadProducerPopulation:
    def _history(self, tmp_path: Path, stem: str, points: list[tuple[str, int]]) -> None:
        p = tmp_path / "data" / "sleeves" / f"history_{stem}.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            "\n".join(json.dumps({"date": d, "nav_cents": nav}) for d, nav in points) + "\n"
        )

    def test_flat_nav_and_stale_trade_log_flags_dead(self, tmp_path: Path) -> None:
        self._history(
            tmp_path,
            "vrp_harvest",
            [("2026-07-20", 100_00), ("2026-07-28", 100_00), ("2026-07-30", 100_00)],
        )
        _touch(
            tmp_path / "data" / "options_trades.jsonl",
            mtime=AS_OF - timedelta(days=10),
            text="{}\n",
        )
        out = _load_dead_producer_clock(tmp_path, AS_OF)
        assert out["trades_recent"] is False
        assert out["dead"] == ["vrp_harvest"]
        assert out["n_checked"] == 1

    def test_missing_trade_log_counts_as_no_trades(self, tmp_path: Path) -> None:
        self._history(tmp_path, "vrp_harvest", [("2026-07-28", 100_00), ("2026-07-30", 100_00)])
        out = _load_dead_producer_clock(tmp_path, AS_OF)
        assert out["trades_recent"] is False
        assert out["dead"] == ["vrp_harvest"]

    def test_nav_move_in_window_not_flagged(self, tmp_path: Path) -> None:
        self._history(tmp_path, "gamma_scalp", [("2026-07-28", 100_00), ("2026-07-30", 101_00)])
        out = _load_dead_producer_clock(tmp_path, AS_OF)
        assert out["dead"] == []

    def test_single_window_point_compared_against_prewindow_baseline(self, tmp_path: Path) -> None:
        # one in-window point that DID move vs its pre-window predecessor is
        # not flat — the baseline comparison catches it.
        self._history(tmp_path, "basis", [("2026-07-20", 100_00), ("2026-07-29", 105_00)])
        out = _load_dead_producer_clock(tmp_path, AS_OF)
        assert out["dead"] == []

    def test_recent_trades_suppress_the_flag(self, tmp_path: Path) -> None:
        self._history(tmp_path, "vrp_harvest", [("2026-07-28", 100_00), ("2026-07-30", 100_00)])
        _touch(
            tmp_path / "data" / "options_trades.jsonl",
            mtime=AS_OF - timedelta(hours=2),
            text="{}\n",
        )
        out = _load_dead_producer_clock(tmp_path, AS_OF)
        assert out["trades_recent"] is True
        assert out["dead"] == []

    def test_no_histories_is_explicit_error(self, tmp_path: Path) -> None:
        (tmp_path / "data" / "sleeves").mkdir(parents=True)
        out = _load_dead_producer_clock(tmp_path, AS_OF)
        assert out["dead"] is None
        assert "no history_*.jsonl" in out["error"]

    def test_stalled_history_writer_is_flat_by_absence(self, tmp_path: Path) -> None:
        # no NAV points in the window at all = zero observed delta (the writer
        # itself stalled) — still a dead producer when nothing traded.
        self._history(tmp_path, "old_sleeve", [("2026-07-10", 100_00), ("2026-07-15", 101_00)])
        out = _load_dead_producer_clock(tmp_path, AS_OF)
        assert out["dead"] == ["old_sleeve"]

    def test_zero_row_history_is_error_note_not_dead(self, tmp_path: Path) -> None:
        # a history whose rows never parse into (date, nav) points is a
        # writer/schema defect — flagging it DEAD would fabricate a flat-NAV
        # fact. It lands in the error note; a REAL flat sleeve still flags.
        p = tmp_path / "data" / "sleeves" / "history_badsleeve.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('{"note": "no date/nav fields"}\n')
        self._history(tmp_path, "vrp_harvest", [("2026-07-28", 100_00), ("2026-07-30", 100_00)])
        out = _load_dead_producer_clock(tmp_path, AS_OF)
        assert out["trades_recent"] is False  # would have flagged sans guard
        assert out["dead"] == ["vrp_harvest"]
        assert "no parseable rows: badsleeve" in out["error"]

    def test_empty_history_file_is_error_note_not_dead(self, tmp_path: Path) -> None:
        p = tmp_path / "data" / "sleeves" / "history_hollow.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("")
        out = _load_dead_producer_clock(tmp_path, AS_OF)
        assert out["dead"] == []
        assert "no parseable rows: hollow" in out["error"]


class TestArmsDownPopulation:
    def test_counts_only_active_instances(self) -> None:
        fake = _FakeSystemctl(
            list_units=(
                0,
                "sibyl-strat@vrp.service loaded active running Sibyl strategy arm\n"
                "sibyl-strat@gamma.service loaded inactive dead Sibyl strategy arm\n",
                "",
            )
        )
        out = _load_arms_down_clock(fake)
        assert out["active"] == ["sibyl-strat@vrp.service"]
        assert out["error"] is None

    def test_transitional_states_count_as_up(self) -> None:
        # an arm stuck activating/reloading/deactivating is NOT arms-down —
        # only truly-off (inactive/failed) counts as down.
        fake = _FakeSystemctl(
            list_units=(
                0,
                "sibyl-strat@a.service loaded activating start Sibyl strategy arm\n"
                "sibyl-strat@b.service loaded reloading running Sibyl strategy arm\n"
                "sibyl-strat@c.service loaded deactivating stop Sibyl strategy arm\n"
                "sibyl-strat@d.service loaded inactive dead Sibyl strategy arm\n"
                "sibyl-strat@e.service loaded failed failed Sibyl strategy arm\n",
                "",
            )
        )
        out = _load_arms_down_clock(fake)
        assert out["active"] == [
            "sibyl-strat@a.service",
            "sibyl-strat@b.service",
            "sibyl-strat@c.service",
        ]
        assert out["error"] is None

    def test_no_instances_is_empty_list_not_error(self) -> None:
        out = _load_arms_down_clock(_FakeSystemctl(list_units=(0, "", "")))
        assert out["active"] == []
        assert out["error"] is None

    def test_systemctl_failure_is_explicit_error(self) -> None:
        out = _load_arms_down_clock(_FakeSystemctl(list_units=(127, "", "systemctl: not found")))
        assert out["active"] is None
        assert "systemctl" in out["error"]


class TestLoadReleaseClocks:
    def test_all_keys_present_even_on_empty_tree(self, tmp_path: Path) -> None:
        clocks = load_release_clocks(AS_OF, root=tmp_path, env={}, run_cmd=_FakeSystemctl())
        assert set(clocks) == {
            "kalshi",
            "m2",
            "m4",
            "look_defects",
            "dead_producers",
            "arms_down",
            "options_writer",
            "improvement_loop",
            "rv_soak",
        }
        # empty tree → every file-backed clock is an explicit error, not a crash
        assert clocks["kalshi"]["error"] is not None
        assert clocks["m2"]["error"] is not None
        assert clocks["m4"]["error"] is not None
        assert clocks["dead_producers"]["error"] is not None
        assert clocks["look_defects"] == "<not yet filed>"

    def test_look_defects_reads_ops_env(self, tmp_path: Path) -> None:
        clocks = load_release_clocks(
            AS_OF,
            root=tmp_path,
            env={"SIBYL_RELEASE_LOOK_DEFECT_PRS": "#1700 filed"},
            run_cmd=_FakeSystemctl(),
        )
        assert clocks["look_defects"] == "#1700 filed"

    def test_crashed_sub_loader_degrades_to_error_entry(
        self, tmp_path: Path, monkeypatch: Any
    ) -> None:
        def _boom(root: Path, as_of: datetime) -> dict[str, Any]:
            raise RuntimeError("m2 exploded")

        monkeypatch.setattr(incident_digest, "_load_m2_clock", _boom)
        clocks = load_release_clocks(AS_OF, root=tmp_path, env={}, run_cmd=_FakeSystemctl())
        assert "loader crashed" in clocks["m2"]["error"]
        assert "m2 exploded" in clocks["m2"]["error"]
        # the other clocks still populated
        assert "error" in clocks["kalshi"]

    def test_end_to_end_healthy_tree_builds_ok_lines(self, tmp_path: Path) -> None:
        _touch(
            tmp_path / "data" / "settled_crypto_results.jsonl",
            mtime=AS_OF - timedelta(hours=1),
            text='{"contract_id": "X", "result": "no"}\n',
        )
        p = tmp_path / "data" / "research" / "options_sleeve_returns" / "control_1n.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            "\n".join(json.dumps({"date": f"2026-07-{d:02d}", "return": 0.0}) for d in range(1, 32))
            + "\n"
        )
        _touch(
            tmp_path / "data" / "research" / "watch_a.json",
            mtime=AS_OF - timedelta(hours=2),
            text=json.dumps(
                {
                    "verdict": "INSUFFICIENT_N",
                    "n_used": 4,
                    "n_target": 100,
                    "delta": None,
                    "tolerance": 0.01,
                }
            ),
        )
        hist = tmp_path / "data" / "sleeves" / "history_vrp.jsonl"
        hist.parent.mkdir(parents=True, exist_ok=True)
        hist.write_text(
            json.dumps({"date": "2026-07-30", "nav_cents": 100_00})
            + "\n"
            + json.dumps({"date": "2026-07-31", "nav_cents": 101_00})
            + "\n"
        )
        clocks = load_release_clocks(AS_OF, root=tmp_path, env={}, run_cmd=_FakeSystemctl())
        snap = _snap(release_clocks=clocks)
        out = build_digest(snap)
        assert out is not None
        s = str(out[1])
        assert "Kalshi settle stream: OK" in s
        assert "M2 control_1n: OK — 31/30 rows, last 2026-07-31" in s
        assert "4/100 paired" in s
        assert "delta n/a" in s
        assert "Dead-producer: OK — none flagged (1 sleeve histories checked)" in s
        assert "Arms-down: OK — 0" in s


class TestOptionsWriterClock:
    """(g) 2026-08-05: the options measurement writer's verdict artifact.

    The Aug-04 class: the writer crashed nightly, systemd logged "Finished",
    and kill_recommendations.json silently stopped carrying the family. A
    writer that writes nothing counts as dead."""

    def test_ok_line(self) -> None:
        text = _clock_text(_clocks())
        assert "Options writer: OK — 11 arm verdicts, 2.0h old, 0 non-evaluable" in text

    def test_stalled_when_artifact_old(self) -> None:
        text = _clock_text(
            _clocks(
                options_writer={
                    "age_h": 30.5,
                    "non_evaluable": [],
                    "n_strategies": 11,
                    "error": None,
                }
            )
        )
        assert "Options writer: STALLED" in text and "30.5h old" in text
        assert "Options writer: OK" not in text

    def test_degraded_when_non_evaluable_arms(self) -> None:
        text = _clock_text(
            _clocks(
                options_writer={
                    "age_h": 2.0,
                    "non_evaluable": ["vrp_harvest_paper"],
                    "n_strategies": 11,
                    "error": None,
                }
            )
        )
        assert "Options writer: DEGRADED — 1 non-evaluable arm(s)" in text
        assert "vrp_harvest_paper" in text and "FALSIFIED" in text

    def test_unknown_when_missing(self) -> None:
        text = _clock_text(
            _clocks(
                options_writer={
                    "age_h": None,
                    "non_evaluable": None,
                    "n_strategies": None,
                    "error": "kill_recommendations.json missing",
                }
            )
        )
        assert "Options writer: UNKNOWN" in text and "missing" in text
        assert "Options writer: OK" not in text

    def test_unknown_when_payload_unreadable(self) -> None:
        # age known (mtime stat worked) but the JSON didn't parse: never OK.
        text = _clock_text(
            _clocks(
                options_writer={
                    "age_h": 1.0,
                    "non_evaluable": None,
                    "n_strategies": None,
                    "error": "kill_recommendations.json unreadable/unparseable",
                }
            )
        )
        assert "Options writer: UNKNOWN (verdict payload unreadable)" in text


class TestOptionsWriterLoader:
    def _write(self, tmp_path, payload: str) -> None:
        p = tmp_path / "data" / "research" / "kill_recommendations.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(payload)

    def test_loader_healthy(self, tmp_path) -> None:
        import json as _json

        from sibyl.monitoring.incident_digest import _load_options_writer_clock

        self._write(
            tmp_path,
            _json.dumps(
                {
                    "strategies": {
                        "ocaml_covered_call": {"kill_recommended": False},
                        "pyarm": {"kill_recommended": False, "non_evaluable": True},
                    }
                }
            ),
        )
        out = _load_options_writer_clock(tmp_path, AS_OF)
        assert out["error"] is None
        assert out["n_strategies"] == 2
        assert out["non_evaluable"] == ["pyarm"]
        assert isinstance(out["age_h"], float)

    def test_loader_missing_file(self, tmp_path) -> None:
        from sibyl.monitoring.incident_digest import _load_options_writer_clock

        out = _load_options_writer_clock(tmp_path, AS_OF)
        assert out["age_h"] is None and "missing" in out["error"]

    def test_loader_unparseable(self, tmp_path) -> None:
        from sibyl.monitoring.incident_digest import _load_options_writer_clock

        self._write(tmp_path, "{not json")
        out = _load_options_writer_clock(tmp_path, AS_OF)
        assert out["age_h"] is not None  # stat worked
        assert out["non_evaluable"] is None and "unreadable" in out["error"]


class TestImprovementLoopClock:
    """(h) 2026-08-05: the meta-loop's own dead-producer check — the dispatch
    chain was dark for 7 days with no watchdog line."""

    def test_ok_line(self) -> None:
        text = _clock_text(_clocks())
        assert (
            "Improvement loop: OK — dispatch-listener active; "
            "newest investigation 6.0h old; resolver ran 20.0h ago" in text
        )

    def test_dark_listener_is_attention(self) -> None:
        text = _clock_text(
            _clocks(
                improvement_loop={
                    "dispatch_state": "inactive (dead)",
                    "dispatch_error": None,
                    "ksi_newest_age_h": 6.0,
                    "ksi_error": None,
                    "resolver_age_h": 20.0,
                    "resolver_error": None,
                }
            )
        )
        assert "Improvement loop: ATTENTION" in text and "DARK" in text

    def test_resolver_never_ran_is_attention(self) -> None:
        text = _clock_text(
            _clocks(
                improvement_loop={
                    "dispatch_state": "active (running)",
                    "dispatch_error": None,
                    "ksi_newest_age_h": 6.0,
                    "ksi_error": None,
                    "resolver_age_h": None,
                    "resolver_error": "playbook_resolver_last.json missing (resolver never ran)",
                }
            )
        )
        assert "Improvement loop: ATTENTION" in text and "resolver UNKNOWN" in text

    def test_stale_resolver_is_attention(self) -> None:
        text = _clock_text(
            _clocks(
                improvement_loop={
                    "dispatch_state": "active (running)",
                    "dispatch_error": None,
                    "ksi_newest_age_h": 6.0,
                    "ksi_error": None,
                    "resolver_age_h": 80.0,
                    "resolver_error": None,
                }
            )
        )
        assert "Improvement loop: ATTENTION" in text and "resolver STALE" in text

    def test_quiet_investigator_is_a_fact_not_an_alarm(self) -> None:
        # No packets (no critical trips) must not flip the verdict by itself.
        text = _clock_text(
            _clocks(
                improvement_loop={
                    "dispatch_state": "active (running)",
                    "dispatch_error": None,
                    "ksi_newest_age_h": None,
                    "ksi_error": "no packets under data/kill_switch_investigations",
                    "resolver_age_h": 20.0,
                    "resolver_error": None,
                }
            )
        )
        assert "Improvement loop: OK" in text and "no packets" in text


class TestImprovementLoopLoader:
    def test_loader_reads_sidecar_and_packets(self, tmp_path) -> None:
        from sibyl.monitoring.incident_digest import _load_improvement_loop_clock

        art = tmp_path / "data" / "kill_switch_investigations"
        art.mkdir(parents=True)
        (art / "101.json").write_text("{}")
        side = tmp_path / "data" / "research" / "playbook_resolver_last.json"
        side.parent.mkdir(parents=True)
        side.write_text(json.dumps({"status": "ok", "resolved_succeeded": 1, "resolved_failed": 0}))

        def fake_run(cmd):
            return (
                0,
                "LoadState=loaded\nActiveState=active\nSubState=running\nResult=success\n",
                "",
            )

        out = _load_improvement_loop_clock(tmp_path, AS_OF, fake_run)
        assert out["dispatch_state"] is not None
        assert isinstance(out["ksi_newest_age_h"], float)
        assert isinstance(out["resolver_age_h"], float)

    def test_loader_empty_tree_reports_explicit_absence(self, tmp_path) -> None:
        from sibyl.monitoring.incident_digest import _load_improvement_loop_clock

        def fake_run(cmd):
            return (1, "", "systemctl unavailable")

        out = _load_improvement_loop_clock(tmp_path, AS_OF, fake_run)
        assert out["ksi_error"] is not None
        assert "missing" in out["resolver_error"]


class TestPanelClockHardening:
    """2026-08-05 panel findings: the paths where broken could render OK."""

    def test_empty_strategies_map_is_unknown_not_ok(self, tmp_path) -> None:
        from sibyl.monitoring.incident_digest import _load_options_writer_clock

        p = tmp_path / "data" / "research" / "kill_recommendations.json"
        p.parent.mkdir(parents=True)
        p.write_text(json.dumps({"strategies": {}}))
        out = _load_options_writer_clock(tmp_path, AS_OF)
        assert out["non_evaluable"] is None and "no strategies map" in out["error"]
        text = _clock_text(_clocks(options_writer=out))
        assert "Options writer: UNKNOWN" in text and "Options writer: OK" not in text

    def test_stalled_with_non_evaluable_shows_both(self) -> None:
        text = _clock_text(
            _clocks(
                options_writer={
                    "age_h": 30.0,
                    "non_evaluable": ["vrp_harvest_paper"],
                    "n_strategies": 11,
                    "error": None,
                }
            )
        )
        assert "Options writer: STALLED + DEGRADED (vrp_harvest_paper)" in text

    def test_degraded_sidecar_status_is_attention(self, tmp_path) -> None:
        from sibyl.monitoring.incident_digest import _load_improvement_loop_clock

        side = tmp_path / "data" / "research" / "playbook_resolver_last.json"
        side.parent.mkdir(parents=True)
        side.write_text(json.dumps({"status": "degraded", "gh_failures": 3}))

        def fake_run(cmd):
            return (
                0,
                "LoadState=loaded\nActiveState=active\nSubState=running\nResult=success\n",
                "",
            )

        out = _load_improvement_loop_clock(tmp_path, AS_OF, fake_run)
        assert out["resolver_age_h"] is None and "status=degraded" in out["resolver_error"]
        text = _clock_text(_clocks(improvement_loop=out))
        assert "Improvement loop: ATTENTION" in text

    def test_unparseable_sidecar_is_attention(self, tmp_path) -> None:
        from sibyl.monitoring.incident_digest import _load_improvement_loop_clock

        side = tmp_path / "data" / "research" / "playbook_resolver_last.json"
        side.parent.mkdir(parents=True)
        side.write_text("{nope")

        def fake_run(cmd):
            return (
                0,
                "LoadState=loaded\nActiveState=active\nSubState=running\nResult=success\n",
                "",
            )

        out = _load_improvement_loop_clock(tmp_path, AS_OF, fake_run)
        assert "unparseable" in out["resolver_error"]

    def test_healthy_line_carries_resolved_counts(self) -> None:
        text = _clock_text(
            _clocks(
                improvement_loop={
                    "dispatch_state": "active (running)",
                    "dispatch_error": None,
                    "ksi_newest_age_h": 6.0,
                    "ksi_error": None,
                    "resolver_age_h": 20.0,
                    "resolver_error": None,
                    "resolver_succeeded": 2,
                    "resolver_failed": 1,
                }
            )
        )
        assert "resolver ran 20.0h ago (2✓/1✗)" in text


class TestRvSoakClock:
    """(i) 2026-08-05, panel-hardened: the status token is a WORST-CONDITION
    ladder — n>0 with a dead taker/frozen scorer must never render OK."""

    def _rv(self, **kw):
        base = {
            "n": 12,
            "verdict": "CONTINUE",
            "taker_age_h": 0.3,
            "scorer_age_h": 2.0,
            "error": None,
        }
        base.update(kw)
        return base

    def test_zero_accrual_with_live_taker_is_attention(self) -> None:
        text = _clock_text(_clocks(rv_soak=self._rv(n=0)))
        assert "RV soak: ATTENTION" in text
        assert "n=0 accrued — gates pass nothing (operator calibration pending)" in text

    def test_accruing_soak_with_live_taker_and_scorer_is_ok(self) -> None:
        text = _clock_text(_clocks(rv_soak=self._rv()))
        assert "RV soak: OK — n=12 accrued, taker alive (0.3h)" in text

    def test_accrual_with_dead_taker_is_attention_not_ok(self) -> None:
        # THE panel case: accrual from last week + dead taker rendered OK.
        text = _clock_text(_clocks(rv_soak=self._rv(taker_age_h=9.0)))
        assert "RV soak: ATTENTION" in text and "taker STALLED (9.0h" in text
        assert "RV soak: OK" not in text

    def test_missing_events_file_is_attention_not_ok(self) -> None:
        text = _clock_text(_clocks(rv_soak=self._rv(taker_age_h=None)))
        assert "RV soak: ATTENTION" in text and "taker liveness unknown" in text

    def test_frozen_scorer_is_attention_even_with_positive_n(self) -> None:
        # Panel: scorer dies, taker keeps appending — n freezes at a healthy
        # value; the exact stall this clock exists to surface, one component over.
        text = _clock_text(_clocks(rv_soak=self._rv(scorer_age_h=50.0)))
        assert "RV soak: ATTENTION" in text and "scorer frozen (50.0h" in text

    def test_adverse_verdict_is_attention(self) -> None:
        text = _clock_text(_clocks(rv_soak=self._rv(verdict="STOP")))
        assert "RV soak: ATTENTION" in text and "verdict STOP" in text

    def test_missing_state_is_unknown(self) -> None:
        text = _clock_text(
            _clocks(
                rv_soak={
                    "n": None,
                    "verdict": None,
                    "taker_age_h": None,
                    "scorer_age_h": None,
                    "error": "crypto_rv_soak_score_state.json missing",
                }
            )
        )
        assert "RV soak: UNKNOWN" in text and "missing" in text

    def test_loader_reads_state_events_and_scorer_age(self, tmp_path) -> None:
        from sibyl.monitoring.incident_digest import _load_rv_soak_clock

        state = tmp_path / "data" / "research" / "crypto_rv_soak_score_state.json"
        state.parent.mkdir(parents=True)
        state.write_text(json.dumps({"verdict": "CONTINUE", "n": 0}))
        (tmp_path / "data" / "research" / "crypto_rv_soak_events.jsonl").write_text("x\n")
        out = _load_rv_soak_clock(tmp_path, AS_OF)
        assert out["n"] == 0 and out["verdict"] == "CONTINUE"
        assert isinstance(out["taker_age_h"], float)
        assert isinstance(out["scorer_age_h"], float)

    def test_loader_rejects_bool_negative_and_coerces_string_n(self, tmp_path) -> None:
        from sibyl.monitoring.incident_digest import _load_rv_soak_clock

        state = tmp_path / "data" / "research" / "crypto_rv_soak_score_state.json"
        state.parent.mkdir(parents=True)
        for raw, expect in ((True, None), (-5, None), ("0", 0), (3.7, 3)):
            state.write_text(json.dumps({"verdict": "CONTINUE", "n": raw}))
            out = _load_rv_soak_clock(tmp_path, AS_OF)
            assert out["n"] == expect, (raw, out["n"])

    def test_loader_non_dict_state_is_error(self, tmp_path) -> None:
        from sibyl.monitoring.incident_digest import _load_rv_soak_clock

        state = tmp_path / "data" / "research" / "crypto_rv_soak_score_state.json"
        state.parent.mkdir(parents=True)
        state.write_text(json.dumps([1, 2, 3]))
        out = _load_rv_soak_clock(tmp_path, AS_OF)
        assert out["n"] is None and "not a JSON object" in out["error"]

    def test_loader_missing_state_reports_error(self, tmp_path) -> None:
        from sibyl.monitoring.incident_digest import _load_rv_soak_clock

        out = _load_rv_soak_clock(tmp_path, AS_OF)
        assert out["n"] is None and "missing" in out["error"]
