#!/usr/bin/env bash
# book_recorder_dayroll.sh <unit> — start an order-book recorder again for the new ET day, ONLY
# when its last exit was the daily byte cap.
#
# scripts/weather_v4_book_recorder.py exits 4 at its profile's daily byte cap, and the unit
# keeps 4 down (RestartPreventExitStatus), because Restart=always would start it straight into
# the same day's cap again (the cap counts the bytes already on disk for the ET day). The cap
# is a volume limit, not a venue tripwire, so a new ET day clears it: this script, run by
# sibyl-crypto-kalshi-book-recorder-dayroll.timer just after ET midnight, starts the unit when
# it is down with ExecMainStatus=4, and touches nothing else. A unit down at 3 (its own venue
# stop), 5 (a peer stop), 6 (a partition stop) or 7 (a limit stop) waits for tau; a running
# unit is left alone.
#
# Exit: 0 = started it, or nothing to do; 1 = the unit could not be read or started.
set -uo pipefail

unit="${1:?usage: book_recorder_dayroll.sh <unit>}"
BYTE_CAP_STATUS=4

if ! props="$(systemctl --user show -p LoadState,ActiveState,ExecMainStatus "$unit")"; then
    echo "book recorder dayroll: cannot read $unit; nothing started"
    exit 1
fi
load="" active="" status=""
while IFS='=' read -r key value; do
    case "$key" in
        LoadState) load="$value" ;;
        ActiveState) active="$value" ;;
        ExecMainStatus) status="$value" ;;
    esac
done <<<"$props"

if [[ "$load" != loaded ]]; then
    echo "book recorder dayroll: $unit is not loaded (LoadState=$load); nothing started"
    exit 1
fi
if [[ "$active" == active || "$active" == activating || "$active" == reloading ]]; then
    echo "book recorder dayroll: $unit is $active; nothing to do"
    exit 0
fi
if [[ "$status" != "$BYTE_CAP_STATUS" ]]; then
    echo "book recorder dayroll: $unit last exited ${status:-?}, not the byte cap ($BYTE_CAP_STATUS); left down"
    exit 0
fi
echo "book recorder dayroll: $unit last exited $BYTE_CAP_STATUS (byte cap); starting it for the new ET day"
if ! systemctl --user start "$unit"; then
    echo "book recorder dayroll: systemctl --user start $unit failed"
    exit 1
fi
