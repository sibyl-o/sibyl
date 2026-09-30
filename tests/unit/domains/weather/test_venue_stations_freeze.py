"""R1's freeze, made mechanical (V4_DESIGN.md §9).

The series-keyed station table has NO live consumer until v3's look-1: the fetchers'
``CITY_STATIONS`` / ``CITY_COORDS`` and the settle gate feed the ``settled_at`` that v3's
weekly windows read. Only the table's own module and the R4 doctor probe may import it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from sibyl.domains.weather import venue_stations as vs

SRC = Path(vs.__file__).resolve().parents[3]  # .../src
ALLOWED = {
    "sibyl/domains/weather/venue_stations.py",
    "sibyl/doctor/probes/venue_rules.py",
}


def test_no_module_outside_the_allowlist_imports_the_table():
    offenders = vs.importers_of_table(SRC)
    assert offenders - ALLOWED == set(), (
        "the v4 station table gained a live consumer before v3's look-1: "
        f"{sorted(offenders - ALLOWED)}"
    )


def test_the_allowlisted_probe_really_imports_it():
    # Positive control: the scan sees a real importer, so an empty result above is not
    # a blind scanner.
    assert "sibyl/doctor/probes/venue_rules.py" in vs.importers_of_table(SRC)


@pytest.mark.parametrize(
    "source",
    [
        "from sibyl.domains.weather import venue_stations\n",
        "from sibyl.domains.weather.venue_stations import VENUE_STATIONS\n",
        "import sibyl.domains.weather.venue_stations as t\n",
        "from .venue_stations import VENUE_STATIONS\n",
        "from . import venue_stations\n",
        "import importlib\nm = importlib.import_module('sibyl.domains.weather.venue_stations')\n",
    ],
)
def test_the_scanner_sees_every_import_form(tmp_path, source):
    pkg = tmp_path / "sibyl" / "domains" / "weather"
    pkg.mkdir(parents=True)
    (pkg / "consumer.py").write_text(source)
    assert vs.importers_of_table(tmp_path) == {"sibyl/domains/weather/consumer.py"}


@pytest.mark.parametrize(
    "source",
    [
        "from sibyl.domains.weather import city_codes\n",
        "# venue_stations is frozen until look-1\n",
        "from . import station_tz\n",
    ],
)
def test_the_scanner_ignores_what_is_not_an_import_of_it(tmp_path, source):
    # Must-survive controls: a sibling import, a comment naming it, a relative sibling.
    pkg = tmp_path / "sibyl" / "domains" / "weather"
    pkg.mkdir(parents=True)
    (pkg / "consumer.py").write_text(source)
    assert vs.importers_of_table(tmp_path) == set()


def test_a_two_level_relative_import_is_resolved_from_its_own_package(tmp_path):
    pkg = tmp_path / "sibyl" / "domains" / "weather" / "sub"
    pkg.mkdir(parents=True)
    (pkg / "consumer.py").write_text("from .. import venue_stations\n")
    (pkg / "sibling.py").write_text(
        "from . import venue_stations\n"
    )  # sub.venue_stations: not the table
    assert vs.importers_of_table(tmp_path) == {"sibyl/domains/weather/sub/consumer.py"}
