"""Rebuild sweeps from a `scan --record` file, independently of the session.

Only the protocol decoder and the sweep assembler are used: no simulator and
no session logic, so a real recording checks our framing and sweep grid
against what the RGA actually sent.
"""

from __future__ import annotations

from .model import ScanSettings, Sweep, SweepAssembler
from .protocol import FrameDecoder, parse_frame, tokenize
from .transport import SENT, read_recording


def sweeps_from_recording(data: bytes, serial: str = "?") -> list[Sweep]:
    asm = SweepAssembler(serial)
    dec = FrameDecoder()
    for direction, body in read_recording(data):
        if direction == SENT:
            words = tokenize(body.decode("ascii", "replace").strip())
            if words and words[0] == "AddAnalog" and len(words) == 9:
                name, *nums = words[1:]
                first, last, ppp, acc, egain, source, det = map(int, nums)
                s = ScanSettings(
                    first_mass=first,
                    last_mass=last,
                    accuracy=acc,
                    points_per_peak=ppp,
                    egain=egain,
                    source=source,
                    detector=det,
                )
                asm.arm(s, name)
            continue
        for frame in dec.feed(body):
            msg = parse_frame(frame)
            if msg.name == "StartingScan":
                asm.starting_scan(msg.args)
            elif msg.name == "StartingMeasurement":
                asm.starting_measurement(msg.args)
            elif msg.name == "ZeroReading":
                asm.zero_reading(msg.args)
            elif msg.name == "MassReading":
                asm.mass_reading(msg.args)
    asm.interrupt("end of recording")
    return asm.sweeps
