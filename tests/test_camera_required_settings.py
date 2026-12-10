"""Lab-required camera settings: applied, verified and recorded (offline, no hardware)."""

import json
from types import SimpleNamespace

import h5py
import pytest

import hhg_control.drivers.pco_edge as pco_edge
from hhg_control.camera.drivers import camera_defaults
from hhg_control.camera.drivers.mock_camera import MockPcoCamera
from hhg_control.camera.sequencer.scan_manager import CameraScanManager
from tests.test_pco_driver_contract import FakePcoCamera


def _pco_camera(monkeypatch, fake):
    monkeypatch.setattr(pco_edge, "pco", SimpleNamespace(Camera=lambda interface, serial: fake))
    monkeypatch.setattr(pco_edge, "PCO_AVAILABLE", True)
    return pco_edge.PcoEdgeCamera(serial="12345")


def test_table_states_lab_wishes():
    table = camera_defaults.REQUIRED_CAMERA_SETTINGS
    assert table["timestamp"] == "binary"
    assert table["noise filter"] == "off"
    assert table["pixel rate"] is None


def test_connect_applies_and_verifies_required_settings(monkeypatch):
    fake = FakePcoCamera("USB 3.0")
    camera = _pco_camera(monkeypatch, fake)
    camera.connect()
    try:
        # Pixel rate is not written; timestamp and noise filter are.
        assert fake.configuration_writes == [{"timestamp": "binary", "noise filter": "off"}]
        config = camera.get_camera_configuration()
        assert config["timestamp"] == "binary" and config["noise filter"] == "off"
        assert config["pixel rate"] == 95_333_333
        assert isinstance(config["roi"], list)
        json.dumps(config)
    finally:
        camera.close()


def test_connect_refuses_when_camera_keeps_other_value(monkeypatch):
    class StubbornCamera(FakePcoCamera):
        """Ignores writes to the noise filter, like a camera that refuses it."""

        @property
        def configuration(self):
            return dict(self._configuration)

        @configuration.setter
        def configuration(self, values):
            self._configuration.update({k: v for k, v in values.items() if k != "noise filter"})

    fake = StubbornCamera("USB 3.0")
    camera = _pco_camera(monkeypatch, fake)
    with pytest.raises(ConnectionError, match=r"'noise filter'.*wanted 'off'.*reports 'on'"):
        camera.connect()
    assert not camera.is_connected and camera._cam is None


def test_noise_filter_not_listed_is_not_set_and_recorded_not_supported(monkeypatch):
    fake = FakePcoCamera("USB 3.0")
    del fake._configuration["noise filter"]
    camera = _pco_camera(monkeypatch, fake)
    camera.connect()
    try:
        assert fake.configuration_writes == [{"timestamp": "binary"}]
        assert "noise filter" not in camera.get_camera_configuration()
        attrs = camera_defaults.describe_camera_configuration(camera.get_camera_configuration())
        assert attrs["camera_noise_filter"] == "not supported"
    finally:
        camera.close()


def test_configuration_readback_refused_while_recording(monkeypatch):
    fake = FakePcoCamera("USB 3.0")
    camera = _pco_camera(monkeypatch, fake)
    camera.connect()
    fake.is_recording = True
    with pytest.raises(RuntimeError, match="Stop recording"):
        camera.get_camera_configuration()
    fake.is_recording = False
    camera.close()


def test_reboot_verification_rechecks_required_settings(monkeypatch):
    fake = FakePcoCamera("USB 3.0")
    camera = _pco_camera(monkeypatch, fake)
    camera.connect()
    try:
        saved = camera._snapshot_reboot_settings()
        assert "timestamp" not in saved["configuration"]
        assert "noise filter" not in saved["configuration"]
        roi, trigger = camera.get_roi(), camera.get_trigger_mode()
        camera._verify_reboot_settings(saved, roi, trigger, camera.get_requested_exposure_time())
        fake._configuration["timestamp"] = "off"
        with pytest.raises(ConnectionError, match="'timestamp'"):
            camera._verify_reboot_settings(saved, roi, trigger, camera.get_requested_exposure_time())
    finally:
        fake._configuration["timestamp"] = "binary"
        camera.close()


def test_mock_reports_lab_values_and_refuses_on_request():
    camera = MockPcoCamera()
    camera.connect()
    config = camera.get_camera_configuration()
    assert (config["timestamp"], config["noise filter"]) == ("binary", "off")
    camera.close()

    refusing = MockPcoCamera()
    refusing.simulate_refused_setting("timestamp", "off")
    with pytest.raises(ConnectionError, match=r"'timestamp'.*wanted 'binary'.*reports 'off'"):
        refusing.connect()
    assert not refusing.is_connected

    unsupported = MockPcoCamera()
    unsupported.simulated_noise_filter_supported = False
    unsupported.connect()
    assert "noise filter" not in unsupported.get_camera_configuration()


def test_scan_step_file_records_camera_settings(tmp_path):
    camera = MockPcoCamera()
    camera.connect()
    camera.set_roi((0, 0, 64, 16))
    manager = CameraScanManager(camera, tmp_path)
    path, _ = manager._acquire_and_save_step(
        "cfg", 0, "Setpoint", 1.0, 2, run_id="t", batch_size=2, queue_batches=None,
        abort_check=None)
    with h5py.File(path, "r") as f:
        attrs = dict(f.attrs)
    assert attrs["camera_timestamp_mode"] == "binary"
    assert attrs["camera_noise_filter"] == "off"
    assert attrs["camera_pixel_rate_hz"] == 286_000_000
    assert attrs["camera_timestamp_pixels"] == "row 0, columns 0-13: camera BCD timestamp"
    decoded = json.loads(attrs["camera_configuration_json"])
    assert decoded["timestamp"] == "binary" and decoded["pixel rate"] == 286_000_000


def test_driver_without_readback_is_recorded_as_unknown():
    attrs = camera_defaults.describe_camera_configuration({})
    assert attrs["camera_timestamp_mode"] == "unknown"
    assert attrs["camera_noise_filter"] == "unknown"
