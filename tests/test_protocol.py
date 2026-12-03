import csv
import math
import random
from pathlib import Path

import pytest

from dls_rga_process_tool.model import ScanSettings, SweepAssembler
from dls_rga_process_tool.protocol import (
    FrameDecoder,
    encode_command,
    parse_detector_info,
    parse_filament,
    parse_frame,
    parse_greeting,
    parse_multiplier,
    parse_sensors,
    tokenize,
)

RESPONSES = [
    "Sensors",
    "Info",
    "SensorState",
    "FilamentInfo",
    "MultiplierInfo",
    "EGains",
    "SourceInfo",
    "DetectorInfo",
]


def one(fixtures: Path, name: str):
    frames = FrameDecoder().feed((fixtures / f"{name}.bin").read_bytes())
    assert len(frames) == 1
    return parse_frame(frames[0])


def test_tokenize_quotes() -> None:
    assert tokenize('  Ready  MKS104-J0123245 "Oven 2 RGA"') == [
        "Ready",
        "MKS104-J0123245",
        "Oven 2 RGA",
    ]
    assert tokenize('SEMSupply 1500 ""') == ["SEMSupply", "1500", ""]
    assert encode_command("Control", "dls rga", 1) == b'Control "dls rga" 1\r\n'


def test_greeting(fixtures: Path) -> None:
    g = parse_greeting(one(fixtures, "connect"))
    assert (g.kind, g.revision, g.min_compat) == ("Single", (1, 8), (1, 2))
    assert g.compatible


@pytest.mark.parametrize("name", RESPONSES)
def test_real_replies_parse(fixtures: Path, name: str) -> None:
    msg = one(fixtures, name)
    assert msg.name == name and msg.ok


def test_real_reply_contents(fixtures: Path) -> None:
    (s,) = parse_sensors(one(fixtures, "Sensors"))
    assert (s.state, s.serial, s.name) == ("Ready", "MKS104-J0123245", "Oven 2 RGA")
    info = one(fixtures, "Info").fields()
    assert info["MaxMass"] == "200" and info["NumEGains"] == "1"
    assert one(fixtures, "Info").fields_full()["ProductID"] == [
        "104",
        "MicroVision 2 (MKS104-)",
    ]
    fil = parse_filament(one(fixtures, "FilamentInfo"))
    assert fil["SummaryState"] == "OFF" and fil["Trip"] == "None"
    assert (
        parse_multiplier(one(fixtures, "MultiplierInfo"))["LockedByFilament"] == "Yes"
    )
    det = parse_detector_info(one(fixtures, "DetectorInfo"))
    assert [d.name for d in det] == ["Faraday", "Mult1", "Mult2", "Mult3"]
    assert det[3].voltage == pytest.approx(-844.4, abs=1e-3)


def test_error_text_preserved() -> None:
    raw = b'Control ERROR\r\n  Number 4\r\n  Description "In use by PE"\r\n\r\n\r\r'
    msg = parse_frame(FrameDecoder().feed(raw)[0])
    assert not msg.ok and msg.error == "Control ERROR 4: In use by PE"


def test_residual_kept_across_reads() -> None:
    d = FrameDecoder()
    assert d.feed(b"MassReading 1 2e-9\r\n\r") == []
    assert d.feed(b"\rMassRea") == [b"MassReading 1 2e-9\r\n"]
    assert d.residual == b"MassRea"


SYNTH = [(1, 10, 320), (1, 100, 3200), (12, 16, 160)]


def _chunkings(data: bytes):
    yield "single bytes", [data[i : i + 1] for i in range(len(data))]
    rng = random.Random(1)
    blocks, i = [], 0
    while i < len(data):
        n = rng.randint(1, 700)
        blocks.append(data[i : i + n])
        i += n
    yield "random blocks", blocks
    yield "one buffer", [data]


@pytest.mark.parametrize("first,last,count", SYNTH)
def test_synthetic_scans(fixtures: Path, first: int, last: int, count: int) -> None:
    label = f"synthetic-{first}-{last}"
    data = (fixtures / f"{label}.bin").read_bytes()
    with open(fixtures / f"{label}.csv") as f:
        ref = [
            (float(r["mass_amu"]), float(r["partial_pressure_mbar"]))
            for r in csv.DictReader(f)
        ]
    assert len(ref) == count
    results = []
    for _, chunks in _chunkings(data):
        asm = SweepAssembler("MKS104-J0123245")
        asm.arm(ScanSettings(first, last, 5, 32, 0, 0, 0), "DLSAnalog")
        dec, done = FrameDecoder(), []
        for c in chunks:
            for fr in dec.feed(c):
                m = parse_frame(fr)
                if m.name == "StartingScan":
                    asm.starting_scan(m.args)
                elif m.name == "StartingMeasurement":
                    asm.starting_measurement(m.args)
                elif m.name == "ZeroReading":
                    asm.zero_reading(m.args)
                elif m.name == "MassReading" and (s := asm.mass_reading(m.args)):
                    done.append(s)
        assert dec.residual == b""
        assert len(done) == 1 and done[0].complete, done[0].note if done else ""
        sweep = done[0]
        assert len(sweep.masses) == count
        assert sweep.zero == [(0.0, 0.0)]
        for (m, p), sm, raw in zip(ref, sweep.masses, sweep.raw, strict=True):
            # the wire prints mass with %g: 6 significant figures
            assert abs(sm - m) <= 0.5 * 10 ** (math.floor(math.log10(m)) - 5) + 1e-12
            # the synthetic fixtures were generated assuming a Pa wire value
            assert raw / 100 == pytest.approx(p, rel=1e-8)
        results.append((sweep.masses, sweep.raw))
    assert all(r == results[0] for r in results)
