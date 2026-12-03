"""Scan settings, sweeps and the assembler that turns notifications into sweeps."""

from __future__ import annotations

import math
import time
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any

# Wire value -> mbar. The RGA reports Pa: EasyView on Oven 2 displays (in mbar)
# 1/100 of the value we read and Process Eye stores in its .SI-d file
# (EasyViewPlotExample2.png vs scanExampleData/3). Diamond's rgamv2 driver
# and the handoff fixtures also assume Pa.
WIRE_PER_MBAR = 100.0

DETECTORS = ["Faraday", "Mult1", "Mult2", "Mult3"]  # DetectorIndex 0..3
ACCURACY_CODES = range(0, 9)
POINTS_PER_PEAK = (32, 16, 8, 4)


def wire_to_mbar(value: float) -> float:
    return value / WIRE_PER_MBAR


@dataclass(frozen=True)
class ScanSettings:
    """One analogue measurement definition (AddAnalog parameters)."""

    first_mass: int = 1
    last_mass: int = 100
    accuracy: int = 5
    points_per_peak: int = 32
    egain: int = 0
    source: int = 0
    detector: int = 3

    def validate(self, max_mass: int = 200) -> None:
        if not 1 <= self.first_mass <= self.last_mass <= max_mass:
            raise ValueError(
                f"mass limits must satisfy 1 <= first <= last <= {max_mass}; "
                f"got {self.first_mass}..{self.last_mass}"
            )
        if self.accuracy not in ACCURACY_CODES:
            raise ValueError(f"accuracy must be 0-8, got {self.accuracy}")
        if self.points_per_peak not in POINTS_PER_PEAK:
            raise ValueError(f"points per peak must be one of {POINTS_PER_PEAK}")
        if self.source < 0:
            raise ValueError(f"source index must be >= 0, got {self.source}")
        if not 0 <= self.detector < len(DETECTORS):
            raise ValueError(f"detector index must be 0-3, got {self.detector}")

    @property
    def detector_name(self) -> str:
        return DETECTORS[self.detector]

    @property
    def expected_points(self) -> int:
        return (self.last_mass - self.first_mass + 1) * self.points_per_peak

    @property
    def grid_start(self) -> float:
        """First sample mass: half a peak below the first integer mass."""
        return self.first_mass - 0.5

    @property
    def grid_end(self) -> float:
        return self.last_mass + 0.5 - 1.0 / self.points_per_peak

    def grid_index(self, mass: float) -> int:
        return round((mass - self.grid_start) * self.points_per_peak)

    def add_analog_args(self, name: str) -> list[str | int]:
        return [
            "AddAnalog",
            name,
            self.first_mass,
            self.last_mass,
            self.points_per_peak,
            self.accuracy,
            self.egain,
            self.source,
            self.detector,
        ]

    def to_dict(self) -> dict[str, int]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> ScanSettings:
        known = {k: int(v) for k, v in d.items() if k in cls.__dataclass_fields__}
        return cls(**known)


class SweepState(Enum):
    ACQUIRING = "acquiring"
    COMPLETE = "complete"
    PARTIAL = "partial"  # interrupted, timed out, or failed grid validation


@dataclass
class Sweep:
    """One scan's samples plus a snapshot of the configuration that made it."""

    scan_id: int  # this session's sweep counter (StartingScan number in device_scan)
    serial: str
    settings: ScanSettings
    utc_start: float = field(default_factory=time.time)
    device_scan: int | None = None
    measurement: str = ""
    masses: list[float] = field(default_factory=list)
    raw: list[float] = field(default_factory=list)  # wire values, untouched
    zero: list[tuple[float, float]] = field(default_factory=list)
    state: SweepState = SweepState.ACQUIRING
    note: str = ""
    simulated: bool = False

    @property
    def mbar(self) -> list[float]:
        return [wire_to_mbar(v) for v in self.raw]

    @property
    def complete(self) -> bool:
        return self.state is SweepState.COMPLETE

    def label(self) -> str:
        s = self.settings
        tag = {
            SweepState.COMPLETE: "complete",
            SweepState.PARTIAL: "PARTIAL",
            SweepState.ACQUIRING: "acquiring",
        }[self.state]
        sim = " SIMULATED" if self.simulated else ""
        when = time.strftime("%H:%M:%S", time.localtime(self.utc_start))
        return (
            f"#{self.scan_id} {when} m{s.first_mass}-{s.last_mass} "
            f"{s.detector_name} src{s.source} acc{s.accuracy} [{tag}]{sim}"
        )

    def finish(self) -> None:
        """Validate the sweep against its full expected grid."""
        s = self.settings
        idx = [s.grid_index(m) for m in self.masses]
        problems: list[str] = []
        if len(idx) != len(set(idx)):
            problems.append("duplicate samples")
        missing = set(range(s.expected_points)) - set(idx)
        if missing:
            problems.append(f"{len(missing)} missing samples")
        extra = [i for i in idx if not 0 <= i < s.expected_points]
        if extra:
            problems.append(f"{len(extra)} samples off grid")
        if problems:
            self.mark_partial("grid check failed: " + ", ".join(problems))
        else:
            self.state = SweepState.COMPLETE

    def mark_partial(self, why: str) -> None:
        if self.state is SweepState.ACQUIRING:
            self.state = SweepState.PARTIAL
            self.note = why


class SweepAssembler:
    """Feed StartingScan/StartingMeasurement/ZeroReading/MassReading events.

    A sweep opens on StartingScan and binds readings after StartingMeasurement
    names the measurement we own. It completes when the sample at the last
    expected grid position arrives (then the full grid is validated). Anything
    that ends it earlier marks it partial.
    """

    def __init__(self, serial: str, simulated: bool = False) -> None:
        self.serial = serial
        self.simulated = simulated
        self.sweeps: list[Sweep] = []
        self.current: Sweep | None = None
        self._bound = False
        self._next_id = 1
        self.settings: ScanSettings | None = None
        self.measurement = ""

    def arm(self, settings: ScanSettings, measurement: str) -> None:
        """Set the configuration that the next sweeps belong to."""
        self.settings, self.measurement = settings, measurement

    def starting_scan(self, args: list[str]) -> Sweep | None:
        """Returns a sweep that this event forced to close (partial), if any."""
        closed = self.interrupt("next scan started before this one finished")
        if self.settings is None:
            return closed
        sweep = Sweep(
            self._next_id,
            self.serial,
            self.settings,
            measurement=self.measurement,
            simulated=self.simulated,
        )
        self._next_id += 1
        try:
            sweep.device_scan = int(args[0])
        except (IndexError, ValueError):
            pass
        self.current, self._bound = sweep, False
        self.sweeps.append(sweep)
        return closed

    def starting_measurement(self, args: list[str]) -> None:
        self._bound = bool(self.current and args and args[0] == self.measurement)

    def zero_reading(self, args: list[str]) -> None:
        if self.current and self._bound:
            m, v = _pair(args)
            if m is not None:
                self.current.zero.append((m, v))

    def mass_reading(self, args: list[str]) -> Sweep | None:
        """Store a sample; return the sweep if this sample completed it."""
        sweep = self.current
        if not (sweep and self._bound):
            return None
        m, v = _pair(args)
        if m is None:
            return None
        sweep.masses.append(m)
        sweep.raw.append(v)
        s = sweep.settings
        if m >= s.grid_end - 0.5 / s.points_per_peak:
            sweep.finish()
            self.current = None
            return sweep
        return None

    def interrupt(self, why: str) -> Sweep | None:
        sweep, self.current = self.current, None
        if sweep is not None:
            sweep.mark_partial(why)
        return sweep


def _pair(args: list[str]) -> tuple[float | None, float]:
    try:
        return float(args[0]), float(args[1])
    except (IndexError, ValueError):
        return None, math.nan
