"""B-7 delivery: the scan cursor and row serialization.

These are the pieces that do not depend on the open storage/transport
decisions — the cursor semantics and the row round-trip are identical whether
rows land in PG or JSONL.

The subtle part is parse-failure handling, and the panel specified it exactly:
a parse failure on a file whose size and mtime are still MOVING is the collector
racing the writer, so retry. The same failure on a file that has been STABLE
past a threshold is a real malformed artifact, so alarm. Conflating them either
spams on every partial write or silently drops a corrupt verdict.
"""

from __future__ import annotations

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


class TestRowRoundTrip:
    def test_verdict_survives_serialization(self) -> None:
        from sibyl.monitoring.verdict_scan import row_to_verdict, verdict_to_row

        v = _v()

        assert row_to_verdict(verdict_to_row(v)) == v

    def test_row_is_json_serializable(self) -> None:
        import json

        from sibyl.monitoring.verdict_scan import verdict_to_row

        json.dumps(verdict_to_row(_v()))  # must not raise

    def test_row_carries_no_mutable_delivery_field(self) -> None:
        """Panel F5: `notified_at` on an APPEND-ONLY ledger is a contradiction.

        An earlier round's phrase was "row + notified_at in one write — the
        ledger IS the outbox". Implemented literally that is a mutable column on
        a file you can only append to. The intent is events: the verdict append
        IS the outbox entry, and delivery is a LATER append to a separate ack
        log. Un-acked = fold(rows, acks).
        """
        from sibyl.monitoring.verdict_scan import verdict_to_row

        row = verdict_to_row(_v())

        assert "notified_at" not in row, (
            "a field that must later be mutated cannot live on an append-only row"
        )


class TestDeliveryIsAFoldNotAMutation:
    def test_a_verdict_with_no_ack_is_unacked(self) -> None:
        from sibyl.monitoring.verdict_scan import unacked

        assert unacked([_v()], acks=set()) == [_v()]

    def test_an_acked_verdict_drops_out(self) -> None:
        from sibyl.monitoring.verdict_scan import ack_key, unacked

        v = _v()

        assert unacked([v], acks={ack_key(v)}) == []

    def test_ack_key_is_lineage_plus_content(self) -> None:
        """A revision of the same lineage is a DIFFERENT verdict and must be
        delivered again — same lineage with different bytes is a conflict, and
        panel F5 was explicit that conflicts always notify."""
        from sibyl.monitoring.verdict_scan import ack_key

        assert ack_key(_v(content_sha256="aaa")) != ack_key(_v(content_sha256="bbb"))

    def test_crash_between_send_and_ack_redelivers_rather_than_loses(self) -> None:
        """Ordering makes the catastrophic case unreachable: the row is appended
        and fsynced BEFORE the send, and the ack only after a 2xx. So a crash
        anywhere leaves an un-acked row (retried — a duplicate send, the safe
        direction), never an ack with no verdict behind it."""
        from sibyl.monitoring.verdict_scan import unacked

        v = _v()
        # sent, but the process died before the ack was appended
        assert unacked([v], acks=set()) == [v]


class TestParseFailureIsStabilityDependent:
    def test_unstable_file_is_a_retry_not_an_alarm(self) -> None:
        """Collector raced the writer — the file is still growing."""
        from sibyl.monitoring.verdict_scan import classify_parse_failure

        decision = classify_parse_failure(
            seen_size=100,
            seen_mtime=1000.0,
            now_size=250,
            now_mtime=1004.0,
            stable_seconds=30.0,
            now=1005.0,
        )

        assert decision == "retry"

    def test_stable_file_is_an_alarm(self) -> None:
        """Unchanged past the threshold — a genuinely malformed artifact.
        Skipping it silently means it sits there forever."""
        from sibyl.monitoring.verdict_scan import classify_parse_failure

        decision = classify_parse_failure(
            seen_size=100,
            seen_mtime=1000.0,
            now_size=100,
            now_mtime=1000.0,
            stable_seconds=30.0,
            now=1100.0,
        )

        assert decision == "alarm"

    def test_stable_but_not_yet_past_the_threshold_is_a_retry(self) -> None:
        from sibyl.monitoring.verdict_scan import classify_parse_failure

        decision = classify_parse_failure(
            seen_size=100,
            seen_mtime=1000.0,
            now_size=100,
            now_mtime=1000.0,
            stable_seconds=30.0,
            now=1010.0,
        )

        assert decision == "retry"


class TestScanCursor:
    """Fingerprint = (size, mtime_ns, ctime_ns, inode), all ints.

    Hardened 2026-08-26 after a 7/7 panel found `(size, mtime)` is not a content
    identity: a verdict token flipped in place (HALT -> STOP) is a SAME-SIZE
    rewrite, and cp -p / rsync -a / tar -x preserve mtime, so the changed verdict
    would skip forever. ctime is kernel-stamped and cannot be set by userspace;
    inode closes replace-by-rename and path reuse.
    """

    FP = (10, 5_000_000_000, 5_000_000_000, 99)

    def test_unchanged_file_is_skipped_on_rescan(self) -> None:
        from sibyl.monitoring.verdict_scan import ScanCursor

        c = ScanCursor()
        c.record("a.json", fingerprint=self.FP)

        assert c.is_unchanged("a.json", fingerprint=self.FP) is True

    def test_any_component_moving_forces_a_rescan(self) -> None:
        from sibyl.monitoring.verdict_scan import ScanCursor

        c = ScanCursor()
        c.record("a.json", fingerprint=self.FP)
        size, mtime, ctime, ino = self.FP

        assert c.is_unchanged("a.json", fingerprint=(size + 1, mtime, ctime, ino)) is False
        assert c.is_unchanged("a.json", fingerprint=(size, mtime + 1, ctime, ino)) is False
        # THE one that matters: same size, same mtime, ctime moved. This is the
        # in-place same-length rewrite the old (size, mtime) key skipped forever.
        assert c.is_unchanged("a.json", fingerprint=(size, mtime, ctime + 1, ino)) is False
        # Replace-by-rename: every timestamp can be preserved, the inode cannot.
        assert c.is_unchanged("a.json", fingerprint=(size, mtime, ctime, ino + 1)) is False

    def test_unseen_file_is_never_unchanged(self) -> None:
        from sibyl.monitoring.verdict_scan import ScanCursor

        assert ScanCursor().is_unchanged("new.json", fingerprint=self.FP) is False

    def test_cursor_survives_a_round_trip(self) -> None:
        """Restart must not re-read every historical artifact.

        All four fields are ints on purpose: st_mtime is a float whose spacing
        near the current epoch is ~238ns, which silently widens the very
        collision window the fingerprint exists to close.
        """
        import json

        from sibyl.monitoring.verdict_scan import ScanCursor

        c = ScanCursor()
        c.record("a.json", fingerprint=self.FP)

        restored = ScanCursor.from_dict(json.loads(json.dumps(c.to_dict())))

        assert restored.is_unchanged("a.json", fingerprint=self.FP) is True

    def test_fingerprint_of_uses_nanoseconds_and_inode(self, tmp_path) -> None:
        """Pin the stat fields, so a refactor cannot quietly drop ctime."""
        import os

        from sibyl.monitoring.verdict_scan import fingerprint_of

        f = tmp_path / "a.json"
        f.write_text("{}")
        st = os.stat(f)

        assert fingerprint_of(st) == (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino)
        assert all(isinstance(x, int) for x in fingerprint_of(st)), "floats break JSON exactness"

    def test_structurally_wrong_cursor_raises_so_the_caller_starts_empty(self) -> None:
        """from_dict is strict; Collector._load_cursor turns any failure into empty.

        An earlier collector caught only (OSError, ValueError, TypeError), so
        valid-but-wrong JSON raised AttributeError/IndexError out of tick() and
        crash-looped the collector every 5 minutes.
        """
        import pytest

        from sibyl.monitoring.verdict_scan import ScanCursor

        for bad in (None, [], {"seen": [1, 2]}, {"seen": {"a": [1]}}, {"seen": {"a": {"x": 1}}}):
            with pytest.raises((ValueError, TypeError)):
                ScanCursor.from_dict(bad)  # type: ignore[arg-type]

        # An EMPTY container is not corrupt — it degrades to "nothing seen",
        # which re-reads the tree. Safe direction, so it must not raise.
        assert ScanCursor.from_dict({"seen": []}).seen == {}  # type: ignore[arg-type]
        assert ScanCursor.from_dict({}).seen == {}
