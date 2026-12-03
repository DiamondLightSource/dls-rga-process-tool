"""Qt GUI: device list, filament/control, the three measurement modes, export."""

from __future__ import annotations

import queue
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pyqtgraph as pg
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QCloseEvent, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .export import ExportError, default_name, read_csv, write_csv
from .model import (
    MeasurementSettings,
    PeakJumpSettings,
    ScanSettings,
    Sweep,
    SweepState,
    wire_to_mbar,
)
from .probe import ProbeResult, probe
from .scanform import PeakJumpForm, ScanSettingsForm
from .session import DeviceSession, DeviceState, easyview_source, xtrip_text
from .sim import SimulatedRga
from .spectrum import DisplayScale, SpectrumPlot
from .store import Device, Store
from .transport import DEFAULT_PORT, TcpTransport, Transport
from .trendview import LeakView, TrendPlot

SIM_HOST = "simulated"
# mode key -> (button / banner name, banner colour). The colour is the whole
# banner background, so the mode can be read from across the room.
MODES = {
    "analog": ("Analogue scan", "#1f4e9c"),
    "trend": ("Trend", "#1b7a3a"),
    "leak": ("Leak check", "#b84c00"),
}
STATE_COLOURS = {"Ready": "#c8f0c8", "InUse": "#ffe0a0", "offline": "#f0c0c0"}


def make_transport_factory(dev: Device) -> Callable[[], Transport]:
    if dev.host == SIM_HOST:
        sim = SimulatedRga(points_per_second=400.0, warmup_s=3.0)
        return lambda: sim
    return lambda: TcpTransport(dev.host, dev.port)


class MainWindow(QMainWindow):
    def __init__(self, store: Store, demo: bool = False) -> None:
        super().__init__()
        self.store, self.demo = store, demo
        self.devices = store.devices()
        if demo:
            self.devices = [
                Device("SIMULATED Oven 2 RGA", SIM_HOST, 0, "MKS104-J0123245")
            ]
        self.probe_results: dict[str, ProbeResult] = {}
        self._probe_q: queue.Queue[list[ProbeResult]] = queue.Queue()
        self.session: DeviceSession | None = None
        self.device: Device | None = None
        self.follow_latest = True
        self._shown: tuple[int, int] | None = None  # (sweep id, points drawn)
        self._source_defaulted = False
        self.mode = "analog"
        self._trend_n = 0  # trend points already taken from the session
        self.setWindowTitle("RGA analogue scan" + (" - SIMULATED" if demo else ""))
        self._build()
        self._fill_devices()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._poll)
        self.timer.start(150)
        self.resize(1800, 1050)

    # ------------------------------------------------------------------ UI
    def _build(self) -> None:
        # controls go in three columns under the plot
        c1, c2, c3 = QVBoxLayout(), QVBoxLayout(), QVBoxLayout()
        banner = QLabel("SIMULATED DEVICE - demo data, not a real RGA")
        banner.setStyleSheet("background:#ffd27f;font-weight:bold;padding:4px")

        # 1. device selection
        g = QGroupBox("1. Device")
        v = QVBoxLayout(g)
        self.filter = QLineEdit(placeholderText="filter by alias, serial or address")
        self.filter.textChanged.connect(self._fill_devices)
        v.addWidget(self.filter)
        self.dev_table = QTableWidget(0, 5)
        self.dev_table.setHorizontalHeaderLabels(
            ["Alias", "Serial", "Address", "State", "Owner"]
        )
        self.dev_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.dev_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.dev_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.dev_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.ResizeToContents
        )
        self.dev_table.horizontalHeader().setStretchLastSection(True)
        self.dev_table.setMinimumHeight(140)
        v.addWidget(self.dev_table)
        h = QHBoxLayout()
        for text, fn in [
            ("Add endpoint…", self._add_endpoint),
            ("Refresh", self.refresh_devices),
            ("Connect", self.connect_device),
            ("Disconnect", self._disconnect),
        ]:
            b = QPushButton(text)
            b.clicked.connect(fn)
            h.addWidget(b)
        v.addLayout(h)
        c1.addWidget(g)

        # 2. head status and filament
        g = QGroupBox("2. Head, control and filament")
        f = QFormLayout(g)
        self.lbl_conn = QLabel("not connected")
        self.lbl_owner = QLabel("-")
        self.lbl_fil = QLabel("-")
        self.lbl_mult = QLabel("-")
        self.lbl_conn.setWordWrap(True)
        f.addRow("Connection", self.lbl_conn)
        f.addRow("State / owner", self.lbl_owner)
        f.addRow("Filament", self.lbl_fil)
        f.addRow("Multiplier", self.lbl_mult)
        h = QHBoxLayout()
        self.fil_num = QSpinBox(minimum=1, maximum=2)
        h.addWidget(QLabel("Filament"))
        h.addWidget(self.fil_num)
        self.btn_fil_on = QPushButton("Filament ON")
        self.btn_fil_off = QPushButton("Filament OFF")
        self.btn_release = QPushButton("Release control")
        self.btn_fil_on.clicked.connect(self.filament_on)
        self.btn_fil_off.clicked.connect(lambda: self._submit("filament_off"))
        self.btn_release.clicked.connect(lambda: self._submit("release"))
        for b in (self.btn_fil_on, self.btn_fil_off, self.btn_release):
            h.addWidget(b)
        f.addRow(h)
        c1.addWidget(g)
        c1.addStretch()

        # 3-5. measurement settings, one form per mode
        g = self.settings_box = QGroupBox()
        gv = QVBoxLayout(g)
        self.form_stack = QStackedWidget()
        self.scan_form = ScanSettingsForm()
        self.trend_form = PeakJumpForm(single=False)
        self.leak_form = PeakJumpForm(single=True)
        for form in (self.scan_form, self.trend_form, self.leak_form):
            w = QWidget()
            w.setLayout(form)
            self.form_stack.addWidget(w)
        gv.addWidget(self.form_stack)
        f = QFormLayout()
        gv.addLayout(f)
        h = QHBoxLayout()
        self.btn_start = QPushButton("Start")
        self.btn_stop = QPushButton("Stop")
        self.btn_apply = QPushButton("Apply at next sweep")
        self.btn_apply_now = QPushButton("Apply now")
        self.btn_apply_now.setToolTip("Interrupt the current sweep (marked partial)")
        self.btn_start.clicked.connect(self.start_scan)
        self.btn_stop.clicked.connect(lambda: self._submit("stop"))
        self.btn_apply.clicked.connect(lambda: self._apply(False))
        self.btn_apply_now.clicked.connect(lambda: self._apply(True))
        for b in (self.btn_start, self.btn_stop, self.btn_apply, self.btn_apply_now):
            h.addWidget(b)
        f.addRow(h)
        self.lbl_settings = QLabel("-")
        self.lbl_settings.setWordWrap(True)
        # room for two wrapped lines so the form never clips the readback
        self.lbl_settings.setMinimumHeight(
            2 * self.lbl_settings.fontMetrics().lineSpacing() + 6
        )
        f.addRow("Applied", self.lbl_settings)
        c2.addWidget(g)

        # display scale (presentation only)
        g = QGroupBox("Display scale (does not change stored data)")
        h = QHBoxLayout(g)
        self.ylog = QCheckBox("Log")
        self.ylog.setChecked(True)
        self.yauto = QCheckBox("Auto")
        self.yauto.setChecked(True)
        self.ymin = QDoubleSpinBox(decimals=3, minimum=-15, maximum=5, value=-12)
        self.ymax = QDoubleSpinBox(decimals=3, minimum=-15, maximum=5, value=-6)
        self.ymin.setPrefix("min 1e")
        self.ymax.setPrefix("max 1e")
        self.labels = QCheckBox("Peak labels")
        self.labels.setChecked(True)
        self.labels.setToolTip("Name common gas peaks (a guide, not an identification)")
        self.labels.toggled.connect(self._toggle_labels)
        for w in (self.ylog, self.yauto, self.ymin, self.ymax, self.labels):
            h.addWidget(w)
        for w in (self.ylog, self.yauto):
            w.toggled.connect(self._rescale)
        for s in (self.ymin, self.ymax):
            s.valueChanged.connect(self._rescale)
        c2.addWidget(g)
        c2.addStretch()

        self.log = QPlainTextEdit(readOnly=True)
        self.log.setMaximumBlockCount(2000)
        c3.addWidget(self.log, 1)

        # top: scan heading and plot
        top = QWidget()
        rv = QVBoxLayout(top)
        rv.setContentsMargins(0, 0, 0, 0)
        modebar = QHBoxLayout()
        self.mode_group = QButtonGroup(self)
        self.mode_buttons: dict[str, QPushButton] = {}
        for key, (name, colour) in MODES.items():
            b = QPushButton(name)
            b.setCheckable(True)
            b.setMinimumHeight(34)
            b.setStyleSheet(
                "QPushButton{font-size:12pt;padding:4px 14px}"
                f"QPushButton:checked{{background:{colour};color:white;"
                "font-weight:bold}"
            )
            b.clicked.connect(lambda _=False, k=key: self.set_mode(k))
            self.mode_group.addButton(b)
            self.mode_buttons[key] = b
            modebar.addWidget(b)
        self.banner = QLabel()
        self.banner.setMinimumHeight(34)
        modebar.addWidget(self.banner, 1)
        rv.addLayout(modebar)
        self.lbl_scan = QLabel("No scan")
        self.lbl_scan.setStyleSheet("font-size:14pt;font-weight:bold")
        head = QHBoxLayout()
        head.addWidget(self.lbl_scan, 1)
        self.btn_full = QPushButton("Full screen (F11)")
        self.btn_full.clicked.connect(self.toggle_full_screen)
        head.addWidget(self.btn_full)
        QShortcut(QKeySequence("F11"), self).activated.connect(self.toggle_full_screen)
        rv.addLayout(head)
        self.plot = SpectrumPlot()
        self.trend_plot = TrendPlot()
        trend_w = QWidget()
        tv = QVBoxLayout(trend_w)
        tv.setContentsMargins(0, 0, 0, 0)
        tv.addWidget(self.trend_plot, 1)
        th = QHBoxLayout()
        for text, fn in [
            ("Clear trend", self._clear_trend),
            ("Save trend CSV…", self.save_trend_csv),
        ]:
            b = QPushButton(text)
            b.clicked.connect(fn)
            th.addWidget(b)
        th.addStretch()
        tv.addLayout(th)
        self.leak_view = LeakView()
        self.view_stack = QStackedWidget()
        for w in (self.plot, trend_w, self.leak_view):
            self.view_stack.addWidget(w)
        rv.addWidget(self.view_stack, 1)
        h = QHBoxLayout()
        self.sweep_list = QListWidget()
        self.sweep_list.setMinimumHeight(110)
        self.sweep_list.setMaximumHeight(160)
        self.sweep_list.itemSelectionChanged.connect(self._sweep_selected)
        h.addWidget(self.sweep_list, 1)
        bv = QVBoxLayout()
        self.btn_follow = QPushButton("Follow latest")
        self.btn_follow.clicked.connect(self._follow)
        self.btn_save = QPushButton("Save CSV…")
        self.btn_save.clicked.connect(self.save_csv)
        self.btn_pin = QPushButton("Pin as reference")
        self.btn_pin.setToolTip(
            "Draw the selected (or latest complete) sweep under the live one"
        )
        self.btn_pin.clicked.connect(self.pin_reference)
        self.btn_load_ref = QPushButton("Load reference CSV…")
        self.btn_load_ref.clicked.connect(self.load_reference)
        self.btn_clear_ref = QPushButton("Clear reference")
        self.btn_clear_ref.clicked.connect(self.clear_reference)
        for b in (
            self.btn_follow,
            self.btn_save,
            self.btn_pin,
            self.btn_load_ref,
            self.btn_clear_ref,
        ):
            bv.addWidget(b)
        bv.addStretch()
        h.addLayout(bv)
        c3.insertLayout(0, h)  # sweep list above the event log

        cols = QWidget()
        ch = QHBoxLayout(cols)
        ch.setContentsMargins(0, 0, 0, 0)
        ch.setSpacing(12)
        for c, stretch in ((c1, 4), (c2, 3), (c3, 4)):
            ch.addLayout(c, stretch)

        # plot gets the full window width; controls sit underneath it
        split = QSplitter(Qt.Orientation.Vertical)
        split.addWidget(top)
        split.addWidget(cols)
        split.setStretchFactor(0, 1)
        split.setSizes([560, 460])
        central = QWidget()
        cv = QVBoxLayout(central)
        if self.demo:
            cv.addWidget(banner)
        cv.addWidget(split, 1)
        self.setCentralWidget(central)
        self._load_settings(None)
        self.set_mode("analog")

    # --------------------------------------------------------------- modes
    def set_mode(self, mode: str) -> None:
        """Switch measurement mode. Refused while a measurement is running."""
        st = self.session.snapshot() if self.session else None
        if st and st.scanning and mode != self.mode:
            self._log("stop the measurement before changing mode")
            mode = self.mode
        elif mode != self.mode and mode in ("trend", "leak"):
            form = self.trend_form if mode == "trend" else self.leak_form
            try:
                form.copy_common(self.scan_form.settings(10_000))
            except ValueError:
                pass
        self.mode = mode
        i = list(MODES).index(mode)
        self.mode_buttons[mode].setChecked(True)
        self.form_stack.setCurrentIndex(i)
        self.view_stack.setCurrentIndex(i)
        self.settings_box.setTitle(f"3-5. {MODES[mode][0]} settings")
        self.sweep_list.setEnabled(mode == "analog")
        for b in (self.btn_pin, self.btn_load_ref, self.btn_clear_ref, self.btn_save):
            b.setEnabled(mode == "analog")
        self._show_banner(st)

    def _show_banner(self, st: DeviceState | None) -> None:
        name, colour = MODES[self.mode]
        if st is None or not st.connected:
            status = "not connected"
        elif st.scanning:
            status = "● RUNNING"
        elif st.filament.get("SummaryState") != "ON":
            status = "filament off"
        else:
            status = "stopped"
        detail = ""
        a = st.applied if st else None
        if st and st.scanning and isinstance(a, PeakJumpSettings):
            detail = "   masses " + ", ".join(map(str, a.masses))
        text = f"{name.upper()}  —  {status}{detail}"
        if self.banner.text() != text:
            self.banner.setText(text)
            self.banner.setStyleSheet(
                f"background:{colour};color:white;font-size:15pt;font-weight:bold;"
                "padding:4px 12px;border-radius:4px"
            )
        locked = bool(st and st.scanning)
        for k, b in self.mode_buttons.items():
            b.setEnabled(not locked or k == self.mode)

    def toggle_full_screen(self) -> None:
        if self.isFullScreen():
            self.showNormal()
            self.btn_full.setText("Full screen (F11)")
        else:
            self.showFullScreen()
            self.btn_full.setText("Exit full screen (F11)")

    # ------------------------------------------------------------- devices
    def _fill_devices(self) -> None:
        text = self.filter.text()
        self.dev_table.setRowCount(0)
        for dev in self.devices:
            if not dev.matches(text):
                continue
            r = self.dev_table.rowCount()
            self.dev_table.insertRow(r)
            pr = self.probe_results.get(dev.endpoint)
            state = pr.state if pr else "?"
            vals = [
                dev.alias,
                pr.serial if pr and pr.serial else dev.serial,
                dev.endpoint if dev.host != SIM_HOST else SIM_HOST,
                state,
                (pr.owner or pr.error) if pr else "",
            ]
            for c, val in enumerate(vals):
                item = QTableWidgetItem(val)
                item.setData(Qt.ItemDataRole.UserRole, dev.endpoint)
                if c == 3 and state in STATE_COLOURS:
                    item.setBackground(pg.mkColor(STATE_COLOURS[state]))
                self.dev_table.setItem(r, c, item)
        if self.dev_table.rowCount():
            self.dev_table.selectRow(0)

    def _selected_device(self) -> Device | None:
        rows = self.dev_table.selectionModel().selectedRows()
        if not rows:
            return None
        item = self.dev_table.item(rows[0].row(), 0)
        if item is None:
            return None
        ep = item.data(Qt.ItemDataRole.UserRole)
        return next((d for d in self.devices if d.endpoint == ep), None)

    def _add_endpoint(self) -> None:
        text, ok = QInputDialog.getText(
            self, "Add endpoint", "host[:port]   (default port 10014)"
        )
        if not ok or not text.strip():
            return
        host, _, port = text.strip().partition(":")
        alias, ok = QInputDialog.getText(self, "Add endpoint", "Alias", text=host)
        dev = Device(alias or host, host, int(port or DEFAULT_PORT))
        self.devices.append(dev)
        if not self.demo:
            self.store.save_devices(self.devices)
        self._fill_devices()

    def refresh_devices(self) -> None:
        devs = [d for d in self.devices if d.matches(self.filter.text())]
        self._log(f"refreshing {len(devs)} endpoint(s)…")

        def work() -> None:
            out: list[ProbeResult] = []
            for d in devs:
                if self.session and self.device and d.endpoint == self.device.endpoint:
                    continue  # don't open a second connection to our own head
                t = make_transport_factory(d)()
                out += probe(t, d.endpoint)
            self._probe_q.put(out)

        threading.Thread(target=work, daemon=True).start()

    # ------------------------------------------------------------ session
    def connect_device(self) -> None:
        dev = self._selected_device()
        if dev is None:
            return
        if self.session and self.device and self.device.endpoint == dev.endpoint:
            self._submit("connect")  # reconnect: observation only
            return
        if self.session and not self._close_session():
            return
        self.device = dev
        self.session = DeviceSession(
            make_transport_factory(dev), dev.endpoint, dev.serial or None
        )
        self.session.start()
        self.sweep_list.clear()
        self._trend_n = 0
        self._clear_trend()
        self.leak_view.reset()
        self._shown = None
        self.follow_latest = True
        self._load_settings(dev.serial)
        self._source_defaulted = False
        self._log(f"connecting to {dev.alias} ({dev.endpoint})")

    def _disconnect(self) -> None:
        if self.session:
            self._close_session()

    def _close_session(self) -> bool:
        s = self.session
        if s is None:
            return True
        self._log(
            "shutting down session (stop, filament off if we enabled it, release)…"
        )
        s.close(timeout=self._shutdown_wait())
        st = s.snapshot()
        if "FAILED" in st.shutdown_result or st.busy:
            QMessageBox.critical(
                self,
                "Shutdown failed",
                f"{st.shutdown_result or 'shutdown still running'}\n\n"
                f"{st.last_error}\nThe filament or control may still be on.",
            )
            return False
        self._log(f"session closed: {st.shutdown_result}")
        self.session = None
        return True

    def _shutdown_wait(self) -> float:
        return 60.0

    def _submit(self, action: str, *args: object) -> None:
        if self.session is None:
            self._log("not connected")
            return
        self.session.submit(action, *args)

    def filament_on(self) -> None:
        if self.session is None:
            return
        if not self.demo:
            fl = self.session.snapshot().filament
            warn = (
                "\n\nWARNING: the external trip (X-trip) is DISABLED on this "
                "head, so a high-pressure interlock will NOT stop the filament."
                if fl.get("ExternalTripEnable") == "No"
                else ""
            )
            r = QMessageBox.question(
                self,
                "Filament ON",
                "Turning the filament on takes control of the RGA.\n\n"
                "Confirm the vacuum permissive for this head is satisfied "
                "(pressure low enough for emission)." + warn,
            )
            if r != QMessageBox.StandardButton.Yes:
                return
        self._submit("filament_on", self.fil_num.value())

    def _settings(self) -> MeasurementSettings | None:
        maxm = self.session.snapshot().max_mass if self.session else 200
        form = {
            "analog": self.scan_form,
            "trend": self.trend_form,
            "leak": self.leak_form,
        }[self.mode]
        try:
            s = form.settings(maxm)
        except ValueError as e:
            QMessageBox.warning(self, "Invalid settings", str(e))
            return None
        if (
            isinstance(s, ScanSettings)
            and self.device
            and self.device.serial
            and not self.demo
        ):
            self.store.save_settings(self.device.serial, s)
        return s

    def _load_settings(self, serial: str | None) -> None:
        self.scan_form.load(self.store.settings(serial or ""))

    def start_scan(self) -> None:
        if (s := self._settings()) is not None:
            self.follow_latest = True
            if self.mode == "leak":
                self.leak_view.reset()
                self.leak_view.set_mass(s.first_mass)
            self._submit("start", s)

    def _apply(self, now: bool) -> None:
        if (s := self._settings()) is not None:
            self._submit("apply", s, now)

    # ------------------------------------------------------------- polling
    def _log(self, text: str) -> None:
        self.log.appendPlainText(time.strftime("%H:%M:%S ") + text)

    def _poll(self) -> None:
        try:
            while True:
                for r in self._probe_q.get_nowait():
                    self.probe_results[r.endpoint] = r
                self._fill_devices()
        except queue.Empty:
            pass
        s = self.session
        if s is None:
            self._show_state(None)
            return
        dirty = False
        try:
            while True:
                u = s.updates.get_nowait()
                if u.kind in ("log", "error"):
                    self._log(("ERROR: " if u.kind == "error" else "") + u.text)
                dirty = True
        except queue.Empty:
            pass
        st = s.snapshot()
        self._show_state(st)
        self._update_trend(s)
        if self.mode == "analog":
            self._update_sweeps(s, dirty or st.scanning)

    def _show_state(self, st: DeviceState | None) -> None:
        connected = bool(st and st.connected)
        self._show_banner(st)
        if st is None:
            self.lbl_conn.setText("not connected")
            for lbl in (self.lbl_owner, self.lbl_fil, self.lbl_mult):
                lbl.setText("-")
        else:
            sim = " SIMULATED" if st.simulated else ""
            conn = (
                f"{st.endpoint}  {st.serial}  {st.name}  ({st.greeting}){sim}"
                if connected
                else "OFFLINE"
            )
            if st.busy:
                conn += f"  - busy: {st.busy}"
            if st.last_error:
                conn += f"\n<b>{st.last_error}</b>"
            if st.shutdown_result:
                conn += f"\nshutdown: {st.shutdown_result}"
            self.lbl_conn.setText(conn.replace("\n", "<br>"))
            ctl = "IN CONTROL (this app)" if st.in_control else "observing"
            other = f" - {st.owner}" if st.owner and not st.in_control else ""
            self.lbl_owner.setText(f"{st.sensor_state}{other} | {ctl}")
            fl = st.filament
            self.lbl_fil.setText(
                f"#{fl.get('ActiveFilament', '?')}  {fl.get('SummaryState', '?')}  "
                f"trip: {fl.get('Trip', '?')}  drive: {fl.get('Drive', '?')}  "
                f"X-trip: {xtrip_text(fl)}"
            )
            m = st.multiplier
            locks = [
                k.removeprefix("LockedBy")
                for k in ("LockedByFilament", "LockedByRVC", "LockedBySoftware")
                if m.get(k) == "Yes"
            ]
            self.lbl_mult.setText(
                f"{'On' if m.get('MultiplierOn') == 'Yes' else 'Off'}"
                + (f", locked ({', '.join(locks)})" if locks else "")
            )
            a = st.applied
            if isinstance(a, PeakJumpSettings):
                txt = (
                    f"peak jump {', '.join(map(str, a.masses))} AMU, "
                    f"acc {a.accuracy}, {a.filter_mode}, {a.detector_name}, "
                    f"eGain {a.egain}, source {a.source}"
                )
            elif a:
                txt = (
                    f"{a.first_mass}-{a.last_mass} AMU, acc {a.accuracy}, "
                    f"{a.points_per_peak} ppp, {a.detector_name}, eGain {a.egain}, "
                    f"source {a.source}"
                )
            else:
                txt = "-"
            if st.pending:
                txt += (
                    f"  → pending next sweep: {st.pending.first_mass}-"
                    f"{st.pending.last_mass} {st.pending.detector_name}"
                )
            self.lbl_settings.setText(txt)
            for form in (self.scan_form, self.trend_form, self.leak_form):
                form.limit_to(st)
            if st.source_names and not self._source_defaulted:
                self._source_defaulted = True
                ev = easyview_source(st.source_names)
                saved = bool(st.serial) and self.store.has_settings(st.serial)
                if ev is not None and (self.demo or not saved):
                    for form in (self.scan_form, self.trend_form, self.leak_form):
                        form.source.setCurrentIndex(ev)
                    self._log(f"using source settings {ev} (EasyView, as Process Eye)")
        busy = bool(st and st.busy)
        for b in (
            self.btn_fil_on,
            self.btn_fil_off,
            self.btn_release,
            self.btn_start,
            self.btn_stop,
            self.btn_apply,
            self.btn_apply_now,
        ):
            b.setEnabled(connected and not busy)
        if st and connected and not busy:
            self.btn_start.setEnabled(not st.scanning)
            self.btn_stop.setEnabled(st.scanning)
            self.btn_apply_now.setEnabled(st.scanning)
            self.btn_release.setEnabled(st.in_control)

    def _update_sweeps(self, s: DeviceSession, dirty: bool) -> None:
        sweeps = s.sweeps()
        if self.sweep_list.count() != len(sweeps) or dirty:
            sel = self._selected_sweep_id()
            self.sweep_list.blockSignals(True)
            while self.sweep_list.count() > len(sweeps):
                self.sweep_list.takeItem(self.sweep_list.count() - 1)
            for i, sw in enumerate(sweeps):
                text = sw.label() + (f" - {sw.note}" if sw.note else "")
                if i < self.sweep_list.count():
                    item = self.sweep_list.item(i)
                    item.setText(text)
                else:
                    item = QListWidgetItem(text)
                    self.sweep_list.addItem(item)
                item.setData(Qt.ItemDataRole.UserRole, sw.scan_id)
                if sw.state is SweepState.PARTIAL:
                    item.setForeground(pg.mkColor("#b00000"))
                if sw.scan_id == sel and not self.follow_latest:
                    item.setSelected(True)
            self.sweep_list.blockSignals(False)
        if not sweeps:
            self.lbl_scan.setText("No scan")
            return
        sweep = (
            sweeps[-1]
            if self.follow_latest
            else next(
                (x for x in sweeps if x.scan_id == self._selected_sweep_id()),
                sweeps[-1],
            )
        )
        masses, raw = s.current_points(sweep)
        ref = self.plot.reference_label
        state = {
            SweepState.ACQUIRING: "ACQUIRING (partial)",
            SweepState.COMPLETE: "complete",
            SweepState.PARTIAL: "PARTIAL",
        }[sweep.state]
        self.lbl_scan.setText(
            f"Scan {sweep.scan_id}: {state}  {len(masses)}/"
            f"{sweep.settings.expected_points} points"
            + ("   [SIMULATED]" if sweep.simulated else "")
            + (f"   — grey dashed: {ref}" if ref else "")
        )
        key = (sweep.scan_id, len(masses))
        if key != self._shown:
            self._shown = key
            self._draw(sweep, masses, raw)

    def _draw(self, sweep: Sweep, masses: list[float], raw: list[float]) -> None:
        st = sweep.settings
        self.plot.show_sweep(
            masses,
            [wire_to_mbar(v) for v in raw],
            (st.grid_start, st.grid_end),
            sweep.state is SweepState.ACQUIRING,
            self._scale(),
        )

    def _scale(self) -> DisplayScale:
        return DisplayScale(
            log=self.ylog.isChecked(),
            auto=self.yauto.isChecked(),
            fixed_min=self.ymin.value(),
            fixed_max=self.ymax.value(),
        )

    def _update_trend(self, s: DeviceSession) -> None:
        pts = s.trend(self._trend_n)
        if not pts:
            return
        self._trend_n += len(pts)
        if self.mode == "leak":
            self.leak_view.set_mass(pts[-1].masses[0])
            self.leak_view.add(pts)
        else:
            self.trend_plot.add(pts)
        if self.mode != "analog":
            last = time.strftime("%H:%M:%S", time.localtime(pts[-1].t))
            n = len(self.trend_plot.points) if self.mode == "trend" else None
            self.lbl_scan.setText(
                f"last reading {last}" + (f"   ({n} readings)" if n else "")
            )

    def _clear_trend(self) -> None:
        self.trend_plot.clear_data()

    def save_trend_csv(self) -> None:
        if not self.trend_plot.points:
            QMessageBox.information(self, "Save trend", "No trend readings yet.")
            return
        serial = self.device.serial if self.device else "rga"
        t = time.strftime("%Y%m%dT%H%M%S")
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Save trend as CSV",
            str(Path.cwd() / f"{serial}_trend_{t}.csv"),
            "CSV (*.csv)",
        )
        if not path:
            return
        try:
            n = self.trend_plot.save_csv(path)
        except OSError as e:
            QMessageBox.critical(self, "Save trend failed", str(e))
            return
        self._log(f"saved {n} trend readings to {path}")

    # ----------------------------------------------------------- reference
    def pin_reference(self) -> None:
        if self.session is None:
            return
        sid = self._selected_sweep_id()
        sweeps = self.session.sweeps()
        if sid is None:
            done = [x for x in sweeps if x.complete]
            sweep = done[-1] if done else None
        else:
            sweep = next((x for x in sweeps if x.scan_id == sid), None)
        if sweep is None or not sweep.complete:
            QMessageBox.information(
                self, "Pin reference", "Pick a completed sweep to pin."
            )
            return
        when = time.strftime("%H:%M:%S", time.localtime(sweep.utc_start))
        self.plot.set_reference(
            list(sweep.masses), sweep.mbar, f"reference #{sweep.scan_id} {when}"
        )
        self._log(f"pinned sweep #{sweep.scan_id} as reference")
        self._shown = None

    def load_reference(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Load reference sweep", str(Path.cwd()), "CSV (*.csv)"
        )
        if not path:
            return
        try:
            rows = read_csv(path)
            masses = [float(r["mass_amu"]) for r in rows]
            mbar = [float(r["partial_pressure_mbar"]) for r in rows]
        except (OSError, KeyError, ValueError) as e:
            QMessageBox.critical(
                self,
                "Load reference failed",
                f"{e}\n\nExpected a sweep CSV saved by this tool.",
            )
            return
        if not masses:
            QMessageBox.warning(self, "Load reference", "The file has no readings.")
            return
        self.plot.set_reference(masses, mbar, f"reference {Path(path).name}")
        self._log(f"loaded reference {path} ({len(masses)} readings)")
        self._shown = None

    def clear_reference(self) -> None:
        self.plot.set_reference(None, None)
        self._shown = None

    def _toggle_labels(self, on: bool) -> None:
        self.plot.show_labels = on
        self._shown = None

    def _rescale(self) -> None:
        self._shown = None  # redrawn by the next poll

    # --------------------------------------------------------------- sweeps
    def _selected_sweep_id(self) -> int | None:
        items = self.sweep_list.selectedItems()
        return items[0].data(Qt.ItemDataRole.UserRole) if items else None

    def _sweep_selected(self) -> None:
        self.follow_latest = self._selected_sweep_id() is None
        self._shown = None

    def _follow(self) -> None:
        self.sweep_list.clearSelection()
        self.follow_latest = True
        self._shown = None

    def save_csv(self) -> None:
        if self.session is None:
            return
        sid = self._selected_sweep_id()
        sweeps = self.session.sweeps()
        if sid is None:
            done = [x for x in sweeps if x.complete]
            sweep = done[-1] if done else None
        else:
            sweep = next((x for x in sweeps if x.scan_id == sid), None)
        if sweep is None:
            QMessageBox.information(self, "Save CSV", "No completed sweep yet.")
            return
        if not sweep.complete:
            QMessageBox.warning(
                self,
                "Save CSV",
                f"Sweep #{sweep.scan_id} is not complete "
                f"({sweep.state.value}); pick a completed sweep.",
            )
            return
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Save sweep as CSV",
            str(Path.cwd() / default_name(sweep)),
            "CSV (*.csv)",
        )
        if not path:
            return
        try:
            n = write_csv(sweep, path)
        except (ExportError, OSError) as e:
            QMessageBox.critical(self, "Save CSV failed", str(e))
            return
        self._log(f"saved sweep #{sweep.scan_id} ({n} rows) to {path}")

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        if self.session and not self._close_session():
            event.ignore()
            return
        event.accept()
