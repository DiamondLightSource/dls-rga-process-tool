import time
from collections.abc import Callable
from pathlib import Path

import pytest

from dls_rga_process_tool.export import ExportError, read_csv, write_csv
from dls_rga_process_tool.model import ScanSettings, SweepState
from dls_rga_process_tool.probe import probe
from dls_rga_process_tool.session import DeviceSession, Timeouts, completed
from dls_rga_process_tool.sim import SimulatedRga

SMALL = ScanSettings(
    first_mass=1, last_mass=10, accuracy=5, points_per_peak=32, egain=0, detector=3
)


def wait(cond: Callable[[], bool], timeout: float = 10.0) -> None:
    end = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.01)


def idle(s: DeviceSession) -> bool:
    return s.idle()


def make(sim: SimulatedRga, **kw: float) -> DeviceSession:
    s = DeviceSession(lambda: sim, "sim:10014", "MKS104-J0123245", Timeouts(**kw))
    s.start()
    wait(lambda: s.snapshot().connected and idle(s))
    return s


def test_observe_only_on_connect() -> None:
    sim = SimulatedRga()
    s = make(sim)
    st = s.snapshot()
    assert st.serial == "MKS104-J0123245" and st.simulated
    assert st.filament["SummaryState"] == "OFF"
    assert st.detectors == ["Faraday", "Mult1", "Mult2", "Mult3"]
    assert not st.in_control and sim.owner is None
    assert not any(c.split()[0] in ("Control", "FilamentControl") for c in sim.sent)
    s.close()


def test_full_workflow_two_scans_and_export(tmp_path: Path) -> None:
    sim = SimulatedRga(points_per_second=20000, warmup_s=0.2)
    s = make(sim)
    s.submit("start", SMALL)  # refused: filament off
    wait(lambda: idle(s))
    assert "filament is not ON" in s.snapshot().last_error
    assert sim.owner is None  # no write was made

    s.submit("filament_on", 1)
    wait(lambda: idle(s))
    st = s.snapshot()
    assert st.in_control and st.filament["SummaryState"] == "ON", st.last_error
    s.submit("start", SMALL)
    wait(lambda: len(completed(s.sweeps())) >= 2)
    a, b = completed(s.sweeps())[:2]
    assert (a.scan_id, b.scan_id) == (1, 2)
    assert len(a.masses) == SMALL.expected_points == 320
    assert a.masses[0] == 0.5 and a.simulated

    # settings change queued for the next sweep boundary
    big = ScanSettings(first_mass=12, last_mass=16, detector=0)
    s.submit("apply", big, False)
    wait(lambda: any(x.settings == big and x.complete for x in s.sweeps()))
    sw = [x for x in s.sweeps() if x.settings == big and x.complete][0]
    assert len(sw.masses) == 160 and sw.masses[0] == 11.5
    for x in s.sweeps():  # a sweep never mixes configurations
        n = len(x.masses)
        assert all(
            x.settings.grid_index(m) < x.settings.expected_points for m in x.masses
        ), n

    out = tmp_path / "a.csv"
    assert write_csv(a, out) == 320
    rows = read_csv(out)
    assert {r["scan_id"] for r in rows} == {"1"}
    assert [float(r["raw_reading"]) for r in rows] == a.raw
    assert float(rows[5]["partial_pressure_mbar"]) == a.raw[5] / 100  # wire is Pa
    assert rows[0]["detector"] == "Mult3"

    s.close()
    assert sim.filament == "OFF" and sim.owner is None
    assert s.snapshot().shutdown_result == "filament confirmed OFF; released"
    assert sim.sent.index("Release") > sim.sent.index("FilamentControl Off")


def test_range_change_interrupting_marks_partial() -> None:
    sim = SimulatedRga(points_per_second=2000, warmup_s=0.1)
    s = make(sim)
    s.submit("filament_on")
    s.submit("start", ScanSettings(1, 100, detector=0))
    wait(lambda: any(len(x.masses) > 50 for x in s.sweeps()))
    s.submit("apply", SMALL, True)
    sim.points_per_second = 50000
    wait(lambda: any(x.settings == SMALL and x.complete for x in s.sweeps()))
    first = s.sweeps()[0]
    assert first.state is SweepState.PARTIAL
    assert "interrupted" in first.note
    with pytest.raises(ExportError):
        write_csv(first, "/nonexistent/x.csv")
    s.close()


def test_busy_owner_refuses_control() -> None:
    sim = SimulatedRga(busy_owner="Process Eye Professional")
    s = make(sim)
    st = s.snapshot()
    assert st.sensor_state == "InUse" and "Process Eye" in st.owner
    s.submit("filament_on")
    wait(lambda: idle(s))
    st = s.snapshot()
    assert "Control ERROR 4" in st.last_error and not st.in_control
    assert "FilamentControl On" not in sim.sent  # no dependent write after error
    s.close()


def test_error_interleaved_with_event() -> None:
    sim = SimulatedRga(warmup_s=0.1, inject={"FilamentControl": 9})
    s = make(sim)
    s.submit("filament_on")
    wait(lambda: idle(s))
    st = s.snapshot()
    assert st.last_error == "FilamentControl ERROR 9: Simulated failure"
    assert st.connected  # the event before the reply was dispatched, not fatal
    s.close()


def test_partial_frame_at_disconnect() -> None:
    sim = SimulatedRga(points_per_second=5000, warmup_s=0.1)
    s = make(sim)
    s.submit("filament_on")
    s.submit("start", SMALL)
    wait(lambda: s.snapshot().scanning)
    sim.drop_after = 100
    wait(lambda: not s.snapshot().connected)
    st = s.snapshot()
    assert "connection lost" in st.last_error and "partial message" in st.last_error
    (sw,) = s.sweeps()
    assert sw.state is SweepState.PARTIAL and 0 < len(sw.masses) < 320
    # reconnect is observation only
    sim_sent = len(sim.sent)
    s.submit("connect")
    wait(lambda: s.snapshot().connected and idle(s))
    assert not s.snapshot().in_control
    assert not any(
        c.startswith(("Control ", "FilamentControl", "FilamentSelect", "Scan", "Add"))
        for c in sim.sent[sim_sent:]
    )
    s.close()


def test_stall_marks_incomplete() -> None:
    sim = SimulatedRga(points_per_second=2000, warmup_s=0.1)
    s = make(sim, stall=0.5)
    s.submit("filament_on")
    s.submit("start", SMALL)
    wait(lambda: s.snapshot().scanning)
    sim.points_per_second = 1e-6
    wait(lambda: not s.snapshot().scanning)
    assert s.sweeps()[0].state is SweepState.PARTIAL
    s.close()


def test_invalid_range_rejected() -> None:
    s = make(SimulatedRga(warmup_s=0.1))
    s.submit("filament_on")
    s.submit("start", ScanSettings(50, 10))
    wait(lambda: idle(s))
    assert "1 <= first <= last <= 200" in s.snapshot().last_error
    s.submit("start", ScanSettings(1, 201))
    wait(lambda: idle(s))
    assert "<= 200" in s.snapshot().last_error
    s.close()


def test_probe() -> None:
    (r,) = probe(SimulatedRga(), "sim")
    assert r.available and r.serial == "MKS104-J0123245" and r.max_mass == 200
    (r,) = probe(SimulatedRga(busy_owner="PE"), "sim")
    assert r.state == "InUse" and "PE" in r.owner


def test_read_sources_and_source_option(tmp_path: Path) -> None:
    from dls_rga_process_tool.probe import read_sources

    sets = read_sources(SimulatedRga())
    assert [s.index for s in sets] == list(range(6))
    assert sets[5].fields["SourceIndex"] == "5"
    assert [d.name for d in sets[5].detectors] == ["Faraday", "Mult1", "Mult2", "Mult3"]

    sim = SimulatedRga(points_per_second=50000, warmup_s=0.1)
    s = make(sim)
    s.submit("filament_on")
    s.submit("start", ScanSettings(1, 2, source=6))
    wait(lambda: idle(s))
    assert "source settings 6 not available" in s.snapshot().last_error
    s.submit("start", ScanSettings(1, 2, source=5, detector=0))
    wait(lambda: any(x.complete for x in s.sweeps()))
    assert any(
        c.startswith("AddAnalog") and c.endswith(" 1 2 32 5 0 5 0") for c in sim.sent
    )
    sw = next(x for x in s.sweeps() if x.complete)
    write_csv(sw, tmp_path / "s.csv")
    assert read_csv(tmp_path / "s.csv")[0]["source_index"] == "5"
    s.close()


def test_easyview_source_found_at_connect() -> None:
    from dls_rga_process_tool.session import easyview_source

    s = make(SimulatedRga())
    names = s.snapshot().source_names
    assert len(names) == 6 and names[5] == "EasyView"
    assert easyview_source(names) == 5
    assert easyview_source(["Standard Electron Energy"]) is None
    s.close()


def test_xtrip_text() -> None:
    from dls_rga_process_tool.session import xtrip_text

    assert xtrip_text({"ExternalTripEnable": "No"}) == "DISABLED"
    assert xtrip_text({}) == "?"
    assert "enabled" in xtrip_text(
        {"ExternalTripEnable": "Yes", "ExternalTripMode": "Trip"}
    )


def test_peak_jump_trend_and_leak() -> None:
    from dls_rga_process_tool.model import PeakJumpSettings

    sim = SimulatedRga(points_per_second=20000, warmup_s=0.2)
    s = make(sim)
    s.submit("filament_on", 1)
    wait(lambda: idle(s))
    jump = PeakJumpSettings(masses=(44, 2, 18, 28), detector=0)
    s.submit("start", jump)
    wait(lambda: len(s.trend()) >= 3)
    assert any(c.startswith("AddPeakJump") for c in sim.sent)
    assert [c for c in sim.sent if c.startswith("MeasurementAddMass")][:4] == [
        "MeasurementAddMass 2",
        "MeasurementAddMass 18",
        "MeasurementAddMass 28",
        "MeasurementAddMass 44",
    ]
    p = s.trend()[0]
    assert p.masses == (2, 18, 28, 44)
    assert p.mbar[3] == pytest.approx(1.5e-9 / 100, rel=0.2)
    assert s.sweeps() == []  # peak jump sweeps go to the trend, not the list
    n = len(s.trend())
    assert s.trend(n) == []

    # leak check: one mass, apply at next sweep switches measurement
    sim.leak = 1e-6
    s.submit("apply", PeakJumpSettings(masses=(4,), detector=0), False)
    wait(lambda: any(t.masses == (4,) for t in s.trend()))
    last = s.trend()[-1]
    assert last.masses == (4,) and last.mbar[0] > 1e-9
    s.close()
    assert sim.owner is None and sim.filament == "OFF"
