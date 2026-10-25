"""``peer_trip_files`` in the recorder registry (#2706): each profile names the files whose
venue-429 line stops it (today, the crypto determination capture's 429 trip file). The registry
fails closed on a missing, mistyped, relative or duplicated entry, like every other key."""

from __future__ import annotations

from pathlib import Path

import pytest

from sibyl.research.weather_v4 import book_registry as bk
from sibyl.research.weather_v4.book_recorder import ConfigError

_TRIP = "/home/sibyl/sibyl/data/crypto_forward/crypto_determinations.429-TRIPPED"
#: the crypto table's line (the weather table has its own, identical one: the first match is
#: weather's, so a ``count=1`` replace edits the weather table)
_LINE = f'peer_trip_files = ["{_TRIP}"]'


def test_both_profiles_read_the_captures_trip_file():
    for name in ("weather", "crypto"):
        assert bk.load_profile(name).peer_trip_files == (Path(_TRIP),)
    assert bk.REGISTRY_PATH.read_text().count(_LINE) == 2


@pytest.mark.parametrize(
    "new",
    [
        "",  # missing
        f'peer_trip_files = "{_TRIP}"',  # not a list
        "peer_trip_files = [1]",
        'peer_trip_files = [""]',
        'peer_trip_files = ["data/crypto_forward/crypto_determinations.429-TRIPPED"]',  # relative
        f'peer_trip_files = ["{_TRIP}", "{_TRIP}"]',  # twice
    ],
)
def test_a_bad_peer_trip_files_fails_the_profile_closed(tmp_path, new):
    text = bk.REGISTRY_PATH.read_text().replace(_LINE, new, 1)  # the weather table's
    path = tmp_path / "r.toml"
    path.write_text(text)
    with pytest.raises(ConfigError, match="peer_trip_files"):
        bk.load_profile("weather", path)
    with pytest.raises(ConfigError, match="peer_trip_files"):
        bk.load_registry(path)
    # another profile's bad entry is that profile's error, never this one's exit 2
    warned: list[str] = []
    assert bk.load_profile("crypto", path, warn=warned.append).name == "crypto"
    assert len(warned) == 1 and "peer_trip_files" in warned[0]


def test_an_empty_peer_trip_files_list_is_allowed_and_reads_nothing(tmp_path):
    text = bk.REGISTRY_PATH.read_text().replace(_LINE, "peer_trip_files = []", 1)
    path = tmp_path / "r.toml"
    path.write_text(text)
    assert bk.load_profile("weather", path).peer_trip_files == ()
