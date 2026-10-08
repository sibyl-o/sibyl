"""#2502's ratchet: no NEW `cmd | head` or `cmd | grep -m` in a shell script that sets pipefail.

Both consumers exit early: head once it has its lines, `grep -m N` after N matches. A
producer still writing then takes SIGPIPE (141), and under pipefail the pipeline's status
becomes 141 once the producer outruns the 64 KiB pipe buffer. That is harmless only where
nothing reads the status. Under `set -e` an assignment `x=$(… | head -1)` ends the script;
in a condition it flips; with `|| echo D` inside the substitution the value becomes
"value\\nD". 15-pipeline-audit.sh:36 was the reachable one (#2502).

The fix is to drain, `… | sed -n 1p` (or `1,20p`), which reads all of its input, or to
take the status outside the substitution, `x=$(…) || true`, when the value alone decides.
Every early-exit site still present is listed in ALLOWLIST with the reviewed reason it is
harmless. The list is a multiset (#2502 panel F3): a new copy of a listed line fails, a
fixed or removed copy fails as stale, and a line that only moves still passes. The
detector is #2492's, with its continuation and quote handling (#2492 panel), `|&` (F4) and
a path-qualified consumer (F7).

Known limits of the detector (a regex; #2502 panel): it does not see a word before the
consumer (`LC_ALL=C head`, `command head`, `2>/dev/null head`, a quoted `'head'`) or
`{ head; }`; a comment between the pipe and the consumer, or a continuation inside a word;
grep options after an argument (`-A 1 -m1`, `-e p -m1`) or a quoted `"-m1"`; `read` or
`mapfile -n`, and `tee >(head …)`; a subshell or an indirect name (`| ( head -1 )`,
`| $(…)/head`, `| \\head`). Quote state starts fresh on each physical line. A site
continued with `\\` is keyed on the pipe's physical line, so its consumer and any `||` on
later lines lie outside the key (`install_node_exporter.sh:90`/`:91`). False positives fail
closed into the allowlist: quoted prose, a `'tail|head'` alternation, heredoc bodies,
`head-tool`, `head -n -1`. A path component named head (`/opt/head/wrapper`) is not a
consumer (`(?!/)`, #2502 panel R3-6). A file that is not UTF-8 is still scanned (R3-4).
"""

from __future__ import annotations

import re

from .test_pipefail_grep_q_ratchet import (
    _CONTINUATION,
    _PIPEFAIL,
    _REPO,
    _comment_start,
    _shell_scripts,
    listed_counts,
    site_counts,
    sites_in,
    stale,
    unreviewed,
)

# One pipe or `|&` (never `||`), optional whitespace or newlines, an optional path
# (`/usr/bin/head`), then `head` as a whole word (#2502 panel F4, F7).
_PIPE_HEAD = re.compile(r"(?<!\|)\|&?(?!\|)[ \t\n]*(?:[^\s|;&<>()]*/)?head\b(?!/)")
# The same pipe, then grep and its option tokens (a stop-after-N option is checked below).
_PIPE_GREP = re.compile(
    r"(?<!\|)\|&?(?!\|)[ \t\n]*(?:[^\s|;&<>()]*/)?grep((?:[ \t]+--?[A-Za-z][-A-Za-z=0-9]*)*)"
)


def _stops_early(options: str) -> bool:
    """grep with `-m N`, `-mN`, a short cluster ending in m, or `--max-count`."""
    for token in options.split():
        if token.startswith("--max-count"):
            return True
        if re.fullmatch(r"-[A-Za-z]*m[0-9]*", token):
            return True
    return False


def find_early_exit(text: str) -> list[tuple[int, str]]:
    """(line number, stripped line) of each `| head` or `| grep -m` in a script, comments
    excluded. Continuations become two spaces first, so offsets map to source lines."""
    norm = _CONTINUATION.sub("  ", text)
    starts = [m.start() for m in _PIPE_HEAD.finditer(norm)]
    starts += [m.start() for m in _PIPE_GREP.finditer(norm) if _stops_early(m.group(1))]
    found = []
    for pos in sorted(starts):
        start = text.rfind("\n", 0, pos) + 1
        line_end = text.find("\n", pos)
        line = text[start : line_end if line_end != -1 else len(text)]
        comment = _comment_start(line)
        if comment is not None and comment < pos - start:
            continue  # the pipe is inside a comment
        found.append((text.count("\n", 0, pos) + 1, line.strip()))
    return found


def scan() -> dict[str, list[tuple[int, str]]]:
    hits = {}
    for f in _shell_scripts():
        found = sites_in(_REPO / f, find_early_exit)
        if found:
            hits[f] = found
    return hits


#: Reviewed `| head` / `| grep -m` sites: {path: [(stripped line, reason), …]}, one entry
#: per site, so a line present twice is listed twice. A site is
#: harmless when nothing reads its status, or its producer cannot outrun the 64 KiB buffer.
#: Reviewed for #2502, 2026-10-07 (gmk producers measured that day).
_NO_ERREXIT = (
    "no `set -e` and not a condition: the 141 status is never read, and the value is "
    "head's quota either way"
)
_OR_TRUE = "an `||` after the pipeline absorbs the status, and the value is head's quota either way"
_BOUNDED = (
    "a bounded producer (one value, one small file, a few units or entries): far below 64 KiB"
)
_IN_ARGUMENT = (
    "inside another command's argument or here-document: `set -e` sees that command's "
    "status, not the substitution's"
)
_ARCHIVED = "scripts/_archive: not run"
_ISSUE_2503 = (
    "#2503: this routine dies at its first failing check long before a large input matters; "
    "reviving it, this line included, is #2503 (parked until after look-1)"
)
_WEEKLY_REPORT = (
    "REPORT is six summaries each cut by tail or grep; it needs ~68 KB (head -c 2800) or "
    "~86 KB (head -c 20000), and the routine dies at :67 first (#2503)"
)
_CLAUDE_JSON = "Claude's JSON block: a SIGPIPE needs over ~266 KB (200,000 + 64 KiB)"
_OPENCLAW = (
    "openclaw is absent on gmk (2026-10-07), so this is dead there; drain or delete it with "
    "any openclaw cleanup"
)
_INSTALLER_TAIL = (
    "a one-shot installer's last line: only past ~1,500 /etc commits on a re-run, and then "
    "only its exit status"
)
ALLOWLIST: dict[str, list[tuple[str, str]]] = {
    "deploy/claude-routines/01-morning-health.sh": [
        (
            'ART_AGE_H=$(find data/festina/ -type f -name "*.json" -printf \'%T@\\n\' 2>/dev/null | sort -rn | head -1 | awk -v now=$(date +%s) \'NF {printf "%.1f", (now - $1) / 3600}\' || echo "?")',
            _BOUNDED,
        ),
        (
            'RECENT_FAILS=$(journalctl --user --since="-24 hours" --no-pager 2>&1 | grep -iE "error|exception|traceback|watchdog|oom" 2>/dev/null | grep -oE "sibyl-[a-z-]+" 2>/dev/null | sort | uniq -c | sort -rn | head -5 | sed \'s/^/  /\' || echo "  (none)")',
            _BOUNDED,
        ),
        (
            "LLM_BUDGET_PCT=$(echo \"$LLM_BUDGET\" | grep -oE '\\([0-9]+%\\)' | tr -d '()%' | head -1)",
            _BOUNDED,
        ),
    ],
    "deploy/claude-routines/02-pre-festina-check.sh": [
        ('out=$(eval "$cmd" 2>&1 | head -20)', _ISSUE_2503),
        ('checks+=("❌ $name  —  $(echo "$out" | head -1)")', _BOUNDED),
    ],
    "deploy/claude-routines/03-post-execute-review.sh": [
        (
            'GATE_VERDICT=$(echo "$EXEC_LOG" | grep -oE "Risk gate: (PASS|BLOCKED).*" | head -1 || echo "(no gate verdict found)")',
            _BOUNDED,
        ),
        (
            'BROKER=$(echo "$EXEC_LOG" | grep -oE "broker=[a-z-]+" | head -1 || echo "broker=?")',
            _BOUNDED,
        ),
    ],
    "deploy/claude-routines/04-eod-pnl.sh": [
        (
            'YEQ=$(grep "equity=" "$LOGDIR/$ROUTINE-$YESTERDAY.log" | head -1 | grep -oE \'equity=\\$[0-9,\\.]+\' | tr -d \'$,\' | cut -d= -f2 || echo "")',
            _BOUNDED,
        ),
        (
            "TOTAL_UPL=$(echo \"$ALPACA\" | grep -oE 'unrealized_pl=\\$[+-]?[0-9,\\.]+' | head -1 | tr -d '$+,' | cut -d= -f2 || echo \"0\")",
            _BOUNDED,
        ),
        ('$(echo "$ALPACA" | head -3)', _IN_ARGUMENT),
    ],
    "deploy/claude-routines/05-weekly-meta-review.sh": [
        (
            "SAFE_REPORT=$(printf '%s' \"$REPORT\" | tr -d '\\000-\\010\\013\\014\\016-\\037' | head -c 20000)",
            _WEEKLY_REPORT,
        ),
        ("| head -c 2500 || true", _OR_TRUE),
        (
            'BODY=":bar_chart: Sibyl weekly review $DATE\\n\\`\\`\\`\\n$(printf \'%s\' "$REPORT" | head -c 2800)\\n\\`\\`\\`"',
            _WEEKLY_REPORT,
        ),
    ],
    "deploy/claude-routines/07-research-audit.sh": [
        ("OUTCOME_JSON=$(awk '/^\\{/,/^\\}/' \"$CLAUDE_OUT\" | head -c 200000)", _CLAUDE_JSON),
    ],
    "deploy/claude-routines/08-research-hypothesis.sh": [
        ("OUTCOME_JSON=$(awk '/^\\{/,/^\\}/' \"$CLAUDE_OUT\" | head -c 200000)", _CLAUDE_JSON),
    ],
    "deploy/claude-routines/10-research-producer.sh": [
        ('log "stderr from scout: $(cat $LOG.scout-stderr 2>/dev/null | head -5)"', _IN_ARGUMENT),
        (
            "ARXIV_ID=$(echo \"$URL\" | grep -oE 'arxiv\\.org/(abs|pdf)/[0-9]{4}\\.[0-9]{4,5}' | sed -E 's|.*/(.*)|\\1|' | head -1)",
            _BOUNDED,
        ),
    ],
    "deploy/rollback.sh": [
        (
            'TARGET=$(ls -1dt "$RELEASES_DIR"/*/ | grep -v "$(basename "$CURRENT")" | head -1)',
            _BOUNDED,
        ),
    ],
    "deploy/scripts/install_etckeeper.sh": [
        ("etckeeper vcs log --oneline | head -3", _INSTALLER_TAIL),
    ],
    "deploy/scripts/install_node_exporter.sh": [
        (
            'if command -v ufw >/dev/null && ufw status 2>&1 | head -1 | grep -q "Status: active"; then',
            _BOUNDED,
        ),
        (
            "docker exec sibyl-prometheus wget -qO- http://localhost:9090/api/v1/targets 2>&1 | \\",
            _OR_TRUE,
        ),
        (
            'curl -s http://127.0.0.1:9100/metrics | grep -E "^(node_filesystem_avail_bytes|node_memory_MemAvailable_bytes|node_load1)" | head -5',
            _BOUNDED,
        ),
    ],
    "deploy/scripts/install_sibyl_backup.sh": [
        ("borgwarehouse@truenas-scale 'true' 2>&1 | head -c 200 || true)", _OR_TRUE),
        ("systemctl list-timers sibyl-backup.timer --no-pager | head -3", _BOUNDED),
    ],
    "deploy/scripts/install_systemd_oomd.sh": [
        ("systemd-oomd-monitor 2>/dev/null | head -8 || true", _OR_TRUE),
    ],
    "deploy/scripts/install_unbound.sh": [
        ("dig +short kalshi.com @127.0.0.1 +time=3 2>&1 | head -3 || true", _OR_TRUE),
        ('resolvectl status 2>&1 | grep -E "DNS Servers|Fallback" | head -5', _BOUNDED),
    ],
    "deploy/scripts/install_watchdog.sh": [
        ('systemctl show | grep -iE "^(RuntimeWatchdog|RebootWatchdog)" | head -3', _BOUNDED),
        (
            'ls -la /sys/class/watchdog/watchdog0/ 2>/dev/null | head -5 || echo "(/sys/class/watchdog/watchdog0 not yet populated until next boot)"',
            _OR_TRUE,
        ),
    ],
    "scripts/_archive/openclaw_raise_turn_limit.sh": [
        (
            'TARGET="$(grep -lE \'CLAUDE_LIVE_MAX_TURN_RAW_CHARS\' "$DIST_DIR"/execute.runtime-*.js 2>/dev/null | head -1 || true)"',
            _ARCHIVED,
        ),
        ('grep -nE "CLAUDE_LIVE_MAX" "$TARGET" >&2 | head -10', _ARCHIVED),
        (
            "grep -nE 'CLAUDE_LIVE_MAX_(STDOUT_BUFFER|STDERR|TURN_RAW|TURN_LINES)' \"$TARGET\" | head -10",
            _ARCHIVED,
        ),
    ],
    "scripts/_claude_compact_reinject.sh": [
        ("| head -n 1 \\", _NO_ERREXIT),
        ('emit | head -c "$TOTAL_CAP"', _NO_ERREXIT),
    ],
    "scripts/borg_restore_drill.sh": [
        ('DUMP=$(find . -name "sibyl-pg-dump-*.dump" -type f | head -1)', _NO_ERREXIT),
        ("printf '%s\\n' \"$RESTORE_LOG\" | head -5", _NO_ERREXIT),
        ('echo "$RESTORE_LOG" | grep "^pg_restore: error" | head -10', _NO_ERREXIT),
    ],
    "scripts/check-deploy-extras.sh": [
        (
            "prod_inline=$(awk '/^prod = \\[/,/^\\]/' \"$PYPROJECT\" | grep -oE 'sibyl\\[[^]]+\\]' | head -1)",
            _BOUNDED,
        ),
    ],
    "scripts/check_required_binaries.sh": [
        (
            'FAILED+=("$bin_name: \'$test_cmd\' exited $rc — $(echo "$output" | head -c 200)")',
            _NO_ERREXIT,
        ),
    ],
    "scripts/check_unit_drift.sh": [
        ("| head -3 \\", _NO_ERREXIT),
    ],
    "scripts/daily_mlb_update.sh": [
        (
            'rows="$(grep -oE \'"rows":[[:space:]]*[0-9]+\' "$tel" | grep -oE \'[0-9]+\' | head -1 || true)"',
            _OR_TRUE,
        ),
    ],
    "scripts/dashboard_audit_runner.sh": [
        ("| sed -E 's/.*: ([0-9]+)$/\\1/' | head -1 || echo 0)", _BOUNDED),
        (
            "OUTLIER_COUNT=$(echo \"$OUTLIER_LINE\" | sed -E 's/.*: ([0-9]+)$/\\1/' | head -1 || echo 0)",
            _BOUNDED,
        ),
        ("| head -$((REG_COUNT + 1)) || true", _OR_TRUE),
        ("| head -$((OUTLIER_COUNT + 1)) || true", _OR_TRUE),
    ],
    "scripts/db-sync.sh": [
        ('EXTRACTED=$(ls -d "${TMPDIR}"/sibyl-sync-* | head -1)', _BOUNDED),
    ],
    "scripts/festina_ic_alert.sh": [
        (
            'MEAN_IC=$(grep -oE "mean_ic=[+-]?[0-9]+\\.[0-9]+" "$LOG" | head -1 | cut -d= -f2)',
            _BOUNDED,
        ),
        ('N_RUNS=$(grep -oE "n_runs=[0-9]+" "$LOG" | head -1 | cut -d= -f2)', _BOUNDED),
    ],
    "scripts/gmk_network_baseline.sh": [
        ('systemctl status "$svc" --no-pager 2>&1 | head -10 >> "$OUT"', _NO_ERREXIT),
        ("systemctl status ssh --no-pager 2>&1 | head -15", _NO_ERREXIT),
        ("systemd-analyze blame 2>&1 | head -20", _NO_ERREXIT),
        ("systemd-analyze critical-chain 2>&1 | head -30", _NO_ERREXIT),
        ('{ sudo journalctl -b -p err --no-pager 2>&1 | head -50; } >> "$OUT"', _NO_ERREXIT),
        ('{ last reboot 2>&1 | head -10; } >> "$OUT"', _NO_ERREXIT),
        (
            'systemctl show 2>/dev/null | grep -iE "^(RuntimeWatchdog|RebootWatchdog)" | head -3',
            _NO_ERREXIT,
        ),
    ],
    "scripts/gmk_remote_dev_setup.sh": [
        ('log "tailscale already installed ($(tailscale version | head -1))"', _BOUNDED),
    ],
    "scripts/install_apt_reboot_policy.sh": [
        ("systemctl list-timers apt-daily-upgrade.timer --no-pager 2>&1 | head -3", _BOUNDED),
    ],
    "scripts/network_postboot_probe.sh": [
        ("iface=$(echo \"$route_out\" | grep -oP 'dev \\K\\S+' | head -1)", _NO_ERREXIT),
        ("src=$(echo \"$route_out\" | grep -oP 'src \\K\\S+' | head -1)", _NO_ERREXIT),
        ('append_result "routable_ipv4" "FAIL" "$(echo "$route_out" | head -1)"', _NO_ERREXIT),
        (
            'append_result "sshd_listen" "FAIL" "ss failed: $(echo "$ss_out" | head -1)"',
            _NO_ERREXIT,
        ),
    ],
    "scripts/openclaw_autoupdate.sh": [
        (
            "get_version() { openclaw --version 2>/dev/null | head -1 | awk '{print $2}'; }",
            _BOUNDED,
        ),
    ],
    "scripts/openclaw_healthcheck.sh": [
        (
            "loaded=$(printf '%s\\n' \"$doctor_out\" | grep -E '^\\│ +Loaded:' | head -1 | awk '{print $3}')",
            _NO_ERREXIT,
        ),
        (
            "errors=$(printf '%s\\n' \"$doctor_out\" | grep -E '^\\│ +Errors:' | head -1 | awk '{print $3}')",
            _NO_ERREXIT,
        ),
    ],
    "scripts/openclaw_patch.sh": [
        (
            "grep -rnE 'mcp__\\*|mcp__openclaw__\\*' \"$DIST_ROOT\" 2>/dev/null | head -10",
            _OPENCLAW,
        ),
    ],
    "scripts/post_boot_sanity.sh": [
        ('record "zombies" fail "$(echo "$zombie_out" | head -1)"', _NO_ERREXIT),
        ("2>/dev/null | head -3 | tr '\\n' ',' | sed 's/,$//')", _NO_ERREXIT),
    ],
    "scripts/recover_2026-05-13_outage.sh": [
        ('ok "claude CLI installed: $(claude --version 2>&1 | head -1)"', _BOUNDED),
    ],
    "scripts/restart_stale_daemons.sh": [
        (
            "cfg=\"$(printf '%s' \"$execstart\" | grep -oE -- '--config[= ]+[^ ]+' | head -1 | sed -E 's/^--config[= ]+//')\"",
            _NO_ERREXIT,
        ),
    ],
    "scripts/runner_disk_check.sh": [
        ("top=$(printf '%s\\n' \"$ranked\" | head -1)", _NO_ERREXIT),
    ],
    "scripts/setup_gh_runner_pool.sh": [
        ("systemctl --user list-units 'gh-runner*' --no-pager --no-legend | head -20", _BOUNDED),
    ],
    "scripts/setup_mac_lessons_loop.sh": [
        ('| cut -d= -f2- | tr -d "\\"\'" | head -1)', _BOUNDED),
        ('| cut -d= -f2- | tr -d "\\"\'" | head -1)', _BOUNDED),
    ],
    "scripts/setup_ssh_safe_reboot.sh": [
        (
            'tailscale status --self 2>/dev/null | head -5 || echo "(tailscale status failed)"',
            _OR_TRUE,
        ),
        (
            'sudo sshd -T 2>/dev/null | grep -E "^(clientalive|tcpkeepalive|listenaddress)" | head',
            _BOUNDED,
        ),
    ],
    "scripts/verify_release_criteria.sh": [
        (
            "| sed -n -E 's/^SCALAR_BASIS: str \\| None = \"?([A-Za-z_]+)\"?$/\\1/p' | head -1)",
            _NO_ERREXIT,
        ),
        (
            "err=$(printf '%s\\n' \"$out\" | grep -m1 -E 'ERROR|FATAL|psql:|Error' | cut -c1-160)",
            _NO_ERREXIT,
        ),
    ],
}


def test_the_detector_flags_an_early_exit_pipe_and_nothing_else():
    """Baselined before it was armed: each form it must flag, and each it must not."""
    flagged = [
        "x | head -1",
        "x | head",
        "x | head -c 10",
        "x |\n  head -n 1",
        "x | \\\n  head -1",
        "x | head -1  # a comment AFTER the head",
        "printf ' # a\\n%s\\n' \"$x\" | head -1",
        "x | grep -m1 y",
        "x | grep -m 1 y",
        "x | grep -Em1 y",
        "x | grep --max-count=1 y",
        "x | grep -E \\\n  -m1 y",
        # #2502 panel: `|&` (F4) and a path-qualified consumer (F7).
        "x |& head -1",
        "x |& grep -m1 y",
        "x | /usr/bin/head -1",
        "x | ./bin/grep -m1 y",
    ]
    ignored = [
        "x || head -1",
        "x || grep -m1 y",
        "x | /opt/head/wrapper -1",
        "# x | head -1",
        "y=1 # x | head -1",
        "echo '#' # x | head -1",
        "x | headline",
        "head -1 file",
        "x | tail -1",
        "x | sed -n 1p",
        "x | grep -c y",
        "x | grep -iw y",
    ]
    for src in flagged:
        assert find_early_exit(src + "\n"), src
    for src in ignored:
        assert not find_early_exit(src + "\n"), src


def test_no_unreviewed_early_exit_pipe_in_a_pipefail_script():
    new = unreviewed(site_counts(scan()), listed_counts(ALLOWLIST))
    assert not new, (
        "`| head` or `| grep -m` under pipefail ends a `set -e` script (or flips a "
        "condition) once its producer outruns the pipe buffer (#2502). Drain it "
        "(`… | sed -n 1p`), take the status outside (`x=$(…) || true`), or, if it is "
        f"provably harmless, add it to ALLOWLIST with the reason: {new}"
    )


def test_every_allowlisted_site_still_exists():
    """A fixed or removed site leaves the list, so the list cannot rot."""
    gone = stale(site_counts(scan()), listed_counts(ALLOWLIST))
    assert not gone, gone


def test_the_scan_covers_the_scripts_it_must():
    """A scan that silently found nothing would pass the two tests above, and the drained
    15-pipeline-audit.sh must be scanned and clean."""
    scripts = set(_shell_scripts())
    audit = "deploy/claude-routines/15-pipeline-audit.sh"
    assert audit in scripts
    assert _PIPEFAIL.search((_REPO / audit).read_text())
    assert audit not in scan()
    # No numeric floor (#2502 panel F5), and no "still holds sites" (R3-5): either fails
    # when sites are FIXED. A listed file must still be SCANNED.
    baseline = "scripts/gmk_network_baseline.sh"
    assert baseline in scripts
    assert _PIPEFAIL.search((_REPO / baseline).read_text())


def test_a_script_that_is_not_utf8_is_still_scanned(tmp_path):
    """#2502 panel R3-4: a stray byte must not hide the file's sites (it was skipped)."""
    script = tmp_path / "latin1.sh"
    script.write_bytes(b"#!/usr/bin/env bash\nset -euo pipefail\n# caf\xe9\nx | head -1\n")
    assert sites_in(script, find_early_exit) == [(4, "x | head -1")]
