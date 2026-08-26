"""B-7 delivery: the append-only ledger store.

Panel F5 chose JSONL-as-SoT over PG. The write discipline it requires is not
optional and the plan did not state it:

* One record = one ``os.write()`` under ``O_APPEND``, fsync per record. A large
  ``json.dumps`` handed to buffered stdio can be split across several ``write()``
  syscalls and interleave with another writer's record.
* **A torn tail line is a RETRY, not an alarm.** This is the opposite of the
  artifact layer, where malformed means an actionable ``UNPARSEABLE`` row. Panel
  F5: "do not cargo-cult the artifact layer's doctrine onto the channel's own
  ledger, or every crash during a write pages falsely." A half-written line in
  OUR OWN log is our own crash, and the next pass rewrites it.
"""

from __future__ import annotations

from pathlib import Path

from sibyl.monitoring.verdict_ledger import Verdict


def _v(**kw) -> Verdict:
    base = dict(
        source="data/research/rsi_run4/attempt2/outcome.json",
        run="rsi_run4",
        attempt="attempt2",
        kind="outcome",
        outcome="TERMINAL",
        actionable=True,
        headline="outcome=terminal seal=abc",
        content_sha256="deadbeef",
        provenance={"base_seed": 20260820},
    )
    base.update(kw)
    return Verdict(**base)  # type: ignore[arg-type]


class TestAppendAndRead:
    def test_appended_verdict_reads_back_identical(self, tmp_path: Path) -> None:
        from sibyl.monitoring.verdict_store import VerdictStore

        s = VerdictStore(tmp_path / "verdicts.log", tmp_path / "acks.log")
        v = _v()
        s.append_verdict(v)

        assert s.read_verdicts() == [v]

    def test_survives_a_fresh_store_object(self, tmp_path: Path) -> None:
        """Restart replay: a new process must see prior rows."""
        from sibyl.monitoring.verdict_store import VerdictStore

        VerdictStore(tmp_path / "v.log", tmp_path / "a.log").append_verdict(_v())

        assert len(VerdictStore(tmp_path / "v.log", tmp_path / "a.log").read_verdicts()) == 1

    def test_missing_files_read_as_empty_not_an_error(self, tmp_path: Path) -> None:
        from sibyl.monitoring.verdict_store import VerdictStore

        s = VerdictStore(tmp_path / "nope.log", tmp_path / "nada.log")

        assert s.read_verdicts() == []
        assert s.read_acks() == set()

    def test_each_record_occupies_exactly_one_non_blank_line(self, tmp_path: Path) -> None:
        """Records are self-synchronizing (leading AND trailing newline), so the
        file contains blank separator lines by design — see the torn-write test
        below. What must hold is one RECORD per non-blank line."""
        from sibyl.monitoring.verdict_store import VerdictStore

        s = VerdictStore(tmp_path / "v.log", tmp_path / "a.log")
        s.append_verdict(_v(content_sha256="a"))
        s.append_verdict(_v(content_sha256="b"))

        lines = [ln for ln in (tmp_path / "v.log").read_text().splitlines() if ln.strip()]

        assert len(lines) == 2
        assert len(s.read_verdicts()) == 2


class TestTornTailIsRetryNotAlarm:
    def test_unterminated_tail_line_is_skipped_silently(self, tmp_path: Path) -> None:
        """Our own crash mid-write. The next pass rewrites the record; pausing to
        page the operator about it is exactly the false alarm F5 warned of."""
        from sibyl.monitoring.verdict_store import VerdictStore

        p = tmp_path / "v.log"
        s = VerdictStore(p, tmp_path / "a.log")
        s.append_verdict(_v())
        with p.open("a") as fh:  # simulate a crash mid-append
            fh.write('{"source": "data/research/x/y/outcome.json", "run": "x"')

        rows = s.read_verdicts()

        assert len(rows) == 1, "the complete record survives; the torn one is ignored"

    def test_a_complete_but_malformed_line_is_also_skipped(self, tmp_path: Path) -> None:
        """Still our own ledger, still not an artifact — no page."""
        from sibyl.monitoring.verdict_store import VerdictStore

        p = tmp_path / "v.log"
        s = VerdictStore(p, tmp_path / "a.log")
        s.append_verdict(_v())
        with p.open("a") as fh:
            fh.write("not json at all\n")

        assert len(s.read_verdicts()) == 1


class TestDeliveryFold:
    def test_a_fresh_verdict_is_pending(self, tmp_path: Path) -> None:
        from sibyl.monitoring.verdict_store import VerdictStore

        s = VerdictStore(tmp_path / "v.log", tmp_path / "a.log")
        v = _v()
        s.append_verdict(v)

        assert s.pending() == [v]

    def test_an_acked_verdict_is_not_pending(self, tmp_path: Path) -> None:
        from sibyl.monitoring.verdict_store import VerdictStore

        s = VerdictStore(tmp_path / "v.log", tmp_path / "a.log")
        v = _v()
        s.append_verdict(v)
        s.append_ack(v)

        assert s.pending() == []

    def test_a_revision_of_an_acked_lineage_is_pending_again(self, tmp_path: Path) -> None:
        """Conflicts always notify: same lineage, different bytes is a revised
        verdict under identical provenance — research-critical."""
        from sibyl.monitoring.verdict_store import VerdictStore

        s = VerdictStore(tmp_path / "v.log", tmp_path / "a.log")
        first = _v(content_sha256="aaa")
        s.append_verdict(first)
        s.append_ack(first)
        revised = _v(content_sha256="bbb", outcome="SEALED")
        s.append_verdict(revised)

        assert s.pending() == [revised]

    def test_oldest_pending_age_is_exported_for_the_watchdog(self, tmp_path: Path) -> None:
        """F5: without this, the outbox retries faithfully into a void forever
        and 'notify channel down' stays silent."""
        from sibyl.monitoring.verdict_store import VerdictStore

        s = VerdictStore(tmp_path / "v.log", tmp_path / "a.log")
        assert s.oldest_pending_age(now=1000.0) is None

        s.append_verdict(_v(), at=900.0)

        assert s.oldest_pending_age(now=1000.0) == 100.0


class TestTornWriteMustNotSwallowTheNextRecord:
    """Found by crash-torturing the store, not by review.

    A torn write leaves no trailing newline. The NEXT append then lands on the
    same line, so the good record is glued to the torn prefix and the combined
    line is unparseable — the reader drops both and a real verdict is LOST.
    That is verdict loss introduced by the very component built to prevent it.

    Fix: records are self-synchronizing — each append writes a LEADING newline
    as well as a trailing one, so a torn prefix can only ever corrupt itself.
    """

    def test_a_good_record_after_a_torn_one_is_physically_intact(self, tmp_path: Path) -> None:
        """The self-synchronizing newline does its job: the bytes of both real
        records survive a tear between them.

        Reading them is a separate question. Once a complete record lands after
        a torn one, the tear is mid-file and indistinguishable from committed
        corruption, so `read_verdicts` raises (see
        TestMidFileCorruptionIsNotATear). Alarm authority fails OPEN: a loud,
        operator-clearable false alarm on a crash is the safe direction, whereas
        continuing silently is the original incident.

        FOLLOW-UP: startup compaction — quarantine a torn TAIL to a sidecar
        before the first append — removes the false-alarm case entirely by
        ensuring a tear never becomes mid-file.
        """
        import pytest

        from sibyl.monitoring.verdict_store import LedgerCorruption, VerdictStore

        p = tmp_path / "v.log"
        s = VerdictStore(p, tmp_path / "a.log")
        s.append_verdict(_v(content_sha256="aaa"))
        with p.open("a") as fh:  # crash mid-record: no trailing newline
            fh.write('{"source":"data/research/r/b/outcome.json","run":"r","att')
        s.append_verdict(_v(content_sha256="bbb"))

        raw = p.read_text()
        assert '"aaa"' in raw and '"bbb"' in raw, (
            "without the leading newline the good record would have been glued "
            "onto the torn prefix and both bytes lost"
        )
        with pytest.raises(LedgerCorruption):
            s.read_verdicts()

    def test_an_ack_after_a_torn_ack_still_reads(self, tmp_path: Path) -> None:
        """Same hazard on the ack log: losing an ack causes a duplicate send
        (safe), but losing the ack of a DIFFERENT verdict re-pages it forever."""
        from sibyl.monitoring.verdict_store import VerdictStore

        a = tmp_path / "a.log"
        s = VerdictStore(tmp_path / "v.log", a)
        first, second = _v(content_sha256="aaa"), _v(content_sha256="bbb")
        s.append_verdict(first)
        s.append_verdict(second)
        s.append_ack(first)
        with a.open("a") as fh:
            fh.write('{"key": ["r", "a", "outc')
        s.append_ack(second)

        assert s.pending() == [], "both acks must survive a torn write between them"


class TestMidFileCorruptionIsNotATear:
    """Panel F6, CRITICAL. A torn TAIL is our own in-progress write — retry. A
    corrupt line with complete records AFTER it was already write+fsync'd, so it
    is a COMMITTED verdict that is now gone.

    Conflating them reproduces the original incident: dropped verdicts fold with
    intact acks to pending()==[], oldest_pending_age()==None, watchdog green —
    'HALT sat unread while the health line said OK'.
    """

    def test_a_corrupt_line_with_records_after_it_raises(self, tmp_path: Path) -> None:
        import pytest

        from sibyl.monitoring.verdict_store import LedgerCorruption, VerdictStore

        p = tmp_path / "v.log"
        s = VerdictStore(p, tmp_path / "a.log")
        s.append_verdict(_v(content_sha256="aaa"))
        with p.open("a") as fh:
            fh.write("\n{corrupt-mid-file\n")
        s.append_verdict(_v(content_sha256="bbb"))  # a complete record AFTER the damage

        with pytest.raises(LedgerCorruption):
            s.read_verdicts()

    def test_a_torn_tail_is_still_tolerated(self, tmp_path: Path) -> None:
        """The recoverable case must keep working — no false alarms on crash."""
        from sibyl.monitoring.verdict_store import VerdictStore

        p = tmp_path / "v.log"
        s = VerdictStore(p, tmp_path / "a.log")
        s.append_verdict(_v(content_sha256="aaa"))
        with p.open("a") as fh:
            fh.write('\n{"source":"x","run":"r","att')  # killed mid-write, at EOF

        assert len(s.read_verdicts()) == 1

    def test_oldest_pending_age_never_reports_healthy_on_a_broken_ledger(
        self, tmp_path: Path
    ) -> None:
        """'I cannot read the outbox' must never translate to 'nothing pending'."""
        import pytest

        from sibyl.monitoring.verdict_store import LedgerCorruption, VerdictStore

        p = tmp_path / "v.log"
        s = VerdictStore(p, tmp_path / "a.log")
        s.append_verdict(_v(content_sha256="aaa"))
        s.append_ack(_v(content_sha256="aaa"))
        with p.open("a") as fh:
            fh.write("\n{corrupt\n")
        s.append_verdict(_v(content_sha256="bbb"))
        s.append_ack(_v(content_sha256="bbb"))

        # Everything readable is acked, so a naive fold would say "all clear".
        with pytest.raises(LedgerCorruption):
            s.oldest_pending_age(now=1.0)

    def test_a_corrupt_ACK_line_stays_lenient(self, tmp_path: Path) -> None:
        """Dropping an ack costs a duplicate send — the safe direction. Only the
        VERDICT log is strict."""
        from sibyl.monitoring.verdict_store import VerdictStore

        a = tmp_path / "a.log"
        s = VerdictStore(tmp_path / "v.log", a)
        v = _v()
        s.append_verdict(v)
        s.append_ack(v)
        with a.open("a") as fh:
            fh.write("\n{corrupt-ack\n")
        s.append_ack(_v(content_sha256="zzz"))

        assert s.pending() == [], "a corrupt ack line must not raise or lose the real ack"


class TestShortWriteCannotForgeDurability:
    """Panel F6, CRITICAL. os.write may write fewer bytes than requested (ENOSPC,
    quota, EINTR). The first version ignored the return value, so a PARTIAL line
    was fsynced as if complete — defeating the 'one write keeps the record whole'
    invariant and making 'an ack cannot exist without its verdict' false."""

    def test_a_short_write_is_completed_not_silently_truncated(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        import os as _os

        from sibyl.monitoring import verdict_store as vs

        real = _os.write
        state = {"first": True}

        def stingy(fd: int, data):  # writes one byte, then behaves
            if state["first"]:
                state["first"] = False
                return real(fd, data[:1])
            return real(fd, data)

        monkeypatch.setattr(vs.os, "write", stingy)
        s = vs.VerdictStore(tmp_path / "v.log", tmp_path / "a.log")
        s.append_verdict(_v())

        assert len(s.read_verdicts()) == 1, "the record must be written in full"


class TestRoutineVerdictsAreNotFakeAcked:
    """Panel F6, HIGH: 'Non-actionable acks lie, are irreversible, and hide
    misclassification.'

    The tick was writing an ack for routine verdicts so they would not inflate
    oldest_pending_age. But an ack means DELIVERED, and they were not. If the
    actionable classification is ever wrong — a new outcome kind defaulting to
    routine — the fake ack permanently hides it.

    Correct: `pending` means ACTIONABLE and undelivered. A routine verdict is
    recorded and simply never pending. No lie, nothing irreversible.
    """

    def test_a_routine_verdict_is_never_pending_without_being_acked(self, tmp_path: Path) -> None:
        from sibyl.monitoring.verdict_store import VerdictStore

        s = VerdictStore(tmp_path / "v.log", tmp_path / "a.log")
        s.append_verdict(_v(outcome="SATISFIABLE", actionable=False))

        assert s.pending() == []
        assert s.read_acks() == set(), "no ack was earned — nothing was delivered"

    def test_reclassifying_a_routine_verdict_makes_it_deliverable(self, tmp_path: Path) -> None:
        """The point of not faking the ack: if we later decide an outcome IS
        actionable, the same content can still be delivered. A fake ack would
        have made that impossible."""
        from sibyl.monitoring.verdict_store import VerdictStore

        s = VerdictStore(tmp_path / "v.log", tmp_path / "a.log")
        s.append_verdict(_v(outcome="GATES_GREEN", actionable=False, content_sha256="x"))
        assert s.pending() == []

        s.append_verdict(_v(outcome="GATES_RED", actionable=True, content_sha256="x2"))

        assert len(s.pending()) == 1

    def test_oldest_pending_age_ignores_routine_verdicts(self, tmp_path: Path) -> None:
        from sibyl.monitoring.verdict_store import VerdictStore

        s = VerdictStore(tmp_path / "v.log", tmp_path / "a.log")
        s.append_verdict(_v(actionable=False), at=1.0)

        assert s.oldest_pending_age(now=9999.0) is None
