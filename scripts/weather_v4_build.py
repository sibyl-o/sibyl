#!/usr/bin/env python3
"""Build the v4 falsifier's TRAIN′ and TEST files (FALSIFIER_PREREG rev 3 §7 step 1).

  needs   the NBM cycles the features will read (features.nbs_cycles_for / nbh_cycle_for over
          every event's t_c and last METAR), written as the NBM fetcher's --needs list
  build   every event assembled (build.assemble) into <out>/train_prime.jsonl and
          <out>/test.jsonl, plus <out>/build_report.json: the label-blind QA the prereg and its
          corrections require. That is exclusion counts by reason, the a_unbracketed share,
          the TXN cycle's age and walk-back depth, the overlap report (floor-active among
          excluded vs kept), NBM landing (Last-Modified ≤ t_c), and each file's sha256.

LABEL-BLIND: no leg's result is read. Rows carry it verbatim for the one scoring batch.
Inputs: --archive (the walker's archive: markets + candles), --iem (raw/iem), --nbm (raw/nbm).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path

from sibyl.research.weather_v4 import build as bd
from sibyl.research.weather_v4 import dataset as ds
from sibyl.research.weather_v4 import features as ft
from sibyl.research.weather_v4 import metar
from sibyl.research.weather_v4 import nbm_text as nt
from sibyl.research.weather_v4.climate_day import cutoff_utc
from sibyl.research.weather_v4.fetch_plan import TEST, TRAIN_PRIME, days
from sibyl.research.weather_v4.stations import STATIONS

SPLITS = {"train_prime": ("train", TRAIN_PRIME), "test": ("test", TEST)}
_MON = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()


def event_ticker(series: str, day: date) -> str:
    return f"{series}-{day:%y}{_MON[day.month - 1]}{day:%d}"


def iter_events(archive: Path, split_dir: str, span):
    for day in days(span):
        for st in STATIONS:
            event = event_ticker(st.series, day)
            if any((archive / split_dir / "markets" / st.series).glob(f"{event}-*.json")):
                yield st, day, event


class NbmStore:
    def __init__(self, root: Path) -> None:
        self.root = root
        self._cache: dict[tuple[str, datetime], dict[str, list[str]] | None] = {}

    def _blocks(self, product: str, cycle: datetime) -> dict[str, list[str]] | None:
        k = (product, cycle)
        if k not in self._cache:
            path = self.root / f"{product}_{cycle:%Y%m%d}_{cycle:%H}z.txt"
            self._cache[k] = nt.station_blocks(path.read_text()) if path.exists() else None
        return self._cache[k]

    def loader(self, product: str, icao: str):
        def get(cycle: datetime) -> nt.StationBulletin | None:
            blocks = self._blocks(product, cycle)
            return nt.parse_block(blocks[icao]) if blocks and icao in blocks else None

        return get

    def last_modified(self, product: str, cycle: datetime) -> datetime | None:
        side = self.root / f"{product}_{cycle:%Y%m%d}_{cycle:%H}z.json"
        if not side.exists():
            return None
        stamp = json.loads(side.read_text()).get("last_modified")
        return parsedate_to_datetime(stamp).astimezone(UTC) if stamp else None


def cmd_needs(args: argparse.Namespace) -> int:
    needs: set[tuple[str, str]] = set()
    per: Counter[str] = Counter()
    for _, (split_dir, span) in SPLITS.items():
        for st, day, event in iter_events(args.archive, split_dir, span):
            legs = bd.event_legs(args.archive, split_dir, st.series, event)
            tc_ts = ds.common_t_c(legs, int(cutoff_utc(st.tz, day).timestamp()))
            if tc_ts is None:
                per["no_t_c"] += 1
                continue
            t_c = datetime.fromtimestamp(tc_ts, UTC)
            for cycle in ft.nbs_cycles_for(t_c, day):
                needs.add(("nbs", cycle.strftime("%Y-%m-%dT%H:%MZ")))
            readings = [r for r in bd.iem_readings(args.iem, day, st.tz) if r.station == st.iem_id]
            nbh_cycle = ft.nbh_cycle_for(metar.last_reading(readings, t_c), t_c)
            if nbh_cycle is None:
                per["nbh_none"] += 1
            else:
                needs.add(("nbh", nbh_cycle.strftime("%Y-%m-%dT%H:%MZ")))
    out = [{"product": p, "cycle": c} for p, c in sorted(needs, key=lambda x: (x[1], x[0]))]
    args.out.write_text(json.dumps(out, indent=0))
    by = Counter((n["product"], n["cycle"][11:13]) for n in out)
    print(f"needs: {len(out)} files ({sum(1 for n in out if n['product'] == 'nbs')} NBS, "
          f"{sum(1 for n in out if n['product'] == 'nbh')} NBH); {dict(per)}")  # fmt: skip
    print("by product and cycle hour:", dict(sorted(by.items())))
    return 0


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def cmd_build(args: argparse.Namespace) -> int:
    args.out.mkdir(parents=True, exist_ok=True)
    store = NbmStore(args.nbm)
    report: dict = {"built_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), "splits": {}}
    for name, (split_dir, span) in SPLITS.items():
        rows = []
        for st, day, event in iter_events(args.archive, split_dir, span):
            legs = bd.event_legs(args.archive, split_dir, st.series, event)
            readings = bd.iem_readings(args.iem, day, st.tz)
            rows.append(
                bd.apply_date_exclusions(
                    bd.assemble(
                        st.series,
                        event,
                        day,
                        name,
                        legs,
                        readings,
                        store.loader("nbs", st.icao),
                        store.loader("nbh", st.icao),
                        store.last_modified,
                    )
                )  # fmt: skip
            )
        path = args.out / f"{name}.jsonl"
        path.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows))
        kept = [r for r in rows if r["excluded"] is None]
        excluded = [r for r in rows if r["excluded"] is not None]

        def floor_active_share(group: list[dict]) -> dict:
            known = [r for r in group if r["floor_active"] is not None]
            return {
                "floor_active": sum(1 for r in known if r["floor_active"]),
                "known": len(known),
                "of": len(group),
            }

        unbracketed = sum(1 for r in rows if "a_unbracketed" in r["reasons"])
        report["splits"][name] = {
            "file": path.name,
            "sha256": _sha(path),
            "events": len(rows),
            "dates": len({r["day"] for r in rows}),
            "kept": len(kept),
            "excluded_primary": dict(Counter(r["excluded"] for r in excluded)),
            "excluded_any": dict(Counter(x for r in rows for x in r["reasons"])),
            "a_unbracketed": f"{unbracketed} of {len(rows)}",
            "txn_age_h": dict(Counter(r["N_age_h"] for r in rows if r["N_age_h"] is not None)),
            "txn_depth": dict(Counter(r["N_depth"] for r in rows if r["N_depth"] is not None)),
            "a_depth": dict(Counter(r["A_depth"] for r in rows if r["A_depth"] is not None)),
            "overlap": {"excluded": floor_active_share(excluded), "kept": floor_active_share(kept)},
            "nbm_landed_by_t_c": dict(Counter(str(r["nbm_landed_by_t_c"]) for r in rows)),
            "floor_tenths": dict(Counter(str(r["floor_tenths"]) for r in rows)),
        }  # fmt: skip
    (args.out / "build_report.json").write_text(json.dumps(report, indent=1, sort_keys=True))
    for name, s in report["splits"].items():
        print(
            name,
            {k: s[k] for k in ("events", "dates", "kept", "excluded_primary", "a_unbracketed")},
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("needs", "build"):
        p = sub.add_parser(name)
        p.add_argument("--archive", required=True, type=Path)
        p.add_argument("--iem", required=True, type=Path)
        p.add_argument("--out", required=True, type=Path)
        if name == "build":
            p.add_argument("--nbm", required=True, type=Path)
    args = ap.parse_args(argv)
    return cmd_needs(args) if args.cmd == "needs" else cmd_build(args)


if __name__ == "__main__":
    sys.exit(main())
