"""Offline acceptance of the separate motor GUI and its cancellation lifecycle."""

import threading
import json
from dataclasses import replace

import pytest
from PyQt6.QtCore import QTimer, Qt

from hhg_control.tc_motor.gui.motor_panel import MotorPanel
from hhg_control.tc_motor.gui.workers import ConnectionSettings, MotorWorker
from hhg_control.tc_motor.drivers.base import MotorError, MotorLimits
from hhg_control.tc_motor.drivers.labview_inspection import LABVIEW_INSPECTION, LabviewInspectionMotor
from hhg_control.tc_motor.drivers.mock import MockMotor
from hhg_control.tc_motor.drivers.serial_framing import InvalidSerialBytes
from hhg_control.tc_motor.drivers.smc100 import SafetyProfile, SMC100Motor
from hhg_control.tc_motor.scan_test import ENDURANCE, SHORT_MOVE
from hhg_control.tc_motor.sequencer import MotorSequencer


class SyntheticSerial:
    """One controlled fake SMC100 session; no VISA or physical port is touched."""

    def __init__(self):
        self.commands = []
        self.corrupt_position = False
        self.closed = False
        self.responses = {
            "VE": "SMC_CC - Controller-driver version SYNTHETIC",
            "ZX?": "LTA-HS", "TS": "000032", "TP": "2", "TE": "@",
            "SU?": "0.0001", "VA?": "1", "AC?": "2", "SL?": "0",
            "SR?": "10", "BA?": "0", "BH?": "0",
        }

    def open(self):
        """Record a synthetic connection without accessing hardware."""
        self.closed = False

    def query(self, text):
        """Return one addressed response or inject the reported decoding fault."""
        self.commands.append(text)
        command = text[1:]
        if command == "TP" and self.corrupt_position:
            raise UnicodeDecodeError("ascii", b"\xca", 0, 1, "invalid byte")
        return text[:3] + self.responses[command]

    def write(self, text):
        """Record a motor command without executing it."""
        self.commands.append(text)

    def close(self):
        """Record release of the synthetic serial handle."""
        self.closed = True


@pytest.fixture
def motor_window(qtbot):
    """Always finish asynchronous cleanup before pytest releases Qt widgets."""
    windows = []
    gates = []

    def build(factory=None):
        panel = MotorPanel(**({"sequencer_factory": factory} if factory else {}))
        windows.append(panel)
        qtbot.addWidget(panel)
        panel.show()
        return panel

    build.gates = gates
    yield build
    for gate in gates:
        gate.set()
    for panel in windows:
        if panel.worker.isRunning():
            panel.close()
            qtbot.waitUntil(lambda: not panel.worker.isRunning(), timeout=5000)


def connect_mock(qtbot, panel):
    """Connect through the same user action used by the standalone window."""
    qtbot.mouseClick(panel.connect_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: panel.move_button.isEnabled(), timeout=3000)






def test_explicit_transport_choice_reaches_worker_and_locks_while_connected(qtbot, motor_window):
    selections = []
    def factory(settings):
        selections.append(settings)
        return MotorSequencer(MockMotor(MotorLimits(0, 10, 1, 2, 2)))
    panel = motor_window(factory)
    assert selections == [] and panel.mode_combo.currentText() == "Mock"
    assert not panel.move_button.isEnabled() and not panel.report_button.isEnabled()
    assert not panel.transport_combo.isEnabled()
    panel.mode_combo.setCurrentText("Physical")
    assert selections == [] and "INSPECTION ONLY" in panel.banner.text()
    assert panel.position_label.text() == "Motor location (0–40 mm): —" and "not loaded" in panel.limits_label.text()
    panel.transport_combo.setCurrentIndex(1)
    assert panel.transport_combo.currentData() == "serial"
    connect_mock(qtbot, panel)
    assert selections[0].transport == "serial"
    assert selections[0].resource == "COM21" and selections[0].axis == 1
    assert not panel.transport_combo.isEnabled()
    assert not panel.mode_combo.isEnabled() and not panel.com_port_spin.isEnabled()




def test_report_write_failure_keeps_connection_and_window(qtbot, motor_window, tmp_path, monkeypatch):
    destination = [tmp_path / "missing folder" / "report.json"]
    monkeypatch.setattr("hhg_control.tc_motor.gui.motor_panel.QFileDialog.getSaveFileName",
                        lambda *_args: (str(destination[0]), "JSON (*.json)"))
    panel = motor_window()
    connect_mock(qtbot, panel)
    assert panel.report_button.parentWidget() is panel.connect_button.parentWidget()
    assert panel.report_button.width() >= panel.report_button.sizeHint().width()
    assert panel.report_button.height() >= 36
    qtbot.mouseClick(panel.report_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: "FileNotFoundError" in panel.log.toPlainText())
    assert panel.isVisible()
    assert panel._connection.connected
    qtbot.waitUntil(lambda: not panel.worker.is_busy)
    assert panel.move_button.isEnabled()
    destination[0] = tmp_path / "TC motor דוח.json"
    qtbot.mouseClick(panel.report_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: "Setup report saved:" in panel.log.toPlainText())
    report = json.loads(destination[0].read_text(encoding="utf-8"))
    assert report["identity"]["simulation"] is True
    assert report["connection_request"]["mode"] == "Mock"
    assert panel.position_label.text() == "Motor location (0–40 mm): 0.000000"


def test_report_cannot_overwrite_selected_safety_profile(qtbot, motor_window, tmp_path, monkeypatch):
    path = tmp_path / "profile.json"
    path.write_text("existing reviewed profile", encoding="utf-8")
    monkeypatch.setattr("hhg_control.tc_motor.gui.motor_panel.QFileDialog.getSaveFileName",
                        lambda *_args: (str(path), "JSON (*.json)"))
    # Use a mock factory for all physical-mode UI actions; no serial resource opens.
    panel = motor_window(lambda _: MotorSequencer(MockMotor(MotorLimits(0, 10, 1, 2, 2))))
    panel.mode_combo.setCurrentText("Physical")
    panel.profile_edit.setText(str(path))
    connect_mock(qtbot, panel)
    qtbot.mouseClick(panel.report_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: "separate from the active safety profile" in panel.log.toPlainText())
    assert path.read_text(encoding="utf-8") == "existing reviewed profile"




def test_motion_test_stop_prevents_another_step_and_restores_button(qtbot, motor_window, tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QMessageBox

    started, release = threading.Event(), threading.Event()
    poll_started, release_poll = threading.Event(), threading.Event()
    motor_window.gates.extend((release, release_poll))
    dispatched = []

    class GatedMotor(MockMotor):
        block_poll = False

        def get_status(self):
            if self.block_poll:
                self.block_poll = False
                poll_started.set()
                assert release_poll.wait(3)
            return super().get_status()

        def move_to(self, target_mm):
            super().move_to(target_mm)
            dispatched.append(target_mm)
            started.set()
            assert release.wait(3)

    motor = GatedMotor(MotorLimits(0, 10, 1, 2, 2), initial_position_mm=5)
    panel = motor_window(lambda _: MotorSequencer(motor))
    panel.poll_timer.setInterval(60_000)
    panel.mode_combo.setCurrentText("Physical")
    panel.transport_combo.setCurrentIndex(panel.transport_combo.findData(LABVIEW_INSPECTION))
    panel.profile_edit.setText(str(tmp_path / "reviewed-profile.json"))
    panel.test_combo.setCurrentIndex(panel.test_combo.findData(SHORT_MOVE))
    qtbot.mouseClick(panel.connect_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(panel.test_button.isEnabled)
    assert not panel.move_button.isEnabled()
    reports = tmp_path / "reports"
    monkeypatch.setattr("hhg_control.tc_motor.gui.motor_panel.REPORTS_DIR", reports)
    monkeypatch.setattr(QMessageBox, "question", lambda *_args: QMessageBox.StandardButton.Yes)
    motor.block_poll = True
    assert panel.worker.submit("snapshot")
    try:
        qtbot.waitUntil(poll_started.is_set)
        assert panel.worker.is_busy and panel.test_button.isEnabled()
        qtbot.mouseClick(panel.test_button, Qt.MouseButton.LeftButton)
        assert panel.worker.test_kind == SHORT_MOVE and not dispatched
    finally:
        release_poll.set()
    try:
        qtbot.waitUntil(started.is_set)
        assert panel.stop_button.isEnabled() and panel.stop_button.text() == "STOP ALL — stop test"
        qtbot.mouseClick(panel.stop_button, Qt.MouseButton.LeftButton)
    finally:
        release.set()
    qtbot.waitUntil(lambda: not panel.worker.is_busy and panel.resume_button.isEnabled()
                   and panel.stop_button.text() == "STOP ALL — keep servo holding")
    assert dispatched == [5.01] and not motor.get_status().is_moving
    assert not panel.test_button.isEnabled()
    target, = reports.glob("TC_motor_test_short_move_*.json")
    report = json.loads(target.read_text(encoding="utf-8"))
    assert report["outcome"] == "cancelled" and not report["blocks"][0]["steps"]
    assert report["stop_verification_error"] is None and report["stop_latched"]


def test_profiled_test_stop_all_stops_motor_during_endurance(qtbot, motor_window, tmp_path):
    entered, release = threading.Event(), threading.Event()
    motor_window.gates.append(release)
    stopped = threading.Event()

    class EnduranceMotor(MockMotor):
        def persistent_status(self):
            entered.set()
            assert release.wait(3)
            return self.get_status()

        def stop(self):
            super().stop()
            stopped.set()

    motor = EnduranceMotor(MotorLimits(0, 10, 1, 2, 2), initial_position_mm=5)
    panel = motor_window(lambda _: MotorSequencer(motor))
    panel.poll_timer.setInterval(60_000)
    panel.mode_combo.setCurrentText("Physical")
    panel.transport_combo.setCurrentIndex(panel.transport_combo.findData(LABVIEW_INSPECTION))
    panel.profile_edit.setText(str(tmp_path / "reviewed-profile.json"))
    qtbot.mouseClick(panel.connect_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(panel.test_button.isEnabled)
    report_path = tmp_path / "endurance.json"
    assert panel.worker.submit("run_motor_test", ENDURANCE, str(report_path), 300, 0.05, 1, 30, 0)
    try:
        qtbot.waitUntil(entered.is_set)
        assert panel.stop_button.text() == "STOP ALL — stop test"
        qtbot.mouseClick(panel.stop_button, Qt.MouseButton.LeftButton)
    finally:
        release.set()
    qtbot.waitUntil(lambda: stopped.is_set() and not panel.worker.is_busy and panel.resume_button.isEnabled())
    assert panel.stop_button.text() == "STOP ALL — keep servo holding"
    assert json.loads(report_path.read_text(encoding="utf-8"))["outcome"] == "cancelled"


def test_stop_is_responsive_during_motion_and_requires_resume(qtbot, motor_window):
    started = threading.Event()
    owner_threads = []

    class RecordingMotor(MockMotor):
        def move_to(self, target_mm):
            owner_threads.append(threading.get_ident())
            super().move_to(target_mm)
            started.set()

    driver = RecordingMotor(MotorLimits(0, 10, 1, 2, 2))
    panel = motor_window(lambda _: MotorSequencer(driver, poll_interval_s=.01))
    connect_mock(qtbot, panel)
    ticks = []
    timer = QTimer(panel)
    timer.setInterval(5)
    timer.timeout.connect(lambda: ticks.append(True))
    timer.start()
    panel.target_spin.setValue(2)
    qtbot.mouseClick(panel.move_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(started.is_set)
    qtbot.waitUntil(lambda: len(ticks) >= 3)
    assert panel.stop_button.isEnabled()
    assert not panel.move_button.isEnabled()
    qtbot.mouseClick(panel.stop_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: panel.resume_button.isEnabled(), timeout=3000)
    assert not panel.move_button.isEnabled()
    assert panel.worker.is_stop_latched
    assert owner_threads == [owner_threads[0]]
    assert owner_threads[0] != threading.get_ident()
    assert 0 <= driver.get_position() < 2
    qtbot.mouseClick(panel.resume_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: panel.move_button.isEnabled())


def test_stop_cancels_an_accepted_but_unstarted_move(qtbot):
    """Use the condition to control dispatch rather than assume thread ordering."""
    calls = []

    class RecordingMotor(MockMotor):
        def move_to(self, target_mm):
            calls.append(target_mm)
            super().move_to(target_mm)

    driver = RecordingMotor(MotorLimits(0, 10, 1, 2, 2))
    seq = MotorSequencer(driver)
    worker = MotorWorker(lambda _: seq)
    worker.start()
    try:
        assert worker.submit("connect", ConnectionSettings())
        qtbot.waitUntil(lambda: not worker.is_busy)
        with worker._condition:
            assert worker.submit("move_to", 1, 5, 0)
            worker.request_stop()
        qtbot.waitUntil(lambda: not worker.is_busy)
        assert calls == []
        assert seq.stop_requested
        assert not worker.submit("move_to", 1, 5, 0)
    finally:
        worker.request_disconnect(close_window=True)
        qtbot.waitUntil(lambda: not worker.isRunning(), timeout=3000)




def test_close_stops_disconnects_and_releases_worker(qtbot, motor_window):
    driver = MockMotor(MotorLimits(0, 10, 1, 2, 2))
    sequence = MotorSequencer(driver, poll_interval_s=.01)
    panel = motor_window(lambda _: sequence)
    connect_mock(qtbot, panel)
    panel.target_spin.setValue(2)
    qtbot.mouseClick(panel.move_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: panel._status.is_moving)
    panel.close()
    qtbot.waitUntil(lambda: not panel.worker.isRunning(), timeout=3000)
    qtbot.waitUntil(lambda: not panel.isVisible())
    assert not driver.is_connected
    assert sequence.stop_requested and not driver.motion_enabled


def test_close_during_pending_connection_waits_for_safe_disconnect(qtbot, motor_window):
    entered = threading.Event()
    release = threading.Event()
    motor_window.gates.append(release)

    class SlowConnect(MockMotor):
        def connect(self):
            entered.set()
            if not release.wait(3):
                raise MotorError("Test connection gate timed out.")
            return super().connect()

    driver = SlowConnect(MotorLimits(0, 10, 1, 2, 2))
    panel = motor_window(lambda _: MotorSequencer(driver))
    qtbot.mouseClick(panel.connect_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(entered.is_set)
    panel.close()
    assert panel.isVisible()
    assert panel.worker.isRunning()
    assert panel.worker.is_stop_latched
    release.set()
    qtbot.waitUntil(lambda: not panel.worker.isRunning(), timeout=3000)
    qtbot.waitUntil(lambda: not panel.isVisible())
    assert not driver.is_connected


def test_stop_wins_over_in_progress_resume(qtbot, motor_window):
    entered = threading.Event()
    release = threading.Event()
    motor_window.gates.append(release)

    class SlowResume(MotorSequencer):
        def acknowledge_stop(self):
            entered.set()
            if not release.wait(3):
                raise MotorError("Test resume gate timed out.")
            super().acknowledge_stop()

    panel = motor_window(lambda _: SlowResume(MockMotor(MotorLimits(0, 10, 1, 2, 2))))
    connect_mock(qtbot, panel)
    qtbot.mouseClick(panel.stop_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: panel.resume_button.isEnabled())
    qtbot.mouseClick(panel.resume_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(entered.is_set)
    qtbot.mouseClick(panel.stop_button, Qt.MouseButton.LeftButton)
    assert panel.worker.is_stop_latched
    release.set()
    qtbot.waitUntil(lambda: panel.resume_button.isEnabled())
    assert panel.worker.is_stop_latched
    assert not panel.move_button.isEnabled()


def test_failed_stop_keeps_close_pending_window_open(qtbot, motor_window):
    class FailingStop(MockMotor):
        fail_stop = True

        def stop(self):
            if self.fail_stop:
                raise MotorError("Injected stop failure.")
            return super().stop()

    driver = FailingStop(MotorLimits(0, 10, 1, 2, 2))
    panel = motor_window(lambda _: MotorSequencer(driver))
    try:
        connect_mock(qtbot, panel)
        panel.close()
        qtbot.waitUntil(lambda: "unconfirmed" in panel.log.toPlainText())
        assert panel.isVisible()
        assert panel.worker.isRunning()
        assert driver.is_connected
        assert not panel.move_button.isEnabled()
        assert not panel._closing
    finally:
        driver.fail_stop = False
    panel.close()
    qtbot.waitUntil(lambda: not panel.worker.isRunning(), timeout=3000)
    assert not driver.is_connected






def test_inspection_serial_fault_pauses_polling_and_closes_without_stop(qtbot, motor_window):
    serial = SyntheticSerial()
    panel = motor_window(lambda _: MotorSequencer(
        SMC100Motor("COM21", transport_factory=lambda: serial)))
    panel.mode_combo.setCurrentText("Physical")
    qtbot.mouseClick(panel.connect_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: panel._connection.connected and not panel.worker.is_busy)
    assert panel.position_label.text() == "Motor location (0–40 mm): 2.000000"
    assert "inspection only" in panel.identity_label.text() and not panel.move_button.isEnabled()
    serial.corrupt_position = True
    assert panel.worker.submit("snapshot")
    qtbot.waitUntil(lambda: panel._connection.communication_uncertain and not panel.worker.is_busy)
    assert not panel.poll_timer.isActive()
    assert panel.position_label.text() == "Motor location (0–40 mm): unknown"
    assert "state unverified" in panel.state_label.text()
    assert panel.worker.submit("snapshot") is False
    first_error_count = panel.log.toPlainText().count("SMC100 query TP failed")
    panel._poll()
    panel._poll()
    assert panel.log.toPlainText().count("SMC100 query TP failed") == first_error_count == 1
    assert not panel.move_button.isEnabled()
    qtbot.mouseClick(panel.disconnect_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: not panel._connection.has_session)
    assert serial.closed
    assert "Inspection port released after serial fault" in panel.log.toPlainText()
    assert not any(command.startswith(("1ST", "1PA")) for command in serial.commands)
    panel.close()
    qtbot.waitUntil(lambda: not panel.worker.isRunning())


def test_labview_inspection_recovers_on_separate_polls_and_pauses_on_failed_retry(qtbot, motor_window, monkeypatch):
    from hhg_control.tc_motor.drivers import labview_inspection

    frame = "b1 d5 05 82 82 82 9a 9a 6a 0a"

    class InspectionPeer(SyntheticSerial):
        opens = 0
        last_exchange = {}
        corrupt_status = 0

        def open(self):
            self.opens += 1
            super().open()

        def query(self, text):
            if text == "1TS" and self.corrupt_status:
                self.commands.append(text)
                self.corrupt_status -= 1
                self.last_exchange = {"command": text, "rx_hex": frame}
                raise InvalidSerialBytes(f"RX hex={frame}")
            return super().query(text)

        def write(self, text):
            pytest.fail(f"Query-only inspection must not dispatch {text}")

    peer = InspectionPeer()
    monkeypatch.setattr(labview_inspection, "LabviewInspectionTransport", lambda _: peer)
    monkeypatch.setattr(LabviewInspectionMotor, "FAULT_QUIET_S", 0)
    panel = motor_window()
    panel.poll_timer.setInterval(60_000)
    panel.mode_combo.setCurrentText("Physical")
    panel.transport_combo.setCurrentIndex(panel.transport_combo.findData(LABVIEW_INSPECTION))
    qtbot.mouseClick(panel.connect_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: panel._connection.connected and not panel.worker.is_busy)
    assert peer.opens == 2 and not panel.move_button.isEnabled() and not panel.stop_button.isEnabled()
    snapshot = ["1VE", "1ZX?", "1TS", "1TP", "1TP"]
    assert peer.commands[-len(snapshot):] == snapshot

    peer.corrupt_status = 1
    peer.responses["TP"] = "2.125"
    assert panel.worker.submit("snapshot")
    qtbot.waitUntil(lambda: "Inspection recovered on a fresh session:" in panel.log.toPlainText())
    assert peer.opens == 4 and panel.position_label.text() == "Motor location (0–40 mm): 2.125000"
    assert peer.commands[-len(snapshot):] == snapshot
    assert frame in panel.log.toPlainText()
    qtbot.waitUntil(lambda: not panel.worker.is_busy)

    peer.corrupt_status = 1
    assert panel.worker.submit("snapshot")
    qtbot.waitUntil(lambda: panel.log.toPlainText().count("Inspection recovered on a fresh session:") == 2
                   and not panel.worker.is_busy)
    assert peer.opens == 6 and panel.poll_timer.isActive()

    peer.corrupt_status = 2
    assert panel.worker.submit("snapshot")
    qtbot.waitUntil(lambda: panel._connection.communication_uncertain and not panel.worker.is_busy)
    assert peer.opens == 8 and not panel.poll_timer.isActive()
    assert "fresh inspection read failed" in panel.log.toPlainText()
    assert panel.position_label.text() == "Motor location (0–40 mm): unknown"
    assert not panel.worker.submit("snapshot")
    qtbot.mouseClick(panel.disconnect_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: not panel._connection.has_session and not panel.worker.is_busy)
    assert peer.closed
    qtbot.mouseClick(panel.connect_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: panel._connection.connected and not panel.worker.is_busy)
    assert peer.opens == 10 and panel.poll_timer.isActive()
    panel.close()
    qtbot.waitUntil(lambda: not panel.worker.isRunning())
    # Qt can deliver the queued finished signal after the worker has stopped.
    qtbot.waitUntil(lambda: not panel.isVisible())
    assert peer.closed


def test_disconnect_interrupts_labview_inspection_recovery(qtbot, motor_window, monkeypatch):
    peer = SyntheticSerial()
    driver = LabviewInspectionMotor("COM21", transport_factory=lambda: peer)
    entered_recovery = threading.Event()
    wait = driver._wait_for_clean_window
    original_query = peer.query

    def query(command):
        if command == "1TP" and peer.corrupt_position:
            raise InvalidSerialBytes("synthetic corrupt frame")
        return original_query(command)

    def wait_for_cancel():
        entered_recovery.set()
        wait()

    monkeypatch.setattr(peer, "query", query)
    monkeypatch.setattr(driver, "_wait_for_clean_window", wait_for_cancel)
    monkeypatch.setattr(driver, "FAULT_QUIET_S", 10)
    panel = motor_window(lambda _: MotorSequencer(driver))
    panel.poll_timer.setInterval(60_000)
    panel.mode_combo.setCurrentText("Physical")
    panel.transport_combo.setCurrentIndex(panel.transport_combo.findData(LABVIEW_INSPECTION))
    qtbot.mouseClick(panel.connect_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: panel._connection.connected and not panel.worker.is_busy)
    peer.corrupt_position = True
    assert panel.worker.submit("snapshot")
    qtbot.waitUntil(entered_recovery.is_set)
    commands = list(peer.commands)
    panel.close()
    qtbot.waitUntil(lambda: not panel.worker.isRunning(), timeout=2000)
    assert peer.closed and peer.commands == commands


def test_labview_inspection_renewal_refuses_changed_identity():
    peer = SyntheticSerial()
    driver = LabviewInspectionMotor("COM21", transport_factory=lambda: peer)
    seq = MotorSequencer(driver)
    seq.connect()
    seq.snapshot()
    peer.responses["ZX?"] = "OTHER"
    begin = len(peer.commands)
    with pytest.raises(MotorError, match="identity changed"):
        seq.snapshot()
    assert driver.communication_uncertain and not driver.motion_enabled
    assert seq.disconnect() and peer.closed
    assert peer.commands[begin:] == ["1VE", "1ZX?"]


@pytest.mark.parametrize("faults", [1, 2])
def test_inspection_report_waits_for_poll_and_saves_identity_fault_evidence(
    qtbot, motor_window, monkeypatch, tmp_path, faults,
):
    peer = SyntheticSerial()
    peer.last_exchange = {}
    driver = LabviewInspectionMotor("COM21", transport_factory=lambda: peer)
    panel = motor_window(lambda _: MotorSequencer(driver))
    panel.poll_timer.setInterval(60_000)
    panel.mode_combo.setCurrentText("Physical")
    panel.transport_combo.setCurrentIndex(panel.transport_combo.findData(LABVIEW_INSPECTION))
    qtbot.mouseClick(panel.connect_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: panel._connection.connected and not panel.worker.is_busy)

    frame = "26 2b c5 51 05 b5 48 53 0d"
    entered, release = threading.Event(), threading.Event()
    motor_window.gates.append(release)
    query = peer.query
    attempts = 0

    def read(command):
        nonlocal attempts
        if command == "1ZX?":
            attempts += 1
            if attempts == 1:
                entered.set()
                assert release.wait(3)
            if attempts <= faults:
                peer.commands.append(command)
                peer.last_exchange = {"command": command, "rx_hex": frame}
                raise InvalidSerialBytes(f"RX hex={frame}")
        return query(command)

    target = tmp_path / "inspection.json"
    monkeypatch.setattr(peer, "query", read)
    monkeypatch.setattr(driver, "FAULT_QUIET_S", 0)
    monkeypatch.setattr("hhg_control.tc_motor.gui.motor_panel.QFileDialog.getSaveFileName",
                        lambda *_args: (str(target), "JSON (*.json)"))
    begin = len(peer.commands)
    assert panel.worker.submit("snapshot")
    try:
        qtbot.waitUntil(entered.is_set)
        assert panel.report_button.isEnabled() and panel.worker.is_busy
        qtbot.mouseClick(panel.report_button, Qt.MouseButton.LeftButton)
    finally:
        release.set()
    qtbot.waitUntil(lambda: "Setup report saved:" in panel.log.toPlainText() and not panel.worker.is_busy)
    report = json.loads(target.read_text(encoding="utf-8"))
    assert attempts == 2 and panel.report_button.isEnabled()
    assert report["last_successful_status"]["native_position"] == 2
    assert report["status_source"] == "Last completed inspection snapshot"
    expected = ["1VE", "1ZX?"] * 2
    if faults == 1:
        expected += ["1TS", "1TP", "1TP"]
        assert report["status"]["native_position"] == 2
        assert report["transport"]["inspection_recovery"]["wire"]["rx_hex"] == frame
        assert panel.poll_timer.isActive() and not report["communication_uncertain"]
    else:
        assert report["status"] is None and report["communication_uncertain"]
        assert report["transport"]["inspection_last_exchange"]["rx_hex"] == frame
        assert not panel.poll_timer.isActive()
    assert peer.commands[begin:] == expected


@pytest.mark.parametrize(("stationary_reads", "confirmed"), [
    (["2.125", "2.125000"], 2.125),
    (["2.125", "9", "2.125"], 2.125),
    (["2.125", "9", "9.1"], None),
])
def test_labview_inspection_confirms_stationary_position(stationary_reads, confirmed, monkeypatch):
    peer = SyntheticSerial()
    driver = LabviewInspectionMotor("COM21", transport_factory=lambda: peer)
    seq = MotorSequencer(driver)
    seq.connect()
    positions = iter(stationary_reads)
    query = peer.query

    def read(command):
        if command == "1TP":
            peer.responses["TP"] = next(positions)
        return query(command)

    monkeypatch.setattr(peer, "query", read)
    status = seq.snapshot()
    assert status.is_ready and status.position_mm is None and status.native_position == confirmed
    assert not seq.communication_uncertain and not seq.motion_enabled
    if confirmed is None:
        assert "position unconfirmed" in status.state
    assert peer.commands.count("1TP") == 1 + len(stationary_reads)
    seq.disconnect()


def test_labview_inspection_restarts_position_agreement_after_corrupt_read(monkeypatch):
    peer = SyntheticSerial()
    driver = LabviewInspectionMotor("COM21", transport_factory=lambda: peer)
    seq = MotorSequencer(driver)
    seq.connect()
    frame = "4c 15 d5 0a"
    reads = iter(["9", InvalidSerialBytes(frame), "2", "2"])
    sent = []
    query = peer.query

    def read(command):
        if command == "1TP":
            value = next(reads)
            sent.append(value)
            if isinstance(value, InvalidSerialBytes):
                peer.last_exchange = {"command": command, "rx_hex": frame}
                raise value
            peer.responses["TP"] = value
        return query(command)

    monkeypatch.setattr(peer, "query", read)
    monkeypatch.setattr(driver, "FAULT_QUIET_S", 0)
    assert seq.snapshot().native_position == 2
    assert sent[0] == "9" and sent[2:] == ["2", "2"]
    assert driver.recovered_exchange["wire"]["rx_hex"] == frame
    assert driver.transport_details["inspection_recovery_count"] == 1
    seq.disconnect()


def test_rejected_connect_cleans_session_and_allows_new_attempt(qtbot, motor_window):
    serials = []

    def factory(_):
        serial = SyntheticSerial()
        if not serials:
            serial.responses["TE"] = "M"
        serials.append(serial)
        return MotorSequencer(SMC100Motor("COM21", transport_factory=lambda: serial))

    panel = motor_window(factory)
    panel.mode_combo.setCurrentText("Physical")
    panel.transport_combo.setCurrentIndex(1)
    qtbot.mouseClick(panel.connect_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: "Controller command error M" in panel.log.toPlainText()
                    and not panel.worker.is_busy)
    log = panel.log.toPlainText()
    assert log.index("Serial transport: serial") < log.index("Controller command error M")
    assert serials[0].closed and not panel._connection.has_session
    assert panel.connect_button.isEnabled()
    qtbot.mouseClick(panel.connect_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: panel._connection.connected and not panel.worker.is_busy)
    assert len(serials) == 2 and not serials[1].closed


def test_motion_profile_serial_fault_requires_explicit_physical_recovery(
        qtbot, motor_window, monkeypatch):
    serial = SyntheticSerial()
    version = serial.responses["VE"]
    reviewed = SafetyProfile(MotorLimits(1, 9, 1, 2, 2), version, "LTA-HS", .0001,
                             .1, True, True, True)
    panel = motor_window(lambda _: MotorSequencer(
        SMC100Motor("COM21", profile=reviewed, transport_factory=lambda: serial)))
    panel.mode_combo.setCurrentText("Physical")
    panel.profile_edit.setText("synthetic test profile")
    qtbot.mouseClick(panel.connect_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: panel._connection.connected and not panel.worker.is_busy)
    serial.corrupt_position = True
    assert panel.worker.submit("snapshot")
    qtbot.waitUntil(lambda: panel._connection.communication_uncertain and not panel.worker.is_busy)
    panel.close()
    qtbot.waitUntil(lambda: panel._cleanup_uncertain and not panel.worker.is_busy)
    assert panel.isVisible() and panel.recovery_button.isVisible()
    assert "1ST" in serial.commands and not serial.closed
    command_count = len(serial.commands)
    monkeypatch.setattr("hhg_control.tc_motor.gui.motor_panel.QInputDialog.getText",
                        lambda *_args: ("STATIONARY", True))
    qtbot.mouseClick(panel.recovery_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: not panel._connection.has_session)
    assert serial.closed and len(serial.commands) == command_count
    assert "software STOP remains unverified" in panel.log.toPlainText()
    panel.close()
    qtbot.waitUntil(lambda: not panel.worker.isRunning())


@pytest.mark.parametrize("operation,args", [("acknowledge_stop", ()), ("save_setup_report", ("report.json",))])
def test_resume_and_report_can_follow_a_background_poll_but_not_motion(qtbot, operation, args):
    worker = MotorWorker(lambda _: None)
    worker._busy = True
    worker._active_operation = "snapshot"
    assert worker.can_submit_test
    assert worker.submit(operation, *args)
    assert worker._pending == (operation, args)
    worker._pending = None
    worker._active_operation = "move_to"
    assert not worker.submit(operation, *args)


@pytest.mark.parametrize("stop_latched", [False, True])
def test_no_control_changes_state_during_a_background_poll(qtbot, motor_window, stop_latched):
    """A 0.5 s status poll must never make any button or field blink."""
    from PyQt6.QtWidgets import QAbstractButton, QAbstractSpinBox, QComboBox, QLineEdit
    panel = motor_window()
    connect_mock(qtbot, panel)
    panel.poll_timer.stop()
    qtbot.waitUntil(lambda: not panel.worker.is_busy, timeout=3000)
    panel._show_busy(False)
    if stop_latched:
        panel._stop_latched = True
    panel._refresh_controls()

    def states():
        widgets = [w for kind in (QAbstractButton, QAbstractSpinBox, QComboBox, QLineEdit)
                   for w in panel.findChildren(kind)]
        return {(type(w).__name__, w.objectName(), getattr(w, "text", lambda: "")(), i):
                (w.isEnabled(), w.isVisible()) for i, w in enumerate(widgets)}

    idle = states()
    with panel.worker._condition:
        panel.worker._busy = True
        panel.worker._active_operation = "snapshot"
    try:
        panel._busy = True
        panel._refresh_controls()
        assert states() == idle
    finally:
        with panel.worker._condition:
            panel.worker._busy = False
            panel.worker._active_operation = None
        panel._busy = False
