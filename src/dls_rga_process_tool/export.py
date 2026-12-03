"""CSV export of one completed sweep, written atomically."""

from __future__ import annotations

import csv
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from .model import Sweep, wire_to_mbar

COLUMNS = [
    "serial",
    "scan_id",
    "utc_start",
    "first_mass_amu",
    "last_mass_amu",
    "accuracy_code",
    "points_per_peak",
    "detector",
    "egain_index",
    "source_index",
    "mass_amu",
    "partial_pressure_mbar",
    "raw_reading",
]


class ExportError(Exception):
    pass


def utc_iso(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).isoformat(timespec="milliseconds")


def write_csv(sweep: Sweep, path: str | Path) -> int:
    """Write ``sweep`` (must be complete) to ``path``; return the row count.

    One row per fractional-mass reading. Floats use ``repr`` so the stored
    values round-trip exactly. The file is written to a temporary file in the
    same directory and renamed over ``path`` only after a successful write.
    """
    if not sweep.complete:
        raise ExportError(
            f"sweep #{sweep.scan_id} is {sweep.state.value}"
            f"{': ' + sweep.note if sweep.note else ''}; only "
            "completed sweeps can be exported"
        )
    s = sweep.settings
    masses, raw = list(sweep.masses), list(sweep.raw)  # immutable once complete
    path = Path(path)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(COLUMNS)
            fixed = [
                sweep.serial,
                sweep.scan_id,
                utc_iso(sweep.utc_start),
                s.first_mass,
                s.last_mass,
                s.accuracy,
                s.points_per_peak,
                s.detector_name,
                s.egain,
                s.source,
            ]
            for m, v in zip(masses, raw, strict=True):
                w.writerow([*fixed, repr(m), repr(wire_to_mbar(v)), repr(v)])
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return len(masses)


def read_csv(path: str | Path) -> list[dict[str, str]]:
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def default_name(sweep: Sweep) -> str:
    t = datetime.fromtimestamp(sweep.utc_start, UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"{sweep.serial}_scan{sweep.scan_id}_{t}.csv"
