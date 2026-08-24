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

    def test_a_good_record_after_a_torn_one_still_reads(self, tmp_path: Path) -> None:
        from sibyl.monitoring.verdict_store import VerdictStore

        p = tmp_path / "v.log"
        s = VerdictStore(p, tmp_path / "a.log")
        s.append_verdict(_v(content_sha256="aaa"))
        with p.open("a") as fh:  # crash mid-record: no trailing newline
            fh.write('{"source":"data/research/r/b/outcome.json","run":"r","att')
        s.append_verdict(_v(content_sha256="bbb"))

        shas = {v.content_sha256 for v in s.read_verdicts()}

        assert "bbb" in shas, "the record written AFTER a torn write must survive"
        assert "aaa" in shas, "and so must the one written before it"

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
