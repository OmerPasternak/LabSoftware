"""Independent LTA-HS / SMC100 window with explicit mock/physical selection."""

import sys
from datetime import datetime
from pathlib import Path

from PyQt6.QtCore import QTimer
from PyQt6.QtGui import QCloseEvent, QFont
from PyQt6.QtWidgets import (
    QApplication, QComboBox, QDoubleSpinBox, QFileDialog, QFormLayout,
    QGroupBox, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QMessageBox, QPlainTextEdit, QPushButton,
    QSpinBox, QVBoxLayout, QWidget,
)

from hhg_control.tc_motor.drivers.base import MotorSafetyError
from hhg_control.tc_motor.drivers.smc100 import HARD_TRAVEL_MM
from hhg_control.tc_motor.range_tests import EXPERIMENT_DEFAULTS, experiment_options
from hhg_control.tc_motor.transport_compare import COMPARE_DEFAULTS
from hhg_control.tc_motor.scan_test import (
    ENDURANCE, EXPERIMENT, FINE_SCAN, FREE_RUN, LARGE_STEPS, MOCK_FAULTS, MOTION_TESTS, PACE_MATRIX,
    RECOVERY_CHECK, SHORT_MOVE, TRANSPORT_COMPARE,
)

# Physical hard travel limit, shown wherever a position is entered or displayed.
RANGE_TEXT = f"({HARD_TRAVEL_MM[0]:g}–{HARD_TRAVEL_MM[1]:g} mm)"

RANGE_WARNINGS = {
    LARGE_STEPS: "The stage will travel across 15–35 mm in 0.5 mm steps, up and back down, "
                 "then return to its current location. ",
    FREE_RUN: "The stage will travel back and forth across 10–40 mm at 5 mm/s (the controller's "
              "speed is restored afterwards), then return to its current location. ",
    FINE_SCAN: "The stage will travel to 24.6 mm, scan to 25.2 mm in 0.001 mm steps (about 15 minutes), "
               "then return to its current location. ",
}

from .workers import LABVIEW_INSPECTION, ConnectionSettings, ConnectionState, MotorWorker, create_sequencer


REPORTS_DIR = Path(__file__).resolve().parents[1] / "reports"


class MotorPanel(QWidget):
    """Thin controls over a background sequencer; never commands a driver itself."""

    def __init__(self, *, sequencer_factory=create_sequencer, parent=None):
        """Build disconnected in mock mode; no hardware discovery or connection."""
        super().__init__(parent)
        self.setWindowTitle("TC motor — Newport LTA-HS / SMC100")
        self.resize(720, 780)
        self._busy = False
        self._connection = ConnectionState(False, False, False, None)
        self._status = None
        self._stop_latched = False
        self._closing = False
        self._safe_to_close = False
        self._cleanup_uncertain = False
        self._units_verified = False
        self._choosing_test = False
        self._build_ui()
        self.worker = MotorWorker(sequencer_factory, self)
        self.worker.status_ready.connect(self._show_status)
        self.worker.info_ready.connect(self._show_info)
        self.worker.connection_changed.connect(self._show_connection)
        self.worker.busy_changed.connect(self._show_busy)
        self.worker.stop_latched.connect(self._show_stop_latch)
        self.worker.activity.connect(self._show_activity)
        self.worker.error.connect(self._show_error)
        self.worker.cleanup_done.connect(self._cleanup_finished)
        self.worker.finished.connect(self._worker_finished)
        self.worker.start()
        self.poll_timer = QTimer(self)
        self.poll_timer.setInterval(500)
        self.poll_timer.timeout.connect(self._poll)
        self.poll_timer.start()
        self._mode_changed()

    @staticmethod
    def _spin(decimals, minimum, maximum, value, suffix):
        """Create an explicitly unit-labelled numeric editor without implicit moves."""
        widget = QDoubleSpinBox()
        widget.setDecimals(decimals)
        widget.setRange(minimum, maximum)
        widget.setValue(value)
        widget.setSuffix(suffix)
        widget.setKeyboardTracking(False)
        return widget

    def _build_ui(self) -> None:
        """Construct the separate motor interface without importing camera UI."""
        layout = QVBoxLayout(self)
        self.banner = QLabel()
        self.banner.setWordWrap(True)
        self.banner.setStyleSheet("padding: 10px; font-weight: bold; background: #fff2b2; color: #222;")
        layout.addWidget(self.banner)

        connection_group = QGroupBox("Connection")
        form = QFormLayout(connection_group)
        self.mode_combo = QComboBox()
        self.mode_combo.addItems(["Mock", "Physical"])
        self.mode_combo.currentTextChanged.connect(self._mode_changed)
        form.addRow("Mode", self.mode_combo)
        self.transport_combo = QComboBox()
        self.transport_combo.addItem("VISA", "visa")
        self.transport_combo.addItem("Direct serial (pySerial)", "serial")
        self.transport_combo.addItem("VISA (TC motor test mode)", LABVIEW_INSPECTION)
        self.transport_combo.currentIndexChanged.connect(self._mode_changed)
        form.addRow("Physical connection", self.transport_combo)
        self.com_port_spin = QSpinBox()
        self.com_port_spin.setRange(1, 65535)
        self.com_port_spin.setValue(21)
        self.com_port_spin.setToolTip("Enter only the Windows COM port number, for example 21 for COM21.")
        form.addRow("COM port number", self.com_port_spin)
        self.axis_spin = QSpinBox()
        self.axis_spin.setRange(1, 31)
        self.axis_spin.setValue(1)
        form.addRow("Controller address", self.axis_spin)
        profile_row = QHBoxLayout()
        self.profile_edit = QLineEdit()
        self.profile_edit.setPlaceholderText("Optional reviewed JSON profile; absent = inspection only")
        self.profile_edit.textChanged.connect(self._mode_changed)
        self.profile_button = QPushButton("Browse…")
        self.profile_button.clicked.connect(self._browse_profile)
        profile_row.addWidget(self.profile_edit)
        profile_row.addWidget(self.profile_button)
        form.addRow("Physical safety profile", profile_row)
        connection_buttons = QHBoxLayout()
        self.connect_button = QPushButton("Connect")
        self.connect_button.clicked.connect(self._connect_motor)
        self.disconnect_button = QPushButton("Stop && disconnect")
        self.disconnect_button.clicked.connect(self._disconnect_motor)
        connection_buttons.addWidget(self.connect_button)
        connection_buttons.addWidget(self.disconnect_button)
        form.addRow(connection_buttons)
        self.recovery_button = QPushButton("Release COM port after physical standstill check…")
        self.recovery_button.clicked.connect(self._release_after_manual_verification)
        self.recovery_button.setVisible(False)
        form.addRow(self.recovery_button)
        self.report_button = QPushButton("Save setup report…")
        self.report_button.setMinimumSize(self.report_button.sizeHint().width(), 36)
        self.report_button.clicked.connect(self._save_setup_report)
        form.addRow(self.report_button)
        layout.addWidget(connection_group)

        self.position_label = QLabel(f"Motor location {RANGE_TEXT}: —")
        self.position_label.setFont(QFont("Consolas", 23, QFont.Weight.Bold))
        self.position_label.setWordWrap(True)
        layout.addWidget(self.position_label)
        self.identity_label = QLabel("Disconnected")
        self.identity_label.setWordWrap(True)
        self.state_label = QLabel("No session")
        self.state_label.setWordWrap(True)
        self.limits_label = QLabel("Mock demonstration limits: 0–10 mm; maximum move 2 mm.")
        self.limits_label.setWordWrap(True)
        layout.addWidget(self.identity_label)
        layout.addWidget(self.state_label)
        layout.addWidget(self.limits_label)

        self.test_group = QGroupBox("TC motor acceptance tests")
        test_row = QHBoxLayout(self.test_group)
        self.test_combo = QComboBox()
        self.test_combo.addItem("One-click reply recovery check (offline + 5 min live read-only)",
                                RECOVERY_CHECK)
        self.test_combo.addItem("Read-only link endurance", ENDURANCE)
        self.test_combo.addItem("Offline fault containment", MOCK_FAULTS)
        self.test_combo.addItem("Supervised short moves", SHORT_MOVE)
        self.test_combo.addItem("Scan pace and step-size matrix", PACE_MATRIX)
        self.test_combo.addItem("Large steps: 15–35 mm in 0.5 mm steps, up and down", LARGE_STEPS)
        self.test_combo.addItem("Free run: back and forth across 10–40 mm at 5 mm/s", FREE_RUN)
        self.test_combo.addItem("Fine scan timing: 24.6–25.2 mm in 0.001 mm steps", FINE_SCAN)
        self.test_combo.addItem("Experiment-like run: scan with dwell, repeated sweeps", EXPERIMENT)
        self.test_combo.addItem("VISA vs native serial comparison (read-only, while disconnected)",
                                TRANSPORT_COMPARE)
        self.test_combo.currentIndexChanged.connect(self._refresh_controls)
        self.test_button = QPushButton("Run selected test…")
        self.test_button.clicked.connect(self._start_motor_test)
        test_row.addWidget(self.test_combo, 1)
        test_row.addWidget(self.test_button)
        layout.addWidget(self.test_group)

        self.motion_group = QGroupBox("Mechanical position — mm")
        motion_form = QFormLayout(self.motion_group)
        self.target_spin = self._spin(6, HARD_TRAVEL_MM[0], HARD_TRAVEL_MM[1], 0, " mm")
        self.move_button = QPushButton("Move to target")
        self.move_button.clicked.connect(lambda: self._move("move_to", self.target_spin.value()))
        absolute_row = QHBoxLayout()
        absolute_row.addWidget(self.target_spin)
        absolute_row.addWidget(self.move_button)
        motion_form.addRow(f"Absolute target {RANGE_TEXT}", absolute_row)
        self.step_spin = self._spin(6, .000001, 50, .1, " mm")
        self.minus_button = QPushButton("− Step")
        self.plus_button = QPushButton("+ Step")
        self.minus_button.clicked.connect(lambda: self._move("move_relative", -self.step_spin.value()))
        self.plus_button.clicked.connect(lambda: self._move("move_relative", self.step_spin.value()))
        relative_row = QHBoxLayout()
        relative_row.addWidget(self.step_spin)
        relative_row.addWidget(self.minus_button)
        relative_row.addWidget(self.plus_button)
        motion_form.addRow("Relative step", relative_row)
        self.timeout_spin = self._spin(1, .1, 600, 30, " s")
        self.settle_spin = self._spin(2, 0, 60, 0, " s")
        motion_form.addRow("Completion timeout", self.timeout_spin)
        motion_form.addRow("Stationary settling time", self.settle_spin)
        layout.addWidget(self.motion_group)

        self.stop_button = QPushButton("STOP — keep servo holding")
        self.stop_button.setMinimumHeight(48)
        self.stop_button.setStyleSheet("font-weight: bold; font-size: 16px; background: #b42318; color: white;")
        self.stop_button.clicked.connect(self._stop_motor)
        self.resume_button = QPushButton("Resume after STOP")
        self.resume_button.clicked.connect(lambda: self.worker.submit("acknowledge_stop"))
        layout.addWidget(self.stop_button)
        layout.addWidget(self.resume_button)
        self.activity_label = QLabel("Ready to connect")
        self.activity_label.setWordWrap(True)
        layout.addWidget(self.activity_label)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(250)
        self.log.setMinimumHeight(100)
        layout.addWidget(self.log)

    def _uses_test_mode(self) -> bool:
        """Identify the physical test-mode selection."""
        return (self.mode_combo.currentText() == "Physical"
                and self.transport_combo.currentData() == LABVIEW_INSPECTION)

    def _uses_labview_inspection(self) -> bool:
        """Identify test mode with a blank profile and recovering read-only polling."""
        return self._uses_test_mode() and not self.profile_edit.text().strip()

    def _mode_changed(self, *_args) -> None:
        """Show explicit mode and prohibit substituting mock limits for physical ones."""
        physical = self.mode_combo.currentText() == "Physical"
        if physical:
            self.banner.setText(
                "PHYSICAL — TC MOTOR TEST MODE. Read-only with a blank safety profile."
                if self._uses_labview_inspection() else
                "PHYSICAL — TC MOTOR TEST MODE. Supervise the stage and keep the independent stop available."
                if self._uses_test_mode() else
                "PHYSICAL — connect only to the specified controller. Motion requires a reviewed "
                "apparatus safety profile and verified mm calibration. No homing or zeroing."
                if self.profile_edit.text().strip() else
                "PHYSICAL — INSPECTION ONLY. No safety profile: motion is locked and native "
                "controller positions are not assumed to be mm."
            )
            if not self._connection.has_session:
                self.limits_label.setText("Physical limits: not loaded. Mock settings do not apply.")
        else:
            self.banner.setText("MOCK — synthetic motor only. Demonstration limits: 0–10 mm, "
                                "1 mm/s, 2 mm/s², maximum 2 mm per move.")
            if not self._connection.has_session:
                self.limits_label.setText("Mock demonstration limits: 0–10 mm; maximum move 2 mm.")
        self._refresh_controls()

    def _browse_profile(self) -> None:
        """Choose an existing reviewed profile; never create physical defaults."""
        path, _ = QFileDialog.getOpenFileName(self, "Select reviewed motor profile", "", "JSON (*.json)")
        if path:
            self.profile_edit.setText(path)

    def _connect_motor(self) -> None:
        """Submit the explicit selection, with no device discovery or auto-connect."""
        settings = ConnectionSettings(self.mode_combo.currentText(), f"COM{self.com_port_spin.value()}",
                                      self.axis_spin.value(), self.profile_edit.text(),
                                      self.transport_combo.currentData())
        self.worker.submit("connect", settings)

    def _move(self, operation, value) -> None:
        """Submit one mm move; authoritative validation stays in the sequencer/driver."""
        self.worker.submit(operation, value, self.timeout_spin.value(), self.settle_spin.value())

    def _start_motor_test(self) -> None:
        """Keep automatic reads from competing with the run request during modal dialogs."""
        self._choosing_test = True
        try:
            self._configure_motor_test()
        finally:
            self._choosing_test = False

    def _configure_motor_test(self) -> None:
        """Collect test parameters and an explicit authorization before any physical move."""
        kind = self.test_combo.currentData()
        seconds, poll_s, cycles = 300, 0.05, 3
        if kind == ENDURANCE:
            seconds, accepted = QInputDialog.getInt(self, "Read-only endurance", "Duration (s)", 300, 1, 28800)
            if not accepted:
                return
            poll_s, accepted = QInputDialog.getDouble(
                self, "Read-only endurance", "Minimum interval between status polls (s)", poll_s, 0.05, 60, 2
            )
            if not accepted:
                return
        if kind == PACE_MATRIX:
            cycles, accepted = QInputDialog.getInt(self, "Scan pace matrix", "Reciprocal cycles per combination",
                                                   cycles, 1, 30)
            if not accepted:
                return
        if kind == FREE_RUN:
            cycles, accepted = QInputDialog.getInt(self, "Free run", "Round trips across the range", cycles, 1, 30)
            if not accepted:
                return
        options = None
        warning = RANGE_WARNINGS.get(kind)
        if kind == TRANSPORT_COMPARE:
            options = {**COMPARE_DEFAULTS, "resource": f"COM{self.com_port_spin.value()}",
                       "axis": self.axis_spin.value()}
        if kind == EXPERIMENT:
            d = EXPERIMENT_DEFAULTS
            text, accepted = QInputDialog.getText(
                self, "Experiment-like run",
                f"Start mm, end mm, step mm, dwell s, sweeps {RANGE_TEXT}:",
                text=f"{d['start_mm']}, {d['end_mm']}, {d['step_mm']}, {d['dwell_s']}, {d['sweeps']}")
            if not accepted:
                return
            try:
                start, end, step, dwell, sweeps = (part.strip() for part in text.split(","))
                options = experiment_options({"start_mm": float(start), "end_mm": float(end),
                                              "step_mm": float(step), "dwell_s": float(dwell),
                                              "sweeps": int(sweeps)})
            except (ValueError, MotorSafetyError) as error:
                self._show_error(f"Experiment-like run settings not accepted: {error}")
                return
            points = round((options["end_mm"] - options["start_mm"]) / options["step_mm"]) + 1
            minutes = points * options["sweeps"] * (1.3 + options["dwell_s"] + self.settle_spin.value()) / 60
            warning = (f"The stage will scan {options['start_mm']:g}–{options['end_mm']:g} mm in "
                       f"{options['step_mm']:g} mm steps ({points} points) with {options['dwell_s']:g} s dwell, "
                       f"{options['sweeps']} sweeps (about {minutes:.0f} min), then return to its current location. ")
        if kind in MOTION_TESTS:
            answer = QMessageBox.question(
                self, "Start supervised TC motor motion?",
                (warning or
                 "The stage will move in both directions around its current location. ") +
                "Check the mounted clearance and keep the independent stop available.\n\n"
                "Start the supervised physical test now?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        path = REPORTS_DIR / f"TC_motor_test_{kind}_{datetime.now():%Y%m%d_%H%M%S_%f}.json"
        if not self.worker.submit("run_motor_test", kind, path, seconds, poll_s, cycles,
                                  self.timeout_spin.value(), self.settle_spin.value(), options):
            self._show_error("Motor test could not start. Wait for the current action or acknowledge STOP.")

    def _save_setup_report(self) -> None:
        """Choose a local diagnostic JSON file; collect/save through the I/O owner."""
        path, _ = QFileDialog.getSaveFileName(
            self, "Save motor setup report", "TC_motor_setup_report.json", "JSON (*.json)"
        )
        if path and not self.worker.submit("save_setup_report", path):
            self._show_error("Motor is busy; retry saving the setup report when idle.")

    def _stop_motor(self) -> None:
        """Latch STOP synchronously; controller I/O remains in the worker thread."""
        self.worker.request_stop()

    def _disconnect_motor(self) -> None:
        """Stop and disconnect asynchronously, preserving cleanup uncertainty."""
        self.worker.request_disconnect()

    def _release_after_manual_verification(self) -> None:
        """Require a deliberate physical confirmation before releasing a failed port."""
        if not (self._connection.connected and self._connection.communication_uncertain
                and self._cleanup_uncertain and not self._working):
            return
        answer, accepted = QInputDialog.getText(
            self,
            "Manual motor recovery",
            "Software cannot verify STOP through this serial connection.\n"
            "Check the stage directly and confirm it is stationary and holding.\n"
            "Type STATIONARY to release the COM port without another motor command:",
        )
        if accepted and answer == "STATIONARY":
            if not self.worker.submit("release_after_manual_verification"):
                self._show_error("Motor is busy; manual release was not started.")

    def _poll(self) -> None:
        """Request bounded idle polling; never accumulate snapshots or moves."""
        if (self._connection.connected and not self._connection.polling_paused
                and not self._connection.communication_uncertain
                and not self._busy and not self._closing and not self._choosing_test):
            self.worker.submit("snapshot")

    def _show_status(self, status) -> None:
        """Display measured state, respecting the unit-verification boundary."""
        self._status = status
        position = status.position_mm
        if position is None or not self._units_verified:
            native = getattr(status, "native_position", None)
            if native is not None:
                position = native
        location = f"{position:.6f}" if position is not None else "—"
        self.position_label.setText(f"Motor location {RANGE_TEXT}: {location}")
        self.state_label.setText(f"{status.state}  |  code {status.state_code}  |  error {status.error_code}")
        self._refresh_controls()

    def _show_info(self, info) -> None:
        """Display identity returned by the sequencer, including simulation provenance."""
        prefix = "SIMULATION" if info.simulation else "PHYSICAL"
        self._units_verified = info.units_verified
        units = "mm verified" if info.units_verified else "mm unverified; inspection only"
        self.identity_label.setText(f"{prefix} | {info.controller_version} | {info.stage_reference} | "
                                    f"address {info.axis} | {units}")
        self._append_log(self.identity_label.text())

    def _show_connection(self, state) -> None:
        """Apply cached connection/limit state without querying a driver in the GUI."""
        was_faulted = self._connection.polling_paused or self._connection.communication_uncertain
        self._connection = state
        if state.polling_paused or state.communication_uncertain:
            self.poll_timer.stop()
            self.activity_label.setText(
                "Automatic reads paused after a status error. Check the log before disconnecting."
            )
            self.position_label.setText(f"Motor location {RANGE_TEXT}: unknown")
            self.state_label.setText("Controller state unverified")
            if state.communication_uncertain:
                self.banner.setText(
                    "PHYSICAL — SERIAL FAULT. Disconnect to release the inspection port."
                    if self._uses_labview_inspection() else
                    "PHYSICAL — SERIAL FAULT. Motion is locked; use Disconnect or the "
                    "physical standstill recovery control."
                )
        elif state.connected and not self._closing and not self.poll_timer.isActive():
            self.poll_timer.start()
        if state.limits is not None:
            lim = state.limits
            self.limits_label.setText(
                f"Limits {lim.min_position_mm:g} … {lim.max_position_mm:g} mm; "
                f"maximum move {lim.max_move_mm:g} mm; "
                f"velocity ≤ {lim.max_velocity_mm_s:g} mm/s; "
                f"acceleration ≤ {lim.max_acceleration_mm_s2:g} mm/s²."
            )
        if not state.has_session:
            self._status = None
            self._units_verified = False
            self.position_label.setText(f"Motor location {RANGE_TEXT}: —")
            self.identity_label.setText("Disconnected")
            self.state_label.setText("No session")
            if was_faulted:
                self._mode_changed()
        self._refresh_controls()

    def _show_busy(self, busy) -> None:
        """Disable new motion while preserving responsive STOP/disconnect."""
        self._busy = self.worker.is_busy
        self._refresh_controls()

    @property
    def _working(self) -> bool:
        """Busy with real work. A lone 0.5 s background poll does not count, so
        controls never blink with each status read; actions queue behind it."""
        return self._busy and not self.worker.can_submit_test

    def _show_stop_latch(self, latched) -> None:
        """Require a separate user acknowledgement after every STOP/disconnect."""
        self._stop_latched = self.worker.is_stop_latched
        self._refresh_controls()

    def _show_activity(self, message) -> None:
        """Display worker progress without filling the log with periodic polling."""
        if message != "Snapshot":
            self.activity_label.setText(message)
            if message.startswith(("Motor test", "Inspected native controller settings:", "Serial transport:",
                                   "Inspection recovered on a fresh session:")):
                self._append_log(message)
            elif message.startswith("Setup report saved:"):
                self._append_log(message)

    def _show_error(self, message) -> None:
        """Keep failures visible and bounded; never silently substitute a target."""
        self.activity_label.setText(message)
        self._append_log("ERROR: " + message)

    def _append_log(self, message) -> None:
        """Append at most 250 timestamped log lines."""
        self.log.appendPlainText(datetime.now().strftime("%H:%M:%S") + "  " + message)

    def _refresh_controls(self) -> None:
        """Set GUI availability from cached state only."""
        state = self._connection
        editable = not self._working and not state.has_session and not self._closing
        physical = self.mode_combo.currentText() == "Physical"
        inspection = self._uses_labview_inspection()
        test_mode = self._uses_test_mode()
        test_kind = self.worker.test_kind
        for widget in (self.mode_combo, self.transport_combo, self.com_port_spin, self.axis_spin,
                       self.profile_edit, self.profile_button):
            widget.setEnabled(editable and (widget is self.mode_combo or physical))
        self.connect_button.setEnabled(editable)
        self.disconnect_button.setText("Disconnect" if inspection else "Stop && disconnect")
        self.disconnect_button.setEnabled(state.has_session and not self._closing)
        idle_or_polling = self.worker.can_submit_test
        self.report_button.setEnabled(state.connected and not self._closing and (
            inspection or (not state.communication_uncertain and idle_or_polling)
        ))
        self.recovery_button.setVisible(state.connected and state.communication_uncertain
                                        and self._cleanup_uncertain and not inspection)
        self.recovery_button.setEnabled(not self._working and not self._closing)
        ready = self._status is not None and self._status.is_ready
        permitted = (state.connected and state.motion_enabled and self._units_verified
                     and not state.polling_paused and not state.communication_uncertain
                     and not self._stop_latched and not self._closing and not self._cleanup_uncertain)
        # Periodic readback must not steal keyboard focus from numeric editors.
        self.test_group.setVisible(test_mode)
        selected_test = self.test_combo.currentData()
        can_choose_test = self.worker.can_submit_test and not self._closing
        self.test_combo.setEnabled(can_choose_test)
        self.test_button.setEnabled(can_choose_test and (
            selected_test in (MOCK_FAULTS, RECOVERY_CHECK)
            or (selected_test == TRANSPORT_COMPARE and not state.has_session)
            or (selected_test == ENDURANCE and state.connected and not state.communication_uncertain
                and not state.polling_paused)
            or (selected_test in MOTION_TESTS and permitted and ready)
        ))
        for widget in (self.target_spin, self.step_spin):
            widget.setEnabled(permitted and not test_mode)
        for widget in (self.timeout_spin, self.settle_spin):
            widget.setEnabled(permitted and not self._working)
        for widget in (self.move_button, self.plus_button, self.minus_button):
            widget.setEnabled(permitted and ready and not self._working and not test_mode)
        stop_label = "STOP unavailable in inspection mode" if inspection else "STOP — keep servo holding"
        if test_mode and not inspection:
            stop_label = "STOP ALL — keep servo holding" if test_kind is None else "STOP ALL — stop test"
        elif test_kind is not None:
            stop_label = "Cancel test"
        self.stop_button.setText(stop_label)
        self.stop_button.setEnabled(test_kind is not None or (not inspection and (state.has_session or self._busy)))
        self.resume_button.setEnabled(state.connected and self._stop_latched and idle_or_polling
                                      and not inspection and not self._closing and not self._cleanup_uncertain)

    def _cleanup_finished(self, success, message) -> None:
        """Only successful safe cleanup allows a requested window close to finish."""
        self._append_log(message)
        self.activity_label.setText(message)
        self._cleanup_uncertain = not success
        if not success:
            self._closing = False
            if not self._connection.polling_paused and not self._connection.communication_uncertain:
                self.poll_timer.start()
        self._refresh_controls()

    def _worker_finished(self) -> None:
        """Complete the deferred close after the worker has exited safely."""
        if self._closing and not self._cleanup_uncertain:
            self._safe_to_close = True
            self.close()

    def closeEvent(self, event: QCloseEvent) -> None:
        """Keep the window open until asynchronous stop/disconnect succeeds."""
        if self._safe_to_close:
            event.accept()
            return
        event.ignore()
        if (self._cleanup_uncertain and self._connection.communication_uncertain
                and not self._uses_labview_inspection()):
            self.activity_label.setText(
                "STOP could not be verified. Check the stage physically, then use the COM release control."
            )
            return
        if not self._closing:
            self._closing = True
            self.poll_timer.stop()
            self.activity_label.setText("Disconnecting before closing…" if self._uses_labview_inspection()
                                        else "Stopping and disconnecting before closing…")
            self._refresh_controls()
            self.worker.request_disconnect(close_window=True)


def main() -> int:
    """Launch the independent motor GUI, initially disconnected in mock mode."""
    app = QApplication.instance() or QApplication(sys.argv)
    panel = MotorPanel()
    panel.show()
    return app.exec()
