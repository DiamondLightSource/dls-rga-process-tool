"""The scan settings form: widgets <-> ScanSettings, limited to what the RGA has."""

from __future__ import annotations

from PySide6.QtWidgets import (
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QSpinBox,
)

from .model import (
    DETECTORS,
    FILTER_MODES,
    LEAK_MASS,
    POINTS_PER_PEAK,
    TREND_DEFAULT_MASSES,
    PeakJumpSettings,
    ScanSettings,
)
from .session import DeviceState


class ScanSettingsForm(QFormLayout):
    """Mass range, accuracy, detector, points per peak, eGain and source set."""

    def __init__(self) -> None:
        super().__init__()
        self.first = QSpinBox(minimum=1, maximum=200)
        self.last = QSpinBox(minimum=1, maximum=200)
        h = QHBoxLayout()
        h.addWidget(self.first)
        h.addWidget(QLabel("to"))
        h.addWidget(self.last)
        h.addWidget(QLabel("AMU"))
        self.addRow("Mass range", h)
        self.accuracy = QComboBox()
        self.accuracy.addItems(
            [
                f"{i}{' (fastest)' if i == 0 else ''}"
                f"{' (most accurate)' if i == 8 else ''}"
                for i in range(9)
            ]
        )
        self.addRow("Accuracy", self.accuracy)
        self.detector = QComboBox()
        self.detector.addItems(DETECTORS)
        self.addRow("Detector", self.detector)
        self.ppp = QComboBox()
        self.ppp.addItems([str(p) for p in POINTS_PER_PEAK])
        self.addRow("Points per peak", self.ppp)
        self.egain = QComboBox()
        self.egain.addItem("0")
        self.egain.setToolTip(
            "Electronic gain index - what operators call sensitivity "
            "(higher gain for lower pressure)"
        )
        self.addRow("eGain (sensitivity)", self.egain)
        self.source = QComboBox()
        self.source.addItem("0")
        self.source.setToolTip(
            "Ion source settings set on the RGA (Process Eye uses 5 on Oven 2)"
        )
        self.addRow("Source settings", self.source)

    def settings(self, max_mass: int) -> ScanSettings:
        """The settings shown. Raises ValueError if they are not valid."""
        s = ScanSettings(
            first_mass=self.first.value(),
            last_mass=self.last.value(),
            accuracy=self.accuracy.currentIndex(),
            points_per_peak=int(self.ppp.currentText()),
            egain=self.egain.currentIndex(),
            source=self.source.currentIndex(),
            detector=self.detector.currentIndex(),
        )
        s.validate(max_mass)
        return s

    def load(self, s: ScanSettings) -> None:
        self.first.setValue(s.first_mass)
        self.last.setValue(s.last_mass)
        self.accuracy.setCurrentIndex(s.accuracy)
        self.detector.setCurrentIndex(s.detector)
        self.ppp.setCurrentText(str(s.points_per_peak))
        self.egain.setCurrentIndex(min(s.egain, self.egain.count() - 1))
        if self.source.count() <= s.source:
            self.source.addItems(
                [str(i) for i in range(self.source.count(), s.source + 1)]
            )
        self.source.setCurrentIndex(s.source)

    def limit_to(self, st: DeviceState) -> None:
        """Offer only the masses, gains, source sets and detectors the RGA has."""
        _limit(self.source, self.egain, self.detector, st)
        self.first.setMaximum(st.max_mass)
        self.last.setMaximum(st.max_mass)


def parse_masses(text: str) -> tuple[int, ...]:
    """'2, 18 28;44' -> (2, 18, 28, 44). Raises ValueError on anything else."""
    parts = [p for p in text.replace(";", ",").replace(" ", ",").split(",") if p]
    try:
        return tuple(int(p) for p in parts)
    except ValueError:
        raise ValueError(f"masses must be whole numbers, got {text!r}") from None


class PeakJumpForm(QFormLayout):
    """Peak jump settings. ``single`` (leak check) offers one mass only."""

    def __init__(self, single: bool) -> None:
        super().__init__()
        self.single = single
        if single:
            self.mass = QSpinBox(minimum=1, maximum=200, value=LEAK_MASS)
            self.mass.setToolTip("Usually 4 (helium)")
            self.addRow("Mass", self.mass)
        else:
            self.masses = QLineEdit(", ".join(map(str, TREND_DEFAULT_MASSES)))
            self.masses.setToolTip(
                "Whole masses, comma separated. 2 H2, 18 H2O, 28 N2/CO, "
                "32 O2, 44 CO2, 55/57/69 hydrocarbons"
            )
            self.addRow("Masses", self.masses)
        self.accuracy = QComboBox()
        self.accuracy.addItems([str(i) for i in range(9)])
        self.accuracy.setCurrentIndex(2 if single else 5)
        self.accuracy.setToolTip("Lower is faster; leak check wants fast updates")
        self.addRow("Accuracy", self.accuracy)
        self.filter = QComboBox()
        self.filter.addItems(FILTER_MODES)
        self.filter.setCurrentText("PeakMax")
        self.filter.setToolTip(
            "PeakCenter: one point at the nominal mass. PeakMax: max over the "
            "central ½ AMU. PeakAverage: mean over the central ¼ AMU."
        )
        self.addRow("Filter", self.filter)
        self.detector = QComboBox()
        self.detector.addItems(DETECTORS)
        self.detector.setCurrentIndex(3)
        self.addRow("Detector", self.detector)
        self.egain = QComboBox()
        self.egain.addItem("0")
        self.addRow("eGain (sensitivity)", self.egain)
        self.source = QComboBox()
        self.source.addItem("0")
        self.addRow("Source settings", self.source)

    def settings(self, max_mass: int) -> PeakJumpSettings:
        masses = (
            (self.mass.value(),) if self.single else parse_masses(self.masses.text())
        )
        s = PeakJumpSettings(
            masses=masses,
            accuracy=self.accuracy.currentIndex(),
            egain=self.egain.currentIndex(),
            source=self.source.currentIndex(),
            detector=self.detector.currentIndex(),
            filter_mode=self.filter.currentText(),
        )
        s.validate(max_mass)
        return s

    def copy_common(self, s: ScanSettings) -> None:
        """Take detector, eGain and source from the analogue settings."""
        self.detector.setCurrentIndex(s.detector)
        if s.egain < self.egain.count():
            self.egain.setCurrentIndex(s.egain)
        if s.source < self.source.count():
            self.source.setCurrentIndex(s.source)

    def limit_to(self, st: DeviceState) -> None:
        _limit(self.source, self.egain, self.detector, st)
        if self.single:
            self.mass.setMaximum(st.max_mass)


def _limit(
    source: QComboBox, egain: QComboBox, detector: QComboBox, st: DeviceState
) -> None:
    labels = [
        f"{i}: {st.source_names[i]}" if i < len(st.source_names) else str(i)
        for i in range(st.num_sources)
    ]
    if [source.itemText(i) for i in range(source.count())] != labels:
        keep = source.currentIndex()
        source.clear()
        source.addItems(labels)
        source.setCurrentIndex(min(max(keep, 0), len(labels) - 1))
    if egain.count() != st.num_egains:
        egain.clear()
        egain.addItems([str(i) for i in range(st.num_egains)])
    fitted = max(1, len(st.detectors))
    for i in range(detector.count()):
        item = detector.model().item(i)  # type: ignore[attr-defined]
        item.setEnabled(i < fitted)
