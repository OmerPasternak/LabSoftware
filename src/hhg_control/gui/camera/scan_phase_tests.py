"""TEMPORARY scan tests in the camera window: three buttons.

1. **Offline check**: simulated camera + simulated motor with injected faults
   (no hardware). Proves STOP/continue, lost motor replies, drift flags and
   recorder faults are handled before the real instruments are used.
2. **Benchmark**: the real camera and TC motor (press GO first). Short scans
   from the motor's current position for every combination of step size,
   exposure, frames per step and trigger mode (free / triggered), reporting
   average FPS, recording FPS, efficiency and per-step overhead.
3. **Settle time**: TC motor only. Moves of several sizes out and back from
   the current position, reading the position right after confirmed arrival,
   and recommends the shortest settle time whose average position error stays
   within the tolerance (``hhg_control.scan.settle_test``).

Remove once scans are validated: delete this file, ``hhg_control/scan/phase_tests.py``,
``hhg_control/scan/benchmark.py``, ``hhg_control/scan/settle_test.py``, ``BenchmarkTask`` in ``workers.py``, the
"Tests" button and the TEMPORARY section of ``CameraMainWindow``.
"""

from __future__ import annotations

import math
import re
from pathlib import Path

import threading

from PyQt6.QtCore import QObject, Qt, QThread, pyqtSignal
from PyQt6.QtWidgets import (
    QAbstractItemView, QCheckBox, QDialog, QDoubleSpinBox, QGridLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QSpinBox, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from hhg_control.camera.drivers.base_camera import TriggerMode

TABLE_COLUMNS = (
    ("trigger", "Trigger", "{}"), ("step_um", "Step µm", "{:g}"), ("exposure_ms", "Exp ms", "{:g}"),
    ("frames_per_step", "Frames", "{}"), ("average_fps", "Avg FPS", "{:.1f}"),
    ("recording_fps", "Rec FPS", "{:.1f}"), ("efficiency_pct", "Eff %", "{:.0f}"),
    ("overhead_per_step_s", "Overhead s", "{:.3f}"), ("status", "Status", "{}"),
)


def parse_numbers(text: str) -> list[float]:
    """Parse '0, 10 100' style lists; raises ValueError on anything else."""
    parts = [part for part in re.split(r"[,\s;]+", text.strip()) if part]
    if not parts:
        raise ValueError("Enter at least one value.")
    return [float(part) for part in parts]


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
    """Carry progress text from the motor worker thread to the dialog (queued signal)."""

    message = pyqtSignal(str)


class ScanPhaseTestsDialog(QDialog):
    """Non-modal window: offline check, benchmark settings and a results table."""

    def __init__(self, main_window) -> None:
        super().__init__(main_window)
        self.main_window = main_window
        self.offline_task: OfflineCheckTask | None = None
        self.setWindowTitle("Scan tests (temporary)")
        self.resize(720, 620)
        layout = QVBoxLayout(self)

        offline = QGroupBox("1. Offline check — no hardware")
        o = QHBoxLayout(offline)
        o.addWidget(QLabel("Simulated camera and motor with injected faults:\nSTOP + continue, lost motor "
                           "reply, stage drift, recorder fault."), stretch=1)
        self.btn_offline = QPushButton("Run offline check")
        self.btn_offline.clicked.connect(self._run_offline)
        o.addWidget(self.btn_offline)
        layout.addWidget(offline)

        bench = QGroupBox("2. Benchmark — camera + TC motor (press GO in the main window first)")
        b = QGridLayout(bench)
        b.addWidget(QLabel("Every combination below is a short scan from the motor's current position. "
                           "Uses the main window's ROI, header and folder."), 0, 0, 1, 4)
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
        self.spn_steps_per_run.setRange(2, 100)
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
        layout.addWidget(bench)

        settle = QGroupBox("3. Settle time — TC motor only")
        st = QGridLayout(settle)
        intro = QLabel("Moves out and back from the current position and reads the position right after "
                       "arrival. Recommends the shortest settle time whose average position error stays "
                       "within the tolerance.")
        intro.setWordWrap(True)
        st.addWidget(intro, 0, 0, 1, 4)
        st.addWidget(QLabel("Step sizes (µm):"), 1, 0)
        self.txt_settle_steps = QLineEdit("1, 10, 100")
        st.addWidget(self.txt_settle_steps, 1, 1)
        st.addWidget(QLabel("Tolerance (µm):"), 1, 2)
        self.spn_settle_tol_um = QDoubleSpinBox()
        self.spn_settle_tol_um.setRange(0.01, 10.0)
        self.spn_settle_tol_um.setDecimals(2)
        self.spn_settle_tol_um.setValue(0.10)
        self.spn_settle_tol_um.setToolTip("Default 0.1 µm: the stage's minimum incremental motion "
                                          "(about 0.7 fs of delay for a double pass).")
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
        layout.addWidget(settle)
        self._settle_stop = threading.Event()
        self._settle_running = False
        self._relay = _ProgressRelay()
        self._relay.message.connect(lambda text: self.lbl_result.setText(text))
        for widget in (self.txt_steps, self.txt_exposures, self.txt_frames):
            widget.textChanged.connect(self._update_estimate)
        self.spn_steps_per_run.valueChanged.connect(self._update_estimate)
        self.chk_free.toggled.connect(self._update_estimate)
        self.chk_triggered.toggled.connect(self._update_estimate)

        self.table = QTableWidget(0, len(TABLE_COLUMNS))
        self.table.setHorizontalHeaderLabels([title for _, title, _ in TABLE_COLUMNS])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        layout.addWidget(self.table, stretch=2)
        self.lbl_result = QLabel("Results appear here; STOP in the main window stops a benchmark.")
        self.lbl_result.setWordWrap(True)
        self.lbl_result.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.lbl_result)
        self._update_estimate()

    # ---- shared -------------------------------------------------------------
    def is_busy(self) -> bool:
        return self.offline_task is not None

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

    # ---- 1. offline check ------------------------------------------------------
    def _run_offline(self) -> None:
        if self.offline_task is not None:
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

    # ---- 2. benchmark -------------------------------------------------------------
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
            self.lbl_result.setText("Benchmark running...")

    def add_benchmark_row(self, row: dict) -> None:
        index = self.table.rowCount()
        self.table.insertRow(index)
        for column, (key, _title, fmt) in enumerate(TABLE_COLUMNS):
            value = row.get(key, "")
            try:
                text = "n/a" if isinstance(value, float) and not math.isfinite(value) else fmt.format(value)
            except (TypeError, ValueError):
                text = str(value)
            self.table.setItem(index, column, QTableWidgetItem(text))
        self.table.resizeColumnsToContents()

    def benchmark_finished(self, result: dict) -> None:
        from hhg_control.scan.benchmark import best_row

        self.btn_benchmark.setEnabled(True)
        best = best_row(result.get("rows", []))
        best_text = (f" Best efficiency {best['efficiency_pct']:.0f}% ({best['trigger']}, {best['step_um']:g} µm, "
                     f"{best['exposure_ms']:g} ms, {best['frames_per_step']} frames)." if best else "")
        self.lbl_result.setText(f"Benchmark {result.get('state')}.{best_text}\nTable: "
                                f"{Path(result.get('folder', '')) / 'benchmark_results.csv'}")
        self.show()
        self.raise_()

    # ---- 3. settle time -------------------------------------------------------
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

    def measurement_finished(self) -> None:
        """Re-enable the benchmark button after any measurement worker ends (also on errors)."""
        self.btn_benchmark.setEnabled(True)
