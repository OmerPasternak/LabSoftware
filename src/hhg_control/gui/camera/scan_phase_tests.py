"""TEMPORARY scan tests in the camera window: one tab per test, one button each.

1. **Offline check**: simulated camera + simulated motor with injected faults
   (no hardware): STOP/continue, lost motor replies, drift flags, recorder faults.
2. **ROI speed**: camera only, free-running. Frame rate for several centred ROI
   heights (no frames saved), against the USB 3.0 Global Shutter datasheet
   (455 fps at 2560 x 128), and which laser pulses each height could catch.
3. **Benchmark**: camera + TC motor. Short scans for every combination of step
   size, exposure, frames per step (and trigger mode, free-running by default):
   average FPS, efficiency and per-step overhead. With single values and many
   steps per scan it doubles as an endurance run. "Run long scan" is the
   40 steps x 5000 frames preset (free-running, current ROI and exposure).
   Each run writes one JSON report (``benchmark_report.json`` or
   ``long_scan_report.json``) next to its step files.
4. **Motor settle**: TC motor only. Recommends the lab-wide settle time from
   the actuator's position readback (``hhg_control.scan.settle_test``).
5. **Saved data**: read-only checks of a measurement folder: why steps failed
   pixel verification (``hhg_control.camera.analysis.pixel_diagnosis``) and
   whether the first frames after a move differ (``hhg_control.scan.settle_check``).

Plus the plan B tabs **Disk speed** and **Triggered ROI** (``saving_tests.py``;
logic in ``hhg_control.scan.disk_speed`` and ``triggered_roi``). Remove them
with this dialog: ``saving_tests.py``, ``disk_speed.py``, ``triggered_roi.py``.

Remove once scans are validated: delete this file, ``hhg_control/scan/phase_tests.py``,
``benchmark.py``, ``settle_test.py``, ``roi_speed.py``, ``settle_check.py``, ``BenchmarkTask``
and ``RoiSpeedTask`` in ``workers.py``, the "Tests" button and the TEMPORARY section of
``CameraMainWindow``. Keep ``pixel_diagnosis`` (a general saved-data tool).
"""

from __future__ import annotations

import math
import re
import threading
from pathlib import Path

from PyQt6.QtCore import QObject, Qt, QThread, pyqtSignal
from PyQt6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QFileDialog, QGridLayout, QHBoxLayout, QLabel,
    QLineEdit, QPushButton, QSpinBox, QTableWidget, QTableWidgetItem, QTabWidget, QTextEdit, QVBoxLayout,
    QWidget,
)

from hhg_control.camera.drivers.base_camera import TriggerMode

from .motor_axis import MotorCallTask

TABLE_COLUMNS = (
    ("trigger", "Trigger", "{}"), ("step_um", "Step µm", "{:g}"), ("exposure_ms", "Exp ms", "{:g}"),
    ("frames_per_step", "Frames", "{}"), ("average_fps", "Avg FPS", "{:.1f}"),
    ("recording_fps", "Rec FPS", "{:.1f}"), ("efficiency_pct", "Eff %", "{:.0f}"),
    ("overhead_per_step_s", "Overhead s", "{:.3f}"), ("status", "Status", "{}"),
)
ROI_COLUMNS = (
    ("rows", "Rows", "{}"), ("measured_fps", "Measured fps", "{:.0f}"), ("frame_time_ms", "Frame ms", "{:.2f}"),
    ("datasheet_fps", "Datasheet fps", "{:.0f}"), ("every_nth_pulse_1000hz", "1 kHz: every n-th", "{}"),
    ("triggered_fps_1000hz", "1 kHz fps", "{:.0f}"), ("every_nth_pulse_500hz", "500 Hz: every n-th", "{}"),
    ("triggered_fps_500hz", "500 Hz fps", "{:.0f}"),
)


def parse_numbers(text: str) -> list[float]:
    """Parse '0, 10 100' style lists; raises ValueError on anything else."""
    parts = [part for part in re.split(r"[,\s;]+", text.strip()) if part]
    if not parts:
        raise ValueError("Enter at least one value.")
    return [float(part) for part in parts]


def _fill_row(table: QTableWidget, columns, row: dict) -> None:
    index = table.rowCount()
    table.insertRow(index)
    for column, (key, _title, fmt) in enumerate(columns):
        value = row.get(key, "")
        try:
            text = "n/a" if isinstance(value, float) and not math.isfinite(value) else fmt.format(value)
        except (TypeError, ValueError):
            text = str(value)
        table.setItem(index, column, QTableWidgetItem(text))
    table.resizeColumnsToContents()


def _table(columns) -> QTableWidget:
    table = QTableWidget(0, len(columns))
    table.setHorizontalHeaderLabels([title for _, title, _ in columns])
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.verticalHeader().setVisible(False)
    return table


def _intro(text: str) -> QLabel:
    label = QLabel(text)
    label.setWordWrap(True)
    label.setStyleSheet("color: #495057;")
    return label


class OfflineCheckTask(QThread):
    """Run the offline check off the GUI thread."""

    progress = pyqtSignal(str)
    done = pyqtSignal(dict)
    failed = pyqtSignal(str)

    def __init__(self, base_dir: Path) -> None:
        super().__init__()
        self.base_dir = base_dir

    def run(self) -> None:
        from hhg_control.scan.phase_tests import run_phase1

        try:
            self.done.emit(run_phase1(self.base_dir, progress=self.progress.emit))
        except Exception as exc:
            self.failed.emit(f"{type(exc).__name__}: {exc}")


class _ProgressRelay(QObject):
    """Carry progress text from worker threads to the dialog (queued signal)."""

    message = pyqtSignal(str)


class ScanPhaseTestsDialog(QDialog):
    """Non-modal window: one tab per test, a shared status line at the bottom."""

    def __init__(self, main_window) -> None:
        super().__init__(main_window)
        self.main_window = main_window
        self.offline_task: OfflineCheckTask | None = None
        self.analysis_task: MotorCallTask | None = None
        self.setWindowTitle("Scan tests (temporary)")
        self.resize(760, 560)
        layout = QVBoxLayout(self)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, stretch=1)
        self._relay = _ProgressRelay()
        self._relay.message.connect(lambda text: self.lbl_result.setText(text))
        self._build_offline_tab()
        self._build_roi_tab()
        self._build_benchmark_tab()
        self._build_settle_tab()
        self._build_saved_data_tab()
        from .saving_tests import SavingTestTabs  # plan B: "Disk speed" and "Triggered ROI" tabs

        self.saving_tests = SavingTestTabs(self)
        self.lbl_result = QLabel("Pick a tab and press its button. STOP in the main window stops camera tests.")
        self.lbl_result.setWordWrap(True)
        self.lbl_result.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.lbl_result)
        self._update_estimate()

    # ---- tabs -----------------------------------------------------------------
    def _build_offline_tab(self) -> None:
        tab = QWidget()
        lay = QVBoxLayout(tab)
        lay.addWidget(_intro("No hardware. The simulated camera and motor run real scans with injected faults: "
                             "STOP and continue, a lost motor reply, stage drift and a camera recorder fault. "
                             "Every case must PASS."))
        self.btn_offline = QPushButton("Run offline check")
        self.btn_offline.clicked.connect(self._run_offline)
        lay.addWidget(self.btn_offline)
        lay.addStretch(1)
        self.tabs.addTab(tab, "1. Offline check")

    def _build_roi_tab(self) -> None:
        tab = QWidget()
        lay = QGridLayout(tab)
        lay.addWidget(_intro("Camera only, free-running, no frames saved (like live view). For each height the "
                             "ROI is centred on the sensor with the current X range; the ROI is restored "
                             "afterwards. Datasheet: 455 fps at 2560 x 128 (USB 3.0, Global Shutter). Press GO "
                             "first."), 0, 0, 1, 4)
        lay.addWidget(QLabel("ROI heights (rows):"), 1, 0)
        self.txt_roi_rows = QLineEdit("128, 112, 96, 80, 64, 56, 48")
        lay.addWidget(self.txt_roi_rows, 1, 1)
        lay.addWidget(QLabel("Frames per height:"), 1, 2)
        self.spn_roi_frames = QSpinBox()
        self.spn_roi_frames.setRange(10, 10000)
        self.spn_roi_frames.setValue(500)
        lay.addWidget(self.spn_roi_frames, 1, 3)
        self.btn_roi_speed = QPushButton("Run ROI speed test")
        self.btn_roi_speed.setStyleSheet("font-weight: bold; padding: 5px;")
        self.btn_roi_speed.clicked.connect(self._run_roi_speed)
        lay.addWidget(self.btn_roi_speed, 2, 3)
        self.roi_table = _table(ROI_COLUMNS)
        lay.addWidget(self.roi_table, 3, 0, 1, 4)
        self.tabs.addTab(tab, "2. ROI speed")

    def _build_benchmark_tab(self) -> None:
        tab = QWidget()
        b = QGridLayout(tab)
        b.addWidget(_intro("Camera + TC motor (press GO first). Every combination is a short scan from the "
                           "motor's current position, using the main window's ROI, header and folder. For an "
                           "endurance run, enter one value per field and many steps per scan."), 0, 0, 1, 4)
        b.addWidget(QLabel("Step sizes (µm):"), 1, 0)
        self.txt_steps = QLineEdit("0, 10, 100")
        self.txt_steps.setToolTip("0 = stationary: measures the fixed overhead without motion between steps.")
        b.addWidget(self.txt_steps, 1, 1)
        b.addWidget(QLabel("Exposures (ms):"), 1, 2)
        self.txt_exposures = QLineEdit("0.5, 2")
        b.addWidget(self.txt_exposures, 1, 3)
        b.addWidget(QLabel("Frames per step:"), 2, 0)
        self.txt_frames = QLineEdit("500, 3000")
        b.addWidget(self.txt_frames, 2, 1)
        b.addWidget(QLabel("Steps per scan:"), 2, 2)
        self.spn_steps_per_run = QSpinBox()
        self.spn_steps_per_run.setRange(2, 1000)
        self.spn_steps_per_run.setValue(3)
        b.addWidget(self.spn_steps_per_run, 2, 3)
        self.chk_free = QCheckBox("Free-running")
        self.chk_free.setChecked(True)
        self.chk_triggered = QCheckBox("Triggered (external trigger must be running)")
        # Free-running only by default: the external trigger source is not always on.
        self.chk_triggered.setChecked(False)
        self.chk_triggered.setToolTip("Tick only when the laser system's trigger output is running.")
        b.addWidget(self.chk_free, 3, 0)
        b.addWidget(self.chk_triggered, 3, 1, 1, 3)
        self.lbl_estimate = QLabel()
        self.lbl_estimate.setStyleSheet("color: #495057;")
        b.addWidget(self.lbl_estimate, 4, 0, 1, 3)
        self.btn_benchmark = QPushButton("Run benchmark")
        self.btn_benchmark.setStyleSheet("font-weight: bold; padding: 5px;")
        self.btn_benchmark.clicked.connect(self._run_benchmark)
        b.addWidget(self.btn_benchmark, 4, 3)
        self.table = _table(TABLE_COLUMNS)
        b.addWidget(self.table, 5, 0, 1, 4)
        b.addWidget(_intro("Long scan: 40 steps × 5000 frames, free-running, at the main window's exposure and "
                           "ROI, from the motor's current position. Checks free disk space first (full sensor "
                           "width can need 100+ GB)."), 6, 0, 1, 4)
        b.addWidget(QLabel("Long-scan step (µm):"), 7, 0)
        self.cmb_long_step = QComboBox()
        for step_um in (0, 10, 100):
            self.cmb_long_step.addItem(f"{step_um:g}", step_um)
        self.cmb_long_step.setCurrentIndex(1)
        b.addWidget(self.cmb_long_step, 7, 1)
        self.btn_long_scan = QPushButton("Run long scan")
        self.btn_long_scan.setStyleSheet("font-weight: bold; padding: 5px;")
        self.btn_long_scan.clicked.connect(self._run_long_scan)
        b.addWidget(self.btn_long_scan, 7, 3)
        self._last_recording_fps: float | None = None
        for widget in (self.txt_steps, self.txt_exposures, self.txt_frames):
            widget.textChanged.connect(self._update_estimate)
        self.spn_steps_per_run.valueChanged.connect(self._update_estimate)
        self.chk_free.toggled.connect(self._update_estimate)
        self.chk_triggered.toggled.connect(self._update_estimate)
        self.tabs.addTab(tab, "3. Benchmark")

    def _build_settle_tab(self) -> None:
        tab = QWidget()
        st = QGridLayout(tab)
        st.addWidget(_intro("TC motor only. Moves out and back from the current position and reads the position "
                            "right after arrival. Recommends the shortest settle time whose average position "
                            "error stays within the tolerance."), 0, 0, 1, 4)
        st.addWidget(QLabel("Step sizes (µm):"), 1, 0)
        self.txt_settle_steps = QLineEdit("1, 10, 100")
        st.addWidget(self.txt_settle_steps, 1, 1)
        st.addWidget(QLabel("Tolerance (µm):"), 1, 2)
        self.spn_settle_tol_um = QDoubleSpinBox()
        self.spn_settle_tol_um.setRange(0.01, 10.0)
        self.spn_settle_tol_um.setDecimals(2)
        self.spn_settle_tol_um.setValue(0.10)
        self.spn_settle_tol_um.setToolTip("Default 0.1 µm: the stage's minimum incremental motion "
                                          "(actuator position, not delay).")
        st.addWidget(self.spn_settle_tol_um, 1, 3)
        st.addWidget(QLabel("Repeats per size:"), 2, 0)
        self.spn_settle_repeats = QSpinBox()
        self.spn_settle_repeats.setRange(1, 50)
        self.spn_settle_repeats.setValue(5)
        st.addWidget(self.spn_settle_repeats, 2, 1)
        st.addWidget(QLabel("Watch window (s):"), 2, 2)
        self.spn_settle_window = QDoubleSpinBox()
        self.spn_settle_window.setRange(0.5, 30.0)
        self.spn_settle_window.setDecimals(1)
        self.spn_settle_window.setValue(2.0)
        st.addWidget(self.spn_settle_window, 2, 3)
        self.btn_settle = QPushButton("Find settle time")
        self.btn_settle.setStyleSheet("font-weight: bold; padding: 5px;")
        self.btn_settle.clicked.connect(self._toggle_settle_test)
        st.addWidget(self.btn_settle, 3, 3)
        st.setRowStretch(4, 1)
        self._settle_stop = threading.Event()
        self._settle_running = False
        self.tabs.addTab(tab, "4. Motor settle")

    def _build_saved_data_tab(self) -> None:
        tab = QWidget()
        lay = QGridLayout(tab)
        lay.addWidget(_intro("Read-only checks of saved measurements; nothing in the folder is changed.\n"
                             "• Check failed files: explains steps whose pixel verification FAILED.\n"
                             "• Settle check from camera frames: do the first frames after a move differ "
                             "from the later ones? (Use a benchmark or scan folder.)"), 0, 0, 1, 4)
        lay.addWidget(QLabel("Folder:"), 1, 0)
        self.txt_data_folder = QLineEdit(self.main_window.txt_storage_dir.text())
        lay.addWidget(self.txt_data_folder, 1, 1, 1, 2)
        browse = QPushButton("Browse")
        browse.clicked.connect(self._browse_data_folder)
        lay.addWidget(browse, 1, 3)
        self.btn_check_files = QPushButton("Check failed files")
        self.btn_check_files.clicked.connect(self._run_pixel_diagnosis)
        lay.addWidget(self.btn_check_files, 2, 2)
        self.btn_settle_check = QPushButton("Settle check from camera frames")
        self.btn_settle_check.clicked.connect(self._run_camera_settle_check)
        lay.addWidget(self.btn_settle_check, 2, 3)
        self.txt_data_result = QTextEdit()
        self.txt_data_result.setReadOnly(True)
        self.txt_data_result.setStyleSheet("font-family: Consolas, monospace; font-size: 10px;")
        lay.addWidget(self.txt_data_result, 3, 0, 1, 4)
        self.tabs.addTab(tab, "5. Saved data")

    # ---- shared -------------------------------------------------------------
    def is_busy(self) -> bool:
        return (self.offline_task is not None or self.analysis_task is not None
                or self.saving_tests.is_busy())

    def _modes(self) -> list[TriggerMode]:
        modes = []
        if self.chk_free.isChecked():
            modes.append(TriggerMode.AUTO_SEQUENCE)
        if self.chk_triggered.isChecked():
            modes.append(TriggerMode.EXTERNAL_EXPOSURE_START)
        return modes

    def _settings(self):
        steps_um = parse_numbers(self.txt_steps.text())
        exposures_ms = parse_numbers(self.txt_exposures.text())
        frames = parse_numbers(self.txt_frames.text())
        if any(f != int(f) or f < 1 for f in frames):
            raise ValueError("Frames per step must be whole numbers >= 1.")
        if any(e <= 0 for e in exposures_ms):
            raise ValueError("Exposures must be positive.")
        if not self._modes():
            raise ValueError("Tick at least one trigger mode.")
        return steps_um, exposures_ms, [int(f) for f in frames]

    def _update_estimate(self, *_args) -> None:
        try:
            steps_um, exposures_ms, frames = self._settings()
        except ValueError as exc:
            self.lbl_estimate.setText(f"Check the settings: {exc}")
            return
        runs = len(steps_um) * len(exposures_ms) * len(frames) * len(self._modes())
        per_run = self.spn_steps_per_run.value()
        total_frames = sum(frames) * len(steps_um) * len(exposures_ms) * len(self._modes()) * per_run
        roi = self.main_window._entered_roi()
        gib = (roi[2] - roi[0]) * (roi[3] - roi[1]) * 2 * total_frames / 1024**3
        self.lbl_estimate.setText(f"{runs} scans · {runs * per_run} steps · {total_frames:,} frames · "
                                  f"≈{gib:.1f} GiB at the current ROI")

    def measurement_finished(self) -> None:
        """Re-enable camera-test buttons after any measurement worker ends (also on errors)."""
        self.btn_benchmark.setEnabled(True)
        self.btn_long_scan.setEnabled(True)
        self.btn_roi_speed.setEnabled(True)

    # ---- 1. offline check ------------------------------------------------------
    def _run_offline(self) -> None:
        if self.offline_task is not None:
            return
        if self.saving_tests.is_busy():  # it writes a small scan folder: keep it off the drive under test
            self.lbl_result.setText("Wait for the disk test to finish first.")
            return
        base = Path(self.main_window.txt_storage_dir.text().strip()).expanduser() / "scan_offline_checks"
        base.mkdir(parents=True, exist_ok=True)
        self.lbl_result.setText("Offline check running...")
        self.btn_offline.setEnabled(False)
        self.offline_task = OfflineCheckTask(base)
        self.offline_task.progress.connect(self.lbl_result.setText)
        self.offline_task.done.connect(self._on_offline_done)
        self.offline_task.failed.connect(lambda error: self.lbl_result.setText(f"Offline check could not run: {error}"))
        self.offline_task.finished.connect(self._on_offline_finished)
        self.offline_task.start()

    def _on_offline_done(self, report: dict) -> None:
        lines = [f"{'PASS' if case['passed'] else 'FAIL'}  {case['case']}: {case['detail']}"
                 for case in report["cases"]]
        verdict = "Offline check: ALL PASSED" if report["passed"] else "Offline check: FAILURES (see report JSON)"
        self.lbl_result.setText("\n".join([verdict] + lines + [f"Folder: {report['folder']}"]))
        self.main_window._append_log(f"[SCAN TEST] {verdict} ({report['folder']})")

    def _on_offline_finished(self) -> None:
        task, self.offline_task = self.offline_task, None
        if task is not None:
            task.deleteLater()
        self.btn_offline.setEnabled(True)
        if getattr(self.main_window, "_closing", False):
            self.main_window.close()

    # ---- 2. ROI speed -------------------------------------------------------------
    def _run_roi_speed(self) -> None:
        try:
            heights = [int(h) for h in parse_numbers(self.txt_roi_rows.text())]
        except ValueError as exc:
            self.lbl_result.setText(f"Check the ROI heights: {exc}")
            return
        if self.main_window.start_roi_speed_test(heights, self.spn_roi_frames.value()):
            self.roi_table.setRowCount(0)
            self.btn_roi_speed.setEnabled(False)
            self.lbl_result.setText("ROI speed test running...")

    def add_roi_row(self, row: dict) -> None:
        _fill_row(self.roi_table, ROI_COLUMNS, row)

    def roi_speed_finished(self, text: str) -> None:
        self.btn_roi_speed.setEnabled(True)
        self.lbl_result.setText(text)
        self.show()
        self.raise_()

    # ---- 3. benchmark -------------------------------------------------------------
    def _run_benchmark(self) -> None:
        try:
            steps_um, exposures_ms, frames = self._settings()
        except ValueError as exc:
            self.lbl_result.setText(f"Check the settings: {exc}")
            return
        started = self.main_window.start_benchmark(
            [s / 1000.0 for s in steps_um], [e / 1000.0 for e in exposures_ms], frames,
            self.spn_steps_per_run.value(), self._modes(),
        )
        if started:
            self.table.setRowCount(0)
            self.btn_benchmark.setEnabled(False)
            self.btn_long_scan.setEnabled(False)
            self.lbl_result.setText("Benchmark running...")

    def _run_long_scan(self) -> None:
        step_um = float(self.cmb_long_step.currentData())
        if self.main_window.start_long_scan(step_um / 1000.0, self._last_recording_fps):
            self.table.setRowCount(0)
            self.btn_benchmark.setEnabled(False)
            self.btn_long_scan.setEnabled(False)
            self.lbl_result.setText("Long scan running...")

    def add_benchmark_row(self, row: dict) -> None:
        fps = row.get("recording_fps")
        if row.get("status") == "ok" and isinstance(fps, float) and math.isfinite(fps) and fps > 0:
            self._last_recording_fps = fps  # refines the next long-scan time estimate
        _fill_row(self.table, TABLE_COLUMNS, row)

    def benchmark_finished(self, result: dict) -> None:
        from hhg_control.scan.benchmark import best_row, format_long_scan

        self.btn_benchmark.setEnabled(True)
        self.btn_long_scan.setEnabled(True)
        if result.get("preset") == "long_scan":
            text = format_long_scan(result)
        else:
            best = best_row(result.get("rows", []))
            best_text = (f" Best efficiency {best['efficiency_pct']:.0f}% ({best['trigger']}, "
                         f"{best['step_um']:g} µm, {best['exposure_ms']:g} ms, {best['frames_per_step']} frames)."
                         if best else "")
            text = f"Benchmark {result.get('state')}.{best_text}"
        self.lbl_result.setText(f"{text}\nReport: {result.get('report', result.get('folder', ''))}")
        self.txt_data_folder.setText(str(result.get("folder", self.txt_data_folder.text())))
        self.show()
        self.raise_()

    # ---- 4. motor settle -------------------------------------------------------
    def _toggle_settle_test(self) -> None:
        if self._settle_running:
            self._settle_stop.set()
            self.btn_settle.setText("Stopping...")
            return
        try:
            steps_um = parse_numbers(self.txt_settle_steps.text())
        except ValueError as exc:
            self.lbl_result.setText(f"Check the settle settings: {exc}")
            return
        self._settle_stop.clear()
        task = self.main_window.start_settle_test(
            [s / 1000.0 for s in steps_um], self.spn_settle_tol_um.value() / 1000.0,
            self.spn_settle_repeats.value(), self.spn_settle_window.value(),
            stop_check=self._settle_stop.is_set, progress=self._relay.message.emit,
        )
        if task is None:
            return
        self._settle_running = True
        self.btn_settle.setText("Stop settle test")
        self.lbl_result.setText("Settle test running...")
        task.finished.connect(self._on_settle_finished)

    def _on_settle_finished(self) -> None:
        self._settle_running = False
        self.btn_settle.setText("Find settle time")

    def show_settle_result(self, text: str) -> None:
        self.lbl_result.setText(text)
        self.show()
        self.raise_()

    # ---- 5. saved data ------------------------------------------------------------
    def _browse_data_folder(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "Measurement folder", self.txt_data_folder.text())
        if chosen:
            self.txt_data_folder.setText(chosen)

    def _start_analysis(self, label: str, call, on_done) -> None:
        if self.analysis_task is not None:
            return
        folder = Path(self.txt_data_folder.text().strip()).expanduser()
        if not folder.exists():
            self.txt_data_result.setPlainText(f"Folder not found: {folder}")
            return
        self.btn_check_files.setEnabled(False)
        self.btn_settle_check.setEnabled(False)
        self.txt_data_result.setPlainText(f"{label} running on {folder} ...")
        task = MotorCallTask(lambda: call(folder), label)
        task.succeeded.connect(on_done)
        task.failed.connect(lambda error: self.txt_data_result.setPlainText(f"{label} failed: {error}"))
        task.finished.connect(self._on_analysis_finished)
        self.analysis_task = task
        task.start()

    def _on_analysis_finished(self) -> None:
        task, self.analysis_task = self.analysis_task, None
        if task is not None:
            task.deleteLater()
        self.btn_check_files.setEnabled(True)
        self.btn_settle_check.setEnabled(True)
        if getattr(self.main_window, "_closing", False):
            self.main_window.close()

    def _run_pixel_diagnosis(self) -> None:
        from hhg_control.camera.analysis.pixel_diagnosis import diagnose_folder

        self._start_analysis("Check failed files", diagnose_folder, self._show_pixel_diagnosis)

    def _show_pixel_diagnosis(self, reports: list) -> None:
        from hhg_control.camera.analysis.pixel_diagnosis import format_reports

        text = format_reports(reports)
        self.txt_data_result.setPlainText(text)
        self.main_window._append_log(f"[SAVED DATA] {text.splitlines()[0] if text else ''}")

    def _run_camera_settle_check(self) -> None:
        from hhg_control.scan.settle_check import camera_settle_check

        self._start_analysis("Settle check from camera frames",
                             lambda folder: camera_settle_check([folder], progress=self._relay.message.emit),
                             self._show_camera_settle_check)

    def _show_camera_settle_check(self, result: dict) -> None:
        from hhg_control.scan.settle_check import format_settle_check

        text = format_settle_check(result)
        self.txt_data_result.setPlainText(text)
        self.main_window._append_log(f"[SAVED DATA] {text.splitlines()[0]}")
