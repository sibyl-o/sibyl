"""Archived original releases must survive restart without inventing evidence."""

import json
from datetime import UTC, date, datetime

import httpx
import pytest

from sibyl.domains.economics.data.official_releases import OfficialReleaseProvider

CPI_URL = "https://www.bls.gov/news.release/archives/cpi_08122025.htm"
FED_URL = "https://www.federalreserve.gov/newsevents/pressreleases/monetary20240918a.htm"


def cpi_html(change="increased 0.2 percent"):
    # Minimal public-domain BLS release structure; monthly and annual values differ.
    return f"""<pre>Transmission of material in this release is embargoed until
    8:30 a.m. (ET) Tuesday, August 12, 2025
    CONSUMER PRICE INDEX - JULY 2025
    The Consumer Price Index for All Urban Consumers (CPI-U) {change}
    on a seasonally adjusted basis in July, the Bureau reported today.
    Over the last 12 months, the all items index increased 2.7 percent.</pre>"""


def fed_html(action="lower", amount="1/2"):
    clause = (
        "maintain the target range for the federal funds rate at 5-1/4 to 5-1/2 percent"
        if action == "maintain"
        else f"{action} the target range for the federal funds rate by {amount} percentage point"
    )
    return f"""<time>September 18, 2024</time><p>For release at 2:00 p.m. EDT</p>
    <p>In support of its goals, the Committee decided to {clause}.</p>
    <p>Voting against this action was one member, who preferred to lower the target
    range by 1/4 percentage point.</p>"""


def client():
    def respond(request):
        if str(request.url) == FED_URL:
            return httpx.Response(200, text=fed_html())
        if str(request.url) == CPI_URL:
            return httpx.Response(200, text=cpi_html())
        return httpx.Response(200, text=f'<a href="{CPI_URL}">release</a>')

    return httpx.Client(transport=httpx.MockTransport(respond))


@pytest.mark.parametrize("kind", ["cpi", "fed"])
def test_archived_original_survives_provider_restart_and_offline_source(tmp_path, kind):
    # The existing in-memory cache loses both the observation and its raw source.
    first = OfficialReleaseProvider(client=client(), archive_dir=tmp_path)

    def read(provider):
        return provider.cpi(2025, 7) if kind == "cpi" else provider.fed(date(2024, 9, 18))

    release = read(first)
    assert release is not None
    proof = first.provenance(release)
    assert proof["content_sha256"] == release.content_sha256
    assert "source_html" not in proof
    archived = json.loads((tmp_path / proof["archive_key"]).read_text())
    assert archived["release"]["source_html"] == release.source_html
    restarted = OfficialReleaseProvider(
        archive_dir=tmp_path,
        client=httpx.Client(
            transport=httpx.MockTransport(lambda _: pytest.fail("must use archive"))
        ),
    )
    assert read(restarted) == release
    assert restarted.provenance(release) == proof


def test_corrupt_archive_does_not_refetch_or_replace_original(tmp_path):
    provider = OfficialReleaseProvider(client=client(), archive_dir=tmp_path)
    release = provider.cpi(2025, 7)
    path = tmp_path / provider.provenance(release)["archive_key"]
    row = json.loads(path.read_text())
    row["release"]["value"] = 9.9
    damaged = json.dumps(row)
    path.write_text(damaged)
    restarted = OfficialReleaseProvider(client=client(), archive_dir=tmp_path)
    assert restarted.cpi(2025, 7) is None
    assert path.read_text() == damaged


def test_unwritable_archive_keeps_release_pending_and_retries_after_ttl(tmp_path):
    archive = tmp_path / "blocked"
    archive.write_text("not a directory")
    clock = [0.0]
    provider = OfficialReleaseProvider(
        client=client(), archive_dir=archive, monotonic=lambda: clock[0]
    )
    assert provider.fed(date(2024, 9, 18)) is None
    archive.unlink()
    clock[0] = 301
    assert provider.fed(date(2024, 9, 18)).delta_bps == -50


def test_future_archived_release_is_not_available_before_publication(tmp_path):
    later = OfficialReleaseProvider(client=client(), archive_dir=tmp_path)
    assert later.fed(date(2024, 9, 18)) is not None
    before = OfficialReleaseProvider(
        client=client(),
        archive_dir=tmp_path,
        now=lambda: datetime(2024, 9, 18, 17, 59, tzinfo=UTC),
    )
    assert before.fed(date(2024, 9, 18)) is None


def test_factory_retains_admitted_source_and_restarts_offline(tmp_path, monkeypatch):
    from sibyl.cli.factory import _make_economics_settler

    monkeypatch.setenv("SIBYL_ECONOMICS_RELEASE_ARCHIVE", str(tmp_path))
    transport = client()
    monkeypatch.setattr(httpx, "get", transport.get)
    cid = "KXCPI-25JUL-T0.1"
    first = _make_economics_settler()({cid})
    assert first == [(cid, True, 0.2)]
    proof = first.provenance[cid]["realized_source"]
    assert proof["source_url"] == CPI_URL
    assert proof["value"] == 0.2
    assert (tmp_path / proof["archive_key"]).exists()
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: pytest.fail("restart must read archive"))
    second = _make_economics_settler()({cid})
    assert second.provenance == first.provenance


def test_factory_does_not_settle_when_source_cannot_be_archived(tmp_path, monkeypatch):
    from sibyl.cli.factory import _make_economics_settler

    archive = tmp_path / "blocked"
    archive.write_text("not a directory")
    monkeypatch.setenv("SIBYL_ECONOMICS_RELEASE_ARCHIVE", str(archive))
    monkeypatch.setattr(httpx, "get", client().get)
    cid = "KXCPI-25JUL-T0.1"
    result = _make_economics_settler()({cid})
    assert result == []
    assert result.pending == frozenset({cid})


def test_conflicting_source_never_replaces_admitted_original(tmp_path):
    from sibyl.domains.economics.data.official_releases import parse_cpi_release
    from sibyl.domains.economics.data.release_archive import ReleaseArchive

    archive = ReleaseArchive(tmp_path)
    first = archive.store(
        parse_cpi_release(cpi_html(), CPI_URL, 2025, 7),
        captured_at=datetime(2025, 8, 12, 13, tzinfo=UTC),
    )
    path = tmp_path / first.archive_key
    original = path.read_bytes()
    with pytest.raises(ValueError, match="Conflicting"):
        archive.store(
            parse_cpi_release(cpi_html("increased 0.3 percent"), CPI_URL, 2025, 7),
            captured_at=datetime(2025, 8, 13, 13, tzinfo=UTC),
        )
    assert path.read_bytes() == original
    assert archive.read(("CPI", 2025, 7)).provenance() == first.provenance()


def test_failed_atomic_admission_leaves_no_source_or_partial_record(tmp_path, monkeypatch):
    import os

    clock = [0.0]
    provider = OfficialReleaseProvider(
        client=client(), archive_dir=tmp_path, monotonic=lambda: clock[0]
    )
    with monkeypatch.context() as patch:

        def fail(*args):
            raise OSError("disk full")

        patch.setattr(os, "link", fail)
        assert provider.cpi(2025, 7) is None
        assert list(tmp_path.iterdir()) == []
    clock[0] = 301
    assert provider.cpi(2025, 7).value == 0.2
    assert len(list(tmp_path.iterdir())) == 1


@pytest.mark.parametrize("damage", ["corrupt", "missing", "valid_replacement"])
def test_cached_factory_refuses_lost_or_changed_admitted_evidence(tmp_path, monkeypatch, damage):
    from sibyl.cli.factory import _make_economics_settler

    monkeypatch.setenv("SIBYL_ECONOMICS_RELEASE_ARCHIVE", str(tmp_path))
    monkeypatch.setattr(httpx, "get", client().get)
    cid = "KXCPI-25JUL-T0.1"
    settle = _make_economics_settler()
    first = settle({cid})
    proof = first.provenance[cid]["realized_source"]
    path = tmp_path / proof["archive_key"]
    if damage == "missing":
        path.unlink()
    elif damage == "valid_replacement":
        # Same scalar/source but rewritten capture metadata must not silently
        # acquire the original snapshot's record digest.
        row = json.loads(path.read_text())
        row["captured_at"] = "2025-08-13T13:00:00+00:00"
        path.write_text(json.dumps(row))
    else:
        path.write_text("corrupt")
    result = settle({cid})
    assert result == []
    assert result.pending == frozenset({cid})
    assert result.provenance == {}
