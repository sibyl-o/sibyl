"""The injectable brief: bounded, stable, stamped.

Three promises, each pinned: it never exceeds the cap (and says what it cut), a
re-observation with no value change leaves the content hash alone while any
value change moves it, and an unmeasurable section renders as UNMEASURABLE
rather than as an empty table that reads like a clean pass.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sibyl.doctor.probe import Finding, Severity
from sibyl.doctor.state_brief import (
    BRIEF_CAP_BYTES,
    RANK_DROP_FIRST,
    RANK_KEEP,
    SECTION_BUDGET_BYTES,
    SectionText,
    _fit,
    db_locality,
    drop_stamps,
    omitted_digest,
    parse_stamp,
    render_brief,
    section_text,
    short_iso,
    short_systemd_ts,
)
from unit.doctor.test_state import (
    ENV_FILE,
    NOW,
    PROC,
    FakeDb,
    build,
    environ,
    running,
    timer,
    unit,
)

MEASURED_AT = "2026-09-10T12:00:00+00:00"


def brief_for(probe, **kw) -> str:
    return render_brief(probe.run(), host="testhost", measured_at=MEASURED_AT, **kw)


def nbytes(text: str) -> int:
    return len(text.encode("utf-8"))


def fleet(n_services: int, n_timers: int) -> tuple[list[dict], list[dict]]:
    system = [running(f"sibyl-svc-{i:03d}.service", 100 + i) for i in range(n_services)]
    user = [timer(f"sibyl-timer-{i:03d}.timer") for i in range(n_timers)]
    return system, user


# ---------------------------------------------------------------------------
# Shape
# ---------------------------------------------------------------------------


class TestShape:
    def test_header_sections_and_sha_footer(self):
        probe, _, _ = build(system=[running("sibyl-a.service", 7)])
        text = brief_for(probe)
        lines = text.rstrip("\n").splitlines()
        assert lines[0].startswith("LIVE STATE host=testhost measured=2026-09-10T12:00:00+00:00 ")
        assert [ln.split()[1] for ln in lines if ln.startswith("## ")] == [
            "flags",
            "units",
            "registry",
            "ledger",
            "calendar",
        ]
        assert lines[-1].startswith("sha256=") and len(lines[-1]) == len("sha256=") + 64
        assert text.endswith("\n")

    def test_every_section_header_carries_its_own_observation_stamp(self):
        probe, _, _ = build()
        for line in brief_for(probe).splitlines():
            if line.startswith("## "):
                assert " observed=2026-09-10T12:00:00" in line, line

    def test_domains_are_sorted_and_flags_are_ordered_by_interestingness(self):
        """R2. Flags are NOT alphabetical: the order IS the truncation policy.

        `file=unset` first (the claim-1 case), then fewest carrying units, then
        name — so a squeeze keeps the odd flags and drops the uniform tail.
        """
        files = {
            ENV_FILE: "SIBYL_Z=1\nSIBYL_A=1\nSIBYL_M=1\n",
            f"{PROC}/7/environ": environ("SIBYL_M=1", "SIBYL_ONLY_IN_UNIT=1"),
        }
        probe, _, _ = build(system=[running("sibyl-a.service", 7)], files=files)
        text = brief_for(probe)
        flag_lines = [ln.split()[0] for ln in text.splitlines() if ln.startswith("SIBYL_")]
        assert flag_lines == ["SIBYL_ONLY_IN_UNIT", "SIBYL_A", "SIBYL_Z", "SIBYL_M"]
        domain_lines = [
            ln.split()[0] for ln in text.splitlines() if ln.split(" ", 1)[-1].startswith("rows=")
        ]
        assert domain_lines == sorted(domain_lines)

    def test_flag_line_shows_presence_and_source_never_value(self):
        files = {
            ENV_FILE: "SIBYL_A=hunter2\n",
            f"{PROC}/7/environ": environ("SIBYL_A=hunter2", "SIBYL_UNIT_ONLY=1"),
        }
        probe, _, _ = build(system=[running("sibyl-a.service", 7)], files=files)
        text = brief_for(probe)
        assert "SIBYL_A file=set units=1/1{sibyl-a[system]}" in text
        assert "SIBYL_UNIT_ONLY file=unset units=1/1{sibyl-a[system]}" in text
        assert "hunter2" not in text

    def test_a_secret_named_flag_never_reaches_the_brief(self):
        """R3. The brief goes to external providers; `--json` stays local."""
        files = {ENV_FILE: "SIBYL_DASHBOARD_TOKEN=x\nSIBYL_RISK_OVERRIDE=1\n"}
        probe, _, _ = build(files=files)
        text = brief_for(probe)
        assert "SIBYL_DASHBOARD_TOKEN" not in text
        assert "SIBYL_RISK_OVERRIDE file=set" in text
        assert "secret_named_omitted=1" in text
        # ...but the probe still carries it, for the local operator view.
        assert "SIBYL_DASHBOARD_TOKEN" in probe.run()[0].measured["flags"]

    def test_unmeasurable_section_renders_as_unmeasurable_not_empty(self):
        probe, _, _ = build(absent=True)
        text = brief_for(probe)
        units_block = text.split("## units")[1].split("## registry")[0]
        assert "ERROR" in units_block
        # R9: the classified token, not the raw stderr the section captured.
        assert "UNMEASURABLE system: not_found" in units_block
        assert "UNMEASURABLE user: not_found" in units_block
        assert "PATH" not in units_block

    def test_a_non_pg_registry_carries_its_locality_caveat_in_the_brief(self):
        """R11. The caveat lived only in `inferred`, which the brief never
        carries — so a Mac run injected production=None for 8 domains under OK."""
        from unit.doctor.test_state import FakeRegistry

        probe, _, _ = build(registry=FakeRegistry(backend="json"))
        registry_block = brief_for(probe).split("## registry")[1].split("## ledger")[0]
        assert "CAVEAT backend=json: THIS process's registry on testhost" in registry_block

    def test_the_caveated_registry_still_lists_every_domain(self):
        """A1, the round-2 blocker. The `registry` budget was retuned against a
        gmk `backend=pg` run, where the CAVEAT line does not render at all — so
        on every non-pg read (every Mac read, and gmk itself when `_backend` is
        unreadable) the section was 20 bytes short and `_fit` dropped `weather`,
        the last domain alphabetically. "Omitted or absent?" is the exact
        ambiguity the ranking exists to end, reintroduced by a live-run fix.
        """
        from sibyl.doctor.probes.state import DOMAINS
        from unit.doctor.test_state import FakeRegistry, entry

        # A json registry that RESOLVES a model per domain — the Mac case. Rows
        # naming a model are ~34 bytes against ~17 for `production=None`, which
        # is what makes the caveat's 100 bytes the difference between eight
        # domains and seven.
        registry = FakeRegistry(
            backend="json",
            production={d: entry(f"{d}_v7_20260910", 7) for d in DOMAINS},
        )
        probe, _, _ = build(registry=registry)
        registry_block = brief_for(probe).split("## registry")[1].split("## ledger")[0]
        assert "CAVEAT backend=json" in registry_block
        for domain in DOMAINS:
            assert f"\n{domain} production={domain}_v7_20260910 v7" in registry_block, domain
        assert "[truncated" not in registry_block

    def test_no_caveat_anywhere_names_a_machine_the_read_is_not_on(self):
        """A2. `db_locality` was corrected off "NOT gmk" by a live run — the
        probe WAS on gmk, where 127.0.0.1:5432 IS production — and the registry
        sibling kept saying it. It is reachable on gmk: `backend` falls back to
        "unknown" whenever `_backend` cannot be read.
        """
        from unit.doctor.test_state import FakeRegistry

        class NoBackend(FakeRegistry):
            def __init__(self) -> None:
                super().__init__()
                del self._backend

        for registry in (FakeRegistry(backend="json"), NoBackend()):
            probe, _, _ = build(
                registry=registry, db=FakeDb(identity=("localhost", 5433, "sibyl_test"))
            )
            text = brief_for(probe)
            assert "CAVEAT backend=" in text
            assert "gmk" not in text, "no caveat may name a machine the read is NOT on"
            assert "testhost" in text

    def test_a_pg_registry_carries_no_caveat(self):
        probe, _, _ = build()
        registry_block = brief_for(probe).split("## registry")[1].split("## ledger")[0]
        assert "CAVEAT" not in registry_block

    def test_a_loopback_database_is_marked_with_the_host_it_is_local_to(self):
        """R11. `db=localhost:5433/sibyl_test` reads exactly like a gmk read.

        The caveat NAMES the host rather than saying "NOT gmk": the first live
        run of this probe was ON gmk, where 127.0.0.1:5432 IS production, and a
        blanket "NOT gmk" would have stamped a false claim onto every ledger
        line — the failure mode the whole probe exists to prevent.
        """
        db = FakeDb(identity=("localhost", 5433, "sibyl_test"))
        probe, _, _ = build(db=db)
        text = brief_for(probe)
        caveat = " (loopback: the DB on testhost, NOT another machine's)"
        assert f"db=localhost:5433/sibyl_test{caveat}" in text
        assert text.count(caveat) == 2, "ledger AND the nfl calendar line"

    def test_a_remote_database_is_not_marked(self):
        probe, _, _ = build()
        assert "loopback" not in brief_for(probe)

    @pytest.mark.parametrize(
        "identity,kind",
        [
            ("localhost:5433/sibyl_test", "loopback"),
            ("127.0.0.1:5432/sibyl", "loopback"),
            # A10. Split on the FIRST colon, `::1:5432/sibyl` yielded "" — which
            # matches no host in the table, so IPv6 loopback silently never got
            # a caveat at all.
            ("::1:5432/sibyl", "loopback"),
            ("[::1]:5432/sibyl", "loopback"),
            ("0:0:0:0:0:0:0:1:5432/sibyl", "loopback"),
            # A unix socket handle is as local as it gets; the old split returned
            # the directory root and matched nothing.
            ("/var/run/postgresql:5432/sibyl", "unix socket"),
            # `DB_HOST=sibyl-db-1` is gmk's own docker service name and a
            # plausible Mac setting: a compose service name is not a hostname the
            # wider network resolves, so a count read through it is local.
            ("sibyl-db-1:5432/sibyl", "container"),
        ],
    )
    def test_every_host_local_db_identity_gets_the_caveat(self, identity, kind):
        expected = f" ({kind}: the DB on testhost, NOT another machine's)"
        assert db_locality(identity, "testhost") == expected

    @pytest.mark.parametrize(
        "identity",
        ["gmk:5432/sibyl", "db.example:5432/sibyl", "10.0.0.5:5432/sibyl", "", "?"],
    )
    def test_a_non_local_db_identity_gets_no_caveat(self, identity):
        assert db_locality(identity, "testhost") == ""

    def test_calendar_lines_name_the_retrain_timers(self):
        probe, _, _ = build(
            system=[timer("sibyl-retrain-equities.timer")],
            user=[timer("sibyl-retrain-dl-experts.timer", active=False)],
        )
        text = brief_for(probe)
        assert (
            "timer sibyl-retrain-equities.timer[system] enabled active/waiting "
            "next=2026-09-12 12:00 EDT last=2026-09-05 12:08 EDT"
        ) in text
        assert (
            "timer sibyl-retrain-dl-experts.timer[user] disabled inactive/dead next=- last=-"
            in text
        )
        assert "fomc next=2026-09-16T18:00Z" in text
        assert "civil america_chicago=2026-09-10 america_new_york=2026-09-10 utc=2026-09-10" in text

    def test_ledger_line_splits_quarantined_and_the_two_settlement_clocks(self):
        """R4. `open` counted quarantined rows forever, and one `newest_settled`
        let the reconciler's back-fills stand in for a dead live sweep."""
        from unit.doctor.test_state import ledger_row

        db = FakeDb(
            ledger_rows=[
                ledger_row(
                    "crypto",
                    100,
                    60,
                    active_open=10,
                    quarantined=30,
                    newest_settled_live=datetime(2026, 8, 1, tzinfo=UTC),
                    newest_settled_reconciler=datetime(2026, 9, 10, tzinfo=UTC),
                )
            ]
        )
        probe, _, _ = build(db=db)
        text = brief_for(probe)
        assert (
            "crypto rows=100 settled=60 open=10 quar=30 oldest_open=- newest_pred=- "
            "live_settle=2026-08-01T00:00Z recon_settle=2026-09-10T00:00Z"
        ) in text
        assert "nfl rows=0 settled=0 open=0 quar=0" in text

    def test_calendar_carries_the_schedule_stamp_beside_the_future_count(self):
        """R15. `future_games=0` alone cannot tell an offseason from a schedule
        table nobody has re-ingested."""
        db = FakeDb(
            nfl_future={
                "db_now": NOW,
                "future_games": 0,
                "next_kickoff": None,
                "max_kickoff": datetime(2026, 2, 8, tzinfo=UTC),
                "schedule_ingested_at": datetime(2026, 6, 1, tzinfo=UTC),
            }
        )
        probe, _, _ = build(db=db)
        assert (
            "nfl schedule max_kickoff=2026-02-08T00:00Z ingested=2026-06-01T00:00Z "
            "league_filtered=false"
        ) in brief_for(probe)

    def test_a_timer_is_unknown_in_an_unreadable_scope_never_absent(self):
        """R15. "ABSENT in both scopes" was printed when one scope never
        answered — absent and unknown are different claims, and only one of them
        is evidence that a retrain is not scheduled."""
        probe, _, _ = build(
            system=[timer("sibyl-retrain-equities.timer")],
            fail_scopes=frozenset({"user"}),
        )
        text = brief_for(probe)
        assert "timer sibyl-retrain-dl-experts.timer ABSENT in system, unknown in user" in text
        assert "ABSENT in both scopes" not in text


# ---------------------------------------------------------------------------
# Cap
# ---------------------------------------------------------------------------


class TestCap:
    def test_never_exceeds_the_cap_and_says_what_it_cut(self):
        system, user = fleet(120, 200)
        probe, _, _ = build(system=system, user=user)
        text = brief_for(probe)
        assert nbytes(text) <= BRIEF_CAP_BYTES
        assert "[truncated: " in text and "more units not shown (omitted sha256[:16]=" in text
        # Count is honest: shown + dropped == units the section had.
        units_block = text.split("## units")[1].split("## registry")[0]
        shown = sum(1 for ln in units_block.splitlines() if ln.startswith(("running ", "timer ")))
        dropped = int(units_block.split("[truncated: ")[1].split(" ")[0])
        assert shown + dropped == 120 + 200
        assert text.rstrip().splitlines()[-1].startswith("sha256=")

    def test_running_and_failed_units_survive_truncation_over_waiting_timers(self):
        """R2. The cut was a prefix cut: on gmk it showed 32 of 39 running
        services and hid every `sibyl-settle-*` — the settle-path liveness this
        probe exists to make quotable. A session could not tell omitted from
        absent. Rank 0 (FAILED, running) survives; waiting timers go first.

        39 running / 199 active timers / 200 both-scope twins is gmk's own shape
        on 2026-09-10, and the first live run is what caught the budget being 3
        running services too small.
        """
        system, user = fleet(39, 300)
        system.append(unit("sibyl-broken.service", active="failed", sub="failed"))
        probe, _, _ = build(system=system, user=user)
        units_block = brief_for(probe).split("## units")[1].split("## registry")[0]
        assert units_block.count("\nrunning sibyl-svc-") == 39, "every running service"
        assert "FAILED sibyl-broken.service[system]" in units_block
        assert "[truncated: " in units_block
        shown_timers = units_block.count("\ntimer sibyl-timer-")
        assert 0 < shown_timers < 300, "timers are what gets cut"

    def test_odd_flags_survive_truncation_over_uniform_ones(self):
        """R2. An alphabetical prefix cut kept `SIBYL_AAA...` and dropped the one
        flag that was carried by a unit and absent from the env file."""
        uniform = "".join(f"SIBYL_AAA_{i:03d}=1\n" for i in range(120))
        files = {
            ENV_FILE: uniform,
            f"{PROC}/7/environ": environ(
                "SIBYL_ZZZ_ODD_ONE=1", *[f"SIBYL_AAA_{i:03d}=1" for i in range(120)]
            ),
        }
        probe, _, _ = build(system=[running("sibyl-a.service", 7)], files=files)
        flags_block = brief_for(probe).split("## flags")[1].split("## units")[0]
        assert "SIBYL_ZZZ_ODD_ONE file=unset" in flags_block
        assert "[truncated: " in flags_block
        assert flags_block.count("SIBYL_AAA_") < 120

    def test_a_truncation_notice_carries_a_digest_of_what_it_omitted(self):
        """R2/OpenAI. Without it the footer hash is blind below the cut: a unit
        that failed in the omitted tail would leave the brief byte-identical."""
        system, user = fleet(60, 300)
        probe_a, _, _ = build(system=system, user=user)
        changed = [*user[:-1], timer("sibyl-timer-299.timer", unit_file_state="disabled")]
        probe_b, _, _ = build(system=system, user=changed)
        text_a, text_b = brief_for(probe_a), brief_for(probe_b)
        assert "sibyl-timer-299" not in text_a, "the changed unit is inside the omitted tail"
        assert parse_stamp(text_a)[1] != parse_stamp(text_b)[1]

    def test_fit_continues_past_an_oversized_line(self):
        """`_fit` used to `break` on the first line too big for the remaining
        budget, blanking everything after it."""
        probe, _, _ = build(
            system=[running("sibyl-a.service", 1)],
            files={ENV_FILE: "SIBYL_" + "X" * 1500 + "=1\nSIBYL_SHORT=1\n"},
        )
        flags_block = brief_for(probe).split("## flags")[1].split("## units")[0]
        assert "SIBYL_SHORT file=set" in flags_block
        assert "X" * 1500 not in flags_block

    def test_skipping_an_oversized_line_never_buys_a_lower_ranked_one(self):
        """A3. `continue` past an oversized line leaked across the RANK boundary:
        a running-service line that did not fit left room a waiting timer then
        took, so the squeeze bought a rank-1 line at a rank-0 line's expense —
        the exact inversion the ranking exists to prevent. (Round 1 `break`-ed,
        which was safe here and broken elsewhere; this delta introduced it.)
        """
        section = SectionText("units", "t", "OK", unit_noun="unit")
        section.add("running " + "x" * 400, RANK_KEEP)
        section.add("timer-small", RANK_DROP_FIRST)
        kept = _fit(section, 300)
        assert "timer-small" not in kept
        assert kept == [
            "[truncated: 2 more units not shown "
            f"(omitted sha256[:16]={omitted_digest(section.lines)[:16]}); "
            "full table in --json]"
        ]

    def test_a_starved_rank_still_keeps_the_rest_of_its_own_rank(self):
        """The bound is per-RANK, not "stop at the first miss": a 400-byte
        running service that does not fit must not evict the ones that do."""
        section = SectionText("units", "t", "OK", unit_noun="unit")
        section.add("running " + "x" * 400, RANK_KEEP)
        section.add("running sibyl-small", RANK_KEEP)
        kept = _fit(section, 300)
        assert kept[0] == "running sibyl-small"
        assert kept[1].startswith("[truncated: 1 more unit not shown")

    def test_the_budget_table_is_static_and_a_fleet_that_outgrows_it_says_so(self):
        """A4/A11. The commit that set these numbers called them "sized from the
        measured fleet"; nothing computes them at render time. They are ONE
        fleet's hand calibration, so the property that actually holds is not
        "every running service always fits" — it is "when one does not, the
        notice names the count and digests what it dropped".
        """
        import inspect

        from sibyl.doctor import state_brief as module

        head = inspect.getsource(module).split("SECTION_BUDGET_BYTES: Mapping")[0]
        assert "STATIC, hand-calibrated" in head
        assert "SIZED AGAINST THE LIVE FLEET" not in head
        assert "derived from the measured requirement" not in head

        system, user = fleet(200, 0)
        probe, _, _ = build(system=system, user=user)
        units_block = brief_for(probe).split("## units")[1].split("## registry")[0]
        shown = units_block.count("\nrunning sibyl-svc-")
        assert 0 < shown < 200, "past the calibration point rank-0 lines DO get cut"
        assert "omitted sha256[:16]=" in units_block
        dropped = int(units_block.split("[truncated: ")[1].split(" ")[0])
        assert shown + dropped == 200

    def test_the_global_guard_drops_timers_before_the_calendar(self):
        """R2. The guard popped from the END of the document, so CALENDAR — the
        section that dates every other number — was the first thing cut."""
        system, user = fleet(10, 40)
        probe, _, _ = build(system=system, user=user)
        text = brief_for(probe, budgets=None, cap=3000)
        assert "[brief truncated: " in text
        assert "## calendar" in text
        assert "civil " in text and "fomc next=" in text
        assert text.count("\ntimer sibyl-timer-") < 40

    def test_section_budget_bounds_its_block(self):
        system, user = fleet(120, 200)
        probe, _, _ = build(system=system, user=user)
        text = brief_for(probe)
        units_block = "## units" + text.split("## units")[1].split("## registry")[0]
        assert nbytes(units_block) <= SECTION_BUDGET_BYTES["units"]

    def test_small_fleet_is_not_truncated(self):
        probe, _, _ = build(system=[running("sibyl-a.service", 1)], user=[timer("sibyl-t.timer")])
        assert "[truncated" not in brief_for(probe)

    def test_two_hundred_both_scope_twins_do_not_blank_the_units_section(self):
        """gmk 2026-09-10: 200 unit files exist in both scopes. Rendered as one
        line of names that alone exceeded the budget, the section showed NOTHING
        but a truncation notice — the count is the fact, the names are in --json."""
        twins = [running(f"sibyl-twin-{i:03d}.service", 1000 + i) for i in range(200)]
        system = [*twins, running("sibyl-only.service", 5)]
        user = [unit(t["name"], unit_file_state="disabled") for t in twins]
        probe, _, _ = build(system=system, user=user)
        text = brief_for(probe)
        units_block = text.split("## units")[1].split("## registry")[0]
        (both_line,) = [ln for ln in units_block.splitlines() if ln.startswith("both-scopes: ")]
        assert both_line.startswith("both-scopes: 200 (sibyl-twin-000.service, ")
        assert both_line.endswith(", +195 more)")
        assert nbytes(both_line) < 200
        assert "running sibyl-only[system]" in units_block
        assert "services not running: 200 (disabled/inactive=200)" in units_block

    def test_summary_lines_survive_truncation_and_the_count_is_exact(self):
        system, user = fleet(120, 200)
        system.append({**running("sibyl-dead.service", 0), "active": "inactive", "sub": "dead"})
        probe, _, _ = build(system=system, user=user)
        text = brief_for(probe)
        units_block = text.split("## units")[1].split("## registry")[0]
        assert "services not running: 1 (enabled/inactive=1)" in units_block
        shown = sum(1 for ln in units_block.splitlines() if ln.startswith(("running ", "timer ")))
        dropped = int(units_block.split("[truncated: ")[1].split(" ")[0])
        assert shown + dropped == 320

    def test_calendar_with_four_timer_rows_is_not_truncated(self):
        """gmk 2026-09-10: both retrain timers exist in both scopes (4 rows) and
        the 700-byte budget cut the fourth — the one that carried the next fire."""
        from datetime import UTC as _UTC

        from unit.doctor.test_state import FakeDb

        kickoff = datetime(2026, 9, 11, 0, 35, tzinfo=_UTC)
        db = FakeDb(
            nfl_future={"db_now": NOW, "future_games": 271, "next_kickoff": kickoff},
            nfl_next={"game_id": "2026_01_SF_LA", "season": 2026, "week": 1, "kickoff": kickoff},
        )
        probe, _, _ = build(
            system=[
                timer("sibyl-retrain-equities.timer"),
                timer("sibyl-retrain-dl-experts.timer", active=False),
            ],
            user=[
                timer("sibyl-retrain-equities.timer", active=False),
                timer("sibyl-retrain-dl-experts.timer", active=False),
            ],
            db=db,
        )
        text = brief_for(probe)
        calendar_block = text.split("## calendar")[1]
        assert "[truncated" not in calendar_block
        assert calendar_block.count("\ntimer sibyl-retrain-") == 4

    def test_global_guard_engages_on_a_tiny_cap(self):
        probe, _, _ = build(system=[running("sibyl-a.service", 1)])
        text = brief_for(probe, cap=700)
        assert nbytes(text) <= 700
        assert "[brief truncated: " in text
        assert text.rstrip().splitlines()[-1].startswith("sha256=")

    def test_no_budgets_renders_every_unit(self):
        system, user = fleet(120, 200)
        probe, _, _ = build(system=system, user=user)
        text = brief_for(probe, budgets=None, cap=10**6)
        assert "[truncated" not in text
        assert text.count("\nrunning sibyl-svc-") == 120
        assert text.count("\ntimer sibyl-timer-") == 200


# ---------------------------------------------------------------------------
# The cross-tree golden pin
# ---------------------------------------------------------------------------


GOLDEN_DIR = Path(__file__).resolve().parents[3] / "tools" / "mcp-expert-panel" / "testdata"
GOLDEN_JSON = GOLDEN_DIR / "state_brief_golden.json"
GOLDEN_TXT = GOLDEN_DIR / "state_brief_golden.txt"

#: The bridge's copy of the hash contract, re-implemented here from its shown
#: bytes only — which is all the bridge has. Kept deliberately duplicated rather
#: than imported: `tools/mcp-expert-panel/server.py` must not import sibyl (and
#: cannot be imported here — the repo venv carries no `mcp`), so the ONLY thing
#: that can bind the two implementations is a shared artifact both assert on.
_HEADER_STAMPS = ("measured=",)
_SECTION_STAMPS = ("observed=", "db_now=", "now_utc=")


def golden_findings() -> list[Finding]:
    payload = json.loads(GOLDEN_JSON.read_text())
    return [
        Finding(
            probe=f["probe"],
            severity=Severity[f["severity"]],
            headline=f["headline"],
            measured=f["measured"],
        )
        for f in payload
    ]


class TestGoldenPin:
    """The renderer-side half of the (b) ruling: KEEP the bridge's digest
    recomputation, and put a red test in the tree that would BREAK it.

    The bridge validates every brief by recomputing the content hash from the
    shown bytes. That check is the only one binding CONTENT rather than shape —
    a model can re-emit a brief with the middle 3 KB of unit lines dropped "to
    save tokens" and every structural check still passes. But nothing spanned
    CHANGE time: `testdata/state_brief_body.txt` is a static capture in the
    bridge tree, so a renderer change leaves that tree green while every live
    brief goes INVALID.

    Not silently, to be exact (A15, correcting the coordinator's own prompt):
    `_state_note` stamps `**State:** INVALID (content hash does not match the
    footer)` into EVERY panel response, so drift is loud in every transcript.
    It is just never loud at the moment someone changes the renderer — which is
    what these two tests, one in each tree over one artifact, are for.
    """

    def test_the_renderer_reproduces_the_checked_in_golden_brief_byte_for_byte(self):
        assert (
            render_brief(
                golden_findings(), host="goldenhost", measured_at="2026-09-10T12:00:00+00:00"
            )
            == GOLDEN_TXT.read_text()
        )

    def test_every_hashed_line_is_derivable_from_the_shown_bytes(self):
        """O2. The bridge cannot call `header_line()`; it re-derives the hashed
        form by filtering stamp tokens out of the line it was shown. So the two
        have to agree on the tokens AND on whitespace — the renderer builds its
        `hashed` by this same rule now, instead of assembling it separately.
        """
        text = GOLDEN_TXT.read_text()
        body = text.strip().splitlines()[:-1]
        digest = hashlib.sha256()
        for index, line in enumerate(body):
            if index == 0:
                hashed = drop_stamps(line, _HEADER_STAMPS)
            elif line.startswith("## "):
                hashed = drop_stamps(line, _SECTION_STAMPS)
            else:
                hashed = line
            digest.update(hashed.encode("utf-8") + b"\n")
        assert digest.hexdigest() == parse_stamp(text)[1]

    def test_the_golden_pins_an_empty_observation_stamp(self):
        """O2's latent case, made live in the fixture: with `observed_at` empty
        the shown header still carries the `observed=` token, so both sides must
        drop an EMPTY token and normalise the space it leaves behind."""
        text = GOLDEN_TXT.read_text()
        (flags_header,) = [ln for ln in text.splitlines() if ln.startswith("## flags ")]
        assert " observed= OK " in flags_header
        assert "  " not in flags_header, "a double space is what broke the reconstruction"

    @pytest.mark.parametrize(
        "observed,header",
        [("", "OK"), ("t  db_now=x", "OK  db=1"), ("", ""), ("  ", "OK")],
    )
    def test_a_header_never_carries_a_run_of_whitespace_into_the_hash(self, observed, header):
        line = SectionText("ledger", observed, header).header_line()
        assert "  " not in line.shown
        assert line.hashed == drop_stamps(line.shown, _SECTION_STAMPS)


# ---------------------------------------------------------------------------
# Content hash
# ---------------------------------------------------------------------------


class TestContentHash:
    def _sha(self, text: str) -> str:
        return parse_stamp(text)[1]

    def test_reobservation_without_value_change_keeps_the_hash(self):
        a, _, _ = build(now=NOW, system=[running("sibyl-a.service", 7)])
        b, _, _ = build(now=NOW + timedelta(hours=3), system=[running("sibyl-a.service", 7)])
        text_a = render_brief(a.run(), host="h", measured_at="2026-09-10T12:00:00+00:00")
        text_b = render_brief(b.run(), host="h", measured_at="2026-09-10T15:00:00+00:00")
        assert text_a != text_b, "the observation stamps must differ"
        assert self._sha(text_a) == self._sha(text_b)

    def test_a_value_change_moves_the_hash(self):
        a, _, _ = build(system=[running("sibyl-a.service", 7)])
        b, _, _ = build(system=[running("sibyl-a.service", 7, unit_file_state="disabled")])
        assert self._sha(brief_for(a)) != self._sha(brief_for(b))

    def test_a_flag_appearing_moves_the_hash(self):
        a, _, _ = build(files={ENV_FILE: "SIBYL_A=1\n"})
        b, _, _ = build(files={ENV_FILE: "SIBYL_A=1\nSIBYL_B=1\n"})
        assert self._sha(brief_for(a)) != self._sha(brief_for(b))

    def test_db_clock_alone_does_not_move_the_hash(self):
        """``db_now`` is a timestamp, rendered in the header, excluded from the hash."""
        # Two probes, one row set, but different db_now on the ledger rows.
        rows_a = [{"domain": "crypto", "db_now": NOW, "rows": 1, "settled": 1, "unsettled": 0}]
        rows_b = [
            {
                "domain": "crypto",
                "db_now": NOW + timedelta(days=1),
                "rows": 1,
                "settled": 1,
                "unsettled": 0,
            }
        ]
        a, _, _ = build(db=FakeDb(ledger_rows=rows_a))
        b, _, _ = build(db=FakeDb(ledger_rows=rows_b))
        assert self._sha(brief_for(a)) == self._sha(brief_for(b))

    def test_hash_covers_what_was_actually_rendered_after_truncation(self):
        system, user = fleet(120, 200)
        probe, _, _ = build(system=system, user=user)
        text = brief_for(probe)
        # Re-rendering the same findings reproduces the same bytes and hash.
        assert brief_for(probe) == text

    def test_parse_stamp_roundtrip_and_unknown(self):
        probe, _, _ = build()
        text = brief_for(probe)
        measured, sha = parse_stamp(text)
        assert measured == MEASURED_AT
        assert len(sha) == 64 and text.rstrip().endswith(sha)
        assert parse_stamp("not a brief") == ("unknown", "unknown")

    @pytest.mark.parametrize(
        "footer",
        ["sha256=oops", "sha256=" + "a" * 63, "sha256=" + "A" * 64, "sha256="],
    )
    def test_parse_stamp_requires_64_hex_like_the_bridge(self, footer):
        """R17. The bridge validates 64 hex; if this did not, the two disagreed
        about what counts as stamped."""
        assert parse_stamp(f"LIVE STATE host=h measured=t\nbody\n{footer}\n")[1] == "unknown"


# ---------------------------------------------------------------------------
# Value compaction
# ---------------------------------------------------------------------------


class TestCompaction:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("Mon 2026-09-07 15:51:46 EDT", "2026-09-07 15:51 EDT"),
            ("", "-"),
            (None, "-"),
            ("weird", "weird"),
        ],
    )
    def test_short_systemd_ts(self, raw, expected):
        assert short_systemd_ts(raw) == expected

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("2026-08-01T12:34:56.789+00:00", "2026-08-01T12:34Z"),
            ("2026-08-01T12:34:56+00:00", "2026-08-01T12:34Z"),
            ("2026-09-12T16:00:14-04:00", "2026-09-12T16:00-04:00"),
            ("2026-08-01T12:34:56", "2026-08-01T12:34"),
            ("2026-08-01", "2026-08-01"),
            (None, "-"),
        ],
    )
    def test_short_iso(self, raw, expected):
        assert short_iso(raw) == expected

    def test_unknown_section_falls_back_to_the_headline(self):
        f = Finding(
            probe="state",
            severity=Severity.OK,
            headline="something new",
            measured={"section": "novel", "observed_at": "t", "n": 1},
        )
        text = section_text(f)
        assert text.section == "novel" and text.header == "something new" and text.lines == []


def test_now_fixture_is_aware():
    assert NOW.tzinfo is UTC and isinstance(NOW, datetime)
