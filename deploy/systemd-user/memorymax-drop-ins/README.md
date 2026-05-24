# Per-unit MemoryMax drop-ins (memory-pressure mitigation)

Drop-in `.conf` files that apply `MemoryMax=` to the heaviest known
offenders identified via `sibyl-memory-pressure.service` snapshots.

## Install

```bash
ssh gmk
for unit in sibyl-paper-equities sibyl-paper-crypto sibyl-dx-paper \
            sibyl-festina-execute sibyl-anomaly-triage; do
    sudo mkdir -p "/etc/systemd/user/${unit}.service.d"
    sudo cp "memorymax-drop-ins/${unit}.conf" \
        "/etc/systemd/user/${unit}.service.d/MemoryMax.conf"
done
systemctl --user daemon-reload
systemctl --user restart sibyl-paper-equities sibyl-paper-crypto \
                          sibyl-dx-paper sibyl-festina-execute \
                          sibyl-anomaly-triage
```

## Initial values

Conservative — 2 GiB cap per service. If a service consistently butts the
ceiling (visible in `systemctl --user status <unit>` and in the journal
as `Memory cgroup out of memory`), tune up. If memory headroom appears
after the drop-in, leave it.

Why not `MemoryHigh=`? Because the goal here is to **trip the cgroup
OOM killer on a single offender** before systemd-oomd kills *everything*.
`MemoryMax=` is a hard limit; `MemoryHigh=` only throttles.

## Watch

```bash
# Live memory consumption per unit
systemctl --user status sibyl-paper-equities 2>&1 | grep -E "Memory|Tasks"

# Cgroup-side view (more accurate than ps for systemd-managed processes)
systemd-cgtop --user --depth=1 | head -30
```

## Removal

```bash
sudo rm /etc/systemd/user/sibyl-*.service.d/MemoryMax.conf
systemctl --user daemon-reload
```
