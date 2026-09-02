"""Weekly M2/M4 accrual health — are the v1.1 clocks ADVANCING? (VS-13, D-lite).

The daily 9am digest already RENDERS the release clocks (`incident_digest.
load_release_clocks`); what nothing did weekly is ask the two accrual-bound
criteria the only question that matters between looks: did the evidence GROW,
and is the machinery that grows it alive? Three readings:

* **wave3b** (M2's successor campaign, §9 amendment #2): the filed amendment's
  bytes still match the frozen `campaign.WAVE_3B` record (the anti-forgery
  key); the producer's registration evidence is current (`evaluate_registration`
  — liveness, not a re-gate); the member NAV series and the benchmark are both
  still being written; and the K complete post-cutover paired windows are
  counted against the pre-registered floor — the first-look rule is "K >= 6
  exists", so this reading IS the accrual clock.
* **m4** (MLB merit auto-promotion): the newest ADR-025 watch sidecar's age,
  verdict and candidate — plus the settlement-starvation eyeball: settled MLB
  ledger rows in the last `M4_STARVATION_WINDOW_DAYS`. Zero in-season settled
  rows means the forward gate is not accruing no matter what any unit state
  says (the 2026-08 lesson: the paper book emitted the starved 0.5 stub for
  weeks while every service was "active").
* **m2_legacy** (`control_1n`): echoed for the record, NEVER a detection — it
  is known-frozen at 6 rows (amendment #1's finding); the successor campaign
  is the remedy, and re-alarming a corpse weekly would train the operator to
  ignore the page that matters.

Observe-only toward CAMPAIGN data: it reads files and (via an injected
callable) PG, and writes exactly two artifacts of its own — the snapshot JSON
(the script's) and the one-time FIRST-LOOK LATCH (`wave3b_first_look_latch.
json`, exclusive-create, never rewritten): the moment K first reaches the
floor, the latch freezes the announcement date, the chronologically first
`k_floor` complete windows, and the input files' hashes, so the operator's
look evaluates THAT set — windows that accrue while the operator schedules the
look are not part of it, and waiting cannot grow the sample (panel F16, five
legs). It never pages by itself — journald, the snapshot and the append-only
history line are the surface. Statuses follow the detection contract (`feedback_a_detection_is_not_
a_failure`): ``ok`` / ``detected`` (something is NOT advancing — exit 42, the
house detection status, a successful measurement) / ``unmeasurable`` (the
instrument broke — also never rendered ok; a broken gauge cannot rule the
fire out).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from sibyl.monitoring.window_pairs import evaluate_window_gate, pair_windows
from sibyl.trading.sleeves.campaign import WAVE_3B, CampaignRecord
from sibyl.trading.sleeves.producer import evaluate_registration, load_sessions

__all__ = [
    "ClockReading",
    "evaluate_exit_code",
    "m2_legacy_reading",
    "m4_reading",
    "run_checks",
    "wave3b_reading",
]

# Staleness bounds, in BUSINESS days unless named otherwise. Constants so the
# amendment / a review can cite them; none of them is a §9 parameter — they
# bound the MACHINERY (files being written), never the hypothesis.
MEMBER_SERIES_MAX_LAG_BDAYS = 3  # returns writer runs daily; 3 spans a hiccup + weekend
BENCHMARK_MAX_LAG_BDAYS = 5  # the benchmark producer withholds days fail-soft; a week is a stall
M4_SIDECAR_MAX_AGE_DAYS = 7.0  # a week-old verdict is history, not a current reading
M4_STARVATION_WINDOW_DAYS = 14  # in-season MLB settles daily; two silent weeks = starved
M4_SIDECAR_DIR = Path("data/research")
M4_SIDECAR_GLOB = "watch_*.json"  # same contract as incident_digest._M4_SIDECAR_GLOB
M4_SIDECAR_FALLBACK = "adr025_mlb_look1_latest.json"
RETURNS_DIR = Path("data/research/options_sleeve_returns")
SESSIONS_DIR = Path("data/sleeves")
M2_LEGACY_CONTROL = "control_1n"
FIRST_LOOK_LATCH = Path("data/research/wave3b_first_look_latch.json")
#: MLB settles ~daily inside the season and not at all outside it; a starved or
#: stale M4 reading OFF-season is expected, not a detection. Generous bounds
#: (opening day ≈ late March; postseason settles into early November).
MLB_SEASON_START = (3, 15)
MLB_SEASON_END = (11, 5)


@dataclass(frozen=True)
class ClockReading:
    """One clock, with the raw values the verdict came from (probe convention)."""

    name: str
    status: str  # "ok" | "detected" | "unmeasurable"
    measured: dict[str, Any]
    inferred: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "measured": self.measured,
            "inferred": list(self.inferred),
        }


def _business_days_between(a: date, b: date) -> int:
    if b < a:
        a, b = b, a
    days, cur = 0, a
    while cur < b:
        cur += timedelta(days=1)
        if cur.weekday() < 5:
            days += 1
    return days


def _read_jsonl(path: Path) -> tuple[list[dict[str, Any]] | None, str | None]:
    """(rows, error). A corrupt LINE is an error — a health check must not quietly
    measure a truncated file and report the healthy prefix."""
    if not path.exists():
        return None, f"{path} missing"
    rows: list[dict[str, Any]] = []
    try:
        text = path.read_text()
    except OSError as exc:
        return None, f"{path} unreadable: {exc}"
    for i, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            return None, f"{path}: line {i} unparsable"
    return rows, None


def _last_date(rows: list[dict[str, Any]]) -> str | None:
    dates = sorted(str(r["date"]) for r in rows if r.get("date") is not None)
    return dates[-1] if dates else None


def wave3b_reading(repo: Path, *, as_of: date, record: CampaignRecord = WAVE_3B) -> ClockReading:
    """The successor campaign's accrual clock, keyed on the FILED record."""
    measured: dict[str, Any] = {"record": record.family, "k_floor": record.k_floor}
    inferred: list[str] = []
    detected = False
    unmeasurable = False

    # --- the anti-forgery key: the filed amendment's bytes ---------------------
    doc = repo / record.amendment_doc
    if not doc.exists():
        return ClockReading(
            "wave3b",
            "detected",
            {**measured, "amendment_doc": str(doc)},
            (
                f"the FILED amendment {record.amendment_doc} is missing — the campaign record "
                "points at nothing; no selector output can be trusted",
            ),
        )
    sha = hashlib.sha256(doc.read_bytes()).hexdigest()
    measured["amendment_sha256"] = sha
    if sha != record.amendment_sha256:
        detected = True
        inferred.append(
            "the filed amendment's bytes no longer match campaign.WAVE_3B.amendment_sha256 — "
            "someone edited a frozen document (or forgot to re-pin after a §9 entry)"
        )

    # --- producer liveness (registration evidence, kept current) ---------------
    arm = record.members[0]
    sessions = load_sessions(repo / SESSIONS_DIR / f"sessions_{arm}.jsonl")
    reg = evaluate_registration(sessions, arm=arm, as_of=as_of.isoformat())
    session_dates = sorted(o.session_date for o in sessions if o.arm == arm)
    last_session = session_dates[-1] if session_dates else None
    session_lag = (
        _business_days_between(date.fromisoformat(last_session), as_of) if last_session else None
    )
    measured["registration"] = {
        "green_streak": reg.green_streak,
        "verified_fills": reg.verified_fills,
        "may_register": reg.may_register,
        "last_session": last_session,
        "session_lag_bdays": session_lag,
    }
    # NOT reg.may_register directly: its 1-bday staleness bound is right for
    # REGISTERING (committing a window starting now) and wrong for a Monday-
    # morning weekly check that runs before that day's session and spans
    # holidays. The weekly liveness question is only "has the producer run
    # recently, with its evidence intact".
    if reg.green_streak < reg.required_streak or reg.verified_fills < 1:
        detected = True
        inferred.append(f"producer evidence regressed: {reg.reason}")
    elif session_lag is None or session_lag > MEMBER_SERIES_MAX_LAG_BDAYS:
        detected = True
        inferred.append(
            f"producer's last session {last_session or 'never'} is {session_lag} business "
            f"days old (max {MEMBER_SERIES_MAX_LAG_BDAYS}) — sessions stopped"
        )

    # --- both series still being written ---------------------------------------
    member_rows, err = _read_jsonl(repo / RETURNS_DIR / f"{record.member_series[0]}.jsonl")
    bench_rows, berr = _read_jsonl(repo / RETURNS_DIR / f"{record.benchmark_series}.jsonl")
    # The internal control (ranking-only secondary) is written by the same daily
    # writer run — but through a FAIL-SOFT branch, so it can freeze while the
    # member series stays current. That is the exact M2 `control_1n` failure
    # mode, and this PR must not rebuild it unwatched (panel F16, Kimi C1).
    ctrl_rows, cerr = _read_jsonl(repo / RETURNS_DIR / f"{record.internal_control_series}.jsonl")
    for label, rows, error, max_lag in (
        ("member_series", member_rows, err, MEMBER_SERIES_MAX_LAG_BDAYS),
        ("benchmark", bench_rows, berr, BENCHMARK_MAX_LAG_BDAYS),
        ("internal_control", ctrl_rows, cerr, MEMBER_SERIES_MAX_LAG_BDAYS),
    ):
        if rows is None:
            unmeasurable = True
            measured[label] = {"error": error}
            inferred.append(f"{label}: {error}")
            continue
        last = _last_date(rows)
        lag = _business_days_between(date.fromisoformat(last), as_of) if last else None
        measured[label] = {"rows": len(rows), "last_date": last, "lag_bdays": lag}
        if last is None or (lag is not None and lag > max_lag):
            detected = True
            inferred.append(
                f"{label} last row {last or 'never'} is {lag} business days old "
                f"(max {max_lag}) — the series is not being written"
            )

    # --- the K clock itself -----------------------------------------------------
    if member_rows is not None and bench_rows is not None:
        confirmatory = [r for r in member_rows if str(r.get("date", "")) >= record.effective_date]
        measured["calibration_rows_excluded"] = len(member_rows) - len(confirmatory)
        try:
            pairing = pair_windows(confirmatory, bench_rows)
            verdict = evaluate_window_gate(pairing, k_floor=record.k_floor)
            measured["windows"] = {
                "k": verdict.n_windows,
                "k_floor": record.k_floor,
                "excluded": pairing.excluded_windows,
                "first_look_reached": verdict.evaluable,
            }
            latch = repo / FIRST_LOOK_LATCH
            if latch.exists():
                try:
                    latched = json.loads(latch.read_text())
                except (OSError, ValueError):
                    unmeasurable = True
                    inferred.append("first-look latch unreadable — the frozen look set is gone")
                else:
                    measured["first_look_latch"] = {
                        "latched_as_of": latched.get("latched_as_of"),
                        "k_at_latch": latched.get("k_at_latch"),
                    }
                    inferred.append(
                        f"first look LATCHED {latched.get('latched_as_of')}: the look "
                        f"evaluates the chronologically first {record.k_floor} windows "
                        "frozen there — accrual since is NOT part of it (operator action)"
                    )
            elif verdict.evaluable:
                windows = sorted(pairing.windows, key=lambda w: w.end)
                payload = {
                    "latched_as_of": as_of.isoformat(),
                    "k_at_latch": verdict.n_windows,
                    "k_floor": record.k_floor,
                    "look_windows": [
                        {"start": w.start.isoformat(), "end": w.end.isoformat()}
                        for w in windows[: record.k_floor]
                    ],
                    "all_complete_windows": [
                        {"start": w.start.isoformat(), "end": w.end.isoformat()} for w in windows
                    ],
                    "member_sha256": hashlib.sha256(
                        (repo / RETURNS_DIR / f"{record.member_series[0]}.jsonl").read_bytes()
                    ).hexdigest(),
                    "benchmark_sha256": hashlib.sha256(
                        (repo / RETURNS_DIR / f"{record.benchmark_series}.jsonl").read_bytes()
                    ).hexdigest(),
                    "amendment_sha256": record.amendment_sha256,
                }
                latch.parent.mkdir(parents=True, exist_ok=True)
                try:
                    with open(latch, "x") as fh:
                        json.dump(payload, fh, indent=2)
                except FileExistsError:
                    pass  # a concurrent run latched first — next read reports it
                measured["first_look_latch"] = {
                    "latched_as_of": as_of.isoformat(),
                    "k_at_latch": verdict.n_windows,
                }
                inferred.append(
                    f"K={verdict.n_windows} >= {record.k_floor}: the FIRST LOOK is due and its "
                    f"window set is now LATCHED (chronologically first {record.k_floor}) — "
                    "an operator action, never this check's"
                )
        except ValueError as exc:
            unmeasurable = True
            measured["windows"] = {"error": str(exc)}
            inferred.append(f"window pairing refused: {exc}")

    status = "detected" if detected else ("unmeasurable" if unmeasurable else "ok")
    if status == "ok" and not inferred:
        w = measured.get("windows", {})
        inferred.append(
            f"accruing: K={w.get('k', 0)}/{record.k_floor} complete windows; producer "
            f"streak {reg.green_streak}, {reg.verified_fills} verified fill(s)"
        )
    return ClockReading("wave3b", status, measured, tuple(inferred))


def m4_reading(
    repo: Path,
    *,
    as_of: date,
    now_ts: float,
    settled_count_fn: Callable[[str, int], int | None] | None = None,
) -> ClockReading:
    """MLB merit-promotion accrual: sidecar currency + settlement starvation.

    Season-aware: off-season nothing settles and no candidate is evaluated, so
    a stale sidecar or zero settled rows is EXPECTED there — flagging it for
    five months would train the operator to ignore exit 2 (panel F16, Kimi H4).
    """
    in_season = MLB_SEASON_START <= (as_of.month, as_of.day) <= MLB_SEASON_END
    measured: dict[str, Any] = {"in_season": in_season}
    inferred: list[str] = []
    detected = False
    unmeasurable = False

    sidecar_dir = repo / M4_SIDECAR_DIR
    candidates = sorted(
        sidecar_dir.glob(M4_SIDECAR_GLOB), key=lambda p: p.stat().st_mtime, reverse=True
    )
    fallback = sidecar_dir / M4_SIDECAR_FALLBACK
    if fallback.exists():
        candidates.append(fallback)
    payload: dict[str, Any] | None = None
    for p in candidates:
        try:
            loaded = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(loaded, dict):
            age_days = max(0.0, (now_ts - p.stat().st_mtime) / 86400.0)
            payload = loaded
            measured["sidecar"] = {
                "source": p.name,
                "age_days": round(age_days, 1),
                "verdict": loaded.get("verdict"),
                "candidate": loaded.get("candidate"),
                "n_used": loaded.get("n_used"),
                "n_target": loaded.get("n_target"),
            }
            if (now_ts - p.stat().st_mtime) < 0:
                unmeasurable = True
                inferred.append(
                    f"sidecar {p.name} is FUTURE-dated (mtime ahead of the clock) — its "
                    "freshness cannot be read"
                )
            elif age_days > M4_SIDECAR_MAX_AGE_DAYS and in_season:
                detected = True
                inferred.append(
                    f"newest ADR-025 sidecar ({p.name}) is {age_days:.0f} days old — no "
                    "candidate has been evaluated since; M4 is not accruing a verdict"
                )
            elif age_days > M4_SIDECAR_MAX_AGE_DAYS:
                inferred.append(
                    f"sidecar is {age_days:.0f} days old but MLB is OFF-season — expected"
                )
            break
    if payload is None:
        unmeasurable = True
        measured["sidecar"] = {"error": f"no readable {M4_SIDECAR_GLOB} under {sidecar_dir}"}
        inferred.append("no ADR-025 watch sidecar is readable — the M4 clock has no face")

    if settled_count_fn is None:
        unmeasurable = True
        measured["settled_mlb"] = {"error": "no settled-count source wired"}
        inferred.append("settlement starvation UNMEASURED — no PG reader was provided")
    else:
        n = settled_count_fn("mlb", M4_STARVATION_WINDOW_DAYS)
        measured["settled_mlb"] = {"window_days": M4_STARVATION_WINDOW_DAYS, "rows": n}
        if n is None:
            unmeasurable = True
            inferred.append(
                "settled-row count unavailable — DB config defect or PG unreachable; see "
                "journal for the caught error — starvation cannot be ruled out, which is "
                "not the same as absent"
            )
        elif n == 0 and in_season:
            detected = True
            inferred.append(
                f"STARVED: 0 settled MLB ledger rows in {M4_STARVATION_WINDOW_DAYS} days — "
                "the forward gate cannot accrue regardless of unit state"
            )
        elif n == 0:
            inferred.append("0 settled rows, MLB off-season — expected, not starvation")

    status = "detected" if detected else ("unmeasurable" if unmeasurable else "ok")
    if status == "ok" and not inferred:
        sc = measured.get("settled_mlb", {})
        inferred.append(f"accruing: {sc.get('rows')} settled MLB rows in {sc.get('window_days')}d")
    return ClockReading("m4", status, measured, tuple(inferred))


def m2_legacy_reading(repo: Path) -> ClockReading:
    """`control_1n`, echoed for the record. Known-frozen; NEVER a detection.

    Deliberate exception to the broken-gauge rule: amendment #1 already ruled
    the series frozen at 6 rows, the successor campaign is the remedy, and a
    weekly re-alarm on a corpse trains the operator to ignore the page that
    matters. A missing/corrupt file here is therefore an echo line, never a
    status change — the wave3b reading carries the live health claims.
    """
    rows, err = _read_jsonl(repo / RETURNS_DIR / f"{M2_LEGACY_CONTROL}.jsonl")
    if rows is None:
        return ClockReading("m2_legacy", "ok", {"error": err}, (f"not read: {err}",))
    return ClockReading(
        "m2_legacy",
        "ok",
        {"rows": len(rows), "last_date": _last_date(rows)},
        (f"frozen at {len(rows)} rows (amendment #1's finding; the successor is the remedy)",),
    )


def run_checks(
    repo: Path,
    *,
    as_of: date,
    now_ts: float,
    settled_count_fn: Callable[[str, int], int | None] | None = None,
    record: CampaignRecord = WAVE_3B,
) -> list[ClockReading]:
    return [
        wave3b_reading(repo, as_of=as_of, record=record),
        m4_reading(repo, as_of=as_of, now_ts=now_ts, settled_count_fn=settled_count_fn),
        m2_legacy_reading(repo),
    ]


def evaluate_exit_code(readings: list[ClockReading]) -> int:
    """0 = every clock advancing; 42 = a stall OR a broken gauge was DETECTED.

    ``unmeasurable`` maps to 42, not 0: a gauge that cannot read cannot rule the
    fire out (the doctor ERROR-above-CRITICAL rule). Exit 1 is reserved for the
    checker itself crashing and is produced by the script's own failure, never
    returned here.
    """
    if not readings:
        return 42  # a checker that measured NOTHING must not read as healthy
    return 0 if all(r.status == "ok" for r in readings) else 42
