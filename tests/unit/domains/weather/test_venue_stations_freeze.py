"""R1's freeze, made mechanical (V4_DESIGN.md §9).

The series-keyed station table has NO live consumer until v3's look-1: the fetchers'
``CITY_STATIONS`` / ``CITY_COORDS`` and the settle gate feed the ``settled_at`` that v3's
weekly windows read. Only the table's own module and the R4 doctor probe may import it.

The scanner is a tripwire against an ACCIDENTAL consumer, not a security boundary: it reads
literal module names in ``src/sibyl``, ``scripts/`` and ``tools/``. A computed string,
``spec_from_file_location`` or ``exec`` is out of its scope.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from sibyl.domains.weather import venue_stations as vs

REPO = Path(vs.__file__).resolve().parents[4]
ALLOWED = {
    "src/sibyl/domains/weather/venue_stations.py",
    "src/sibyl/doctor/probes/venue_rules.py",
}


# Scans src/sibyl, scripts/ and tools/ by design, so scoping it would weaken it; it gets
# its own budget instead of the global 60 s. Measured 2026-10-21 at -n 0 on the Mac:
# 3.3 s quiet, 11.6 s beside a concurrent pytest run. CI runners share gmk's 16 cores
# with the production fleet, so a run there is several times slower again (a sibling
# scan went past 60 s on #2623). 5x the loaded figure would not clear 60 s, hence 180.
@pytest.mark.timeout(180)
def test_no_module_outside_the_allowlist_imports_the_table():
    offenders = vs.importers_of_table(REPO)
    assert offenders - ALLOWED == set(), (
        "the v4 station table gained a live consumer before v3's look-1: "
        f"{sorted(offenders - ALLOWED)}"
    )


# The same whole-tree scan as the test above by design, so scoping it would weaken it;
# it gets its own budget instead of the global 60 s. Measured 2026-10-21 at -n 0 on the
# Mac: 3.2 s quiet, 4.3 s beside a concurrent pytest run. CI runners share gmk's 16
# cores with the production fleet, so a run there is several times slower again (a
# sibling scan went past 60 s on #2623). 5x the loaded figure would not clear 60 s,
# hence 180.
@pytest.mark.timeout(180)
def test_the_allowlisted_probe_really_imports_it():
    # Positive control: the scan sees a real importer, so an empty result above is not
    # a blind scanner.
    assert "src/sibyl/doctor/probes/venue_rules.py" in vs.importers_of_table(REPO)


def _consumer(root: Path, rel: str, source: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source)


_T = "sibyl.domains.weather.venue_stations"


@pytest.mark.parametrize(
    "source",
    [
        "from sibyl.domains.weather import venue_stations\n",
        "from sibyl.domains.weather.venue_stations import VENUE_STATIONS\n",
        "import sibyl.domains.weather.venue_stations as t\n",
        "from .venue_stations import VENUE_STATIONS\n",
        "from . import venue_stations\n",
        f"import importlib\nm = importlib.import_module('{_T}')\n",
        # Z1 (panel 2026-09-30): every literal dynamic form.
        f"m = __import__('{_T}')\n",
        "m = __import__('sibyl.domains.weather', fromlist=['venue_stations'])\n",
        "import importlib\nm = importlib.import_module('.venue_stations', 'sibyl.domains.weather')\n",
        f"from importlib import import_module as load\nm = load('{_T}')\n",
        f"import importlib\nm = importlib.import_module(name='{_T}')\n",
        "import importlib\nm = importlib.import_module(package='sibyl.domains.weather', name='.venue_stations')\n",
        "import importlib\nm = importlib.import_module('..venue_stations', 'sibyl.domains.weather.sub')\n",
    ],
)  # fmt: skip
def test_the_scanner_sees_every_literal_import_form(tmp_path, source):
    _consumer(tmp_path, "src/sibyl/domains/weather/consumer.py", source)
    assert vs.importers_of_table(tmp_path) == {"src/sibyl/domains/weather/consumer.py"}


@pytest.mark.parametrize(
    "source",
    [
        "from sibyl.domains.weather import city_codes\n",
        "# venue_stations is frozen until look-1\n",
        "from . import station_tz\n",
        # Must-survive controls for Z1's forms: a sibling module, the same name elsewhere.
        "m = __import__('sibyl.domains.weather', fromlist=['station_tz'])\n",
        "import importlib\nm = importlib.import_module('.station_tz', 'sibyl.domains.weather')\n",
        "from importlib import import_module as load\nm = load('sibyl.domains.weather.city_codes')\n",
        "m = __import__('venue_stations')\n",
        "def load(x):\n    return x\nm = load('sibyl.domains.weather.venue_stations')\n",
    ],
)  # fmt: skip
def test_the_scanner_ignores_what_is_not_an_import_of_it(tmp_path, source):
    _consumer(tmp_path, "src/sibyl/domains/weather/consumer.py", source)
    assert vs.importers_of_table(tmp_path) == set()


def test_a_two_level_relative_import_is_resolved_from_its_own_package(tmp_path):
    _consumer(
        tmp_path, "src/sibyl/domains/weather/sub/consumer.py", "from .. import venue_stations\n"
    )
    # sub.venue_stations: not the table
    _consumer(
        tmp_path, "src/sibyl/domains/weather/sub/sibling.py", "from . import venue_stations\n"
    )
    assert vs.importers_of_table(tmp_path) == {"src/sibyl/domains/weather/sub/consumer.py"}


@pytest.mark.parametrize("where", ["scripts/backfill.py", "tools/helper/run.py"])
def test_scripts_and_tools_are_scanned_too(tmp_path, where):
    # Z2 (panel 2026-09-30): a script is a consumer as surely as a module is.
    _consumer(tmp_path, where, f"import {_T}\n")
    assert vs.importers_of_table(tmp_path) == {where}
