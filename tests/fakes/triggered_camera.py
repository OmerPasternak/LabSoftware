"""Mock pco.edge with a simulated external trigger, for offline tests only.

``SimulatedTriggerCamera`` keeps the driver interface of ``MockPcoCamera``
unchanged. In free-running mode it behaves exactly like the plain mock. In
``TriggerMode.EXTERNAL_EXPOSURE_START`` it models the laser trigger:

* pulses arrive at ``pulse_rate_hz`` (None = laser trigger off);
* the camera accepts a pulse only when the previous frame is finished. The
  frame time is ``max(exposure, rows / rows_per_s) * (1 + margin)``, so it
  scales with ROI height like the pco.edge in Global Shutter (455 fps at
  128 rows, about 58,000 rows/s); a too-tall ROI catches every 2nd or 3rd pulse;
* without pulses, a read waits ``trigger_timeout_s`` and raises TimeoutError,
  like the SDK's wait for a new image;
* the camera writes the binary BCD timestamp of each accepted pulse into the
  first 14 pixels of row 0 (``pco_timestamp``), as the real sensor does;
* optional faults: a FIFO overflow in recordings from a given ROI height (optionally
  latching ``state_unknown`` like a driver lockout), and a trigger that stops
  after a number of frames.

No time passes between pulses beyond the plain mock's exposure sleep, so the
simulated camera clock runs faster than wall time. Nothing here talks to
hardware.
"""

from __future__ import annotations

import math
import time
from datetime import datetime, timedelta

import numpy as np

from hhg_control.camera.drivers.base_camera import TriggerMode
from hhg_control.camera.drivers.pco_timestamp import EPOCH, TIMESTAMP_PIXELS

from .camera import MockPcoCamera

SIMULATED_ROWS_PER_S = 455 * 128  # datasheet: 455 fps at 2560 x 128, USB 3.0 Global Shutter


def encode_bcd_timestamp(counter: int, time_us: int) -> np.ndarray:
    """Return the 14 uint16 pixel values the camera writes for ``counter`` and ``time_us``.

    ``time_us`` is microseconds since 2000-01-01. Used by the simulated camera
    only, to imitate what the sensor itself writes into row 0.
    """
    stamp = EPOCH + timedelta(microseconds=int(time_us))
    digits = (f"{int(counter) % 10**8:08d}" + f"{stamp.year:04d}{stamp.month:02d}{stamp.day:02d}"
              f"{stamp.hour:02d}{stamp.minute:02d}{stamp.second:02d}{stamp.microsecond:06d}")
    pairs = [digits[i:i + 2] for i in range(0, len(digits), 2)]
    return np.array([(int(p[0]) << 4) | int(p[1]) for p in pairs], dtype=np.uint16)


class SimulatedTriggerCamera(MockPcoCamera):
    """Plain mock plus a simulated laser trigger (see module docstring). Units: Hz, s, rows."""

    def __init__(
        self,
        *,
        pulse_rate_hz: float | None = 1000.0,
        rows_per_s: float = SIMULATED_ROWS_PER_S,
        margin: float = 0.03,
        trigger_timeout_s: float = 0.05,
        timestamp_in_image: bool = True,
        fifo_overflow_from_rows: int | None = None,
        lockout_on_overflow: bool = False,
        trigger_lost_after_frames: int | None = None,
    ) -> None:
        super().__init__()
        self.pulse_rate_hz = pulse_rate_hz
        self.rows_per_s = float(rows_per_s)
        self.margin = float(margin)
        self.trigger_timeout_s = float(trigger_timeout_s)
        self.timestamp_in_image = timestamp_in_image
        self.fifo_overflow_from_rows = fifo_overflow_from_rows
        self.lockout_on_overflow = lockout_on_overflow
        self.trigger_lost_after_frames = trigger_lost_after_frames
        self.state_unknown = False
        self.triggered_frames = 0
        self._pulse_index: int | None = None
        self._clock_start_us = (datetime.now() - EPOCH) // timedelta(microseconds=1)

    def frame_time_s(self) -> float:
        """Simulated time the camera needs per triggered frame at the current ROI, in seconds."""
        x0, y0, x1, y1 = self.get_roi()
        return max(self._exposure_time_s, (y1 - y0) / self.rows_per_s) * (1 + self.margin)

    def acquire_live_frame(self, timeout_s: float | None = None):
        """Live frame; in triggered mode waits at most ``timeout_s`` for a pulse."""
        if not getattr(self, "_live_active", False):
            raise RuntimeError("Live acquisition is not active.")
        frames, metadata = self._acquire(1, timeout_s, recording=False)
        return frames[0], metadata[0]

    def acquire_frames(self, num_frames: int):
        """Free-running: the plain mock. Triggered: one frame per accepted simulated pulse."""
        return self._acquire(num_frames, None, recording=True)

    def _acquire(self, num_frames: int, timeout_s: float | None, *, recording: bool):
        if self.state_unknown:
            raise RuntimeError("Camera state unknown; close and reconnect before acquisition.")
        if self.get_trigger_mode() != TriggerMode.EXTERNAL_EXPOSURE_START:
            return super().acquire_frames(num_frames)
        lost = self.trigger_lost_after_frames is not None and self.triggered_frames >= self.trigger_lost_after_frames
        if self.pulse_rate_hz is None or lost:
            wait = self.trigger_timeout_s if timeout_s is None else min(timeout_s, self.trigger_timeout_s)
            time.sleep(wait)
            raise TimeoutError("Simulated camera: no external trigger pulse arrived.")
        x0, y0, x1, y1 = self.get_roi()
        # The recorder FIFO only exists in recordings; a live frame cannot overflow it.
        if recording and self.fifo_overflow_from_rows is not None and y1 - y0 >= self.fifo_overflow_from_rows:
            if self.lockout_on_overflow:
                self.state_unknown = True
            raise RuntimeError("PCO FIFO overflow or recorder error (simulated): {'bFIFOOverflow': 1}")
        images, metadata = super().acquire_frames(num_frames)
        rate = float(self.pulse_rate_hz)
        pulses_per_frame = max(1, math.ceil(self.frame_time_s() * rate - 1e-9))
        for index, meta in enumerate(metadata):
            self._pulse_index = 0 if self._pulse_index is None else self._pulse_index + pulses_per_frame
            time_us = self._clock_start_us + round(self._pulse_index * 1e6 / rate)
            if self.timestamp_in_image and x1 - x0 >= TIMESTAMP_PIXELS:
                # The simulated sensor writes its own timestamp, as the camera does.
                images[index, 0, :TIMESTAMP_PIXELS] = encode_bcd_timestamp(meta["frame_id"], time_us)
            meta.update(camera_timestamp=time_us / 1e6, timestamp_source="simulated_trigger_clock",
                        simulated_pulse_index=self._pulse_index)
            self.triggered_frames += 1
        return images, metadata
