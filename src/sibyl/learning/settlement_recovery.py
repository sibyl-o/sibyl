"""Offline import of explicitly mapped legacy JSONL deliveries.

The source is never modified. A mapping names a ONE-BASED source line, channel
and stable target ID. Class names never select a consumer. Use with a stopped
factory journal (its process ownership lock enforces this).
"""

from __future__ import annotations

import json
from pathlib import Path

from sibyl.learning.durable_settlement import DurableSettlementBus


def import_legacy_deliveries(
    bus: DurableSettlementBus,
    source: Path,
    mapping: dict[int, tuple[str, str]],
) -> dict[str, int]:
    imported = 0
    lines = source.read_text().splitlines()
    # Validate the whole operator mapping before writing any mapped event.
    validated = []
    for number, (channel, target) in mapping.items():
        if type(number) is not int or not 1 <= number <= len(lines):
            raise ValueError("mapping requires a valid one-based source line")
        if channel not in ("settlement", "measurement") or not target.strip():
            raise ValueError("mapping requires an explicit channel and target")
        row = json.loads(lines[number - 1])
        bus._validate_replay_event(row["event"])
        event = bus._deserialize_event(row["event"])
        if event.domain not in bus.domains:
            raise ValueError("mapped event is outside journal domain scope")
        validated.append((channel, target, event))
    for channel, target, event in validated:
        receipt = bus.admit(event, channel, remote=True, targets=[target])
        # An operator can map two anonymous rows for the same event to distinct
        # targets. Normal publication never adds recipients to a prior event.
        with bus._sql_lock, bus._sql:
            bus._sql.execute(
                "INSERT OR IGNORE INTO deliveries(event_key, channel, target) VALUES (?, ?, ?)",
                (receipt.event_key, channel, target),
            )
        imported += 1
    return {"imported": imported, "retained_source_lines": len(lines)}
