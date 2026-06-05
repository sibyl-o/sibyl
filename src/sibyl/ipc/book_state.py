"""Canonical position-book manager for the hedging stack (Phase 3 / WS-D, D0).

The hedgers (`OCaml Deep_hedger`, Python `EquityIndexBetaHedge`) are no-ops
without a book to hedge. This module is the **one canonical book**: a single
writer owns ``/tmp/sibyl-dx/book/state.v1.json`` and every other actor (OCaml
pricers, the hedger, the risk limits) is a **pure reader**. See the ADR-012
addendum (``docs/adr/012-deep-hedger-unfreeze-addendum.md``).

Design contract (the D0 invariants — enforced or tested here):

* **One writer, atomic.** Writes go through a tmp file + ``os.rename`` so a
  reader never sees a torn file — it reads either the whole old state or the
  whole new state. Mirrors :class:`sibyl.ipc.bridge.DXBridge`.
* **Versioned + monotonic.** Every snapshot carries ``schema_version`` and a
  strictly-increasing ``sequence``. A reader that misses an update (a
  ``sequence`` jump) **alarms** (:class:`SequenceGapError`) rather than blindly
  using the jumped state.
* **Greeks are derived, never stored.** The book holds positions + spot only;
  net delta/gamma/vega are computed on read via a caller-supplied pricer
  (:func:`net_greeks_by_leg_group`). There is no second Greeks ledger to drift.
* **Integer cents everywhere.** No floats for money — ``avg_price_cents``,
  ``strike_cents``, spot values are all ``int``. Validation rejects floats.
* **Resilient reads.** A missing book reads as ``None``; a corrupt/partial book
  reads as ``None`` (the hedger holds its position) — never a crash.

This module ships in D0 as pure, un-wired infrastructure: nothing writes a
production book yet. The synthetic seeder (``book_seed.py``), the broker sync
(``book_broker_sync.py``), and the OCaml reader land in later D0/D1 PRs.
"""

from __future__ import annotations

import json
import logging
import os
import stat
import tempfile
from collections import defaultdict
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from sibyl.constants import IPC_BASE_DIR

logger = logging.getLogger(__name__)

#: Bumped when the on-disk book layout changes incompatibly. Embedded in every
#: snapshot; a reader on a newer major rejects an older payload loudly. When the
#: OCaml reader lands (D1+) it registers the matching version in
#: ``schema_versions.ml`` / ``schema_versions.py``.
SCHEMA_VERSION = 1

#: Path of the canonical book relative to the IPC base dir.
BOOK_SUBDIR = "book"
BOOK_FILENAME = "state.v1.json"


def _now_iso() -> str:
    """ISO-8601 UTC, matching :func:`sibyl.ipc.bridge._now_iso`."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class SequenceGapError(RuntimeError):
    """A reader observed a non-contiguous ``sequence`` (a missed update/rewind).

    Carries the offending :class:`BookState` so a caller can choose to resync
    to the new baseline after handling the alarm. The reader has *already*
    advanced its baseline to ``state.sequence`` when this is raised, so the very
    next :meth:`BookReader.read_checked` continues cleanly.
    """

    def __init__(self, *, expected: int, got: int, state: BookState) -> None:
        super().__init__(
            f"book sequence gap: expected {expected}, got {got} (missed {got - expected} update(s))"
            if got > expected
            else f"book sequence rewind: expected >= {expected}, got {got} (writer restart?)"
        )
        self.expected = expected
        self.got = got
        self.state = state


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BookPosition:
    """One open position in the canonical book. All money in **integer cents**.

    ``leg_group_id`` ties companion legs (e.g. a hedger's option + the
    underlying it hedges) into one exposure unit so net-Greeks risk caps treat
    them together (the correlated-bet trap, options edition). Empty string =
    the position is its own group.

    The option fields (``underlying``/``option_type``/``strike_cents``/
    ``expiry``) carry what a pricer needs to *derive* Greeks; they are empty/0
    for non-options.
    """

    instrument_id: str  # canonical id, e.g. "option:BTC-28MAR26-100000-C"
    quantity: int  # signed contracts/shares (negative = short)
    avg_price_cents: int  # integer cents per unit
    multiplier: int = 1  # contract multiplier (options 100, futures per registry)
    kind: str = "equity"  # equity | option | future | perp
    leg_group_id: str = ""
    underlying: str = ""  # underlying symbol (for spot lookup + Greeks)
    option_type: str = ""  # "call" | "put" | "" (non-option)
    strike_cents: int = 0
    expiry: str = ""  # ISO date for options, else ""

    def __post_init__(self) -> None:
        for name in ("quantity", "avg_price_cents", "multiplier", "strike_cents"):
            val = getattr(self, name)
            if isinstance(val, bool) or not isinstance(val, int):
                raise ValueError(
                    f"BookPosition.{name} must be int cents/units, got {type(val).__name__}={val!r}"
                )
        if self.multiplier <= 0:
            raise ValueError(f"BookPosition.multiplier must be positive, got {self.multiplier}")

    @property
    def group_key(self) -> str:
        """The exposure-unit key — explicit ``leg_group_id`` or the instrument."""
        return self.leg_group_id or self.instrument_id


@dataclass(frozen=True)
class BookState:
    """An immutable snapshot of the canonical book."""

    sequence: int  # strictly increasing per write
    writer_id: str  # producer id — one-writer soft guard
    written_at: str  # ISO-8601 UTC
    spot_by_underlying: dict[str, int] = field(default_factory=dict)  # symbol -> spot cents
    positions: tuple[BookPosition, ...] = ()
    schema_version: int = SCHEMA_VERSION

    def __post_init__(self) -> None:
        if isinstance(self.sequence, bool) or not isinstance(self.sequence, int):
            raise ValueError(f"BookState.sequence must be int, got {self.sequence!r}")
        for sym, spot in self.spot_by_underlying.items():
            if isinstance(spot, bool) or not isinstance(spot, int):
                raise ValueError(f"spot for {sym!r} must be int cents, got {spot!r}")

    def to_json_obj(self) -> dict:
        """Plain-JSON dict (positions as a list of dicts)."""
        return {
            "schema_version": self.schema_version,
            "sequence": self.sequence,
            "writer_id": self.writer_id,
            "written_at": self.written_at,
            "spot_by_underlying": dict(self.spot_by_underlying),
            "positions": [asdict(p) for p in self.positions],
        }

    @classmethod
    def from_json_obj(cls, raw: dict) -> BookState:
        """Parse a JSON dict. Field-whitelisted so unknown keys (a newer minor
        writer) parse cleanly; a newer *major* ``schema_version`` is rejected."""
        ver = int(raw.get("schema_version", SCHEMA_VERSION))
        if ver > SCHEMA_VERSION:
            raise ValueError(
                f"book schema_version {ver} > supported {SCHEMA_VERSION}; reader is out of date"
            )
        allowed = {f for f in BookPosition.__dataclass_fields__}
        positions = tuple(
            BookPosition(**{k: v for k, v in p.items() if k in allowed})
            for p in raw.get("positions", [])
        )
        return cls(
            sequence=int(raw["sequence"]),
            writer_id=str(raw.get("writer_id", "")),
            written_at=str(raw.get("written_at", "")),
            spot_by_underlying={
                str(k): int(v) for k, v in raw.get("spot_by_underlying", {}).items()
            },
            positions=positions,
            schema_version=ver,
        )


@dataclass(frozen=True)
class LegGreeks:
    """Position-level Greeks (derived, never stored in the book)."""

    delta: float = 0.0
    gamma: float = 0.0
    vega: float = 0.0


#: A pricer the caller supplies — given a position and its underlying spot
#: (cents, or None if unknown), returns that position's Greeks. The book never
#: prices anything itself; OCaml owns pricing. ``net_greeks_by_leg_group`` only
#: aggregates.
GreeksPricer = Callable[[BookPosition, "int | None"], LegGreeks]


def net_greeks_by_leg_group(state: BookState, pricer: GreeksPricer) -> dict[str, LegGreeks]:
    """Derive **net** delta/gamma/vega per ``leg_group_id`` (Greeks-on-read).

    This is the seam the future ``MultiLegOptionLimitChecker`` uses to cap a
    *combination* (collar/iron-condor/opener+hedge) as one net-Greeks unit
    instead of checking each leg independently. Pure + testable with a stub
    pricer; the book stores no Greeks.
    """
    groups: dict[str, list[BookPosition]] = defaultdict(list)
    for p in state.positions:
        groups[p.group_key].append(p)

    out: dict[str, LegGreeks] = {}
    for key, legs in groups.items():
        nd = ng = nv = 0.0
        for leg in legs:
            spot = state.spot_by_underlying.get(leg.underlying) if leg.underlying else None
            g = pricer(leg, spot)
            nd += g.delta
            ng += g.gamma
            nv += g.vega
        out[key] = LegGreeks(delta=nd, gamma=ng, vega=nv)
    return out


# ---------------------------------------------------------------------------
# Directory + atomic IO (mirrors DXBridge security posture)
# ---------------------------------------------------------------------------


def _ensure_secure_dir(path: Path) -> None:
    """Create *path* 0700, or verify an existing dir is owned + not a symlink.

    Mirrors :class:`sibyl.ipc.bridge.DXBridge.__init__` so the book dir gets the
    same hardening as the rest of the IPC surface.
    """
    if path.is_symlink():
        raise RuntimeError(f"book dir is a symlink: {path} -> {os.readlink(path)}; refusing")
    if path.exists():
        st = os.lstat(str(path))
        if st.st_uid != os.getuid():
            raise RuntimeError(
                f"book dir {path} owned by uid {st.st_uid}, expected {os.getuid()}; refusing"
            )
        if stat.S_IMODE(st.st_mode) & (stat.S_IRWXG | stat.S_IRWXO):
            os.chmod(str(path), 0o700)
    else:
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(str(path), 0o700)


def _atomic_write_json(target: Path, obj: dict) -> None:
    """Write *obj* as JSON to *target* atomically (tmp + ``os.rename``).

    A concurrent reader sees either the previous file or the new one — never a
    partial write. fsync skipped on tmpfs (``/tmp`` is in-memory).
    """
    content = json.dumps(obj, separators=(",", ":")).encode()
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp")
    try:
        os.write(fd, content)
        if not str(target).startswith("/tmp"):
            os.fsync(fd)
        os.close(fd)
        fd = -1
        os.rename(tmp, str(target))
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _safe_read_json(target: Path) -> dict | None:
    """Read JSON; ``None`` on missing **or corrupt** (resilient, logs once).

    The canonical book must not crash a reader on a transient bad read — the
    hedger holds its current position. Corrupt = a torn/partial file from a
    crash mid-write, which the next atomic write repairs.
    """
    try:
        raw = target.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:  # pragma: no cover — defensive
        logger.warning("book read failed (%s): %s", target, exc)
        return None
    if not raw.strip():
        return None
    try:
        obj = json.loads(raw)
    except (json.JSONDecodeError, ValueError) as exc:
        logger.warning("book at %s is corrupt/partial (%s); treating as no-data", target, exc)
        return None
    return obj if isinstance(obj, dict) else None


# ---------------------------------------------------------------------------
# Writer (one per process; one process per fleet)
# ---------------------------------------------------------------------------


class BookWriter:
    """The single writer of the canonical book.

    Sequence is monotonic across restarts: on construction it seeds from the
    on-disk sequence, and each :meth:`write` advances past whatever is currently
    on disk. A foreign ``writer_id`` already on disk is logged (a soft
    two-writer alarm — the contract is *one* writer) but not fatal, matching the
    DXBridge producer-id posture.
    """

    def __init__(self, *, writer_id: str, base_dir: str = IPC_BASE_DIR) -> None:
        if not writer_id:
            raise ValueError("BookWriter requires a non-empty writer_id (one-writer guard)")
        self.writer_id = writer_id
        base = Path(base_dir)
        # Reject a symlinked IPC root (redirection attack) — mirrors DXBridge.
        if base.is_symlink():
            raise RuntimeError(
                f"IPC base_dir is a symlink: {base} -> {os.readlink(base)}; refusing"
            )
        self.book_dir = base / BOOK_SUBDIR
        _ensure_secure_dir(self.book_dir)
        self.path = self.book_dir / BOOK_FILENAME
        self._sequence = self._on_disk_sequence()

    def _on_disk_sequence(self) -> int:
        raw = _safe_read_json(self.path)
        if not raw:
            return 0
        existing_writer = str(raw.get("writer_id", ""))
        if existing_writer and existing_writer != self.writer_id:
            logger.warning(
                "book already written by writer_id=%r; this writer is %r — "
                "the canonical book must have exactly one writer",
                existing_writer,
                self.writer_id,
            )
        try:
            return int(raw.get("sequence", 0))
        except (TypeError, ValueError):
            return 0

    def write(
        self,
        positions: list[BookPosition],
        spot_by_underlying: dict[str, int],
        *,
        now: str | None = None,
    ) -> BookState:
        """Publish a new snapshot. Returns the written :class:`BookState`.

        ``sequence`` advances past both the in-memory counter and whatever is
        currently on disk, so monotonicity survives a peer/restart writing in
        between.
        """
        next_seq = max(self._sequence, self._on_disk_sequence()) + 1
        state = BookState(
            sequence=next_seq,
            writer_id=self.writer_id,
            written_at=now or _now_iso(),
            spot_by_underlying=dict(spot_by_underlying),
            positions=tuple(positions),
        )
        _atomic_write_json(self.path, state.to_json_obj())
        self._sequence = next_seq
        return state


# ---------------------------------------------------------------------------
# Reader (any number; pure)
# ---------------------------------------------------------------------------


class BookReader:
    """A pure reader of the canonical book with sequence-gap detection."""

    def __init__(self, *, base_dir: str = IPC_BASE_DIR) -> None:
        self.path = Path(base_dir) / BOOK_SUBDIR / BOOK_FILENAME
        self._last_sequence: int | None = None

    def read(self) -> BookState | None:
        """Read the current book. ``None`` if absent or corrupt (resilient).

        Does **not** track/alarm on sequence — use :meth:`read_checked` for the
        gap-detecting read.
        """
        raw = _safe_read_json(self.path)
        if raw is None:
            return None
        try:
            return BookState.from_json_obj(raw)
        except (KeyError, ValueError, TypeError) as exc:
            logger.warning("book parse failed at %s: %s", self.path, exc)
            return None

    def read_checked(self) -> BookState | None:
        """Read + assert ``sequence`` is contiguous with the previous read.

        Returns the state on a normal increment (or an unchanged re-read).
        Raises :class:`SequenceGapError` when an update was missed (jump) or the
        sequence rewound (writer restart) — the *alarm*. The reader's baseline
        is advanced to the observed sequence **before** raising, so catching the
        alarm and continuing resyncs cleanly. ``None`` when no book exists yet.
        """
        state = self.read()
        if state is None:
            return None
        prev = self._last_sequence
        self._last_sequence = state.sequence
        if prev is None:
            return state  # first read establishes the baseline
        if state.sequence == prev or state.sequence == prev + 1:
            return state  # unchanged re-read, or a clean single increment
        raise SequenceGapError(expected=prev + 1, got=state.sequence, state=state)

    def resync(self) -> None:
        """Forget the tracked sequence — the next :meth:`read_checked` re-baselines."""
        self._last_sequence = None


def is_stale(state: BookState, *, now: datetime | None = None, max_age_seconds: float) -> bool:
    """True if *state* was written more than ``max_age_seconds`` ago.

    Staleness is a *freshness* concern distinct from sequence gaps: the book can
    be perfectly contiguous yet old (the writer stalled). A hedger should refuse
    to act on a stale book. ``written_at`` that won't parse counts as stale.
    """
    ref = now or datetime.now(UTC)
    try:
        written = datetime.strptime(state.written_at, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
    except (ValueError, TypeError):
        return True
    return (ref - written).total_seconds() > max_age_seconds
