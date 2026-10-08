"""#2492's ratchet: no NEW `cmd | grep -q` in a shell script that sets pipefail.

`grep -q` exits at its first match. A producer still writing then takes SIGPIPE (141),
and under pipefail the pipeline reads FALSE: "matched" becomes "no match". On a large
input that fails OPEN wherever the match means "act" or "refuse" (#2495's deploy gates;
#2492's predicate hook, worktree-gc, branch guard, auto_commit's secret check).

The fix is to drain: `… | grep -E re >/dev/null` reads all of its input, so the producer
never takes SIGPIPE. Every `| grep -q` still present is either fixed or listed in
ALLOWLIST with the reviewed reason its input stays small. The list is a multiset (#2502
panel F3): a new copy of a listed line fails, a fixed or removed copy fails as stale, and
a line that only moves still passes.

Known limits of the detector (a regex; #2502 panel): it does not see a word before the
consumer (`LC_ALL=C grep`, `command grep`, `2>/dev/null grep`, a quoted `'grep'`) or
`{ grep -q …; }`; a comment between the pipe and the consumer, or a continuation inside a
word; grep options after an argument (`-e p -q`) or a quoted `"-q"`; `egrep`/`fgrep`. Quote
state starts fresh on each physical line, so a `#` inside a multi-line '…' or a heredoc
could hide a site. A site continued with `\\` is keyed on the pipe's physical line, so its
consumer and any `||` on later lines lie outside the key. A subshell or an escaped name
(`| ( grep -q … )`, `| \\grep`) is not seen. False positives (quoted prose, heredoc bodies)
fail closed into the allowlist. A file that is not UTF-8 is still scanned: it decodes with
`surrogateescape`, never skipped (#2502 panel R3-4).
"""

from __future__ import annotations

import re
import subprocess
from collections import Counter
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]

# `set` with `-o pipefail` (or `-…o pipefail`) anywhere in the statement, not only at a
# line start, so `( set -o pipefail; … )` and `set -o errexit -o pipefail` count (#2502
# panel F6). A false hit only adds a file to the scan.
_PIPEFAIL = re.compile(r"\bset\b[^\n;#]*?-[A-Za-z]*o[ \t]+pipefail\b")
# A line continuation: `\` then a newline, not an escaped backslash before one.
_CONTINUATION = re.compile(r"(?<!\\)\\\n")
# One pipe or `|&` (never `||`), optional whitespace or newlines, an optional path
# (`/usr/bin/grep`), then grep and its option tokens (#2502 panel F4, F7).
_PIPE_GREP = re.compile(
    r"(?<!\|)\|&?(?!\|)[ \t\n]*(?:[^\s|;&<>()]*/)?grep((?:[ \t]+--?[A-Za-z][-A-Za-z=0-9]*)*)"
)
# A word starts after one of these, so a `#` right after one opens a comment.
_WORD_BREAK = " \t;&|()<>"


def _is_quiet(options: str) -> bool:
    for token in options.split():
        if token == "--quiet" or token == "--silent":
            return True
        if re.fullmatch(r"-[A-Za-z]+", token) and "q" in token[1:]:
            return True
    return False


def _comment_start(line: str) -> int | None:
    """Index of the `#` that opens a comment on `line`, or None. A `#` inside '…' or "…",
    escaped (`\\#`), or inside a word (`x#y`) opens nothing."""
    quote = None
    i = 0
    while i < len(line):
        c = line[i]
        if quote == "'":
            if c == "'":
                quote = None
        elif c == "\\":
            i += 2
            continue
        elif quote == '"':
            if c == '"':
                quote = None
        elif c in "'\"":
            quote = c
        elif c == "#" and (i == 0 or line[i - 1] in _WORD_BREAK):
            return i
        i += 1
    return None


def find_grep_q(text: str) -> list[tuple[int, str]]:
    """(line number, stripped line) of each `| grep -q…` in a script, comments excluded.

    Each continuation becomes two spaces first, so a `\\`-newline anywhere between the pipe
    and grep's options reads as whitespace, and every offset still maps to its source line.
    """
    norm = _CONTINUATION.sub("  ", text)
    found = []
    for m in _PIPE_GREP.finditer(norm):
        if not _is_quiet(m.group(1)):
            continue
        start = text.rfind("\n", 0, m.start()) + 1
        line_end = text.find("\n", m.start())
        line = text[start : line_end if line_end != -1 else len(text)]
        comment = _comment_start(line)
        if comment is not None and comment < m.start() - start:
            continue  # the pipe is inside a comment
        found.append((text.count("\n", 0, m.start()) + 1, line.strip()))
    return found


def _shell_scripts() -> list[str]:
    files = subprocess.run(
        ["git", "-C", str(_REPO), "ls-files"], capture_output=True, text=True, check=True
    ).stdout.split()
    out = []
    for f in files:
        path = _REPO / f
        if not path.is_file():
            continue
        if f.endswith((".sh", ".bash")):
            out.append(f)
            continue
        try:
            first = path.open("rb").readline(200)
        except OSError:
            continue
        if first.startswith(b"#!") and (b"bash" in first or first.rstrip().endswith(b"/sh")):
            out.append(f)
    return out


def sites_in(path: Path, finder) -> list[tuple[int, str]]:
    """`finder`'s sites in one script, or none if it never sets pipefail. Bytes that are not
    UTF-8 decode with `surrogateescape`, so such a file is scanned, never skipped: a ratchet
    fails CLOSED (#2502 panel R3-4)."""
    text = path.read_text(errors="surrogateescape")
    return finder(text) if _PIPEFAIL.search(text) else []


def scan() -> dict[str, list[tuple[int, str]]]:
    hits = {}
    for f in _shell_scripts():
        found = sites_in(_REPO / f, find_grep_q)
        if found:
            hits[f] = found
    return hits


def site_counts(hits: dict[str, list[tuple[int, str]]]) -> Counter[tuple[str, str]]:
    """How many times each (path, stripped line) occurs: a multiset, never a set."""
    return Counter((f, line) for f, items in hits.items() for _, line in items)


def listed_counts(allowlist: dict[str, list[tuple[str, str]]]) -> Counter[tuple[str, str]]:
    return Counter((f, line) for f, entries in allowlist.items() for line, _ in entries)


def unreviewed(found: Counter, listed: Counter) -> list[tuple[str, str]]:
    """Each site found more often than it is listed: a new site, or a new COPY of one."""
    return sorted((found - listed).elements())


def stale(found: Counter, listed: Counter) -> list[tuple[str, str]]:
    """Each listing with no site left to match it: fixed, removed, or one copy of two gone."""
    return sorted((listed - found).elements())


#: Reviewed `| grep -q` sites whose input stays far below a pipe buffer, or whose false
#: result fails CLOSED. {path: [(stripped line, reason), …]}, one entry per site, so a line
#: present twice is listed twice. Reviewed for #2492, 2026-10-07.
_A_FEW_SERVICES = "a few running compose service names"
_HEAD_1_OR_A_FEW_NAMES = "`head -1` of ufw status, or a handful of docker container names"
_LISTENING_SOCKETS = "one host's listening TCP sockets, tens of lines; a one-off recovery script"
_LISTEN_ADDRESSES = "the LISTEN addresses after awk: tens of lines"
_ONE_CHECK_NAME = "one check name"
_ONE_DIGEST = "one 64-hex digest"
_ONE_FSTAB_OR_WORD = "findmnt's verify summary for one fstab, or one FSTYPE word"
_ONE_PROBE_REPLY = "one SSH probe's reply, a line or two"
_ONE_VALUE_OR_HEAD_20 = "one value, or a check's output cut to `head -20`"
_PSQL_ONE_ROW = (
    "psql -tc prints at most one row; a false re-runs an idempotent create, which fails loud"
)
_TEST_OUTPUT = "one test run's output (tens of lines, or `head -c 2`); a false reads as a test FAILURE, so it fails closed"
ALLOWLIST: dict[str, list[tuple[str, str]]] = {
    "deploy/bootstrap.sh": [
        (
            "sudo -u postgres psql -tc \"SELECT 1 FROM pg_roles WHERE rolname='$SIBYL_USER'\" | grep -q 1 || \\",
            _PSQL_ONE_ROW,
        ),
        (
            "sudo -u postgres psql -tc \"SELECT 1 FROM pg_database WHERE datname='sibyl'\" | grep -q 1 || \\",
            _PSQL_ONE_ROW,
        ),
    ],
    "deploy/claude-routines/02-pre-festina-check.sh": [
        ('if echo "$out" | grep -qE "$rx"; then', _ONE_VALUE_OR_HEAD_20),
        ('if echo "$ALPACA_OK" | grep -q "equity=\\$"; then', _ONE_VALUE_OR_HEAD_20),
    ],
    "deploy/scripts/install_node_exporter.sh": [
        (
            'if command -v ufw >/dev/null && ufw status 2>&1 | head -1 | grep -q "Status: active"; then',
            _HEAD_1_OR_A_FEW_NAMES,
        ),
        (
            "if docker ps --format '{{.Names}}' | grep -q '^sibyl-prometheus$'; then",
            _HEAD_1_OR_A_FEW_NAMES,
        ),
    ],
    "deploy/scripts/install_sibyl_backup.sh": [
        ('if ! echo "$SSH_PROBE" | grep -qE "borg|init|create"; then', _ONE_PROBE_REPLY),
    ],
    "scripts/install_tmpfs_tmp.sh": [
        (
            'if ! findmnt --verify --tab-file "$FSTAB" 2>&1 | grep -qE "^0 parse errors"; then',
            _ONE_FSTAB_OR_WORD,
        ),
        ("if findmnt -no FSTYPE /tmp | grep -qE '^tmpfs$'; then", _ONE_FSTAB_OR_WORD),
    ],
    "scripts/network_postboot_probe.sh": [
        (
            "if echo \"$ss_out\" | awk '$1 == \"LISTEN\" {print $4}' | grep -qE '(^|:)22$'; then",
            _LISTEN_ADDRESSES,
        ),
    ],
    "scripts/recover_2026-05-13_outage.sh": [
        ('if ss -tlnp 2>/dev/null | grep -q ":4002 "; then', _LISTENING_SOCKETS),
        (
            'ss -tlnp 2>/dev/null | grep -q ":4002 " || fail "gateway didn\'t bind :4002 in 30s — check journalctl --user -u ibgateway"',
            _LISTENING_SOCKETS,
        ),
    ],
    "scripts/rsi_run3_replay.sh": [
        ("if ! printf '%s' \"$rec\" | grep -Eq '^[0-9a-f]{64}$'; then", _ONE_DIGEST),
    ],
    "scripts/safe-merge.sh": [
        ('if [[ -n "$ADV_RE" ]] && echo "$name" | grep -qiE "$ADV_RE"; then', _ONE_CHECK_NAME),
    ],
    "scripts/sibyl-dev-bootstrap.sh": [
        (
            'if docker compose ps --status running --services 2>/dev/null | grep -qx "$PG_SERVICE"; then',
            _A_FEW_SERVICES,
        ),
    ],
    "scripts/test-session-guards.sh": [
        (
            'ck "wgc  harness-managed (.claude/worktrees) SKIPPED" 0 "$(printf \'%s\' "$wgc_out" | grep -q \'skip (harness-managed)\' && echo 0 || echo 1)"',
            _TEST_OUTPUT,
        ),
        (
            'ck "wgc  registered live session SKIPPED          " 0 "$(printf \'%s\' "$wgc_out" | grep -q \'skip (live session)\' && echo 0 || echo 1)"',
            _TEST_OUTPUT,
        ),
        (
            'ck "hyg  dry: stale+clean       WOULD REAP" 0 "$(printf \'%s\' "$hyg_dry" | grep -q \'would reap: .*stale-clean\' && echo 0 || echo 1)"',
            _TEST_OUTPUT,
        ),
        (
            'ck "hyg  dry: recent git-admin  SKIPPED   " 0 "$(printf \'%s\' "$hyg_dry" | grep -q \'skip (recent git activity): .*live-admin\' && echo 0 || echo 1)"',
            _TEST_OUTPUT,
        ),
        (
            'ck "hyg  dry: dirty tree        SKIPPED   " 0 "$(printf \'%s\' "$hyg_dry" | grep -q \'skip (DIRTY.*stale-dirty\' && echo 0 || echo 1)"',
            _TEST_OUTPUT,
        ),
        (
            'ck "hyg  dry: registered        SKIPPED   " 0 "$(printf \'%s\' "$hyg_dry" | grep -q \'skip (live session, registry): .*live-registry\' && echo 0 || echo 1)"',
            _TEST_OUTPUT,
        ),
        (
            'ck "hyg  dry: process cwd       SKIPPED   " 0 "$(printf \'%s\' "$hyg_dry" | grep -q \'skip (live session, process cwd inside): .*live-cwd\' && echo 0 || echo 1)"',
            _TEST_OUTPUT,
        ),
        (
            'ck "hook  $hook  shebang present     " 0 "$(head -c 2 "$GH/$hook" 2>/dev/null | grep -q \'^#!\' && echo 0 || echo 1)"',
            _TEST_OUTPUT,
        ),
    ],
}


def test_the_detector_flags_a_piped_grep_q_and_nothing_else():
    """Baselined before it was armed: each form it must flag, and each it must not."""
    flagged = [
        "x | grep -q y",
        "x | grep -qE y",
        "x | grep -Eq y",
        "x |\n  grep -q y",
        "x | \\\n grep -q y",
        "x | grep --quiet y",
        "x | grep -i -q y",
        "x | grep -qiE 'a|b'",
        # The #2492 panel's two escapes (OpenAI leg, both reproduced):
        # a continuation BETWEEN grep and its options,
        'printf \'%s\\n\' "$x" | grep \\\n -qE "$p"',
        "x | grep -E \\\n  -q y",
        # and a QUOTED `#` before the pipe, which is not a comment.
        "printf ' # prefix\\n%s\\n' \"$x\" | grep -q prefix",
        'echo "a # b" | grep -q b',
        "echo x#y | grep -q y",
        "echo \\# | grep -q y",
        "x | grep -q y  # a comment AFTER the grep",
        # #2502 panel: `|&` (F4) and a path-qualified grep (F7).
        "x |& grep -q y",
        "x | /usr/bin/grep -q y",
        "x | ./bin/grep -qE y",
        # #2502 panel R3-3: an option with a digit before the -q.
        "x | grep -A1 -q y",
        "x | grep -C2 -q y",
    ]
    ignored = [
        "x || grep -q y",
        'grep -q y <<<"$v"',
        "x | grep -E y >/dev/null",
        "# x | grep -q y",
        "    # x | grep -q y",
        "x | grep -c y",
        "y=1 # x | grep -q y",
        "y=1;# x | grep -q y",
        'echo "a"  # x | grep -q y',
        "echo '#' # x | grep -q y",
        "echo \\' # x | grep -q y",
        'echo "\\"" # x | grep -q y',
        "x | grepq y",
    ]
    for src in flagged:
        assert find_grep_q(src + "\n"), src
    for src in ignored:
        assert not find_grep_q(src + "\n"), src


def test_pipefail_is_found_anywhere_in_a_set_statement():
    """#2502 panel F6: not only `set -euo pipefail` at a line start."""
    for src in (
        "set -euo pipefail",
        "  set -o pipefail",
        "set -e -o pipefail",
        "set -o errexit -o pipefail",
        "( set -o pipefail; x | grep -q y )",
        "f() { set -eo pipefail; }",
    ):
        assert _PIPEFAIL.search(src), src
    for src in (
        "set -e",
        "set +o pipefail",
        "reset -o pipefail",
        "echo pipefail",
        "set -u; -o pipefail",
    ):
        assert not _PIPEFAIL.search(src), src


def test_a_script_that_is_not_utf8_is_still_scanned(tmp_path):
    """#2502 panel R3-4: a stray byte must not hide the file's sites (it was skipped)."""
    script = tmp_path / "latin1.sh"
    script.write_bytes(b"#!/usr/bin/env bash\nset -euo pipefail\n# caf\xe9\nx | grep -q y\n")
    assert sites_in(script, find_grep_q) == [(4, "x | grep -q y")]


def test_the_allowlist_is_a_multiset():
    """#2502 panel F3: a new COPY of a listed line is a new site, one copy of two removed
    is stale, and a line that only moved is neither."""
    line = "x | grep -q y"
    listed_once = listed_counts({"a.sh": [(line, "r")]})
    listed_twice = listed_counts({"a.sh": [(line, "r"), (line, "r")]})
    assert unreviewed(site_counts({"a.sh": [(3, line), (9, line)]}), listed_once) == [
        ("a.sh", line)
    ]
    assert stale(site_counts({"a.sh": [(3, line)]}), listed_twice) == [("a.sh", line)]
    moved = site_counts({"a.sh": [(42, line)]})
    assert unreviewed(moved, listed_once) == [] and stale(moved, listed_once) == []


def test_no_unreviewed_piped_grep_q_in_a_pipefail_script():
    new = unreviewed(site_counts(scan()), listed_counts(ALLOWLIST))
    assert not new, (
        "`| grep -q` under pipefail fails OPEN on a large input (#2492). Drain it "
        "(`… | grep -E re >/dev/null`), or, if its input provably stays small, add it to "
        f"ALLOWLIST with the reason: {new}"
    )


def test_every_allowlisted_site_still_exists():
    """A fixed or removed site leaves the list, so the list cannot rot."""
    gone = stale(site_counts(scan()), listed_counts(ALLOWLIST))
    assert not gone, gone


def test_the_scan_covers_the_scripts_it_must():
    """A scan that silently found nothing would pass the two tests above."""
    scripts = set(_shell_scripts())
    for f in (
        "scripts/_claude_action_predicates.sh",
        "scripts/worktree-gc.sh",
        "scripts/sibyl-branch-guard.sh",
        "deploy/claude-routines/auto_commit.sh",
        "scripts/release.sh",
        "scripts/restart_stale_daemons.sh",
    ):
        assert f in scripts, f
        assert _PIPEFAIL.search((_REPO / f).read_text()), f
    # an extensionless bash script is found by its shebang, not its name
    for f in ("deploy/post-receive", "scripts/git-hooks/pre-push"):
        assert f in scripts, f
    # No numeric floor (#2502 panel F5), and no "still holds sites" (R3-5): either fails
    # when sites are FIXED. A listed file must still be SCANNED.
    guards = "scripts/test-session-guards.sh"
    assert guards in scripts
    assert _PIPEFAIL.search((_REPO / guards).read_text())
