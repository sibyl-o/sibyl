"""The ``state`` probe measured against fakes: no systemd, no database, no host.

WHY EACH GROUP EXISTS. The 2026-09-08/09 transcript forensics found three wrong
claims about facts with no repo home — an env var "set nowhere" that lived in
``/etc/sibyl/env`` and three daemons' environ; a settle count read as liveness
two days before the season opened; a panel majority on a gate nobody had the
live count for. Each test group pins one property that turns that class of
claim into a quotable line: presence-with-source for flags, zero-row domains
that stay visible, calendar facts beside the counts they explain, and an
``ERROR`` (never an empty table) when a section cannot be read.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from sibyl.doctor.probe import Finding, Severity, run_probes
from sibyl.doctor.probes.state import (
    DOMAINS,
    RETRAIN_TIMERS,
    SECTIONS,
    StateProbe,
    flag_names_from_env_file,
    flag_names_from_environ,
    is_secret_named,
    parse_show,
    parse_unit_names,
    sections_from,
)
from sibyl.doctor.probes.units import CommandResult, split_show_records

NOW = datetime(2026, 9, 10, 12, 0, 0, tzinfo=UTC)
ENV_FILE = "/etc/sibyl/env"
PROC = "/proc"

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


def unit(
    name: str,
    *,
    unit_file_state: str = "enabled",
    active: str = "inactive",
    sub: str = "dead",
    main_pid: int = 0,
    start: str = "",
    next_elapse: str = "",
    last_trigger: str = "",
) -> dict:
    return {
        "name": name,
        "unit_file_state": unit_file_state,
        "active": active,
        "sub": sub,
        "main_pid": main_pid,
        "start": start,
        "next": next_elapse,
        "last": last_trigger,
    }


def running(name: str, pid: int, start: str = "Mon 2026-09-07 15:51:46 EDT", **kw) -> dict:
    return unit(name, active="active", sub="running", main_pid=pid, start=start, **kw)


def timer(name: str, *, active: bool = True, **kw) -> dict:
    if active:
        kw.setdefault("next_elapse", "Sat 2026-09-12 12:00:14 EDT")
        kw.setdefault("last_trigger", "Sat 2026-09-05 12:08:07 EDT")
        return unit(name, active="active", sub="waiting", **kw)
    return unit(name, unit_file_state="disabled", active="inactive", sub="dead", **kw)


class FakeSystemd:
    """Answers the three read-only verbs for two scopes, or refuses per scope."""

    def __init__(
        self,
        *,
        system: list[dict] | None = None,
        user: list[dict] | None = None,
        fail_scopes: frozenset[str] = frozenset(),
        absent: bool = False,
        sudo_files: dict[str, str] | None = None,
    ) -> None:
        self.units = {"system": system or [], "user": user or []}
        self.fail_scopes = fail_scopes
        self.absent = absent
        self.sudo_files = sudo_files or {}
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], timeout: float) -> CommandResult:
        self.calls.append(list(argv))
        if argv[0] == "sudo":
            path = argv[-1]
            if path in self.sudo_files:
                return CommandResult(0, stdout=self.sudo_files[path])
            return CommandResult(1, stderr="sudo: a password is required\n")
        if self.absent:
            return CommandResult(127, stderr="systemctl: not found on PATH")
        scope = "user" if "--user" in argv else "system"
        verb = next(a for a in argv[1:] if not a.startswith("-"))
        if scope in self.fail_scopes:
            return CommandResult(1, stderr="Failed to connect to bus: No medium found\n")
        units = self.units[scope]
        if verb == "list-unit-files":
            body = "\n".join(f"{u['name']} {u['unit_file_state']} enabled" for u in units)
            return CommandResult(0, stdout=body + "\n")
        if verb == "list-units":
            body = "\n".join(
                f"{u['name']} loaded {u['active']} {u['sub']} A description" for u in units
            )
            return CommandResult(0, stdout=body + "\n")
        if verb == "show":
            names = [a for a in argv[argv.index("show") + 1 :] if not a.startswith("-")]
            by_name = {u["name"]: u for u in units}
            return CommandResult(0, stdout=render_show(names, by_name))
        raise AssertionError(f"unexpected verb {verb!r}")


def render_show(names: list[str], by_name: dict[str, dict]) -> str:
    """``systemctl show`` output in systemd 257's REAL shape (gmk, 2026-09-10).

    Properties come in systemd's order, not the requested one: a timer prints
    ``NextElapseUSecRealtime``/``LastTriggerUSec`` BEFORE ``Id``, a service
    prints ``MainPID``/``ExecMainStartTimestamp`` before it, type-inapplicable
    properties are omitted entirely, and units are separated by one blank line.
    A fake that put ``Id`` first could not have caught the misattribution this
    order causes (see ``TestPureHelpers.test_parse_show_real_order``).
    """
    blocks = []
    for name in names:
        u = by_name.get(name)
        if u is None:
            blocks.append(
                f"MainPID=0\nExecMainStartTimestamp=\nId={name}\nLoadState=not-found\n"
                "ActiveState=inactive\nSubState=dead\nUnitFileState=\n"
            )
            continue
        if name.endswith(".timer"):
            head = [f"NextElapseUSecRealtime={u['next']}", f"LastTriggerUSec={u['last']}"]
        else:
            head = [f"MainPID={u['main_pid']}", f"ExecMainStartTimestamp={u['start']}"]
        blocks.append(
            "\n".join(
                [
                    *head,
                    f"Id={u['name']}",
                    "LoadState=loaded",
                    f"ActiveState={u['active']}",
                    f"SubState={u['sub']}",
                    f"UnitFileState={u['unit_file_state']}",
                ]
            )
            + "\n"
        )
    return "\n".join(blocks)


# Verbatim `systemctl show ... --property=...` from gmk (systemd 257), 2026-09-10.
GMK_SHOW_OUTPUT = """NextElapseUSecRealtime=Sat 2026-09-12 12:00:14 EDT
LastTriggerUSec=Sat 2026-09-05 12:08:07 EDT
Id=sibyl-retrain-equities.timer
LoadState=loaded
ActiveState=active
SubState=waiting
UnitFileState=enabled

MainPID=21454
ExecMainStartTimestamp=Mon 2026-09-07 15:51:46 EDT
Id=sibyl-equities-paper.service
LoadState=loaded
ActiveState=active
SubState=running
UnitFileState=enabled

MainPID=0
ExecMainStartTimestamp=
Id=sibyl-nonexistent.service
LoadState=not-found
ActiveState=inactive
SubState=dead
UnitFileState=
"""


class FakeFiles:
    """``read_text`` double: a path map, plus paths that refuse or do not exist."""

    def __init__(self, files: dict[str, str], *, denied: frozenset[str] = frozenset()) -> None:
        self.files = files
        self.denied = denied
        self.reads: list[str] = []

    def __call__(self, path: str) -> str:
        self.reads.append(path)
        if path in self.denied:
            raise PermissionError(13, "Permission denied", path)
        if path not in self.files:
            raise FileNotFoundError(2, "No such file or directory", path)
        return self.files[path]


def environ(*pairs: str) -> str:
    return "\0".join(pairs) + "\0"


def entry(model_id: str, version: int, *tags: str) -> SimpleNamespace:
    return SimpleNamespace(model_id=model_id, version=version, tags=list(tags))


class FakeRegistry:
    def __init__(self, production: dict | None = None, entries: list | None = None, backend="pg"):
        self.production = production or {}
        self.entries = entries or []
        self._backend = backend

    def get_production(self, domain: str):
        return self.production.get(domain)

    def list_all(self):
        return list(self.entries)


class FakeDb:
    """Dispatches on the shape of the SQL so one double serves both DB sections."""

    def __init__(
        self,
        *,
        ledger_rows: list[dict] | None = None,
        unexpected_rows: list[dict] | None = None,
        nfl_future: dict | None = None,
        nfl_next: dict | None = None,
        table_present: bool = True,
        has_league: bool = False,
        raises: Exception | None = None,
        identity=("db.example", 5432, "sibyl"),
    ) -> None:
        self.ledger_rows = ledger_rows or []
        self.unexpected_rows = unexpected_rows or []
        self.nfl_future = nfl_future or {"db_now": NOW, "future_games": 0, "next_kickoff": None}
        self.nfl_next = nfl_next
        self.table_present = table_present
        self.has_league = has_league
        self.raises = raises
        host, port, dbname = identity
        self.config = SimpleNamespace(host=host, port=port, dbname=dbname, password="never")
        self.queries: list[str] = []
        self.params: list[Any] = []

    def fetch_all_dicts(self, query: str, params=None):
        self.queries.append(query)
        self.params.append(params)
        if self.raises is not None:
            raise self.raises
        if "to_regclass" in query:
            return [{"table_present": self.table_present}]
        if "information_schema.columns" in query:
            return [{"column_present": self.has_league}]
        if "NOT (domain = ANY" in query:
            return self.unexpected_rows
        if "alpha_event_ledger" in query:
            return self.ledger_rows
        if "future_games" in query:
            return [self.nfl_future]
        if "ORDER BY kickoff" in query:
            return [self.nfl_next] if self.nfl_next else []
        if "SELECT now()" in query:
            return [{"db_now": NOW}]
        raise AssertionError(f"unexpected SQL: {query}")


def ledger_row(domain: str, rows: int, settled: int, **kw) -> dict:
    row = {
        "domain": domain,
        "db_now": NOW,
        "rows": rows,
        "settled": settled,
        "active_open": rows - settled,
        "quarantined": 0,
        "oldest_open_predicted_at": None,
        "newest_predicted_at": None,
        "newest_settled_live": None,
        "newest_settled_reconciler": None,
    }
    row.update(kw)
    return row


FOMC = [
    datetime(2026, 7, 29, 18, 0, tzinfo=UTC),
    datetime(2026, 9, 16, 18, 0, tzinfo=UTC),
    datetime(2026, 10, 28, 18, 0, tzinfo=UTC),
]


def build(
    *,
    system: list[dict] | None = None,
    user: list[dict] | None = None,
    files: dict[str, str] | None = None,
    denied: frozenset[str] = frozenset(),
    sudo_files: dict[str, str] | None = None,
    fail_scopes: frozenset[str] = frozenset(),
    absent: bool = False,
    registry: FakeRegistry | None = None,
    registry_raises: Exception | None = None,
    dl_count: int = 0,
    db: FakeDb | None = None,
    fomc=FOMC,
    now: datetime = NOW,
    sections=None,
) -> tuple[StateProbe, FakeSystemd, FakeFiles]:
    systemd = FakeSystemd(
        system=system, user=user, fail_scopes=fail_scopes, absent=absent, sudo_files=sudo_files
    )
    file_map = {ENV_FILE: "SIBYL_A=1\n"} if files is None else files
    fs = FakeFiles(file_map, denied=denied)

    def registry_factory():
        if registry_raises is not None:
            raise registry_raises
        return registry if registry is not None else FakeRegistry()

    probe = StateProbe(
        sections=sections,
        runner=systemd,
        read_text=fs,
        registry_factory=registry_factory,
        dl_count_fn=lambda: dl_count,
        db=db if db is not None else FakeDb(),
        fomc_dates=fomc,
        now_fn=lambda: now,
        hostname="testhost",
        env_file=ENV_FILE,
        proc_root=PROC,
    )
    return probe, systemd, fs


def by_section(probe: StateProbe) -> dict[str, Finding]:
    return sections_from(probe.run())


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


class TestReasonTaxonomy:
    """One token per RUNBOOK. Round 2 measured the old five against the strings
    postgres and the socket layer actually produce and found three collisions:
    `no_table` answered for a missing database and a missing role, `auth_failed`
    for a wrong password and a missing GRANT, and `other` — the token that means
    "unclassified" — for a server crash, a DNS failure, an exhausted pool and a
    full disk. A reader cannot act on a token that names the wrong object.
    """

    @pytest.mark.parametrize(
        "detail,token",
        [
            # A6: three different failing objects, three different remediations.
            ('FATAL:  database "sibyl" does not exist', "no_database"),
            ('FATAL:  role "sibyl" does not exist', "no_role"),
            ('ERROR:  relation "alpha_event_ledger" does not exist', "no_table"),
            ("alpha_event_ledger does not exist in this database", "no_table"),
            # A7: bad credential vs missing GRANT — same section, same key.
            ('FATAL:  password authentication failed for user "sibyl"', "auth_failed"),
            ("ERROR:  permission denied for table alpha_event_ledger", "permission_denied"),
            # A8: four things `other` used to swallow.
            ("server closed the connection unexpectedly", "connection_dropped"),
            (
                'could not translate host name "gmk" to address: Name or service not known',
                "dns_failure",
            ),
            ("FATAL:  sorry, too many clients already", "too_many_clients"),
            ("could not write to file: No space left on device", "disk_full"),
            # Unchanged classifications, kept pinned.
            ("connection to server at 127.0.0.1 failed: Connection refused", "connection_refused"),
            ("statement timeout: canceling statement due to statement timeout", "timeout"),
            ("bash: sibyl: command not found", "not_found"),
            ("something nobody has seen before", "other"),
        ],
    )
    def test_a_message_is_classified_by_the_object_that_failed(self, detail, token):
        from sibyl.doctor.probes.state import REASON_TOKENS, classify_reason

        assert classify_reason(detail) == token
        assert token in REASON_TOKENS

    @pytest.mark.parametrize(
        "exc,token",
        [
            # A9: `ConnectionError` is the BASE class, so the two below were
            # labelled "nothing is listening" when something WAS listening and
            # dropped the connection.
            (ConnectionResetError(), "connection_dropped"),
            (ConnectionAbortedError(), "connection_dropped"),
            (BrokenPipeError(), "connection_dropped"),
            (ConnectionRefusedError(), "connection_refused"),
            (ConnectionError(), "connection_error"),
            (TimeoutError(), "timeout"),
            (PermissionError(13, "Permission denied", "/etc/sibyl/env"), "permission_denied"),
            (FileNotFoundError(2, "No such file or directory", "/x"), "not_found"),
        ],
    )
    def test_a_silent_exception_is_classified_by_its_own_type_not_a_base(self, exc, token):
        from sibyl.doctor.probes.state import classify_reason

        assert str(exc) in (
            "",
            "[Errno 13] Permission denied: '/etc/sibyl/env'",
            "[Errno 2] No such file or directory: '/x'",
        )
        assert classify_reason(exc) == token


class TestPureHelpers:
    def test_env_file_names_never_values(self):
        text = (
            "# comment\n"
            "export SIBYL_A=hunter2\n"
            "SIBYL_B = quoted\n"
            "DB_PASSWORD=x\n"
            "  SIBYL_C=1\n"
            "not an assignment\n"
        )
        names = flag_names_from_env_file(text)
        assert names == {"SIBYL_A", "SIBYL_B", "SIBYL_C"}
        assert "hunter2" not in repr(names)

    def test_environ_names_from_nul_payload(self):
        raw = environ("PATH=/usr/bin", "SIBYL_X=1", "SIBYL_Y=", "HOME=/h", "SIBYLX=1")
        assert flag_names_from_environ(raw) == {"SIBYL_X", "SIBYL_Y"}

    @pytest.mark.parametrize(
        "name,secret",
        [
            ("SIBYL_DASHBOARD_TOKEN", True),
            ("SIBYL_APNS_KEY_ID", True),
            ("SIBYL_DB_PASSWORD", True),
            ("SIBYL_CLIENT_SECRET", True),
            ("SIBYL_REGISTRY_BACKEND", False),
            ("SIBYL_RISK_OVERRIDE", False),
            # R3: the families a substring `KEY|TOKEN|SECRET|PASS` list missed.
            ("SENTRY_DSN", True),
            ("SIBYL_BASIC_AUTH", True),
            ("SIBYL_GH_CREDENTIAL", True),
            ("SIBYL_PRIVATE_PEM", True),
            ("SIBYL_SIGNING_ALG", True),
            ("SIBYL_BEARER", True),
            ("SIBYL_CA_CERT", True),
            ("SIBYL_SESSION_COOKIE", True),
            ("SIBYL_DB_PWD", True),
            ("SIBYL_WEBHOOK_URL", True),
            ("SIBYL_DB_PASSWD", True),
            ("SIBYL_SIGNING_KEY", True),
            ("SIBYL_APIKEY", True),
            # ...and the two the fix must NOT over-redact. A gate bypass and a
            # keyword list are exactly the flags a reader needs to SEE.
            ("SIBYL_DEEP_HEDGER_BYPASS_GATE", False),
            ("SIBYL_SCOUT_KEYWORDS", False),
        ],
    )
    def test_secret_named(self, name, secret):
        assert is_secret_named(name) is secret

    def test_parse_unit_names_keeps_services_and_timers_skips_templates(self):
        out = (
            "sibyl-a.service enabled enabled\n"
            "sibyl-alert@.service static -\n"
            "sibyl-alert@sibyl-x.service static -\n"
            "sibyl-b.timer enabled enabled\n"
            "sibyl-c.socket enabled enabled\n"
            "other.service enabled enabled\n"
            "● sibyl-d.service failed failed\n"
        )
        assert parse_unit_names(out) == [
            "sibyl-a.service",
            "sibyl-alert@sibyl-x.service",
            "sibyl-b.timer",
            "sibyl-d.service",
        ]

    def test_parse_show_real_order(self):
        """The regression: gmk's real output, properties BEFORE ``Id``.

        The first implementation split records on "the next ``Id``" and so gave
        the timer the service's ``ExecMainStartTimestamp`` while the service
        lost its ``MainPID`` to the record before it (32 running services read
        as pid-less on gmk). Records are blank-line separated; ``Id`` is a key,
        not a boundary.
        """
        units, anomalies, not_found = parse_show(GMK_SHOW_OUTPUT, "system")
        assert anomalies.is_clean, "gmk's real output must parse with nothing left over"
        assert [u.name for u in units] == [
            "sibyl-retrain-equities.timer",
            "sibyl-equities-paper.service",
        ], "not-found units are not units OF THIS SCOPE"
        assert not_found == ["sibyl-nonexistent.service"], (
            "a not-found record must be NAMED, not dropped: 'this scope has never heard "
            "of it' and 'it is idle here' render identically once the row is gone (#2178)"
        )
        timer_, service = units
        assert timer_.next_elapse == "Sat 2026-09-12 12:00:14 EDT"
        assert timer_.last_trigger == "Sat 2026-09-05 12:08:07 EDT"
        assert timer_.exec_main_start == "" and timer_.main_pid is None
        assert service.main_pid == 21454 and service.is_running
        assert service.exec_main_start == "Mon 2026-09-07 15:51:46 EDT"
        assert service.next_elapse == "" and service.last_trigger == ""
        assert service.unit_file_state == "enabled"

    def test_parse_show_falls_back_to_id_boundaries_without_blank_lines(self):
        out = (
            "Id=sibyl-a.service\nLoadState=loaded\nUnitFileState=enabled\nActiveState=active\n"
            "SubState=running\nMainPID=42\n"
            "Id=sibyl-b.timer\nLoadState=loaded\nUnitFileState=disabled\nActiveState=inactive\n"
            "SubState=dead\nMainPID=0\n"
        )
        units, anomalies, not_found = parse_show(out, "user")
        assert not_found == []
        assert [u.name for u in units] == ["sibyl-a.service", "sibyl-b.timer"]
        assert units[0].main_pid == 42 and units[0].is_running
        assert units[1].main_pid is None, "MainPID=0 is 'no process', not pid 0"
        assert units[1].is_timer and units[1].scope == "user"
        assert anomalies.unattributable == 0
        assert anomalies.id_split_blocks == 1, (
            "the split came from an Id, not a blank line — correct here only because "
            "Id is printed FIRST, so it must be reported rather than served as measured"
        )

    def test_a_block_with_no_id_is_counted_not_dropped(self):
        """The units it describes are missing from the table, and that is said."""
        out = (
            "MainPID=7\nActiveState=active\nSubState=running\n\n"
            "MainPID=42\nId=sibyl-a.service\nLoadState=loaded\nUnitFileState=enabled\n"
            "ActiveState=active\nSubState=running\n"
        )
        units, anomalies, not_found = parse_show(out, "system")
        assert [u.name for u in units] == ["sibyl-a.service"]
        assert not_found == []
        assert anomalies.unattributable == 1
        assert anomalies.id_split_blocks == 0


# ---------------------------------------------------------------------------
# Sections and the probe contract
# ---------------------------------------------------------------------------


class TestSectionsAndContract:
    def test_all_five_sections_in_fixed_order(self):
        probe, _, _ = build()
        findings = probe.run()
        assert [f.measured["section"] for f in findings] == list(SECTIONS)
        for f in findings:
            assert f.probe == "state"
            assert f.measured["observed_at"].startswith("2026-09-10T12:00:00")

    def test_section_filter_yields_only_that_section(self):
        probe, systemd, _ = build(sections=["registry"])
        findings = probe.run()
        assert [f.measured["section"] for f in findings] == ["registry"]
        assert systemd.calls == [], "the registry section must not touch systemctl"

    def test_calendar_alone_still_reads_units_for_the_retrain_timers(self):
        probe, systemd, _ = build(
            sections=["calendar"], system=[timer("sibyl-retrain-equities.timer")]
        )
        (calendar,) = probe.run()
        assert calendar.measured["retrain_timers"]["sibyl-retrain-equities.timer"]
        assert any("list-unit-files" in c for c in systemd.calls)

    def test_unknown_section_is_rejected_at_construction(self):
        with pytest.raises(ValueError, match="unknown state section"):
            StateProbe(sections=["nope"])

    def test_only_read_only_systemctl_verbs_are_issued(self):
        probe, systemd, _ = build(
            system=[running("sibyl-a.service", 1)], user=[timer("sibyl-b.timer")]
        )
        probe.run()
        verbs = {
            next(a for a in c[1:] if not a.startswith("-"))
            for c in systemd.calls
            if c[0] == "systemctl"
        }
        assert verbs <= {"show", "list-units", "list-unit-files"}

    def test_probe_is_isolated_by_run_probes(self):
        """A crash surfaces as ProbeResult.error, never a partial silent table."""

        class Boom(StateProbe):
            def _units(self):
                raise RuntimeError("systemctl exploded")

        probe = Boom(runner=FakeSystemd(), read_text=FakeFiles({}), now_fn=lambda: NOW)
        (result,) = run_probes([probe])
        assert result.error is not None and "exploded" in result.error
        assert result.severity is Severity.ERROR


# ---------------------------------------------------------------------------
# flags
# ---------------------------------------------------------------------------


class TestFlags:
    def test_secret_named_flag_is_marked_and_counted(self):
        """R3. `--json` is local and KEEPS the names; the brief omits them.

        The probe therefore marks rather than deletes — the renderer is what
        drops them, and only from the form that leaves the machine.
        """
        files = {
            ENV_FILE: "SIBYL_DASHBOARD_TOKEN=abc\nSIBYL_RISK_OVERRIDE=1\nSIBYL_APNS_KEY_ID=k\n",
            f"{PROC}/7/environ": environ("SIBYL_INCIDENTS_GH_TOKEN=t", "SIBYL_RISK_OVERRIDE=1"),
        }
        probe, _, _ = build(system=[running("sibyl-a.service", 7)], files=files)
        flags = by_section(probe)["flags"]
        assert flags.severity is Severity.OK
        table = flags.measured["flags"]
        assert table["SIBYL_RISK_OVERRIDE"]["secret_named"] is False
        assert [n for n, r in table.items() if r["secret_named"]] == [
            "SIBYL_APNS_KEY_ID",
            "SIBYL_DASHBOARD_TOKEN",
            "SIBYL_INCIDENTS_GH_TOKEN",
        ]
        assert flags.measured["secret_named_omitted"] == 3
        # Values never appear anywhere, secret-named or not.
        assert "abc" not in repr(flags.measured)

    def test_values_never_appear(self):
        files = {
            ENV_FILE: "SIBYL_A=topsecretvalue\n",
            f"{PROC}/7/environ": environ("SIBYL_A=topsecretvalue"),
        }
        probe, _, _ = build(system=[running("sibyl-a.service", 7)], files=files)
        flags = by_section(probe)["flags"]
        assert "topsecretvalue" not in repr(flags)

    def test_flag_carried_by_a_unit_but_absent_from_env_file_says_so(self):
        """Claim 1 of the forensics: 'set nowhere' because only the file was grepped."""
        files = {
            ENV_FILE: "SIBYL_A=1\n",
            f"{PROC}/7/environ": environ("SIBYL_A=1", "SIBYL_ONLY_IN_UNIT=1"),
            f"{PROC}/8/environ": environ("SIBYL_ONLY_IN_UNIT=1"),
        }
        probe, _, _ = build(
            system=[running("sibyl-a.service", 7)],
            user=[running("sibyl-b.service", 8), timer("sibyl-t.timer")],
            files=files,
        )
        flags = by_section(probe)["flags"]
        table = flags.measured["flags"]
        # R5: keyed by (scope, name) — ~200 sibyl unit FILES exist in both scopes
        # on gmk, so a bare name cannot say which twin carried the flag.
        assert table["SIBYL_ONLY_IN_UNIT"] == {
            "env_file": "unset",
            "secret_named": False,
            "units": ["sibyl-a.service[system]", "sibyl-b.service[user]"],
        }
        assert table["SIBYL_A"] == {
            "env_file": "set",
            "secret_named": False,
            "units": ["sibyl-a.service[system]"],
        }
        assert flags.measured["units_examined"] == 2, "timers have no environ to read"
        assert flags.measured["units_running"] == 2
        assert "absent from the env file" in (flags.inferred or "")

    def test_env_file_permission_denied_falls_back_to_sudo(self):
        probe, systemd, fs = build(
            files={},
            denied=frozenset({ENV_FILE}),
            sudo_files={ENV_FILE: "SIBYL_VIA_SUDO=1\n"},
        )
        flags = by_section(probe)["flags"]
        assert flags.measured["env_file_readable"] is True
        assert "SIBYL_VIA_SUDO" in flags.measured["flags"]
        assert ["sudo", "-n", "cat", ENV_FILE] in systemd.calls

    def test_env_file_unreadable_is_error_not_an_empty_table(self):
        probe, _, _ = build(
            files={f"{PROC}/7/environ": environ("SIBYL_FROM_UNIT=1")},
            denied=frozenset({ENV_FILE}),
            system=[running("sibyl-a.service", 7)],
        )
        flags = by_section(probe)["flags"]
        assert flags.severity is Severity.ERROR
        assert flags.measured["env_file_readable"] is False
        assert flags.measured["unmeasurable_count"] == 1
        # R9: the brief-facing reason is a CLASSIFIED token — an exception string
        # here carries paths, hosts and users into an external provider's prompt.
        assert flags.measured["unmeasurable"] == {"env_file": "auth_failed"}
        assert "sudo -n cat" in flags.measured["unmeasurable_detail"]["env_file"]
        # What COULD be read is still reported, labelled honestly.
        assert flags.measured["flags"]["SIBYL_FROM_UNIT"]["env_file"] == "unknown"

    def test_no_systemd_is_error_but_env_file_flags_still_listed(self):
        probe, _, _ = build(absent=True, files={ENV_FILE: "SIBYL_A=1\n"})
        flags = by_section(probe)["flags"]
        assert flags.severity is Severity.ERROR
        assert flags.measured["flags"]["SIBYL_A"] == {
            "env_file": "set",
            "secret_named": False,
            "units": [],
        }
        assert flags.measured["units_examined"] == 0
        assert flags.measured["units_running"] == 0
        assert flags.measured["unmeasurable"] == {
            "units_system": "not_found",
            "units_user": "not_found",
        }

    def test_one_unreadable_scope_makes_flags_an_error_naming_that_scope(self):
        """R5. `snap.measurable` is 'at least one scope answered', so a whole
        unreadable scope rendered OK with unmeasurable_count=0 — its units'
        flags looked absent and the denominator silently shrank."""
        files = {ENV_FILE: "SIBYL_A=1\n", f"{PROC}/7/environ": environ("SIBYL_A=1")}
        probe, _, _ = build(
            system=[running("sibyl-a.service", 7)],
            fail_scopes=frozenset({"user"}),
            files=files,
        )
        flags = by_section(probe)["flags"]
        assert flags.severity is Severity.ERROR
        assert flags.measured["unmeasurable"] == {"units_user": "connection_refused"}
        assert "user scope" in flags.measured["unmeasurable_detail"]["units_user"]
        assert "units_user" in flags.headline

    def test_unreadable_environ_is_named_not_folded_in_as_empty(self):
        files = {ENV_FILE: "SIBYL_A=1\n", f"{PROC}/7/environ": environ("SIBYL_A=1")}
        probe, _, _ = build(
            system=[running("sibyl-a.service", 7), running("sibyl-b.service", 9)], files=files
        )
        flags = by_section(probe)["flags"]
        assert flags.severity is Severity.OK
        assert flags.measured["units_running"] == 2, "the DENOMINATOR is what was running"
        assert flags.measured["units_examined"] == 1
        assert flags.measured["units_unreadable"] == {"sibyl-b.service[system]": "not_found"}

    def test_a_running_unit_without_a_pid_is_not_counted_as_examinable(self):
        """R17. `main_pid is None or is_timer` also selected a DEAD service with a
        stale pid; the denominator must be running services that have a process."""
        probe, _, _ = build(
            system=[
                unit("sibyl-dead.service", active="inactive", sub="dead", main_pid=7),
                timer("sibyl-t.timer"),
            ],
            files={ENV_FILE: "SIBYL_A=1\n", f"{PROC}/7/environ": environ("SIBYL_X=1")},
        )
        flags = by_section(probe)["flags"]
        assert flags.measured["units_running"] == 0
        assert flags.measured["units_examined"] == 0
        assert "SIBYL_X" not in flags.measured["flags"]


# ---------------------------------------------------------------------------
# units
# ---------------------------------------------------------------------------


class TestUnits:
    def test_both_scopes_read_sorted_by_name_then_scope(self):
        probe, _, _ = build(
            system=[running("sibyl-z.service", 1), timer("sibyl-m.timer")],
            user=[running("sibyl-a.service", 2), timer("sibyl-m.timer", active=False)],
        )
        units = by_section(probe)["units"]
        assert units.severity is Severity.OK
        rows = units.measured["units"]
        assert [(r["name"], r["scope"]) for r in rows] == [
            ("sibyl-a.service", "user"),
            ("sibyl-m.timer", "system"),
            ("sibyl-m.timer", "user"),
            ("sibyl-z.service", "system"),
        ]
        assert units.measured["system_units"] == 2
        assert units.measured["user_units"] == 2
        assert units.measured["running_services"] == 2
        assert units.measured["timers_active"] == 1
        assert rows[1]["next_elapse"] == "Sat 2026-09-12 12:00:14 EDT"
        assert rows[1]["last_trigger"] == "Sat 2026-09-05 12:08:07 EDT"
        assert rows[3]["exec_main_start"] == "Mon 2026-09-07 15:51:46 EDT"

    def test_unit_file_in_both_scopes_is_flagged(self):
        probe, _, _ = build(
            system=[timer("sibyl-m.timer"), running("sibyl-only-sys.service", 1)],
            user=[timer("sibyl-m.timer", active=False)],
        )
        units = by_section(probe)["units"]
        assert units.measured["both_scopes"] == ["sibyl-m.timer"]
        assert "BOTH scopes" in (units.inferred or "")

    def test_failed_units_are_counted(self):
        probe, _, _ = build(system=[unit("sibyl-x.service", active="failed", sub="failed")])
        units = by_section(probe)["units"]
        assert units.measured["failed_units"] == 1

    def test_one_scope_unreadable_is_error_with_the_other_scope_present(self):
        probe, _, _ = build(
            system=[running("sibyl-a.service", 1)], user=[], fail_scopes=frozenset({"user"})
        )
        units = by_section(probe)["units"]
        assert units.severity is Severity.ERROR
        assert units.measured["unmeasurable"] == {"user": "connection_refused"}
        assert "No medium found" in units.measured["unmeasurable_detail"]["user"]
        assert units.measured["system_units"] == 1
        assert "absent below, not inactive" in (units.inferred or "")

    def test_no_systemd_anywhere_is_error_not_empty(self):
        probe, _, _ = build(absent=True)
        units = by_section(probe)["units"]
        assert units.severity is Severity.ERROR
        assert units.measured["units"] == []
        assert units.measured["unmeasurable_count"] == 2
        assert units.measured["unmeasurable"] == {"system": "not_found", "user": "not_found"}
        assert "not found on PATH" in units.measured["unmeasurable_detail"]["system"]
        assert "UNMEASURABLE" in units.headline
        assert "macOS" in (units.inferred or "")

    def test_scope_with_no_sibyl_units_is_zero_not_unmeasurable(self):
        probe, _, _ = build(system=[running("sibyl-a.service", 1)], user=[])
        units = by_section(probe)["units"]
        assert units.severity is Severity.OK
        assert units.measured["user_units"] == 0

    def test_clean_answer_does_not_take_the_incomplete_branch(self):
        """Negative guard: INCOMPLETE must need an actual anomaly to fire."""
        probe, _, _ = build(system=[running("sibyl-a.service", 1)], user=[])
        units = by_section(probe)["units"]
        assert units.severity is Severity.OK
        assert units.measured["show_records_unattributable_by_scope"] == {}
        assert units.measured["show_blocks_split_on_id_by_scope"] == {}
        assert "INCOMPLETE" not in units.headline


class TestUnitsSectionOnMalformedShowOutput:
    """The SECTION, not just the parser — a consumer never driven is never tested.

    ``parse_show`` returning an anomaly count is worth nothing if the section
    that consumes it renders the same table as before. These drive
    ``StateProbe._units`` through the real snapshot path with a fake systemctl
    whose ``show`` answer is malformed in the two ways the splitter can detect.
    """

    def _probe(self, *, prefix: str = "", scope: str = "system"):
        probe, systemd, _ = build(
            system=[running("sibyl-a.service", 1)] if scope == "system" else [],
            user=[running("sibyl-a.service", 1)] if scope == "user" else [],
        )
        inner = systemd.__call__

        def runner(argv, timeout):
            result = inner(argv, timeout)
            if "show" in argv and prefix and ("--user" in argv) == (scope == "user"):
                return CommandResult(result.returncode, prefix + result.stdout, result.stderr)
            return result

        probe._runner = runner
        return probe

    def test_a_block_naming_no_unit_makes_the_section_error_but_keeps_the_table(self):
        probe = self._probe(prefix="MainPID=7\nActiveState=active\nSubState=running\n\n")
        units = by_section(probe)["units"]

        assert units.severity is Severity.ERROR
        assert "INCOMPLETE" in units.headline
        assert "name no unit" in units.headline
        assert units.measured["show_records_unattributable_by_scope"] == {"system": 1}
        assert units.measured["show_blocks_split_on_id_by_scope"] == {"system": 0}
        assert [r["name"] for r in units.measured["units"]] == ["sibyl-a.service"], (
            "the units that WERE named must stay in the table — an ERROR here means "
            "'this table is incomplete', not 'discard this table'"
        )
        assert "do not discard them" in (units.inferred or "")
        assert "MISSING from the table" in (units.inferred or "")

    def test_a_dead_scope_does_not_shadow_the_malformed_one(self):
        """Correlated failure: the manager that drops a scope also garbles the other."""
        probe, systemd, _ = build(
            system=[running("sibyl-a.service", 1)], user=[], fail_scopes=frozenset({"user"})
        )
        inner = systemd.__call__

        def runner(argv, timeout):
            result = inner(argv, timeout)
            if "show" in argv and "--user" not in argv:
                return CommandResult(0, "MainPID=7\nActiveState=active\n\n" + result.stdout)
            return result

        probe._runner = runner
        units = by_section(probe)["units"]

        assert units.severity is Severity.ERROR
        assert "UNMEASURABLE in part" in units.headline, "a dead scope still outranks"
        assert units.measured["show_records_unattributable_by_scope"] == {"system": 1}
        assert "could not be placed" in (units.inferred or ""), (
            "the malformed scope must still be named; the higher-ranking branch must not swallow it"
        )


# ---------------------------------------------------------------------------
# registry
# ---------------------------------------------------------------------------


class TestRegistry:
    def test_production_per_domain_with_none_for_the_missing(self):
        registry = FakeRegistry(
            production={
                "crypto": entry("crypto_v16b", 16),
                "equities": entry("equities_v7", 7),
            },
            entries=[
                entry("crypto_v16b", 16),
                entry("exp_a", 1, "dl_expert"),
                entry("exp_b", 2, "dl_expert", "other"),
            ],
        )
        probe, _, _ = build(registry=registry, dl_count=2)
        reg = by_section(probe)["registry"]
        assert reg.severity is Severity.OK
        prod = reg.measured["production"]
        assert set(prod) == set(DOMAINS)
        assert prod["crypto"] == {"model_id": "crypto_v16b", "version": 16}
        assert prod["mlb"] is None
        assert reg.measured["dl_expert_tagged"] == 2
        assert reg.measured["dl_expert_gate_count"] == 2
        assert reg.measured["backend"] == "pg"

    def test_gate_count_disagreeing_with_tagged_rows_is_called_out(self):
        registry = FakeRegistry(entries=[entry("exp_a", 1, "dl_expert")])
        probe, _, _ = build(registry=registry, dl_count=0)
        reg = by_section(probe)["registry"]
        assert reg.measured["dl_expert_tagged"] == 1
        assert reg.measured["dl_expert_gate_count"] == 0
        assert "fails closed" in (reg.inferred or "")

    def test_json_backend_is_labelled_as_not_the_pg_registry(self):
        probe, _, _ = build(registry=FakeRegistry(backend="json"))
        reg = by_section(probe)["registry"]
        assert reg.measured["backend"] == "json"
        assert "not the pg registry they read" in (reg.inferred or "")
        # A2: naming a machine this is NOT is the claim that was false on gmk.
        assert "gmk" not in (reg.inferred or "")

    def test_the_registry_section_carries_the_host_its_caveat_names(self):
        """A2. The brief's caveat has to name the host it ran ON — it cannot say
        "not gmk", because an unreadable `_backend` renders that caveat ON gmk.
        The renderer could not name one: `measured` carried no host at all."""
        probe, _, _ = build(registry=FakeRegistry(backend="json"))
        assert by_section(probe)["registry"].measured["host"] == "testhost"
        probe, _, _ = build(registry_raises=ConnectionError("pg down"))
        assert by_section(probe)["registry"].measured["host"] == "testhost"

    def test_registry_failure_is_error_with_no_fake_nones(self):
        probe, _, _ = build(registry_raises=ConnectionError("pg down"))
        reg = by_section(probe)["registry"]
        assert reg.severity is Severity.ERROR
        assert "production" not in reg.measured, "an unreadable registry must not render None rows"
        # A9: the BASE class carries only "a connection fault"; reporting it as
        # `connection_refused` asserts "nothing is listening", which it does not.
        assert reg.measured["unmeasurable"] == ["connection_error"]
        assert reg.measured["unmeasurable_detail"] == ["ConnectionError: pg down"]

    def test_an_unreadable_backend_is_unknown_not_json(self):
        """R17. Falling back to 'json' ASSERTS the very thing this section settles."""

        class NoBackend:
            def get_production(self, domain):
                return None

            def list_all(self):
                return []

        probe, _, _ = build(registry=NoBackend())
        reg = by_section(probe)["registry"]
        assert reg.measured["backend"] == "unknown"


# ---------------------------------------------------------------------------
# ledger
# ---------------------------------------------------------------------------


class TestLedger:
    def test_zero_row_domain_appears_with_zeros(self):
        """A GROUP BY cannot see a domain with no rows; the probe must."""
        db = FakeDb(
            ledger_rows=[
                ledger_row(
                    "crypto",
                    1000,
                    900,
                    oldest_open_predicted_at=datetime(2026, 9, 1, tzinfo=UTC),
                    newest_predicted_at=datetime(2026, 9, 10, 11, tzinfo=UTC),
                    newest_settled_live=datetime(2026, 9, 10, 10, tzinfo=UTC),
                )
            ]
        )
        probe, _, _ = build(db=db)
        ledger = by_section(probe)["ledger"]
        assert ledger.severity is Severity.OK
        table = ledger.measured["domains"]
        assert set(table) == set(DOMAINS)
        assert table["nfl"] == {
            "rows": 0,
            "settled": 0,
            "active_open": 0,
            "quarantined": 0,
            "oldest_open_predicted_at": None,
            "newest_predicted_at": None,
            "newest_settled_live": None,
            "newest_settled_reconciler": None,
        }
        assert table["crypto"]["settled"] == 900
        assert table["crypto"]["oldest_open_predicted_at"] == "2026-09-01T00:00:00+00:00"
        assert ledger.measured["domains_with_zero_rows"] == sorted(set(DOMAINS) - {"crypto"})
        assert ledger.measured["database"] == "db.example:5432/sibyl"
        assert "GROUP BY cannot see them" in (ledger.inferred or "")

    def test_quarantined_rows_are_their_own_column_not_open_forever(self):
        """R4. A `reconciler:api_lost_pre_capture` row is excluded from every
        scoreboard read (migration 052), so counting it `open` makes a domain
        look permanently mid-settlement — a state that can never resolve."""
        db = FakeDb(ledger_rows=[ledger_row("crypto", 100, 60, active_open=10, quarantined=30)])
        probe, _, _ = build(db=db)
        ledger = by_section(probe)["ledger"]
        crypto = ledger.measured["domains"]["crypto"]
        assert (crypto["active_open"], crypto["quarantined"]) == (10, 30)
        assert ledger.measured["domains_with_quarantined_rows"] == ["crypto"]
        assert "30 quarantined" in ledger.headline
        sql = next(q for q in db.queries if "alpha_event_ledger" in q)
        assert "NOT COALESCE(quarantined, FALSE)" in sql

    def test_last_settlement_is_split_live_vs_reconciler(self):
        """R4. Mixed into one MAX, a live sweep that STOPPED still looks alive
        because the daily reconciler keeps back-filling behind it."""
        db = FakeDb(
            ledger_rows=[
                ledger_row(
                    "crypto",
                    100,
                    100,
                    newest_settled_live=datetime(2026, 8, 1, tzinfo=UTC),
                    newest_settled_reconciler=datetime(2026, 9, 10, tzinfo=UTC),
                )
            ]
        )
        probe, _, _ = build(db=db)
        crypto = by_section(probe)["ledger"].measured["domains"]["crypto"]
        assert crypto["newest_settled_live"] == "2026-08-01T00:00:00+00:00"
        assert crypto["newest_settled_reconciler"] == "2026-09-10T00:00:00+00:00"
        sql = next(q for q in db.queries if "alpha_event_ledger" in q)
        # `%%` in the source: psycopg2 interpolates client-side, so a literal
        # percent in a parameterised query must be doubled.
        assert "settle_reason LIKE 'reconciler%%'" in sql

    def test_expected_domains_are_aggregated_without_a_limit(self):
        """R13. `LIMIT 50` on one GROUP BY meant an expected domain past the
        limit was SYNTHESISED as a zero row — a fabricated fact, not a missing
        one. Exactly 50 rows was also labelled truncated without checking for a
        51st."""
        db = FakeDb(
            ledger_rows=[ledger_row("nfl", 5, 5)],
            unexpected_rows=[ledger_row(f"junk{i:03d}", 1, 0) for i in range(50)],
        )
        probe, _, _ = build(db=db)
        ledger = by_section(probe)["ledger"]
        expected_sql = next(
            q for q in db.queries if "domain = ANY" in q and "NOT (domain = ANY" not in q
        )
        assert "LIMIT" not in expected_sql
        assert db.params[db.queries.index(expected_sql)] == (list(DOMAINS),)
        unexpected_sql = next(q for q in db.queries if "NOT (domain = ANY" in q)
        assert "LIMIT 51" in unexpected_sql, "N+1, so 'exactly N' is not read as 'N and more'"
        assert ledger.measured["truncated"] is False
        assert ledger.measured["unexpected_domains_examined"] == 50

    def test_a_fifty_first_unexpected_domain_marks_truncation(self):
        db = FakeDb(
            ledger_rows=[],
            unexpected_rows=[ledger_row(f"junk{i:03d}", 1, 0) for i in range(51)],
        )
        probe, _, _ = build(db=db)
        ledger = by_section(probe)["ledger"]
        assert ledger.measured["truncated"] is True
        assert ledger.measured["unexpected_domains_examined"] == 50
        assert set(DOMAINS) <= set(ledger.measured["domains"]), "expected domains are never cut"

    def test_rows_but_no_settlement_is_a_separate_list(self):
        db = FakeDb(ledger_rows=[ledger_row("nfl", 40, 0)])
        probe, _, _ = build(db=db)
        ledger = by_section(probe)["ledger"]
        assert ledger.measured["domains_with_rows_but_no_settlement"] == ["nfl"]
        assert "nfl" not in ledger.measured["domains_with_zero_rows"]

    def test_unexpected_domain_from_the_db_is_kept(self):
        db = FakeDb(ledger_rows=[ledger_row("junk", 3, 0)])
        probe, _, _ = build(db=db)
        table = by_section(probe)["ledger"].measured["domains"]
        assert "junk" in table and table["junk"]["rows"] == 3

    def test_database_unreachable_is_error_with_rows_examined_zero(self):
        probe, _, _ = build(db=FakeDb(raises=OSError("connection refused")))
        ledger = by_section(probe)["ledger"]
        assert ledger.severity is Severity.ERROR
        assert ledger.measured["rows_examined"] == 0
        assert "domains" in ledger.measured and isinstance(ledger.measured["domains"], list)
        # R9: the DB host/port/user must not ride an exception string into the brief.
        assert ledger.measured["unmeasurable"] == ["connection_refused"]
        assert "connection refused" in ledger.measured["unmeasurable_detail"][0]
        assert "must not infer zero rows" in (ledger.inferred or "")

    def test_missing_table_is_error(self):
        probe, _, _ = build(db=FakeDb(table_present=False))
        ledger = by_section(probe)["ledger"]
        assert ledger.severity is Severity.ERROR
        assert ledger.measured["unmeasurable"] == ["no_table"]
        assert "does not exist" in ledger.measured["unmeasurable_detail"][0]

    @pytest.mark.parametrize(
        "exc,token",
        [
            (ConnectionRefusedError(), "connection_refused"),
            (ConnectionResetError(), "connection_dropped"),
            (PermissionError(13, "Permission denied", "/tmp/sock"), "permission_denied"),
        ],
    )
    def test_a_silent_db_exception_is_classified_by_type_not_by_the_wrapper(self, exc, token):
        """A5. `classify_reason` was handed the FORMATTED line ("database
        unreachable (ConnectionRefusedError: )") — a str, so the exception-type
        table never ran and every quiet exception landed in `other`.
        `TimeoutError` survived only because "timeout" is a substring of
        "timeouterror" in that wrapper text.
        """
        probe, _, _ = build(db=FakeDb(raises=exc))
        ledger = by_section(probe)["ledger"]
        assert ledger.severity is Severity.ERROR
        assert ledger.measured["unmeasurable"] == [token]
        # The detail still carries the human text, and stays out of the brief.
        assert "database unreachable" in ledger.measured["unmeasurable_detail"][0]

    def test_every_db_read_carries_the_probe_timeout(self):
        """R17. `timeout_seconds` bounded systemctl and nothing else — a
        lock-blocked query could hang the probe past the hook's own watchdog."""
        db = FakeDb()
        probe, _, _ = build(db=db, sections=["ledger", "calendar"])
        probe.run()
        assert db.queries, "no query was issued"
        for query in db.queries:
            assert query.startswith("SET LOCAL statement_timeout = 5000;"), query

    def test_query_is_aggregate_only_and_excludes_backtests(self):
        db = FakeDb()
        probe, _, _ = build(db=db, sections=["ledger"])
        probe.run()
        ledger_sql = next(q for q in db.queries if "alpha_event_ledger" in q)
        assert "GROUP BY domain" in ledger_sql
        assert "is_backtest, FALSE) = FALSE" in ledger_sql

    def test_the_ledger_table_is_schema_qualified_like_its_writers(self):
        """R12. The presence check resolves `public.alpha_event_ledger`; an
        unqualified FROM could then read a DIFFERENT table on a search_path that
        puts another schema first — an empty table under a green section."""
        db = FakeDb()
        probe, _, _ = build(db=db, sections=["ledger"])
        probe.run()
        for query in (q for q in db.queries if "alpha_event_ledger" in q and "regclass" not in q):
            assert "FROM public.alpha_event_ledger" in query, query


# ---------------------------------------------------------------------------
# calendar
# ---------------------------------------------------------------------------


class TestCalendar:
    def test_civil_day_differs_across_zones_near_midnight(self):
        """02:00Z on the 10th is still the 9th in New York and Chicago."""
        probe, _, _ = build(now=datetime(2026, 9, 10, 2, 0, tzinfo=UTC))
        cal = by_section(probe)["calendar"]
        assert cal.measured["civil_day"] == {
            "utc": "2026-09-10",
            "america_new_york": "2026-09-09",
            "america_chicago": "2026-09-09",
        }

    def test_next_fomc_and_calendar_end(self):
        probe, _, _ = build()
        cal = by_section(probe)["calendar"]
        assert cal.measured["fomc"]["next"] == "2026-09-16T18:00:00+00:00"
        assert cal.measured["fomc"]["calendar_last_entry"] == "2026-10-28T18:00:00+00:00"

    def test_an_exhausted_fomc_calendar_is_an_error_not_a_quiet_none(self):
        """R15. "next FOMC: none" under an OK header is a hard-coded table that
        ran out, not a fact about the Fed — the INSTRUMENT is out of date."""
        probe, _, _ = build(now=datetime(2027, 1, 1, tzinfo=UTC))
        cal = by_section(probe)["calendar"]
        assert cal.measured["fomc"]["next"] is None
        assert cal.severity is Severity.ERROR
        assert cal.measured["unmeasurable"] == {"fomc": "calendar_exhausted"}
        assert "needs extending" in cal.measured["unmeasurable_detail"]["fomc"]

    def test_a_live_fomc_calendar_is_not_flagged(self):
        probe, _, _ = build()
        cal = by_section(probe)["calendar"]
        assert cal.severity is Severity.OK
        assert "fomc" not in cal.measured["unmeasurable"]

    def test_the_schedule_stamp_separates_a_stale_table_from_an_offseason(self):
        """R15. `future_games=0` alone cannot tell "the season ended" from
        "nobody has ingested the schedule since June"."""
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
        nfl = by_section(probe)["calendar"].measured["nfl"]
        assert nfl["future_games"] == 0
        assert nfl["max_kickoff"] == "2026-02-08T00:00:00+00:00"
        assert nfl["schedule_ingested_at"] == "2026-06-01T00:00:00+00:00"
        assert "STALE schedule" in (by_section(probe)["calendar"].inferred or "")

    def test_games_is_schema_qualified_and_league_filtered_only_when_the_column_exists(self):
        """R12. `games` has no `league` column in this schema, so the filter must
        not be guessed at — but a future multi-league table would widen the count
        silently, so it IS applied when the column is there."""
        without = FakeDb(has_league=False)
        probe, _, _ = build(db=without, sections=["calendar"])
        probe.run()
        games_sql = next(q for q in without.queries if "future_games" in q)
        assert "FROM public.games" in games_sql
        assert "league" not in games_sql

        kickoff = datetime(2026, 9, 11, tzinfo=UTC)
        with_league = FakeDb(
            has_league=True,
            nfl_future={"db_now": NOW, "future_games": 3, "next_kickoff": kickoff},
            nfl_next={"game_id": "g", "season": 2026, "week": 1, "kickoff": kickoff},
        )
        probe2, _, _ = build(db=with_league, sections=["calendar"])
        probe2.run()
        assert "WHERE league = 'NFL'" in next(q for q in with_league.queries if "future_games" in q)
        assert "AND league = 'NFL'" in next(
            q for q in with_league.queries if "ORDER BY kickoff" in q
        )

    def test_a_timer_missing_from_the_only_readable_scope_is_not_absent_in_both(self):
        """R15. "ABSENT in both scopes" was printed when one scope never
        answered. Absent and unknown are different claims."""
        probe, _, _ = build(
            system=[timer("sibyl-retrain-equities.timer")],
            fail_scopes=frozenset({"user"}),
        )
        cal = by_section(probe)["calendar"]
        assert cal.measured["scopes_read"] == ["system"]
        assert cal.measured["scopes_unreadable"] == ["user"]
        assert cal.measured["retrain_timers"]["sibyl-retrain-dl-experts.timer"] == []

    def test_next_nfl_kickoff_with_season_and_week(self):
        kickoff = datetime(2026, 9, 10, 20, 15, tzinfo=UTC)
        db = FakeDb(
            nfl_future={"db_now": NOW, "future_games": 272, "next_kickoff": kickoff},
            nfl_next={"game_id": "2026_01_DAL_PHI", "season": 2026, "week": 1, "kickoff": kickoff},
        )
        probe, _, _ = build(db=db)
        nfl = by_section(probe)["calendar"].measured["nfl"]
        assert nfl["future_games"] == 272
        assert nfl["next_kickoff"] == "2026-09-10T20:15:00+00:00"
        assert (nfl["season"], nfl["week"], nfl["game_id"]) == (2026, 1, "2026_01_DAL_PHI")
        assert nfl["database"] == "db.example:5432/sibyl"

    def test_no_future_games_is_zero_with_no_detail_query(self):
        db = FakeDb()
        probe, _, _ = build(db=db)
        nfl = by_section(probe)["calendar"].measured["nfl"]
        assert nfl["future_games"] == 0 and nfl["next_kickoff"] is None
        assert not any("ORDER BY kickoff" in q for q in db.queries)

    def test_retrain_timers_come_from_the_units_snapshot(self):
        probe, _, _ = build(
            system=[timer("sibyl-retrain-equities.timer")],
            user=[timer("sibyl-retrain-dl-experts.timer", active=False)],
        )
        cal = by_section(probe)["calendar"]
        assert cal.severity is Severity.OK
        timers = cal.measured["retrain_timers"]
        assert set(timers) == set(RETRAIN_TIMERS)
        (eq,) = timers["sibyl-retrain-equities.timer"]
        assert eq["scope"] == "system" and eq["next_elapse"] == "Sat 2026-09-12 12:00:14 EDT"
        (dl,) = timers["sibyl-retrain-dl-experts.timer"]
        assert dl["unit_file_state"] == "disabled" and dl["next_elapse"] == ""

    def test_absent_retrain_timer_is_named(self):
        probe, _, _ = build(system=[timer("sibyl-retrain-equities.timer")])
        cal = by_section(probe)["calendar"]
        assert cal.measured["retrain_timers"]["sibyl-retrain-dl-experts.timer"] == []
        assert "sibyl-retrain-dl-experts.timer" in (cal.inferred or "")

    def test_units_unmeasurable_makes_calendar_error_in_part(self):
        probe, _, _ = build(absent=True)
        cal = by_section(probe)["calendar"]
        assert cal.severity is Severity.ERROR
        assert cal.measured["unmeasurable"] == {"retrain_timers": "not_found"}
        assert "units section unmeasurable" in cal.measured["unmeasurable_detail"]["retrain_timers"]
        assert cal.measured["unmeasurable_count"] == 1
        # The parts that COULD be read are real, not blanked.
        assert cal.measured["civil_day"]["utc"] == "2026-09-10"
        assert cal.measured["fomc"]["next"] == "2026-09-16T18:00:00+00:00"

    def test_database_unreachable_makes_only_nfl_unmeasurable(self):
        probe, _, _ = build(db=FakeDb(raises=OSError("refused")))
        cal = by_section(probe)["calendar"]
        assert cal.severity is Severity.ERROR
        assert set(cal.measured["unmeasurable"]) == {"nfl_kickoff"}
        assert cal.measured["nfl"] == {}


# ---------------------------------------------------------------------------
# Issue #2178: the two managers disagree, both exit 0, and a dropped record
# renders exactly like an idle unit
# ---------------------------------------------------------------------------


class DanglingReference(FakeSystemd):
    """A manager that LISTS a unit it cannot load — gmk's real shape.

    `systemctl --user list-units --all 'sibyl-*'` on gmk prints
    `sibyl-tournament-crypto.timer  not-found inactive dead`: the name is
    listed, `show` answers `LoadState=not-found` for it, and both commands exit
    0. `list-unit-files` does NOT carry it, because there is no file — only a
    dangling reference from some other unit.
    """

    def __init__(self, *, dangling: dict[str, list[str]], **kw) -> None:
        super().__init__(**kw)
        self.dangling = dangling

    def __call__(self, argv: list[str], timeout: float) -> CommandResult:
        result = super().__call__(argv, timeout)
        if argv[0] != "systemctl":
            return result
        scope = "user" if "--user" in argv else "system"
        extra = self.dangling.get(scope, [])
        if not extra:
            return result
        if "list-units" in argv:
            lines = [f"{name} not-found inactive dead {name}" for name in extra]
            return CommandResult(0, stdout=result.stdout + "\n".join(lines) + "\n")
        if "show" in argv:
            # render_show already emits a not-found block for an unknown name.
            names = [a for a in argv[argv.index("show") + 1 :] if not a.startswith("-")]
            return CommandResult(
                0, stdout=render_show(names, {u["name"]: u for u in self.units[scope]})
            )
        return result


class TestScopesDisagree:
    """Parsed against the VERBATIM 2026-09-12 pair, not a hand-written pair.

    Provenance (`fixtures/README.md` carries the argv): the same three unit
    names asked of gmk's two managers within the same minute, 2026-09-12 08:38
    EDT, systemd 257.13-1~deb13u1. Both answers exit 0. The pair is the fixture
    — a single capture cannot show a disagreement, and the defect IS the
    disagreement being invisible.
    """

    SYSTEM = Path(__file__).parent / "fixtures" / "gmk_systemctl_show_system_2026-09-12.txt"
    USER = Path(__file__).parent / "fixtures" / "gmk_systemctl_show_user_2026-09-12.txt"

    DASHBOARD = "sibyl-dashboard.service"
    MLB = "sibyl-paper-mlb.service"
    TOURNAMENT = "sibyl-tournament-crypto.timer"

    def system_dump(self) -> str:
        return self.SYSTEM.read_text(encoding="utf-8")

    def user_dump(self) -> str:
        return self.USER.read_text(encoding="utf-8")

    def test_fixtures_are_the_verbatim_disagreement_they_claim(self):
        """Guard the fixtures themselves, byte-wise, before trusting any assertion on them.

        A fixture that stopped modelling the source would let every test below
        pass against the wrong bytes. Both dumps must be pure LF (systemd emits
        LF; the CRLF case below is DERIVED from these bytes on purpose), must
        carry the same three units in the same order, and must actually disagree.
        """
        for path in (self.SYSTEM, self.USER):
            raw = path.read_bytes()
            assert b"\r" not in raw, f"{path.name} is not the LF the manager emitted"
            assert raw.endswith(b"\n")
        sys_units, _, sys_nf = parse_show(self.system_dump(), "system")
        usr_units, _, usr_nf = parse_show(self.user_dump(), "user")
        # The trap, in the bytes: a live user-scope daemon, asked at system
        # scope, answers inactive/dead with an EMPTY start timestamp and rc=0.
        assert self.DASHBOARD in sys_nf, "system scope must report the dashboard not-found"
        assert "Id=sibyl-dashboard.service\nLoadState=not-found\nActiveState=inactive" in (
            self.system_dump()
        )
        assert "ExecMainStartTimestamp=\nId=sibyl-dashboard.service" in self.system_dump()
        # ...and the same trap pointing the other way, which is why the probe
        # may not simply prefer the user scope.
        assert self.TOURNAMENT in usr_nf
        assert [u.name for u in sys_units] == [self.MLB, self.TOURNAMENT]
        assert [u.name for u in usr_units] == [self.DASHBOARD, self.MLB]

    def test_a_not_found_record_is_named_not_dropped(self):
        """ "This scope has never heard of it" must not render as silence.

        Before the fix `parse_show` did `continue` on `LoadState=not-found`, so
        the dashboard left NO trace in the system-scope answer: not in `units`,
        not in `anomalies`. One fewer row, no reason given — and a missing row
        looks exactly like an idle unit.
        """
        units, anomalies, not_found = parse_show(self.system_dump(), "system")

        assert not_found == [self.DASHBOARD]
        assert self.DASHBOARD not in [u.name for u in units], (
            "a not-found unit is not a unit OF THIS SCOPE and must not be counted as one"
        )
        assert anomalies.is_clean, "a not-found record is a clean answer, not a parse anomaly"

    def test_the_probe_reports_both_scopes_and_prefers_neither(self):
        """The unit lives in both managers with different state. Both rows survive."""
        probe, _, _ = build(
            system=[unit(self.MLB, unit_file_state="disabled")],
            user=[running(self.MLB, 2955074, start="Sat 2026-09-12 04:53:20 EDT")],
            sections=("units",),
        )

        finding = probe.run()[0]
        rows = {(r["name"], r["scope"]): r for r in finding.measured["units"]}

        assert (self.MLB, "system") in rows and (self.MLB, "user") in rows, (
            "one row per (name, scope) — merging them invents a state no manager gave"
        )
        assert rows[(self.MLB, "system")]["active_state"] == "inactive"
        assert rows[(self.MLB, "user")]["active_state"] == "active"
        assert finding.measured["scope_disagreements"][self.MLB] == {
            "system": "inactive/dead",
            "user": "active/running",
        }
        assert "DISAGREE" in (finding.inferred or "")
        assert self.MLB in (finding.inferred or "")

    def test_a_unit_that_agrees_across_scopes_is_not_flagged(self):
        """The control: without it, "always disagree" would pass the test above."""
        probe, _, _ = build(
            system=[unit(self.MLB, unit_file_state="disabled")],
            user=[unit(self.MLB, unit_file_state="disabled")],
            sections=("units",),
        )

        finding = probe.run()[0]

        assert finding.measured["scope_disagreements"] == {}
        assert "DISAGREE" not in (finding.inferred or "")

    def test_a_not_found_in_one_scope_counts_as_a_disagreement(self):
        """The dashboard's real shape: absent in one manager, running in the other.

        `not-found` has to take part in the comparison, or the sharpest
        disagreement on the host — a live daemon the other scope denies exists
        — would be the one case that never reports.

        Driven through the fake manager, not by poking the snapshot: the real
        mechanism is a name `list-units --all` reports while `show` answers
        `LoadState=not-found` for it. That is exactly how gmk's user manager
        answers about `sibyl-tournament-crypto.timer` (2026-09-12, verbatim in
        `fixtures/gmk_systemctl_show_user_2026-09-12.txt`) — a dangling
        reference the manager lists but cannot load.
        """
        systemd = DanglingReference(
            dangling={"system": [self.DASHBOARD]},
            system=[],
            user=[running(self.DASHBOARD, 2902384)],
        )
        probe = StateProbe(
            sections=("units",),
            runner=systemd,
            read_text=FakeFiles({ENV_FILE: "SIBYL_A=1\n"}),
            registry_factory=FakeRegistry,
            dl_count_fn=lambda: 0,
            db=FakeDb(),
            fomc_dates=FOMC,
            now_fn=lambda: NOW,
            hostname="testhost",
            env_file=ENV_FILE,
            proc_root=PROC,
        )

        finding = probe.run()[0]

        assert finding.measured["scope_disagreements"][self.DASHBOARD] == {
            "system": "not-found",
            "user": "active/running",
        }
        assert finding.measured["load_state_not_found_by_scope"] == {"system": [self.DASHBOARD]}
        assert "LoadState=not-found" in (finding.inferred or "")
        assert "not the same as their being idle" in (finding.inferred or "")


class TestShowAnsweredWithHoles:
    """rc=0 with fewer records than units asked about — issue #2178, state probe."""

    class HollowSystemd(FakeSystemd):
        """Lists units normally, then answers `show` rc=0 with chosen stdout."""

        def __init__(self, *, show_stdout: str, **kw) -> None:
            super().__init__(**kw)
            self.show_stdout = show_stdout

        def __call__(self, argv: list[str], timeout: float) -> CommandResult:
            result = super().__call__(argv, timeout)
            if argv[0] == "systemctl" and "show" in argv:
                return CommandResult(0, stdout=self.show_stdout)
            return result

    def probe_with(self, show_stdout: str) -> StateProbe:
        systemd = self.HollowSystemd(
            show_stdout=show_stdout,
            system=[],
            user=[running("sibyl-dashboard.service", 1), running("sibyl-paper-mlb.service", 2)],
        )
        return StateProbe(
            sections=("units",),
            runner=systemd,
            read_text=FakeFiles({ENV_FILE: "SIBYL_A=1\n"}),
            registry_factory=FakeRegistry,
            dl_count_fn=lambda: 0,
            db=FakeDb(),
            fomc_dates=FOMC,
            now_fn=lambda: NOW,
            hostname="testhost",
            env_file=ENV_FILE,
            proc_root=PROC,
        )

    def test_empty_but_successful_show_is_not_an_ok_section(self):
        """`0 system + 0 user` used to be an OK line here.

        `snap.problems` is empty (the command succeeded) and `snap.units` is
        empty, so the section reported a clean census of nothing.
        """
        finding = self.probe_with("").run()[0]

        assert finding.severity is Severity.ERROR
        assert finding.measured["unanswered_count"] == 2
        assert finding.measured["show_units_unaccounted_for_by_scope"] == {"user": 2}
        assert finding.measured["unnamed_units_by_scope_best_effort"] == {
            "user": ["sibyl-dashboard.service", "sibyl-paper-mlb.service"]
        }
        assert "INCOMPLETE" in finding.headline
        assert "user scope" in finding.headline
        assert finding.measured["show_units_requested_by_scope"]["user"] == 2
        assert finding.measured["system_units"] + finding.measured["user_units"] == 0

    def test_a_partial_answer_names_the_units_that_went_missing(self):
        finding = self.probe_with(
            "MainPID=1\nExecMainStartTimestamp=\nId=sibyl-dashboard.service\n"
            "LoadState=loaded\nActiveState=active\nSubState=running\nUnitFileState=enabled\n"
        ).run()[0]

        assert finding.severity is Severity.ERROR
        assert finding.measured["show_units_unaccounted_for_by_scope"] == {"user": 1}
        assert finding.measured["unnamed_units_by_scope_best_effort"] == {
            "user": ["sibyl-paper-mlb.service"]
        }
        assert finding.measured["user_units"] == 1

    def test_a_complete_answer_leaves_the_section_ok(self):
        """The control for the two above: the check must not fire on a full answer."""
        systemd = FakeSystemd(
            system=[],
            user=[running("sibyl-dashboard.service", 1), running("sibyl-paper-mlb.service", 2)],
        )
        probe = StateProbe(
            sections=("units",),
            runner=systemd,
            read_text=FakeFiles({ENV_FILE: "SIBYL_A=1\n"}),
            registry_factory=FakeRegistry,
            dl_count_fn=lambda: 0,
            db=FakeDb(),
            fomc_dates=FOMC,
            now_fn=lambda: NOW,
            hostname="testhost",
            env_file=ENV_FILE,
            proc_root=PROC,
        )

        finding = probe.run()[0]

        assert finding.severity is Severity.OK
        assert finding.measured["unanswered_count"] == 0
        assert finding.measured["show_units_unaccounted_for_by_scope"] == {}
        assert finding.measured["unnamed_units_by_scope_best_effort"] == {}
        assert finding.measured["user_units"] == 2


class TestCarriageReturns:
    """Issue #2178 claimed CRLF inverts every reading. It does not — verified here.

    The claim was made by reading (`split_show_records` strips no ``\\r``), not by
    running. Two things already handle it, and this class pins BOTH so a future
    rewrite cannot quietly remove them:

    1. ``str.splitlines()`` consumes ``\\r\\n`` (and a lone ``\\r``) as the line
       terminator, so no value ever carries a trailing ``\\r`` out of the splitter.
    2. The probes' own runner never yields CRLF in the first place:
       ``subprocess.run(text=True)`` decodes with universal newlines.

    The CRLF input is DERIVED from the verbatim capture rather than stored,
    because systemd emits LF and a hand-made CRLF file would be an invented
    artifact posing as a capture.
    """

    FIXTURE = Path(__file__).parent / "fixtures" / "gmk_systemctl_show_user_2026-09-12.txt"

    def crlf(self) -> str:
        return self.FIXTURE.read_text(encoding="utf-8").replace("\n", "\r\n")

    def test_crlf_parses_identically_to_the_lf_capture(self):
        lf = parse_show(self.FIXTURE.read_text(encoding="utf-8"), "user")
        crlf = parse_show(self.crlf(), "user")

        assert [u.as_row() for u in crlf.units] == [u.as_row() for u in lf.units]
        assert crlf.not_found == lf.not_found == ["sibyl-tournament-crypto.timer"]
        assert crlf.anomalies == lf.anomalies

    def test_no_value_keeps_a_trailing_carriage_return(self):
        """The specific inversions #2178 predicted, each checked against the parser."""
        records, _ = split_show_records(self.crlf())

        assert records, "CRLF input must still yield records"
        for record in records:
            for key, value in record.items():
                assert "\r" not in key and "\r" not in value, (key, value)
        assert any(r.get("LoadState") == "not-found" for r in records), (
            "`LoadState == 'not-found'` must still match — a `not-found\\r` would "
            "let a phantom unit into the table"
        )
        assert all(r["Id"] == r["Id"].strip() for r in records)

    def test_is_running_survives_crlf(self):
        """`active\\r == 'active'` is False; the prediction was zero running daemons."""
        units, _, _ = parse_show(self.crlf(), "user")

        assert [u.name for u in units if u.is_running] == [
            "sibyl-dashboard.service",
            "sibyl-paper-mlb.service",
        ]

    def test_the_runner_decodes_with_universal_newlines(self):
        """The second layer: CRLF cannot reach the parser through the real runner."""
        import subprocess
        import sys

        emit = r"import sys; sys.stdout.write('A=1\r\nB=2\r\n')"
        text = subprocess.run(
            [sys.executable, "-c", emit], capture_output=True, text=True, check=False
        )
        raw = subprocess.run([sys.executable, "-c", emit], capture_output=True, check=False)

        assert raw.stdout == b"A=1\r\nB=2\r\n", "the process really did emit CRLF"
        assert text.stdout == "A=1\nB=2\n", (
            "text=True must keep decoding with universal newlines — the probes' "
            "_default_runner relies on it"
        )


class TestNotFoundIsAnsweredNotMissing:
    """A `LoadState=not-found` record is a record. It is NOT a hole.

    The PR #2200 panel's sharpest test-gap finding: drop `| set(result.not_found)`
    from the reconciliation and every not-found unit becomes a fake hole, yet
    `TestScopesDisagree` stays green — because `_not_found_clause` rides the
    unanswered branch too, so the strings it asserts still appear. This class is
    the control that mutation now fails.
    """

    def probe_with_dangling(self, scope: str, names: list[str]) -> StateProbe:
        systemd = DanglingReference(
            dangling={scope: names},
            system=[],
            user=[running("sibyl-dashboard.service", 2902384)],
        )
        return StateProbe(
            sections=("units",),
            runner=systemd,
            read_text=FakeFiles({ENV_FILE: "SIBYL_A=1\n"}),
            registry_factory=FakeRegistry,
            dl_count_fn=lambda: 0,
            db=FakeDb(),
            fomc_dates=FOMC,
            now_fn=lambda: NOW,
            hostname="testhost",
            env_file=ENV_FILE,
            proc_root=PROC,
        )

    def test_a_dangling_unit_is_reported_as_not_found_and_never_as_a_hole(self):
        finding = self.probe_with_dangling("system", ["sibyl-dashboard.service"]).run()[0]

        assert finding.measured["load_state_not_found_by_scope"] == {
            "system": ["sibyl-dashboard.service"]
        }
        assert finding.measured["unanswered_count"] == 0, (
            "the manager PRODUCED a record for it — saying 'this scope has no unit "
            "loaded for it' and 'the manager never answered' are different facts"
        )
        assert finding.measured["show_units_unaccounted_for_by_scope"] == {}
        assert finding.severity is Severity.OK
        assert "INCOMPLETE" not in finding.headline

    def test_the_requested_count_reconciles_against_records(self):
        """`requested == records accounted for + shortfall`, per scope.

        The one arithmetic a reader can redo from `measured` alone.
        """
        finding = self.probe_with_dangling("system", ["sibyl-dashboard.service"]).run()[0]
        m = finding.measured

        for scope in ("system", "user"):
            requested = m["show_units_requested_by_scope"].get(scope, 0)
            units = len([r for r in m["units"] if r["scope"] == scope])
            not_found = len(m["load_state_not_found_by_scope"].get(scope, []))
            shortfall = m["show_units_unaccounted_for_by_scope"].get(scope, 0)
            assert requested == units + not_found + shortfall, (
                f"{scope}: {requested} requested != {units} units + {not_found} "
                f"not-found + {shortfall} unaccounted for"
            )
