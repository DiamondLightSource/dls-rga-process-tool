"""One acquisition worker per device.

The worker thread is the only user of its transport: operator actions are
queued to it and run one at a time, so commands are serialized. While a
command waits for its reply, unrelated notifications are dispatched. The GUI
reads ``snapshot()`` / ``sweeps()`` and drains the bounded ``updates`` queue.
"""

from __future__ import annotations

import logging
import queue
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any

from .model import (
    MeasurementSettings,
    PeakJumpSettings,
    Sweep,
    SweepAssembler,
    SweepState,
    TrendPoint,
)
from .protocol import (
    FrameDecoder,
    Greeting,
    Message,
    encode_command,
    is_reply,
    parse_detector_info,
    parse_filament,
    parse_frame,
    parse_greeting,
    parse_multiplier,
    parse_sensors,
)
from .transport import Transport

log = logging.getLogger(__name__)

APP_NAME = "dls-rga-process-tool"

ON_STATES = {"ON"}
FAIL_STATES = {"BAD-EMISSION"}


class Phase(Enum):
    """Where a session is in its life. Every change goes through `_enter`.

    DISCONNECTED -> OBSERVING        connected, greeting read, sensor selected
    OBSERVING    -> CONTROLLING      Control accepted
    CONTROLLING  -> SCANNING         scan defined and started
    SCANNING     -> CONTROLLING      stopped by operator, or stalled
    CONTROLLING  -> OBSERVING        Release
    any open     -> DISCONNECTED     connection lost or reconnecting
    DISCONNECTED or OBSERVING -> CLOSED   shutdown finished (terminal)

    CONTROLLING and SCANNING cannot go straight to CLOSED: shutdown has to
    stop, turn off the filament it turned on, and release first. If that
    fails the session stays where it is so the operator can see why.
    """

    DISCONNECTED = "disconnected"
    OBSERVING = "observing"
    CONTROLLING = "controlling"
    SCANNING = "scanning"
    CLOSED = "closed"


TRANSITIONS: dict[Phase, set[Phase]] = {
    Phase.DISCONNECTED: {Phase.OBSERVING, Phase.CLOSED},
    Phase.OBSERVING: {Phase.DISCONNECTED, Phase.CONTROLLING, Phase.CLOSED},
    Phase.CONTROLLING: {Phase.DISCONNECTED, Phase.OBSERVING, Phase.SCANNING},
    Phase.SCANNING: {Phase.DISCONNECTED, Phase.CONTROLLING},
    Phase.CLOSED: set(),
}
IN_CONTROL = {Phase.CONTROLLING, Phase.SCANNING}


class CommandError(Exception):
    """The sensor answered ERROR; the text is the sensor's own."""

    def __init__(self, msg: Message) -> None:
        super().__init__(msg.error)
        self.msg = msg


class SessionError(Exception):
    pass


@dataclass
class Timeouts:
    connect: float = 5.0
    reply: float = 5.0
    filament_on: float = 120.0
    filament_off: float = 30.0
    stall: float = 120.0  # no scan data for this long -> sweep incomplete


@dataclass
class DeviceState:
    """Everything the GUI shows about one device. Copied out under a lock."""

    endpoint: str = ""
    phase: str = Phase.DISCONNECTED.value
    connected: bool = False
    simulated: bool = False
    greeting: str = ""
    serial: str = ""
    name: str = ""
    sensor_state: str = "?"
    owner: str = ""
    in_control: bool = False
    max_mass: int = 200
    info: dict[str, str] = field(default_factory=lambda: {})
    filament: dict[str, str] = field(default_factory=lambda: {})
    multiplier: dict[str, str] = field(default_factory=lambda: {})
    detectors: list[str] = field(default_factory=lambda: [])
    num_egains: int = 1
    num_sources: int = 1
    source_names: list[str] = field(default_factory=lambda: [])
    scanning: bool = False
    applied: MeasurementSettings | None = None
    pending: MeasurementSettings | None = None
    busy: str = ""  # action in progress
    last_error: str = ""
    shutdown_result: str = ""


@dataclass
class Update:
    kind: str  # "state" | "sweep" | "log" | "error"
    text: str = ""
    sweep_id: int | None = None


class DeviceSession:
    def __init__(
        self,
        transport_factory: Callable[[], Transport],
        endpoint: str,
        serial: str | None = None,
        timeouts: Timeouts | None = None,
    ) -> None:
        self._factory = transport_factory
        self.timeouts = timeouts or Timeouts()
        self._want_serial = serial
        self._t: Transport | None = None
        self._dec = FrameDecoder()
        self._lock = threading.RLock()
        self._state = DeviceState(endpoint=endpoint)
        self._actions: queue.Queue[tuple[str, tuple[Any, ...]]] = queue.Queue()
        self.updates: queue.Queue[Update] = queue.Queue(maxsize=500)
        self._asm = SweepAssembler(serial or "?")
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._session_tag = secrets.token_hex(3).upper()
        self._meas_count = 0
        self._phase = Phase.DISCONNECTED
        # What this session must undo before it may close. Only meaningful
        # while in control; a new connection starts with neither.
        self._owned: list[str] = []  # measurement definitions we created
        self._enabled_filament = False  # we turned the filament on
        self._sweep_boundary = False
        self._last_data = time.monotonic()
        self._backlog: list[Message] = []

    # ------------------------------------------------------------ public API
    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run, daemon=True, name=f"rga-{self._state.endpoint}"
        )
        self._thread.start()

    def submit(self, action: str, *args: Any) -> None:
        """Queue an operator action (run in order on the worker thread)."""
        self._actions.put((action, args))

    def close(self, timeout: float = 60.0) -> None:
        """Safe shutdown (stop, filament off if we turned it on, release)."""
        self.submit("shutdown")
        if self._thread is not None:
            self._thread.join(timeout)

    def idle(self) -> bool:
        """No operator action queued or running."""
        return self._actions.empty() and not self.snapshot().busy

    def snapshot(self) -> DeviceState:
        with self._lock:
            return replace(
                self._state,
                info=dict(self._state.info),
                filament=dict(self._state.filament),
                multiplier=dict(self._state.multiplier),
                detectors=list(self._state.detectors),
                source_names=list(self._state.source_names),
            )

    def sweeps(self) -> list[Sweep]:
        with self._lock:
            return list(self._asm.sweeps)

    def trend(self, start: int = 0) -> list[TrendPoint]:
        """Completed peak jump readings from index ``start`` on."""
        with self._lock:
            return self._asm.trend[start:]

    def current_points(self, sweep: Sweep) -> tuple[list[float], list[float]]:
        """Copies of a (possibly still filling) sweep's masses and raw values."""
        with self._lock:
            n = min(len(sweep.masses), len(sweep.raw))
            return sweep.masses[:n], sweep.raw[:n]

    # --------------------------------------------------------- worker thread
    def _emit(self, kind: str, text: str = "", sweep_id: int | None = None) -> None:
        if kind in ("log", "error"):
            (log.warning if kind == "error" else log.info)("%s", text)
        try:
            self.updates.put_nowait(Update(kind, text, sweep_id))
        except queue.Full:
            # display updates are advisory; the GUI re-reads the full state
            pass

    def _set(self, **kw: Any) -> None:
        with self._lock:
            for k, v in kw.items():
                setattr(self._state, k, v)
        self._emit("state")

    def _enter(self, phase: Phase, **kw: Any) -> None:
        """Change phase (and any other state fields) in one step."""
        old = self._phase
        if phase is not old and phase not in TRANSITIONS[old]:
            raise SessionError(
                f"internal error: {old.value} -> {phase.value} is not allowed"
            )
        self._phase = phase
        if phase is Phase.DISCONNECTED:
            self._owned.clear()
            self._enabled_filament = False
        self._set(
            phase=phase.value,
            connected=phase in (Phase.OBSERVING, *IN_CONTROL),
            in_control=phase in IN_CONTROL,
            scanning=phase is Phase.SCANNING,
            **kw,
        )
        if phase is not old:
            log.info("%s: %s -> %s", self._state.endpoint, old.value, phase.value)

    @property
    def phase(self) -> Phase:
        return self._phase

    def _run(self) -> None:
        try:
            self._connect()
        except Exception as e:
            self._fail(f"connect: {e}")
        while not self._stop.is_set():
            try:
                action, args = self._actions.get(timeout=0.02)
            except queue.Empty:
                action, args = "", ()
            try:
                if action:
                    self._set(busy=action, last_error="")
                    getattr(self, f"_do_{action}")(*args)
                elif self._t is not None:
                    for msg in self._pump(0.05):
                        self._dispatch(msg)
                self._service_scan()
            except CommandError as e:
                self._set(last_error=str(e))
                self._emit("error", str(e))
            except (ConnectionError, OSError) as e:
                self._lost(str(e))
            except Exception as e:
                self._set(last_error=f"{type(e).__name__}: {e}")
                self._emit("error", f"{action or 'worker'}: {e}")
            finally:
                if action:
                    self._set(busy="")
        if self._t is not None:
            self._t.close()
            self._t = None

    def _drop_transport(self) -> None:
        if self._t is not None:
            self._t.close()
        self._t = None
        self._backlog = []

    def _fail(self, text: str) -> None:
        self._drop_transport()
        self._enter(Phase.DISCONNECTED, last_error=text, busy="")
        self._emit("error", text)

    def _lost(self, why: str) -> None:
        closed = self._asm.interrupt(f"connection lost: {why}")
        self._drop_transport()
        resid = self._dec.residual
        self._dec = FrameDecoder()
        self._enter(
            Phase.DISCONNECTED,
            last_error=f"connection lost: {why}"
            + (f" (discarded partial message {resid[:40]!r})" if resid else ""),
        )
        if closed:
            self._emit("sweep", sweep_id=closed.scan_id)
        self._emit(
            "error",
            f"connection lost: {why}; outcome of any write in "
            "progress is unknown - reconnect to re-read the device state",
        )

    # ---------------------------------------------------------- transport io
    def _send(self, *items: str | int | float) -> None:
        if self._t is None:
            raise ConnectionError("not connected")
        data = encode_command(*items)
        self._emit("log", "> " + data.decode().rstrip())
        self._t.send(data)

    def _pump(self, timeout: float) -> list[Message]:
        if self._backlog:
            msgs, self._backlog = self._backlog, []
            return msgs
        if self._t is None:
            raise ConnectionError("not connected")
        data = self._t.recv(timeout)
        msgs = [parse_frame(f) for f in self._dec.feed(data)] if data else []
        return msgs

    def _request(
        self,
        *items: str | int | float,
        timeout: float | None = None,
    ) -> Message:
        """Send one command; dispatch events until its reply. Raise on ERROR."""
        cmd = str(items[0])
        self._send(*items)
        deadline = time.monotonic() + (timeout or self.timeouts.reply)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"no reply to {cmd} within the deadline")
            msgs = self._pump(min(remaining, 0.1))
            for i, msg in enumerate(msgs):
                if is_reply(msg, cmd):
                    # anything after the reply in the same read is handled later
                    self._backlog = msgs[i + 1 :] + self._backlog
                    if not msg.ok:
                        raise CommandError(msg)
                    return msg
                self._dispatch(msg)

    def _wait_for(
        self,
        pred: Callable[[], bool],
        timeout: float,
        poll: Callable[[], None] | None = None,
        poll_every: float = 2.0,
    ) -> bool:
        deadline = time.monotonic() + timeout
        next_poll = time.monotonic() + poll_every
        while not pred():
            if time.monotonic() > deadline:
                return False
            for msg in self._pump(0.1):
                self._dispatch(msg)
            if poll and time.monotonic() >= next_poll:
                poll()
                next_poll = time.monotonic() + poll_every
        return True

    # ------------------------------------------------------------- dispatch
    def _dispatch(self, msg: Message) -> None:
        n = msg.name
        if n == "MassReading":
            self._last_data = time.monotonic()
            with self._lock:
                done = self._asm.mass_reading(msg.args)
            if done is not None:
                self._sweep_boundary = True
                self._emit("sweep", sweep_id=done.scan_id)
        elif n == "StartingScan":
            self._last_data = time.monotonic()
            with self._lock:
                closed = self._asm.starting_scan(msg.args)
                cur = self._asm.current
            if closed:
                self._emit("sweep", sweep_id=closed.scan_id)
            if cur:
                self._emit("sweep", sweep_id=cur.scan_id)
        elif n == "StartingMeasurement":
            with self._lock:
                self._asm.starting_measurement(msg.args)
        elif n == "ZeroReading":
            with self._lock:
                self._asm.zero_reading(msg.args)
        elif n == "FilamentStatus":
            with self._lock:
                self._state.filament.update(parse_filament(msg))
            self._emit("state")
        elif n in ("MultiplierStatus", "MutliplierStatus"):
            with self._lock:
                self._state.multiplier.update(parse_multiplier(msg))
            self._emit("state")
        elif n == "FilamentTimeRemaining":
            with self._lock:
                self._state.filament["OnTimeRemaining"] = (msg.args or ["?"])[0]
        elif msg.status is not None:
            self._emit("log", f"unexpected reply {n} {msg.status}")
        else:
            self._emit("log", f"event {n} {' '.join(msg.args)}")

    # ------------------------------------------------------------- reading
    def _connect(self) -> None:
        """New connection in observation mode; DISCONNECTED again if it fails."""
        self._drop_transport()
        self._enter(Phase.DISCONNECTED)
        try:
            self._open()
        except BaseException:
            self._drop_transport()
            raise
        self._enter(Phase.OBSERVING, busy="")
        self._emit("log", f"connected to {self._state.serial} (observing)")

    def _open(self) -> None:
        self._dec = FrameDecoder()
        t = self._factory()
        self._set(simulated=t.simulated, busy="connect")
        t.connect(self.timeouts.connect)
        self._t = t
        greet: Greeting | None = None
        deadline = time.monotonic() + self.timeouts.reply
        while greet is None:
            if time.monotonic() > deadline:
                raise TimeoutError("no MKSRGA greeting")
            for msg in self._pump(0.1):
                if msg.name == "MKSRGA":
                    greet = parse_greeting(msg)
        if not greet.compatible:
            raise SessionError(f"sensor needs protocol >= {greet.min_compat}")
        self._set(
            greeting=(f"{greet.kind} protocol {'.'.join(map(str, greet.revision))}"),
        )
        sensors = parse_sensors(self._request("Sensors"))
        serial = self._want_serial or (sensors[0].serial if sensors else "")
        if not serial:
            raise SessionError("no sensors behind this endpoint")
        self._request("Select", serial)
        self._asm.serial = serial
        self._asm.simulated = t.simulated
        self._set(serial=serial)
        self._read_all()
        self._read_source_names()

    def _read_source_names(self) -> None:
        names: list[str] = []
        try:
            for i in range(self._state.num_sources):
                names.append(self._request("SourceInfo", i).fields().get("Name", ""))
        except CommandError as e:
            self._emit("log", f"SourceInfo unavailable: {e}")
        self._set(source_names=names)

    def _read_all(self) -> None:
        info = self._request("Info").fields()
        state = info.get("State", "?")
        owner = (
            ""
            if info.get("UserApplication", "N/A") == "N/A"
            else (
                f"{info['UserApplication']} {info.get('UserVersion', '')} "
                f"@ {info.get('UserAddress', '')}"
            )
        )
        self._set(
            info=info,
            name=info.get("Name", ""),
            sensor_state=state,
            owner=owner,
            max_mass=int(info.get("MaxMass", "200")),
            num_egains=int(info.get("NumEGains", "1")),
            num_sources=int(info.get("NumSourceSettings", "1")),
        )
        self._read_filament()
        self._read_multiplier()
        try:
            det = parse_detector_info(self._request("DetectorInfo", 0))
            names = [d.name for d in det]
            if info.get("DetectorType", "0") == "0":
                names = names[:1]
            self._set(detectors=names)
        except CommandError as e:
            self._emit("log", f"DetectorInfo unavailable: {e}")
            self._set(detectors=["Faraday"])

    def _read_filament(self) -> None:
        f = parse_filament(self._request("FilamentInfo"))
        with self._lock:
            self._state.filament = f
        self._emit("state")

    def _read_multiplier(self) -> None:
        m = parse_multiplier(self._request("MultiplierInfo"))
        with self._lock:
            self._state.multiplier = m
        self._emit("state")

    def _do_connect(self) -> None:
        """(Re)connect in observation mode; never replays earlier writes."""
        self._enabled_filament = False
        self._owned.clear()
        self._connect()

    def _do_refresh(self) -> None:
        self._read_all()

    # ------------------------------------------------------------- control
    def _require_connected(self) -> None:
        if self._t is None:
            raise SessionError("not connected")

    def _ensure_control(self) -> None:
        self._require_connected()
        if self._phase in IN_CONTROL:
            return
        try:
            self._request("Control", APP_NAME, _version())
        except CommandError:
            self._read_all()  # show who owns it
            raise
        self._enter(Phase.CONTROLLING, owner="this application", sensor_state="InUse")
        self._emit("log", "acquired control")

    def _filament_state(self) -> str:
        with self._lock:
            return self._state.filament.get("SummaryState", "?")

    def _do_filament_on(self, number: int | None = None) -> None:
        self._ensure_control()
        cur = self._state.filament.get("ActiveFilament")
        if number is not None and str(number) != cur:
            self._request("FilamentSelect", number)
        self._request("FilamentControl", "On")
        self._enabled_filament = True

        def settled() -> bool:
            s = self._filament_state()
            trip = self._state.filament.get("Trip", "None")
            return s in ON_STATES or s in FAIL_STATES or trip not in ("None", "")

        self._emit("log", "filament warming up")
        ok = self._wait_for(
            settled, self.timeouts.filament_on, poll=self._read_filament
        )
        s = self._filament_state()
        trip = self._state.filament.get("Trip", "None")
        if not ok:
            raise SessionError(
                f"filament did not reach ON within "
                f"{self.timeouts.filament_on:.0f} s (state {s})"
            )
        if s not in ON_STATES:
            raise SessionError(f"filament failed: state {s}, trip {trip}")
        self._read_multiplier()
        self._emit("log", "filament ON")

    def _do_filament_off(self) -> None:
        self._require_connected()
        if self._phase is Phase.SCANNING:
            self._do_stop()
        self._ensure_control()
        self._request("FilamentControl", "Off")
        ok = self._wait_for(
            lambda: self._filament_state() == "OFF",
            self.timeouts.filament_off,
            poll=self._read_filament,
        )
        if not ok:
            raise SessionError(
                f"filament not confirmed OFF (state {self._filament_state()})"
            )
        self._enabled_filament = False
        self._read_multiplier()
        self._emit("log", "filament OFF")

    def _do_release(self) -> None:
        self._require_connected()
        if self._phase not in IN_CONTROL:
            return
        if self._phase is Phase.SCANNING:
            self._do_stop()
        self._remove_owned()
        self._request("Release")
        self._enter(Phase.OBSERVING)
        self._read_all()
        self._emit("log", "released control")

    def _do_shutdown(self) -> None:
        msgs: list[str] = []
        try:
            if self._phase in IN_CONTROL:
                if self._phase is Phase.SCANNING:
                    self._do_stop()
                if self._enabled_filament:
                    self._do_filament_off()
                    msgs.append("filament confirmed OFF")
                self._do_release()
                msgs.append("released")
        except Exception as e:
            msgs.append(f"SHUTDOWN FAILED: {e}")
            self._set(shutdown_result="; ".join(msgs), last_error=str(e))
            self._emit("error", f"shutdown failed: {e}")
            return  # keep the worker alive so the failure stays visible
        self._enter(Phase.CLOSED, shutdown_result="; ".join(msgs) or "nothing to undo")
        self._stop.set()

    def _do_disconnect(self) -> None:
        self._do_shutdown()

    # ---------------------------------------------------------------- scans
    def _new_name(self) -> str:
        self._meas_count += 1
        return f"DLS{self._session_tag}A{self._meas_count}"

    def _remove_owned(self) -> None:
        while self._owned:
            name = self._owned[-1]
            self._request("MeasurementRemove", name)
            self._owned.pop()

    def _check_detector(self, s: MeasurementSettings) -> None:
        if s.detector == 0:
            return
        self._read_multiplier()
        m = self._state.multiplier
        locks = [
            k
            for k in ("LockedByFilament", "LockedByRVC", "LockedBySoftware")
            if m.get(k) == "Yes"
        ]
        if m.get("HardwareTripped") == "Yes":
            locks.append("HardwareTripped")
        if locks:
            raise SessionError(
                f"multiplier detector {s.detector_name} is "
                f"inhibited ({', '.join(locks)}); use Faraday or "
                "turn the filament on"
            )

    def _build_and_start(self, s: MeasurementSettings) -> None:
        s.validate(self._state.max_mass)
        if s.egain >= self._state.num_egains:
            raise SessionError(
                f"eGain index {s.egain} not available "
                f"({self._state.num_egains} reported)"
            )
        if s.source >= self._state.num_sources:
            raise SessionError(
                f"source settings {s.source} not available "
                f"({self._state.num_sources} reported)"
            )
        if s.detector >= max(1, len(self._state.detectors)):
            raise SessionError(f"detector {s.detector_name} not fitted")
        self._check_detector(s)
        self._remove_owned()
        name = self._new_name()
        ack = self._request(*s.add_args(name)).fields()
        self._owned.append(name)
        if isinstance(s, PeakJumpSettings):
            # AddPeakJump leaves the new measurement selected
            for m in s.masses:
                self._request("MeasurementAddMass", m)
        want = s.ack_fields()
        bad = {
            k: (v, ack.get(k)) for k, v in want.items() if k in ack and str(v) != ack[k]
        }
        if bad:
            raise SessionError(f"device applied different parameters: {bad}")
        with self._lock:
            self._asm.arm(s, name)
        self._request("ScanAdd", name)
        self._last_data = time.monotonic()
        self._request("ScanStart", 1)
        self._enter(Phase.SCANNING, applied=s, pending=None)
        what = (
            f"peak jump on masses {', '.join(map(str, s.masses))}"
            if isinstance(s, PeakJumpSettings)
            else f"scanning {s.first_mass}-{s.last_mass} amu"
        )
        self._emit("log", f"{what}, {s.detector_name}, accuracy {s.accuracy}")

    def _do_start(self, settings: MeasurementSettings) -> None:
        self._require_connected()
        if self._phase is Phase.SCANNING:
            self._do_apply(settings, False)
            return
        if self._filament_state() not in ON_STATES:
            raise SessionError("filament is not ON - turn it on first")
        self._ensure_control()
        self._build_and_start(settings)

    def _do_stop(self) -> None:
        self._require_connected()
        if self._phase not in IN_CONTROL:
            return
        self._enter(Phase.CONTROLLING)
        try:
            self._request("ScanStop")
        finally:
            with self._lock:
                closed = self._asm.interrupt("stopped by operator")
            if closed:
                self._emit("sweep", sweep_id=closed.scan_id)
        # drain anything already in flight, then forget our definitions
        self._wait_for(lambda: False, 0.2)
        self._remove_owned()

    def _do_apply(self, settings: MeasurementSettings, interrupt: bool) -> None:
        """Change settings. Applied at the next sweep boundary, or now."""
        settings.validate(self._state.max_mass)
        if self._phase is not Phase.SCANNING:
            self._set(pending=None, applied=settings)
            return
        self._set(pending=settings)
        if interrupt:
            self._request("ScanStop")
            with self._lock:
                closed = self._asm.interrupt("interrupted by settings change")
            if closed:
                self._emit("sweep", sweep_id=closed.scan_id)
            self._wait_for(lambda: False, 0.2)
            self._build_and_start(settings)

    def _service_scan(self) -> None:
        """Retrigger at a sweep boundary (or rebuild with pending settings)."""
        if self._phase is not Phase.SCANNING:
            return
        if self._sweep_boundary:
            self._sweep_boundary = False
            pending = self._state.pending
            if pending is not None and pending != self._state.applied:
                self._request("ScanStop")
                self._build_and_start(pending)
            else:
                self._set(pending=None)
                self._last_data = time.monotonic()
                self._request("ScanResume", 1)
        elif time.monotonic() - self._last_data > self.timeouts.stall:
            with self._lock:
                closed = self._asm.interrupt(f"no data for {self.timeouts.stall:.0f} s")
            if closed:
                self._emit("sweep", sweep_id=closed.scan_id)
            self._enter(Phase.CONTROLLING)
            self._emit(
                "error",
                "scan stalled; acquisition stopped - check the device and start again",
            )
            self._request("ScanStop")


def _version() -> str:
    from . import __version__

    return __version__[:60]


def completed(sweeps: list[Sweep]) -> list[Sweep]:
    return [s for s in sweeps if s.state is SweepState.COMPLETE]


def easyview_source(names: list[str]) -> int | None:
    """Index of the factory "EasyView" source settings set, if the RGA has one."""
    for i, n in enumerate(names):
        if n.strip().lower() == "easyview":
            return i
    return None


def xtrip_text(fl: dict[str, str]) -> str:
    """External trip (X-trip) interlock state from FilamentInfo."""
    enable = fl.get("ExternalTripEnable")
    if enable is None:
        return "?"
    if enable != "Yes":
        return "DISABLED"
    mode, state = fl.get("ExternalTripMode", "?"), fl.get("ExternalTripState", "?")
    return f"enabled ({mode}, {state})"
