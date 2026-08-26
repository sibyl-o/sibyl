#!/usr/bin/env bash
# B-1 null battery on real systemd. Each row targets ONE claim B-1 makes.
#
# Type=oneshot is load-bearing: with systemd-run's default Type=simple a unit
# becomes 'active' the instant the process is FORKED, so a poll on ActiveState
# reads ExecMainStatus before the process has exited (0/0 = unset, which looks
# exactly like a clean run). Type=oneshot holds the unit in 'activating' until
# the process actually exits.
export XDG_RUNTIME_DIR=/run/user/$(id -u)
echo "systemd: $(systemctl --version | head -1)"; echo

RES=/tmp/nullres-$$
: > "$RES"

run_case () {
  local id="$1" desc="$2" prop="$3"; shift 3
  local unit="sibyl-nulltest-${id}-$$"
  local args=(--user --unit="$unit"
              --property=RemainAfterExit=yes
              --property=Type=oneshot)
  [ -n "$prop" ] && args+=(--property="$prop")
  systemd-run "${args[@]}" "$@" >/dev/null 2>&1
  local st=""
  for _ in $(seq 1 100); do
    st=$(systemctl --user show "$unit" -p ActiveState --value 2>/dev/null)
    if [ "$st" = "active" ] || [ "$st" = "failed" ]; then break; fi
    sleep 0.2
  done
  local R S C
  R=$(systemctl --user show "$unit" -p Result --value 2>/dev/null)
  S=$(systemctl --user show "$unit" -p ExecMainStatus --value 2>/dev/null)
  C=$(systemctl --user show "$unit" -p ExecMainCode --value 2>/dev/null)
  printf '%-4s %-38s prop=%-22s -> Result=%-11s Status=%-3s Code=%s\n' \
    "$id" "$desc" "${prop:-<none>}" "$R" "$S" "$C"
  systemctl --user stop "$unit" >/dev/null 2>&1
  systemctl --user reset-failed "$unit" >/dev/null 2>&1
  echo "${id}|${R}|${S}|${C}" >> "$RES"
}

# H0 is the harness's OWN null: it sleeps, then exits 7. A harness that reads
# before the process exits reports 0/0 here instead of 7 — so this row failing
# invalidates every other row rather than just itself.
run_case H0 "harness wait-null (sleep 3; exit 7)" ""                     /bin/sh -c 'sleep 3; exit 7'
run_case N1 "blessed detection (exit 42)"         "SuccessExitStatus=42" /bin/sh -c 'exit 42'
run_case N2 "UNPROTECTED transient (exit 42)"     ""                     /bin/sh -c 'exit 42'
run_case N3 "real crash (exit 1)"                 "SuccessExitStatus=42" /bin/sh -c 'exit 1'
run_case N4 "usage error (python missing file)"   "SuccessExitStatus=42" /usr/bin/python3 /no/such/file.py
run_case N5 "clean run (exit 0)"                  "SuccessExitStatus=42" /bin/sh -c 'exit 0'
run_case N6 "OLD scheme: usage err, bless 2"      "SuccessExitStatus=2"  /usr/bin/python3 /no/such/file.py

get () { grep "^$1|" "$RES" | cut -d'|' -f2-; }

echo
echo "──── harness null (gates everything below) ────"
h0=$(get H0)
if [ "$h0" = "exit-code|7|1" ]; then
  echo "  OK   H0 = $h0 — the harness waits for process exit."
else
  echo "  FAIL H0 = $h0 (expected exit-code|7|1) — harness reads too early;"
  echo "       every row below is UNRELIABLE."
fi

echo
echo "──── N1 vs N5: is a detection distinguishable from a clean run? ────"
n1=$(get N1); n5=$(get N5)
echo "  N1 blessed-detection = $n1"
echo "  N5 clean-run         = $n5"
# Pin the VALUES, not an inequality. A bare `n1 != n5` also passes when
# SuccessExitStatus was mistyped and ignored (blessed leg would read
# exit-code|42), which is the encoding being BROKEN, not confirmed.
if [ "$n1" = "success|42|1" ] && [ "$n5" = "success|0|1" ]; then
  echo "  AS EXPECTED -> the status is preserved: (Result,ExecMainStatus) reads"
  echo "                 success|42 detected vs success|0 clean. The ARTIFACT is"
  echo "                 what justifies B-7 (durable + payload-bearing); the exit"
  echo "                 status is not incapable of carrying a verdict."
elif [ "$n1" = "$n5" ]; then
  echo "  IDENTICAL -> unexpected on systemd 257.13. Suspect the INSTRUMENT first:"
  echo "               reading pre-exit (Type=simple is active at fork) or post-GC"
  echo "               defaults (check H0 above); wrong manager (--user vs system —"
  echo "               a not-found unit also answers with defaults); or a .scope,"
  echo "               whose ExecMainStatus is always 0. Only after H0 is green"
  echo "               should you suspect this systemd differs. Do NOT revive"
  echo "               'the status cannot carry a verdict'."
else
  echo "  DIFFER, BUT NOT AS EXPECTED -> n1=$n1 n5=$n5"
  echo "               Do NOT conclude three-state encoding. Most likely the"
  echo "               SuccessExitStatus= property never applied (blessed leg"
  echo "               would read exit-code|42), or a leg failed to exec (203)."
fi

echo
echo "──── why 42 and not 2 ────"
echo "  N4 usage err, bless 42 = $(get N4)   (must be non-success: misuse still alarms)"
echo "  N6 usage err, bless  2 = $(get N6)   (the collision: misuse reads success)"
rm -f "$RES"

# ═══════════════════════════════════════════════════════════════════════
# PART 2 — seal the diagnosis, and measure the usage-error class.
# Part 1 shows WHAT systemd records. This shows WHY the original table was
# wrong (two mechanisms, both on the production launch path) and settles
# 42-over-2 against real misuse rather than one synthetic exit.
# ═══════════════════════════════════════════════════════════════════════
# Seal the fork-race inference + settle the 42-over-2 over-read.

# ---- Part 1: REPRODUCE the original error (Grok's replay) --------------
# Type=simple, NO RemainAfterExit, sleep-then-exit-42 + bless. Poll on first
# 'active' (the old harness's rule) and read. If the fork race is the cause,
# this prints 0/0 for a process that will exit 42.
u="sibyl-seal-simple-$$"
systemd-run --user --unit="$u" --property=SuccessExitStatus=42 \
  /bin/sh -c 'sleep 3; exit 42' >/dev/null 2>&1
for _ in $(seq 1 50); do
  st=$(systemctl --user show "$u" -p ActiveState --value 2>/dev/null)
  if [ "$st" = "active" ] || [ "$st" = "failed" ]; then break; fi
  sleep 0.05
done
echo "REPLAY (old harness rule: poll until active, Type=simple)"
printf '  at first active : ActiveState=%s Result=%s Status=%s Code=%s\n' \
  "$st" \
  "$(systemctl --user show "$u" -p Result --value)" \
  "$(systemctl --user show "$u" -p ExecMainStatus --value)" \
  "$(systemctl --user show "$u" -p ExecMainCode --value)"
sleep 4
printf '  after real exit : ActiveState=%s Result=%s Status=%s Code=%s\n' \
  "$(systemctl --user show "$u" -p ActiveState --value)" \
  "$(systemctl --user show "$u" -p Result --value)" \
  "$(systemctl --user show "$u" -p ExecMainStatus --value)" \
  "$(systemctl --user show "$u" -p ExecMainCode --value)"
systemctl --user reset-failed "$u" >/dev/null 2>&1

# ---- Part 2: the usage-error class, actually measured ------------------
echo
echo "USAGE-ERROR CLASS (does blessing 42 leave real misuse alarming?)"
cat > /tmp/seal_argparse_$$.py <<'PYEOF'
import argparse
p = argparse.ArgumentParser()
p.add_argument("--required-thing", required=True)
p.parse_args()
PYEOF

run () {
  local id="$1" prop="$2"; shift 2
  local unit="sibyl-seal-${id}-$$"
  local args=(--user --unit="$unit" --property=RemainAfterExit=yes --property=Type=oneshot)
  [ -n "$prop" ] && args+=(--property="$prop")
  systemd-run "${args[@]}" "$@" >/dev/null 2>&1
  for _ in $(seq 1 60); do
    s=$(systemctl --user show "$unit" -p ActiveState --value 2>/dev/null)
    if [ "$s" = "active" ] || [ "$s" = "failed" ]; then break; fi
    sleep 0.2
  done
  printf '  %-34s bless=%-6s -> Result=%-11s Status=%-4s Code=%s\n' "$id" "${prop##*=}" \
    "$(systemctl --user show "$unit" -p Result --value)" \
    "$(systemctl --user show "$unit" -p ExecMainStatus --value)" \
    "$(systemctl --user show "$unit" -p ExecMainCode --value)"
  systemctl --user stop "$unit" >/dev/null 2>&1
  systemctl --user reset-failed "$unit" >/dev/null 2>&1
}

run "argparse missing-required"  "SuccessExitStatus=42" /usr/bin/python3 /tmp/seal_argparse_$$.py
run "argparse (bless 2)"         "SuccessExitStatus=2"  /usr/bin/python3 /tmp/seal_argparse_$$.py
run "bash parse error"           "SuccessExitStatus=42" /bin/bash -c 'if then fi'
run "bash parse error (bless 2)" "SuccessExitStatus=2"  /bin/bash -c 'if then fi'
run "missing interpreter (127)"  "SuccessExitStatus=42" /bin/sh -c 'exec /no/such/binary'
run "SIGKILL (not a detection)"  "SuccessExitStatus=42" /bin/sh -c 'kill -9 $$'
rm -f /tmp/seal_argparse_$$.py
