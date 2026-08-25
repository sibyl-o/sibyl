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
echo "──── N1 vs N5: can the exit status carry a verdict? ────"
n1=$(get N1); n5=$(get N5)
echo "  N1 blessed-detection = $n1"
echo "  N5 clean-run         = $n5"
if [ "$n1" = "$n5" ]; then
  echo "  IDENTICAL -> status cannot carry a verdict. B-7 is forced."
else
  echo "  DIFFER -> B-7's premise is WRONG; investigate."
fi

echo
echo "──── why 42 and not 2 ────"
echo "  N4 usage err, bless 42 = $(get N4)   (must be non-success: misuse still alarms)"
echo "  N6 usage err, bless  2 = $(get N6)   (the collision: misuse reads success)"
rm -f "$RES"
