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
        vb = self.getViewBox()
        if scale.log:
            lo, hi, cut = log_display_range(y, None if scale.auto else scale.fixed_min)
            if not scale.auto:
                hi = scale.fixed_max
            # below the noise threshold draws as nothing, leaving EasyView-style
            # gaps between peaks
            y = np.where(y > cut, y, 10.0**lo)
            self.curve.setData(x, y, fillLevel=lo)
            vb.setYRange(lo, hi, padding=0)
        else:
            self.curve.setData(x, y, fillLevel=0.0)
            if scale.auto:
                self.enableAutoRange(axis="y")
            else:
                vb.setYRange(10**scale.fixed_min, 10**scale.fixed_max, padding=0)
        vb.setXRange(*mass_range, padding=0.005)
        if acquiring and masses:
            self.marker.setData([masses[-1]], [vb.viewRange()[1][0]])
        else:
            self.marker.setData([], [])
