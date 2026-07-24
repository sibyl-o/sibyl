"""Static safety pins for the hourly on-completion retrain triggers (P0-3).

These shell scripts run unattended on gmk; two silent-failure classes were
found in the 2026-07-24 audit and are pinned here so they cannot regress:

1. DUAL-WRITER: the gated weekly path (retrain_sports_weekly.sh) owns the
   date-only ``models/<domain>_<YYYYMMDD>`` name — its MODEL_ID feeds the
   promotion gate. The hourly triggers must ALWAYS time-suffix their output
   dir; a date-only name here can overwrite a same-day gate-passed promotion
   while ``_auto_register_model`` preserves its ``production`` status.
2. SENTINEL: the old ``game_id > last_game_id`` watermark assumed monotonic
   ids. MLB gamePk is NOT monotonic across seasons (the trigger was a silent
   hourly no-op from 2026-05-09); NHL's stuck 2025 sentinel would have
   misfired a mega-batch in October. The settled-COUNT watermark is monotonic
   by construction and must migrate/re-anchor WITHOUT firing.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_SCRIPTS = [
    _REPO / "scripts" / "retrain_mlb_on_completion.sh",
    _REPO / "scripts" / "retrain_nhl_on_completion.sh",
]


@pytest.mark.parametrize("script", _SCRIPTS, ids=lambda p: p.name)
class TestOnCompletionTriggerPins:
    def test_output_dir_is_time_suffixed_never_date_only(self, script: Path) -> None:
        text = script.read_text()
        assert "date -u +%Y%m%d_%H%M" in text, (
            f"{script.name}: NEW_MODEL_DIR must carry the UTC time — a date-only "
            "dir collides with the gated weekly path's models/<domain>_<date> "
            "and can silently overwrite a promoted production artifact"
        )
        assert 'models/mlb_$(date -u +%Y%m%d)"' not in text
        assert 'models/nhl_$(date -u +%Y%m%d)"' not in text

    def test_no_game_id_watermark_remains(self, script: Path) -> None:
        text = script.read_text()
        assert "game_id > %s" not in text, (
            f"{script.name}: the game_id watermark is a broken sentinel "
            "(ids are not monotonic across seasons) — use the settled-count "
            "watermark"
        )
        assert "settled_total" in text

    def test_watermark_migrates_and_reanchors_without_firing(self, script: Path) -> None:
        text = script.read_text()
        assert "without firing" in text
        assert "migrated" in text and "reanchored" in text, (
            f"{script.name}: a missing/legacy watermark must anchor without "
            "firing (no first-run mega-batch retrain), and a shrunken count "
            "(season re-ingest) must re-anchor without firing"
        )

    def test_bash_syntax_valid(self, script: Path) -> None:
        bash = shutil.which("bash")
        assert bash is not None
        proc = subprocess.run(
            [bash, "-n", str(script)], capture_output=True, text=True, check=False
        )
        assert proc.returncode == 0, f"{script.name} syntax error:\n{proc.stderr}"
