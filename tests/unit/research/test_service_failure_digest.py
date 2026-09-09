"""Tests for the SSL #5 service-failure digest.

Pure-logic only — the systemctl/journalctl shell-outs are integration
concerns and would need a fixture cluster. Here we exercise:

* ``extract_cause_hint`` over representative journal tails
* ``is_failure`` decision logic for each ActiveState/Type combination
* ``enqueue_for_failures`` against an in-memory stub queue, including
  the dedup path against an existing open ticket
* ``run_digest`` with monkeypatched ``gather_failures``
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from sibyl.research.service_failure_digest import (
    _KNOWN_RECURRING_ONESHOTS,
    ServiceFailure,
    enqueue_for_failures,
    extract_cause_hint,
    is_failure,
    last_failure_at,
    resolved_recurring_instances,
    run_digest,
    synthesize_cause_hint,
)


class TestExtractCauseHint:
    def test_module_not_found(self) -> None:
        lines = [
            "Starting Sibyl Foo Service",
            "Traceback (most recent call last):",
            "  File 'foo.py' line 1, in <module>",
            "ModuleNotFoundError: No module named 'pandas'",
        ]
        hint = extract_cause_hint(lines)
        assert "pandas" in hint
        assert hint.startswith("Missing Python module")

    def test_postgres_connection(self) -> None:
        lines = [
            "psycopg.OperationalError: connection to server at 'devdb01' failed",
        ]
        hint = extract_cause_hint(lines)
        assert "Postgres" in hint

    def test_permission_denied(self) -> None:
        lines = ["PermissionError: [Errno 13] Permission denied: '/var/log/sibyl.log'"]
        hint = extract_cause_hint(lines)
        assert "Permission" in hint

    def test_oom(self) -> None:
        lines = ["systemd[1]: Process killed by OOMKilled"]
        hint = extract_cause_hint(lines)
        assert "memory" in hint.lower()

    def test_address_in_use(self) -> None:
        lines = ["OSError: [Errno 98] Address already in use"]
        hint = extract_cause_hint(lines)
        assert "Port collision" in hint

    def test_status_code_fallback(self) -> None:
        # No traceback, no Python exception — but systemd reported a status.
        lines = ["sibyl-foo.service: Main process exited, code=exited, status=2/INVALIDARGUMENT"]
        hint = extract_cause_hint(lines)
        assert "status 2" in hint

    def test_borg_create_failure_surfaces_step(self) -> None:
        # OPS #1344-class trip: scripts/borg_backup.sh logs the failing step
        # explicitly. The digest must surface "borg create failed" rather than
        # the useless generic "Exited with status 2 — see journal tail".
        lines = [
            "2026-06-01T07:33:14Z [INFO] step 2/6 borg create",
            "2026-06-01T07:35:02Z [ERROR] borg create failed (exit 2) 2",
            "sibyl-borg-backup.service: Main process exited, code=exited, status=2/INVALIDARGUMENT",
        ]
        hint = extract_cause_hint(lines)
        assert "borg create failed" in hint
        assert hint.startswith("Sibyl backup step failed")
        assert "status 2" not in hint  # the precise step beats the generic fallback

    def test_pg_dump_failure_surfaces_step(self) -> None:
        lines = ["2026-06-01T07:33:14Z [ERROR] pg_dump failed 1"]
        hint = extract_cause_hint(lines)
        assert "pg_dump failed" in hint
        assert hint.startswith("Sibyl backup step failed")

    def test_borg_check_failure_surfaces_step(self) -> None:
        # The sibyl-backup (TrueNAS) twin emits "ERROR: borg check failed (exit N)".
        lines = ["ERROR: borg check failed (exit 2)"]
        hint = extract_cause_hint(lines)
        assert "borg check failed" in hint
        assert hint.startswith("Sibyl backup step failed")

    def test_borg_failure_beats_permission_denied_red_herring(self) -> None:
        # A benign borg directory-traversal "Permission denied" WARNING in the
        # tail must NOT mislabel the trip as a perms problem (the documented
        # red herring). The backup-step pattern is first, so it wins.
        lines = [
            "/home/sibyl/.claude/some-socket: Permission denied",
            "2026-06-01T07:35:02Z [ERROR] borg create failed (exit 2) 2",
        ]
        hint = extract_cause_hint(lines)
        assert "borg create failed" in hint
        assert "ReadWritePaths" not in hint

    def test_validation_set_empty_beats_generic_valueerror(self) -> None:
        # OPS #3173/#3224: retrain_sports_weekly.sh passed val_season=2026 during
        # the early-September Week-1 gap; NFLModelTrainer's temporal split then
        # raised ValueError: Validation set is empty. The specific pattern must
        # win over "Unhandled exception: ValueError" to name the empty-split root
        # cause rather than just the exception class.
        lines = [
            "Traceback (most recent call last):",
            "  File 'nfl/trainer.py', line 275, in _split",
            "ValueError: Validation set is empty — no games found for season >= 2026",
        ]
        hint = extract_cause_hint(lines)
        assert "Temporal split" in hint or "val_season" in hint
        assert "PR #2132" in hint
        assert "Unhandled exception" not in hint

    def test_unhandled_exception_class(self) -> None:
        lines = [
            "Traceback (most recent call last):",
            "  File '/x.py' line 5",
            "ValueError: something is bad",
        ]
        hint = extract_cause_hint(lines)
        assert "ValueError" in hint

    def test_ollama_error_beats_generic_traceback(self) -> None:
        # OPS_TICKET #2829: when Ollama times out, the chained traceback logged
        # by run_batch contains httpx.ReadTimeout (doesn't end in Error/Exception
        # so the generic pattern skips it) then OllamaError — without a specific
        # entry the digest would label it "Unhandled exception: OllamaError",
        # which is misleading (it IS caught) and not actionable.
        # OPS_TICKET #2908: the specific "Ollama read timeout after N" pattern now
        # wins over the generic OllamaError pattern, so the hint LEADS with the
        # read-timeout advice rather than "restart Ollama" — which survives only
        # as a conditional wedge escape hatch at the end.
        lines = [
            "Traceback (most recent call last):",
            "  File '.../httpx/_client.py', line 942, in _send_handling_auth",
            "httpx.ReadTimeout: timed out",
            "",
            "The above exception was the direct cause of the following exception:",
            "",
            "Traceback (most recent call last):",
            "  File '.../llm_batch_runner.py', line 300, in run_batch",
            "  File '.../local_client.py', line 246, in _invoke",
            "sibyl.llm.local_client.OllamaError: Ollama read timeout after 300.0s: timed out",
        ]
        hint = extract_cause_hint(lines)
        assert "Ollama" in hint
        assert "SIBYL_OLLAMA_READ_TIMEOUT" in hint  # read-timeout-specific hint
        assert hint.index("SIBYL_OLLAMA_READ_TIMEOUT") < hint.index("systemctl")
        assert "wedged" in hint
        assert "Unhandled exception" not in hint

    def test_concise_backend_error_line_matches_too(self) -> None:
        # The #1826-era panel caught that run_batch's own logger.error line —
        # "LLM backend error for item i/n: <message>" — carries NO exception
        # class name, so a pattern matching only 'OllamaError:' would cover
        # exactly the traceback format this same change stops producing.
        # This is the line the journal actually shows going forward.
        # OPS_TICKET #2908: read timeout lines now get the specific timeout hint.
        lines = [
            "2026-08-15 01:41:10 ERROR LLM backend error for item 9/82: "
            "Ollama read timeout after 300.0s: timed out",
        ]
        hint = extract_cause_hint(lines)
        assert "Ollama" in hint
        # LEADS with the timeout-specific advice: a restart is the wrong FIRST
        # move for a timeout, so it may only appear later and conditionally.
        assert "SIBYL_OLLAMA_READ_TIMEOUT" in hint
        assert hint.index("SIBYL_OLLAMA_READ_TIMEOUT") < hint.index("systemctl")
        assert "wedged" in hint  # the conditional escape hatch is still offered

    def test_ollama_connection_refused_still_gives_restart_hint(self) -> None:
        # OPS_TICKET #2908: connection-refused errors are NOT read timeouts —
        # they indicate Ollama is actually down and "restart" IS the right action.
        lines = ["OllamaError: Ollama connection refused at http://localhost:11434"]
        hint = extract_cause_hint(lines)
        assert "Ollama" in hint
        assert "systemctl" in hint

    def test_ollama_error_bare_class_name_also_matches(self) -> None:
        # Match the short form that may appear in some logging contexts.
        lines = ["OllamaError: Ollama connection refused at http://localhost:11434"]
        hint = extract_cause_hint(lines)
        assert "Ollama" in hint
        assert "systemctl" in hint

    def test_preflight_backend_down_matches_ollama_hint(self) -> None:
        # OPS_TICKET #2876: run_batch's pre-flight fast-abort path ("run_batch:
        # Ollama pre-flight failed (backend_down) — ...") was the only Ollama
        # failure format NOT matched by the pattern. A clean pre-flight abort is
        # the BEST failure mode (one log line, no 5×timeout grind), yet it
        # produced the least actionable hint — "Exited with status 2" — instead
        # of the Ollama restart/pull advice.
        lines = [
            "run_batch: Ollama pre-flight failed (backend_down) — "
            "Ollama not reachable at http://localhost:11434 (connection refused)",
        ]
        hint = extract_cause_hint(lines)
        assert "Ollama" in hint
        assert "systemctl" in hint
        assert "Exited with status" not in hint

    def test_preflight_model_missing_matches_ollama_hint(self) -> None:
        # The model_missing pre-flight path emits the same prefix format and
        # must receive the same actionable pull hint (OPS_TICKET #2876).
        lines = [
            "run_batch: Ollama pre-flight failed (model_missing) — "
            "model 'llama3.1:8b' not available in Ollama (run: ollama pull llama3.1:8b)",
        ]
        hint = extract_cause_hint(lines)
        assert "Ollama" in hint
        assert "systemctl" in hint
        assert "Exited with status" not in hint

    def test_read_timeout_hint_wins_over_generic_ollama_hint(self) -> None:
        # "Ollama read timeout after N" must match the timeout-specific pattern
        # (placed before the generic OllamaError pattern) so the hint advises
        # checking load / raising the timeout, not restarting Ollama.
        lines = ["Ollama read timeout after 300.0s: timed out"]
        hint = extract_cause_hint(lines)
        assert "SIBYL_OLLAMA_READ_TIMEOUT" in hint
        # The load/timeout advice must come FIRST; `systemctl restart ollama`
        # survives only as the explicitly conditional wedge escape hatch, so an
        # operator whose every item times out is not dead-ended.
        assert hint.index("SIBYL_OLLAMA_READ_TIMEOUT") < hint.index("systemctl")
        assert "wedged" in hint
        assert "if EVERY item times out" in hint

    def test_read_timeout_hint_wins_over_preflight_failed_hint(self) -> None:
        # Precedence artifact for the #1897 x #1872 rebase (panel F12): #1872
        # extended the generic Ollama pattern to a THIRD alternative,
        # "run_batch: Ollama pre-flight failed", and #1897 added the
        # timeout-specific pattern as a separate, earlier tuple entry. A journal
        # tail carrying BOTH a timeout-specific line AND a generic-pattern line
        # (here, the new pre-flight alternative) must still resolve to the
        # timeout-specific hint — proving the rebase kept the timeout pattern
        # ordered ahead of the full 3-alternative generic pattern, not just the
        # pre-#1872 2-alternative one.
        lines = [
            "Ollama read timeout after 300.0s: timed out",
            "run_batch: Ollama pre-flight failed (backend_down) — "
            "Ollama not reachable at http://localhost:11434 (connection refused)",
        ]
        hint = extract_cause_hint(lines)
        assert "SIBYL_OLLAMA_READ_TIMEOUT" in hint

    def test_first_match_wins(self) -> None:
        # ModuleNotFoundError pattern comes first; status code shouldn't override.
        lines = [
            "ModuleNotFoundError: No module named 'foo'",
            "status=1/FAILURE",
        ]
        hint = extract_cause_hint(lines)
        assert "Missing Python module" in hint
        assert "status 1" not in hint

    def test_empty_returns_blank(self) -> None:
        assert extract_cause_hint([]) == ""
        assert extract_cause_hint(["", "   "]) == ""

    def test_no_match_returns_blank(self) -> None:
        assert extract_cause_hint(["Service started normally."]) == ""


class TestIsFailure:
    def test_failed_state(self) -> None:
        assert is_failure({"ActiveState": "failed", "Type": "simple"}) is True

    def test_active_state(self) -> None:
        assert is_failure({"ActiveState": "active", "Type": "simple"}) is False

    def test_inactive_non_oneshot(self) -> None:
        # A regular long-running service that's inactive = down.
        assert is_failure({"ActiveState": "inactive", "Type": "simple"}) is True

    def test_oneshot_inactive_recent_is_ok(self) -> None:
        # Oneshot that exited 1 hour ago, uptime is 2 hours → ok.
        props = {
            "ActiveState": "inactive",
            "Type": "oneshot",
            "InactiveExitTimestampMonotonic": str(int(3600 * 1_000_000)),
        }
        assert is_failure(props, monotonic_now_s=7200.0) is False

    def test_oneshot_inactive_stale_is_failure(self) -> None:
        # Oneshot that exited > 24h ago → failure (timer hasn't been firing).
        props = {
            "ActiveState": "inactive",
            "Type": "oneshot",
            "InactiveExitTimestampMonotonic": str(int(60 * 1_000_000)),  # 60s after boot
        }
        # uptime = 60s + 25h.
        assert is_failure(props, monotonic_now_s=60 + 25 * 3600.0) is True

    def test_oneshot_never_ran(self) -> None:
        # Fallback path (no ``Result`` reported): a never-run oneshot on a host
        # that can't tell us the run result is still flagged conservatively.
        props = {
            "ActiveState": "inactive",
            "Type": "oneshot",
            "InactiveExitTimestampMonotonic": "0",
        }
        assert is_failure(props, monotonic_now_s=10000.0) is True

    def test_oneshot_inactive_success_result_is_not_failure(self) -> None:
        # OPS_TICKET #1742: sibyl-network-postboot.service is a *boot-triggered*
        # oneshot (Type=oneshot, WantedBy=multi-user.target, no timer). It fires
        # once per boot and then sits inactive (dead). Its last exit is routinely
        # far older than the 24h grace (uptime >> 24h), but Result=success means
        # it ran cleanly — that's its intended terminal state, NOT a stale-timer
        # failure. Result must win over the age grace so it isn't perpetually
        # re-ticketed. (With SuccessExitStatus=0 1 even a probe FAIL exits 0/1 →
        # Result=success; the JSON is the record, not an alarm — by design.)
        props = {
            "ActiveState": "inactive",
            "SubState": "dead",
            "Type": "oneshot",
            "UnitFileState": "enabled",
            "Result": "success",
            # 60s after a boot that was 25h ago → age grace would say "failure".
            "InactiveExitTimestampMonotonic": str(int(60 * 1_000_000)),
        }
        assert is_failure(props, monotonic_now_s=60 + 25 * 3600.0) is False

    def test_oneshot_success_result_never_ran_is_not_failure(self) -> None:
        # A boot-oneshot that hasn't fired yet (box not rebooted since enable)
        # reports Result=success + timestamp 0. It will run at its next trigger;
        # inactive is benign, not a failure — Result short-circuits before the
        # never-ran fallback.
        props = {
            "ActiveState": "inactive",
            "Type": "oneshot",
            "UnitFileState": "enabled",
            "Result": "success",
            "InactiveExitTimestampMonotonic": "0",
        }
        assert is_failure(props, monotonic_now_s=10000.0) is False

    def test_oneshot_inactive_nonsuccess_result_is_failure(self) -> None:
        # The conservative tail: an inactive oneshot whose last run did NOT
        # succeed (e.g. Result=exit-code without ActiveState flipping to failed)
        # is still surfaced.
        props = {
            "ActiveState": "inactive",
            "Type": "oneshot",
            "UnitFileState": "enabled",
            "Result": "exit-code",
            "InactiveExitTimestampMonotonic": str(int(60 * 1_000_000)),
        }
        assert is_failure(props, monotonic_now_s=120.0) is True

    def test_oneshot_blank_result_falls_back_to_grace(self) -> None:
        # When ``Result`` is unreported (older systemd / property unavailable),
        # behaviour is unchanged: the time-since-last-exit grace decides. Recent
        # → ok, stale → failure. Locks the fallback so the Result short-circuit
        # is purely additive.
        recent = {
            "ActiveState": "inactive",
            "Type": "oneshot",
            "InactiveExitTimestampMonotonic": str(int(3600 * 1_000_000)),
        }
        assert is_failure(recent, monotonic_now_s=7200.0) is False
        stale = {
            "ActiveState": "inactive",
            "Type": "oneshot",
            "InactiveExitTimestampMonotonic": str(int(60 * 1_000_000)),
        }
        assert is_failure(stale, monotonic_now_s=60 + 25 * 3600.0) is True

    def test_activating_is_not_failure(self) -> None:
        # Transient state — leave it alone.
        assert is_failure({"ActiveState": "activating", "Type": "simple"}) is False

    def test_inactive_disabled_is_not_failure(self) -> None:
        # OPS_TICKET #1448: sync_system_units.sh copies every unit into
        # /etc/systemd/system and daemon-reloads, but never enables them.
        # A synced-but-unenabled daemon sits at disabled + inactive (dead) —
        # intentional, not broken. Don't open a perpetual ticket for it.
        props = {"ActiveState": "inactive", "Type": "simple", "UnitFileState": "disabled"}
        assert is_failure(props) is False

    def test_inactive_masked_is_not_failure(self) -> None:
        props = {"ActiveState": "inactive", "Type": "simple", "UnitFileState": "masked"}
        assert is_failure(props) is False

    def test_inactive_static_is_not_failure(self) -> None:
        # OPS_TICKET #1734: sibyl-dx-live.service is `static` — it has no
        # [Install] block by design (ADR-002 deprecation), so `systemctl enable`
        # is impossible and it sits at static + inactive (dead) forever. That's
        # its intended idle state, exactly like disabled/masked. Flagging it
        # would re-open a perpetual, *unactionable* OPS_TICKET every run
        # (the synthesized hint even tells the operator to "enable" a unit that
        # cannot be enabled). Same class: sibyl-trader[-debian], sibyl-edge-scanner.
        props = {"ActiveState": "inactive", "Type": "simple", "UnitFileState": "static"}
        assert is_failure(props) is False

    def test_failed_static_is_still_failure(self) -> None:
        # A `static` unit that actually crashed while running (pulled in as a
        # dependency, or started by hand) surfaces as `failed`, not `inactive` —
        # and `failed` always wins. So skipping static+inactive loses no real
        # signal: a genuinely-broken static unit is still reported.
        props = {"ActiveState": "failed", "Type": "simple", "UnitFileState": "static"}
        assert is_failure(props) is True

    def test_inactive_static_oneshot_is_not_failure(self) -> None:
        # OPS_TICKET #1737: sibyl-equities-rebalance.service is a *timer-driven*
        # oneshot — the dominant static-inactive class (~19 units: ingest-*,
        # train, monitor, festina-run, …). The `.timer` carries the [Install]
        # and is what's enabled; the `.service` is `static` and sits inactive
        # (dead) between scheduled fires. The static skip must apply to oneshots
        # too, and must win *before* the oneshot-grace logic — so a never-run
        # (InactiveExitTimestampMonotonic=0) static oneshot is still idle, not a
        # stale-timer failure. Guards against narrowing the skip to "non-oneshot
        # static", which would re-ticket every scheduled oneshot between fires.
        props = {
            "ActiveState": "inactive",
            "Type": "oneshot",
            "UnitFileState": "static",
            "InactiveExitTimestampMonotonic": "0",
        }
        assert is_failure(props, monotonic_now_s=10000.0) is False

    def test_inactive_enabled_is_failure(self) -> None:
        # An *enabled* daemon that's inactive really is down — keep flagging it.
        props = {"ActiveState": "inactive", "Type": "simple", "UnitFileState": "enabled"}
        assert is_failure(props) is True

    def test_inactive_unknown_unitfilestate_is_failure(self) -> None:
        # Missing/blank UnitFileState (older systemd, or property unavailable)
        # → conservative default: still a failure, never silently swallowed.
        assert is_failure({"ActiveState": "inactive", "Type": "simple"}) is True
        assert (
            is_failure({"ActiveState": "inactive", "Type": "simple", "UnitFileState": ""}) is True
        )

    def test_disabled_oneshot_never_ran_is_not_failure(self) -> None:
        # The disabled gate applies before the oneshot-grace logic: a disabled
        # oneshot that never ran is idle on purpose, not a stale timer.
        props = {
            "ActiveState": "inactive",
            "Type": "oneshot",
            "UnitFileState": "disabled",
            "InactiveExitTimestampMonotonic": "0",
        }
        assert is_failure(props, monotonic_now_s=10000.0) is False

    def test_failed_disabled_is_still_failure(self) -> None:
        # `failed` always wins, enabled or not — someone started it and it broke.
        props = {"ActiveState": "failed", "Type": "simple", "UnitFileState": "disabled"}
        assert is_failure(props) is True

    def test_inactive_not_found_phantom_is_not_failure(self) -> None:
        # OPS_TICKET #1786 (4th in the #1736/#1741/#1755 cross-scope-phantom
        # family): sibyl-dx-paper.service is a *user*-scope unit. After the
        # cross-scope `Before=sibyl-dx-paper.service` refs were dropped from the
        # system units (#923), systemd left a lingering orphan `not-found` stub
        # that `daemon-reload` had not yet GC'd. It surfaces in the system
        # manager's `list-units --all` with the exact shape below — no unit file
        # (LoadState=not-found, UnitFileState=""), inactive/dead, Type unknown.
        # It is a phantom, not a failing daemon: there is no service here. Don't
        # ticket it (the "reinstall the unit file" hint is wrong — the unit is
        # healthy at user scope), and the dangling ref is caught at CI instead.
        props = {
            "ActiveState": "inactive",
            "SubState": "dead",
            "Type": "",
            "UnitFileState": "",
            "LoadState": "not-found",
        }
        assert is_failure(props) is False

    def test_not_found_skip_wins_even_if_enabled(self) -> None:
        # The not-found skip is keyed off LoadState, independent of
        # UnitFileState: a stale `enable` symlink can leave UnitFileState=enabled
        # while the file itself is gone (LoadState=not-found). Still a phantom,
        # still not a failure — keying off LoadState (not UnitFileState) is what
        # makes the skip robust.
        props = {
            "ActiveState": "inactive",
            "Type": "simple",
            "UnitFileState": "enabled",
            "LoadState": "not-found",
        }
        assert is_failure(props) is False

    def test_inactive_loaded_blank_unitfilestate_is_still_failure(self) -> None:
        # Guard against over-skipping: the not-found skip must key off
        # LoadState=not-found specifically, NOT a blank UnitFileState. A *loaded*
        # unit (its file exists) that is inactive with a blank/unknown
        # UnitFileState is still a genuinely-down daemon and must be ticketed.
        props = {
            "ActiveState": "inactive",
            "Type": "simple",
            "UnitFileState": "",
            "LoadState": "loaded",
        }
        assert is_failure(props) is True

    def test_inactive_bad_setting_is_still_failure(self) -> None:
        # Only `not-found` is skipped, not the whole broken-load family. A
        # `bad-setting` (or `error`) LoadState means the unit file *exists* but is
        # malformed — a real, fixable failure of a real Sibyl unit, so it must
        # still be ticketed (unlike not-found, where there is no file at all).
        for load_state in ("bad-setting", "error"):
            props = {
                "ActiveState": "inactive",
                "Type": "simple",
                "UnitFileState": "",
                "LoadState": load_state,
            }
            assert is_failure(props) is True, load_state


class TestSynthesizeCauseHint:
    """A broken unit must never yield a blank cause when one can be inferred."""

    def test_journal_hint_wins(self) -> None:
        # A concrete journal match always beats the state-based fallback.
        props = {"ActiveState": "failed", "UnitFileState": "enabled", "LoadState": "loaded"}
        tail = ["ModuleNotFoundError: No module named 'pandas'"]
        hint = synthesize_cause_hint(props=props, journal_tail=tail, unit="sibyl-foo.service")
        assert "pandas" in hint
        assert hint.startswith("Missing Python module")

    def test_ticket_1713_shape_disabled_unit(self) -> None:
        # The exact OPS_TICKET #1713 shape: a non-oneshot unit that is
        # inactive/dead with NO journal history because it was never
        # enabled. Previously cause_hint came back "" — now it's actionable.
        props = {
            "ActiveState": "inactive",
            "SubState": "dead",
            "Type": "simple",
            "UnitFileState": "disabled",
            "LoadState": "loaded",
        }
        hint = synthesize_cause_hint(
            props=props,
            journal_tail=[],
            unit="sibyl-dx-paper-earnings-straddle.service",
        )
        assert hint, "must not be blank for a never-started unit"
        assert "disabled" in hint.lower()
        assert "enable" in hint.lower()
        assert "sibyl-dx-paper-earnings-straddle.service" in hint

    def test_ticket_1738_shape_static_timer_oneshot(self) -> None:
        # The exact OPS_TICKET #1738 shape: sibyl-festina-backfill.service is a
        # `static` timer-driven oneshot (fired by sibyl-festina-backfill.timer),
        # inactive/dead with an empty journal between fires. is_failure already
        # skips static+inactive (PR #908) so it isn't ticketed — but if it ever
        # reaches the hint, that hint must NOT advise the impossible: a static
        # unit has no [Install] block and cannot be `systemctl enable`d. The
        # stale-code ticket literally said "Verify it's enabled (`systemctl
        # is-enabled <service>`)". The honest hint points at the sibling .timer.
        props = {
            "ActiveState": "inactive",
            "SubState": "dead",
            "Type": "oneshot",
            "UnitFileState": "static",
            "LoadState": "loaded",
        }
        hint = synthesize_cause_hint(
            props=props,
            journal_tail=[],
            unit="sibyl-festina-backfill.service",
        )
        assert hint, "must not be blank for a static never-run unit"
        assert "static" in hint.lower()
        # Points at the sibling .timer, not an impossible service-enable.
        assert "sibyl-festina-backfill.timer" in hint
        # Must never tell the operator to enable a unit with no [Install] block.
        assert "is-enabled sibyl-festina-backfill.service" not in hint
        assert "enable --now sibyl-festina-backfill.service" not in hint

    def test_ticket_1740_shape_static_manual_oneshot(self) -> None:
        # The exact OPS_TICKET #1740 shape: sibyl-ingest-bulk.service is a
        # `static` oneshot with NO sibling .timer — operator-/manually-triggered
        # (the lone such unit of ~21 static oneshots; all the others are
        # timer-driven). is_failure already skips static+inactive (PR #908) so it
        # isn't ticketed; the gmk ticket is pre-#908 stale-code. But if the hint
        # is reached, it must NOT imply a timer that doesn't exist — the old
        # branch advised only "check its timer", sending the operator to chase a
        # non-existent `sibyl-ingest-bulk.timer`. The honest hint names the
        # manual-trigger case and says inactive is correct when there is no timer.
        props = {
            "ActiveState": "inactive",
            "SubState": "dead",
            "Type": "oneshot",
            "UnitFileState": "static",
            "LoadState": "loaded",
        }
        hint = synthesize_cause_hint(
            props=props,
            journal_tail=[],
            unit="sibyl-ingest-bulk.service",
        )
        assert hint, "must not be blank for a static never-run unit"
        assert "static" in hint.lower()
        # Names the manual/operator-triggered sub-class, not just timer/daemon.
        assert "manual" in hint.lower()
        # Acknowledges that a manual oneshot has no timer to chase.
        assert "no timer" in hint.lower()
        # Never advise the impossible service-enable (no [Install] block).
        assert "is-enabled sibyl-ingest-bulk.service" not in hint
        assert "enable --now sibyl-ingest-bulk.service" not in hint

    def test_failed_static_unit_is_not_called_idle(self) -> None:
        # Guard the active_state condition: a `static` unit that actually
        # *failed* (e.g. missing ExecStart binary, empty journal) must not be
        # described as "idle on purpose". It falls through to the generic
        # empty-journal hint instead.
        props = {
            "ActiveState": "failed",
            "SubState": "failed",
            "Type": "oneshot",
            "UnitFileState": "static",
            "LoadState": "loaded",
        }
        hint = synthesize_cause_hint(props=props, journal_tail=[], unit="sibyl-foo.service")
        assert hint
        assert "intended idle state" not in hint

    def test_failed_empty_journal_timeout_names_timeoutstartsec(self) -> None:
        # OPS_TICKET #1743: sibyl-train.service (weekly NFL retrain, oneshot)
        # failed with an empty journal — the journal aged out before the digest
        # ran. The last run's Result survives; Result=timeout must yield a hint
        # that names TimeoutStartSec instead of the useless "No journal lines
        # captured — inspect systemctl status directly" generic fallback.
        props = {
            "ActiveState": "failed",
            "SubState": "failed",
            "Type": "oneshot",
            "UnitFileState": "static",
            "LoadState": "loaded",
            "Result": "timeout",
        }
        hint = synthesize_cause_hint(props=props, journal_tail=[], unit="sibyl-train.service")
        assert "TimeoutStartSec" in hint
        assert "SIGTERM" in hint
        # Not the generic punt.
        assert "No journal lines captured" not in hint
        # Actionable: tells the operator how to capture fresh logs.
        assert "systemctl start sibyl-train.service" in hint

    def test_failed_empty_journal_oom_names_memorymax(self) -> None:
        props = {
            "ActiveState": "failed",
            "Type": "oneshot",
            "UnitFileState": "static",
            "LoadState": "loaded",
            "Result": "oom-kill",
        }
        hint = synthesize_cause_hint(props=props, journal_tail=[], unit="sibyl-train.service")
        assert "MemoryMax" in hint
        assert "oom" in hint.lower()
        assert "No journal lines captured" not in hint

    def test_failed_empty_journal_exit_code_folds_in_status(self) -> None:
        # Result=exit-code carries the exit status in ExecMainStatus — surface it.
        props = {
            "ActiveState": "failed",
            "Type": "oneshot",
            "UnitFileState": "static",
            "LoadState": "loaded",
            "Result": "exit-code",
            "ExecMainStatus": "2",
        }
        hint = synthesize_cause_hint(props=props, journal_tail=[], unit="sibyl-train.service")
        assert "exited non-zero" in hint
        assert "status 2" in hint
        assert "systemctl start sibyl-train.service" in hint

    def test_failed_empty_journal_exit_code_known_unit_carries_recurrence_note(self) -> None:
        # OPS_TICKET #1915: sibyl-train.service re-ticketed days after the
        # 2026-06-16 run, whose root cause (the X_val_cal feature-prune mismatch,
        # OPS #1891) was already fixed by PR #985. A Type=oneshot holds `failed`
        # until its next run, so the digest re-fires on the stuck state with an
        # aged-out journal that looks like a fresh exit-1. The hint for this
        # known chronically-re-ticketing unit must carry its recurrence context
        # so the ticket is pre-triaged (stale-stuck vs genuinely-new) instead of
        # re-investigated from scratch each cycle.
        props = {
            "ActiveState": "failed",
            "SubState": "failed",
            "Type": "oneshot",
            "UnitFileState": "static",
            "LoadState": "loaded",
            "Result": "exit-code",
            "ExecMainStatus": "1",
        }
        hint = synthesize_cause_hint(props=props, journal_tail=[], unit="sibyl-train.service")
        # Base exit-code hint is preserved...
        assert "exited non-zero" in hint
        assert "status 1" in hint
        assert "systemctl start sibyl-train.service" in hint
        # ...and the unit-specific recurrence note is appended.
        assert "stuck" in hint.lower()
        assert "OPS #1891" in hint
        assert "PR #985" in hint
        assert "reset-failed" in hint
        assert "SYSTEM_UNITS_TRIAGE.md" in hint

    def test_retrain_nfl_empty_journal_carries_recurrence_note(self) -> None:
        # OPS #3224: sibyl-retrain-nfl.service stuck in `failed` after the
        # Sep-6-2026 early-Sep Week-1 gap run. The journal ages out before the
        # digest re-scans, so the hint must come from the unit's entry in
        # _KNOWN_RECURRING_ONESHOTS — not from a pattern the empty tail would
        # never match. The note must reference PR #2132 and the triage doc so
        # the operator can close without re-investigating.
        props = {
            "ActiveState": "failed",
            "SubState": "failed",
            "Type": "oneshot",
            "UnitFileState": "static",
            "LoadState": "loaded",
            "Result": "exit-code",
            "ExecMainStatus": "1",
        }
        hint = synthesize_cause_hint(props=props, journal_tail=[], unit="sibyl-retrain-nfl.service")
        assert "exited non-zero" in hint
        assert "status 1" in hint
        assert "PR #2132" in hint
        assert "OPS #3173" in hint
        assert "SYSTEM_UNITS_TRIAGE.md" in hint

    def test_failed_empty_journal_exit_code_unknown_unit_has_no_recurrence_note(self) -> None:
        # A unit not in _KNOWN_RECURRING_ONESHOTS keeps the plain exit-code hint
        # — the note is opt-in per unit, so there's no regression to the generic
        # path for the other ~hundreds of sibyl-*.service units.
        props = {
            "ActiveState": "failed",
            "SubState": "failed",
            "Type": "oneshot",
            "UnitFileState": "static",
            "LoadState": "loaded",
            "Result": "exit-code",
            "ExecMainStatus": "1",
        }
        hint = synthesize_cause_hint(props=props, journal_tail=[], unit="sibyl-other.service")
        assert "exited non-zero" in hint
        assert "status 1" in hint
        assert "OPS #1891" not in hint
        assert "reset-failed" not in hint

    def test_disabled_failed_unit_reports_exit_code_not_disabled(self) -> None:
        # OPS_TICKET #2957: sibyl-weekly-pm-letter.service is timer-triggered.
        # Only the timer is enabled; the service itself is correctly
        # UnitFileState=disabled (the [Install] block exists but systemctl enable
        # was never run — only the .timer needs enabling for timer-driven oneshots).
        # The timer fired, the script exited non-zero, and the journal aged out
        # before the OPS ticket was generated. The hint must report the EXIT CODE,
        # NOT the misleading "Unit is disabled — it won't start at boot / enable
        # it" — a disabled timer-driven service is expected, not the cause.
        props = {
            "ActiveState": "failed",
            "SubState": "failed",
            "Type": "oneshot",
            "UnitFileState": "disabled",
            "LoadState": "loaded",
            "Result": "exit-code",
            "ExecMainStatus": "1",
        }
        hint = synthesize_cause_hint(
            props=props,
            journal_tail=[],
            unit="sibyl-weekly-pm-letter.service",
        )
        assert hint
        assert "exited non-zero" in hint
        assert "status 1" in hint
        # Must NOT mis-diagnose the expected disabled state as the cause.
        assert "won't start at boot" not in hint
        assert "systemctl enable --now" not in hint

    def test_disabled_failed_unit_carries_recurrence_note_when_known(self) -> None:
        # A disabled+failed unit that IS in _KNOWN_RECURRING_ONESHOTS gets the
        # recurrence note appended, same as a static+failed known unit.
        props = {
            "ActiveState": "failed",
            "SubState": "failed",
            "Type": "oneshot",
            "UnitFileState": "disabled",
            "LoadState": "loaded",
            "Result": "exit-code",
            "ExecMainStatus": "1",
        }
        hint = synthesize_cause_hint(
            props=props,
            journal_tail=[],
            unit="sibyl-weekly-pm-letter.service",
        )
        assert "exited non-zero" in hint
        assert "status 1" in hint
        # The weekly-pm-letter recurrence note names Ollama as the root cause.
        assert "ollama" in hint.lower()
        assert "reset-failed" in hint

    def test_disabled_inactive_unit_still_gets_disabled_hint(self) -> None:
        # Guard: the fix must NOT suppress the "disabled" hint for units that
        # were never started (inactive + no result). Those genuinely need enabling.
        props = {
            "ActiveState": "inactive",
            "SubState": "dead",
            "Type": "simple",
            "UnitFileState": "disabled",
            "LoadState": "loaded",
            "Result": "",
        }
        hint = synthesize_cause_hint(
            props=props,
            journal_tail=[],
            unit="sibyl-some-daemon.service",
        )
        assert hint
        assert "disabled" in hint.lower()
        assert "enable" in hint.lower()

    def test_failed_empty_journal_signal_is_named(self) -> None:
        props = {
            "ActiveState": "failed",
            "Type": "oneshot",
            "UnitFileState": "static",
            "LoadState": "loaded",
            "Result": "signal",
        }
        hint = synthesize_cause_hint(props=props, journal_tail=[], unit="sibyl-train.service")
        assert "signal" in hint.lower()
        assert "No journal lines captured" not in hint

    def test_failed_empty_journal_unknown_result_points_at_show(self) -> None:
        # Result unreported (older systemd, property unavailable) but the unit is
        # `failed` with an empty journal: don't punt to "inspect systemctl status"
        # — point the operator at the precise `systemctl show` that reveals the
        # surviving failure class, and offer the re-run.
        props = {
            "ActiveState": "failed",
            "SubState": "failed",
            "Type": "oneshot",
            "UnitFileState": "static",
            "LoadState": "loaded",
        }
        hint = synthesize_cause_hint(props=props, journal_tail=[], unit="sibyl-train.service")
        assert hint
        assert "Result" in hint
        assert "ExecMainStatus" in hint
        assert "systemctl start sibyl-train.service" in hint
        assert "No journal lines captured" not in hint

    def test_enabled_but_never_started(self) -> None:
        # OPS_TICKET #1735: an enabled (operator opted-in) daemon that never
        # started. The hint must give the *actual* remediation — `systemctl
        # start` — not the redundant "verify it's enabled" (we already know
        # UnitFileState=enabled), so the ticket is resolvable in one command.
        props = {
            "ActiveState": "inactive",
            "SubState": "dead",
            "Type": "simple",
            "UnitFileState": "enabled",
            "LoadState": "loaded",
        }
        hint = synthesize_cause_hint(
            props=props, journal_tail=[], unit="sibyl-dx-paper-earnings-straddle.service"
        )
        assert hint
        assert "started" in hint.lower()  # "has never started"
        assert "systemctl start sibyl-dx-paper-earnings-straddle.service" in hint
        # The redundant/circular "verify it's enabled" wording is gone here —
        # we already reported the unit is enabled.
        assert "is-enabled" not in hint
        # OPS_TICKET #1785 (the same unit's THIRD recurrence): the remediation is
        # an operator action on the deploy host, not a repository change. The hint
        # must say so explicitly and tell a worker that can't run host commands to
        # hand off rather than close it with a code PR — otherwise the ticket is
        # "resolved" while the unit stays dead and re-fires next digest cycle.
        low = hint.lower()
        assert "operator action on the host" in low
        assert "hand this off" in low
        assert "not a repository change" in low

    def test_enabled_runtime_but_never_started(self) -> None:
        # `enabled-runtime` (transient enable) is the same actionable case.
        props = {
            "ActiveState": "inactive",
            "Type": "simple",
            "UnitFileState": "enabled-runtime",
        }
        hint = synthesize_cause_hint(props=props, journal_tail=[], unit="sibyl-foo.service")
        assert "systemctl start sibyl-foo.service" in hint

    def test_unknown_unitfilestate_never_started_stays_generic(self) -> None:
        # Blank/unknown UnitFileState (older systemd, property unavailable):
        # we genuinely don't know if it's enabled, so keep the conservative
        # "verify it's enabled" hint rather than asserting a `start` command.
        props = {"ActiveState": "inactive", "Type": "simple"}
        hint = synthesize_cause_hint(props=props, journal_tail=[], unit="sibyl-foo.service")
        assert hint
        assert "is-enabled" in hint
        assert "sibyl-foo.service" in hint

    def test_masked_unit(self) -> None:
        props = {"ActiveState": "inactive", "LoadState": "masked"}
        hint = synthesize_cause_hint(props=props, journal_tail=[], unit="sibyl-foo.service")
        assert "masked" in hint.lower()
        assert "unmask" in hint.lower()

    def test_not_found_unit_flags_cross_scope_phantom(self) -> None:
        # A not-found unit in Sibyl is almost always a cross-scope phantom, not a
        # deleted file (OPS #1736/#1741/#1755/#1760). The hint must steer the
        # operator to the referrer and warn against reinstalling at the wrong
        # scope (which double-fires — #317), not bare-advise "reinstall".
        props = {"ActiveState": "inactive", "LoadState": "not-found", "UnitFileState": ""}
        hint = synthesize_cause_hint(
            props=props, journal_tail=[], unit="sibyl-ingest-mlb.service"
        ).lower()
        assert "cross-scope" in hint
        assert "check_systemd_scope_crossing" in hint
        assert "do not reinstall" in hint
        assert "sibyl-ingest-mlb.service" in hint
        # The genuinely-missing reinstall fallback is preserved.
        assert "daemon-reload" in hint

    def test_load_error_unit_advises_fixing_unit_file(self) -> None:
        # ``error`` / ``bad-setting`` mean the unit file is present but malformed —
        # distinct from ``not-found`` (a phantom), so keep the fix/reinstall hint.
        for state in ("error", "bad-setting"):
            props = {"ActiveState": "inactive", "LoadState": state}
            hint = synthesize_cause_hint(
                props=props, journal_tail=[], unit="sibyl-foo.service"
            ).lower()
            assert state in hint
            assert "daemon-reload" in hint
            assert "malformed" in hint

    def test_empty_journal_no_state_info_still_actionable(self) -> None:
        # Even with nothing else to go on, never return blank for an empty journal.
        props = {"ActiveState": "inactive"}
        hint = synthesize_cause_hint(props=props, journal_tail=[], unit="sibyl-foo.service")
        assert hint
        assert "sibyl-foo.service" in hint

    def test_nonempty_journal_no_match_nonfailed_stays_blank(self) -> None:
        # Journal had content but nothing recognizable, the unit is
        # loaded+enabled and carries NO failure class → leave cause blank so
        # the operator reads the tail. (This blank-contract used to cover
        # ActiveState=failed too — that was the #1564 observability inversion:
        # a failed unit with a success-looking tail got a blank hint, letting
        # the tail certify the failure as success. Failed units now always get
        # a Result-derived verdict; see TestIssue1564ObservabilityInversion.)
        # Reachability re-checked after the #1843 widening: the blank return
        # is still production-reachable, but ONLY for is_failure-positive
        # states whose Result is success/unreported — an enabled-inactive
        # non-oneshot (this case: no Result reported, e.g. a cleanly-stopped
        # daemon) or the degraded old-systemd oneshot age path. Any inactive
        # unit whose Result names a failure class now gets the verdict instead
        # (see TestResultVerdictWidening).
        props = {"ActiveState": "inactive", "UnitFileState": "enabled", "LoadState": "loaded"}
        tail = ["Service started normally.", "Some unstructured chatter."]
        hint = synthesize_cause_hint(props=props, journal_tail=tail, unit="sibyl-foo.service")
        assert hint == ""


class TestServiceFailurePayload:
    def test_payload_includes_load_and_enable_state(self) -> None:
        f = ServiceFailure(
            unit="sibyl-dx-paper-earnings-straddle.service",
            active_state="inactive",
            sub_state="dead",
            is_oneshot=False,
            journal_tail=[],
            cause_hint="Unit is disabled — `sudo systemctl enable --now ...`",
            unit_file_state="disabled",
            load_state="loaded",
        )
        p = f.to_payload()
        assert p["unit_file_state"] == "disabled"
        assert p["load_state"] == "loaded"
        assert p["cause_hint"]
        # Backward-compat: the original keys are all still present.
        assert {
            "unit",
            "active_state",
            "sub_state",
            "is_oneshot",
            "journal_tail",
            "cause_hint",
        } <= set(p)

    def test_payload_defaults_blank_state(self) -> None:
        # Callers that don't pass the new fields still construct + serialise.
        f = ServiceFailure(
            unit="sibyl-foo.service",
            active_state="failed",
            sub_state="failed",
            is_oneshot=False,
        )
        p = f.to_payload()
        assert p["unit_file_state"] == ""
        assert p["load_state"] == ""
        # The Result/ExecMainStatus diagnostic fields default blank too.
        assert p["result"] == ""
        assert p["exec_main_status"] == ""
        # #1843 panel round (Kimi M4): journal-scope provenance defaults to the
        # conservative legacy marker — a payload that never went through the
        # invocation-scoped gather must not claim invocation scoping.
        assert p["invocation_id"] == ""
        assert p["journal_scope"] == "unscoped-legacy"

    def test_payload_carries_result_and_exec_status(self) -> None:
        # OPS_TICKET #1743: the surviving diagnostic for a failed unit whose
        # journal aged out is its last run's Result/ExecMainStatus — the payload
        # must carry the raw values so the ticket reader sees them without
        # shelling onto the box.
        f = ServiceFailure(
            unit="sibyl-train.service",
            active_state="failed",
            sub_state="failed",
            is_oneshot=True,
            journal_tail=[],
            cause_hint="Unit failed — the run exceeded its `TimeoutStartSec=` ...",
            unit_file_state="static",
            load_state="loaded",
            result="timeout",
            exec_main_status="0",
        )
        p = f.to_payload()
        assert p["result"] == "timeout"
        assert p["exec_main_status"] == "0"


class TestLastFailureAt:
    """``last_failure_at`` picks the run-completion wall-clock timestamp that
    keys 'the same physical failed-state' for the stale-recurrence dedup."""

    def test_prefers_exec_main_exit_timestamp(self) -> None:
        props = {
            "ExecMainExitTimestamp": "Tue 2026-06-16 04:00:13 EDT",
            "InactiveEnterTimestamp": "Tue 2026-06-16 04:00:14 EDT",
        }
        assert last_failure_at(props) == "Tue 2026-06-16 04:00:13 EDT"

    def test_falls_back_to_inactive_enter_timestamp(self) -> None:
        # systemd renders an unset timestamp as ``n/a`` — treat that as missing.
        props = {
            "ExecMainExitTimestamp": "n/a",
            "InactiveEnterTimestamp": "Tue 2026-06-16 04:00:14 EDT",
        }
        assert last_failure_at(props) == "Tue 2026-06-16 04:00:14 EDT"

    def test_blank_exec_main_exit_falls_back(self) -> None:
        props = {
            "ExecMainExitTimestamp": "",
            "InactiveEnterTimestamp": "Tue 2026-06-16 04:00:14 EDT",
        }
        assert last_failure_at(props) == "Tue 2026-06-16 04:00:14 EDT"

    def test_both_unset_returns_blank(self) -> None:
        both_na = {"ExecMainExitTimestamp": "n/a", "InactiveEnterTimestamp": "n/a"}
        assert last_failure_at(both_na) == ""
        assert last_failure_at({}) == ""

    def test_flows_into_payload(self) -> None:
        f = ServiceFailure(
            unit="sibyl-train.service",
            active_state="failed",
            sub_state="failed",
            is_oneshot=True,
            last_failure_at="Tue 2026-06-16 04:00:13 EDT",
        )
        assert f.to_payload()["last_failure_at"] == "Tue 2026-06-16 04:00:13 EDT"


# ─── Stub queue ─────────────────────────────────────────────────────────


@dataclass
class _StubTicket:
    ticket_id: int
    kind: str
    payload: dict[str, Any]
    status: str = "queued"


@dataclass
class _StubQueue:
    """Implements just enough of ResearchQueue's surface for the digest."""

    next_id: int = 1
    rows: list[_StubTicket] = field(default_factory=list)

    def enqueue(self, kind: str, payload: dict[str, Any], *, priority: int = 5) -> int:
        tid = self.next_id
        self.next_id += 1
        self.rows.append(_StubTicket(ticket_id=tid, kind=kind, payload=payload))
        return tid

    def list_tickets(
        self,
        *,
        status: str | None = None,
        kind: str | None = None,
        limit: int = 50,
    ) -> list[_StubTicket]:
        out = self.rows
        if status is not None:
            out = [r for r in out if r.status == status]
        if kind is not None:
            out = [r for r in out if r.kind == kind]
        return out[:limit]


class TestEnqueueForFailures:
    def test_enqueues_one_per_failure(self) -> None:
        queue = _StubQueue()
        failures = [
            ServiceFailure(
                unit="sibyl-foo.service",
                active_state="failed",
                sub_state="failed",
                is_oneshot=False,
                journal_tail=["ModuleNotFoundError: No module named 'x'"],
                cause_hint="Missing module: x",
            ),
            ServiceFailure(
                unit="sibyl-bar.service",
                active_state="inactive",
                sub_state="dead",
                is_oneshot=False,
            ),
        ]
        summary = enqueue_for_failures(failures, queue=queue)
        assert summary["enqueued"] == 2
        assert summary["skipped_existing"] == 0
        assert summary["failures"] == 2
        assert len(summary["ticket_ids"]) == 2
        assert {r.payload["unit"] for r in queue.rows} == {
            "sibyl-foo.service",
            "sibyl-bar.service",
        }

    def test_skips_existing_open_ticket(self) -> None:
        queue = _StubQueue()
        # Pre-seed an open ticket for foo.service.
        queue.rows.append(
            _StubTicket(
                ticket_id=99,
                kind="OPS_TICKET",
                payload={"unit": "sibyl-foo.service"},
                status="queued",
            )
        )
        queue.next_id = 100
        failures = [
            ServiceFailure(
                unit="sibyl-foo.service",
                active_state="failed",
                sub_state="failed",
                is_oneshot=False,
            ),
            ServiceFailure(
                unit="sibyl-bar.service",
                active_state="failed",
                sub_state="failed",
                is_oneshot=False,
            ),
        ]
        summary = enqueue_for_failures(failures, queue=queue)
        assert summary["enqueued"] == 1
        assert summary["skipped_existing"] == 1
        assert summary["skipped"] == ["sibyl-foo.service"]
        # Only bar got a new row.
        new_rows = [r for r in queue.rows if r.ticket_id >= 100]
        assert len(new_rows) == 1
        assert new_rows[0].payload["unit"] == "sibyl-bar.service"

    def test_completed_ticket_does_not_block(self) -> None:
        # A previously *completed* OPS_TICKET means the issue was fixed
        # once. If it's failing again, that's a fresh problem and gets
        # a new ticket.
        queue = _StubQueue()
        queue.rows.append(
            _StubTicket(
                ticket_id=1,
                kind="OPS_TICKET",
                payload={"unit": "sibyl-foo.service"},
                status="completed",
            )
        )
        queue.next_id = 2
        failures = [
            ServiceFailure(
                unit="sibyl-foo.service",
                active_state="failed",
                sub_state="failed",
                is_oneshot=False,
            )
        ]
        summary = enqueue_for_failures(failures, queue=queue)
        assert summary["enqueued"] == 1
        assert summary["skipped_existing"] == 0

    def test_dry_run_does_not_write(self) -> None:
        queue = _StubQueue()
        failures = [
            ServiceFailure(
                unit="sibyl-foo.service",
                active_state="failed",
                sub_state="failed",
                is_oneshot=False,
            )
        ]
        summary = enqueue_for_failures(failures, queue=queue, dry_run=True)
        assert summary["enqueued"] == 1
        assert summary["dry_run"] is True
        assert queue.rows == []

    def test_empty_failures_returns_zero(self) -> None:
        queue = _StubQueue()
        summary = enqueue_for_failures([], queue=queue)
        assert summary["enqueued"] == 0
        assert summary["failures"] == 0
        assert queue.rows == []

    def test_payload_carries_unit_file_state(self) -> None:
        queue = _StubQueue()
        failures = [
            ServiceFailure(
                unit="sibyl-options-chain.service",
                active_state="inactive",
                sub_state="dead",
                is_oneshot=False,
                unit_file_state="enabled",
            )
        ]
        enqueue_for_failures(failures, queue=queue)
        assert queue.rows[0].payload["unit_file_state"] == "enabled"


# A unit known to chronically re-ticket as a stuck oneshot failed-state. Using a
# real key keeps the tests honest; the first test pins that it's registered so a
# rename is caught here, not by silently no-op'ing the dedup.
_RECURRING_UNIT = "sibyl-train.service"


def _recurring_failure(ts: str) -> ServiceFailure:
    return ServiceFailure(
        unit=_RECURRING_UNIT,
        active_state="failed",
        sub_state="failed",
        is_oneshot=True,
        result="exit-code",
        exec_main_status="1",
        last_failure_at=ts,
    )


def _resolved_ticket(unit: str, ts: str, *, tid: int = 1, status: str = "completed"):
    return _StubTicket(
        ticket_id=tid,
        kind="OPS_TICKET",
        payload={"unit": unit, "last_failure_at": ts},
        status=status,
    )


class TestStaleRecurrenceDedup:
    """OPS #1954: a ``Type=oneshot`` holds ``failed`` until its next run, so once
    a worker closes the stale-stuck-state ticket the next scan re-fires for the
    same physical failure. Suppress that re-fire for known-recurring oneshots
    when the resolved ticket covers the *same* ``last_failure_at`` instance —
    but never suppress a genuinely-new run (new timestamp)."""

    def test_recurring_unit_is_registered(self) -> None:
        assert _RECURRING_UNIT in _KNOWN_RECURRING_ONESHOTS

    def test_retrain_nfl_is_registered(self) -> None:
        # OPS #3224: sibyl-retrain-nfl.service must be in the known-recurring
        # set so the digest can suppress re-tickets for the same stuck-failed
        # state once a worker resolves the first ticket.
        assert "sibyl-retrain-nfl.service" in _KNOWN_RECURRING_ONESHOTS

    def test_stale_recurrence_is_suppressed(self) -> None:
        ts = "Tue 2026-06-16 04:00:13 EDT"
        queue = _StubQueue()
        queue.rows.append(_resolved_ticket(_RECURRING_UNIT, ts, tid=1))
        queue.next_id = 2
        summary = enqueue_for_failures([_recurring_failure(ts)], queue=queue)
        assert summary["enqueued"] == 0
        assert summary["skipped_stale_recurrence"] == 1
        assert summary["skipped"] == [_RECURRING_UNIT]
        # No new ticket was written — only the pre-seeded resolved one remains.
        assert [r.ticket_id for r in queue.rows] == [1]

    def test_new_run_still_fires(self) -> None:
        # The prior failed-state was resolved; the oneshot has since re-run and
        # failed again (a *different* last_failure_at) — a genuinely-new failure.
        queue = _StubQueue()
        queue.rows.append(_resolved_ticket(_RECURRING_UNIT, "Tue 2026-06-16 04:00:13 EDT", tid=1))
        queue.next_id = 2
        summary = enqueue_for_failures(
            [_recurring_failure("Tue 2026-06-23 04:00:09 EDT")], queue=queue
        )
        assert summary["enqueued"] == 1
        assert summary["skipped_stale_recurrence"] == 0

    def test_first_failure_fires(self) -> None:
        # No prior ticket at all → the instance must surface once.
        queue = _StubQueue()
        summary = enqueue_for_failures(
            [_recurring_failure("Tue 2026-06-16 04:00:13 EDT")], queue=queue
        )
        assert summary["enqueued"] == 1
        assert summary["skipped_stale_recurrence"] == 0

    def test_empty_timestamp_fails_open(self) -> None:
        # A unit whose run timestamp is unknown ("") must NOT collapse onto a
        # resolved ticket that also lacks one — fail open and surface it.
        queue = _StubQueue()
        queue.rows.append(_resolved_ticket(_RECURRING_UNIT, "", tid=1))
        queue.next_id = 2
        summary = enqueue_for_failures([_recurring_failure("")], queue=queue)
        assert summary["enqueued"] == 1
        assert summary["skipped_stale_recurrence"] == 0

    def test_non_recurring_unit_not_suppressed(self) -> None:
        # Scope guard: a non-recurring unit with a resolved ticket for the same
        # instance still fires (preserves test_completed_ticket_does_not_block;
        # the general daemon path is untouched).
        ts = "Tue 2026-06-16 04:00:13 EDT"
        queue = _StubQueue()
        queue.rows.append(_resolved_ticket("sibyl-foo.service", ts, tid=1))
        queue.next_id = 2
        foo = ServiceFailure(
            unit="sibyl-foo.service",
            active_state="failed",
            sub_state="failed",
            is_oneshot=False,
            last_failure_at=ts,
        )
        summary = enqueue_for_failures([foo], queue=queue)
        assert summary["enqueued"] == 1
        assert summary["skipped_stale_recurrence"] == 0

    def test_open_ticket_takes_precedence(self) -> None:
        # An OPEN ticket for the unit dedups first (skipped_existing), so the
        # stale-recurrence branch doesn't double-count even when a resolved
        # ticket for the same instance also exists.
        ts = "Tue 2026-06-16 04:00:13 EDT"
        queue = _StubQueue()
        queue.rows.append(_resolved_ticket(_RECURRING_UNIT, ts, tid=1, status="completed"))
        queue.rows.append(_resolved_ticket(_RECURRING_UNIT, ts, tid=2, status="queued"))
        queue.next_id = 3
        summary = enqueue_for_failures([_recurring_failure(ts)], queue=queue)
        assert summary["enqueued"] == 0
        assert summary["skipped_existing"] == 1
        assert summary["skipped_stale_recurrence"] == 0

    def test_payload_carries_last_failure_at(self) -> None:
        ts = "Tue 2026-06-16 04:00:13 EDT"
        queue = _StubQueue()
        enqueue_for_failures([_recurring_failure(ts)], queue=queue)
        assert queue.rows[0].payload["last_failure_at"] == ts

    def test_dry_run_bypasses_stale_dedup(self) -> None:
        # Dry-run reports what *would* be enqueued, ignoring dedup (mirrors the
        # open-ticket dry-run behavior), and writes nothing.
        ts = "Tue 2026-06-16 04:00:13 EDT"
        queue = _StubQueue()
        queue.rows.append(_resolved_ticket(_RECURRING_UNIT, ts, tid=1))
        queue.next_id = 2
        summary = enqueue_for_failures([_recurring_failure(ts)], queue=queue, dry_run=True)
        assert summary["enqueued"] == 1
        assert summary["skipped_stale_recurrence"] == 0
        assert [r.ticket_id for r in queue.rows] == [1]

    def test_resolved_recurring_instances_scopes_to_known_units(self) -> None:
        ts = "Tue 2026-06-16 04:00:13 EDT"
        queue = _StubQueue()
        queue.rows.append(_resolved_ticket(_RECURRING_UNIT, ts, tid=1))
        # A non-recurring unit's resolved ticket must NOT enter the instance set.
        queue.rows.append(_resolved_ticket("sibyl-foo.service", ts, tid=2))
        # A recurring-unit ticket missing the timestamp is ignored (can't key it).
        queue.rows.append(
            _StubTicket(
                ticket_id=3, kind="OPS_TICKET", payload={"unit": _RECURRING_UNIT}, status="failed"
            )
        )
        assert resolved_recurring_instances(queue) == {(_RECURRING_UNIT, ts)}


class TestRunDigest:
    def test_summary_includes_unit_list(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = [
            ServiceFailure(
                unit="sibyl-edge-scanner.service",
                active_state="failed",
                sub_state="failed",
                is_oneshot=False,
                cause_hint="Missing module: pandas",
            )
        ]
        monkeypatch.setattr(
            "sibyl.research.service_failure_digest.gather_failures",
            lambda **_: fake,
        )
        queue = _StubQueue()
        summary = run_digest(queue=queue)
        assert summary["units_failing"] == ["sibyl-edge-scanner.service"]
        assert summary["enqueued"] == 1
        assert len(queue.rows) == 1
        assert queue.rows[0].kind == "OPS_TICKET"
        assert queue.rows[0].payload["cause_hint"] == "Missing module: pandas"


class TestGatherFailuresEnrichment:
    """End-to-end (mocked systemctl) regression for the OPS_TICKET #1713 shape."""

    def test_never_started_unit_gets_actionable_payload(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import sibyl.research.service_failure_digest as mod

        monkeypatch.setattr(
            mod,
            "_systemctl_list_units",
            lambda pattern: ["sibyl-dx-paper-earnings-straddle.service"],
        )
        # `enabled` (not `disabled`): #855's UnitFileState gate filters
        # synced-but-unenabled (`disabled`/`masked`) inactive units upstream in
        # `is_failure`, so the never-started case that actually reaches the
        # cause-synthesis path is an *enabled* unit the operator expects to run
        # that never started and left no journal — the #1713 blank-ticket shape.
        monkeypatch.setattr(
            mod,
            "_systemctl_show",
            lambda unit: {
                "ActiveState": "inactive",
                "SubState": "dead",
                "Type": "simple",
                "UnitFileState": "enabled",
                "LoadState": "loaded",
            },
        )
        # Empty journal — exactly the #1713 payload (`journal_tail: []`).
        monkeypatch.setattr(mod, "_journalctl_tail", lambda unit, n=50, invocation_id="": [])

        failures = mod.gather_failures()
        assert len(failures) == 1
        f = failures[0]
        assert f.unit == "sibyl-dx-paper-earnings-straddle.service"
        assert f.unit_file_state == "enabled"
        assert f.load_state == "loaded"
        # The blank-ticket defect is fixed: cause_hint is now actionable.
        assert f.cause_hint
        assert "enable" in f.cause_hint.lower()
        # OPS_TICKET #1785 (this unit's third recurrence, same payload shape):
        # the synthesized cause routes it as an operator-host action with no code
        # fix, so a worker hands off instead of closing it with a surfacing PR.
        assert "operator action on the host" in f.cause_hint.lower()
        assert "hand this off" in f.cause_hint.lower()

        payload = f.to_payload()
        assert payload["cause_hint"]
        assert payload["unit_file_state"] == "enabled"
        assert payload["load_state"] == "loaded"

    def test_static_deprecated_unit_is_not_gathered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The exact OPS_TICKET #1734 shape: sibyl-dx-live.service is
        # static + inactive (dead) with an empty journal — ADR-002-deprecated,
        # no [Install] block, never started. It must NOT be gathered as a
        # failure, so no perpetual unactionable ticket is enqueued.
        import sibyl.research.service_failure_digest as mod

        monkeypatch.setattr(mod, "_systemctl_list_units", lambda pattern: ["sibyl-dx-live.service"])
        monkeypatch.setattr(
            mod,
            "_systemctl_show",
            lambda unit: {
                "ActiveState": "inactive",
                "SubState": "dead",
                "Type": "simple",
                "UnitFileState": "static",
                "LoadState": "loaded",
            },
        )
        monkeypatch.setattr(mod, "_journalctl_tail", lambda unit, n=50, invocation_id="": [])

        assert mod.gather_failures() == []

    def test_not_found_phantom_is_not_gathered(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        # The exact OPS_TICKET #1786 shape: sibyl-dx-paper.service is a
        # *user*-scope unit, but the system-scope digest's `list-units --all`
        # still enumerated a lingering `not-found` orphan stub (left after the
        # cross-scope refs were dropped in #923, before `daemon-reload` GC'd it).
        # The payload was {sub_state: dead, load_state: not-found, active_state:
        # inactive, unit_file_state: "", journal_tail: []}. It must NOT be
        # gathered — it is a phantom, not a failing daemon — and the drop must be
        # logged so it is not silently swallowed.
        import logging

        import sibyl.research.service_failure_digest as mod

        monkeypatch.setattr(
            mod, "_systemctl_list_units", lambda pattern: ["sibyl-dx-paper.service"]
        )
        monkeypatch.setattr(
            mod,
            "_systemctl_show",
            lambda unit: {
                "ActiveState": "inactive",
                "SubState": "dead",
                "Type": "",
                "UnitFileState": "",
                "LoadState": "not-found",
            },
        )
        monkeypatch.setattr(mod, "_journalctl_tail", lambda unit, n=50, invocation_id="": [])

        with caplog.at_level(logging.WARNING):
            failures = mod.gather_failures()

        assert failures == []
        # The drop is visible in the digest's own journal, not silent.
        assert "sibyl-dx-paper.service" in caplog.text
        assert "not-found phantom" in caplog.text

    def test_failed_oneshot_rotated_journal_surfaces_result(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The exact OPS_TICKET #1743 shape: sibyl-train.service (weekly NFL
        # retrain oneshot) is `failed` + `static`, journal aged out (empty tail).
        # Unlike the #1734/#1737 static-INACTIVE idle class, a `failed` static
        # unit is a genuine failure and MUST be gathered — but its payload must
        # carry the surviving Result/ExecMainStatus and an actionable hint, not
        # the useless "No journal lines captured" punt.
        import sibyl.research.service_failure_digest as mod

        monkeypatch.setattr(mod, "_systemctl_list_units", lambda pattern: ["sibyl-train.service"])
        monkeypatch.setattr(
            mod,
            "_systemctl_show",
            lambda unit: {
                "ActiveState": "failed",
                "SubState": "failed",
                "Type": "oneshot",
                "UnitFileState": "static",
                "LoadState": "loaded",
                "Result": "timeout",
                "ExecMainStatus": "0",
            },
        )
        monkeypatch.setattr(mod, "_journalctl_tail", lambda unit, n=50, invocation_id="": [])

        failures = mod.gather_failures()
        assert len(failures) == 1
        f = failures[0]
        assert f.unit == "sibyl-train.service"
        assert f.result == "timeout"
        assert "TimeoutStartSec" in f.cause_hint
        assert "No journal lines captured" not in f.cause_hint

        payload = f.to_payload()
        assert payload["result"] == "timeout"
        assert payload["exec_main_status"] == "0"
        assert "TimeoutStartSec" in payload["cause_hint"]

    def test_static_timer_oneshot_is_not_gathered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The exact OPS_TICKET #1737 shape: sibyl-equities-rebalance.service is a
        # `static` oneshot fired monthly by sibyl-equities-rebalance.timer. The
        # ticket payload was {Type=oneshot, UnitFileState=static, inactive/dead,
        # journal_tail=[]} — a stale (pre-#908) digest re-flagged it, and the
        # cause_hint even told the operator to "verify it's enabled" a unit that
        # cannot be enabled. At HEAD it must NOT be gathered: a timer-driven
        # oneshot idle between fires is not a failure, so no perpetual
        # unactionable ticket is enqueued.
        import sibyl.research.service_failure_digest as mod

        monkeypatch.setattr(
            mod, "_systemctl_list_units", lambda pattern: ["sibyl-equities-rebalance.service"]
        )
        monkeypatch.setattr(
            mod,
            "_systemctl_show",
            lambda unit: {
                "ActiveState": "inactive",
                "SubState": "dead",
                "Type": "oneshot",
                "UnitFileState": "static",
                "LoadState": "loaded",
                "InactiveExitTimestampMonotonic": "0",
            },
        )
        monkeypatch.setattr(mod, "_journalctl_tail", lambda unit, n=50, invocation_id="": [])

        assert mod.gather_failures() == []

    def test_boot_oneshot_success_is_not_gathered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The exact OPS_TICKET #1742 shape: sibyl-network-postboot.service is an
        # *enabled* boot-triggered oneshot (WantedBy=multi-user.target, no timer)
        # that fired at boot and now sits inactive/dead with an empty journal
        # (boot logs rotated out). Unlike the #1734/#1737 static cases it is
        # `enabled`, so the static skip does NOT catch it, and the old 24h
        # oneshot grace re-ticketed it on every >24h-uptime box. Result=success
        # (modern systemd reports it) now marks it intended idle, so it must NOT
        # be gathered as a failure.
        import sibyl.research.service_failure_digest as mod

        monkeypatch.setattr(
            mod, "_systemctl_list_units", lambda pattern: ["sibyl-network-postboot.service"]
        )
        monkeypatch.setattr(
            mod,
            "_systemctl_show",
            lambda unit: {
                "ActiveState": "inactive",
                "SubState": "dead",
                "Type": "oneshot",
                "UnitFileState": "enabled",
                "LoadState": "loaded",
                "Result": "success",
                # Last exit ~weeks ago (high-uptime box) — the age grace alone
                # would (wrongly) flag this.
                "InactiveExitTimestampMonotonic": str(int(60 * 1_000_000)),
            },
        )
        monkeypatch.setattr(mod, "_journalctl_tail", lambda unit, n=50, invocation_id="": [])

        assert mod.gather_failures() == []


class TestIssue1564ObservabilityInversion:
    """#1564: the digest must never certify a FAILED run as successful.

    Observed 2026-07-27 (borg quota deadlock, evidence preserved in PR #1546):
    the ticket's ``journal_tail`` carried the 2026-07-25 run's success lines
    ("backup complete", "Deactivated successfully", "Finished…") while the live
    unit state was the 2026-07-27 05:31 ``borg create failed (exit 2)`` run.
    Two defects compound:

    1. ``_journalctl_tail`` tailed the unit's WHOLE journal (``-u <unit> -n N``
       spans invocations), so a stale window from the previous run could be
       attached as "evidence" for the current failure.
    2. ``synthesize_cause_hint`` returned "" for a failed unit whose non-empty
       tail matched no failure pattern — the success-looking tail spoke
       unchallenged, inverting the failure signal into a success certificate.

    The verdict must derive from unit result state (Result / ActiveState /
    ExecMainStatus), never from journal text; the tail is context, not verdict.
    """

    # The exact tail shape from the issue: the PRIOR run's success lines.
    _STALE_SUCCESS_TAIL = [
        "Sibyl backup complete",
        "sibyl-borg-backup-offsite.service: Deactivated successfully.",
        "Finished Sibyl borg backup (offsite).",
    ]

    _INVOCATION_ID = "0123456789abcdef0123456789abcdef"

    def test_failed_unit_with_success_looking_tail_gets_state_verdict(self) -> None:
        # The pure-logic half of the inversion: state says FAILED (exit 2),
        # tail reads as success → the hint must carry the state-derived failure
        # verdict and warn against reading the tail as success, not stay blank.
        props = {
            "ActiveState": "failed",
            "UnitFileState": "static",
            "LoadState": "loaded",
            "Result": "exit-code",
            "ExecMainStatus": "2",
        }
        hint = synthesize_cause_hint(
            props=props,
            journal_tail=self._STALE_SUCCESS_TAIL,
            unit="sibyl-borg-backup-offsite.service",
        )
        assert hint, "failed unit's hint must never be blank — the tail would certify success"
        assert "status 2" in hint
        assert "success" in hint.lower()  # the do-NOT-read-the-tail-as-success warning

    def test_failed_unit_nonexitcode_result_with_unmatched_tail_gets_verdict(self) -> None:
        # Same inversion, non-exit-code failure class: Result survives where
        # the journal lies, so the hint must name it.
        props = {
            "ActiveState": "failed",
            "UnitFileState": "enabled",
            "LoadState": "loaded",
            "Result": "oom-kill",
            "ExecMainStatus": "",
        }
        hint = synthesize_cause_hint(
            props=props,
            journal_tail=self._STALE_SUCCESS_TAIL,
            unit="sibyl-foo.service",
        )
        assert hint
        assert "MemoryMax" in hint  # the oom-kill diagnosis from _RESULT_HINTS

    # ── end-to-end: gather_failures against faked systemctl/journalctl ──

    def _fake_run(self, calls: list[list[str]], journal_lines: list[str]):
        """subprocess.run stand-in honoring systemctl show's --property list.

        Honoring ``--property=`` matters: if the implementation forgets to
        REQUEST InvocationID from systemctl show, the fake must not hand it
        back anyway — that would let the scoping test pass while production
        gets no InvocationID at all.
        """
        props = {
            "ActiveState": "failed",
            "SubState": "failed",
            "Type": "oneshot",
            "Result": "exit-code",
            "ExecMainStatus": "2",
            "UnitFileState": "static",
            "LoadState": "loaded",
            "InvocationID": self._INVOCATION_ID,
            "ExecMainExitTimestamp": "Mon 2026-07-27 05:31:00 EDT",
            "InactiveEnterTimestamp": "Mon 2026-07-27 05:31:05 EDT",
            "InactiveExitTimestampMonotonic": "12345678",
        }

        class _Result:
            returncode = 0
            stdout = ""
            stderr = ""

        def fake_run(argv, **kwargs):  # noqa: ANN001, ANN003
            calls.append(list(argv))
            r = _Result()
            if argv[0] == "systemctl" and argv[1] == "list-units":
                r.stdout = (
                    "sibyl-borg-backup-offsite.service loaded failed failed "
                    "Sibyl borg backup (offsite)\n"
                )
            elif argv[0] == "systemctl" and argv[1] == "show":
                requested = ""
                for a in argv:
                    if a.startswith("--property="):
                        requested = a[len("--property=") :]
                keys = requested.split(",") if requested else list(props)
                r.stdout = "\n".join(f"{k}={props[k]}" for k in keys if k in props)
            elif argv[0] == "journalctl":
                r.stdout = "\n".join(journal_lines)
            return r

        return fake_run

    def test_journal_tail_scoped_to_current_invocation(self, monkeypatch) -> None:
        # #1564 scope item 1: the tail must be filtered to the failing run's
        # own invocation (InvocationID from systemctl show), not a bare
        # ``-u <unit> -n N`` window that spans invocations.
        import sibyl.research.service_failure_digest as mod

        calls: list[list[str]] = []
        monkeypatch.setattr(mod.shutil, "which", lambda b: f"/usr/bin/{b}")
        monkeypatch.setattr(
            mod.subprocess,
            "run",
            self._fake_run(calls, ["The storage quota (10.00 GB) has been exceeded"]),
        )
        failures = mod.gather_failures()
        assert len(failures) == 1
        journalctl_calls = [c for c in calls if c and c[0] == "journalctl"]
        assert journalctl_calls, "journalctl must be consulted for the tail"
        flat = " ".join(journalctl_calls[0])
        assert f"_SYSTEMD_INVOCATION_ID={self._INVOCATION_ID}" in flat
        assert f"INVOCATION_ID={self._INVOCATION_ID}" in flat
        # Exactness (#1843 panel round): scoped means NO `-u` in the argv at
        # all — asserting on the full argv, not a substring of the joined
        # string, so a hybrid `-u <unit> _SYSTEMD_INVOCATION_ID=…` call (which
        # would AND the matches and still span nothing, or worse OR them and
        # re-widen the window) cannot sneak through.
        for call in journalctl_calls:
            assert "-u" not in call

    def test_borg_example_end_to_end_failure_not_certified_as_success(self, monkeypatch) -> None:
        # The issue's exact borg shape, end to end: even if the captured tail
        # STILL reads as success (pathological journald), the emitted failure's
        # cause_hint must carry the state-derived verdict — the payload can
        # never present a failed run as a healthy one.
        import sibyl.research.service_failure_digest as mod

        calls: list[list[str]] = []
        monkeypatch.setattr(mod.shutil, "which", lambda b: f"/usr/bin/{b}")
        monkeypatch.setattr(mod.subprocess, "run", self._fake_run(calls, self._STALE_SUCCESS_TAIL))
        failures = mod.gather_failures()
        assert len(failures) == 1
        f = failures[0]
        assert f.active_state == "failed"
        assert f.result == "exit-code"
        assert f.exec_main_status == "2"
        assert f.cause_hint, "blank cause_hint + success-looking tail = the #1564 inversion"
        assert "status 2" in f.cause_hint


class TestInvocationScopingDegradation:
    """#1843 panel round (OpenAI/DeepSeek HIGH, adjudicated STRICT): an empty /
    missing InvocationID must NOT fall back to the unscoped ``-u`` read.

    The unscoped window spans invocations — the exact stale-lines mechanism
    #1564 fixed — so the degraded path is an honest EMPTY tail plus a WARNING
    naming the degradation; the Result/ExecMainStatus-derived verdict carries
    the diagnosis. The ticket payload carries ``invocation_id`` + a
    ``journal_scope`` marker so an operator doesn't re-run bare
    ``journalctl -u`` and re-enter the same confusion (Kimi M4).
    """

    _INVOCATION_ID = "fedcba9876543210fedcba9876543210"

    def _fake_run(self, calls: list[list[str]], props: dict[str, str], journal_lines: list[str]):
        """subprocess.run stand-in honoring systemctl show's --property list."""

        class _Result:
            returncode = 0
            stdout = ""
            stderr = ""

        def fake_run(argv, **kwargs):  # noqa: ANN001, ANN003
            calls.append(list(argv))
            r = _Result()
            if argv[0] == "systemctl" and argv[1] == "list-units":
                r.stdout = "sibyl-train.service loaded failed failed Sibyl NFL retrain\n"
            elif argv[0] == "systemctl" and argv[1] == "show":
                requested = ""
                for a in argv:
                    if a.startswith("--property="):
                        requested = a[len("--property=") :]
                keys = requested.split(",") if requested else list(props)
                r.stdout = "\n".join(f"{k}={props[k]}" for k in keys if k in props)
            elif argv[0] == "journalctl":
                r.stdout = "\n".join(journal_lines)
            return r

        return fake_run

    _FAILED_PROPS_NO_INVOCATION = {
        "ActiveState": "failed",
        "SubState": "failed",
        "Type": "oneshot",
        "Result": "exit-code",
        "ExecMainStatus": "2",
        "UnitFileState": "static",
        "LoadState": "loaded",
        # No InvocationID: systemd didn't report the property.
    }

    def test_empty_invocation_id_returns_empty_and_never_runs_journalctl(
        self, monkeypatch, caplog
    ) -> None:
        # Direct contract on the shell-out helper: empty invocation_id →
        # [] + WARNING, and journalctl is never executed at all (so trivially
        # never with ``-u``).
        import logging

        import sibyl.research.service_failure_digest as mod

        calls: list[list[str]] = []
        monkeypatch.setattr(mod.shutil, "which", lambda b: f"/usr/bin/{b}")

        def _no_run(argv, **kwargs):  # noqa: ANN001, ANN003
            calls.append(list(argv))
            raise AssertionError("journalctl must not be executed without an InvocationID")

        monkeypatch.setattr(mod.subprocess, "run", _no_run)
        with caplog.at_level(logging.WARNING, logger="sibyl.research.service_failure_digest"):
            tail = mod._journalctl_tail("sibyl-train.service", n=50, invocation_id="")
        assert tail == []
        assert calls == []
        # The degradation is named, not silent: the warning says the read was
        # skipped and why the unscoped fallback is not used.
        assert "InvocationID" in caplog.text
        assert "sibyl-train.service" in caplog.text

    def test_missing_invocation_id_end_to_end_no_unscoped_read(self, monkeypatch) -> None:
        # gather_failures with systemctl reporting NO InvocationID: no
        # journalctl call may carry ``-u`` (full-argv assertion), the tail is
        # empty, and the Result-derived verdict still lands in the hint.
        import sibyl.research.service_failure_digest as mod

        calls: list[list[str]] = []
        monkeypatch.setattr(mod.shutil, "which", lambda b: f"/usr/bin/{b}")
        monkeypatch.setattr(
            mod.subprocess,
            "run",
            self._fake_run(calls, self._FAILED_PROPS_NO_INVOCATION, ["stale previous-run line"]),
        )
        failures = mod.gather_failures()
        assert len(failures) == 1
        f = failures[0]
        journalctl_calls = [c for c in calls if c and c[0] == "journalctl"]
        for call in journalctl_calls:
            assert "-u" not in call, f"unscoped `-u` read must not happen: {call}"
        assert journalctl_calls == [], "no InvocationID → no journal read at all"
        assert f.journal_tail == []
        # The Result-derived verdict carries the diagnosis for the empty tail.
        assert "exited non-zero" in f.cause_hint
        assert "status 2" in f.cause_hint
        # Payload provenance: no invocation scoping was available.
        payload = f.to_payload()
        assert payload["invocation_id"] == ""
        assert payload["journal_scope"] == "unscoped-legacy"

    def test_scoped_gather_stamps_invocation_provenance(self, monkeypatch) -> None:
        # With an InvocationID reported, the payload carries it plus the
        # "invocation" scope marker — the operator-facing signal that the
        # attached tail (even an empty one) covers exactly the failing run.
        import sibyl.research.service_failure_digest as mod

        props = dict(self._FAILED_PROPS_NO_INVOCATION, InvocationID=self._INVOCATION_ID)
        calls: list[list[str]] = []
        monkeypatch.setattr(mod.shutil, "which", lambda b: f"/usr/bin/{b}")
        monkeypatch.setattr(
            mod.subprocess,
            "run",
            self._fake_run(calls, props, ["Traceback (most recent call last):", "KeyError: 'x'"]),
        )
        failures = mod.gather_failures()
        assert len(failures) == 1
        payload = failures[0].to_payload()
        assert payload["invocation_id"] == self._INVOCATION_ID
        assert payload["journal_scope"] == "invocation"

    def test_payload_carries_invocation_fields(self) -> None:
        f = ServiceFailure(
            unit="sibyl-train.service",
            active_state="failed",
            sub_state="failed",
            is_oneshot=True,
            invocation_id=self._INVOCATION_ID,
            journal_scope="invocation",
        )
        p = f.to_payload()
        assert p["invocation_id"] == self._INVOCATION_ID
        assert p["journal_scope"] == "invocation"


class TestResultVerdictWidening:
    """#1843 panel round: the Result-derived verdict must reach every state
    ``is_failure`` classifies as failing — not only ``ActiveState=failed`` —
    and an empty scoped tail must be named honestly alongside the verdict
    (DeepSeek/GLM × Kimi ordering dispute, adjudicated MERGE).
    """

    _UNMATCHED_TAIL = ["Service chatter line one.", "Nothing recognizable here."]

    def test_failed_empty_tail_names_class_and_emptiness(self) -> None:
        # MERGE fix: Result=oom-kill + EMPTY scoped tail → the hint carries
        # BOTH the failure class (actionable verdict) and the no-lines note
        # (honest emptiness) — neither camp's half alone.
        props = {
            "ActiveState": "failed",
            "SubState": "failed",
            "Type": "oneshot",
            "UnitFileState": "static",
            "LoadState": "loaded",
            "Result": "oom-kill",
        }
        hint = synthesize_cause_hint(props=props, journal_tail=[], unit="sibyl-train.service")
        assert "oom" in hint.lower()  # the failure class
        assert "MemoryMax" in hint  # ...and its remediation
        assert "no journal lines captured in this invocation" in hint  # honest emptiness

    def test_result_classified_inactive_daemon_empty_tail_gets_verdict(self) -> None:
        # is_failure flags an enabled-inactive NON-oneshot as failing; when its
        # Result carries a failure class the hint must be the Result-derived
        # verdict — not the "never started / enable --now" guess, which is a
        # lie for a unit that ran and died.
        props = {
            "ActiveState": "inactive",
            "SubState": "dead",
            "Type": "simple",
            "UnitFileState": "enabled",
            "LoadState": "loaded",
            "Result": "oom-kill",
        }
        assert is_failure(props) is True
        hint = synthesize_cause_hint(props=props, journal_tail=[], unit="sibyl-foo.service")
        assert "MemoryMax" in hint
        assert "no journal lines captured in this invocation" in hint
        assert "never started" not in hint

    def test_result_classified_inactive_daemon_unmatched_tail_gets_verdict(self) -> None:
        # Same widening for the non-empty pattern-less tail: pre-#1843 this
        # fell through to the blank return, letting the tail speak unchallenged
        # for a unit is_failure had already classified as failing.
        props = {
            "ActiveState": "inactive",
            "SubState": "dead",
            "Type": "simple",
            "UnitFileState": "enabled",
            "LoadState": "loaded",
            "Result": "oom-kill",
        }
        assert is_failure(props) is True
        hint = synthesize_cause_hint(
            props=props, journal_tail=self._UNMATCHED_TAIL, unit="sibyl-foo.service"
        )
        assert hint, "a Result-classified failing unit must never get a blank hint"
        assert "MemoryMax" in hint
        assert "success" in hint.lower()  # the do-not-read-the-tail-as-success caveat

    def test_result_classified_inactive_oneshot_empty_tail_gets_verdict(self) -> None:
        # The inactive-oneshot failure leg of is_failure (non-success Result,
        # e.g. an enabled boot-oneshot): same verdict path, exit status folded in.
        props = {
            "ActiveState": "inactive",
            "SubState": "dead",
            "Type": "oneshot",
            "UnitFileState": "enabled",
            "LoadState": "loaded",
            "Result": "exit-code",
            "ExecMainStatus": "1",
        }
        assert is_failure(props) is True
        hint = synthesize_cause_hint(props=props, journal_tail=[], unit="sibyl-postboot.service")
        assert "exited non-zero" in hint
        assert "status 1" in hint
        assert "never started" not in hint

    def test_cleanly_stopped_daemon_unmatched_tail_still_blank(self) -> None:
        # Reachability of the terminal ``return ""`` (OpenAI sub-point): an
        # enabled-inactive non-oneshot with Result=success (a cleanly-stopped
        # daemon) is still is_failure-positive but carries NO failure class —
        # there the tail is the best evidence, so the hint stays blank and the
        # operator reads the attached tail. This pins the blank return as
        # production-reachable, deliberately.
        props = {
            "ActiveState": "inactive",
            "SubState": "dead",
            "Type": "simple",
            "UnitFileState": "enabled",
            "LoadState": "loaded",
            "Result": "success",
        }
        assert is_failure(props) is True
        hint = synthesize_cause_hint(
            props=props, journal_tail=self._UNMATCHED_TAIL, unit="sibyl-foo.service"
        )
        assert hint == ""
