"""
Hardware-independent mock emulator for pco.edge 5.5 sCMOS camera.
Simulates a challenging multi-line spectrum, read noise and structured background.
"""

import time
# Diagnostics clock, bound at import so tests that fake ``time`` keep working.
from time import perf_counter_ns as _diagnostic_ns
from datetime import datetime
from typing import Tuple, List, Dict, Any
import numpy as np
from hhg_control.camera.drivers.base_camera import BaseCamera, CameraSafetyError, ReadoutMode, TriggerMode
from hhg_control.camera.drivers.camera_defaults import DISCONNECT_EXPOSURE_S, REQUIRED_CAMERA_SETTINGS
from hhg_control.safe_io import check_stack_memory


class MockPcoCamera(BaseCamera):
    """Mock emulator matching the pco.edge 5.5 USB camera."""

    WIDTH: int  = 2560
    HEIGHT: int = 2160
    # Deliberately unequal/irregular lines, including weak even-like features.
    # Synthetic detector positions only: these are not wavelength calibrations.
    SPECTRAL_PEAKS = (
        (240, 18, 1.0), (440, 25, 0.025), (655, 16, 0.18),
        (830, 30, 0.006), (1040, 21, 0.65), (1215, 35, 0.06),
        (1400, 17, 0.012), (1595, 28, 0.40), (1780, 20, 0.032),
        (2005, 32, 0.80), (2240, 22, 0.009),
    )

    @property
    def can_pause_acquisition(self) -> bool:
        """Synthetic frames can wait for storage without losing camera frames."""
        return True

    def __init__(self) -> None:
        super().__init__()
        self._model  = "pco.edge 5.5 USB (EMULATOR)"
        self._serial = "MOCK-EDGE-5501"
        self._rng = np.random.default_rng(42)

        # Keep construction cheap so the GUI can appear before GO is pressed.
        # Simulation arrays are prepared by the connection worker, not the UI thread.
        self._gaussian_profile: np.ndarray | None = None
        self._dark_bank: np.ndarray | None = None
        self._dark_idx = 0
        self._frame_count = 0
        self._delay_time_s = 0.0
        self._external_trigger_input_enabled = False
        self._external_trigger_input_polarity = "rising edge"
        # Simulated camera configuration, using pco.Camera.configuration keys.
        # Power-on values deliberately differ from the lab's required settings,
        # so connect() has to apply them. Pixel rate is in Hz.
        self.simulated_noise_filter_supported = True
        self._refused_settings: dict[str, Any] = {}
        self._configuration: dict[str, Any] = {}
        self._reset_simulated_configuration()

    def _reset_simulated_configuration(self) -> None:
        """Put the simulated camera in its vendor-default state (as pco.Camera() does)."""
        self._configuration = {"timestamp": "off", "pixel rate": 286_000_000}
        if self.simulated_noise_filter_supported:
            self._configuration["noise filter"] = "on"

    def simulate_refused_setting(self, key: str, value: Any) -> None:
        """Test hook: the simulated camera ignores writes to ``key`` and reports ``value``.

        Opt-in. Used to test that ``connect()`` refuses a camera that will not
        take a required setting.
        """
        self._refused_settings[key] = value
        self._configuration[key] = value

    def _prepare_simulation_data(self) -> None:
        """Build separated bright/weak lines and a noisy sloping background.

        Relative peaks span over 160:1 with different widths and spacings.
        This stresses segmentation; it is not a validated optical/MCP model.
        Full-sensor arrays stay fixed-size, independent of measurement length.
        """
        if self._gaussian_profile is not None and self._dark_bank is not None:
            return

        # Narrow spectral lines share a vertically confined Gaussian envelope.
        y, x = np.ogrid[:self.HEIGHT, :self.WIDTH]
        center_y = self.HEIGHT // 2
        sigma_y = 100.0
        spectrum = np.zeros(self.WIDTH, dtype=np.float32)
        for center, sigma, strength in self.SPECTRAL_PEAKS:
            spectrum += (strength * np.exp(-0.5 * ((x.ravel()-center)/sigma)**2)).astype(np.float32)
        self._gaussian_profile = (np.exp(-0.5*((y-center_y)/sigma_y)**2)
                                  * spectrum[None, :]).astype(np.float32)

        # Shot noise covers every spectral line, within ±4 sigma vertically.
        self._roi_y1 = max(0, int(center_y - 4 * sigma_y))
        self._roi_y2 = min(self.HEIGHT, int(center_y + 4 * sigma_y))
        self._roi_x1 = 0
        self._roi_x2 = self.WIDTH

        # Pre-generate bank of realistic dark noise patterns directly in uint16 for speed
        background = 100.0 + 0.008*x + 8*np.sin(x/135.0) + 3*np.sin(x/11.0)
        self._dark_bank = np.clip(
            self._rng.normal(loc=background, scale=6.0, size=(4, self.HEIGHT, self.WIDTH)),
            0, 65535
        ).astype(np.uint16)

    # ------------------------------------------------------------------
    # Connection
    # ------------------------------------------------------------------

    def connect(self) -> None:
        """Prepare synthetic data and mark the mock connected; no hardware is used."""
        self._prepare_simulation_data()
        self._reset_simulated_configuration()
        for key, value in self._refused_settings.items():
            self._configuration[key] = value
        for key, value in REQUIRED_CAMERA_SETTINGS.items():
            if value is None or key in self._refused_settings:
                continue
            if key == "noise filter" and key not in self._configuration:
                continue  # camera does not support it: not written, as on the real SDK
            self._configuration[key] = value
        try:
            self.check_required_camera_settings(self._configuration)
        except ConnectionError as exc:
            self._is_connected = False
            raise ConnectionError(f"Failed to connect to mock camera: {exc}") from exc
        self._is_connected = True

    def get_camera_configuration(self) -> Dict[str, Any]:
        """Return a JSON-safe copy of the simulated camera configuration.

        Reports the lab's required settings after ``connect()``: ``"timestamp"``,
        ``"pixel rate"`` (Hz) and, if supported, ``"noise filter"``, plus the
        current exposure and delay in seconds and the ROI as a list.
        """
        if not self._is_connected:
            raise RuntimeError("Camera is not connected; configuration cannot be read.")
        x0, y0, x1, y1 = self.get_roi()
        return {**self._configuration,
                "exposure time": float(self._exposure_time_s),
                "delay time": float(self._delay_time_s),
                "roi": [x0 + 1, y0 + 1, x1, y1]}

    def close(self) -> None:
        """Simulate the 100 ms disconnect exposure; the shutter mode is left as set."""
        self.stop_live()
        if self._is_connected:
            self.set_exposure_time(DISCONNECT_EXPOSURE_S)
        self._is_connected = False

    def start_live(self, buffer_size: int = 4) -> None:
        """Start simulated live acquisition; buffer size is accepted for API parity."""
        del buffer_size
        if not self._is_connected:
            raise RuntimeError("Cannot start live acquisition: Mock camera is not connected.")
        self._live_active = True

    def acquire_live_frame(self, timeout_s: float | None = None) -> Tuple[np.ndarray, Dict[str, Any]]:
        """Acquire the next synthetic live frame within the configured exposure time."""
        del timeout_s
        if not getattr(self, "_live_active", False):
            raise RuntimeError("Live acquisition is not active.")
        frames, metadata = self.acquire_frames(1)
        return frames[0], metadata[0]

    # ------------------------------------------------------------------
    # Exposure
    # ------------------------------------------------------------------

    def set_exposure_time(self, exposure_s: float) -> None:
        if self._readout_mode == ReadoutMode.GLOBAL_SHUTTER and exposure_s > 0.1:
            raise CameraSafetyError("Global Shutter exposure must be at most 0.1 s (100 ms).")
        self.validate_exposure_time(exposure_s)
        self._exposure_time_s = float(exposure_s)

    def get_exposure_time(self) -> float:
        return self._exposure_time_s

    def get_delay_limits(self) -> tuple[float, float, float]:
        """Simulate a 0–1 s exposure-start delay with 1 ns increments."""
        return 0.0, 1.0, 1e-9

    def set_delay_time(self, delay_s: float) -> None:
        """Store simulated delay seconds; no physical trigger/timing is modeled."""
        if not self.is_connected or getattr(self, "_live_active", False):
            raise RuntimeError("Delay changes require a connected, idle camera.")
        self.validate_delay_time(delay_s)
        self._delay_time_s = float(delay_s)

    def get_delay_time(self) -> float:
        """Return simulated exposure-start delay seconds."""
        if not self.is_connected:
            raise RuntimeError("Camera is not connected.")
        return self._delay_time_s

    def set_trigger_mode(self, mode: TriggerMode) -> None:
        """Select simulated auto or external triggering without controlling hardware.

        The mock records the setting but does not wait for physical pulses.
        Exposure remains in seconds.
        """
        if not isinstance(mode, TriggerMode):
            raise ValueError("mode must be a TriggerMode value.")
        self._trigger_mode = mode

    def get_trigger_mode(self) -> TriggerMode:
        """Return the simulated acquisition trigger selection."""
        return self._trigger_mode

    def verify_acquisition_stopped(self) -> None:
        """Check the synchronous mock is connected and no live recorder is active."""
        if not self.is_connected or getattr(self, "_live_active", False):
            raise RuntimeError("Mock acquisition is not stopped and connected.")

    def get_external_trigger_input_settings(self) -> dict[str, object]:
        """Return simulated input settings; polarity does not model electrical pulses."""
        return {"enabled": self._external_trigger_input_enabled,
                "polarity": self._external_trigger_input_polarity}

    def set_external_trigger_input_enabled(self, enabled: bool) -> None:
        """Store external input enable state for contract tests; no hardware is controlled."""
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a bool.")
        self._external_trigger_input_enabled = enabled

    # ------------------------------------------------------------------
    # Sensor information & ROI
    # ------------------------------------------------------------------

    def get_sensor_info(self) -> Dict[str, Any]:
        return {
            "model":          self._model,
            "serial_number":  self._serial,
            "width":          self.WIDTH,
            "height":         self.HEIGHT,
            "bit_depth":      16,
            "pixel_size_um":  6.5,
            "interface":      "USB 3.0 (Emulated)",
            "readout_mode":   self._readout_mode.name,
        }

    def get_roi_limits(self) -> Dict[str, Any]:
        """Return simulated pco.edge 5.5 ROI limits, including off-center Y placement."""
        return {"steps": (4, 1), "minimum": (64, 16), "symmetric": (False, False)}

    def set_roi(self, roi: tuple[int, int, int, int]) -> None:
        """Simulate hardware sensor ROI in unbinned sensor pixels."""
        self.validate_roi(roi)
        self._roi = tuple(roi)

    # ------------------------------------------------------------------
    # Readout mode
    # ------------------------------------------------------------------

    def get_readout_mode(self) -> ReadoutMode:
        """Return the current simulated readout mode."""
        return self._readout_mode

    def set_readout_mode(self, mode: ReadoutMode) -> None:
        """Switch the simulated shutter mode without a hardware reboot."""
        if not isinstance(mode, ReadoutMode):
            raise ValueError("mode must be a ReadoutMode value.")
        if mode == ReadoutMode.GLOBAL_SHUTTER and self._exposure_time_s > 0.1:
            raise CameraSafetyError("Reduce exposure to at most 0.1 s before Global Shutter.")
        self._readout_mode = mode

    # ------------------------------------------------------------------
    # Frame acquisition
    # ------------------------------------------------------------------

    def iter_frames(self, num_frames: int, batch_size: int = 4, stop_check=None):
        """Yield synthetic batches and stamp ``last_recording_timing`` like the PCO driver.

        There is no SDK recorder: "record called/returned" mark the start of the
        sequence and "first_frame_ns" the end of the first synthetic batch
        (``perf_counter_ns``). Frames are not changed.
        """
        timing = {"record_called_ns": _diagnostic_ns()}
        timing["record_returned_ns"] = _diagnostic_ns()
        self.last_recording_timing = timing
        for batch in super().iter_frames(num_frames, batch_size, stop_check):
            timing.setdefault("first_frame_ns", _diagnostic_ns())
            yield batch

    def acquire_frames(self, num_frames: int) -> Tuple[np.ndarray, List[Dict[str, Any]]]:
        """Wait one configured exposure per frame, then synthesize ROI images.

        Exposure is in seconds; generation time adds to the simulated capture
        duration. No camera hardware or external trigger pulse is involved.
        """
        if not self._is_connected:
            raise RuntimeError("Cannot acquire frames: Mock camera is not connected.")
        if num_frames < 1:
            raise ValueError("num_frames must be >= 1.")

        roi = self.get_roi()
        check_stack_memory(num_frames, roi[3] - roi[1], roi[2] - roi[0])

        if self._gaussian_profile is None or self._dark_bank is None:
            raise RuntimeError("Mock camera simulation data was not initialized.")

        # Synthetic image generation is additional work, not a substitute for
        # the configured exposure. Every requested frame contributes its full
        # exposure duration, even when the image is generated quickly.
        time.sleep(self._exposure_time_s * num_frames)

        x0, y0, x1, y1 = self.get_roi()
        roi_h = y1 - y0
        roi_w = x1 - x0

        images = np.zeros((num_frames, roi_h, roi_w), dtype=np.uint16)
        metadata = []

        # Exposure-scaled peak signal with ±40 % sinusoidal modulation at 2 Hz
        base_peak = np.float32(min(50000.0, 5000.0 + (self._exposure_time_s / 0.010) * 8000.0))
        t_start   = time.time()
        modulation  = np.float32(1.0 + 0.40 * np.sin(2 * np.pi * 2.0 * t_start))
        peak_counts = np.float32(min(55000.0, float(base_peak * modulation)))

        # Compute intersection between beam footprint and requested ROI for fast localized noise
        by1 = max(self._roi_y1, y0)
        by2 = min(self._roi_y2, y1)
        bx1 = max(self._roi_x1, x0)
        bx2 = min(self._roi_x2, x1)
        has_beam = (by2 > by1 and bx2 > bx1)

        if has_beam:
            beam_sub = self._gaussian_profile[by1:by2, bx1:bx2] * peak_counts
            shot_std = np.sqrt(np.maximum(beam_sub, 1.0, dtype=np.float32))
            # Region within the output frame
            fy1, fy2 = by1 - y0, by2 - y0
            fx1, fx2 = bx1 - x0, bx2 - x0

        for i in range(num_frames):
            dark_frame = self._dark_bank[self._dark_idx % len(self._dark_bank), y0:y1, x0:x1].copy()
            self._dark_idx += 1

            if has_beam:
                shot_noise = (
                    self._rng.standard_normal(size=(by2 - by1, bx2 - bx1), dtype=np.float32) * shot_std
                )
                sig = np.clip(beam_sub + shot_noise, 0, 65535).astype(np.uint16)
                dark_frame[fy1:fy2, fx1:fx2] = np.clip(
                    dark_frame[fy1:fy2, fx1:fx2].astype(np.int32) + sig, 0, 65535
                ).astype(np.uint16)

            images[i] = dark_frame
            self._frame_count += 1

            t_now = time.time()
            metadata.append({
                "frame_id":          self._frame_count,
                "timestamp":         t_now,
                "camera_timestamp":  t_now,
                "camera_time_str":   datetime.now().strftime("%H:%M:%S.%f")[:-3],
                "timestamp_source":  "simulated_host_clock",
                "exposure_s":        self._exposure_time_s,
                "roi":               (x0, y0, x1, y1),
                "readout_mode":      self._readout_mode.name,
                "trigger_mode":      self._trigger_mode.value,
                "data_type":         "Synthetic unequal spectral lines + Gaussian-approximated shot noise + structured background",
                "simulated":         True,
            })

        return images, metadata
