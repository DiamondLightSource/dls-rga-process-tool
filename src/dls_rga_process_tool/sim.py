"""A simulated MicroVision 2 speaking the ASCII protocol, for --demo and tests.

Information replies are the real Oven 2 (MKS104-J0123245) responses. Control,
filament and scan behaviour is scripted from the vendor manual and is NOT
captured from hardware. Spectra are synthetic.
"""

from __future__ import annotations

import math
import random
import time
from collections import deque
from dataclasses import dataclass, field

from .protocol import tokenize

SERIAL = "MKS104-J0123245"
NAME = "Oven 2 RGA"


def frame(text: str) -> bytes:
    """Format a message the way the sensor does (CR LF lines, CR CR end)."""
    return text.replace("\n", "\r\n").encode("ascii") + b"\r\n\r\n\r\r"


def event(text: str) -> bytes:
    return text.encode("ascii") + b"\r\n\r\r"


GREETING = frame("MKSRGA  Single\n  Protocol_Revision 1.8\n  Min_Compatibility 1.2")

INFO_BODY = f"""  SerialNumber           {SERIAL}
  Name                   "{NAME}"
  State                  {{state}}
  UserApplication        {{app}}
  UserVersion            {{ver}}
  UserAddress            {{addr}}
  ProductID              104     "MicroVision 2 (MKS104-)"
  RFConfiguration        0       Standard
  DetectorType           1       "Dual Faraday and multiplier"
  SEMSupply              1500    ""
  ExternalHardware       0       "No external hardware"
  TotalPressureGauge     0       "NONE FITTED"
  FilamentType           2       Tungsten
  ControlUnitUse         4       "Standard RGA"
  SensorType             1       "Standard Open Source"
  InletType              1       None
  Version                2.01.1910592475
  NumEGains              1
  NumDigitalPorts        2
  NumAnalogInputs        5
  NumAnalogOutputs       2
  NumSourceSettings      6
  NumInlets              1
  MaxMass                200
  ActiveFilament         {{fil}}
  FullScaleADCAmps       2.000e-007
  FullScaleADCCount      21
  PeakResolution         64
  ConfigurableIonSource  Yes
  RolloverCompensation   No
  InterpolatedTuning     Yes"""

DETECTOR_INFO = frame(
    "DetectorInfo  OK\n  SourceIndex 0\n"
    "  Name  DefaultFactor DefaultVoltage Factor1 Voltage1 Factor2 Voltage2 "
    "CalDate1 CalDate2\n"
    "  Faraday 1.50000005305628e-006 0 1.96499991034216e-006 0 "
    "1.67200005307677e-006 0 2026-01-11_12:28:53 2026-01-11_12:35:45\n"
    "  Mult1 4.50000006821938e-005 -650 5.94400007685181e-005 -593.700012207031 "
    "5.94400007685181e-005 -593.700012207031 2026-01-11_12:44:33 2026-01-11_12:44:35\n"
    "  Mult2 4.49999992270023e-004 -750 6.00199971813709e-004 -703.099975585938 "
    "6.00199971813709e-004 -703.099975585938 2026-01-11_12:45:58 2026-01-11_12:45:59\n"
    "  Mult3 4.4999998062849e-003 -900 5.9480001218617e-003 -844.400024414063 "
    "5.9480001218617e-003 -844.400024414063 2026-01-11_12:47:13 2026-01-11_12:47:14"
)

SOURCE_INFO = frame(
    """SourceInfo  OK
  SourceIndex         0
  Name                "Standard Electron Energy"
  ElectronEnergy      70.000
  IonEnergy           5.500
  ExtractVolts        -112.000
  ElectronEmission    1.000
  LowMassAlignment    32767
  HighMassAlignment   32767
  LowMassResolution   32767
  HighMassResolution  32767
  MaxRecommendedPressure 1.33333299309015e-002
  NumFaradayEGains    1
  NumMultEGains       1
  PoleBias            0.000"""
)

# (mass, partial pressure as sent on the wire) for a baked UHV system
PEAKS = [
    (1, 3e-10),
    (2, 4e-8),
    (12, 2e-10),
    (14, 6e-10),
    (16, 1.5e-9),
    (17, 2e-9),
    (18, 8e-9),
    (28, 1.2e-8),
    (32, 3e-10),
    (40, 2e-10),
    (44, 1.5e-9),
]


def spectrum(mass: float, noise: float = 0.0) -> float:
    v = 2e-12 + sum(a * math.exp(-(((mass - m) / 0.22) ** 2)) for m, a in PEAKS)
    return v * (1 + noise * random.uniform(-1, 1))


def error(cmd: str, number: int, text: str) -> bytes:
    return frame(f'{cmd} ERROR\n  Number {number}\n  Description "{text}"')


@dataclass
class _Measurement:
    name: str
    first: int
    last: int
    ppp: int
    acc: int
    egain: int
    source: int
    detector: int
    jump: list[int] | None = None  # peak jump masses; None for analogue


@dataclass
class SimulatedRga:
    """In-process fake sensor implementing the ``Transport`` protocol.

    ``points_per_second`` sets scan speed. ``busy_owner`` makes another
    application own the head. ``inject`` maps a command name to an error
    number returned (once) when it is sent. ``event_before_reply`` interleaves
    a notification between a command and its reply.
    """

    points_per_second: float = 800.0
    warmup_s: float = 1.5
    busy_owner: str | None = None
    inject: dict[str, int] = field(default_factory=dict)
    event_before_reply: bool = True
    simulated: bool = True

    def __post_init__(self) -> None:
        self._out: deque[bytes] = deque()
        self.sent: list[str] = []
        self.owner = self.busy_owner
        self.filament = "OFF"
        self.active_filament = 1
        self._warm_at: float | None = None
        self.measurements: dict[str, _Measurement] = {}
        self.scan_list: list[str] = []
        self._scan_number = 0
        self._triggers = 0
        self._points: deque[bytes] = deque()
        self._next_point = 0.0
        self.connected = False
        self.drop_after: int | None = None  # disconnect after N more points
        self.selected = ""
        self.leak = 0.0  # extra wire value added at mass 4 (helium spray)

    # transport interface ------------------------------------------------
    def connect(self, timeout: float) -> None:
        self.connected = True
        self._out.append(GREETING)

    def close(self) -> None:
        if self.connected and self.owner == "me":
            self._release()
        self.connected = False

    def send(self, data: bytes) -> None:
        if not self.connected:
            raise ConnectionError("not connected")
        line = data.decode("ascii").rstrip("\r\n")
        self.sent.append(line)
        items = tokenize(line)
        cmd, args = items[0], items[1:]
        if cmd in self.inject:
            if self.event_before_reply:
                self._out.append(event("FilamentTimeRemaining 0"))
            self._out.append(error(cmd, self.inject.pop(cmd), "Simulated failure"))
            return
        handler = getattr(self, f"_cmd_{cmd}", None)
        if handler is None:
            self._out.append(error(cmd, 1, "Unknown command"))
        else:
            self._out.append(handler(*args))

    def recv(self, timeout: float) -> bytes:
        if not self.connected:
            raise ConnectionError("not connected")
        self._tick()
        if not self._out:
            time.sleep(min(timeout, 0.01))
            self._tick()
        if not self._out:
            return b""
        chunk = b"".join(self._out)
        self._out.clear()
        return chunk

    # behaviour ----------------------------------------------------------
    def _tick(self) -> None:
        now = time.monotonic()
        if self.filament == "WARM-UP" and self._warm_at and now >= self._warm_at:
            self.filament = "ON"
            self._out.append(self._filament_status())
            self._out.append(self._multiplier_status())
        while self._points and now >= self._next_point:
            if self.drop_after is not None:
                if self.drop_after <= 0:
                    self._out.append(b"MassReading 5.0 1.2e-")  # partial frame
                    self.connected = False
                    self._release()
                    return
                self.drop_after -= 1
            self._out.append(self._points.popleft())
            self._next_point += 1.0 / self.points_per_second
            if not self._points and self._triggers > 0:
                self._trigger()

    def _trigger(self) -> None:
        self._triggers -= 1
        self._scan_number += 1
        self._points.append(
            event(f"StartingScan {self._scan_number} 0 {self._triggers}")
        )
        for name in self.scan_list:
            m = self.measurements[name]
            self._points.append(event(f"StartingMeasurement {name}"))
            if m.jump is not None:
                for mass in sorted(m.jump):
                    v = spectrum(mass, 0.05) + (self.leak if mass == 4 else 0.0)
                    self._points.append(event(f"MassReading {mass} {v:.6e}"))
                continue
            self._points.append(event(f"ZeroReading {m.first - 0.5:g} 1.0e-12"))
            for tick in range(
                m.ppp * m.first - m.ppp // 2, m.ppp * m.last + m.ppp // 2
            ):
                mass = tick / m.ppp
                v = spectrum(mass, 0.05)
                self._points.append(event(f"MassReading {mass:g} {v:.6e}"))
        self._next_point = max(self._next_point, time.monotonic())

    def _filament_status(self) -> bytes:
        drive = "On" if self.filament in ("ON", "WARM-UP") else "Off"
        return frame(
            f"FilamentStatus {self.active_filament} {self.filament}\n"
            f"  Trip None\n  Drive {drive}\n  EmissionTripState OK\n"
            "  ExternalTripState OK\n  RVCTripState OK"
        )

    def _multiplier_status(self) -> bytes:
        locked = "No" if self.filament == "ON" else "Yes"
        return frame(
            f"MultiplierStatus Off\n  LockedByFilament {locked}\n"
            "  LockedByRVC No\n  LockedBySoftware No"
        )

    def _mine(self, cmd: str) -> bytes | None:
        if self.owner != "me":
            return error(cmd, 2, "Sensor not in control")
        return None

    def _release(self) -> None:
        self.owner = None
        self.scan_list.clear()
        self.measurements.clear()
        self._points.clear()
        self._triggers = 0
        if self.filament != "OFF":
            self.filament = "OFF"

    # commands -----------------------------------------------------------
    def _state(self) -> tuple[str, str, str, str]:
        if self.owner is None:
            return "Ready", "N/A", "N/A", "N/A"
        if self.owner == "me":
            return "InUse", "dls-rga-process-tool", "sim", "127.0.0.1"
        return "InUse", f'"{self.owner}"', "V5.78", "172.23.242.10"

    def _cmd_Sensors(self) -> bytes:  # noqa: N802
        st = self._state()[0]
        return frame(
            f'Sensors OK\n  State  SerialNumber   Name\n  {st}  {SERIAL} "{NAME}"'
        )

    def _cmd_Select(self, serial: str = "") -> bytes:  # noqa: N802
        if serial != SERIAL:
            return error("Select", 3, f"No sensor {serial}")
        return frame(f"Select OK\n  SerialNumber {SERIAL}\n  State {self._state()[0]}")

    def _cmd_Info(self) -> bytes:  # noqa: N802
        st, app, ver, addr = self._state()
        body = INFO_BODY.format(
            state=st, app=app, ver=ver, addr=addr, fil=self.active_filament
        )
        return frame("Info  OK\n" + body)

    def _cmd_SensorState(self) -> bytes:  # noqa: N802
        st, app, ver, addr = self._state()
        return frame(
            f"SensorState OK\n  State {st}\n  UserApplication {app}\n"
            f"  UserVersion {ver}\n  UserAddress {addr}"
        )

    def _cmd_FilamentInfo(self) -> bytes:  # noqa: N802
        drive = "On" if self.filament in ("ON", "WARM-UP") else "Off"
        return frame(
            f"FilamentInfo  OK\n  SummaryState  {self.filament}\n"
            f"  ActiveFilament  {self.active_filament}\n"
            "  ExternalTripEnable No\n  ExternalTripMode  Trip\n"
            "  EmissionTripEnable Yes\n  MaxOnTime 0\n  OnTimeRemaining 0\n"
            f"  Trip  None\n  Drive {drive}\n  EmissionTripState OK\n"
            "  ExternalTripState OK\n  RVCTripState  OK\n"
            "  GaugeTripState  OK"
        )

    def _cmd_MultiplierInfo(self) -> bytes:  # noqa: N802
        locked = "No" if self.filament == "ON" else "Yes"
        return frame(
            "MultiplierInfo  OK\n  InhibitWhenFilamentOff Yes\n"
            "  InhibitWhenRVCHeaterOn Yes\n  MultiplierOn  No\n"
            f"  LockedByFilament  {locked}\n  LockedByRVC No\n"
            "  LockedBySoftware  No\n  HardwareTripped No"
        )

    def _cmd_EGains(self) -> bytes:  # noqa: N802
        return frame("EGains  OK\n  1")

    def _cmd_SourceInfo(self, n: str = "0") -> bytes:  # noqa: N802
        if not n.isdigit() or int(n) > 5:
            return error("SourceInfo", 9, "Invalid source index")
        # set 0 is the Oven 2 capture; the others mimic `sources` on Oven 2
        names = ["Standard Electron Energy", "Low Electron Energy"]
        names += ["User defined"] * 3 + ["EasyView"]
        text = SOURCE_INFO.replace(
            b"SourceIndex         0", f"SourceIndex         {n}".encode()
        ).replace(b"Standard Electron Energy", names[int(n)].encode())
        if n != "0":
            text = text.replace(
                b"PoleBias            0.000", b"PoleBias            1.000"
            )
        return text

    def _cmd_DetectorInfo(self, n: str = "0") -> bytes:  # noqa: N802
        if not n.isdigit() or int(n) > 5:
            return error("DetectorInfo", 9, "Invalid source index")
        return DETECTOR_INFO.replace(b"SourceIndex 0", f"SourceIndex {n}".encode())

    def _cmd_Control(self, *_: str) -> bytes:  # noqa: N802
        if self.owner not in (None, "me"):
            return error("Control", 4, f"Sensor in use by {self.owner}")
        self.owner = "me"
        return frame(f"Control OK\n  SerialNumber {SERIAL}")

    def _cmd_Release(self) -> bytes:  # noqa: N802
        if e := self._mine("Release"):
            return e
        self._release()
        return frame("Release OK")

    def _cmd_FilamentSelect(self, n: str = "1") -> bytes:  # noqa: N802
        if e := self._mine("FilamentSelect"):
            return e
        self.active_filament = int(n)
        return frame(f"FilamentSelect OK\n  Number {n}")

    def _cmd_FilamentControl(self, state: str = "") -> bytes:  # noqa: N802
        if e := self._mine("FilamentControl"):
            return e
        if state == "On":
            if self.filament == "OFF":
                self.filament = "WARM-UP"
                self._warm_at = time.monotonic() + self.warmup_s
                self._out.append(self._filament_status())
        else:
            self.filament = "OFF"
            self._points.clear()
            self._out.append(self._filament_status())
            self._out.append(self._multiplier_status())
        return frame(f"FilamentControl OK\n  State {state}")

    def _cmd_AddAnalog(self, *a: str) -> bytes:  # noqa: N802
        if e := self._mine("AddAnalog"):
            return e
        name, *nums = a
        first, last, ppp, acc, egain, source, det = (int(x) for x in nums)
        if name in self.measurements:
            return error("AddAnalog", 5, "Measurement name already exists")
        if not 1 <= first <= last <= 200:
            return error("AddAnalog", 6, "Invalid mass range")
        self.measurements[name] = _Measurement(
            name, first, last, ppp, acc, egain, source, det
        )
        self.selected = name
        return frame(
            f"AddAnalog OK\n  Name {name}\n  StartMass {first}\n"
            f"  EndMass {last}\n  PointsPerPeak {ppp}\n  Accuracy {acc}\n"
            f"  EGainIndex {egain}\n  SourceIndex {source}\n"
            f"  DetectorIndex {det}"
        )

    def _cmd_AddPeakJump(self, *a: str) -> bytes:  # noqa: N802
        if e := self._mine("AddPeakJump"):
            return e
        name, mode, *nums = a
        acc, egain, source, det = (int(x) for x in nums)
        if name in self.measurements:
            return error("AddPeakJump", 5, "Measurement name already exists")
        self.measurements[name] = _Measurement(
            name, 0, 0, 1, acc, egain, source, det, jump=[]
        )
        self.selected = name
        return frame(
            f"AddPeakJump OK\n  Name {name}\n  FilterMode {mode}\n"
            f"  Accuracy {acc}\n  EGainIndex {egain}\n  SourceIndex {source}\n"
            f"  DetectorIndex {det}"
        )

    def _cmd_MeasurementAddMass(self, mass: str = "") -> bytes:  # noqa: N802
        if e := self._mine("MeasurementAddMass"):
            return e
        m = self.measurements.get(self.selected)
        if m is None or m.jump is None:
            return error("MeasurementAddMass", 10, "No peak jump selected")
        m.jump.append(int(mass))
        return frame(f"MeasurementAddMass OK\n  Mass {mass}")

    def _cmd_ScanAdd(self, name: str = "") -> bytes:  # noqa: N802
        if e := self._mine("ScanAdd"):
            return e
        if name not in self.measurements:
            return error("ScanAdd", 7, "No such measurement")
        self.scan_list.append(name)
        return frame(f"ScanAdd OK\n  Measurement {name}")

    def _cmd_ScanStart(self, n: str = "1") -> bytes:  # noqa: N802
        if e := self._mine("ScanStart"):
            return e
        self._triggers = int(n)
        self._trigger()
        return frame("ScanStart OK")

    def _cmd_ScanResume(self, n: str = "1") -> bytes:  # noqa: N802
        if e := self._mine("ScanResume"):
            return e
        self._triggers += int(n)
        if not self._points:
            self._trigger()
        return frame("ScanResume OK")

    def _cmd_ScanStop(self) -> bytes:  # noqa: N802
        if e := self._mine("ScanStop"):
            return e
        self._points.clear()
        self._triggers = 0
        self.scan_list.clear()
        return frame("ScanStop OK")

    def _cmd_MeasurementRemove(self, name: str = "") -> bytes:  # noqa: N802
        if e := self._mine("MeasurementRemove"):
            return e
        if self._points:
            return error("MeasurementRemove", 8, "Scan running")
        if self.measurements.pop(name, None) is None:
            return error("MeasurementRemove", 7, "No such measurement")
        return frame(f"MeasurementRemove OK\n  Measurement {name}")
