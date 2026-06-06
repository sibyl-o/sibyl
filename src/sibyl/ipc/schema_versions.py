"""IPC schema version compatibility checker.

OCaml publishes `/tmp/sibyl-dx/schema_versions.json` at startup with the
canonical version of each message type. Python readers should call
[check_compatibility] at startup to detect mismatches and log warnings.

When OCaml adds/removes/renames a field in `message.ml`, the corresponding
version in `schema_versions.ml` (OCaml) must be bumped AND the expected
version below (Python) must match. Version mismatch = Python is out of date.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

# Python's expected version for each IPC message type.
# Must match OCaml's `Schema_versions.current` in ocaml/lib/ipc/schema_versions.ml.
# When OCaml bumps a version, bump this AND update the Python reader to handle the new fields.
EXPECTED_VERSIONS: dict[str, int] = {
    "options_chain": 1,
    "options_market_data": 1,
    "portfolio_greeks": 1,
    "earnings_calendar": 1,
    # v2 (2026-05-10): PositionEntry adds optional `asset_class` field
    # (string option in OCaml, str | None in Python) so per-broker
    # reconcilers can tag exposures (us_equity / us_option / crypto / ...)
    # for downstream OCaml-DX consumers without inferring from the
    # instrument string. v1 payloads still parse cleanly via the
    # field-whitelist in position_ledger_from_json + dataclass default.
    # v3 (2026-05-15, R-P1-2): PositionLedger adds optional
    # `correlation_id: str | None` for cross-language trace propagation.
    # v2 payloads still parse cleanly (default None / yojson.option).
    "positions": 3,
    # R-P1-2 bumps: halt + heartbeat add optional `correlation_id`.
    "halt": 2,
    "heartbeat": 2,
    "contract_edges": 1,
    "leader_signals": 1,
    "order_request": 1,
    "order_response": 1,
    # Phase 0 of futures expansion (ADR-003): discriminated Instrument union
    # at src/sibyl/markets/instruments.py mirrors the OCaml sum type at
    # ocaml/lib/contract/instrument.ml. Wire format defined by to_dict() /
    # from_dict() in instruments.py. OCaml-side bump pending: add `instrument`
    # to the registry record + current value in ocaml/lib/ipc/schema_versions.ml.
    "instrument": 1,
    # Audit R-P1-2 (2026-05-15): three message types not previously tracked
    # in the registry now opt in so version drift is visible at startup. All
    # three add only the optional `correlation_id` field.
    "signal_queue": 2,
    "regime_ipc": 2,
    "vol_regime_ipc": 2,
    # Phase 3 WS-D (2026-06-05): the Intent-Ack option-execution wire contract
    # (PR #798). option_intent flows OCaml→Python (the brain writes
    # order_intent_<id>.json, the OptionExecutionEngine reads), option_ack
    # Python→OCaml. Both defined 1:1 in message.{py,ml} + a byte-for-byte
    # cross-language parity test; registered here so version drift surfaces at
    # startup like every other message type.
    "option_intent": 1,
    "option_ack": 1,
}


def check_compatibility(
    ipc_base_dir: str = "/tmp/sibyl-dx",
    *,
    fail_on_mismatch: bool = False,
) -> dict[str, str]:
    """Verify OCaml's IPC schema versions match Python's expectations.

    Args:
        ipc_base_dir: where `schema_versions.json` lives
        fail_on_mismatch: if True, raises RuntimeError on any mismatch

    Returns:
        Dict mapping message_type → status: "ok", "mismatch", "missing", "unknown".
        Logs a warning for each non-ok status.

    Never raises unless fail_on_mismatch=True. Callers should treat this as
    best-effort validation (missing file is normal during startup).
    """
    path = Path(ipc_base_dir) / "schema_versions.json"
    results: dict[str, str] = {}

    if not path.exists():
        logger.debug("IPC schema_versions.json not found at %s (OCaml may not be running)", path)
        return {k: "missing" for k in EXPECTED_VERSIONS}

    try:
        published = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("IPC schema_versions.json unreadable: %s", exc)
        return {k: "missing" for k in EXPECTED_VERSIONS}

    for msg_type, expected in EXPECTED_VERSIONS.items():
        actual = published.get(msg_type)
        if actual is None:
            results[msg_type] = "missing"
            logger.warning(
                "IPC schema missing for %s (Python expects v%d). "
                "OCaml's schema_versions.ml may be out of date.",
                msg_type,
                expected,
            )
        elif actual != expected:
            results[msg_type] = "mismatch"
            logger.warning(
                "IPC schema mismatch for %s: OCaml published v%d, Python expects v%d. "
                "Update one side to match. Fields may be added/missing/renamed.",
                msg_type,
                actual,
                expected,
            )
        else:
            results[msg_type] = "ok"

    # Also flag versions OCaml publishes that Python doesn't know about
    for ocaml_key in published:
        if ocaml_key == "written_at":
            continue
        if ocaml_key not in EXPECTED_VERSIONS:
            results[ocaml_key] = "unknown"
            logger.info(
                "IPC has unknown message type '%s' from OCaml — Python reader not defined yet",
                ocaml_key,
            )

    mismatches = [k for k, v in results.items() if v == "mismatch"]
    if fail_on_mismatch and mismatches:
        raise RuntimeError(
            f"IPC schema version mismatch on {mismatches}. "
            f"Python and OCaml out of sync — review src/sibyl/ipc/schema_versions.py "
            f"and ocaml/lib/ipc/schema_versions.ml."
        )

    return results
