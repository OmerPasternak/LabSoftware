"""Background Qt workers for serialized camera operations."""

from contextlib import nullcontext
import json
from pathlib import Path
from threading import Event
import time
import os
import sys
import subprocess
from hhg_control.safe_io import filesystem_path

import numpy as np
from PyQt6.QtCore import QThread, pyqtSignal

from hhg_control.camera.sequencer.capture_pipeline import FileVerificationError
from hhg_control.camera.sequencer.scan_manager import CameraScanManager
from hhg_control.camera.sequencer.measurement_preview import MeasurementPreview
from hhg_control.camera.drivers.base_camera import BaseCamera, ReadoutMode, TriggerMode
from hhg_control.camera.drivers.camera_defaults import DEFAULT_CAMERA_SERIAL


class StorageDirectoryTask(QThread):
    """Resolve/create/open a user-selected folder away from the Qt event loop."""
    error_occurred = pyqtSignal(str)

    def __init__(self, folder):
        super().__init__()
        self.folder = folder

    def run(self):
        """Report all filesystem/open failures through the normal GUI error path."""
        try:
            folder = Path(self.folder).expanduser().resolve()
            filesystem_path(folder).mkdir(parents=True, exist_ok=True)
            if sys.platform == "win32": os.startfile(str(folder))
            else: subprocess.Popen(["xdg-open", str(folder)])
        except Exception as exc:
            self.error_occurred.emit(str(exc))


class CameraConnectTask(QThread):
    """Connect the pco.edge asynchronously, using the lab camera's fixed serial."""

    connected = pyqtSignal(object, float)  # camera, connection time (s)
    # (requested s, applied s): the camera's shutter mode does not allow the
    # requested exposure, so its longest one is used. Emitted before ``connected``.
    exposure_limited = pyqtSignal(float, float)
    error_occurred = pyqtSignal(str)

    def __init__(self, exposure_s: float, *, serial: str | None = None,
                 mode: ReadoutMode | None = None, roi=None,
                 trigger: TriggerMode = TriggerMode.AUTO_SEQUENCE) -> None:
        super().__init__()
        self.exposure_s = exposure_s
        self.serial = serial or DEFAULT_CAMERA_SERIAL
        self.mode, self.roi, self.trigger = mode, roi, trigger

    def run(self) -> None:
        started = time.perf_counter()
        camera: BaseCamera | None = None
        try:
            from hhg_control.camera.drivers.pco_edge import PcoEdgeCamera
            camera = PcoEdgeCamera(serial=self.serial)
            camera.connect()
            if self.mode is not None:
                camera.set_readout_mode(self.mode)
            # The camera may have been left in Global Shutter (100 ms at most).
            longest_s = camera.get_exposure_limits()[1]
            camera.set_exposure_time(min(self.exposure_s, longest_s))
            if self.exposure_s > longest_s:
                self.exposure_limited.emit(self.exposure_s, longest_s)
            if self.roi is not None:
                camera.set_roi(self.roi)
            camera.set_trigger_mode(self.trigger)
            self.connected.emit(camera, time.perf_counter() - started)
        except Exception as exc:
            if camera is not None:
                try:
                    camera.close()
                except Exception as cleanup:
                    self.error_occurred.emit(f"{exc}; cleanup failed, camera state unknown: {cleanup}")
                    return
            self.error_occurred.emit(str(exc))


class CameraDisconnectTask(QThread):
    """Apply disconnect defaults and close the camera off the GUI thread."""

    disconnected = pyqtSignal()
    error_occurred = pyqtSignal(str)

    def __init__(self, camera: BaseCamera, scan_manager: CameraScanManager | None = None) -> None:
        super().__init__()
        self.camera = camera
        self.scan_manager = scan_manager

    def run(self) -> None:
        try:
            if self.scan_manager is None:
                self.camera.close()
            else:
                self.scan_manager.disconnect()
            if self.camera.is_connected:
                raise RuntimeError("Camera still reports connected after close.")
            self.disconnected.emit()
        except Exception as exc:
            self.error_occurred.emit(str(exc))


class CameraModeTask(QThread):
    """Apply a camera readout mode, including any required firmware reboot."""

    mode_applied = pyqtSignal(object)
    timing_ready = pyqtSignal(dict)
    error_occurred = pyqtSignal(str)

    def __init__(self, scan_manager: CameraScanManager, mode: ReadoutMode) -> None:
        super().__init__()
        self.scan_manager = scan_manager
        self.mode = mode

    def run(self) -> None:
        try:
            started = time.perf_counter()
            self.scan_manager.set_readout_mode(self.mode)
            timing = dict(getattr(self.scan_manager.camera, "last_mode_switch_timing", {}))
            timing["worker_total_s"] = time.perf_counter() - started
            self.timing_ready.emit(timing)
            self.mode_applied.emit(self.mode)
        except Exception as exc:
            self.error_occurred.emit(str(exc))


class CameraExposureTask(QThread):
    """Apply and read back exposure seconds without blocking the GUI."""

    exposure_applied = pyqtSignal(float)
    error_occurred = pyqtSignal(str)

    def __init__(self, scan_manager: CameraScanManager, exposure_s: float) -> None:
        super().__init__()
        self.scan_manager, self.exposure_s = scan_manager, exposure_s

    def run(self) -> None:
        try:
            self.exposure_applied.emit(self.scan_manager.set_exposure_time(self.exposure_s))
        except Exception as exc:
            self.error_occurred.emit(str(exc))


class CameraTriggerTask(QThread):
    """Change camera trigger mode after acquisition stops, then verify readback."""

    trigger_applied = pyqtSignal(object)
    error_occurred = pyqtSignal(str)

    def __init__(self, scan_manager: CameraScanManager, mode: TriggerMode) -> None:
        super().__init__()
        self.scan_manager = scan_manager
        self.mode = mode

    def run(self) -> None:
        try:
            self.scan_manager.set_trigger_mode(self.mode)
            actual = self.scan_manager.get_trigger_mode()
            if actual != self.mode:
                raise RuntimeError(f"Camera reported trigger mode {actual.value!r} after setting {self.mode.value!r}.")
            self.trigger_applied.emit(actual)
        except Exception as exc:
            self.error_occurred.emit(str(exc))


class CameraRoiTask(QThread):
    """Apply sensor-pixel ROI after live acquisition has stopped."""

    roi_applied = pyqtSignal(object)
    error_occurred = pyqtSignal(str)

    def __init__(self, scan_manager: CameraScanManager, roi: tuple[int, int, int, int]) -> None:
        super().__init__()
        self.scan_manager = scan_manager
        self.roi = roi

    def run(self) -> None:
        try:
            self.scan_manager.set_roi(self.roi)
            self.roi_applied.emit(self.roi)
        except Exception as exc:
            self.error_occurred.emit(str(exc))


class PreviewTask(QThread):
    """Acquire one preview frame without blocking the GUI event loop."""

    frame_ready = pyqtSignal(np.ndarray, dict)
    error_occurred = pyqtSignal(str)

    def __init__(self, scan_manager: CameraScanManager) -> None:
        super().__init__()
        self.scan_manager = scan_manager

    def run(self) -> None:
        try:
            frame, metadata = self.scan_manager.acquire_preview()
            self.frame_ready.emit(frame, metadata)
        except Exception as exc:
            self.error_occurred.emit(str(exc))


class LiveStreamTask(QThread):
    """Own a persistent camera ring buffer for the lifetime of live view."""

    frame_ready = pyqtSignal(np.ndarray, dict)
    error_occurred = pyqtSignal(str)

    def __init__(self, scan_manager: CameraScanManager, target_fps: float = 20.0) -> None:
        super().__init__()
        self.scan_manager = scan_manager
        self.target_fps = target_fps
        # Set before QThread.start(); STOP may arrive before run() is scheduled.
        self._running = True
        self._gui_ready = Event()
        self._gui_ready.set()

    def acknowledge_frame(self) -> None:
        """Allow the next frame after the GUI handles the current one."""
        self._gui_ready.set()

    def stop(self) -> None:
        """Request a cooperative stop after the active camera read returns."""
        self._running = False
        self._gui_ready.set()

    def run(self) -> None:
        if not self._running:
            return
        min_interval = 1.0 / self.target_fps
        try:
            externally_triggered = (
                self.scan_manager.get_trigger_mode() == TriggerMode.EXTERNAL_EXPOSURE_START
            )
            # Preview zoom is visual only. Restore sensor coverage after a
            # measurement ROI, without changing the next measurement's controls.
            sensor = self.scan_manager.camera.get_sensor_info()
            full_roi = (0, 0, int(sensor["width"]), int(sensor["height"]))
            if self.scan_manager.get_roi() != full_roi:
                self.scan_manager.set_roi(full_roi)
            self.scan_manager.start_live(buffer_size=4)
            while self._running:
                if not self._gui_ready.wait(timeout=0.1):
                    continue
                if not self._running:
                    break
                self._gui_ready.clear()
                started = time.perf_counter()
                timeout_s = 0.25 if externally_triggered else self.scan_manager.camera.get_exposure_time() + 1.0
                try:
                    frame, metadata = self.scan_manager.acquire_live_frame(timeout_s=timeout_s)
                except TimeoutError:
                    if externally_triggered:
                        self._gui_ready.set()
                        continue  # Waiting for a trigger pulse is normal in live view.
                    raise
                if self._running:
                    self.frame_ready.emit(frame, metadata)
                remaining = min_interval - (time.perf_counter() - started)
                if remaining > 0 and self._running:
                    time.sleep(remaining)
        except Exception as exc:
            if self._running:
                self.error_occurred.emit(str(exc))
        finally:
            try:
                self.scan_manager.stop_live()
            except Exception as exc:
                self.error_occurred.emit(f"Failed to stop live acquisition; camera state unknown: {exc}")


def _file_verified(path: Path) -> bool:
    """True only if ``path``'s verification sidecar reads status VERIFIED.

    A missing, unreadable or other-status sidecar (PENDING, UNVERIFIED,
    FAILED) counts as not verified. Read-only.
    """
    try:
        report = filesystem_path(path.with_suffix(".verification.json"))
        return json.loads(report.read_text(encoding="utf-8")).get("status") == "VERIFIED"
    except (OSError, ValueError, AttributeError):
        return False


class ScanSequenceTask(QThread):
    """Execute and persist a scan in bounded acquisition batches."""

    step_started = pyqtSignal(int, int, float, str)
    step_completed = pyqtSignal(int, int, float, str, np.ndarray, Path)
    scan_finished = pyqtSignal(int)
    scan_aborted = pyqtSignal(int, int, float, str)
    error_occurred = pyqtSignal(str)
    # Step index and the per-step motor readbacks/timing saved in its file.
    motor_step_recorded = pyqtSignal(int, dict)
    # Every MotorStatus read while the stage moves, for the position display.
    motor_status = pyqtSignal(object)

    def __init__(
        self,
        scan_mgr: CameraScanManager,
        exp_name: str,
        param_name: str,
        start_val: float,
        step_size: float,
        num_steps: int,
        num_frames: int,
        start_step: int = 0,
        run_id: str | None = None,
        expected_roi=None,
        expected_trigger=None,
        exposure_s: float | None = None,
        measurement_attrs: dict | None = None,
        motor=None,
        motor_plan=None,
        motor_source: str = "unknown",
        motor_gate=None,
        standing_motor: dict | None = None,
    ) -> None:
        """With a connected ``MotorSequencer`` and a ``MotorScanPlan`` the stage
        moves to every setpoint before that step is recorded. Without ``motor``
        the setpoints are labels only (one recording spans all files).
        ``motor_gate`` is held while the motor is used, so the window's position
        refresh cannot interfere.
        ``exposure_s`` (seconds) is set on the camera before the first step;
        None keeps the camera's exposure.
        ``measurement_attrs`` (the operator's scan metadata) are written as
        root attributes in every step file.
        ``standing_motor`` says where the motor stands (``position_mm``) when
        nothing moves it, for the first step's ``.verification.json``."""
        super().__init__()
        self.motor, self.motor_plan, self.motor_source = motor, motor_plan, motor_source
        self.motor_gate = motor_gate if motor_gate is not None else nullcontext()
        self.measurement_attrs = dict(measurement_attrs or {})
        self.standing_motor = standing_motor
        self.scan_mgr = scan_mgr
        self.exp_name = exp_name
        self.param_name = param_name
        self.start_val = start_val
        self.step_size = step_size
        self.num_steps = num_steps
        self.num_frames = num_frames
        self.start_step = start_step
        self.run_id = run_id
        self.expected_roi, self.expected_trigger = expected_roi, expected_trigger
        self.exposure_s = exposure_s
        self._abort_requested = False
        self._current_step = start_step
        # First step whose file has not been saved yet. A STOP or an error
        # resumes here: every earlier step of this segment is complete.
        self._next_step = start_step
        self.acquisition_started = False
        # True once this segment began a step (move or recording); a preflight
        # refusal before that leaves any earlier paused state valid.
        self.step_attempted = False
        # Set just before error_occurred is emitted: the step a "Continue"
        # would start from, or None (no step begun, all steps saved, or a file
        # failed verification).
        self.resume_step_after_error: int | None = None
        # Step files saved by this segment, in order; their verification
        # sidecars decide whether a Continue after an error is allowed.
        self._saved_files: list[Path] = []
        self.preview = MeasurementPreview()

    def request_abort(self) -> None:
        """Request a stop at the next safe frame-batch boundary."""
        self._abort_requested = True

    @property
    def is_abort_requested(self) -> bool:
        return self._abort_requested

    def run(self) -> None:
        try:
            if self.expected_roi is not None:
                if self.scan_mgr.get_roi() != self.expected_roi:
                    self.scan_mgr.set_roi(self.expected_roi)
                if self.scan_mgr.get_roi() != self.expected_roi:
                    raise RuntimeError("Camera ROI readback differs from the requested acquisition coordinates.")
            if self.expected_trigger is not None and self.scan_mgr.get_trigger_mode() != self.expected_trigger:
                raise RuntimeError("Camera trigger changed since the GUI configuration was verified.")
            if self.exposure_s is not None:
                self.scan_mgr.set_exposure_time(self.exposure_s)  # raises if the camera does not confirm it
            self.acquisition_started = True
            def on_start(step: int, value: float) -> None:
                self._current_step = step
                self.step_attempted = True
                self.step_started.emit(step, self.num_steps, value, self.param_name)

            if self.motor is not None:
                with self.motor_gate:
                    self._run_motor_scan(on_start)
                return
            for step, value, filepath, latest_frame in self.scan_mgr.execute_scan(
                experiment_name=self.exp_name,
                param_name=self.param_name,
                start_value=self.start_val,
                step_size=self.step_size,
                num_steps=self.num_steps,
                num_frames=self.num_frames,
                start_step=self.start_step,
                on_step_start=on_start,
                abort_check=lambda: self._abort_requested,
                run_id=self.run_id,
                # GUI setpoints are metadata only; keep one recorder session
                # across files. Actuator scans must use the gated default.
                continuous=True,
                preview=self.preview,
                measurement_attrs=self.measurement_attrs,
                standing_motor=self.standing_motor,
            ):
                self._next_step = step + 1
                self._saved_files.append(Path(filepath))
                self.step_completed.emit(
                    step, self.num_steps, value, self.param_name, latest_frame, filepath
                )
            if self._abort_requested and self._next_step < self.num_steps:
                self._raise_recording_error()
                value = self.start_val + self._next_step * self.step_size
                self.scan_aborted.emit(
                    self._next_step, self.num_steps, value, self.param_name
                )
            else:
                self.scan_finished.emit(self.num_steps)
        except Exception as exc:
            self.resume_step_after_error = self._resume_step_for(exc)
            self.error_occurred.emit(str(exc))

    def _raise_recording_error(self) -> None:
        """Report a camera-reader failure although STOP was pressed after it.

        After a failure (e.g. a full buffer) the images still in memory are
        saved. A STOP pressed meanwhile must not turn the failed recording
        into an ordinary stopped one.
        """
        if self.preview.last_error is not None:
            raise RuntimeError(self.preview.last_error)

    def _resume_step_for(self, exc: BaseException) -> int | None:
        """Step to continue from after ``exc``, or None if the run must be cut.

        Continuing re-records the interrupted step (its partial file is kept
        under its own name) into the same measurement folder. None when no
        step was begun (e.g. preflight refused; the caller keeps any earlier
        paused state), when every step is already saved, after any storage
        failure (``FileVerificationError`` anywhere in the error, including
        the cleanup half of a combined error), and when any step file this
        segment saved is not VERIFIED in its ``.verification.json`` sidecar:
        continuing would hide a FAILED or UNVERIFIED file inside an otherwise
        complete run.
        """
        if not self.step_attempted or self._next_step >= self.num_steps:
            return None
        seen: set[int] = set()
        pending: list[BaseException] = [exc]
        while pending:
            error = pending.pop()
            if error is None or id(error) in seen:
                continue
            if isinstance(error, FileVerificationError):
                return None
            seen.add(id(error))
            pending.extend((error.__cause__, error.__context__,
                            getattr(error, "acquisition_error", None),
                            getattr(error, "cleanup_error", None)))
        if not all(_file_verified(path) for path in self._saved_files):
            return None
        return self._next_step

    def _run_motor_scan(self, on_start) -> None:
        """Stop-and-go TC motor scan: move, confirm, record, read back each step."""
        from hhg_control.scan.motor_scan import run_motor_camera_scan

        for step, value, filepath, latest_frame, motor_meta in run_motor_camera_scan(
            self.scan_mgr, self.motor, self.motor_plan,
            experiment_name=self.exp_name, param_name=self.param_name,
            start_step=self.start_step, run_id=self.run_id,
            abort_check=lambda: self._abort_requested, preview=self.preview,
            on_step_start=on_start, motor_source=self.motor_source,
            measurement_attrs=self.measurement_attrs, on_motor_status=self.motor_status.emit,
        ):
            self._next_step = step + 1
            self._saved_files.append(Path(filepath))
            self.motor_step_recorded.emit(step, dict(motor_meta))
            self.step_completed.emit(step, self.num_steps, value, self.param_name, latest_frame, filepath)
        # Resume at the first step not yet saved. A STOP between steps (after a
        # step's file closed, before the next move) must not offer that saved
        # step again: it would be recorded twice into the same measurement.
        if self._abort_requested and self._next_step < self.num_steps:
            self._raise_recording_error()
            value = self.motor_plan.setpoint(self._next_step)
            self.scan_aborted.emit(self._next_step, self.num_steps, value, self.param_name)
        else:
            self.scan_finished.emit(self.num_steps)


class BenchmarkTask(ScanSequenceTask):
    """TEMPORARY scan benchmark worker; reuses the scan task's signals and STOP.

    Runs ``hhg_control.scan.benchmark.run_benchmark`` with exclusive use of the
    camera and motor. ``run_done`` reports one result row per combination and
    ``benchmark_done`` the final table; ``scan_finished``/``scan_aborted`` are
    not emitted, so a stopped benchmark offers no "Continue from step".
    """

    run_done = pyqtSignal(int, int, dict)
    benchmark_done = pyqtSignal(dict)

    def __init__(self, scan_mgr, motor, config, folder, *, expected_roi=None, motor_source="unknown",
                 motor_gate=None) -> None:
        super().__init__(scan_mgr=scan_mgr, exp_name="Benchmark", param_name="TC motor position (mm)",
                         start_val=config.start_mm, step_size=0.0, num_steps=config.total_steps,
                         num_frames=max(config.frames_per_step), expected_roi=expected_roi,
                         motor=motor, motor_source=motor_source, motor_gate=motor_gate)
        self.config, self.folder = config, folder

    def run(self) -> None:
        from hhg_control.scan.benchmark import run_benchmark

        total = len(self.config.runs)
        try:
            if self.expected_roi is not None:
                if self.scan_mgr.get_roi() != self.expected_roi:
                    self.scan_mgr.set_roi(self.expected_roi)
                if self.scan_mgr.get_roi() != self.expected_roi:
                    raise RuntimeError("Camera ROI readback differs from the requested acquisition coordinates.")

            def started(step, value):
                self._current_step = step
                self.step_started.emit(step, self.num_steps, value, self.param_name)

            def done(step, value, path, frame, meta):
                self.motor_step_recorded.emit(step, dict(meta))
                self.step_completed.emit(step, self.num_steps, value, self.param_name, frame, path)

            with self.motor_gate:
                result = run_benchmark(
                    self.scan_mgr, self.motor, self.config, self.folder,
                    abort_check=lambda: self._abort_requested, on_step_start=started, on_step_done=done,
                    on_run_done=lambda index, row: self.run_done.emit(index, total, dict(row)),
                    preview=self.preview, motor_source=self.motor_source,
                    on_motor_status=self.motor_status.emit,
                )
            self.benchmark_done.emit(result)
        except Exception as exc:
            self.error_occurred.emit(str(exc))


class RoiSpeedTask(ScanSequenceTask):
    """TEMPORARY ROI speed test worker (camera only, no frames saved); reuses the scan task's STOP.

    ``row_done`` reports each height's result, ``speed_done`` the summary.
    No scan signals are emitted, so a stopped test offers no "Continue".
    """

    row_done = pyqtSignal(dict)
    speed_done = pyqtSignal(dict)

    def __init__(self, scan_mgr, heights, frames) -> None:
        super().__init__(scan_mgr=scan_mgr, exp_name="ROI speed", param_name="ROI rows",
                         start_val=0.0, step_size=0.0, num_steps=len(heights), num_frames=frames)
        self.heights, self.frames = list(heights), frames

    def run(self) -> None:
        from hhg_control.scan.roi_speed import measure_roi_speed

        try:
            result = measure_roi_speed(self.scan_mgr, self.heights, frames=self.frames,
                                       abort_check=lambda: self._abort_requested,
                                       on_row=lambda row: self.row_done.emit(dict(row)))
            self.speed_done.emit(result)
        except Exception as exc:
            self.error_occurred.emit(str(exc))
