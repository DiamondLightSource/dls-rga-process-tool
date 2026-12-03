"""Scan settings, sweeps and the assembler that turns notifications into sweeps."""

from __future__ import annotations

import math
import time
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Protocol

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

    def is_last(self, mass: float) -> bool:
        return mass >= self.grid_end - 0.5 / self.points_per_peak

    def add_args(self, name: str) -> list[str | int]:
        return self.add_analog_args(name)

    def ack_fields(self) -> dict[str, int | str]:
        return {
            "StartMass": self.first_mass,
            "EndMass": self.last_mass,
            "PointsPerPeak": self.points_per_peak,
            "Accuracy": self.accuracy,
            "EGainIndex": self.egain,
            "SourceIndex": self.source,
            "DetectorIndex": self.detector,
        }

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


FILTER_MODES = ("PeakCenter", "PeakMax", "PeakAverage")
TREND_DEFAULT_MASSES = (2, 18, 28, 32, 44)
LEAK_MASS = 4  # helium


@dataclass(frozen=True)
class PeakJumpSettings:
    """One peak jump measurement: a reading at each listed whole mass.

    Used by both trend and leak-check modes (leak check is one mass). The
    readings arrive in ascending mass order, one per mass, per sweep.
    """

    masses: tuple[int, ...] = TREND_DEFAULT_MASSES
    accuracy: int = 5
    egain: int = 0
    source: int = 0
    detector: int = 3
    filter_mode: str = "PeakMax"

    def __post_init__(self) -> None:
        object.__setattr__(self, "masses", tuple(sorted(set(self.masses))))

    def validate(self, max_mass: int = 200) -> None:
        if not self.masses:
            raise ValueError("peak jump needs at least one mass")
        if not all(1 <= m <= max_mass for m in self.masses):
            raise ValueError(f"masses must be 1-{max_mass}, got {self.masses}")
        if self.accuracy not in ACCURACY_CODES:
            raise ValueError(f"accuracy must be 0-8, got {self.accuracy}")
        if self.filter_mode not in FILTER_MODES:
            raise ValueError(f"filter mode must be one of {FILTER_MODES}")
        if self.source < 0:
            raise ValueError(f"source index must be >= 0, got {self.source}")
        if not 0 <= self.detector < len(DETECTORS):
            raise ValueError(f"detector index must be 0-3, got {self.detector}")

    @property
    def detector_name(self) -> str:
        return DETECTORS[self.detector]

    @property
    def first_mass(self) -> int:
        return self.masses[0]

    @property
    def last_mass(self) -> int:
        return self.masses[-1]

    @property
    def points_per_peak(self) -> int:
        return 1

    @property
    def expected_points(self) -> int:
        return len(self.masses)

    @property
    def grid_start(self) -> float:
        return self.masses[0] - 0.5

    @property
    def grid_end(self) -> float:
        return float(self.masses[-1])

    def grid_index(self, mass: float) -> int:
        try:
            return self.masses.index(round(mass))
        except ValueError:
            return -1

    def is_last(self, mass: float) -> bool:
        return round(mass) >= self.masses[-1]

    def add_args(self, name: str) -> list[str | int]:
        return [
            "AddPeakJump",
            name,
            self.filter_mode,
            self.accuracy,
            self.egain,
            self.source,
            self.detector,
        ]

    def ack_fields(self) -> dict[str, int | str]:
        return {
            "FilterMode": self.filter_mode,
            "Accuracy": self.accuracy,
            "EGainIndex": self.egain,
            "SourceIndex": self.source,
            "DetectorIndex": self.detector,
        }


class MeasurementSettings(Protocol):
    """What the assembler, session and export need from either kind."""

    @property
    def first_mass(self) -> int: ...
    @property
    def last_mass(self) -> int: ...
    @property
    def points_per_peak(self) -> int: ...
    @property
    def expected_points(self) -> int: ...
    @property
    def grid_start(self) -> float: ...
    @property
    def grid_end(self) -> float: ...
    @property
    def detector_name(self) -> str: ...
    @property
    def accuracy(self) -> int: ...
    @property
    def egain(self) -> int: ...
    @property
    def source(self) -> int: ...
    @property
    def detector(self) -> int: ...
    def validate(self, max_mass: int = 200) -> None: ...
    def grid_index(self, mass: float) -> int: ...
    def is_last(self, mass: float) -> bool: ...
    def add_args(self, name: str) -> list[str | int]: ...
    def ack_fields(self) -> dict[str, int | str]: ...


@dataclass(frozen=True)
class TrendPoint:
    """One completed peak jump sweep: a time and one mbar value per mass."""

    t: float
    masses: tuple[int, ...]
    mbar: tuple[float, ...]


class SweepState(Enum):
    ACQUIRING = "acquiring"
    COMPLETE = "complete"
    PARTIAL = "partial"  # interrupted, timed out, or failed grid validation


@dataclass
class Sweep:
    """One scan's samples plus a snapshot of the configuration that made it."""

    scan_id: int  # this session's sweep counter (StartingScan number in device_scan)
    serial: str
    settings: MeasurementSettings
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

    @property
    def peak_jump(self) -> bool:
        return isinstance(self.settings, PeakJumpSettings)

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
        self.settings: MeasurementSettings | None = None
        # completed peak jump sweeps, kept compactly (a trend runs for hours)
        self.trend: list[TrendPoint] = []
        self.measurement = ""

    def arm(self, settings: MeasurementSettings, measurement: str) -> None:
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
        if not sweep.peak_jump:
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
        if sweep.settings.is_last(m):
            sweep.finish()
            self.current = None
            if sweep.peak_jump and sweep.complete:
                self.trend.append(
                    TrendPoint(
                        sweep.utc_start,
                        tuple(round(x) for x in sweep.masses),
                        tuple(sweep.mbar),
                    )
                )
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
