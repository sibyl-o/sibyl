"""What an ``alpha_event_ledger.predicted_prob`` is a probability OF: the recorded label.

Measured 2026-09-24 (``docs/process/2026-09-24-prob-convention/MEASUREMENT_TABLE.md``):

- The ledger stored ``metadata['forecast_prob']`` when stamped, else ``signal.model_prob``,
  and nothing on the row said which branch ran.
- Worse, the stamp's presence says nothing about the EVENT:
  - economics stamps ``forecast_prob`` on CPI rows that are P(YoY > T) against
    month-over-month contracts;
  - MLB prices away-team tickers with P(home wins) (#2315).
- No historic cell was pure P(side). The dominant failure is identity, not orientation.

So a label is a producer's **declaration**, never an inference:

- A domain model that is TRACED to price P(YES) of the contract it was asked about names
  that in its ``predict_full()`` output (:data:`YES_PROB_ATTESTED_BY_KEY`).
- The signal builder turns that attestation into a declaration on the Signal
  (:func:`declare`).
- The ledger writer records the declaration only when it is well-formed, and otherwise
  records ``'unknown'``.

Scoring consumers score :data:`SCOREABLE` labels only.

This column is ONE axis, identity. Whether a row is an honest ex-ante forecast (stamped
before close, not a sentinel) is a different axis that the consumer checks separately;
``quarantined`` does not cover timing (see the design doc).

Deliberately import-light. Domain models, the directional builder and the ledger all
import it, and it must never create a cycle between them.
"""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping
from enum import StrEnum
from types import MappingProxyType
from typing import Any

__all__ = [
    "EQUITIES_RANK_ONLY_BASIS",
    "KNOWN_ATTESTATIONS",
    "KNOWN_BASES",
    "PROB_CONVENTION_BASIS_KEY",
    "PROB_CONVENTION_KEY",
    "SCOREABLE",
    "WEATHER_BASELINE_BASIS",
    "YES_PROB_ATTESTED_BY_KEY",
    "ProbConvention",
    "attestation_of",
    "declare",
    "directional_basis",
]


class ProbConvention(StrEnum):
    """The vocabulary. Migration 071's CHECK carries EXACTLY this set (drift-locked by
    ``tests/unit/scripts/test_migration_prob_convention.py``)."""

    #: P(this row's ``contract_id`` settles YES at the venue). The only scoreable label.
    P_YES = "p_yes"
    #: Not established. The column DEFAULT, and what every undeclared writer records.
    UNKNOWN = "unknown"
    #: Proven to be a probability of a DIFFERENT event than the venue settles (the wrong
    #: period, geometry, team or expiry). An identity label, never a validity one.
    NOT_P_YES = "not_p_yes"
    #: Not a probability of any event (the equities rank-only NaN sentinel).
    NOT_PROBABILITY = "not_probability"


#: ``signal.metadata`` keys a producer stamps to DECLARE a label. The ledger persists the
#: signal's metadata nowhere else, so these two keys are the whole interface.
PROB_CONVENTION_KEY = "prob_convention"
PROB_CONVENTION_BASIS_KEY = "prob_convention_basis"

#: ``predict_full()`` output key. A domain model sets it to the NAME of the traced reason
#: its ``probability`` is P(YES) of the contract it was asked about (e.g.
#: ``"weather.partition_cell_mass"``). The name becomes the row's basis, so the ledger can
#: answer "why does this row say p_yes?".
YES_PROB_ATTESTED_BY_KEY = "yes_prob_attested_by"

#: The labels a scoring consumer may score. Everything else is refused, never converted.
SCOREABLE: frozenset[ProbConvention] = frozenset({ProbConvention.P_YES})

#: The domain-model attestations TRACED to price P(YES) of the contract asked about
#: (MEASUREMENT_TABLE.md). A model may emit any name, but only these become a label. An
#: unlisted name is refused at the writer (#2330 round 1: before this registry, any
#: non-blank name became p_yes).
KNOWN_ATTESTATIONS: frozenset[str] = frozenset(
    {
        "weather.partition_cell_mass",  # weather/model.py, the placed-cell return only
        "nfl.moneyline_ticker_team",  # nfl/model.py, moneyline via is_home only
        # weather/theta_serving.py (RSI S3): a served θ's output for a priced leg is the
        # family's P(YES) of that leg's cell, a transform of the incumbent's placed-cell
        # mass (above) and the leg's own YES mid, renormalised over the event's partition.
        "weather.logit_blend_theta_cell",
    }
)

#: Basis of the weather observation cohort. Its CALLER attests, because the builder cannot
#: see where its injected lookup reads from (`_cell_memo`).
WEATHER_BASELINE_BASIS = "writer:weather_baseline/cell_memo"
#: Basis of the equities slate: predicted_prob is the rank-only NaN sentinel.
EQUITIES_RANK_ONLY_BASIS = "writer:equities_slate/rank_only_nan"


def directional_basis(attestation: str) -> str:
    """The basis a directional entry stamps for a model attestation."""
    return f"writer:directional/{attestation}"


#: EVERY basis a live writer may stamp, and the ONE label each may carry. The ledger
#: writer records a non-default label only when its basis is here AND maps to that label.
#: Anything else is refused ('unknown' + PROB_CONVENTION_REFUSALS + WARNING). No writer
#: basis carries `not_p_yes`: that label is historic-backfill only.
KNOWN_BASES: Mapping[str, ProbConvention] = MappingProxyType(
    {
        **{directional_basis(a): ProbConvention.P_YES for a in sorted(KNOWN_ATTESTATIONS)},
        WEATHER_BASELINE_BASIS: ProbConvention.P_YES,
        EQUITIES_RANK_ONLY_BASIS: ProbConvention.NOT_PROBABILITY,
    }
)


def attestation_of(prediction_output: Any) -> str | None:
    """The model's attestation name (stripped), or ``None`` if it made none.

    Only a non-blank ``str`` counts. ``True`` or ``1`` is refused, not accepted as
    truthy: an attestation that cannot say WHICH traced path it came from cannot become
    a basis. The name is NOT checked against :data:`KNOWN_ATTESTATIONS` here. The ledger
    writer does that, so an unregistered name is refused loudly and counted rather than
    dropped silently at the producer.
    """
    if not isinstance(prediction_output, Mapping):
        return None
    name = prediction_output.get(YES_PROB_ATTESTED_BY_KEY)
    if not isinstance(name, str) or not name.strip():
        return None
    return name.strip()


def declare(metadata: MutableMapping[str, Any], convention: ProbConvention, basis: str) -> None:
    """Stamp a declaration onto ``signal.metadata``.

    The ledger re-validates it on write. A malformed declaration is recorded as
    ``'unknown'``, never trusted.
    """
    metadata[PROB_CONVENTION_KEY] = convention.value
    metadata[PROB_CONVENTION_BASIS_KEY] = basis
