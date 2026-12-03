"""Trend (pressure of chosen masses against time) and leak-check displays.

Both are fed with TrendPoints from completed peak jump sweeps. Display only.
"""

from __future__ import annotations

import csv
import time
from pathlib import Path

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QVBoxLayout,
    QWidget,
)

from .export import utc_iso
from .model import TrendPoint
from .spectrum import SPECIES, DecadeAxis, fmt_mbar

# distinguishable on white, in a fixed order so a mass keeps its colour
COLOURS = [
    "#1f77b4",
    "#d62728",
    "#2ca02c",
    "#ff7f0e",
    "#9467bd",
    "#8c564b",
    "#e377c2",
    "#17becf",
    "#7f7f7f",
    "#bcbd22",
]


class TrendPlot(pg.PlotWidget):
    """One line per mass, log pressure against local time."""

    def __init__(self, window_s: float | None = None) -> None:
        super().__init__(
            axisItems={
                "left": DecadeAxis("left"),
                "bottom": pg.DateAxisItem("bottom"),
            }
        )
        self.window_s = window_s  # show only the last window_s seconds
        self.setLabel("left", "Pressure (mbar)")
        self.setLogMode(x=False, y=True)
        self.getAxis("left").enableAutoSIPrefix(False)
        self.getAxis("left").setGrid(255)
        self.showGrid(x=True, y=False, alpha=0.3)
        self.hideButtons()
        self.legend = self.addLegend(offset=(10, 10))
        self.points: list[TrendPoint] = []
        self._series: dict[int, tuple[list[float], list[float]]] = {}
        self._curves: dict[int, pg.PlotDataItem] = {}

    def clear_data(self) -> None:
        self.points = []
        self._series.clear()
        for c in self._curves.values():
            self.removeItem(c)
        self._curves.clear()
        self.legend.clear()

    def add(self, points: list[TrendPoint]) -> None:
        if not points:
            return
        self.points.extend(points)
        for p in points:
            for m, v in zip(p.masses, p.mbar, strict=True):
                t, y = self._series.setdefault(m, ([], []))
                t.append(p.t)
                y.append(v)
        self._redraw()

    def _redraw(self) -> None:
        for m in sorted(self._series):
            if m not in self._curves:
                colour = COLOURS[len(self._curves) % len(COLOURS)]
                name = f"{m}" + (f" {SPECIES[m]}" if m in SPECIES else "")
                self._curves[m] = self.plot(pen=pg.mkPen(colour, width=2), name=name)
            t, y = self._series[m]
            ta, ya = np.asarray(t), np.asarray(y)
            if self.window_s is not None and ta.size:
                keep = ta >= ta[-1] - self.window_s
                ta, ya = ta[keep], ya[keep]
            # log axis: non-positive readings are noise, drawn as gaps
            ya = np.where(ya > 0, ya, np.nan)
            self._curves[m].setData(ta, ya, connect="finite")

    def save_csv(self, path: str | Path) -> int:
        """One row per sweep: utc time and mbar for each mass seen."""
        masses = sorted(self._series)
        with open(path, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["utc", *[f"mass_{m}_mbar" for m in masses]])
            for p in self.points:
                vals = dict(zip(p.masses, p.mbar, strict=True))
                w.writerow(
                    [
                        utc_iso(p.t),
                        *[repr(vals[m]) if m in vals else "" for m in masses],
                    ]
                )
        return len(self.points)


def parse_threshold(text: str) -> float | None:
    try:
        v = float(text.replace("×10^", "e").replace("x10^", "e"))
    except ValueError:
        return None
    return v if v > 0 else None


class LeakView(QWidget):
    """Big live reading of one mass, alarm colour and beep above a threshold."""

    NORMAL = "background:#ffffff;color:#000000"
    ALARM = "background:#d00000;color:#ffffff"

    def __init__(self) -> None:
        super().__init__()
        v = QVBoxLayout(self)
        self.title = QLabel("Mass 4 (He)")
        self.title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title.setStyleSheet("font-size:18pt;font-weight:bold")
        self.value = QLabel("—")
        self.value.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.value.setStyleSheet(f"font-size:54pt;font-weight:bold;{self.NORMAL}")
        self.value.setMinimumHeight(140)
        h = QHBoxLayout()
        h.addWidget(QLabel("Alarm above (mbar)"))
        self.threshold = QLineEdit("1e-9")
        self.threshold.setMaximumWidth(120)
        h.addWidget(self.threshold)
        self.beep = QCheckBox("Beep while above")
        self.beep.setChecked(True)
        h.addWidget(self.beep)
        self.peak = QLabel("peak: —")
        h.addWidget(self.peak, 1)
        self.plot = TrendPlot(window_s=120.0)
        v.addWidget(self.title)
        v.addWidget(self.value)
        v.addLayout(h)
        v.addWidget(self.plot, 1)
        self._peak = 0.0
        self._last_beep = 0.0
        self.alarm = False

    def set_mass(self, mass: int) -> None:
        name = SPECIES.get(mass)
        self.title.setText(f"Mass {mass}" + (f" ({name})" if name else ""))

    def reset(self) -> None:
        self._peak = 0.0
        self.peak.setText("peak: —")
        self.value.setText("—")
        self.plot.clear_data()
        self._set_alarm(False)

    def add(self, points: list[TrendPoint]) -> None:
        if not points:
            return
        self.plot.add(points)
        v = points[-1].mbar[0]
        self._peak = max(self._peak, max(p.mbar[0] for p in points))
        self.value.setText(fmt_mbar(v))
        self.peak.setText(f"peak: {fmt_mbar(self._peak)}")
        thr = parse_threshold(self.threshold.text())
        self._set_alarm(thr is not None and v > thr)
        if self.alarm and self.beep.isChecked():
            now = time.monotonic()
            if now - self._last_beep > 0.5:
                self._last_beep = now
                QApplication.beep()

    def _set_alarm(self, on: bool) -> None:
        if on != self.alarm:
            self.alarm = on
            self.value.setStyleSheet(
                f"font-size:54pt;font-weight:bold;{self.ALARM if on else self.NORMAL}"
            )
