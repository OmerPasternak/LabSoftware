"""Offline protocol/safety tests. All values and responses below are synthetic."""

from dataclasses import replace
import json
from types import SimpleNamespace
import sys

import pytest

from hhg_control.tc_motor.drivers.base import MotorError, MotorLimits, MotorSafetyError
from hhg_control.tc_motor.drivers.smc100 import SafetyProfile, SMC100Motor, VisaSerialTransport
from hhg_control.tc_motor.sequencer import MotorSequencer


VERSION = "SMC - Controller-driver version SYNTHETIC"


def profile():
    """Synthetic profile for a fictitious apparatus; never a physical calibration."""
    return SafetyProfile(MotorLimits(1, 9, 1, 2, 2), VERSION, "LTA-HS", 0.0001,
                         0.1, True, True, True)


class FakeTransport:
    """Vendor-protocol response fixture with a strict no-unknown-command map."""

    def __init__(self):
        self.commands = []
        self.opened = False
        self.closed = False
        self.responses = {"VE": VERSION, "ZX?": "LTA-HS", "TS": "000032", "TP": "2",
                          "TE": "@", "SU?": "0.0001", "VA?": "1", "AC?": "2",
                          "SL?": "0", "SR?": "10", "BA?": "0", "BH?": "0"}

    def open(self):
        self.opened = True

    def query(self, text):
        self.commands.append(text)
        assert text.startswith("1")
        command = text[1:]
        value = self.responses[command]
        if isinstance(value, Exception):
            raise value
        return "1" + command[:2] + value

    def write(self, text):
        self.commands.append(text)
        if text.startswith("1PA"):
            self.responses["TP"] = text[3:]

    def close(self):
        self.closed = True


def make_driver(*, reviewed=True):
    transport = FakeTransport()
    driver = SMC100Motor("ASRL21::INSTR", profile=profile() if reviewed else None,
                         transport_factory=lambda: transport)
    return driver, transport




def test_connect_is_inspection_only_and_does_not_guess_mm():
    driver, io = make_driver(reviewed=False)
    assert not io.opened
    info = driver.connect()
    assert not info.simulation and not info.units_verified
    status = driver.get_status()
    assert status.position_mm is None and status.native_position == 2
    io.commands.clear()
    report = MotorSequencer(driver).setup_report()
    assert io.commands == ["1TS", "1TP"]
    assert report["native_settings"]["SU"] == .0001
    assert report["reviewed_limits"] is None and not report["move_permitted_now"]
    with pytest.raises(MotorSafetyError):
        driver.get_position()
    with pytest.raises(MotorSafetyError):
        driver.move_to(3)
    assert all(not command.startswith(("1PA", "1OR", "1RS", "1MM")) for command in io.commands)
    driver.close()
    assert io.closed






def test_manual_release_requires_fault_and_attempted_stop():
    driver, io = make_driver(reviewed=True)
    seq = MotorSequencer(driver)
    seq.connect()
    with pytest.raises(MotorSafetyError, match="communication loss and an attempted STOP"):
        seq.release_after_manual_verification()
    assert driver.is_connected and not io.closed
    seq.disconnect()


def test_reviewed_move_uses_documented_protocol_and_preserves_configuration():
    driver, io = make_driver()
    driver.connect()
    driver.move_to(3)
    assert "1PA3.000000000000" in io.commands
    assert "1TP" in io.commands and "1TS" in io.commands
    assert "1TP?" not in io.commands and "1TS?" not in io.commands
    driver.stop()
    driver.close()
    assert "1ST" in io.commands
    assert not any(command.startswith(("1RS", "1OR", "1MM", "1DH")) for command in io.commands)
    for command in io.commands:
        assert command in {"1VE", "1ZX?", "1TS", "1TP", "1TE", "1ST", "1PA3.000000000000"} or command.endswith("?")


def test_profiled_endurance_read_is_query_only_even_if_unexpected_motion_is_reported():
    driver, io = make_driver()
    driver.connect()
    io.commands.clear()
    assert driver.persistent_status().is_ready
    io.responses["TS"] = "000028"
    assert driver.persistent_status().is_moving
    assert io.commands == ["1TS", "1TP", "1TS", "1TP"]
    assert not driver.motion_enabled
    io.responses["TS"] = "000033"
    driver.close()




@pytest.mark.parametrize("key,value", [("SU?", "0.1"), ("VA?", "2"), ("AC?", "3"),
                                      ("BA?", "0.01"), ("BH?", "0.01"),
                                      ("SL?", "1"), ("SR?", "9"), ("ZX?", "OTHER")])
def test_configuration_changes_are_rejected_before_motion(key, value):
    driver, io = make_driver()
    driver.connect()
    io.responses[key] = value
    # The periodic re-verification is due (same state as after 100 moves or a fault).
    driver._moves_since_verify = driver.SETTINGS_RECHECK_MOVES
    with pytest.raises(MotorSafetyError):
        driver.move_to(3)
    assert not driver.motion_enabled
    assert not any(c.startswith("1PA") for c in io.commands)
    driver.close()


def test_controller_fault_is_latched_even_when_ts_clears_it():
    driver, io = make_driver()
    driver.connect()
    io.responses["TS"] = "008032"  # Wrong ESP stage: boot-only fault must not disappear.
    assert driver.get_status().error_code == 128
    io.responses["TS"] = "000032"
    assert not driver.get_status().is_ready
    with pytest.raises(MotorSafetyError):
        driver.move_to(3)
    driver.close()


@pytest.mark.parametrize('state', ["0A", "28"])
def test_only_ready_states_allow_moves(state):
    driver, io = make_driver()
    driver.connect()
    io.responses["TS"] = "0000" + state
    with pytest.raises(MotorSafetyError):
        driver.move_to(3)
    assert not any(c.startswith("1PA") for c in io.commands)
    io.responses["TS"] = "000032"
    driver.close()


def test_timed_out_pa_error_check_attempts_stop_and_retains_uncertainty():
    driver, io = make_driver()
    driver.connect()
    original_write = io.write
    def fail_after_pa(command):
        original_write(command)
        if command.startswith("1PA"):
            io.responses["TE"] = TimeoutError("synthetic unplug")
    io.write = fail_after_pa
    with pytest.raises(MotorError, match="STOP is unconfirmed"):
        driver.move_to(3)
    assert "1ST" in io.commands
    assert not driver.motion_enabled
    with pytest.raises(MotorError, match="STOP"):
        driver.close()
    assert driver.is_connected and not io.closed


def test_wrong_axis_reply_latches_fault_and_never_retries_motion():
    driver, io = make_driver()
    driver.connect()
    io.query = lambda text: "2TP3"
    with pytest.raises(MotorError):
        driver.move_to(3)
    assert not driver.motion_enabled
    assert not any(c.startswith("1PA") for c in io.commands)


def test_move_rejects_encoder_rounding_outside_reviewed_boundary():
    driver, io = make_driver()
    driver.connect()
    with pytest.raises(MotorSafetyError):
        driver.move_to(1)
    assert not any(c.startswith("1PA") for c in io.commands)
    driver.close()


def test_profile_requires_actual_review_and_strict_json(tmp_path):
    with pytest.raises(MotorSafetyError):
        replace(profile(), units_confirmed_mm=False)
    with pytest.raises(MotorSafetyError):
        replace(profile(), expected_stage_reference="LTA-HL")
    from dataclasses import asdict
    data = asdict(profile())
    path = tmp_path / "reviewed.json"
    path.write_text(json.dumps({"schema_version": 1, **data}), encoding="utf-8")
    assert SafetyProfile.from_json(path) == profile()
    data["extra"] = "not accepted"
    path.write_text(json.dumps({"schema_version": 1, **data}), encoding="utf-8")
    with pytest.raises(MotorSafetyError):
        SafetyProfile.from_json(path)


def test_transport_configures_host_only_and_closes_resources(monkeypatch):
    from hhg_control.tc_motor.drivers import smc100
    monkeypatch.setattr(smc100, "_VISA_MANAGERS", {})
    calls = []
    session = SimpleNamespace(flush=lambda mask: calls.append(("flush", mask)),
                              close=lambda: calls.append("close port"))
    manager = SimpleNamespace(open_resource=lambda *a, **kw: session,
                              close=lambda: calls.append("close manager"))
    constants = SimpleNamespace(Parity=SimpleNamespace(none=0), StopBits=SimpleNamespace(one=10),
                                ControlFlow=SimpleNamespace(xon_xoff=1, none=0),
                                SerialTermination=SimpleNamespace(none=0),
                                AccessModes=SimpleNamespace(exclusive_lock=1),
                                BufferOperation=SimpleNamespace(discard_read_buffer=1))
    monkeypatch.setitem(sys.modules, "pyvisa", SimpleNamespace(
        ResourceManager=lambda backend: manager, constants=constants))
    transport = VisaSerialTransport("COM21")
    transport.open()
    assert session.baud_rate == 57600 and session.timeout == 300
    assert session.data_bits == 8 and session.flow_control == 0
    assert session.read_termination is None and session.write_termination == "\r\n"
    assert session.end_input == session.end_output == 0
    assert session.xon_char == "\x11" and session.xoff_char == "\x13"
    assert session.discard_null is False
    assert calls == [("flush", 1)]
    def fail_close():
        raise OSError("synthetic cleanup failure")
    session.close = fail_close
    with pytest.raises(MotorError, match="cleanup failed"):
        transport.close()
    assert transport._session is session and "close manager" not in calls
    session.close = lambda: calls.append("close port")
    transport.close()
    assert calls[-1] == "close port"
    assert "close manager" not in calls


def test_missing_python_dependency_has_exact_setup_command(monkeypatch):
    monkeypatch.setitem(sys.modules, "pyvisa", None)
    with pytest.raises(MotorError, match="setup_physical_mode.vbs"):
        VisaSerialTransport("COM21").open()


def test_missing_native_runtime_is_distinct_from_missing_python_package(monkeypatch):
    from hhg_control.tc_motor.drivers import smc100

    def unavailable(_backend):
        raise OSError("No VISA library")

    monkeypatch.setattr(smc100, "_VISA_MANAGERS", {})
    monkeypatch.setitem(sys.modules, "pyvisa", SimpleNamespace(
        ResourceManager=unavailable, constants=SimpleNamespace()))
    with pytest.raises(MotorError, match="PyVISA is installed.*NI-VISA"):
        VisaSerialTransport("COM21").open()


@pytest.mark.parametrize('resource,axis', [("", 1), ("COM21", 0), ("COM21", True)])
def test_explicit_serial_resource_and_address_only(resource, axis):
    with pytest.raises(MotorSafetyError):
        SMC100Motor(resource, axis=axis)



def test_invalid_target_at_physical_dispatch_boundary_never_sends_pa():
    driver,peer=make_driver();driver.connect();peer.commands.clear()
    with pytest.raises(MotorSafetyError):driver.move_to(99)
    assert not any(command.startswith('1PA') for command in peer.commands)


def test_inspection_only_serial_corruption_releases_port_without_motor_command():
    driver, io = make_driver(reviewed=False)
    seq = MotorSequencer(driver)
    seq.connect()
    io.responses["TP"] = UnicodeDecodeError("ascii", b"\xca", 0, 1, "invalid byte")
    with pytest.raises(MotorError, match="SMC100 query TP failed"):
        seq.snapshot()
    assert driver.communication_uncertain
    assert seq.disconnect() is True
    assert io.closed and not driver.is_connected
    assert not any(command.startswith(("1ST", "1PA")) for command in io.commands)



def test_motion_capable_serial_corruption_requires_external_verification_to_release():
    driver, io = make_driver(reviewed=True)
    seq = MotorSequencer(driver)
    seq.connect()
    io.responses["TP"] = UnicodeDecodeError("ascii", b"\xca", 0, 1, "invalid byte")
    with pytest.raises(MotorError, match="SMC100 query TP failed"):
        seq.snapshot()
    with pytest.raises(MotorError, match="STOP could not be confirmed"):
        seq.disconnect()
    assert driver.is_connected and not io.closed
    assert "1ST" in io.commands
    commands_before_release = list(io.commands)
    seq.release_after_manual_verification()
    assert io.closed and not driver.is_connected
    assert io.commands == commands_before_release  # Recovery closes the port; it sends no command.


def test_hard_travel_limit_rejects_profiles_and_targets_outside_0_to_40_mm():
    from hhg_control.tc_motor.drivers.smc100 import HARD_TRAVEL_MM
    assert HARD_TRAVEL_MM == (0.0, 40.0)
    with pytest.raises(MotorSafetyError, match="hard travel limit"):
        SafetyProfile(MotorLimits(1, 45, 1, 2, 2), VERSION, "LTA-HS", 0.0001, 0.1, True, True, True)
    driver, io = make_driver()
    driver.connect()
    driver.limits = MotorLimits(1, 45, 1, 2, 44)  # Simulate a profile that bypassed review.
    io.responses["TP"] = "39.5"
    io.commands.clear()
    with pytest.raises(MotorSafetyError, match="hard travel limit"):
        driver.move_to(41)
    assert not any(command.startswith("1PA") for command in io.commands)


def test_connect_records_and_clears_a_stale_command_error_instead_of_refusing():
    driver, io = make_driver()
    io.responses["TE"] = "M"  # Left by another program, e.g. LabVIEW sending while moving.
    original_query = io.query

    def query(text):
        reply = original_query(text)
        if text == "1TE":
            io.responses["TE"] = "@"  # Reading TE clears the register.
        return reply

    io.query = query
    info = driver.connect()
    assert info is not None and driver.motion_enabled
    assert driver.stale_command_error_at_connect == "M"
    assert driver.transport_details["stale_command_error_at_connect"] == "M"


def test_connect_still_refuses_a_fresh_command_error_after_settings_reads():
    driver, io = make_driver()
    io.responses["TE"] = "C"  # Persisting error: the later strict TE check must still refuse.
    with pytest.raises(MotorError, match="Controller command error C"):
        driver.connect()
    assert not driver.is_connected


def _lab_like_driver():
    """Fake-transport driver with lab-like 0.1-40 mm limits (synthetic, not the lab profile)."""
    transport = FakeTransport()
    transport.responses["SR?"] = "40.2"  # controller software limit leaves the 0.1 mm clearance
    lab = replace(profile(), limits=MotorLimits(0.1, 40, 1, 2, 2))
    driver = SMC100Motor("ASRL21::INSTR", profile=lab, transport_factory=lambda: transport)
    driver.connect()
    transport.commands.clear()
    return driver, transport


@pytest.mark.parametrize("target", [40.0, 0.1, 0.1 + 4e-5, 40.0 - 4e-5])
def test_target_within_half_count_of_a_limit_is_refused_without_latching(target):
    driver, io = _lab_like_driver()  # SU = 0.0001 mm, half count 5e-5 mm
    with pytest.raises(MotorSafetyError, match="half a count"):
        driver.move_to(target)
    assert io.commands == []  # no serial I/O at all, in particular no PA
    assert driver.motion_enabled
    driver.move_to(2.0)  # a following valid move still works
    assert "1PA2.000000000000" in io.commands
    driver.close()


def test_validate_target_accepts_targets_clear_of_the_limits_and_sends_nothing():
    driver, io = _lab_like_driver()
    assert driver.validate_target(0.1 + 6e-5) == 0.1 + 6e-5
    assert driver.validate_target(40.0 - 6e-5) == 40.0 - 6e-5
    with pytest.raises(MotorSafetyError):
        driver.validate_target(40.1)
    assert io.commands == []
    driver.close()


@pytest.mark.parametrize("start", ["0", "-0.00002", "0.05", "40", "40.00002"])
def test_motor_found_at_an_end_of_travel_connects_and_moves_back_inside(start):
    transport = FakeTransport()
    transport.responses.update({"SR?": "40.2", "TP": start})
    lab = replace(profile(), limits=MotorLimits(0.1, 40, 1, 2, 39.9))
    driver = SMC100Motor("ASRL21::INSTR", profile=lab, transport_factory=lambda: transport)
    sequencer = MotorSequencer(driver, poll_interval_s=0.001)
    sequencer.connect()
    assert driver.motion_enabled and driver.get_position() == float(start)
    transport.commands.clear()
    for target in (0.0, 0.1, 40.0, -0.01, 40.01):  # still never a target
        with pytest.raises(MotorSafetyError):
            sequencer.move_to(target)
    with pytest.raises(MotorSafetyError):  # a step further out
        sequencer.move_relative(-0.01 if float(start) < 1 else 0.01)
    assert not any(command.startswith("1PA") for command in transport.commands)
    assert driver.motion_enabled and not sequencer.stop_requested
    assert sequencer.move_to(5.0, settle_s=0).position_mm == 5.0
    assert sum(command.startswith("1PA") for command in transport.commands) == 1
    sequencer.disconnect()


@pytest.mark.parametrize("start", ["-0.01", "40.01", "45"])
def test_motor_found_outside_the_hard_travel_is_still_refused(start):
    transport = FakeTransport()
    transport.responses.update({"SR?": "40.2", "TP": start})
    lab = replace(profile(), limits=MotorLimits(0.1, 40, 1, 2, 39.9))
    driver = SMC100Motor("ASRL21::INSTR", profile=lab, transport_factory=lambda: transport)
    with pytest.raises(MotorSafetyError, match="outside"):
        driver.connect()
    assert not driver.is_connected
    assert not any(command.startswith("1PA") for command in transport.commands)


def test_move_started_inside_the_limits_still_stops_if_it_reads_outside_them():
    driver, io = _lab_like_driver()
    sequencer = MotorSequencer(driver, poll_interval_s=0.001)
    write = io.write

    def drift_out(text):
        write(text)
        if text.startswith("1PA"):
            io.responses["TP"] = "0.05"

    io.write = drift_out
    with pytest.raises(MotorSafetyError, match="outside"):
        sequencer.move_to(1.5, settle_s=0)
    assert "1ST" in io.commands and sequencer.stop_requested


def _move_with_readings(start, readings, target=5.0):
    """Move a lab-like motor found at ``start``; TP then returns ``readings`` in order."""
    transport = FakeTransport()
    transport.responses.update({"SR?": "40.2", "TP": start})
    lab = replace(profile(), limits=MotorLimits(0.1, 40, 1, 2, 39.9))
    sequencer = MotorSequencer(SMC100Motor("ASRL21::INSTR", profile=lab, transport_factory=lambda: transport),
                               poll_interval_s=0.001)
    sequencer.connect()
    query, left, moving = transport.query, list(readings), []

    def scripted(text):
        if moving and text == "1TS":
            transport.responses["TS"] = "000028" if left else "000033"
        if moving and text == "1TP":
            transport.responses["TP"] = left.pop(0) if left else str(target)
        return query(text)

    write = transport.write

    def started(text):
        write(text)
        if text.startswith("1PA"):
            moving.append(True)

    transport.query, transport.write = scripted, started
    return sequencer, transport, lambda: sequencer.move_to(target, settle_s=0)


@pytest.mark.parametrize("start, noisy", [("40", "40.00004"), ("39.99997", "40.00002"), ("0", "-0.00004")])
def test_encoder_noise_at_an_end_of_travel_does_not_stop_the_move(start, noisy):
    sequencer, io, move = _move_with_readings(start, [noisy])
    assert move().position_mm == 5.0
    assert "1ST" not in io.commands and not sequencer.stop_requested


def test_limits_are_watched_again_once_the_motor_is_back_inside():
    sequencer, io, move = _move_with_readings("0", ["0.05", "1", "0.05"])
    with pytest.raises(MotorSafetyError, match="outside"):
        move()
    assert "1ST" in io.commands and sequencer.stop_requested
