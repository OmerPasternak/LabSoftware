"""TEMPORARY Tests-dialog tabs for plan B: "Disk speed" (B3) and "Triggered ROI" (B1/B2).

Each tab has one button and each run writes one JSON report:

* Disk speed: sustained write speed of the data drive (``hhg_control.scan.disk_speed``).
  No camera; deletes only its own scratch file. Its second button runs the
  stress test (``hhg_control.scan.disk_stress``): the same size written as one
  file per scan step, each read back and checked; deletes only its own files.
* Triggered ROI: tallest ROI that saves every laser pulse at 1000 Hz (500 Hz one
  click away) through the real scan save path, then a soak of the tallest
  passing height (``hhg_control.scan.triggered_roi``). Uses the camera like a
  scan (STOP in the main window stops it); the motor is not used.

Kept out of ``scan_phase_tests.py`` so the dialog only creates
``SavingTestTabs`` (imported lazily there). Remove together with the Tests dialog.
"""

from __future__ import annotations

import threading
from pathlib import Path
from time import perf_counter

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import (
    QButtonGroup, QCheckBox, QDoubleSpinBox, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton,
    QRadioButton, QSpinBox, QTextEdit, QWidget,
)

from .motor_axis import MotorCallTask
from .scan_phase_tests import _fill_row, _intro, _table, parse_numbers
from .workers import ScanSequenceTask

TRIGGERED_COLUMNS = (
    ("rows", "Rows", "{}"), ("passed", "Pass", "{}"), ("captured_fps", "fps", "{:.1f}"),
    ("missed_pulses", "Missed", "{}"), ("fifo_overflows", "FIFO ovf", "{}"), ("integrity_ok", "Verified", "{}"),
    ("queue_peak_pct", "Queue %", "{:.1f}"), ("write_mb_s", "Write MB/s", "{:.0f}"),
    ("data_rate_mb_s", "Data MB/s", "{:.0f}"), ("disk_margin", "Disk margin", "{:.2f}"),
    ("fail_reasons", "Why not", "{}"),
)
ASSUMED_DISK_MB_S = 500.0  # only for the disk test's duration estimate in the confirmation


class TriggeredRoiTask(ScanSequenceTask):
    """Worker for the triggered ROI test; reuses the scan task's STOP and error handling."""

    row_done = pyqtSignal(dict)
    progress = pyqtSignal(str)
    test_done = pyqtSignal(dict)

    def __init__(self, scan_mgr, config, root: Path, disk_report: dict | None) -> None:
        super().__init__(scan_mgr=scan_mgr, exp_name="Triggered ROI", param_name="ROI rows", start_val=0.0,
                         step_size=0.0, num_steps=len(config.heights), num_frames=config.frames_per_height)
        self.config, self.root, self.disk_report = config, root, disk_report

    def run(self) -> None:
        from hhg_control.scan.triggered_roi import run_triggered_roi_test

        try:
            self.acquisition_started = True
            report = run_triggered_roi_test(
                self.scan_mgr, self.config, self.root, disk_report=self.disk_report,
                abort_check=lambda: self._abort_requested, progress=self.progress.emit,
                on_row=lambda row: self.row_done.emit(dict(row)))
            self.test_done.emit(report)
        except Exception as exc:
            self.error_occurred.emit(f"Triggered ROI test: {type(exc).__name__}: {exc}")


class SavingTestTabs:
    """Builds the "Disk speed" and "Triggered ROI" tabs on ``dialog.tabs`` and runs their tests."""

    def __init__(self, dialog) -> None:
        self.dialog = dialog
        self.main_window = dialog.main_window
        self.disk_task: MotorCallTask | None = None
        self._disk_stop = threading.Event()
        self._build_disk_tab()
        self._build_triggered_tab()

    # ---- shared ----------------------------------------------------------------
    def is_busy(self) -> bool:
        """True while the disk test runs (the triggered test is the main window's scan task)."""
        return self.disk_task is not None

    def _root(self) -> Path:
        return Path(self.main_window.txt_storage_dir.text().strip()).expanduser().resolve()

    def _disk_busy_reason(self) -> str | None:
        """Why a disk test must not start now (a measurement would compete for the drive), or None."""
        mw = self.main_window
        if mw._scan_running() or mw._paused_step is not None:
            return "Finish or cut the current measurement first: the test would compete with it for the drive."
        if mw.active_preview_task is not None:
            return "Wait for the current camera command to finish."
        if self.dialog.offline_task is not None:
            return "Wait for the offline check to finish: it writes to the same drive."
        return None

    def _refuse(self, title: str, message: str) -> bool:
        self.main_window._append_log(f"[{title.upper()} BLOCKED] {message}")
        QMessageBox.information(self.dialog, title, message)
        return False

    # ---- disk speed (B3) ----------------------------------------------------------
    def _build_disk_tab(self) -> None:
        tab = QWidget()
        lay = QGridLayout(tab)
        lay.addWidget(_intro(
            "No camera. Writes one scratch file to the data folder's drive in writer-batch chunks, with "
            "fsync at intervals, and logs MB/s over time. The default size (2 x installed RAM, capped by free "
            "space) gets past the Windows RAM cache; the sustained speed is the last half of the run. Only the "
            "test's own scratch file is deleted, also on stop or error. Report: <data folder>/disk_speed_tests."),
            0, 0, 1, 4)
        lay.addWidget(QLabel("Size (GiB):"), 1, 0)
        self.spn_disk_gib = QDoubleSpinBox()
        self.spn_disk_gib.setRange(0.001, 100000.0)
        self.spn_disk_gib.setDecimals(3)
        lay.addWidget(self.spn_disk_gib, 1, 1)
        btn_auto = QPushButton("Default (2 x RAM)")
        btn_auto.clicked.connect(self._set_default_disk_size)
        lay.addWidget(btn_auto, 1, 2)
        self.btn_disk = QPushButton("Run disk speed test")
        self.btn_disk.setStyleSheet("font-weight: bold; padding: 5px;")
        self.btn_disk.clicked.connect(self._toggle_disk_test)
        lay.addWidget(self.btn_disk, 1, 3)
        lay.addWidget(_intro(
            "Stress test: the same size written like a scan, one file per step (5000 frames at the current ROI, "
            "kept within 64 MiB-4 GiB), each fsync'ed, read back and checked byte for byte (the read may come from "
            "the Windows cache, as in a scan). Files stay until the end so the drive fills, then only the test's own "
            "files are deleted. Passes if every file is verified and the slowest full-size file is at least 1.5 x "
            "the camera's free-running data rate at the current width. Use a size well above RAM (e.g. 600 GiB): "
            "a smaller run says nothing about the drive's slow mode."), 2, 0, 1, 3)
        self.btn_stress = QPushButton("Run stress test")
        self.btn_stress.setStyleSheet("font-weight: bold; padding: 5px;")
        self.btn_stress.clicked.connect(self._toggle_stress_test)
        lay.addWidget(self.btn_stress, 2, 3)
        self.txt_disk_result = QTextEdit()
        self.txt_disk_result.setReadOnly(True)
        self.txt_disk_result.setStyleSheet("font-family: Consolas, monospace; font-size: 10px;")
        lay.addWidget(self.txt_disk_result, 3, 0, 1, 4)
        self._set_default_disk_size()
        self.dialog.tabs.addTab(tab, "Disk speed")

    def _set_default_disk_size(self) -> None:
        from hhg_control.scan.disk_speed import default_test_bytes, disk_test_folder

        try:
            size = default_test_bytes(disk_test_folder(self._root()))
        except Exception as exc:  # a sizing hint must never stop the Tests dialog from opening
            self.txt_disk_result.setPlainText(f"Could not size the test from RAM and free space: {exc}")
            self.spn_disk_gib.setValue(32.0)
            return
        self.spn_disk_gib.setValue(max(0.001, size["total_bytes"] / 2**30))
        note = " (capped by free space)" if size["capped"] else ""
        self.txt_disk_result.setPlainText(
            f"Default {size['total_bytes'] / 2**30:.1f} GiB{note}: installed RAM {size['ram_bytes'] / 2**30:.1f} GiB, "
            f"free {size['free_bytes'] / 2**30:.1f} GiB, kept free {size['margin_bytes'] / 2**30:.0f} GiB.")

    def _toggle_disk_test(self) -> None:
        from hhg_control.scan.disk_speed import (
            DiskSpeedRefused, disk_test_folder, drive_of, run_disk_speed_test, writer_chunk_bytes,
        )

        if self.disk_task is not None:
            self._stop_disk_task()
            return
        if (reason := self._disk_busy_reason()) is not None:
            self._refuse("Disk speed test", reason)
            return
        root = self._root()
        total = int(self.spn_disk_gib.value() * 2**30)
        roi = self.main_window._entered_roi()
        minutes = total / (ASSUMED_DISK_MB_S * 1e6) / 60
        answer = QMessageBox.question(
            self.dialog, "Run the disk speed test?",
            f"Write a {total / 2**30:.1f} GiB scratch file to {disk_test_folder(root)} (drive {drive_of(root)}), "
            f"in {writer_chunk_bytes(roi) / 2**20:.2f} MiB chunks; about {minutes:.0f} min at "
            f"{ASSUMED_DISK_MB_S:.0f} MB/s.\n\nThe scratch file is deleted at the end (also on stop or error); "
            "nothing else is touched. The camera and motor are not used.\n\nContinue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._disk_stop.clear()

        def run(progress):
            return run_disk_speed_test(root, total, roi=roi, abort_check=self._disk_stop.is_set, progress=progress)

        self._start_disk_task(run, "Disk speed test", self._on_disk_done, DiskSpeedRefused.__name__)
        self.btn_disk.setText("Stop disk test")
        self.btn_stress.setEnabled(False)
        self.main_window._append_log(f"[DISK TEST] {total / 2**30:.1f} GiB on {drive_of(root)}")

    def _toggle_stress_test(self) -> None:
        from hhg_control.scan.disk_speed import DiskSpeedRefused, disk_test_folder, drive_of
        from hhg_control.scan.disk_stress import required_rate_mb_s, run_disk_stress_test, step_file_bytes

        if self.disk_task is not None:
            self._stop_disk_task()
            return
        if (reason := self._disk_busy_reason()) is not None:
            self._refuse("Disk stress test", reason)
            return
        root = self._root()
        total = int(self.spn_disk_gib.value() * 2**30)
        roi = self.main_window._entered_roi()
        step = step_file_bytes(roi)
        required = required_rate_mb_s(roi)
        minutes = total / (ASSUMED_DISK_MB_S * 1e6) / 60
        answer = QMessageBox.question(
            self.dialog, "Run the disk stress test?",
            f"Write {total / 2**30:.1f} GiB to {disk_test_folder(root)} (drive {drive_of(root)}) as about "
            f"{max(1, round(total / step))} files of {step / 2**30:.2f} GiB, each read back and checked; at least "
            f"{minutes:.0f} min at {ASSUMED_DISK_MB_S:.0f} MB/s (read-back adds time).\n\nPasses if the slowest file "
            f"writes at {required:.0f} MB/s or more. The files are kept until the end, then deleted (also on stop "
            "or error); nothing else is touched. The camera and motor are not used.\n\nContinue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._disk_stop.clear()

        def run(progress):
            return run_disk_stress_test(root, total, roi=roi, abort_check=self._disk_stop.is_set, progress=progress)

        self._start_disk_task(run, "Disk stress test", self._on_stress_done, DiskSpeedRefused.__name__)
        self.btn_stress.setText("Stop stress test")
        self.btn_disk.setEnabled(False)
        self.main_window._append_log(f"[DISK STRESS] {total / 2**30:.1f} GiB on {drive_of(root)}")

    def _start_disk_task(self, run, name: str, on_done, refused_name: str) -> None:
        task = MotorCallTask(run, name, with_progress=True)
        task.progress.connect(lambda text: self.dialog.lbl_result.setText(str(text)))
        task.succeeded.connect(on_done)
        task.failed.connect(lambda error: self._on_disk_failed(error, refused_name))
        task.finished.connect(self._on_disk_finished)
        self.disk_task = task
        self.dialog.lbl_result.setText(f"{name} running...")
        task.start()

    def _stop_disk_task(self) -> None:
        self._disk_stop.set()
        for button in (self.btn_disk, self.btn_stress):
            if button.isEnabled():
                button.setText("Stopping...")

    def _on_stress_done(self, report: dict) -> None:
        from hhg_control.scan.disk_stress import format_stress_report

        text = format_stress_report(report)
        samples = ["", " file  end GiB  write MB/s  fsync s  read MB/s  verified"] + [
            f"{s['index']:5d}  {s['end_bytes'] / 2**30:7.1f}  {s['mb_s']:10.0f}  {s['fsync_s']:7.2f}  "
            f"{s['read_mb_s']:9.0f}  {s['verified']}" for s in report.get("samples", [])]
        self.txt_disk_result.setPlainText("\n".join([text] + samples))
        self.dialog.lbl_result.setText(text.splitlines()[0])
        self.main_window._append_log(f"[DISK STRESS] {text.splitlines()[0]} ({report.get('report_file')})")

    def _on_disk_done(self, report: dict) -> None:
        from hhg_control.scan.disk_speed import format_disk_report

        text = format_disk_report(report)
        samples = ["", "interval  end GiB   MB/s   fsync s"] + [
            f"{s['index']:8d}  {s['end_bytes'] / 2**30:7.2f}  {s['mb_s']:6.0f}  {s['fsync_s']:7.3f}"
            for s in report.get("samples", [])]
        self.txt_disk_result.setPlainText("\n".join([text] + samples))
        self.dialog.lbl_result.setText(text.splitlines()[0])
        self.main_window._append_log(f"[DISK TEST] {text.splitlines()[0]} ({report.get('report_file')})")
        self._refresh_disk_label()

    def _on_disk_failed(self, error: str, refused_name: str) -> None:
        prefix = "Disk test refused" if error.startswith(refused_name) else "Disk test failed"
        self.txt_disk_result.setPlainText(f"{prefix}: {error}")
        self.dialog.lbl_result.setText(f"{prefix}: {error}")
        self.main_window._append_log(f"[DISK TEST] {prefix}: {error}")

    def _on_disk_finished(self) -> None:
        task, self.disk_task = self.disk_task, None
        if task is not None:
            task.deleteLater()
        self.btn_disk.setText("Run disk speed test")
        self.btn_stress.setText("Run stress test")
        self.btn_disk.setEnabled(True)
        self.btn_stress.setEnabled(True)
        if getattr(self.main_window, "_closing", False):
            self.main_window.close()

    # ---- triggered ROI (B1/B2) ------------------------------------------------------
    def _build_triggered_tab(self) -> None:
        from hhg_control.scan.triggered_roi import default_heights

        tab = QWidget()
        lay = QGridLayout(tab)
        lay.addWidget(_intro(
            "Camera in external-trigger mode (the laser trigger must be on; motor not used). For each height, "
            "ascending, the ROI is centred with the current X range and recorded through the normal scan save "
            "path (every file kept, pixels untouched). Missed pulses come from the camera's in-image timestamps. "
            "A height passes with 0 missed pulses, no FIFO overflow, verified pixels, writer queue <= 50 % and "
            "disk >= 1.5 x data rate (latest disk test). The sweep stops at the first failure; the tallest "
            "passing height is then soaked (>= 2 x RAM). ROI and trigger mode are restored afterwards. Press GO "
            "first; STOP in the main window stops the test."), 0, 0, 1, 4)
        rate_box = QHBoxLayout()
        self.rad_1000 = QRadioButton("1000 Hz")
        self.rad_500 = QRadioButton("500 Hz")
        self.rad_1000.setChecked(True)
        self._rate_group = QButtonGroup(tab)
        for button in (self.rad_1000, self.rad_500):
            self._rate_group.addButton(button)
            rate_box.addWidget(button)
        rate_box.addStretch(1)
        lay.addWidget(QLabel("Pulse rate:"), 1, 0)
        lay.addLayout(rate_box, 1, 1)
        self.chk_every_second = QCheckBox("Pass if exactly every 2nd pulse is caught")
        self.chk_every_second.setToolTip("Unticked: every pulse must be caught (0 missed pulses).")
        lay.addWidget(self.chk_every_second, 1, 2, 1, 2)
        lay.addWidget(QLabel("ROI heights (rows):"), 2, 0)
        self.txt_trig_heights = QLineEdit(", ".join(str(h) for h in default_heights(1000.0)))
        self.txt_trig_heights.setToolTip("Run in ascending order. Defaults bracket the datasheet prediction "
                                         "(about 56 rows at 1 kHz, 112 at 500 Hz, with the 3 % margin).")
        lay.addWidget(self.txt_trig_heights, 2, 1)
        lay.addWidget(QLabel("Frames per height:"), 2, 2)
        self.spn_trig_frames = QSpinBox()
        self.spn_trig_frames.setRange(10, 1_000_000)
        self.spn_trig_frames.setValue(5000)
        lay.addWidget(self.spn_trig_frames, 2, 3)
        lay.addWidget(QLabel("Repeats per height:"), 3, 0)
        self.spn_trig_repeats = QSpinBox()
        self.spn_trig_repeats.setRange(1, 20)
        self.spn_trig_repeats.setValue(2)
        lay.addWidget(self.spn_trig_repeats, 3, 1)
        self.chk_soak = QCheckBox("Include soak (tallest passing height, >= 2 x RAM)")
        self.chk_soak.setChecked(True)
        lay.addWidget(self.chk_soak, 3, 2, 1, 2)
        self.lbl_disk_status = QLabel()
        self.lbl_disk_status.setWordWrap(True)
        self.lbl_disk_status.setStyleSheet("color: #495057;")
        lay.addWidget(self.lbl_disk_status, 4, 0, 1, 3)
        self.btn_triggered = QPushButton("Run triggered ROI test")
        self.btn_triggered.setStyleSheet("font-weight: bold; padding: 5px;")
        self.btn_triggered.clicked.connect(self._run_triggered)
        lay.addWidget(self.btn_triggered, 4, 3)
        self.triggered_table = _table(TRIGGERED_COLUMNS)
        lay.addWidget(self.triggered_table, 5, 0, 1, 4)
        self.rad_500.toggled.connect(self._on_rate_changed)
        self._refresh_disk_label()
        self.dialog.tabs.addTab(tab, "Triggered ROI")

    def _rate_hz(self) -> float:
        return 500.0 if self.rad_500.isChecked() else 1000.0

    def _on_rate_changed(self, *_args) -> None:
        from hhg_control.scan.triggered_roi import default_heights

        self.txt_trig_heights.setText(", ".join(str(h) for h in default_heights(self._rate_hz())))

    def _latest_disk(self) -> dict | None:
        from hhg_control.scan.disk_speed import drive_of, latest_disk_report

        root = self._root()
        return latest_disk_report(root, drive=drive_of(root))

    def _refresh_disk_label(self) -> None:
        try:
            disk = self._latest_disk()
        except OSError:
            disk = None
        if disk is None:
            self.lbl_disk_status.setText("No disk speed test for this drive yet: run the Disk speed tab first.")
        else:
            self.lbl_disk_status.setText(f"Disk test used: {disk['summary']['sustained_mb_s']:.0f} MB/s sustained "
                                         f"({Path(disk['report_file']).name}, {disk.get('written', '')}).")

    def _run_triggered(self) -> None:
        from hhg_control.scan.triggered_roi import TriggeredRoiConfig, TriggeredRoiRefused, preflight

        mw = self.main_window
        title = "Triggered ROI test"
        if mw._scan_running() or mw._paused_step is not None:
            return self._refuse(title, "Finish or cut the current measurement first.")
        if not mw.camera.is_connected:
            return self._refuse(title, "Press GO first to connect the camera.")
        if (mw._configuration_busy() or mw.active_preview_task is not None or mw._hardware_state_unknown
                or mw._roi_change_pending):
            return self._refuse(title, "Wait for the current camera command to finish.")
        if self.disk_task is not None:
            return self._refuse(title, "Wait for the disk speed test to finish: it would distort the disk figures.")
        try:
            heights = parse_numbers(self.txt_trig_heights.text())
            if any(h != int(h) for h in heights):
                raise ValueError("Heights must be whole rows.")
            roi = mw._entered_roi()
            config = TriggeredRoiConfig(
                heights=tuple(int(h) for h in heights), x_range=(roi[0], roi[2]), pulse_rate_hz=self._rate_hz(),
                frames_per_height=self.spn_trig_frames.value(), repeats=self.spn_trig_repeats.value(),
                every_second_pulse=self.chk_every_second.isChecked(), include_soak=self.chk_soak.isChecked())
        except ValueError as exc:
            return self._refuse(title, f"Check the settings: {exc}")
        root = self._root()
        disk = self._latest_disk()
        self._refresh_disk_label()
        if disk is None:
            return self._refuse(title, "Run the disk speed test first (Disk speed tab) on the data folder's drive: "
                                       "without it no height can pass the disk rule.")
        try:
            plan = preflight(mw.scan_manager, config, root)
        except TriggeredRoiRefused as exc:
            return self._refuse(title, str(exc))
        heights_text = ", ".join(str(r[3] - r[1]) for r in plan["rois"])
        files = len(plan["rois"]) * config.repeats
        answer = QMessageBox.question(
            self.dialog, "Run the triggered ROI test?",
            f"{config.pulse_rate_hz:g} Hz, heights {heights_text} rows x {plan['width']} px, "
            f"{config.frames_per_height:,} frames x {config.repeats} repeats ({files} files at most), "
            f"exposure {plan['exposure_s'] * 1e3:.3f} ms.\n"
            f"Sweep: up to {plan['sweep_bytes'] / 2**30:.1f} GiB, about {plan['sweep_s'] / 60:.1f} min."
            + (f"\nSoak: about {plan['soak_bytes_estimate'] / 2**30:.1f} GiB, about {plan['soak_s'] / 60:.1f} min "
               "(after the sweep, on the tallest passing height)." if config.include_soak else "")
            + f"\nTotal up to {plan['total_bytes'] / 2**30:.1f} GiB, about {plan['total_s'] / 60:.0f} min; "
            f"{plan['free_bytes'] / 2**30:.0f} GiB free. All files are kept.\n"
            f"Disk test: {disk['summary']['sustained_mb_s']:.0f} MB/s ({Path(disk['report_file']).name}).\n\n"
            "The laser trigger must be running. The ROI and trigger mode are changed for the test and restored "
            "afterwards. STOP in the main window stops it.\n\nContinue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return False

        def launch() -> None:
            if mw._closing:
                return
            mw._configure_writer_memory()
            mw._scan_completed_successfully = False
            mw._set_ui_scanning_state(is_scanning=True)
            mw._append_log(f"[TRIGGERED ROI] {config.pulse_rate_hz:g} Hz, heights {heights_text} rows, "
                           f"{config.frames_per_height} frames x {config.repeats}; soak "
                           f"{'on' if config.include_soak else 'off'}.")
            task = TriggeredRoiTask(mw.scan_manager, config, root, disk)
            task.error_occurred.connect(mw._on_scan_error)
            task.row_done.connect(lambda row: _fill_row(self.triggered_table, TRIGGERED_COLUMNS, row))
            task.progress.connect(self.dialog.lbl_result.setText)
            task.test_done.connect(self._on_triggered_done)
            task.finished.connect(mw._on_scan_task_finished)
            task.finished.connect(lambda: self.btn_triggered.setEnabled(True))
            mw.active_scan_task = task
            mw._scan_segment_started_at = perf_counter()
            mw._scan_final_frame = None
            task.start()

        self.triggered_table.setRowCount(0)
        self.btn_triggered.setEnabled(False)
        self.dialog.lbl_result.setText("Triggered ROI test running...")
        if mw._is_live_active:
            mw._resume_live_after_scan = True
            mw._stop_live(after_stop=launch)
        else:
            launch()
        return True

    def _on_triggered_done(self, report: dict) -> None:
        from hhg_control.scan.triggered_roi import format_triggered_roi

        mw = self.main_window
        mw._finish_scan_segment()
        mw._scan_active_elapsed_s = 0.0
        mw._scan_completed_successfully = report.get("state") == "complete"
        text = format_triggered_roi(report)
        for line in text.splitlines():
            mw._append_log(f"[TRIGGERED ROI] {line}")
        mw.lbl_system_status.setText(f"Status: Triggered ROI test {report.get('state')}")
        self.dialog.lbl_result.setText(text)
        self.dialog.show()
        self.dialog.raise_()
        if report.get("state") in ("no trigger", "camera lockout"):
            QMessageBox.warning(self.dialog, "Triggered ROI test", report.get("message", ""))
