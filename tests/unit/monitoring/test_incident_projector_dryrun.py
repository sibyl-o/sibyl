"""DryRunProjector logs intended GitHub actions; writes nothing external."""

from __future__ import annotations

import json

from sibyl.monitoring.incident_projector_dryrun import DryRunProjector


def test_project_appends_jsonl(tmp_path):
    sink = tmp_path / "proj.jsonl"
    p = DryRunProjector(sink_path=str(sink))
    p.project({"action": "open", "incident_id": 1, "signature": "sig"})
    p.project({"action": "recurrence", "incident_id": 1, "occurrence_count": 2})
    lines = sink.read_text().strip().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["action"] == "open"
    assert json.loads(lines[1])["occurrence_count"] == 2


def test_project_is_fail_soft_on_bad_sink(tmp_path):
    # A directory as the sink path can't be opened as a file — must not raise.
    p = DryRunProjector(sink_path=str(tmp_path))
    p.project({"action": "open", "incident_id": 1})  # no exception
