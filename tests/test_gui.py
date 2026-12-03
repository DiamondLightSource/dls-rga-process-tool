import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# headless CI has PySide6 but no libEGL/libGL: ImportError, so skip on that too
QtWidgets = pytest.importorskip("PySide6.QtWidgets", exc_type=ImportError)

from dls_rga_process_tool.gui import MainWindow, make_transport_factory  # noqa: E402
from dls_rga_process_tool.session import DeviceSession  # noqa: E402
from dls_rga_process_tool.sim import SimulatedRga  # noqa: E402
from dls_rga_process_tool.store import Store  # noqa: E402


def wait_until(app: Any, cond: Callable[[], bool], timeout: float = 20.0) -> None:
    end = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < end, "timed out"
        app.processEvents()
        time.sleep(0.01)


def test_demo_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    monkeypatch.setattr(
        "dls_rga_process_tool.gui.make_transport_factory",
        lambda dev: (lambda sim: lambda: sim)(SimulatedRga(20000, 0.1)),
    )
    win = MainWindow(Store(tmp_path), demo=True)
    win.show()
    assert "SIMULATED" in win.windowTitle()
    win.filter.setText("oven")
    assert win.dev_table.rowCount() == 1
    win.filter.setText("nomatch")
    assert win.dev_table.rowCount() == 0
    win.filter.setText("")
    win.refresh_devices()
    wait_until(
        app, lambda: (i := win.dev_table.item(0, 3)) is not None and i.text() == "Ready"
    )
    win.connect_device()
    s = win.session
    assert isinstance(s, DeviceSession)
    wait_until(app, lambda: s.snapshot().connected and not s.snapshot().busy)
    win.filament_on()
    wait_until(app, lambda: s.snapshot().filament.get("SummaryState") == "ON")
    win.scan_form.last.setValue(10)
    wait_until(app, lambda: win.btn_start.isEnabled())
    win.start_scan()
    wait_until(app, lambda: sum(x.complete for x in s.sweeps()) >= 2)
    app.processEvents()
    time.sleep(0.3)
    app.processEvents()
    assert "Scan" in win.lbl_scan.text()
    assert win.sweep_list.count() >= 2
    out = tmp_path / "x.csv"
    monkeypatch.setattr(
        QtWidgets.QFileDialog, "getSaveFileName", lambda *a, **k: (str(out), "")
    )
    win.sweep_list.item(0).setSelected(True)
    win.save_csv()
    assert len(out.read_text().splitlines()) == 321
    win.close()
    assert win.session is None


def test_factory_sim() -> None:
    from dls_rga_process_tool.store import Device

    f = make_transport_factory(Device("x", "simulated", 0))
    assert f() is f()  # one simulated device per entry, across reconnects


def test_demo_modes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    sim = SimulatedRga(20000, 0.1)
    monkeypatch.setattr(
        "dls_rga_process_tool.gui.make_transport_factory", lambda dev: lambda: sim
    )
    monkeypatch.setattr(QtWidgets.QApplication, "beep", lambda: None)
    win = MainWindow(Store(tmp_path), demo=True)
    win.show()
    assert win.banner.text().startswith("ANALOGUE SCAN")
    win.connect_device()
    s = win.session
    assert isinstance(s, DeviceSession)
    wait_until(app, lambda: s.snapshot().connected and not s.snapshot().busy)
    win.filament_on()
    wait_until(app, lambda: s.snapshot().filament.get("SummaryState") == "ON")

    # analogue sweep, pinned as reference
    win.scan_form.last.setValue(10)
    wait_until(app, lambda: win.btn_start.isEnabled())
    win.start_scan()
    wait_until(app, lambda: any(x.complete for x in s.sweeps()))
    wait_until(app, lambda: win.btn_stop.isEnabled())
    win.btn_stop.click()
    wait_until(app, lambda: not s.snapshot().scanning and not s.snapshot().busy)
    win.pin_reference()
    assert "reference #" in win.plot.reference_label

    # trend
    win.set_mode("trend")
    assert win.view_stack.currentIndex() == 1
    win.trend_form.masses.setText("2, 18, 28")
    wait_until(app, lambda: win.btn_start.isEnabled())
    win.start_scan()
    wait_until(app, lambda: len(win.trend_plot.points) >= 3)
    assert "TREND" in win.banner.text() and "RUNNING" in win.banner.text()
    assert not win.mode_buttons["leak"].isEnabled()
    win.set_mode("leak")  # refused while running
    assert win.mode == "trend"
    wait_until(app, lambda: win.btn_stop.isEnabled())
    win.btn_stop.click()
    wait_until(app, lambda: not s.snapshot().scanning and not s.snapshot().busy)

    # leak check: a helium spray goes over the threshold
    win.set_mode("leak")
    sim.leak = 1e-5
    wait_until(app, lambda: win.btn_start.isEnabled())
    win.start_scan()
    wait_until(app, lambda: win.leak_view.alarm)
    assert "LEAK CHECK" in win.banner.text()
    assert "mbar" in win.leak_view.value.text()
    win.close()
    assert win.session is None
