"""File-based IPC bridge to OCaml Sibyl-DX derivatives engine.

Mirrors OCaml lib/ipc/bridge.ml — atomic writes (tmp + os.rename),
tolerant reads (None on missing, raise on corrupt JSON).

Protocol files in base_dir (default /tmp/sibyl-dx/):
  positions.json       — OCaml writes, Python reads
  signals.json         — Python writes, OCaml reads
  halt.json            — either writes, both read
  heartbeat.json       — both write their own timestamp
  regime.json          — Python writes, OCaml reads
  vol_regime.json      — OCaml writes, Python reads
  vol_arb_status.json  — OCaml writes, Python reads
"""

from __future__ import annotations

import fcntl
import json
import logging
import math
import os
import stat
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

try:
    import orjson as _orjson

    _HAS_ORJSON = True
except ImportError:
    _orjson = None  # type: ignore[assignment]
    _HAS_ORJSON = False

from sibyl.constants import IPC_BASE_DIR
from sibyl.ipc.message import (
    ArbOpportunity,
    ArbQueue,
    ContractEdge,
    EdgeQueue,
    FestinaConvictionQueue,
    GreeksRequest,
    GreeksResponse,
    HaltState,
    Heartbeat,
    MLSignal,
    OptionsMarketDataQueue,
    OrderRequest,
    OrderResponse,
    PnlAttributionIPC,
    PositionLedger,
    RegimeIPC,
    SignalQueue,
    VolArbIPC,
    VolRegimeIPC,
    arb_queue_from_json,
    edge_queue_from_json,
    festina_conviction_queue_from_json,
    greeks_response_from_json,
    halt_state_from_json,
    order_request_from_json,
    pnl_attribution_ipc_from_json,
    position_ledger_from_json,
    regime_ipc_from_json,
    to_json,
    vol_arb_ipc_from_json,
    vol_regime_ipc_from_json,
)

logger = logging.getLogger(__name__)

DEFAULT_BASE_DIR = IPC_BASE_DIR

#: Set by ``tests/conftest.py`` at IMPORT time to a session-scoped temp dir.
#: It exists because the other two signals do not cross ``exec``: a test that
#: shells out (135 test files import ``subprocess``; ``tests/unit/test_sibyl_main.py``
#: runs ``python -m sibyl ...``) produces a child that inherits
#: ``PYTEST_CURRENT_TEST`` but has no pytest in ``sys.modules`` and none of the
#: parent's monkeypatching. An environment variable is the only thing a child
#: inherits, so it carries both the redirect and the "this is a test process"
#: fact. It is set only by the pytest process and its descendants and does not
#: outlive them, so a systemd daemon (which gets its env from
#: ``/etc/sibyl/env``) never sees it.
TEST_IPC_DIR_ENV = "SIBYL_IPC_TEST_DIR"


def _in_test_process() -> bool:
    """True inside a pytest run OR any process a pytest run spawned.

    Two independent signals, either of which is sufficient:

    * ``TEST_IPC_DIR_ENV`` — set by the root conftest at import time, so it is
      live during collection (before any fixture) and is inherited across
      ``fork``/``exec``.
    * ``PYTEST_CURRENT_TEST`` AND ``"pytest" in sys.modules`` — the codebase's
      existing idiom (``sibyl.db._under_pytest``). Both conjuncts are
      load-bearing there: the env var alone can leak into a live daemon whose
      unit inherited a dispatch-worker environment, and ``sys.modules`` alone
      is true for any process that merely imported pytest.
    """
    if os.environ.get(TEST_IPC_DIR_ENV):
        return True
    return bool(os.environ.get("PYTEST_CURRENT_TEST") and "pytest" in sys.modules)


def _is_production_ipc_dir(base_dir: str | os.PathLike[str]) -> bool:
    """True when *base_dir* names the production IPC directory.

    ``realpath`` on both sides so ``/tmp/sibyl-dx``, ``/tmp/sibyl-dx/`` and
    macOS's ``/private/tmp/sibyl-dx`` all compare equal. ``realpath`` does not
    require the path to exist.
    """
    return os.path.realpath(str(base_dir)) == os.path.realpath(IPC_BASE_DIR)


class ProductionIPCWriteRefused(RuntimeError):
    """A test process tried to open the production IPC directory.

    Raised by ``DXBridge.__init__`` — i.e. in the callee, where a test's
    patching cannot route around it. The seal has to live here because the
    2026-09-16 incident (#2249) was caused by a test that patched only the
    repository and the broker client: ``festina execute`` then ran for real
    and ``DXBridge()`` wrote ``/tmp/sibyl-dx/festina_conviction.json`` on the
    CI host, which runs as the same uid that owns that directory, so every
    ownership guard passed. It clobbered a live 301-ticker allocation with an
    empty one and the OCaml CSP strategy silently produced zero candidates for
    weeks. ``DXBridge.__init__`` also calls ``cleanup_stale()``, so merely
    CONSTRUCTING a bridge on the production directory can delete peer IPC
    files — reads are not safe either.
    """


def _now_iso() -> str:
    """ISO 8601 UTC timestamp matching OCaml's Time_float.to_string_iso8601_basic."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_iso(ts: str) -> datetime:
    """Parse ISO 8601 timestamp, tolerating various formats."""
    # Handle OCaml's basic format (no separators) and standard format
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y%m%dT%H%M%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return datetime.strptime(ts, fmt).replace(tzinfo=UTC)
        except ValueError:
            pass
    # Fallback: fromisoformat handles most ISO 8601 variants
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def hmm_regime_to_ocaml_direction(hmm_regime: float | int | None) -> int:
    """Map a Python HMM regime label to OCaml's regime-router direction code.

    Python ``HMMRegimeDetector.predict`` emits ``hmm_regime`` from
    ``state_order`` sorted ASCENDING by mean return (hmm_regime.py:107-111):
    ``0=bear, 1=neutral, 2=bull``. OCaml ``Regime.direction_of_int`` uses the
    OPPOSITE ordinal — ``0=Bull, 1=Neutral, 2=Bear`` (regime.ml:25). The two
    are mirror images, so ``direction = 2 - regime``.

    ``None``/NaN/out-of-range coerce to ``1`` (Neutral) so a missing or
    malformed regime never silently ships a wrong-direction signal to the
    OCaml strategies (which scale live delta-hedge / MM / vol-arb params on it).
    """
    if hmm_regime is None:
        return 1
    if isinstance(hmm_regime, float) and hmm_regime != hmm_regime:  # NaN
        return 1
    try:
        r = int(hmm_regime)
    except (TypeError, ValueError):
        return 1
    if r not in (0, 1, 2):
        return 1
    return 2 - r


class DXBridge:
    """File-based IPC bridge to OCaml Sibyl-DX derivatives engine."""

    def __init__(self, base_dir: str | None = None) -> None:
        # Resolve the default at CALL time, not at def time: binding
        # DEFAULT_BASE_DIR into the signature made the production path
        # unpatchable, so the root conftest's isolation fixture could not
        # redirect it (#2249).
        if base_dir is None:
            base_dir = DEFAULT_BASE_DIR
            # Last-resort redirect for a process the conftest's monkeypatch
            # cannot reach — a subprocess a test spawned. Only consulted when
            # the resolved default IS production, so the per-test
            # DEFAULT_BASE_DIR patch still wins in-process.
            if _is_production_ipc_dir(base_dir):
                redirect = os.environ.get(TEST_IPC_DIR_ENV)
                if redirect:
                    base_dir = redirect
        # Fail closed: a test process must never open the production IPC dir.
        # This is the only layer a test cannot bypass — the conftest fixture
        # below it is ergonomics, this is the seal. See
        # ProductionIPCWriteRefused for the incident. It runs BEFORE any
        # filesystem mutation (mkdir/chmod/cleanup_stale) on purpose:
        # constructing a bridge is itself destructive.
        if _in_test_process() and _is_production_ipc_dir(base_dir):
            raise ProductionIPCWriteRefused(
                f"refusing to open the production IPC directory {base_dir!r} from a "
                "test process or one it spawned (#2249: a unit test clobbered the "
                "live Festina conviction IPC on the CI host). Pass an explicit "
                "base_dir under tmp_path, or rely on the autouse `_isolate_dx_ipc` "
                f"fixture in tests/conftest.py, which redirects the default and "
                f"exports ${TEST_IPC_DIR_ENV} for child processes."
            )
        self.base_dir = Path(base_dir)
        self.source = "sibyl"

        # Security: reject symlinks to prevent redirection attacks
        if self.base_dir.is_symlink():
            raise RuntimeError(
                f"IPC base_dir is a symlink: {self.base_dir} -> "
                f"{os.readlink(self.base_dir)}. "
                "Refusing to use a symlinked IPC directory."
            )

        if self.base_dir.exists():
            # Verify ownership and permissions on existing directory
            dir_stat = os.lstat(str(self.base_dir))
            if dir_stat.st_uid != os.getuid():
                raise RuntimeError(
                    f"IPC base_dir {self.base_dir} is owned by uid "
                    f"{dir_stat.st_uid}, expected {os.getuid()}. "
                    "Refusing to use a directory owned by another user."
                )
            current_mode = stat.S_IMODE(dir_stat.st_mode)
            if current_mode & (stat.S_IRWXG | stat.S_IRWXO):
                logger.warning(
                    "IPC base_dir %s has overly permissive mode %o "
                    "(group/other access). Tightening to 0700.",
                    self.base_dir,
                    current_mode,
                )
                os.chmod(str(self.base_dir), 0o700)
        else:
            self.base_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(str(self.base_dir), 0o700)

        # Clean up stale IPC files from previous runs to prevent
        # re-processing of old order requests on restart
        self.cleanup_stale()

    def _path(self, filename: str) -> Path:
        return self.base_dir / filename

    # ── Atomic I/O ────────────────────────────────────────

    def _atomic_write(self, filename: str, content: str) -> None:
        """Write content atomically via tmp file + os.rename.

        Skips fsync on tmpfs (/tmp) — it's in-memory, fsync is a no-op syscall.
        """
        target = self._path(filename)
        fd, tmp_path = tempfile.mkstemp(
            dir=str(self.base_dir), suffix=".tmp", prefix=f".{filename}."
        )
        try:
            os.write(fd, content.encode())
            # Skip fsync on tmpfs — /tmp is in-memory, fsync costs a syscall for nothing
            if not str(self.base_dir).startswith("/tmp"):
                os.fsync(fd)
            os.close(fd)
            fd = -1  # Mark as closed
            os.rename(tmp_path, str(target))
        except BaseException:
            if fd >= 0:
                os.close(fd)
            # Clean up tmp on failure
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def _read_json(self, filename: str) -> dict | None:
        """Read JSON from file. Returns None if missing, raises on corrupt.

        Uses orjson for faster deserialization when available.
        """
        path = self._path(filename)
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return None
        if _HAS_ORJSON:
            return _orjson.loads(raw)  # type: ignore[no-any-return]
        return json.loads(raw)  # type: ignore[no-any-return]

    # ── Stale file cleanup ──────────────────────────────────

    def cleanup_stale(self, max_age_s: float = 300.0) -> int:
        """Remove .json files in base_dir older than *max_age_s* seconds.

        Producer-id guard: if the file's JSON has a "source" field not equal
        to "sibyl" (e.g. "dx" means written by OCaml), PRESERVE it — otherwise
        a Python restart would wipe a freshly-written OCaml order_response.json
        that Python hasn't consumed yet.  Files without a "source" field fall
        through to mtime-only cleanup.

        Returns the number of files removed.  Called automatically on init
        to prevent stale IPC state from previous runs.
        """
        my_source = "sibyl"
        removed = 0
        try:
            for entry in self.base_dir.iterdir():
                if entry.suffix != ".json":
                    continue
                try:
                    age = time.time() - entry.stat().st_mtime
                    if age <= max_age_s:
                        continue
                    # Ownership check. Conservative default: if we can't read
                    # the JSON or the source field is missing, PRESERVE the
                    # file rather than delete (Gemini review: malformed JSON
                    # falling through to unlink is a data-loss risk).
                    # We only delete when we're CONFIRMED owner (source == self).
                    confirmed_self = False
                    try:
                        data = json.loads(entry.read_text())
                        src = data.get("source") if isinstance(data, dict) else None
                        if src == my_source:
                            confirmed_self = True
                    except Exception:  # noqa: BLE001 — any read/parse failure = preserve (conservative)
                        pass
                    if not confirmed_self:
                        logger.debug(
                            "IPC cleanup: preserving %s (ownership unclear, age %.0fs)",
                            entry.name,
                            age,
                        )
                        continue
                    entry.unlink()
                    logger.info(
                        "IPC cleanup: removed stale file %s (age %.0fs > %.0fs)",
                        entry.name,
                        age,
                        max_age_s,
                    )
                    removed += 1
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    logger.warning("IPC cleanup: error checking %s: %s", entry.name, exc)
        except OSError as exc:
            logger.warning("IPC cleanup: error listing %s: %s", self.base_dir, exc)
        return removed

    # ── Signals (Python writes, OCaml reads) ──────────────

    def write_signals(self, signals: list[MLSignal]) -> None:
        """Write ML signals for OCaml to consume."""
        queue = SignalQueue(signals=signals, updated_at=_now_iso())
        self._atomic_write("signals.json", to_json(queue) + "\n")
        logger.debug("wrote %d signals to IPC", len(signals))

    def clear_signals(self) -> None:
        """Remove signals file (Python-side cleanup)."""
        path = self._path("signals.json")
        try:
            path.unlink()
        except FileNotFoundError:
            pass

    # ── Positions (OCaml writes, Python reads) ────────────

    def read_positions(self) -> PositionLedger | None:
        """Read OCaml's current derivative positions. None if no file."""
        data = self._read_json("positions.json")
        if data is None:
            return None
        return position_ledger_from_json(data)

    # ── Halt (either writes, both read) ───────────────────

    def write_halt(self, reason: str) -> None:
        """Write halt sentinel to stop both systems."""
        halt = HaltState(
            halted=True,
            reason=reason,
            source=self.source,
            halted_at=_now_iso(),
        )
        self._atomic_write("halt.json", to_json(halt) + "\n")
        logger.warning("IPC halt written: %s", reason)

    def read_halt(self) -> HaltState | None:
        """Read halt sentinel. None if no file."""
        data = self._read_json("halt.json")
        if data is None:
            return None
        return halt_state_from_json(data)

    def clear_halt(self) -> None:
        """Remove halt sentinel."""
        path = self._path("halt.json")
        try:
            path.unlink()
        except FileNotFoundError:
            pass

    # ── Heartbeat ─────────────────────────────────────────

    @contextmanager
    def _heartbeat_lock(self) -> Iterator[None]:
        """Native flock shared with OCaml; fresh descriptor also excludes threads.

        The stable lock inode is never renamed/unlinked. Lock ownership covers
        the full transaction and ends on close, exception or process death.
        """
        path = self._path(".heartbeat.lock")
        fd = os.open(
            path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600
        )
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise ValueError("heartbeat lock must be an owned regular file")
            deadline = time.monotonic() + 0.25
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("heartbeat lock busy beyond 250ms") from None
                    time.sleep(0.005)
            linked = path.lstat()
            if not stat.S_ISREG(linked.st_mode) or (linked.st_dev, linked.st_ino) != (
                info.st_dev,
                info.st_ino,
            ):
                raise ValueError("heartbeat lock path changed during acquisition")
            yield
        finally:
            os.close(fd)

    def _read_heartbeat(self) -> dict | None:
        path = self._path("heartbeat.json")
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("heartbeat must be a regular file")
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode):
                raise ValueError("heartbeat must be a regular file")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                raw = stream.read(65537)
            if len(raw) > 65536:
                raise ValueError("heartbeat exceeds 64KiB")
            data = json.loads(raw)
        finally:
            os.close(fd)
        if not isinstance(data, dict) or any(
            data.get(key) is not None and not isinstance(data[key], str)
            for key in ("dx_last_seen", "sibyl_last_seen", "correlation_id")
        ):
            raise ValueError("malformed heartbeat fields")
        return data

    def write_heartbeat(self) -> None:
        """Publish aggregate Python-role liveness; no individual owner proof."""
        with self._heartbeat_lock():
            existing = self._read_heartbeat() or {}
            hb = Heartbeat(
                dx_last_seen=existing.get("dx_last_seen"),
                sibyl_last_seen=_now_iso(),
                correlation_id=existing.get("correlation_id"),
            )
            self._atomic_write("heartbeat.json", to_json(hb) + "\n")

    def check_dx_alive(self, max_age_s: float = 30.0) -> bool:
        """Check aggregate DX-role freshness; invalid evidence is never alive."""
        try:
            if isinstance(max_age_s, bool) or not math.isfinite(max_age_s) or max_age_s <= 0:
                return False
            data = self._read_heartbeat()
            if data is None or data.get("dx_last_seen") is None:
                return False
            seen = _parse_iso(data["dx_last_seen"])
            if seen.tzinfo is None or seen.utcoffset() is None:
                return False
            age = (datetime.now(UTC) - seen).total_seconds()
            return math.isfinite(age) and 0 <= age < max_age_s
        except (OSError, ValueError, TypeError, OverflowError):
            return False

    # ── Regime (Python writes, OCaml reads) ───────────────

    def write_regime(
        self,
        direction: int,
        probs: list[float],
        realized_vol: float,
        source: str = "hmm_v1",
    ) -> None:
        """Write HMM regime state for OCaml's regime router."""
        regime = RegimeIPC(
            direction=direction,
            direction_probs=probs,
            realized_vol_24h=realized_vol,
            updated_at=_now_iso(),
            source=source,
        )
        self._atomic_write("regime.json", to_json(regime) + "\n")

    def read_regime(self) -> RegimeIPC | None:
        """Read regime state (for testing/diagnostics)."""
        data = self._read_json("regime.json")
        if data is None:
            return None
        return regime_ipc_from_json(data)

    # ── Vol Regime (OCaml writes, Python reads) ──────────

    def read_vol_regime(self) -> VolRegimeIPC | None:
        """Read high-freq vol regime state from OCaml DX."""
        data = self._read_json("vol_regime.json")
        if data is None:
            return None
        return vol_regime_ipc_from_json(data)

    # ── Vol Arb (OCaml writes, Python reads) ─────────────

    def read_vol_arb(self) -> VolArbIPC | None:
        """Read SVI fitter vol arb z-scores from OCaml DX."""
        data = self._read_json("vol_arb_status.json")
        if data is None:
            return None
        return vol_arb_ipc_from_json(data)

    def read_pnl_attribution(self) -> PnlAttributionIPC | None:
        """Read Greeks-decomposed P&L attribution from OCaml DX (ADR-012 D4).

        A book-level feature for Python ML: theta-carry vs directional vs vol.
        Returns ``None`` until the OCaml trader publishes an attribution (e.g.
        at a daily boundary).
        """
        data = self._read_json("pnl_attribution.json")
        if data is None:
            return None
        return pnl_attribution_ipc_from_json(data)

    # ── Contract edges (Python writes, OCaml reads) ────

    def write_edges(self, edges: list[ContractEdge], scan_cycle: int) -> None:
        """Write contract edges for OCaml EdgeHarvester to consume."""
        import time as _time

        queue = EdgeQueue(
            edges=edges,
            updated_at=_now_iso(),
            scan_cycle=scan_cycle,
            generated_at_epoch=_time.time(),
        )
        self._atomic_write("contract_edges.json", to_json(queue) + "\n")
        logger.debug("wrote %d edges to IPC (cycle %d)", len(edges), scan_cycle)

    def read_edges(self) -> EdgeQueue | None:
        """Read contract edges (for testing/diagnostics)."""
        data = self._read_json("contract_edges.json")
        if data is None:
            return None
        return edge_queue_from_json(data)

    def clear_edges(self) -> None:
        """Remove edges file."""
        try:
            self._path("contract_edges.json").unlink()
        except FileNotFoundError:
            pass

    # ── Arb opportunities (Python writes, OCaml reads) ─

    def write_arb_opportunities(
        self,
        opps: list[ArbOpportunity],
        scan_cycle: int,
    ) -> None:
        """Write cross-exchange arb opportunities for OCaml."""
        queue = ArbQueue(
            opportunities=opps,
            updated_at=_now_iso(),
            scan_cycle=scan_cycle,
        )
        self._atomic_write("arb_opportunities.json", to_json(queue) + "\n")
        logger.debug("wrote %d arb opps to IPC (cycle %d)", len(opps), scan_cycle)

    def read_arb_opportunities(self) -> ArbQueue | None:
        """Read arb opportunities (for testing/diagnostics)."""
        data = self._read_json("arb_opportunities.json")
        if data is None:
            return None
        return arb_queue_from_json(data)

    # ── Order proxy (OCaml writes, Python reads + executes) ──

    def read_order_request(self) -> OrderRequest | None:
        """Read options order request from OCaml. None if no file."""
        data = self._read_json("order_request.json")
        if data is None:
            return None
        return order_request_from_json(data)

    def write_order_response(self, response: OrderResponse) -> None:
        """Write execution result back to OCaml."""
        self._atomic_write("order_response.json", to_json(response) + "\n")
        logger.info(
            "IPC order response: req=%s status=%s",
            response.request_id,
            response.status,
        )

    def clear_order_request(self) -> None:
        """Remove consumed order request file."""
        try:
            self._path("order_request.json").unlink()
        except FileNotFoundError:
            pass

    # ── Greeks service (Python writes request, OCaml responds) ──

    def write_greeks_request(self, request: GreeksRequest) -> None:
        """Write Greeks computation request for OCaml."""
        self._atomic_write("greeks_request.json", to_json(request) + "\n")

    def read_greeks_response(self) -> GreeksResponse | None:
        """Read Greeks response from OCaml. None if not yet computed."""
        data = self._read_json("greeks_response.json")
        if data is None:
            return None
        return greeks_response_from_json(data)

    def clear_greeks_response(self) -> None:
        """Remove consumed Greeks response."""
        try:
            self._path("greeks_response.json").unlink()
        except FileNotFoundError:
            pass

    # ── Festina conviction (Python writes, OCaml reads) ────

    def write_festina_conviction(self, queue: FestinaConvictionQueue) -> None:
        """Publish Festina's HOLD/WATCH conviction set for OCaml strategy gating.

        Written after `sibyl festina execute` completes `plan_orders`. OCaml
        CSP strategy reads this to refuse put-selling on names not in
        Festina's current conviction set (ADR-002 overlay discipline).
        """
        self._atomic_write("festina_conviction.json", to_json(queue) + "\n")
        logger.info(
            "wrote festina_conviction IPC: %d tickers (run_id=%d)",
            len(queue.tickers),
            queue.run_id,
        )

    def read_festina_conviction(self) -> FestinaConvictionQueue | None:
        """Read Festina conviction queue (for testing/diagnostics)."""
        data = self._read_json("festina_conviction.json")
        if data is None:
            return None
        return festina_conviction_queue_from_json(data)

    # ── Options market data (Python writes, OCaml reads) ────

    def write_options_market_data(self, queue: OptionsMarketDataQueue) -> None:
        """Write per-ticker options context for OCaml strategies."""
        self._atomic_write("options_market_data.json", to_json(queue) + "\n")
        logger.debug("wrote options market data for %d tickers", len(queue.tickers))

    # ── Portfolio Greeks (OCaml writes, Python reads) ────────

    def read_portfolio_greeks(self):
        """Typed reader for portfolio_greeks.json written by OCaml coordinator.
        Returns None if the file is missing or corrupt."""
        from sibyl.ipc.message import portfolio_greeks_from_json

        data = self._safe_read_json("portfolio_greeks.json")
        if data is None:
            return None
        try:
            return portfolio_greeks_from_json(data)
        except (KeyError, TypeError, ValueError) as exc:
            logger.warning("portfolio_greeks parse failed: %s", exc)
            return None

    # ── Earnings calendar (Python writes, OCaml reads) ───────

    def read_earnings_calendar(self):
        from sibyl.ipc.message import earnings_calendar_from_json

        data = self._safe_read_json("earnings_calendar.json")
        if data is None:
            return None
        try:
            return earnings_calendar_from_json(data)
        except (KeyError, TypeError, ValueError) as exc:
            logger.warning("earnings_calendar parse failed: %s", exc)
            return None

    # ── Options chain (Python writes, OCaml reads) ───────────

    def read_options_chain(self):
        from sibyl.ipc.message import options_chain_from_json

        data = self._safe_read_json("options_chain.json")
        if data is None:
            return None
        try:
            return options_chain_from_json(data)
        except (KeyError, TypeError, ValueError) as exc:
            logger.warning("options_chain parse failed: %s", exc)
            return None

    # ── Leader signals (Python writes, OCaml reads) ──────────

    def read_leader_signals(self):
        from sibyl.ipc.message import leader_signals_from_json

        data = self._safe_read_json("leader_signals.json")
        if data is None:
            return None
        try:
            return leader_signals_from_json(data)
        except (KeyError, TypeError, ValueError) as exc:
            logger.warning("leader_signals parse failed: %s", exc)
            return None

    # ── Helper ───────────────────────────────────────────────

    def _safe_read_json(self, filename: str):
        """Read a JSON file, returning None on missing/corrupt."""
        import json

        path = self.base_dir / filename
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            logger.debug("IPC read failed for %s: %s", filename, exc)
            return None
