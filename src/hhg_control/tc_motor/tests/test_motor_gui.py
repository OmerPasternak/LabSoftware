"""Offline acceptance of the separate motor GUI and its cancellation lifecycle."""

import threading
import json
import time
from dataclasses import replace

import pytest
from PyQt6.QtCore import QTimer, Qt

from hhg_control.tc_motor.gui import motor_panel as motor_panel_module
from hhg_control.tc_motor.gui.motor_panel import MotorPanel
from hhg_control.tc_motor.gui.workers import ConnectionSettings, MotorWorker
from hhg_control.tc_motor.drivers.base import MotorError, MotorLimits
from hhg_control.tc_motor.drivers.labview_inspection import LABVIEW_INSPECTION, LabviewInspectionMotor
from tests.fakes.motor import MockMotor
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


def fake_sequencer(_settings=None):
    """Factory for windows that do not need a special motor; never opens a port."""
    return MotorSequencer(MockMotor(MotorLimits(0, 10, 1, 2, 2)))


# Windows whose motor thread did not end in time. They are kept alive on purpose: Qt aborts
# Python when a running thread is deleted, and that would hide the test's real error.
_UNSTOPPED_WINDOWS = []


@pytest.fixture
def motor_window(qtbot):
    """Build motor windows, and delete them only after their motor threads have ended.

    Closing the window only *asks* its thread to stop and release the motor. Do not
    register these windows with ``qtbot.addWidget``: pytest-qt deletes its widgets
    before any fixture cleans up, so on a busy PC the thread is still stopping the
    motor. Qt then aborts Python without a traceback ("QThread: Destroyed while
    thread is still running").
    """
    windows = []
    gates = []

    def build(factory=fake_sequencer):
        panel = MotorPanel(sequencer_factory=factory)
        windows.append(panel)
        panel.show()
        return panel

    build.gates = gates
    yield build
    for gate in gates:
        gate.set()
    for panel in windows:
        panel.close()
    try:
        qtbot.waitUntil(lambda: not any(panel.worker.isRunning() for panel in windows), timeout=5000)
    except BaseException:
        _UNSTOPPED_WINDOWS.extend(windows)
        raise
    for panel in windows:
        panel.deleteLater()


def is_idle(panel):
    """True once the motor thread is idle and the window has shown it.

    ``worker.is_busy`` changes inside the motor thread; the buttons follow a moment
    later, when the window receives the thread's signal. Waiting for the thread alone
    and then checking a button is a race.
    """
    return not panel.worker.is_busy and not panel._busy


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
    assert not panel.move_button.isEnabled() and not panel.report_button.isEnabled()
    assert panel.transport_combo.isEnabled()
    assert selections == [] and "lab safety profile always applied" in panel.banner.text()
    assert panel.position_label.text() == "Motor location (0–40 mm): —" and "not loaded" in panel.limits_label.text()
    panel.transport_combo.setCurrentIndex(1)
    assert panel.transport_combo.currentData() == "serial"
    connect_mock(qtbot, panel)
    assert selections[0].transport == "serial"
    assert selections[0].resource == "COM21" and selections[0].axis == 1
    assert not panel.transport_combo.isEnabled()
    assert not panel.com_port_spin.isEnabled()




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
    qtbot.waitUntil(lambda: is_idle(panel))
    assert panel.move_button.isEnabled()
    destination[0] = tmp_path / "TC motor דוח.json"
    qtbot.mouseClick(panel.report_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: "Setup report saved:" in panel.log.toPlainText())
    report = json.loads(destination[0].read_text(encoding="utf-8"))
    assert report["identity"]["simulation"] is True
    assert report["connection_request"]["mode"] == "Physical"
    assert panel.position_label.text() == "Motor location (0–40 mm): 0.000000"


def test_report_cannot_overwrite_selected_safety_profile(qtbot, motor_window, tmp_path, monkeypatch):
    path = tmp_path / "profile.json"
    path.write_text("existing reviewed profile", encoding="utf-8")
    monkeypatch.setattr("hhg_control.tc_motor.gui.motor_panel.QFileDialog.getSaveFileName",
                        lambda *_args: (str(path), "JSON (*.json)"))
    panel = motor_window(lambda _: MotorSequencer(MockMotor(MotorLimits(0, 10, 1, 2, 2))))
    monkeypatch.setattr(motor_panel_module, "LAB_PROFILE_PATH", str(path))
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
    panel.transport_combo.setCurrentIndex(panel.transport_combo.findData(LABVIEW_INSPECTION))
    monkeypatch.setattr(motor_panel_module, "LAB_PROFILE_PATH", str(tmp_path / "reviewed-profile.json"))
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
    qtbot.waitUntil(lambda: is_idle(panel) and panel.resume_button.isEnabled()
                   and panel.stop_button.text() == "STOP ALL — keep servo holding")
    assert dispatched == [5.01] and not motor.get_status().is_moving
    assert not panel.test_button.isEnabled()
    target, = reports.glob("TC_motor_test_short_move_*.json")
    report = json.loads(target.read_text(encoding="utf-8"))
    assert report["outcome"] == "cancelled" and not report["blocks"][0]["steps"]
    assert report["stop_verification_error"] is None and report["stop_latched"]


def test_profiled_test_stop_all_stops_motor_during_endurance(qtbot, motor_window, tmp_path, monkeypatch):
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
    panel.transport_combo.setCurrentIndex(panel.transport_combo.findData(LABVIEW_INSPECTION))
    monkeypatch.setattr(motor_panel_module, "LAB_PROFILE_PATH", str(tmp_path / "reviewed-profile.json"))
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
    qtbot.waitUntil(lambda: stopped.is_set() and is_idle(panel) and panel.resume_button.isEnabled())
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


@pytest.fixture
def slow_stopping_motor():
    """A motor that needs 0.2 s to stop. Requested before ``motor_window``, so checked after it."""
    class SlowStop(MockMotor):
        def stop(self):
            time.sleep(0.2)
            return super().stop()

    driver = SlowStop(MotorLimits(0, 10, 1, 2, 2))
    yield driver
    assert not driver.is_connected and not driver.motion_enabled


def test_window_left_open_by_a_test_is_deleted_only_after_its_motor_stopped(
        slow_stopping_motor, qtbot, motor_window):
    """The check is in the fixtures' cleanup; deleting the window too early aborts Python."""
    panel = motor_window(lambda _: MotorSequencer(slow_stopping_motor))
    connect_mock(qtbot, panel)
    assert slow_stopping_motor.is_connected and panel.worker.isRunning()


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
    qtbot.mouseClick(panel.connect_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: panel._connection.connected and is_idle(panel))
    assert panel.position_label.text() == "Motor location (0–40 mm): 2.000000"
    assert "inspection only" in panel.identity_label.text() and not panel.move_button.isEnabled()
    serial.corrupt_position = True
    assert panel.worker.submit("snapshot")
    qtbot.waitUntil(lambda: panel._connection.communication_uncertain and is_idle(panel))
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
    panel.transport_combo.setCurrentIndex(panel.transport_combo.findData(LABVIEW_INSPECTION))
    qtbot.mouseClick(panel.connect_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: panel._connection.connected and is_idle(panel))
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
    panel.transport_combo.setCurrentIndex(1)
    qtbot.mouseClick(panel.connect_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: "Controller command error M" in panel.log.toPlainText()
                    and is_idle(panel))
    log = panel.log.toPlainText()
    assert log.index("Serial transport: serial") < log.index("Controller command error M")
    assert serials[0].closed and not panel._connection.has_session
    assert panel.connect_button.isEnabled()
    qtbot.mouseClick(panel.connect_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: panel._connection.connected and is_idle(panel))
    assert len(serials) == 2 and not serials[1].closed


def test_motion_profile_serial_fault_requires_explicit_physical_recovery(
        qtbot, motor_window, monkeypatch):
    serial = SyntheticSerial()
    version = serial.responses["VE"]
    reviewed = SafetyProfile(MotorLimits(1, 9, 1, 2, 2), version, "LTA-HS", .0001,
                             .1, True, True, True)
    panel = motor_window(lambda _: MotorSequencer(
        SMC100Motor("COM21", profile=reviewed, transport_factory=lambda: serial)))
    monkeypatch.setattr(motor_panel_module, "LAB_PROFILE_PATH", "synthetic test profile")
    qtbot.mouseClick(panel.connect_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: panel._connection.connected and is_idle(panel))
    serial.corrupt_position = True
    assert panel.worker.submit("snapshot")
    qtbot.waitUntil(lambda: panel._connection.communication_uncertain and is_idle(panel))
    panel.close()
    qtbot.waitUntil(lambda: panel._cleanup_uncertain and is_idle(panel))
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
    qtbot.waitUntil(lambda: is_idle(panel), timeout=3000)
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


def test_physical_connections_always_use_the_lab_safety_profile(qtbot, motor_window):
    """No profile field: every physical connection is built with the lab profile and lab settle time."""
    from hhg_control.tc_motor.gui.workers import create_sequencer
    from hhg_control.tc_motor.lab_settings import LAB_PROFILE_PATH, load_lab_profile
    selections = []
    panel = motor_window(lambda settings: selections.append(settings) or MotorSequencer(
        MockMotor(MotorLimits(0, 10, 1, 2, 2))))
    assert not hasattr(panel, "profile_edit") and not hasattr(panel, "profile_button")
    assert not hasattr(panel, "settle_spin")  # settle time is lab-wide, not a GUI field
    assert "lab safety profile always applied" in panel.banner.text()
    qtbot.mouseClick(panel.connect_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: bool(selections))
    assert selections[0].profile_path == str(LAB_PROFILE_PATH)
    for transport in ("visa", "serial", LABVIEW_INSPECTION):
        seq = create_sequencer(ConnectionSettings("COM21", transport=transport))
        assert isinstance(seq.driver, SMC100Motor) and seq.driver.profile == load_lab_profile()


def test_target_or_step_to_an_end_or_past_it_shows_a_message(qtbot, motor_window, monkeypatch):
    lab_like = MotorLimits(0.00005, 40, 5, 20, 39.99995)
    panel = motor_window(lambda _settings: MotorSequencer(MockMotor(lab_like, initial_position_mm=5)))
    connect_mock(qtbot, panel)
    qtbot.waitUntil(lambda: panel._status is not None and panel.move_button.isEnabled())
    messages, sent = [], []
    monkeypatch.setattr("hhg_control.tc_motor.gui.motor_panel.QMessageBox.warning",
                        lambda *args: messages.append(args[-1]))
    monkeypatch.setattr(panel.worker, "submit", lambda *args: sent.append(args))
    for target in (0, 40, -1, 45):
        panel.target_spin.setValue(target)
        panel.move_button.click()
    for step, button in ((5, panel.minus_button), (40, panel.plus_button)):
        panel.step_spin.setValue(step)
        button.click()
    assert messages == ["Choose a value between 0 and 40"] * 6
    assert panel.log.toPlainText().count("Choose a value between 0 and 40") == 6  # refusals stay in the log
    assert not [call for call in sent if call[0].startswith("move")]
    panel.target_spin.setValue(0.05)
    panel.move_button.click()
    assert [call[:2] for call in sent if call[0].startswith("move")] == [("move_to", 0.05)]
    monkeypatch.undo()
