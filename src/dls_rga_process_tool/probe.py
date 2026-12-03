"""Read-only refresh of a configured endpoint: Sensors, then Info per sensor."""

from __future__ import annotations

import time
from dataclasses import dataclass

from .protocol import (
    DetectorProfile,
    FrameDecoder,
    Message,
    encode_command,
    parse_detector_info,
    parse_frame,
    parse_sensors,
)
from .transport import Transport


@dataclass
class ProbeResult:
    endpoint: str
    serial: str = ""
    name: str = ""
    state: str = "offline"  # Ready / InUse / Config / N/A / offline
    owner: str = ""
    max_mass: int = 0
    error: str = ""

    @property
    def available(self) -> bool:
        return self.state == "Ready"


def _read(t: Transport, dec: FrameDecoder, want: str, timeout: float) -> Message:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        data = t.recv(0.1)
        for f in dec.feed(data) if data else []:
            msg = parse_frame(f)
            if msg.name == want:
                return msg
    raise TimeoutError(f"no {want} reply")


def probe(t: Transport, endpoint: str, timeout: float = 3.0) -> list[ProbeResult]:
    """Never takes control. Returns one result per sensor (or one offline)."""
    dec = FrameDecoder()
    try:
        t.connect(timeout)
        _read(t, dec, "MKSRGA", timeout)
        t.send(encode_command("Sensors"))
        sensors = parse_sensors(_read(t, dec, "Sensors", timeout))
        out: list[ProbeResult] = []
        for s in sensors:
            t.send(encode_command("Select", s.serial))
            _read(t, dec, "Select", timeout)
            t.send(encode_command("Info"))
            info = _read(t, dec, "Info", timeout).fields()
            app = info.get("UserApplication", "N/A")
            owner = (
                ""
                if app == "N/A"
                else (
                    f"{app} {info.get('UserVersion', '')} "
                    f"@ {info.get('UserAddress', '')}"
                )
            )
            out.append(
                ProbeResult(
                    endpoint,
                    s.serial,
                    info.get("Name", s.name),
                    info.get("State", s.state),
                    owner,
                    int(info.get("MaxMass", "0") or 0),
                )
            )
        return out or [ProbeResult(endpoint, state="N/A", error="no sensors")]
    except (OSError, TimeoutError, ValueError) as e:
        return [ProbeResult(endpoint, error=f"{type(e).__name__}: {e}")]
    finally:
        t.close()


@dataclass
class SourceSet:
    index: int
    fields: dict[str, str]
    detectors: list[DetectorProfile]


def read_sources(t: Transport, timeout: float = 3.0) -> list[SourceSet]:
    """Read every ion source settings set and its detector calibration.

    Read-only (SourceInfo/DetectorInfo need no control). Raises on failure.
    """
    dec = FrameDecoder()
    try:
        t.connect(timeout)
        _read(t, dec, "MKSRGA", timeout)
        t.send(encode_command("Info"))
        info = _read(t, dec, "Info", timeout).fields()
        out: list[SourceSet] = []
        for i in range(int(info.get("NumSourceSettings", "1") or 1)):
            t.send(encode_command("SourceInfo", i))
            src = _read(t, dec, "SourceInfo", timeout)
            t.send(encode_command("DetectorInfo", i))
            det = _read(t, dec, "DetectorInfo", timeout)
            if not src.ok:
                raise ValueError(src.error)
            out.append(
                SourceSet(i, src.fields(), parse_detector_info(det) if det.ok else [])
            )
        return out
    finally:
        t.close()
