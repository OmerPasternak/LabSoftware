"""Stand-in the camera window uses while no camera is connected."""

from __future__ import annotations

from typing import Any, Dict

from .base_camera import BaseCamera, ReadoutMode, TriggerMode


class NotConnectedCamera(BaseCamera):
    """Answer questions about the pco.edge 5.5's sensor; do no I/O and accept no command.

    ``is_connected`` is always False. It needs no SDK, so the window opens on any
    PC. The sensor size (pixels) and ROI steps are the pco.edge 5.5's fixed values,
    so ROI fields can be edited before connecting. Every camera command raises
    ``RuntimeError``; ``close()`` succeeds and does nothing. Use a new instance
    after each disconnect.
    """

    def connect(self) -> None:
        raise self._refusal()

    def close(self) -> None:
        """Nothing to release."""

    def get_sensor_info(self) -> Dict[str, Any]:
        """Return the pco.edge 5.5 sensor size in pixels; no identity, because nothing is connected."""
        return {"model": "not connected", "serial_number": "", "width": 2560, "height": 2160}

    def get_roi_limits(self) -> Dict[str, Any]:
        """Return the pco.edge 5.5 ROI steps and minimum size in pixels, as its driver does."""
        return {"steps": (4, 1), "minimum": (64, 16), "symmetric": (False, False)}

    def get_exposure_time(self) -> float:
        """Return the exposure (s) a new connection starts with."""
        return self._exposure_time_s

    def get_trigger_mode(self) -> TriggerMode:
        """Return the trigger mode a new connection starts with."""
        return self._trigger_mode

    def set_exposure_time(self, exposure_s: float) -> None:
        raise self._refusal()

    def set_trigger_mode(self, mode: TriggerMode) -> None:
        raise self._refusal()

    def set_readout_mode(self, mode: ReadoutMode) -> None:
        raise self._refusal()

    def acquire_frames(self, num_frames: int):
        raise self._refusal()

    @staticmethod
    def _refusal() -> RuntimeError:
        return RuntimeError("No camera is connected.")
