#!/usr/bin/env bash
# Raise OpenClaw's hardcoded per-turn output caps so long Telegram sessions
# stop hitting "Claude CLI turn output exceeded limit" → FailoverError →
# user-visible "⚠️ Something went wrong" warnings.
#
# IDEMPOTENT. Run after every `npm install -g openclaw` upgrade.
#
# Why this is needed
# ------------------
# OpenClaw 2026.4.x hardcodes four per-turn caps in the bundled
# execute.runtime-*.js file. There is no env var or config knob to raise
# them. Default values are too low for sessions that stream many tool
# results and long replies — the gateway aborts the turn with
# `Claude CLI turn output exceeded limit.`, which the user sees as the
# generic "/new" warning.
#
# Defaults vs new caps:
#   STDOUT_BUFFER_CHARS  256 KB  →  1 MB    (per single JSONL line)
#   STDERR_CHARS         64 KB   →  256 KB
#   TURN_RAW_CHARS       2 MB    →  8 MB    (sum of one turn's raw output)
#   TURN_LINES           5_000   →  20_000  (line count guard)
#
# Reverting
# ---------
# `npm install -g openclaw` reinstalls the package and restores the
# defaults. This script is idempotent so re-running is safe.
#
# After patching, restart the gateway to pick the change up:
#
#   systemctl --user restart openclaw-gateway

set -euo pipefail

OPENCLAW_PKG="${OPENCLAW_PKG:-}"
if [[ -z "$OPENCLAW_PKG" ]]; then
  if command -v npm >/dev/null 2>&1; then
    OPENCLAW_PKG="$(npm root -g 2>/dev/null)/openclaw"
  fi
fi

DIST_DIR="$OPENCLAW_PKG/dist"
if [[ ! -d "$DIST_DIR" ]]; then
  echo "openclaw-raise-turn-limit: dist dir not found: $DIST_DIR" >&2
  echo "openclaw-raise-turn-limit: set OPENCLAW_PKG to the openclaw package root if non-default." >&2
  exit 1
fi

# Locate the runtime bundle by searching for one of the constant names.
# Bundle filename has a hash suffix that changes between releases, so we
# rediscover it each run rather than hardcode it.
TARGET="$(grep -lE 'CLAUDE_LIVE_MAX_TURN_RAW_CHARS' "$DIST_DIR"/execute.runtime-*.js 2>/dev/null | head -1 || true)"
if [[ -z "$TARGET" || ! -f "$TARGET" ]]; then
  echo "openclaw-raise-turn-limit: could not locate the runtime bundle in $DIST_DIR" >&2
  echo "openclaw-raise-turn-limit: OpenClaw may have changed its bundle naming." >&2
  exit 2
fi
echo "openclaw-raise-turn-limit: target = $TARGET"

# Pattern format: <literal_default_expression>|<replacement_expression>
# The defaults are LHS values from the bundle; the replacements are higher
# caps that comfortably absorb a long Telegram session worth of streamed
# tool results + reasoning. Each replacement preserves the same arithmetic
# style (`* 1024`, `e3`) so the diff is easy to read.
PAIRS=(
  "CLAUDE_LIVE_MAX_STDOUT_BUFFER_CHARS = 256 * 1024;|CLAUDE_LIVE_MAX_STDOUT_BUFFER_CHARS = 1024 * 1024;"
  "CLAUDE_LIVE_MAX_STDERR_CHARS = 64 * 1024;|CLAUDE_LIVE_MAX_STDERR_CHARS = 256 * 1024;"
  "CLAUDE_LIVE_MAX_TURN_RAW_CHARS = 2 * 1024 * 1024;|CLAUDE_LIVE_MAX_TURN_RAW_CHARS = 8 * 1024 * 1024;"
  "CLAUDE_LIVE_MAX_TURN_LINES = 5e3;|CLAUDE_LIVE_MAX_TURN_LINES = 2e4;"
)

# Idempotency check: if every replacement is already present, exit early.
ALL_PATCHED=1
for pair in "${PAIRS[@]}"; do
  needle="${pair##*|}"
  if ! grep -qF "$needle" "$TARGET"; then
    ALL_PATCHED=0
    break
  fi
done

if [[ "$ALL_PATCHED" == "1" ]]; then
  echo "openclaw-raise-turn-limit: already patched, nothing to do."
  exit 0
fi

# Sanity: confirm at least one of the original literals is still present
# (else OpenClaw shipped new caps and our patterns are stale).
ANY_DEFAULT_FOUND=0
for pair in "${PAIRS[@]}"; do
  default="${pair%%|*}"
  if grep -qF "$default" "$TARGET"; then
    ANY_DEFAULT_FOUND=1
    break
  fi
done

if [[ "$ANY_DEFAULT_FOUND" == "0" ]]; then
  echo "openclaw-raise-turn-limit: WARNING — none of the expected default literals found." >&2
  echo "openclaw-raise-turn-limit: OpenClaw may have changed the cap definitions." >&2
  echo "openclaw-raise-turn-limit: target file head:" >&2
  grep -nE "CLAUDE_LIVE_MAX" "$TARGET" >&2 | head -10
  exit 3
fi

# Make a backup once per second so re-running keeps history without
# clobbering yesterday's safety copy.
cp -- "$TARGET" "$TARGET.bak.$(date +%s)"

# In-place sed for each pair. We use a non-default delimiter (#) so the
# `*` and `/` characters in the constants don't need escaping.
for pair in "${PAIRS[@]}"; do
  default="${pair%%|*}"
  replacement="${pair##*|}"
  if grep -qF "$default" "$TARGET"; then
    # Use a Python one-liner instead of sed because GNU/BSD sed differ in
    # how they handle the '|' delimiter and we want this script portable.
    python3 - "$TARGET" "$default" "$replacement" <<'PY'
import sys
path, default, replacement = sys.argv[1], sys.argv[2], sys.argv[3]
with open(path) as f:
    txt = f.read()
if default in txt:
    txt = txt.replace(default, replacement)
    with open(path, "w") as f:
        f.write(txt)
    print(f"openclaw-raise-turn-limit: replaced -- {default} -> {replacement}")
PY
  fi
done

echo "openclaw-raise-turn-limit: verifying..."
grep -nE 'CLAUDE_LIVE_MAX_(STDOUT_BUFFER|STDERR|TURN_RAW|TURN_LINES)' "$TARGET" | head -10
echo "openclaw-raise-turn-limit: now restart the gateway to pick up:"
echo "  systemctl --user restart openclaw-gateway"
