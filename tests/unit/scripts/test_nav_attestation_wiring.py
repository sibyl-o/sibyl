"""Every NAV row names its producer, and the roster is joined against reality.

Task 8 stopped an arm that has never traded from accruing. Task 9 closes the
two holes that leaves.

**Hole 1 — a row that accrues still says nothing about WHO produced it.** The
40 days of phantom evidence were well-formed rows with no provenance field to
be absent. `append_nav_point` now requires `attested_by`; this suite pins what
the production caller puts in it, because "attested by the string 'ok'" would
satisfy the type and re-open the hole. The attestation carries the arm's order
count and the date of its most recent order — enough that a reader can spot a
stale-but-admitted producer without leaving the file.

**Hole 2 — admission is one-directional.** The gate asks "is this roster member
producing?" and never asks the converse, "is this producer on the roster?" An
undeclared arm's returns would join `control_1n` silently, and `control_1n` is
the yardstick the whole campaign is measured against. The join reports both
asymmetries, and `run_once` had been collecting `unadmitted` into a list that
nothing ever read.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

from write_options_sleeve_returns import (  # noqa: E402
    producer_attestations,
    roster_liveness_join,
    run_once,
)


def _entry(strategy: str, ts: str, **kw) -> dict:
    return {"strategy": strategy, "timestamp": ts, "status": "filled", **kw}


# --- the attestation string -------------------------------------------------


def test_attestation_carries_order_count_and_last_order_date() -> None:
    """The two facts a reader needs to judge a row: did this producer ever work,
    and did it work RECENTLY. An admitted-but-stale arm is invisible without the
    second."""
    att = producer_attestations(
        [
            _entry("gamma_scalp", "2026-07-08T14:00:00Z"),
            _entry("gamma_scalp", "2026-07-17T15:30:00Z"),
            _entry("butterfly", "2026-07-09T13:00:00Z"),
        ]
    )
    assert att["gamma_scalp"] == "orders=2;last=2026-07-17"
    assert att["butterfly"] == "orders=1;last=2026-07-09"


def test_the_last_order_date_is_the_MAX_not_the_last_line() -> None:
    """The trade log is append-only but not guaranteed sorted (concurrent
    writers, replayed archives). Taking the final line's timestamp would report
    a fresh producer as stale, or worse, a stale one as fresh."""
    att = producer_attestations(
        [
            _entry("gamma_scalp", "2026-07-17T15:30:00Z"),
            _entry("gamma_scalp", "2026-07-08T14:00:00Z"),
        ]
    )
    assert att["gamma_scalp"] == "orders=2;last=2026-07-17"


def test_a_missing_or_malformed_timestamp_degrades_it_does_not_crash() -> None:
    """An unparseable timestamp must not take down the writer for every arm.
    It must also not silently vanish — `last=unknown` is a visible degradation,
    where omitting the field entirely would read as a normal row."""
    att = producer_attestations(
        [
            _entry("a", "not-a-date"),
            {"strategy": "b", "status": "filled"},  # no timestamp at all
            _entry("c", ""),
        ]
    )
    assert att["a"] == "orders=1;last=unknown"
    assert att["b"] == "orders=1;last=unknown"
    assert att["c"] == "orders=1;last=unknown"


def test_a_partially_dated_arm_reports_the_date_it_DOES_have() -> None:
    """One bad row must not erase a good one — the arm still has a real most
    recent order and the reader should see it."""
    att = producer_attestations([_entry("a", "not-a-date"), _entry("a", "2026-07-17T15:30:00Z")])
    assert att["a"] == "orders=2;last=2026-07-17"


def test_entries_without_a_strategy_are_ignored_not_bucketed_under_empty() -> None:
    att = producer_attestations(
        [{"timestamp": "2026-07-17T00:00:00Z"}, "not a dict", None, _entry("a", "2026-07-17")]
    )
    assert att == {"a": "orders=1;last=2026-07-17"}


def test_no_entries_yields_no_attestations() -> None:
    assert producer_attestations([]) == {}
    assert producer_attestations(None) == {}


# --- the roster/liveness join ----------------------------------------------


def test_the_join_reports_BOTH_asymmetries() -> None:
    """Admission alone only asks "is this roster member producing?". The
    converse — a producer nobody declared — is the one that quietly
    contaminates `control_1n`, the yardstick everything else is measured
    against."""
    join = roster_liveness_join(
        roster=["gamma_scalp", "butterfly", "iron_condor"],
        admitted={"gamma_scalp", "butterfly", "rogue_arm"},
    )
    assert join.declared_but_silent == ["iron_condor"]
    assert join.producing_but_undeclared == ["rogue_arm"]
    assert not join.clean


def test_a_matched_roster_is_clean() -> None:
    join = roster_liveness_join(roster=["gamma_scalp"], admitted={"gamma_scalp"})
    assert join.declared_but_silent == []
    assert join.producing_but_undeclared == []
    assert join.clean


def test_the_2026_07_fleet_shape_is_reported_as_nine_silent_arms() -> None:
    """The measured shape, as a regression pin: 11 declared, 2 producing."""
    roster = [
        "gamma_scalp",
        "butterfly",
        "iron_condor",
        "dispersion",
        "vrp_harvest",
        "calendar",
        "ratio_spread",
        "straddle",
        "strangle",
        "collar",
        "risk_reversal",
    ]
    join = roster_liveness_join(roster=roster, admitted={"gamma_scalp", "butterfly"})
    assert len(join.declared_but_silent) == 9
    assert join.producing_but_undeclared == []
    assert not join.clean


def test_the_join_output_is_SORTED_so_the_log_line_is_diffable() -> None:
    join = roster_liveness_join(roster=["z", "a", "m"], admitted={"q", "b"})
    assert join.declared_but_silent == ["a", "m", "z"]
    assert join.producing_but_undeclared == ["b", "q"]


# --- end to end through run_once -------------------------------------------


def _seed(path: Path, rows: list[dict]) -> None:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


async def _no_quotes(symbols):
    return {}


def test_a_run_once_NAV_row_names_its_producer(tmp_path: Path) -> None:
    """The end-to-end pin: a row written by the real writer must carry real
    provenance, not a placeholder that happens to satisfy the type."""
    _seed(
        tmp_path / "options_trades.jsonl",
        [
            _entry("dispersion", "2026-07-06T14:00:00Z"),
            _entry("dispersion", "2026-07-07T14:00:00Z"),
        ],
    )
    asyncio.run(
        run_once(
            trade_log=tmp_path / "options_trades.jsonl",
            sleeves_dir=tmp_path / "sleeves",
            out_dir=tmp_path / "returns",
            state_path=str(tmp_path / "state.json"),
            as_of="2026-07-07",
            snapshot_fn=_no_quotes,
            db=None,
            pre_registered=["dispersion"],
        )
    )
    row = json.loads((tmp_path / "sleeves" / "history_dispersion.jsonl").read_text().strip())
    assert row["attested_by"] == "orders=2;last=2026-07-07"


def test_run_once_SURFACES_the_unadmitted_arms_and_the_join(tmp_path: Path) -> None:
    """`unadmitted` was being collected into a list that nothing read. A finding
    computed and then dropped is indistinguishable from a finding never made."""
    _seed(
        tmp_path / "options_trades.jsonl",
        [
            _entry("dispersion", "2026-07-07T14:00:00Z"),
            _entry("undeclared_arm", "2026-07-07T14:00:00Z"),
        ],
    )
    summary = asyncio.run(
        run_once(
            trade_log=tmp_path / "options_trades.jsonl",
            sleeves_dir=tmp_path / "sleeves",
            out_dir=tmp_path / "returns",
            state_path=str(tmp_path / "state.json"),
            as_of="2026-07-07",
            snapshot_fn=_no_quotes,
            db=None,
            pre_registered=["dispersion", "butterfly"],
        )
    )
    assert summary["sleeves_unadmitted"] == ["butterfly"]
    assert summary["roster_declared_but_silent"] == ["butterfly"]
    assert summary["roster_producing_but_undeclared"] == ["undeclared_arm"]


def test_run_once_COUNTS_the_pre_attestation_rows_it_inherited(tmp_path: Path) -> None:
    """`unattested_row_count` exists to make the phantom rows visible; a counter
    nothing reads is the same dead-finding trap as the dropped `unadmitted`
    list. History is never rewritten, so the only way those 29-row series stop
    looking like evidence is for the run to say how many of them there are.
    """
    sleeves = tmp_path / "sleeves"
    sleeves.mkdir()
    (sleeves / "history_dispersion.jsonl").write_text(
        "".join(
            json.dumps({"date": f"2026-07-{d:02d}", "nav_cents": 1_000_000}) + "\n"
            for d in range(1, 4)
        )
    )
    _seed(tmp_path / "options_trades.jsonl", [_entry("dispersion", "2026-07-07T14:00:00Z")])
    summary = asyncio.run(
        run_once(
            trade_log=tmp_path / "options_trades.jsonl",
            sleeves_dir=sleeves,
            out_dir=tmp_path / "returns",
            state_path=str(tmp_path / "state.json"),
            as_of="2026-07-07",
            snapshot_fn=_no_quotes,
            db=None,
            pre_registered=["dispersion"],
        )
    )
    # The 3 inherited rows are counted; today's attested row is not.
    assert summary["unattested_nav_rows"] == 3
