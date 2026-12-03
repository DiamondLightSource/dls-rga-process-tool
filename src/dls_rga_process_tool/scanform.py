"""The scan settings form: widgets <-> ScanSettings, limited to what the RGA has."""

from __future__ import annotations

from PySide6.QtWidgets import QComboBox, QFormLayout, QHBoxLayout, QLabel, QSpinBox

from .model import DETECTORS, POINTS_PER_PEAK, ScanSettings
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
        labels = [
            f"{i}: {st.source_names[i]}" if i < len(st.source_names) else str(i)
            for i in range(st.num_sources)
        ]
        if [self.source.itemText(i) for i in range(self.source.count())] != labels:
            keep = self.source.currentIndex()
            self.source.clear()
            self.source.addItems(labels)
            self.source.setCurrentIndex(min(max(keep, 0), len(labels) - 1))
        if self.egain.count() != st.num_egains:
            self.egain.clear()
            self.egain.addItems([str(i) for i in range(st.num_egains)])
        self.first.setMaximum(st.max_mass)
        self.last.setMaximum(st.max_mass)
        fitted = max(1, len(st.detectors))
        for i in range(self.detector.count()):
            item = self.detector.model().item(i)  # type: ignore[attr-defined]
            item.setEnabled(i < fitted)
