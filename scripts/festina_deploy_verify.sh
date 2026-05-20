#!/bin/bash
# Festina deploy verification — runs daily after the OCaml writer +
# Python consumer chain (22:15 ET + 22:30 ET) to confirm the pipeline
# remained healthy across the most recent cycle.
#
# Output:
#   /var/log/sibyl/festina_deploy_verify_<TS>.txt  (timestamped report)
#   /var/log/sibyl/festina_deploy_verify_latest.txt → symlink to latest
#   /var/log/sibyl/festina_verify.log              (append-only history)
#
# Gathers 5 checks (writer journal, IPC artifact freshness + scores,
# consumer mode + log, futures paper trader, audit pipeline) and
# pipes them through `claude --print` for a punch-list summary.
#
# Originated as /tmp/festina_verify.sh (one-off, 2026-05-17). Moved
# here 2026-05-20 with three substantive bug-fixes:
#   1. `sudo journalctl -u <unit>` for system-scope units instead of
#      the (incorrect) `journalctl --user-unit=`.
#   2. Absolute paths for `uv` + `claude` (PATH from systemd is
#      stripped down; the interactive shell's PATH is not available).
#   3. Output under /var/log/sibyl/ so reports survive /tmp/ cleanup
#      and can be tailed by the dashboard.
#
# Runs as the sibyl user via sibyl-festina-deploy-verify.service.
# Operator can also fire ad-hoc: `bash scripts/festina_deploy_verify.sh`.

set -u  # not -e: each check is independent + we want to capture all
        # diagnostics even when a subprocess returns non-zero.

LOG_DIR="${SIBYL_VERIFY_LOG_DIR:-/var/log/sibyl}"
mkdir -p "$LOG_DIR"

TS="$(date -u +%Y%m%d_%H%M%S)"
OUT="${LOG_DIR}/festina_deploy_verify_${TS}.txt"
LATEST="${LOG_DIR}/festina_deploy_verify_latest.txt"
APPEND_LOG="${LOG_DIR}/festina_verify.log"

UV_BIN="${UV_BIN:-/home/sibyl/.local/bin/uv}"
CLAUDE_BIN="${CLAUDE_BIN:-/home/sibyl/.local/bin/claude}"
REPO="${REPO:-/home/sibyl/sibyl}"
IPC_BASE="${IPC_BASE:-/tmp/sibyl-dx}"

cd "$REPO"

# --- gather check data ----------------------------------------------------

# systemd-journal group membership lets sibyl read system-scope unit
# journals without sudo (sudo doesn't work here because the verify
# unit runs with NoNewPrivileges=yes for security).
CHECK1=$(journalctl -u sibyl-dx-festina-writer.service \
    --since '36 hours ago' --no-pager 2>&1 | tail -80)
CHECK2_LS=$(ls -la \
    "${IPC_BASE}/vol_term.json" \
    "${IPC_BASE}/vrp.json" \
    "${IPC_BASE}/stress_headroom.json" 2>&1)
CHECK2_VT=$(head -30 "${IPC_BASE}/vol_term.json" 2>&1)
CHECK2_VRP=$(head -10 "${IPC_BASE}/vrp.json" 2>&1)
CHECK2_SH=$(head -10 "${IPC_BASE}/stress_headroom.json" 2>&1)
# Consumer's bash -c ExecStart silently swallows stdout/stderr (unit
# emits zero journal entries even on successful runs — verified
# 2026-05-20 against Tue 21:33 invocation that exited 0 but produced
# nothing in the journal). Surface two independent signals so the
# verify report isn't misled by the empty journal:
#   - Last execution status (Active=inactive/dead since <ts>, exit code)
#   - Output-artifact freshness in /home/sibyl/sibyl/data/festina/
#     (consumer-written; mtime = last successful consumer fire)
CHECK3_STATUS=$(systemctl status sibyl-festina-ocaml-scoring.service \
    --no-pager 2>&1 | head -10)
CHECK3_OUTPUTS=$(ls -la \
    /home/sibyl/sibyl/data/festina/vol_term.json \
    /home/sibyl/sibyl/data/festina/vrp.json \
    /home/sibyl/sibyl/data/festina/stress_headroom.json \
    /home/sibyl/sibyl/data/festina/equities_v7.json 2>&1)
CHECK3_JOURNAL=$(journalctl -u sibyl-festina-ocaml-scoring.service \
    --since '36 hours ago' --no-pager 2>&1 | tail -40)
CHECK3="${CHECK3_STATUS}
--- consumer-written outputs (data/festina/*.json mtimes) ---
${CHECK3_OUTPUTS}
--- journal tail (will be empty until the consumer's logging bug is fixed) ---
${CHECK3_JOURNAL}"
# Futures paper trader is user-scope; readable without sudo from sibyl.
CHECK4_STATUS=$(systemctl --user status sibyl-paper-futures.service \
    --no-pager 2>&1 | head -20)
CHECK4_JOURNAL=$(journalctl --user -u sibyl-paper-futures.service \
    -n 50 --no-pager 2>&1 | tail -40)
CHECK5=$("$UV_BIN" run --project "$REPO" sibyl audit pipeline 2>&1 \
    | grep -iE 'festina|vol_term|vrp|stress' | head -15)

# --- compose prompt -------------------------------------------------------

PROMPT="Daily verification of the Festina OCaml writer + futures paper trader on gmk.

Read the verification data below and report a punch list as a section per check, each marked SUCCESS/WARN/FAIL plus the one most-actionable next step. Skip narration. Under 200 words total.

=== Check 1: festina-writer service runs (expect daily fire at 21:15 ET with 'wrote vol_term.json + vrp.json + stress_headroom.json' and exit 0) ===
${CHECK1}

=== Check 2: IPC artifacts present + fresh + scored ===
${CHECK2_LS}
--- vol_term.json head ---
${CHECK2_VT}
--- vrp.json head ---
${CHECK2_VRP}
--- stress_headroom.json head ---
${CHECK2_SH}

=== Check 3: Python festina-ocaml-scoring consumer (expect exit-0 within last 24h + output mtimes in data/festina/ fresh) ===
${CHECK3}

=== Check 4: futures paper trader still alive (expect active running, no Restart loops or IBKR errors) ===
${CHECK4_STATUS}
--- recent journal ---
${CHECK4_JOURNAL}

=== Check 5: audit pipeline status (expect 0 WARN for vol_term/vrp/stress_headroom) ===
${CHECK5}

Report:"

# --- run claude + persist results -----------------------------------------

if [[ ! -x "$CLAUDE_BIN" ]]; then
    echo "festina-verify: ERROR claude binary not at $CLAUDE_BIN" \
        | tee -a "$APPEND_LOG" >&2
    exit 2
fi

"$CLAUDE_BIN" --print "$PROMPT" > "$OUT" 2>&1
CLAUDE_EXIT=$?

N_LINES=$(wc -l < "$OUT")
echo "festina-verify: wrote $OUT (${N_LINES} lines, claude exit=${CLAUDE_EXIT})" \
    | tee -a "$APPEND_LOG"

ln -sf "$OUT" "$LATEST"
echo "festina-verify: latest symlink → $OUT" | tee -a "$APPEND_LOG"

# Exit non-zero only if claude failed AND the report file is empty —
# operator-actionable, doesn't burn restart credits on transient
# claude API hiccups when we still got a partial report.
if [[ "$CLAUDE_EXIT" -ne 0 && "$N_LINES" -eq 0 ]]; then
    exit 1
fi
exit 0
