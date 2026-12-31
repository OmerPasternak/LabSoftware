"""Point-and-click window for the LabVIEW vs new-software check.

Five boxes, one per part: plain-HHG dark, plain HHG, TC dark, TC scan, and a
dark with the external trigger. In each box the user adds LabVIEW recordings on
the left (by their header; the ``.bin`` images are found next to it) and
new-software recordings on the right, and presses Compare. The list shows
exactly what will be compared; file names do not matter. The HHG and TC scan
boxes subtract the darks listed in the box to their left, if both programs have
one there.

The window only reads saved files. The work is done by
``parity_check.software_parity_parts`` in a background thread;
the report opens in the browser when it is ready.
"""

from __future__ import annotations

import sys
import webbrowser
from dataclasses import replace
from pathlib import Path

from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QFileDialog, QGridLayout, QGroupBox, QHBoxLayout, QLabel,
    QDialog, QDialogButtonBox, QDoubleSpinBox, QFormLayout, QListWidget, QListWidgetItem, QMainWindow, QPlainTextEdit, QPushButton, QScrollArea,
    QSpinBox, QVBoxLayout, QWidget,
)

from .software_parity import (
    DIFFERENT, FAIL, LABVIEW, NEW, PASS, SOFTWARE_NAMES, LabviewImageKind, ParityOptions,
)
from .software_parity_area import SENSOR_SIZE, LabviewStartNeeded
from .software_parity_parts import (
    DARK_PART_OF, DEFAULT_TRIGGER_HZ, PART_DARK, PART_HHG, PART_TC_DARK, PART_TC_SCAN, PART_TRIGGER, Recording,
    find_recordings, interrupted_folders, run_part, usable_darks,
)

BOXES = (  # part, title, hint, grid row, grid column
    (PART_DARK, "1. Dark", "Laser blocked", 0, 0),
    (PART_HHG, "2. HHG", "Normal HHG", 0, 1),
    (PART_TC_DARK, "3. TC dark", "Laser blocked, TC scan settings", 1, 0),
    (PART_TC_SCAN, "4. TC scan", "Same start, step and number of steps in both programs", 1, 1),
    (PART_TRIGGER, "5. External trigger", "Laser blocked, trigger signal running. Compared like box 1, plus: do "
                                          "the images follow the trigger? Skipped triggers are fine", 2, 0),
)
FILE_FILTERS = {LABVIEW: "LabVIEW header (*.txt *.tcs);;LabVIEW image (*.bin *.pic)",
                NEW: "New-software recording (*.h5)"}
VERDICT_COLORS = {PASS: "#dff3e0", DIFFERENT: "#f9d6d5", FAIL: "#f9d6d5"}
OTHER_VERDICT_COLOR = "#fdf0c8"


class Stopped(Exception):
    """The user pressed Stop or closed the window."""


class CompareTask(QThread):
    """Run one part off the GUI thread. Stopping takes effect at the next progress message."""

    progress = pyqtSignal(str)
    done = pyqtSignal(dict)
    failed = pyqtSignal(str)
    unsure = pyqtSignal(object)  # LabviewStartNeeded: only the user knows which pixels LabVIEW saved

    def __init__(self, part: str, recordings: list[Recording], darks: list[Recording],
                 options: ParityOptions, earlier_reports: tuple[Path, ...] = ()) -> None:
        super().__init__()
        self.part, self.recordings, self.darks, self.options = part, recordings, darks, options
        self.earlier_reports = earlier_reports

    def _log(self, text: str) -> None:
        if self.isInterruptionRequested():
            raise Stopped
        self.progress.emit(str(text))

    def run(self) -> None:
        try:
            results = run_part(self.part, self.recordings, self.darks, options=self.options, log=self._log,
                               earlier_reports=self.earlier_reports)
        except Stopped:
            self.failed.emit("Stopped.")
        except LabviewStartNeeded as question:
            if self.isInterruptionRequested():
                self.failed.emit("Stopped.")
            else:
                self.unsure.emit(question)
        except Exception as exc:  # shown to the user; the data are only read
            self.failed.emit(str(exc) or type(exc).__name__)
        else:
            self.done.emit({key: results[key] for key in ("overall", "scope", "output_dir", "report_html")})


class RecordingList(QWidget):
    """The recordings of one program in one box: add a folder or a file, remove, see what was found."""

    changed = pyqtSignal()
    message = pyqtSignal(str)

    def __init__(self, software: str) -> None:
        super().__init__()
        self.software = software
        self.last_folder = ""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(QLabel(f"<b>{SOFTWARE_NAMES[software]}</b>"))
        self.list = QListWidget()
        self.list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.list.setMinimumHeight(44)
        layout.addWidget(self.list)
        buttons = QHBoxLayout()
        self.btn_folder = QPushButton("Add folder…")
        self.btn_folder.setToolTip("Adds every recording in the folder and its sub-folders.")
        labview = software == LABVIEW
        self.btn_file = QPushButton("Add header…" if labview else "Add file…")
        self.btn_file.setToolTip("Pick the recording's .txt header (.tcs for a TC scan). Its .bin files are found "
                                 "next to it and checked against the size in the header." if labview else
                                 "Pick any .h5 file of a recording to add only that recording.")
        self.btn_remove = QPushButton("Remove")
        self.btn_remove.setToolTip("Removes the selected recordings from the list (or all, if none is selected). "
                                   "The files stay where they are.")
        self.btn_folder.clicked.connect(self.add_folder)
        self.btn_file.clicked.connect(self.add_files)
        self.btn_remove.clicked.connect(self.remove)
        order = (self.btn_file, self.btn_folder) if labview else (self.btn_folder, self.btn_file)
        for button in (*order, self.btn_remove):
            buttons.addWidget(button)
        layout.addLayout(buttons)

    def ask_folder(self) -> str:
        return QFileDialog.getExistingDirectory(self, f"{SOFTWARE_NAMES[self.software]} recording(s)",
                                                self.last_folder)

    def ask_files(self) -> list[str]:
        return QFileDialog.getOpenFileNames(self, f"{SOFTWARE_NAMES[self.software]} recording(s)", self.last_folder,
                                            FILE_FILTERS[self.software])[0]

    def recordings(self) -> list[Recording]:
        return [self.list.item(row).data(Qt.ItemDataRole.UserRole) for row in range(self.list.count())]

    def add_folder(self) -> None:
        folder = self.ask_folder()
        if folder:
            self.add_paths([folder])

    def add_files(self) -> None:
        self.add_paths(self.ask_files())

    def add_paths(self, paths: list[str]) -> None:
        """Add the recordings at these paths; ones already listed are skipped."""
        for path in paths:
            self.last_folder = str(Path(path).parent)
            try:
                found = find_recordings(path, self.software)
            except Exception as exc:  # unreadable or wrong files: tell the user, keep the list
                self.message.emit(str(exc))
                continue
            for folder in interrupted_folders(path) if self.software == NEW else []:
                self.message.emit(f"Skipped {folder}: only interrupted .h5.partial files.")
            listed = {recording.files for recording in self.recordings()}
            for recording in found:
                if recording.files not in listed:
                    item = QListWidgetItem(recording.describe())
                    item.setData(Qt.ItemDataRole.UserRole, recording)
                    item.setToolTip(str(recording.path))
                    self.list.addItem(item)
        self.changed.emit()

    def remove(self) -> None:
        for item in self.list.selectedItems() or [self.list.item(row) for row in range(self.list.count())]:
            self.list.takeItem(self.list.row(item))
        self.changed.emit()


class StartDialog(QDialog):
    """Ask for LabVIEW's ROI start. ``answer``: (x, y) counted from 1, or None for "not sure"."""

    def __init__(self, question: LabviewStartNeeded, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Which camera pixels did LabVIEW save?")
        self.answer: tuple[int, int] | None = None
        layout = QVBoxLayout(self)
        text = QLabel(f"<b>{question.path.name}</b> holds {question.width} x {question.height} pixels, but not which ones, "
                      "and the camera's pixel pattern is too weak to show it.<br><br>What was the ROI start in LabVIEW? "
                      f"Type it as on LabVIEW's panel (for Y 1017, height {question.height}: type 1017).")
        text.setWordWrap(True)
        layout.addWidget(text)
        form = QFormLayout()
        self.spins = []
        for name, saved, sensor, guess in zip(("X start", "Y start"), (question.width, question.height), SENSOR_SIZE,
                                              question.guess):
            spin = QSpinBox()
            spin.setRange(1, max(1, sensor - saved + 1))
            spin.setValue(guess)
            self.spins.append(spin)
            form.addRow(name, spin)
        layout.addLayout(form)
        buttons = QDialogButtonBox()
        self.btn_use = buttons.addButton("Use these", QDialogButtonBox.ButtonRole.AcceptRole)
        self.btn_unsure = buttons.addButton("Not sure", QDialogButtonBox.ButtonRole.ActionRole)
        self.btn_unsure.setToolTip("Compares with the tool's own guess; the report then says that this is not confirmed.")
        self.btn_cancel = buttons.addButton("Cancel", QDialogButtonBox.ButtonRole.RejectRole)
        self.btn_use.clicked.connect(self.use)
        self.btn_unsure.clicked.connect(self.accept)
        self.btn_cancel.clicked.connect(self.reject)
        layout.addWidget(buttons)

    def use(self) -> None:
        self.answer = (self.spins[0].value(), self.spins[1].value())
        self.accept()


class PartBox(QGroupBox):
    """One part: both programs' recordings, a Compare button and the last verdict."""

    compare = pyqtSignal(str)

    def __init__(self, part: str, title: str, hint: str) -> None:
        super().__init__(title)
        self.part = part
        self.report: Path | None = None
        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        top.addWidget(QLabel(hint))
        top.addStretch(1)
        layout.addLayout(top)
        columns = QHBoxLayout()
        self.lists = {software: RecordingList(software) for software in (LABVIEW, NEW)}
        for widget in self.lists.values():
            widget.changed.connect(self.refresh)
            columns.addWidget(widget)
        layout.addLayout(columns)
        self.chk_darks = QCheckBox()
        self.chk_darks.setChecked(True)
        self.chk_darks.setVisible(part in DARK_PART_OF)
        layout.addWidget(self.chk_darks)
        self.spn_rate = QDoubleSpinBox()  # shown only in the external-trigger box
        if part == PART_TRIGGER:
            self.spn_rate.setRange(0.1, 100_000.0)
            self.spn_rate.setDecimals(1)
            self.spn_rate.setValue(DEFAULT_TRIGGER_HZ)
            self.spn_rate.setSuffix(" Hz")
            top.addWidget(QLabel("Trigger rate"))
            top.addWidget(self.spn_rate)
        row = QHBoxLayout()
        self.btn_compare = QPushButton("Compare")
        self.btn_compare.setStyleSheet("font-weight: bold; padding: 6px;")
        self.btn_compare.clicked.connect(lambda: self.compare.emit(self.part))
        self.lbl_verdict = QLabel("")
        self.lbl_verdict.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.btn_report = QPushButton("Open report")
        self.btn_report.setEnabled(False)
        row.addWidget(self.btn_compare, 1)
        row.addWidget(self.lbl_verdict, 2)
        row.addWidget(self.btn_report)
        layout.addLayout(row)
        self.busy = False
        self.refresh()

    def recordings(self) -> list[Recording]:
        return [recording for widget in self.lists.values() for recording in widget.recordings()]

    def refresh(self) -> None:
        """One program is enough to show the raw look, so that already enables the button."""
        programs = {recording.software for recording in self.recordings()}
        self.btn_compare.setText("Show raw look" if len(programs) == 1 else "Compare")
        self.btn_compare.setEnabled(bool(programs) and not self.busy)

    def set_verdict(self, text: str, color: str = "") -> None:
        self.lbl_verdict.setText(text)
        self.lbl_verdict.setStyleSheet(f"background: {color}; color: #222; padding: 6px; font-weight: bold;"
                                       if color else "")


class ParityWindow(QMainWindow):
    """The five boxes, the one setting they share, and a log."""

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("LabVIEW vs new software")
        self.task: CompareTask | None = None
        self.reports: list[Path] = []  # folders of this window's reports, for the single file with everything
        self.question: LabviewStartNeeded | None = None
        self.closing = False
        central = QWidget()
        scroll = QScrollArea()  # so that nothing is out of reach on a small screen
        scroll.setWidgetResizable(True)
        scroll.setWidget(central)
        self.setCentralWidget(scroll)
        layout = QVBoxLayout(central)

        setting = QHBoxLayout()
        setting.addWidget(QLabel("One LabVIEW .bin holds"))
        self.cmb_image = QComboBox()
        for text, mode in (("one image", "single"), ("the sum of", "sum"), ("the average of", "mean")):
            self.cmb_image.addItem(text, mode)
        self.spn_images = QSpinBox()
        self.spn_images.setRange(2, 100_000)
        self.spn_images.setSuffix(" images")
        self.spn_images.setVisible(False)
        self.cmb_image.currentIndexChanged.connect(lambda index: self.spn_images.setVisible(index > 0))
        setting.addWidget(self.cmb_image)
        setting.addWidget(self.spn_images)
        setting.addWidget(QLabel("(the dark report tells you if this looks wrong; the TC scan does not need it)"))
        setting.addStretch(1)
        layout.addLayout(setting)

        grid = QGridLayout()
        self.boxes: dict[str, PartBox] = {}
        for part, title, hint, row, column in BOXES:
            box = PartBox(part, title, hint)
            box.compare.connect(self.start)
            box.btn_report.clicked.connect(lambda _=False, b=box: self.show_report(b.report))
            for widget in box.lists.values():
                widget.message.connect(self.log)
                widget.changed.connect(self.refresh_darks)
            self.boxes[part] = box
            grid.addWidget(box, row, column, 1, 2 if part == PART_TRIGGER else 1)
        layout.addLayout(grid, 1)

        bottom = QHBoxLayout()
        self.txt_log = QPlainTextEdit()
        self.txt_log.setReadOnly(True)
        self.txt_log.setMaximumBlockCount(2000)
        self.txt_log.setFixedHeight(90)
        self.btn_stop = QPushButton("Stop")
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self.stop)
        bottom.addWidget(self.txt_log, 1)
        bottom.addWidget(self.btn_stop)
        layout.addLayout(bottom)
        self.refresh_darks()
        self.resize(1160, 800)

    # The browser call is a method so that tests can replace it.
    def show_report(self, path: Path | None) -> None:
        if path is not None:
            webbrowser.open(Path(path).resolve().as_uri())

    def log(self, text: str) -> None:
        self.txt_log.appendPlainText(text)

    def refresh_darks(self) -> None:
        """Say in the HHG and TC scan boxes whether their darks are there."""
        for part, dark_part in DARK_PART_OF.items():
            ready = bool(usable_darks(self.boxes[dark_part].recordings()))
            box = self.boxes[part]
            name = self.boxes[dark_part].title()
            box.chk_darks.setEnabled(ready)
            box.chk_darks.setText(f"Subtract the darks of box {name}" if ready
                                  else f"No dark subtraction (box {name} needs one from each program)")

    def options(self) -> ParityOptions:
        mode = self.cmb_image.currentData()
        return ParityOptions(labview_image=LabviewImageKind(mode, 1 if mode == "single" else self.spn_images.value()),
                             trigger_rate_hz=self.boxes[PART_TRIGGER].spn_rate.value())

    # A method so that tests can answer.
    def ask_start(self, question: LabviewStartNeeded) -> StartDialog | None:
        """The answered dialog, or None if the user cancelled."""
        dialog = StartDialog(question, self)
        return dialog if dialog.exec() == QDialog.DialogCode.Accepted else None

    def start(self, part: str, starts: dict | None = None) -> None:
        """Compare one box. ``starts``: the user's answers about LabVIEW's ROI in this comparison so far."""
        if self.task is not None:
            return
        starts = starts or {}
        box = self.boxes[part]
        darks = []
        if part in DARK_PART_OF and box.chk_darks.isEnabled() and box.chk_darks.isChecked():
            darks = self.boxes[DARK_PART_OF[part]].recordings()
        self.txt_log.clear()
        box.set_verdict("working…")
        self.question = None
        self.task = CompareTask(part, box.recordings(), darks, replace(self.options(), labview_starts=starts,
                                                                      ask_labview_start=True), tuple(self.reports))
        self.task.progress.connect(self.log)
        self.task.done.connect(lambda results, b=box: self.finished(b, results))
        self.task.failed.connect(lambda text, b=box: self.stopped(b, text))
        self.task.unsure.connect(lambda question: setattr(self, "question", question))
        self.task.finished.connect(lambda: self.task_ended(part, starts))
        self.set_busy(True)
        self.task.start()

    def set_busy(self, busy: bool) -> None:
        for box in self.boxes.values():
            box.busy = busy
            box.refresh()
        self.btn_stop.setEnabled(busy)

    def finished(self, box: PartBox, results: dict) -> None:
        box.report = Path(results["report_html"])
        self.reports.append(Path(results["output_dir"]))
        box.btn_report.setEnabled(True)
        text = results["overall"] + (f" ({results['scope']})" if results["scope"] else "")
        color = OTHER_VERDICT_COLOR if results["scope"] and results["overall"] == PASS \
            else VERDICT_COLORS.get(results["overall"], OTHER_VERDICT_COLOR)
        box.set_verdict(text, color)
        self.show_report(box.report)

    def stopped(self, box: PartBox, text: str) -> None:
        box.set_verdict("no result", OTHER_VERDICT_COLOR)
        self.log(text)

    def task_ended(self, part: str, starts: dict) -> None:
        self.task = None
        self.set_busy(False)
        question, self.question = self.question, None
        if question is None or self.closing:
            return
        dialog = self.ask_start(question)
        if dialog is None:
            self.stopped(self.boxes[part], "Cancelled: LabVIEW's ROI start is needed to compare the same pixels.")
        else:
            self.start(part, {**starts, (question.width, question.height): dialog.answer})

    def stop(self) -> None:
        if self.task is not None:
            self.task.requestInterruption()
            self.log("Stopping after the current recording…")

    def closeEvent(self, event) -> None:
        """Stop a running comparison and wait for it, so no thread outlives the window."""
        self.closing = True
        if self.task is not None:
            self.task.requestInterruption()
            self.task.wait()
        event.accept()


def main() -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    window = ParityWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
