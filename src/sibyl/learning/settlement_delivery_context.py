"""Identity of one admitted callback obligation, separate from settlement facts."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SettlementDeliveryContext:
    """Immutable context supplied by the durable journal at dispatch.

    Producer attribution is copied from the admitted event. Recipient generation
    is unknown: current role IDs and PG target arrays do not bind an artifact.
    Never fill it from the current model when replaying an older obligation.
    """

    scope: str
    event_key: str
    channel: str
    target_id: str
    payload_digest: str
    producer_model_id: str | None
    producer_model_version: int | None
    schema_version: int = 1
    recipient_generation: str | None = None

    @property
    def operation_key(self) -> tuple[str, str, str, str]:
        """Canonical callback identity; consumers must not substitute weaker keys."""
        return self.scope, self.event_key, self.channel, self.target_id
