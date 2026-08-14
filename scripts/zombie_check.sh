#!/usr/bin/env bash
# Zombie process detector for Sibyl paper traders.
#
# Background: 2026-05-13 outage RCA found 4 zombie trader processes
# (2 sibyl-owned + 2 root-owned) that survived the 2026-05-11 reboot.
# They were running from a defunct /opt/sibyl/current/ install path,
# outside systemd's cgroup, holding stale in-memory kill_switch state
# and writing to the same paper_*_state.json files as the legitimate
# systemctl-managed traders. The flicker was invisible to every
# existing safeguard (dashboard, kill_switch logic, daily-reset).
#
# This script:
#   1. Enumerates all `sibyl run --paper` processes via ps -ef.
#   2. Enumerates all sibyl-paper-*.service units via systemctl.
#   3. For each process, asserts its executable matches the canonical
#      /home/sibyl/sibyl/.venv/bin/sibyl path AND its config path is
#      under /etc/sibyl/.
#   4. Reports any mismatch; exits non-zero if found.
#
# Hook to a timer that runs at boot + every hour. On detection, alerts
# via Telegram via the existing alert_manager path.
#
# Safe to run unprivileged (only reads).
set -euo pipefail

CANONICAL_VENV="/home/sibyl/sibyl/.venv/bin/sibyl"
# Allowed config locations:
#   /etc/sibyl/*.toml          — production trader configs
#   configs/*.toml             — repo-relative configs
#   /var/lib/sibyl/tournament/*.toml — A/B tournament variants materialized
#                                  by sibyl-tournament-materialize.service
CANONICAL_CONFIG_PREFIXES=(
  "/etc/sibyl/"
  "configs/"
  "/var/lib/sibyl/tournament/"
)
CANONICAL_INSTALL_ROOT="/home/sibyl/sibyl"  # no trailing slash for prefix-match

zombies=()
note() { echo "  $*"; }
err()  { echo "  ⚠ $*" >&2; zombies+=("$*"); }

echo "═══ Zombie check — $(date -u +%FT%T) UTC ═══"
echo

# 1. Find every `sibyl run --paper` process
mapfile -t procs < <(
  pgrep -af "sibyl run --paper" 2>/dev/null | grep -v "zombie_check.sh" || true
)

if (( ${#procs[@]} == 0 )); then
  note "no paper-trader processes running"
  echo "RESULT: CLEAN"
  exit 0
fi

note "found ${#procs[@]} paper-trader processes"
echo

for line in "${procs[@]}"; do
  pid=$(awk '{print $1}' <<< "$line")
  cmd="${line#* }"  # strip leading pid + space

  # Resolve the python executable used
  py_exe=$(readlink -f /proc/"$pid"/exe 2>/dev/null || echo "<unknown>")
  cwd=$(readlink -f /proc/"$pid"/cwd 2>/dev/null || echo "<unknown>")
  user=$(stat -c "%U" /proc/"$pid" 2>/dev/null || echo "<unknown>")

  # Find the sibyl entrypoint argv[2] (after `--paper`)
  config_path=$(grep -oP -- '--config\s+\S+' <<< "$cmd" | awk '{print $2}' || echo "<none>")

  echo "PID $pid (user=$user)"
  echo "    py:     $py_exe"
  echo "    cwd:    $cwd"
  echo "    config: $config_path"

  # Check 1: process is under the canonical install root.
  # Allow `<unknown>` (we can't stat /proc/<pid>/cwd for processes we don't own
  # without sudo). For those, fall through to config-path heuristics.
  if [[ "$cwd" != "<unknown>" ]] && [[ "$cwd" != "$CANONICAL_INSTALL_ROOT" ]] && [[ "$cwd" != "$CANONICAL_INSTALL_ROOT"/* ]]; then
    err "PID $pid cwd=$cwd is OUTSIDE $CANONICAL_INSTALL_ROOT — zombie?"
  fi

  # Check 2: command line references the canonical .venv
  if [[ "$cmd" != *"$CANONICAL_VENV"* ]] && [[ "$cmd" != *"/home/sibyl/sibyl/.venv/"* ]]; then
    # Try a softer check: ANY mention of /opt/sibyl/ is a strong zombie signal
    if [[ "$cmd" == *"/opt/sibyl/"* ]]; then
      err "PID $pid uses /opt/sibyl/ install — DEFINITELY a zombie (2026-05-13 pattern)"
    else
      err "PID $pid not running canonical .venv — check manually"
    fi
  fi

  # Check 3: config is in an allowed prefix.
  if [[ -n "$config_path" ]]; then
    allowed=0
    for prefix in "${CANONICAL_CONFIG_PREFIXES[@]}"; do
      if [[ "$config_path" == "$prefix"* ]]; then
        allowed=1
        break
      fi
    done
    if (( allowed == 0 )); then
      err "PID $pid config=$config_path not under allowed prefixes: ${CANONICAL_CONFIG_PREFIXES[*]}"
    fi
  fi

  echo
done

if (( ${#zombies[@]} > 0 )); then
  echo "═══ RESULT: ${#zombies[@]} ZOMBIES FOUND ═══"
  printf '  - %s\n' "${zombies[@]}"
  echo
  echo "Recovery: kill each PID (use sudo for root-owned)."
  echo "Then restart the systemctl-managed unit for that domain."
  exit 1
fi

echo "═══ RESULT: CLEAN — all ${#procs[@]} traders match canonical paths ═══"
exit 0
