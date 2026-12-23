"""The program knows only real instruments, and the offline tests can never reach them."""

import importlib
import inspect
import re
from pathlib import Path

import pytest

from hhg_control.camera.drivers.not_connected import NotConnectedCamera

ROOT = Path(__file__).resolve().parents[1]


def _program_files():
    for folder in ("src", "scripts"):
        for path in (ROOT / folder).rglob("*.py"):
            if "tests" not in path.relative_to(ROOT).parts:
                yield path


def test_program_never_uses_the_test_fakes():
    pattern = re.compile(r"tests\.fakes|\bMockPcoCamera\b|\bMockMotor\b|SimulatedTriggerCamera")
    assert [str(p) for p in _program_files() if pattern.search(p.read_text(encoding="utf-8"))] == []


@pytest.mark.parametrize("library", ["pco", "pyvisa", "serial"])
def test_instrument_libraries_cannot_be_imported_by_tests(library):
    with pytest.raises(ImportError):
        importlib.import_module(library)


def test_not_connected_camera_refuses_every_command_and_can_be_closed():
    camera = NotConnectedCamera()
    assert not camera.is_connected
    assert camera.get_roi() == (0, 0, 2560, 2160)
    for command in (camera.connect, lambda: camera.set_exposure_time(0.01), lambda: camera.acquire_frames(1),
                    lambda: camera.set_readout_mode(camera.get_readout_mode()), camera.start_live,
                    lambda: camera.set_trigger_mode(camera.get_trigger_mode())):
        with pytest.raises(RuntimeError, match="[Nn]o camera is connected|not connected"):
            command()
    camera.close()
    assert not camera.is_connected


def test_both_windows_open_the_real_motor_only_with_the_lab_safety_profile(monkeypatch):
    """The other tests replace these connections, so check here what they would open."""
    from hhg_control.gui.camera import motor_axis
    from hhg_control.tc_motor.drivers import smc100
    from hhg_control.tc_motor.gui import motor_panel, workers
    from hhg_control.tc_motor.lab_settings import LAB_PROFILE_PATH, load_lab_profile

    opened = []

    class Refused(Exception):
        pass

    def motor(resource, **options):
        opened.append((resource, options["axis"], options["profile"]))
        raise Refused  # nothing is ever connected here

    monkeypatch.setattr(smc100, "SMC100Motor", motor)
    with pytest.raises(Refused):
        motor_axis.create_scan_motor()
    with pytest.raises(Refused):
        workers.create_sequencer(workers.ConnectionSettings("COM21", 1, str(LAB_PROFILE_PATH), "visa"))
    lab = load_lab_profile()
    assert opened == [("COM21", 1, lab)] * 2
    default = inspect.signature(motor_panel.MotorPanel.__init__).parameters["sequencer_factory"].default
    assert default is workers.create_sequencer
