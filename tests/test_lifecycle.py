"""Session phases, failure transitions, and recordings of real traffic."""

import time
from collections.abc import Callable
from pathlib import Path

import pytest

from dls_rga_process_tool.model import ScanSettings, SweepState
from dls_rga_process_tool.replay import sweeps_from_recording
from dls_rga_process_tool.session import (
    IN_CONTROL,
    TRANSITIONS,
    DeviceSession,
    Phase,
    Timeouts,
)
from dls_rga_process_tool.sim import SimulatedRga
from dls_rga_process_tool.transport import (
    RECEIVED,
    SENT,
    RecordingTransport,
    read_recording,
)

SMALL = ScanSettings(first_mass=1, last_mass=10)
RECORDINGS = sorted((Path(__file__).parent / "fixtures" / "recordings").glob("*.rec"))


def wait(cond: Callable[[], bool], timeout: float = 10.0) -> None:
    end = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.01)


def make(sim: SimulatedRga, **kw: float) -> DeviceSession:
    s = DeviceSession(lambda: sim, "sim:10014", "MKS104-J0123245", Timeouts(**kw))
    s.start()
    wait(lambda: s.phase is Phase.OBSERVING and s.idle())
    return s


def run(s: DeviceSession, *action: object) -> None:
    s.submit(*action)  # type: ignore[arg-type]
    wait(s.idle)


def test_transition_table() -> None:
    assert set(TRANSITIONS) == set(Phase)
    assert TRANSITIONS[Phase.CLOSED] == set()
    for p in IN_CONTROL:  # must stop, filament off and release before closing
        assert Phase.CLOSED not in TRANSITIONS[p]
        assert Phase.DISCONNECTED in TRANSITIONS[p]


def test_normal_lifecycle_and_state_flags_follow_phase() -> None:
    sim = SimulatedRga(points_per_second=20000, warmup_s=0.1)
    s = make(sim)
    seen = [s.phase]
    for action in (("filament_on",), ("start", SMALL), ("stop",), ("release",)):
        run(s, *action)
        st = s.snapshot()
        assert not st.last_error, st.last_error
        seen.append(s.phase)
        assert st.phase == s.phase.value
        assert st.in_control == (s.phase in IN_CONTROL)
        assert st.scanning == (s.phase is Phase.SCANNING)
    assert seen == [
        Phase.OBSERVING,
        Phase.CONTROLLING,
        Phase.SCANNING,
        Phase.CONTROLLING,
        Phase.OBSERVING,
    ]
    s.close()
    assert s.phase is Phase.CLOSED


def test_control_refused_stays_observing() -> None:
    s = make(SimulatedRga(busy_owner="Process Eye Professional"))
    run(s, "filament_on")
    assert s.phase is Phase.OBSERVING
    s.close()
    assert s.snapshot().shutdown_result == "nothing to undo"


def test_lost_while_scanning_then_reconnect_observes_and_closes_cleanly() -> None:
    sim = SimulatedRga(points_per_second=5000, warmup_s=0.1)
    s = make(sim)
    run(s, "filament_on")
    run(s, "start", SMALL)
    sim.drop_after = 50
    wait(lambda: s.phase is Phase.DISCONNECTED)
    assert not s.snapshot().connected and not s.snapshot().in_control
    run(s, "start", SMALL)  # refused: nothing is sent while disconnected
    assert "not connected" in s.snapshot().last_error
    run(s, "connect")
    assert s.phase is Phase.OBSERVING
    s.close()
    # the filament this session turned on belonged to the lost connection
    assert s.snapshot().shutdown_result == "nothing to undo"


def test_stall_returns_to_controlling_and_can_start_again() -> None:
    sim = SimulatedRga(points_per_second=2000, warmup_s=0.1)
    s = make(sim, stall=0.5)
    run(s, "filament_on")
    run(s, "start", SMALL)
    sim.points_per_second = 1e-6
    wait(lambda: s.phase is Phase.CONTROLLING)
    sim.points_per_second = 20000
    run(s, "start", SMALL)
    assert s.phase is Phase.SCANNING
    s.close()


def test_failed_shutdown_keeps_control_until_retried() -> None:
    sim = SimulatedRga(warmup_s=0.1, inject={"Release": 9})
    s = make(sim)
    run(s, "filament_on")
    run(s, "shutdown")
    st = s.snapshot()
    assert "SHUTDOWN FAILED" in st.shutdown_result
    assert "filament confirmed OFF" in st.shutdown_result
    assert s.phase is Phase.CONTROLLING  # not CLOSED: the operator must see this
    s.close()  # the injected error was one-shot, so this time it releases
    assert s.phase is Phase.CLOSED and sim.owner is None


def test_connect_failure_is_disconnected() -> None:
    class Refused(SimulatedRga):
        def connect(self, timeout: float) -> None:
            raise ConnectionRefusedError("refused")

    s = DeviceSession(lambda: Refused(), "x:1", None, Timeouts())
    s.start()
    wait(lambda: bool(s.snapshot().last_error))
    assert s.phase is Phase.DISCONNECTED and not s.snapshot().busy
    s.close()
    assert s.phase is Phase.CLOSED


def test_recording_round_trip(tmp_path: Path) -> None:
    rec = tmp_path / "sim.rec"
    sim = SimulatedRga(points_per_second=20000, warmup_s=0.1)
    s = DeviceSession(
        lambda: RecordingTransport(sim, str(rec)), "sim", "MKS104-J0123245"
    )
    s.start()
    wait(lambda: s.phase is Phase.OBSERVING and s.idle())
    run(s, "filament_on")
    s.submit("start", SMALL)
    wait(lambda: sum(x.complete for x in s.sweeps()) >= 2)
    s.close()
    records = read_recording(rec.read_bytes())
    assert records[0][0] == RECEIVED  # the greeting comes first
    assert any(d == SENT and b.startswith(b"AddAnalog") for d, b in records)
    live = [x for x in s.sweeps() if x.complete]
    again = [x for x in sweeps_from_recording(rec.read_bytes()) if x.complete]
    assert [(x.masses, x.raw) for x in again] == [(x.masses, x.raw) for x in live]


def test_truncated_recording_rejected() -> None:
    with pytest.raises(ValueError, match="truncated"):
        read_recording(b"<\x00\x00\x00\x09abc")


@pytest.mark.parametrize("path", RECORDINGS, ids=[p.name for p in RECORDINGS])
def test_real_recording(path: Path) -> None:
    """Every sweep the RGA finished is a complete grid; only the last may not be."""
    sweeps = sweeps_from_recording(path.read_bytes())
    assert sweeps, "no sweeps in the recording"
    for sw in sweeps[:-1]:
        assert sw.state is SweepState.COMPLETE, (sw.scan_id, sw.note)
    for sw in sweeps:
        if sw.complete:
            assert len(sw.masses) == sw.settings.expected_points
