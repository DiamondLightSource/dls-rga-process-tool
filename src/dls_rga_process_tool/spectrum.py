"""The spectrum plot widget, drawn in the EasyView style.

Display only: what is drawn never changes the stored sweep or the CSV.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pyqtgraph as pg

from .plotscale import log_display_range, mass_tick_spacing

pg.setConfigOptions(background="w", foreground="k")

SUPERSCRIPT = str.maketrans("-0123456789", "⁻⁰¹²³⁴⁵⁶⁷⁸⁹")
PEAK_BLUE = "#0000ff"
MARKER_RED = "#e00000"
REFERENCE_GREY = "#808080"

# Common residual gas peaks (main fragment). Labels are a guide, not an
# identification: 28 can be N2 or CO, 16 O or CH4, and so on.
SPECIES = {
    1: "H",
    2: "H₂",
    4: "He",
    12: "C",
    14: "N",
    15: "CH₃",
    16: "O/CH₄",
    17: "OH",
    18: "H₂O",
    20: "Ne",
    22: "CO₂²⁺",
    28: "N₂/CO",
    32: "O₂",
    40: "Ar",
    41: "HC",
    43: "HC",
    44: "CO₂",
    55: "HC",
    57: "HC",
    69: "HC",
    84: "Kr",
}


@dataclass(frozen=True)
class DisplayScale:
    """Pressure axis choice. Fixed limits are log10(mbar) decades."""

    log: bool = True
    auto: bool = True
    fixed_min: float = -12.0
    fixed_max: float = -6.0


class DecadeAxis(pg.AxisItem):
    """Pressure axis in the EasyView style: one tick per decade, labelled 1x10^n.

    Only whole decades get a tick, so the grid is one solid line per decade.
    """

    def tickValues(self, minVal, maxVal, size):  # type: ignore[override]  # noqa: N802, N803
        if not self.logMode:
            return super().tickValues(minVal, maxVal, size)
        lo, hi = int(np.ceil(minVal)), int(np.floor(maxVal))
        step = max(1, (hi - lo + 1) // 12 + 1)
        return [(float(step), [float(v) for v in range(lo, hi + 1, step)])]

    def tickStrings(self, values, scale, spacing):  # type: ignore[override]  # noqa: N802
        if not self.logMode:
            return super().tickStrings(values, scale, spacing)
        return [f"1×10{str(round(v)).translate(SUPERSCRIPT)}" for v in values]


class MassAxis(pg.AxisItem):
    """Mass axis: labels every 1/2/5/10... AMU, whatever fits the width."""

    def tickSpacing(self, minVal, maxVal, size):  # type: ignore[override]  # noqa: N802, N803
        major, minor = mass_tick_spacing(maxVal - minVal, size)
        return [(major, 0.0), (minor, 0.0)]

    def tickStrings(self, values, scale, spacing):  # type: ignore[override]  # noqa: N802
        return [f"{v:g}" for v in values]


class SpectrumPlot(pg.PlotWidget):
    """Filled blue peaks on a decade grid, with a scan-position arrowhead."""

    def __init__(self) -> None:
        super().__init__(
            axisItems={"left": DecadeAxis("left"), "bottom": MassAxis("bottom")}
        )
        pi = self.getPlotItem()
        assert pi is not None
        self._pi: pg.PlotItem = pi
        self.setLabel("bottom", "Mass (AMU)")
        self.setLabel("left", "Pressure (mbar)")
        self.setLogMode(x=False, y=True)
        yaxis = self.getAxis("left")
        yaxis.enableAutoSIPrefix(False)
        yaxis.setGrid(255)  # solid black line at each decade, none vertical
        yaxis.setPen(pg.mkPen("k"))
        self.getAxis("bottom").setPen(pg.mkPen("k"))
        self.hideButtons()  # the stray "A" auto-range button
        # filled peaks from the bottom of the plot, as in EasyView
        self.curve = self.plot(
            pen=pg.mkPen(PEAK_BLUE, width=1), brush=pg.mkBrush(PEAK_BLUE)
        )
        # scan position: a red arrowhead on the mass axis that follows the sweep
        self.marker = pg.ScatterPlotItem(
            symbol="t1", size=14, pen=pg.mkPen("k"), brush=pg.mkBrush(MARKER_RED)
        )
        self.marker.setZValue(10)
        self.addItem(self.marker)
        # reference sweep drawn under the live one
        self.reference = self.plot(
            pen=pg.mkPen(
                REFERENCE_GREY, width=1.5, style=pg.QtCore.Qt.PenStyle.DashLine
            )
        )
        self.reference.setZValue(-5)
        self.reference_label = ""
        self._ref: tuple[np.ndarray, np.ndarray] | None = None
        self.show_labels = True
        self._labels: list[pg.TextItem] = []
        # cursor readout: a vertical line and the reading under it
        self.cursor_line = pg.InfiniteLine(angle=90, pen=pg.mkPen("#00a000", width=1))
        self.cursor_line.setVisible(False)
        self._pi.addItem(self.cursor_line, ignoreBounds=True)
        self.readout = pg.TextItem(
            anchor=(1, 0), color="k", fill=pg.mkBrush(255, 255, 255, 220)
        )
        self.readout.setZValue(20)
        self._pi.addItem(self.readout, ignoreBounds=True)
        self._x = np.zeros(0)
        self._y = np.zeros(0)
        self._log = True
        self.scene().sigMouseMoved.connect(self._mouse_moved)  # type: ignore[attr-defined]

    # ------------------------------------------------------------ reference
    def set_reference(
        self, masses: list[float] | None, mbar: list[float] | None, label: str = ""
    ) -> None:
        """Overlay a pinned sweep (None clears it). Drawn on the next show."""
        if masses is None or mbar is None:
            self._ref = None
            self.reference_label = ""
            self.reference.setData([], [])
        else:
            self._ref = (np.asarray(masses, float), np.asarray(mbar, float))
            self.reference_label = label

    # --------------------------------------------------------------- cursor
    def _mouse_moved(self, pos: object) -> None:
        vb = self.getViewBox()
        if not self.sceneBoundingRect().contains(pos) or self._x.size == 0:  # type: ignore[arg-type]
            self.cursor_line.setVisible(False)
            self.readout.setText("")
            return
        m = vb.mapSceneToView(pos).x()  # type: ignore[arg-type]
        i = int(np.argmin(np.abs(self._x - m)))
        self.cursor_line.setPos(self._x[i])
        self.cursor_line.setVisible(True)
        text = f"{self._x[i]:.2f} AMU   {fmt_mbar(self._y[i])}"
        name = SPECIES.get(round(self._x[i]))
        if name and abs(self._x[i] - round(self._x[i])) < 0.25:
            text += f"   ({name})"
        if self._ref is not None and self._ref[0].size:
            j = int(np.argmin(np.abs(self._ref[0] - self._x[i])))
            text += f"\nreference {fmt_mbar(self._ref[1][j])}"
        self.readout.setText(text)
        (_, x1), (_, y1) = vb.viewRange()
        self.readout.setPos(x1, y1)

    # --------------------------------------------------------------- labels
    def _draw_labels(self, x: np.ndarray, y: np.ndarray, cut: float) -> None:
        for t in self._labels:
            self._pi.removeItem(t)
        self._labels = []
        if not self.show_labels or x.size == 0:
            return
        for mass, name in SPECIES.items():
            near = np.abs(x - mass) < 0.3
            if not near.any():
                continue
            peak = float(y[near].max())
            if peak <= cut * 5:  # clearly above the noise only
                continue
            t = pg.TextItem(name, color="#202020", anchor=(0.5, 1))
            t.setPos(mass, np.log10(peak) if self._log else peak)
            self._pi.addItem(t, ignoreBounds=True)
            self._labels.append(t)

    def show_sweep(
        self,
        masses: list[float],
        mbar: list[float],
        mass_range: tuple[float, float],
        acquiring: bool,
        scale: DisplayScale,
    ) -> None:
        """Draw one sweep; the marker sits at the last mass while acquiring."""
        self.setLogMode(x=False, y=scale.log)
        x = np.asarray(masses, dtype=float)
        y = np.asarray(mbar, dtype=float)
        self._x, self._y, self._log = x, y, scale.log
        vb = self.getViewBox()
        ref = self._ref
        if scale.log:
            lo, hi, cut = log_display_range(y, None if scale.auto else scale.fixed_min)
            if ref is not None and ref[1].size and scale.auto:
                rpos = ref[1][ref[1] > 0]
                if rpos.size:
                    hi = max(hi, float(np.ceil(np.log10(rpos.max()))))
            if not scale.auto:
                hi = scale.fixed_max
            # below the noise threshold draws as nothing, leaving EasyView-style
            # gaps between peaks
            y = np.where(y > cut, y, 10.0**lo)
            self.curve.setData(x, y, fillLevel=lo)
            if ref is not None:
                self.reference.setData(ref[0], np.where(ref[1] > cut, ref[1], 10.0**lo))
            vb.setYRange(lo, hi, padding=0)
            self._draw_labels(x, np.asarray(mbar, float), cut)
        else:
            self.curve.setData(x, y, fillLevel=0.0)
            if ref is not None:
                self.reference.setData(*ref)
            self._draw_labels(
                x, y, float(np.percentile(np.abs(y), 50)) if y.size else 0.0
            )
            if scale.auto:
                self.enableAutoRange(axis="y")
            else:
                vb.setYRange(10**scale.fixed_min, 10**scale.fixed_max, padding=0)
        vb.setXRange(*mass_range, padding=0.005)
        if acquiring and masses:
            self.marker.setData([masses[-1]], [vb.viewRange()[1][0]])
        else:
            self.marker.setData([], [])


def fmt_mbar(v: float) -> str:
    """1.23×10⁻⁹ mbar"""
    if not np.isfinite(v) or v == 0:
        return f"{v:g} mbar"
    e = int(np.floor(np.log10(abs(v))))
    return f"{v / 10**e:.2f}×10{str(e).translate(SUPERSCRIPT)} mbar"
