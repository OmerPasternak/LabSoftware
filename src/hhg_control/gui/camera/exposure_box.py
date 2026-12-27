"""Number box for the camera exposure (ms) that takes what the operator types."""

from __future__ import annotations

from PyQt6.QtCore import QEvent, QLocale, Qt, QTimer
from PyQt6.QtWidgets import QDoubleSpinBox


class ExposureBox(QDoubleSpinBox):
    """A ``QDoubleSpinBox`` in ms without two traps that turned a typed 1 into 10.

    * A comma is a decimal point: "1,0" is 1.0. The PC's number format may use
      the comma for thousands, and Qt then read "1,0" as 10 and "1,00" as 100.
    * Clicking into the box selects its number, so typing replaces it. With the
      cursor in front of "10.00", a typed 1 made 110, which is above the Global
      Shutter limit and was dropped silently. A second click places the cursor;
      a double click selects the whole number too, not only its decimals.
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setLocale(QLocale.c())  # "10.00" on every PC, whatever its number format
        self.lineEdit().installEventFilter(self)

    def validate(self, text: str, position: int):
        return super().validate(text.replace(",", "."), position)

    def valueFromText(self, text: str) -> float:
        return super().valueFromText(text.replace(",", "."))

    def focusInEvent(self, event) -> None:
        super().focusInEvent(event)
        if event.reason() == Qt.FocusReason.MouseFocusReason:
            QTimer.singleShot(0, self.selectAll)  # after the click has placed the cursor

    def eventFilter(self, watched, event) -> bool:
        if watched is self.lineEdit() and event.type() == QEvent.Type.MouseButtonDblClick:
            self.selectAll()
            return True
        return super().eventFilter(watched, event)
