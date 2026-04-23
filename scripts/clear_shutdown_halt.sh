#!/usr/bin/env bash
# Clear halt.json if the halt was set by a prior operator shutdown.
#
# Runs as ExecStartPre on sibyl-dx-paper.service. Prevents the multi-hour
# deadlock pattern from 2026-04-19 where a SIGTERM-origin halt written
# on graceful shutdown persisted across restart and silently blocked
# every cycle of the new process.
#
# Only clears halts whose reason starts with "shutdown:" — legitimate
# operational halts (kill-switch trips, data-quality blocks) are left
# alone so the operator still needs to acknowledge them explicitly.
#
# This is a separate script because embedding the logic inline in
# ExecStartPre requires double-escaping quotes through both systemd
# and /bin/sh, which previously broke with "Unterminated quoted string".
#
# Exits 0 unconditionally — we never want to block service startup on
# halt-file issues (file missing, malformed JSON, etc.). Worst case the
# halt persists and the OCaml loop reads it; at least the service is up.

set +e  # don't fail service startup on any internal error

HALT_FILE="/tmp/sibyl-dx/halt.json"
[ -f "$HALT_FILE" ] || exit 0

# Match shutdown-origin halts by the canonical reason prefix.
if grep -q 'shutdown:' "$HALT_FILE"; then
    printf '{"halted":false,"reason":"","source":"","halted_at":null}\n' > "$HALT_FILE"
    echo "clear_shutdown_halt: cleared shutdown-origin halt" >&2
fi

exit 0
