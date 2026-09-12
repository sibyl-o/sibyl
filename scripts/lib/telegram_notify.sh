#!/usr/bin/env bash
# Telegram delivery helper for sibyl routines.
#
# Usage (sourced):
#     source /home/sibyl/sibyl/scripts/lib/telegram_notify.sh
#     SIBYL_TELEGRAM_FAST=1 telegram_notify "Subject" "Body line 1\nBody line 2"
#
# The assignment prefix goes on the FUNCTION CALL, never on `source`.
# Bash drops an assignment prefix once the sourced file returns — it is
# not treating `source` as a POSIX special builtin here — so
# `SIBYL_TELEGRAM_FAST=1 source lib` sets nothing the function can read
# when it is called afterwards. Measured 2026-09-11:
#     $ FOO=1 source ./lib.sh; echo "after source, FOO=${FOO:-unset}"
#     after source, FOO=unset
# `runner_disk_check.sh` carried exactly that misplacement, so every disk
# alert took the 1.6 GB OpenClaw path the flag exists to avoid.
#
# Usage (executed):
#     scripts/lib/telegram_notify.sh "Subject" "Body"
#
# By default tries OpenClaw gateway first (cleaner — gets logged in the
# chat), then falls back to direct Telegram Bot API. The OpenClaw CLI
# path spawns a 1.6 GB Node process and burns ~28s of CPU per send,
# which is fine for low-frequency routines (research digest etc.) but
# catastrophic for high-frequency alert crons. Set SIBYL_TELEGRAM_FAST=1
# in the caller's environment to skip OpenClaw and use only the direct
# Bot API path (~50ms, no memory cost).
#
# ── EXIT CONTRACT — three states, not two ─────────────────────────────
#   0  delivered: a transport accepted the message.
#   1  a channel WAS configured and the send FAILED. Broken or transient;
#      worth a red unit, and it clears itself on the next good send.
#   3  NO channel is configured on this host and nothing was attempted.
#      A legitimate state (dev box, fresh install, a host that simply
#      never had a token), and one the next run cannot fix.
# "Not delivered" is those two different operational facts, and a caller
# that cannot tell them apart must choose between pinning its unit red
# forever on an unconfigured box and going green on a broken channel.
# Every existing caller treats any non-zero as "not delivered"
# (`|| true`, `|| log …`, `|| echo …`), so splitting 1 into {1,3} does
# not change behaviour for any of them.

# Overridable so a test can present a host that does, or does not, carry
# a token — without network and without the real config. Defaults are the
# real paths on gmk.
TELEGRAM_NOTIFY_OPENCLAW_CONFIG="${TELEGRAM_NOTIFY_OPENCLAW_CONFIG:-/home/sibyl/.openclaw/openclaw.json}"
TELEGRAM_NOTIFY_OPENCLAW_HEALTH_URL="${TELEGRAM_NOTIFY_OPENCLAW_HEALTH_URL:-http://127.0.0.1:18789/health}"
# ...and the BINARY, for the same reason, learned the hard way. The gateway
# send below used to name this path inline, so a test could only reach it
# through `PATH` — which an absolute path does not consult. A unit test that
# stubbed `PATH` and asserted "the send cannot succeed" therefore asserted
# nothing on the host CI actually runs on: gmk HAS this binary (verified
# 2026-09-12, `ls -la …/bin/openclaw` → a symlink to openclaw.mjs) and the
# gateway answers `/health` with 200, so with no token configured the only
# route to rc 0 was the send genuinely succeeding. Two runs of the required
# `test (non-domains)` check sent a live Telegram to the default chat before
# the red was read. A transport a test cannot redirect is a transport that
# will be used for real.
TELEGRAM_NOTIFY_OPENCLAW_BIN="${TELEGRAM_NOTIFY_OPENCLAW_BIN:-/home/sibyl/.nvm/versions/node/v24.15.0/bin/openclaw}"

telegram_notify() {
    local subject="$1"
    local body="$2"
    local user_id="${SIBYL_TELEGRAM_USER_ID:-5528870359}"
    local message
    message="*${subject}*"$'\n'"${body}"

    # The env var is NOT the only source, and checking only the env is how
    # a host gets mis-reported as unconfigured. gmk sets no TELEGRAM_* name
    # in /etc/sibyl/env at all, yet delivers: the token comes from the
    # OpenClaw config below. Verified 2026-09-11 — the file is readable by
    # the service user, jq is present, and the token it yields answers
    # `getMe` with HTTP 200.
    local bot_token="${TELEGRAM_BOT_TOKEN:-}"
    if [ -z "$bot_token" ] && [ -r "$TELEGRAM_NOTIFY_OPENCLAW_CONFIG" ]; then
        bot_token=$(jq -r '.channels.telegram.botToken // empty' \
            "$TELEGRAM_NOTIFY_OPENCLAW_CONFIG" 2>/dev/null || true)
    fi

    # Did any transport actually get tried? This is the ONLY thing that
    # separates exit 1 from exit 3, so it is set at each attempt site
    # rather than inferred afterwards from configuration.
    local attempted=0

    # Fast path for alert/maintenance scripts: skip the OpenClaw CLI
    # (1.6 GB Node spawn) and go straight to Bot API.
    if [ "${SIBYL_TELEGRAM_FAST:-0}" != "1" ]; then
        if curl -sS --max-time 5 "$TELEGRAM_NOTIFY_OPENCLAW_HEALTH_URL" >/dev/null 2>&1; then
            attempted=1
            # `${VAR%/*}` is the binary's own directory — for the real path
            # that IS the nvm bin dir, which is what puts `node` on PATH for
            # openclaw.mjs's `#!/usr/bin/env node` shebang. Derived rather
            # than named a second time, so there is exactly ONE place the
            # gateway binary is spelled out and an override cannot be
            # half-applied.
            #
            # ...but `%/*` is not `dirname`. A bare command name leaves it
            # unchanged, and a root-level path (or an empty value) leaves it
            # EMPTY — and an empty PATH element is the CURRENT DIRECTORY.
            # Measured 2026-09-12:
            #     $ env PATH=":/usr/bin:/bin" victimcmd
            #     HIJACKED: ran ./victimcmd from the CWD
            # The hard-coded line this replaced always prepended one fixed
            # absolute directory and could never do that, so making the path
            # overridable must not smuggle in a cwd search. Prepend only an
            # ABSOLUTE directory; anything else prepends nothing and the
            # binary is resolved exactly as the caller spelled it.
            local _oc_dir="${TELEGRAM_NOTIFY_OPENCLAW_BIN%/*}"
            case "$_oc_dir" in
                /*) ;;
                *) _oc_dir="" ;;
            esac
            if timeout 10 env \
                PATH="${_oc_dir:+${_oc_dir}:}$PATH" \
                "$TELEGRAM_NOTIFY_OPENCLAW_BIN" message send \
                --channel telegram --target "$user_id" \
                --message "$message" --json >/dev/null 2>&1; then
                return 0
            fi
        fi
    fi

    if [ -n "$bot_token" ]; then
        attempted=1
        local http
        http=$(curl -sS --max-time 10 -o /dev/null -w '%{http_code}' \
            -X POST "https://api.telegram.org/bot${bot_token}/sendMessage" \
            --data-urlencode "chat_id=$user_id" \
            --data-urlencode "text=$message" \
            --data-urlencode "parse_mode=Markdown" 2>/dev/null || echo "000")
        [ "$http" = "200" ] && return 0
    fi

    if [ "$attempted" -eq 1 ]; then
        return 1
    fi
    return 3
}

# When executed directly (not sourced), forward CLI args.
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    if [ $# -lt 2 ]; then
        echo "usage: $0 <subject> <body>" >&2
        exit 2
    fi
    telegram_notify "$1" "$2"
fi
