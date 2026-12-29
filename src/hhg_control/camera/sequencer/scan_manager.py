"""Camera sequencing and crash-resistant HDF5 storage."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import operator
import math
import os
from pathlib import Path
from queue import Empty, Full, Queue
import re
import sys
import threading
import time
from typing import Any, Optional

import numpy as np

from ..drivers.base_camera import BaseCamera, TriggerMode
from ..drivers.camera_defaults import describe_camera_configuration
from ..payload import CameraPayload, combine_errors
from ..strict_json import strict_dumps
from .recovery import RecoveryJournal
from ...program_version import PROGRAM_VERSION
from ...safe_io import available_physical_memory_bytes, check_disk_space, filesystem_path


HDF5_SCHEMA_VERSION = "2.0"
# File-integrity attributes the writer sets itself; step or measurement
# metadata may never replace them.
RESERVED_FILE_ATTRS = frozenset({"schema_version", "complete", "frames_written"})
DEFAULT_WRITER_QUEUE_BYTES = 512 * 2**20
DEFAULT_WRITER_MEMORY_RESERVE_BYTES = 16 * 2**30
_WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


class AcquisitionAborted(RuntimeError):
    """Raised after a requested abort leaves an intentionally incomplete step."""


class AcquisitionBackpressure(RuntimeError):
    """Raised when storage cannot accept frames within the bounded queue."""


class _Timings:
    """Retain exact totals/maxima and bounded recent samples for long recordings."""

    def __init__(self):
        self.total = self.maximum = 0.0
        self.samples = deque(maxlen=4096)

    def append(self, seconds):
        """Record elapsed seconds without an ever-growing per-batch history."""
        self.total += seconds
        self.maximum = max(self.maximum, seconds)
        self.samples.append(seconds)

    def percentile(self, value):
        """Describe at most the most recent 4,096 batches, in seconds."""
        return float(np.percentile(self.samples, value)) if self.samples else 0.0


def _frame_chunk_shape(height: int, width: int) -> tuple[int, int, int]:
    """Tile a uint16 frame with chunks at most 1 MiB and no edge padding."""
    max_pixels = (1024 * 1024) // np.dtype("uint16").itemsize
    rows = [size for size in range(1, height + 1) if height % size == 0]
    cols = [size for size in range(1, width + 1) if width % size == 0]
    best_rows, best_cols = 1, 1
    for row in rows:
        for col in cols:
            if row * col <= max_pixels and row * col > best_rows * best_cols:
                best_rows, best_cols = row, col
    return 1, best_rows, best_cols


def _writer_queue_batches(
    num_frames: int, batch_size: int, height: int, width: int,
    byte_budget: int = DEFAULT_WRITER_QUEUE_BYTES,
) -> int:
    """Size the bounded writer queue by image bytes, capped by the run length."""
    batch_frames = min(batch_size, num_frames)
    batch_bytes = batch_frames * height * width * np.dtype("uint16").itemsize
    batches_in_run = math.ceil(num_frames / batch_size)
    return min(batches_in_run, max(1, byte_budget // batch_bytes))


def sanitize_filename_component(value: str, fallback: str = "HHG_Scan") -> str:
    """Return a cross-platform-safe filename component without path traversal."""
    cleaned = re.sub(r"[<>:\"/\\|?*\x00-\x1f]", "_", value.strip())
    cleaned = re.sub(r"\s+", "_", cleaned).strip(" ._")
    if not cleaned:
        cleaned = fallback
    if cleaned.upper() in _WINDOWS_RESERVED_NAMES:
        cleaned = f"_{cleaned}"
    return cleaned[:96]


def new_measurement_folder(root: Path | str, name: str) -> Path:
    """Create and return ``root/<name>`` for one measurement's step files.

    The name is sanitized like file names. An existing folder is never reused
    or overwritten: the next free ``<name>_2``, ``<name>_3``... is created instead.
    """
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    base = sanitize_filename_component(name, fallback="Measurement")
    for index in range(1, 10_000):
        folder = root / (base if index == 1 else f"{base}_{index}")
        try:
            folder.mkdir()
            return folder
        except FileExistsError:
            continue
    raise RuntimeError(f"No free measurement folder name for {base!r} in {root}.")


def _json_safe(value: Any) -> Any:
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, (datetime, Path)):
        return str(value)
    return value


class CameraScanManager:
    """Serialize camera access and write versioned, MATLAB-readable HDF5 files."""

    def __init__(
        self, camera: BaseCamera, storage_dir: Path | str,
        *, compression: str | None = None,
        writer_queue_byte_budget: int = DEFAULT_WRITER_QUEUE_BYTES,
        writer_memory_reserve_bytes: int = DEFAULT_WRITER_MEMORY_RESERVE_BYTES,
        recovery_journals=None,
    ) -> None:
        """Configure scan storage; use no compression for fast acquisition.

        ``compression='gzip'`` keeps the older compact format for slow scans.
        Both modes use the same HDF5 schema and raw 16-bit ADU units.
        """
        if compression not in (None, "gzip"):
            raise ValueError("compression must be None or 'gzip'.")
        if writer_queue_byte_budget < 1 or writer_memory_reserve_bytes < 0:
            raise ValueError("Writer queue budget must be positive and memory reserve non-negative.")
        self.camera = camera
        self.compression = compression
        self.writer_queue_byte_budget = int(writer_queue_byte_budget)
        self.writer_memory_reserve_bytes = int(writer_memory_reserve_bytes)
        self.storage_dir = Path(storage_dir)
        filesystem_path(self.storage_dir).mkdir(parents=True, exist_ok=True)
        self._camera_lock = threading.RLock()
        self._state_lock = threading.Lock()
        self._state = "IDLE"
        self.last_step_timing: dict[str, Any] = {}
        self.last_scan_pipeline: dict[str, Any] = {}
        self._recovery_journals = [] if recovery_journals is None else recovery_journals
        self.last_recovery = []

    @property
    def pending_recovery_payloads(self):
        """Expose unpersisted evidence; keep this session alive until retry succeeds."""
        return tuple(payload for journal in self._recovery_journals for payload in journal.payloads.pending)

    def _require_recovered_payloads(self):
        """Prevent another acquisition from obscuring a failed recovery attempt."""
        if any(journal.payloads for journal in self._recovery_journals):
            raise RuntimeError("Unpersisted acquisition evidence remains in RAM; restore storage and call retry_pending_recovery before acquiring again.")

    def retry_pending_recovery(self):
        """Retry only retained recovery writes while idle; issue no camera commands."""
        with self._operation("RECOVERING"), self._camera_lock:
            for journal in self._recovery_journals:
                if journal.payloads:
                    journal.persist()
            self.last_recovery = [journal.summary() for journal in self._recovery_journals]
        return self.last_recovery

    def _preserve_pending(self, camera, origin, reason, local=(), context=None):
        """Collect stopped owners' buffers before writing incomplete evidence.

        The shared journal list keeps failed writes reachable on the original
        scan manager even when a per-file writer/source goes out of scope.
        """
        if context is None and hasattr(camera, "sensor"):
            context = {"camera": camera.sensor, "roi_bounds": camera.roi, "exposure_time_s": camera.exposure,
                       "exposure_time_requested_s": camera.requested_exposure,
                       "readout_mode": camera.readout.name, "trigger_mode": camera.trigger.value}
        journal = RecoveryJournal(origin, reason, context)
        for payload in local:
            if payload is not None:
                journal.payloads.retain(payload)
        collection_error = None
        recover = getattr(camera, "recover_pending_payloads", None)
        if recover is not None:
            try:
                recover(journal.payloads.retain)
            except BaseException as exc:
                collection_error = exc
        if journal.payloads:
            self._recovery_journals[:] = [item for item in self._recovery_journals if item.payloads]
            self._recovery_journals.append(journal)
            try:
                journal.persist()
            except BaseException as exc:
                self.last_recovery = [item.summary() for item in self._recovery_journals]
                raise RuntimeError(f"Recovery storage failed: {exc}; unpersisted payloads remain in RAM on pending_recovery_payloads; keep the session alive and retry_pending_recovery().") from exc
            self.last_recovery = [journal.summary()]
        if collection_error is not None:
            raise collection_error

    @property
    def state(self) -> str:
        """Return the current serialized acquisition state."""
        with self._state_lock:
            return self._state

    @contextmanager
    def _operation(self, state: str):
        if state in ("SCANNING", "PREVIEW", "LIVE", "DELAY_DIAGNOSTIC"):
            self._require_recovered_payloads()
        with self._state_lock:
            if self._state != "IDLE":
                raise RuntimeError(f"Camera is busy ({self._state}); cannot start {state}.")
            self._state = state
        try:
            yield
        finally:
            with self._state_lock:
                self._state = "IDLE"

    def set_storage_dir(self, new_dir: Path | str) -> None:
        """Set and create the scan output directory."""
        self.storage_dir = Path(new_dir)
        filesystem_path(self.storage_dir).mkdir(parents=True, exist_ok=True)

    def set_writer_queue_memory(
        self, byte_budget: int, *, reserve_bytes: int | None = None,
    ) -> None:
        """Set the lazy RAM backlog budget and physical-memory safety reserve.

        Values are bytes. In a scan, the camera reader's queue is planned from
        the memory free above the reserve, so it may be smaller than the
        budget. If a backlog above 512 MiB would consume the reserve while
        recording, acquisition stops and retains an incomplete file instead of
        risking system instability.
        """
        if byte_budget < 1 or (reserve_bytes is not None and reserve_bytes < 0):
            raise ValueError("Writer queue budget must be positive and memory reserve non-negative.")
        with self._state_lock:
            if self._state != "IDLE":
                raise RuntimeError("Cannot change writer memory while acquisition is active.")
            self.writer_queue_byte_budget = int(byte_budget)
            if reserve_bytes is not None:
                self.writer_memory_reserve_bytes = int(reserve_bytes)

    def set_roi(self, roi: tuple[int, int, int, int]) -> None:
        """Set hardware ROI bounds in unbinned sensor pixels."""
        with self._operation("CONFIGURING"), self._camera_lock:
            self.camera.set_roi(roi)

    def set_readout_mode(self, mode) -> None:
        """Configure and verify shutter mode while acquisition is idle."""
        with self._operation("CONFIGURING"), self._camera_lock:
            self.camera.set_readout_mode(mode)
            if self.camera.get_readout_mode() != mode:
                raise RuntimeError("Shutter readback differs from request.")

    def set_exposure_time(self, exposure_s: float) -> float:
        """Configure exposure seconds while idle, returning the camera's armed readback.

        The readback may differ from the request by the camera's timing-grid
        rounding, up to the driver's ``EXPOSURE_READBACK_TOLERANCE_S``.
        """
        with self._operation("CONFIGURING"), self._camera_lock:
            self.camera.set_exposure_time(exposure_s)
            actual = self.camera.get_exposure_time()
            self.camera.check_exposure_readback(actual, exposure_s)
            return actual

    def disconnect(self) -> None:
        """Release the camera under the same lock used by acquisition."""
        with self._operation("DISCONNECTING"), self._camera_lock:
            self.camera.close()

    def get_roi(self) -> tuple[int, int, int, int]:
        """Get zero-based, upper-exclusive hardware ROI bounds in pixels."""
        with self._camera_lock:
            return self.camera.get_roi()

    def set_trigger_mode(self, mode: TriggerMode) -> None:
        """Change camera triggering only while live and scan acquisition are idle."""
        with self._operation("CONFIGURING"), self._camera_lock:
            self.camera.set_trigger_mode(mode)

    def get_trigger_mode(self) -> TriggerMode:
        """Read the active camera trigger mode under the camera access lock."""
        with self._camera_lock:
            return self.camera.get_trigger_mode()

    def start_live(self, buffer_size: int = 4) -> None:
        """Enter LIVE state and start the camera's persistent preview buffer."""
        self._require_recovered_payloads()
        with self._state_lock:
            if self._state != "IDLE":
                raise RuntimeError(f"Camera is busy ({self._state}); cannot start LIVE.")
            self._state = "LIVE"
        try:
            with self._camera_lock:
                self.camera.start_live(buffer_size=buffer_size)
        except Exception:
            with self._state_lock:
                self._state = "IDLE"
            raise

    def acquire_live_frame(self, timeout_s: float | None = None) -> tuple[np.ndarray, dict]:
        """Read the newest frame from an active live acquisition."""
        if self.state != "LIVE":
            raise RuntimeError("Live acquisition is not active.")
        with self._camera_lock:
            return self.camera.acquire_live_frame(timeout_s=timeout_s)

    def stop_live(self) -> None:
        """Stop preview acquisition and return to IDLE after the active read completes."""
        if self.state != "LIVE":
            return
        with self._camera_lock:
            try:
                self.camera.stop_live()
            except Exception:
                self.camera.state_unknown = True
                raise
            finally:
                # The live owner has finished even if the hardware did not stop.
                # Keep state_unknown on the driver, but allow disconnect cleanup.
                with self._state_lock:
                    self._state = "IDLE"

    def acquire_preview(self) -> tuple[np.ndarray, dict]:
        """Acquire one unsaved preview frame while the camera is idle."""
        if not self.camera.is_connected:
            raise RuntimeError("Cannot acquire preview: Camera is disconnected.")
        with self._operation("PREVIEW"), self._camera_lock:
            frames, metas = self.camera.acquire_frames(num_frames=1)
        return frames[0], metas[0] if metas else {}

    def _unique_filepath(self, experiment_name: str, run_id: str, step_index: int) -> Path:
        clean_exp = sanitize_filename_component(experiment_name)
        clean_run = sanitize_filename_component(run_id, fallback="run")
        base = self.storage_dir / f"{clean_exp}_{clean_run}_step_{step_index:04d}.h5"
        if not filesystem_path(base).exists() and not filesystem_path(base.with_suffix(".h5.partial")).exists():
            return base
        suffix = datetime.now(timezone.utc).strftime("%H%M%S_%f")
        return self.storage_dir / f"{clean_exp}_{clean_run}_{suffix}_step_{step_index:04d}.h5"

    def acquire_and_save_step(
        self,
        experiment_name: str,
        step_index: int,
        param_name: str,
        param_value: float,
        num_frames: int,
        *,
        run_id: str | None = None,
        batch_size: int = 4,
        queue_batches: int | None = None,
        abort_check: Optional[Callable[[], bool]] = None,
    ) -> tuple[Path, np.ndarray]:
        """Acquire and atomically save one scan step in bounded frame batches.

        Units are raw 16-bit ADU, seconds for exposure, and sensor pixels for ROI.
        The byte-bounded queue overlaps camera capture with HDF5 writing and
        absorbs finite filesystem stalls. A source that can pause waits for storage; a physical
        camera fails the step if sustained backpressure fills the queue.
        """
        with self._operation("SCANNING"):
            return self._acquire_and_save_step(
                experiment_name, step_index, param_name, param_value, num_frames,
                run_id=run_id, batch_size=batch_size, queue_batches=queue_batches,
                abort_check=abort_check,
            )

    def _acquire_and_save_step(
        self,
        experiment_name: str,
        step_index: int,
        param_name: str,
        param_value: float,
        num_frames: int,
        *,
        run_id: str | None,
        batch_size: int,
        queue_batches: int | None,
        abort_check: Optional[Callable[[], bool]],
        source=None,
        scan_plan=None,
        frame_context: dict | None = None,
        extra_attrs: Optional[dict[str, Any]] = None,
        after_frames: Optional[Callable[[], dict[str, Any]]] = None,
    ) -> tuple[Path, np.ndarray]:
        """Write one step file.

        Optional JSON ``frame_context`` is frozen before capture and copied per
        frame. ``extra_attrs`` adds root attributes at file creation (for
        example the actuator readback before acquisition); it may not replace a
        camera key. ``after_frames`` runs on the producer thread once the camera
        recording has stopped and before the file closes; its dict is written as
        root attributes. If it raises, the step fails and the partial file is
        kept, because the step's actuator state could not be confirmed.
        """
        frame_context_json = json.dumps(frame_context, allow_nan=False) if frame_context is not None else None
        step_started = time.perf_counter()
        self.last_step_timing = {}
        if not self.camera.is_connected:
            raise RuntimeError("Cannot execute scan step: Camera is disconnected.")
        if num_frames < 1:
            raise ValueError("num_frames must be >= 1.")
        if batch_size < 1 or (queue_batches is not None and queue_batches < 1):
            raise ValueError("batch_size must be >= 1 and queue_batches must be None or >= 1.")

        # HDF5 is only needed for a saved scan, not for opening the GUI or live view.
        import h5py

        run_id = run_id or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
        filepath = self._unique_filepath(experiment_name, run_id, step_index)
        partial_path = filepath.with_suffix(".h5.partial")
        sensor_info = self.camera.get_sensor_info()
        exposure_s = self.camera.get_exposure_time()
        timestamp_str = datetime.now(timezone.utc).isoformat()
        clean_exp = sanitize_filename_component(experiment_name)
        clean_param = str(param_name).strip() or "Setpoint"
        roi = self.camera.get_roi()
        height, width = roi[3] - roi[1], roi[2] - roi[0]
        if queue_batches is None:
            queue_batches = _writer_queue_batches(
                num_frames, batch_size, height, width,
                byte_budget=self.writer_queue_byte_budget,
            )
        queue_capacity_frames = min(num_frames, queue_batches * batch_size)
        queue_capacity_bytes = queue_capacity_frames * height * width * 2
        expanded_memory_queue = queue_capacity_bytes > DEFAULT_WRITER_QUEUE_BYTES
        available_memory_at_start = available_physical_memory_bytes()
        if expanded_memory_queue:
            required_memory = queue_capacity_bytes + self.writer_memory_reserve_bytes
            if available_memory_at_start < required_memory:
                raise MemoryError(
                    "Expanded writer queue preflight failed: "
                    f"{queue_capacity_bytes / 2**30:.1f} GiB queue plus "
                    f"{self.writer_memory_reserve_bytes / 2**30:.1f} GiB reserve needs "
                    f"{required_memory / 2**30:.1f} GiB available, but only "
                    f"{available_memory_at_start / 2**30:.1f} GiB is available."
                )
        check_disk_space(self.storage_dir, int(num_frames * (roi[2] - roi[0]) * (roi[3] - roi[1]) * 2 * 1.1))

        trigger_mode = self.camera.get_trigger_mode()
        attrs = {
                "experiment_name": clean_exp,
                "experiment_identifier": clean_exp,
                "run_id": run_id,
                "step_index": int(step_index),
                "scan_step_index": int(step_index),
                "scan_parameter_name": clean_param,
                "scan_parameter_display_name": clean_param,
                "scan_parameter_value": float(param_value),
                "scan_parameter_setpoint_value": float(param_value),
                "exposure_time_s": float(exposure_s),
                "exposure_duration_seconds": float(exposure_s),
                "exposure_time_requested_s": float(self.camera.get_requested_exposure_time()),
                "num_frames": int(num_frames),
                "frame_accumulation_count": int(num_frames),
                "frames_written": 0,
                "timestamp_utc": timestamp_str,
                "acquisition_timestamp_utc_iso8601": timestamp_str,
                "camera_model": str(sensor_info.get("model", "pco.edge")),
                "camera_manufacturer_and_model": str(sensor_info.get("model", "pco.edge")),
                "camera_serial": str(sensor_info.get("serial_number", "UNKNOWN")),
                "camera_hardware_serial_number": str(sensor_info.get("serial_number", "UNKNOWN")),
                "sensor_width": int(sensor_info.get("width", roi[2] - roi[0])),
                "sensor_pixel_width": int(sensor_info.get("width", roi[2] - roi[0])),
                "sensor_height": int(sensor_info.get("height", roi[3] - roi[1])),
                "sensor_pixel_height": int(sensor_info.get("height", roi[3] - roi[1])),
                "roi_bounds": roi,
                "storage_compression": self.compression or "none",
                "trigger_mode": trigger_mode.value,
                "writer_queue_batches": int(queue_batches),
                "writer_queue_capacity_frames": int(queue_capacity_frames),
                "writer_queue_capacity_bytes": int(queue_capacity_bytes),
                "writer_queue_configured_byte_budget": int(self.writer_queue_byte_budget),
                "writer_memory_reserve_bytes": int(self.writer_memory_reserve_bytes),
                "available_physical_memory_at_start_bytes": int(available_memory_at_start),
                "camera_yields_owned_batches": bool(self.camera.yields_owned_batches),
        }
        # Camera settings that change pixels or the image rows (timestamp mode,
        # noise filter) and the pixel rate. Read while the camera is idle: a
        # BufferedCamera returns the readback it took before recording started.
        try:
            camera_configuration = self.camera.get_camera_configuration()
        except NotImplementedError:
            camera_configuration = {}  # replay/test doubles: recorded as "unknown"
        attrs.update(describe_camera_configuration(camera_configuration))
        if scan_plan is not None:
            attrs.update(scan_plan)
        if trigger_mode == TriggerMode.EXTERNAL_EXPOSURE_START:
            try:
                trigger_input = self.camera.get_external_trigger_input_settings()
            except NotImplementedError:
                attrs["external_trigger_input_verified"] = False
            else:
                attrs["external_trigger_input_verified"] = True
                attrs["external_trigger_input_enabled"] = bool(trigger_input["enabled"])
                attrs["external_trigger_input_polarity"] = str(trigger_input["polarity"])
        if frame_context_json is not None:
            attrs["frame_acquisition_context_json"] = frame_context_json
        mode = self.camera.get_readout_mode()
        attrs["readout_mode"] = mode.name
        attrs["readout_mode_value"] = int(mode.value)
        if extra_attrs:
            clashes = sorted(set(extra_attrs) & (set(attrs) | RESERVED_FILE_ATTRS))
            if clashes:
                raise ValueError(f"Step metadata may not replace camera attributes: {clashes}")
            attrs.update(extra_attrs)
        post_attrs: dict[str, Any] = {}
        if source is not None:
            source.prepare_manifest(filepath, attrs)
        pending: Queue[tuple[np.ndarray, list[dict[str, Any]]]] = Queue(maxsize=queue_batches)
        producer_done = threading.Event()
        writer_ready = threading.Event()
        writer_errors: list[BaseException] = []
        latest_frame: np.ndarray | None = None
        captured = 0
        written = 0
        producer_payload = writer_payload = None
        producer_error: BaseException | None = None
        producer_complete = False
        max_pending_batches = 0
        producer_started = 0.0
        producer_finished = 0.0
        producer_copy_s = 0.0
        producer_latest_frame_copy_s = 0.0
        producer_copied_image_bytes = 0
        queue_put_durations = _Timings()
        queue_full_wait_events = 0
        writer_timing: dict[str, Any] = {}

        def write_batches() -> None:
            """Own the HDF5 handle and drain copied frame batches in order."""
            nonlocal written, writer_payload
            writer_started = time.perf_counter()
            batch_write_durations = _Timings()
            periodic_flush_durations = _Timings()
            queue_get_wait_s = 0.0
            close_started = 0.0
            try:
                with h5py.File(filesystem_path(partial_path), "x") as h5f:
                    h5f.attrs["schema_version"] = HDF5_SCHEMA_VERSION
                    h5f.attrs["complete"] = False
                    for key, value in attrs.items():
                        h5f.attrs[key] = value
                    metadata_group = h5f.create_group("frame_metadata")
                    metadata_group.attrs["description"] = (
                        "One JSON object per acquired frame; timestamps may be camera or host supplied."
                    )
                    metadata_dset = metadata_group.create_dataset(
                        "json", shape=(num_frames,),
                        dtype=h5py.string_dtype(encoding="utf-8"),
                        chunks=(min(256, num_frames),),
                    )
                    options = (
                        {"compression": "gzip", "compression_opts": 1, "shuffle": True}
                        if self.compression == "gzip" else {}
                    )
                    image_dset = h5f.create_dataset(
                        "images", shape=(num_frames, height, width), dtype="uint16",
                        chunks=_frame_chunk_shape(height, width), **options,
                    )
                    image_dset.attrs["units"] = "16-bit digital counts (ADU)"
                    image_dset.attrs["physical_units"] = "16-bit digital counts (ADU)"
                    image_dset.attrs["dimension_order"] = "[frame, y, x]"
                    image_dset.attrs["data_dimension_ordering"] = (
                        "[frame_index, sensor_height_y, sensor_width_x]"
                    )
                    image_dset.attrs["description"] = (
                        "Raw 16-bit sCMOS image stack recorded at this scan step"
                    )
                    writer_timing["hdf5_open_and_setup_s"] = time.perf_counter() - writer_started
                    # Acquisition must not begin while filesystem/HDF5 setup is
                    # consuming the small bounded queue's latency allowance.
                    writer_ready.set()
                    batches_written = 0
                    next_space_check = 0.0
                    try:
                        while True:
                            queue_wait_started = time.perf_counter()
                            try:
                                writer_payload = pending.get(timeout=0.05)
                                images, metadata = writer_payload.images, writer_payload.metadata
                            except Empty:
                                queue_get_wait_s += time.perf_counter() - queue_wait_started
                                if producer_done.is_set():
                                    break
                                continue
                            queue_get_wait_s += time.perf_counter() - queue_wait_started
                            if images.shape[1:] != (height, width):
                                raise ValueError(
                                    f"Camera batch shape {images.shape[1:]} differs from applied ROI "
                                    f"shape {(height, width)}."
                                )
                            end = written + len(images)
                            if time.monotonic() >= next_space_check:
                                check_disk_space(self.storage_dir, images.nbytes)
                                next_space_check = time.monotonic() + 1.0
                            write_started = time.perf_counter()
                            writer_payload.context.update(may_overlap_partial=True, file_frame_start=written)
                            self._write_batch(image_dset, metadata_dset, written, images, metadata)
                            writer_payload = None
                            batch_write_durations.append(time.perf_counter() - write_started)
                            written = end
                            batches_written += 1
                            if batches_written % 32 == 0:
                                h5f.attrs["frames_written"] = written
                                flush_started = time.perf_counter()
                                h5f.flush()
                                periodic_flush_durations.append(time.perf_counter() - flush_started)
                        # Set by the producer before producer_done, so it is complete here.
                        for key, value in post_attrs.items():
                            h5f.attrs[key] = value
                        h5f.attrs["frames_written"] = written
                        h5f.attrs["writer_queue_max_batches_used"] = max_pending_batches
                        if producer_complete and written == num_frames:
                            h5f.attrs["complete"] = True
                        final_flush_started = time.perf_counter()
                        h5f.flush()
                        writer_timing["hdf5_final_flush_s"] = time.perf_counter() - final_flush_started
                        writer_timing["hdf5_batch_write_s"] = batch_write_durations.total
                        writer_timing["hdf5_batch_write_max_s"] = batch_write_durations.maximum
                        writer_timing["hdf5_batch_write_p50_s"] = batch_write_durations.percentile(50)
                        writer_timing["hdf5_batch_write_p95_s"] = batch_write_durations.percentile(95)
                        writer_timing["hdf5_batch_write_p99_s"] = batch_write_durations.percentile(99)
                        writer_timing["hdf5_percentile_sample_limit"] = 4096
                        writer_timing["hdf5_periodic_flush_s"] = periodic_flush_durations.total
                        writer_timing["hdf5_periodic_flush_max_s"] = periodic_flush_durations.maximum
                        writer_timing["writer_queue_get_wait_s"] = queue_get_wait_s
                        for key, value in writer_timing.items():
                            if key.startswith("hdf5_"):
                                h5f.attrs[f"timing_{key}"] = value
                        close_started = time.perf_counter()
                    except BaseException as write_error:
                        writer_errors.append(write_error)
                        try:
                            h5f.attrs["frames_written"] = written
                            h5f.attrs["complete"] = False
                            h5f.flush()
                        except BaseException as progress_error:
                            writer_errors.append(RuntimeError(f"Partial progress persistence failed: {progress_error}"))
                        raise
                writer_timing["hdf5_close_s"] = time.perf_counter() - close_started
                writer_timing["writer_total_s"] = time.perf_counter() - writer_started
            except BaseException as exc:
                if not any(error is exc for error in writer_errors):
                    writer_errors.append(exc)
                writer_timing["writer_total_s"] = time.perf_counter() - writer_started
            finally:
                # Release the producer on initialization failure so it can
                # report the writer error rather than waiting indefinitely.
                writer_ready.set()

        with self._camera_lock:
            writer = threading.Thread(target=write_batches, name="camera-hdf5-writer")
            writer.start()
            iterator = None
            try:
                writer_ready.wait()
                if writer_errors:
                    raise RuntimeError("HDF5 writer failed during initialization.") from writer_errors[0]
                producer_started = time.perf_counter()
                iterator = self.camera.iter_frames(
                    num_frames, batch_size=batch_size,
                    stop_check=lambda: bool(writer_errors) or (
                        abort_check is not None and abort_check()
                    ),
                )
                for images, metadata in iterator:
                    copy_started = time.perf_counter()
                    producer_payload = CameraPayload.snapshot(images, metadata,
                        owned=self.camera.yields_owned_batches, origin="writer input batch",
                        frames=len(images), recording_start=getattr(self.camera, "file_start", 0)+captured)
                    if not self.camera.yields_owned_batches:
                        producer_copied_image_bytes += images.nbytes
                    images, metadata = producer_payload.images, producer_payload.metadata
                    producer_copy_s += time.perf_counter() - copy_started
                    if abort_check is not None and abort_check():
                        raise AcquisitionAborted(
                            f"Acquisition stopped after {captured} of {num_frames} frames."
                        )
                    if writer_errors:
                        raise RuntimeError("HDF5 writer failed during acquisition.") from writer_errors[0]
                    if images.ndim != 3 or images.dtype != np.uint16:
                        raise ValueError("Camera batches must have shape [frame, y, x] and dtype uint16.")
                    if len(images) < 1 or captured + len(images) > num_frames:
                        raise ValueError("Camera returned an empty or oversized frame batch.")
                    if len(metadata) != len(images):
                        raise ValueError("Camera metadata count does not match frame count.")
                    if expanded_memory_queue:
                        available_now = available_physical_memory_bytes()
                        if available_now < self.writer_memory_reserve_bytes + images.nbytes:
                            raise AcquisitionBackpressure(
                                "Available RAM reached the configured writer reserve after "
                                f"{captured} frames: {available_now / 2**30:.1f} GiB available, "
                                f"{self.writer_memory_reserve_bytes / 2**30:.1f} GiB reserved. "
                                "Acquisition stopped and the partial file was retained."
                            )
                    if frame_context_json is not None:
                        producer_payload.metadata = [dict(meta, acquisition_context=json.loads(frame_context_json))
                                                     for meta in metadata]
                    copied_batch = producer_payload
                    queue_put_started = time.perf_counter()
                    while True:
                        try:
                            pending.put(copied_batch, timeout=0.05)
                            max_pending_batches = max(max_pending_batches, pending.qsize())
                            break
                        except Full as exc:
                            queue_full_wait_events += 1
                            if writer_errors:
                                raise RuntimeError("HDF5 writer failed during acquisition.") from writer_errors[0]
                            if abort_check is not None and abort_check():
                                raise AcquisitionAborted(
                                    f"Acquisition stopped after {captured} of {num_frames} frames."
                                ) from exc
                            if not self.camera.can_pause_acquisition:
                                raise AcquisitionBackpressure(
                                    f"HDF5 writer queue filled after {captured} frames "
                                    f"at {images.shape[2]}x{images.shape[1]} pixels; "
                                    f"capacity was {queue_capacity_frames} frames "
                                    f"({queue_capacity_bytes / 2**20:.1f} MiB); "
                                    "acquisition stopped to avoid frame loss. "
                                    "Use a smaller applied ROI or faster storage."
                                ) from exc
                    queue_put_durations.append(time.perf_counter() - queue_put_started)
                    captured += len(images)
                    producer_payload = None
                    diagnostics = getattr(self.camera, "acquisition_diagnostics", None)
                    if diagnostics is not None:
                        diagnostics.queue_sample(captured, written, pending.qsize(),
                                                 queue_capacity_frames, queue_capacity_bytes)
                    # The GUI emits one preview only after the step completes.
                    # Copy its final image once, outside the ordinary batch path.
                    if captured == num_frames:
                        latest_copy_started = time.perf_counter()
                        latest_frame = images[-1].copy()
                        producer_latest_frame_copy_s += time.perf_counter() - latest_copy_started
                if abort_check is not None and abort_check() and captured != num_frames:
                    raise AcquisitionAborted(
                        f"Acquisition stopped after {captured} of {num_frames} frames."
                    )
                if captured != num_frames:
                    raise RuntimeError(f"Camera returned {captured} frames; expected {num_frames}.")
                producer_complete = True
            except BaseException as exc:
                producer_error = exc
            finally:
                producer_finished = time.perf_counter()
                try:
                    close_iterator = getattr(iterator, "close", None)
                    if close_iterator is not None:
                        close_iterator()
                except BaseException as exc:
                    producer_error = combine_errors(producer_error, exc, "producer iterator cleanup failed")
                    producer_complete = False
                if after_frames is not None:
                    try:
                        post_attrs.update(after_frames())
                    except BaseException as exc:
                        post_attrs["post_acquisition_check_error"] = f"{type(exc).__name__}: {exc}"
                        if producer_error is None:
                            producer_error = exc
                            producer_complete = False
                producer_done.set()
                drain_started = time.perf_counter()
                writer.join()
                writer_drain_s = time.perf_counter() - drain_started
                if producer_error is not None or writer_errors or not producer_complete:
                    retained = [writer_payload]
                    while True:
                        try:
                            retained.append(pending.get_nowait())
                        except Empty:
                            break
                    retained.append(producer_payload)
                    try:
                        self._preserve_pending(self.camera, filepath,
                            "; ".join(str(error) for error in [producer_error, *writer_errors] if error is not None) or "Acquisition incomplete",
                            retained, context=attrs)
                    except BaseException as recovery_error:
                        producer_error = combine_errors(producer_error, recovery_error, "evidence recovery failed")
                        if writer_errors:
                            writer_errors.append(recovery_error)

        self.last_step_timing = {
            "captured_frames": captured,
            "written_frames": written,
            "producer_total_s": max(0.0, producer_finished - producer_started),
            "producer_copy_s": producer_copy_s,
            "producer_latest_frame_copy_s": producer_latest_frame_copy_s,
            "producer_copied_image_bytes": producer_copied_image_bytes,
            "producer_queue_put_s": queue_put_durations.total,
            "producer_queue_put_max_s": queue_put_durations.maximum,
            "producer_queue_full_wait_events": queue_full_wait_events,
            "writer_drain_after_producer_s": writer_drain_s,
            "writer_queue_max_batches_used": max_pending_batches,
            "writer_queue_capacity_batches": queue_batches,
            "writer_queue_capacity_bytes": queue_capacity_bytes,
            "recovery": self.last_recovery,
            **writer_timing,
        }

        if writer_errors:
            raise RuntimeError("HDF5 writer failed; partial file retained. " + "; ".join(map(str, writer_errors))) from writer_errors[0]
        if producer_error is not None:
            raise producer_error
        if not producer_complete or written != num_frames or latest_frame is None:
            raise RuntimeError("Acquisition incomplete; partial file retained.")
        # Windows rename fails if the destination exists. Other hosts use an
        # exclusive hard link to publish, so a concurrent writer cannot be replaced.
        rename_started = time.perf_counter()
        if os.name == "nt":
            os.rename(filesystem_path(partial_path), filesystem_path(filepath))
        else:
            os.link(partial_path, filepath)
            partial_path.unlink()
        self.last_step_timing["publish_rename_s"] = time.perf_counter() - rename_started
        self.last_step_timing["manager_total_s"] = time.perf_counter() - step_started
        return filepath, latest_frame

    def _write_batch(
        self, image_dset: Any, metadata_dset: Any, start: int,
        images: np.ndarray, metadata: list[dict[str, Any]],
    ) -> None:
        """Write one ordered batch of raw ADU frames and per-frame JSON."""
        end = start + len(images)
        image_dset[start:end] = images
        metadata_dset[start:end] = [
            strict_dumps(item, sort_keys=True) for item in metadata  # strict JSON: NaN/Inf -> null
        ]

    def execute_scan(
        self,
        experiment_name: str,
        param_name: str,
        start_value: float,
        step_size: float,
        num_steps: int,
        num_frames: int,
        start_step: int = 0,
        on_step_start: Optional[Callable[[int, float], None]] = None,
        abort_check: Optional[Callable[[], bool]] = None,
        run_id: str | None = None,
        continuous: bool = False,
        preview=None,
        step_attrs: Optional[Callable[[int, float], dict[str, Any]]] = None,
        after_frames: Optional[Callable[[int, float], dict[str, Any]]] = None,
        measurement_attrs: Optional[dict[str, Any]] = None,
        standing_motor: Optional[dict[str, Any]] = None,
    ) -> Iterator[tuple[int, float, Path, np.ndarray]]:
        """Run steps with dedicated retrieval and overlapped durable pixel checks.

        Each metadata setpoint keeps one schema-2.0 file. A yielded step has
        closed successfully; sync/verification may still be pending in its
        sidecar. Normal exhaustion means every yielded file passed both.
        STOP ends camera retrieval, retains partial data, then finishes checks
        for already closed steps. By default, no acquisition is performed for
        a later setpoint before its on_step_start callback. ``continuous=True``
        is only for metadata-only scans (the current GUI): one SDK recording
        spans all file slices and may read ahead of their metadata callbacks.
        Never enable it around physical actuator changes.
        Optional ``preview`` is a nonblocking MeasurementPreview handoff; only
        display offers may be skipped, never saved frames or source checks.
        ``on_step_start`` may raise AcquisitionAborted to end the scan like
        STOP (closed files still finish their checks). ``step_attrs(step,
        value)`` runs after it and returns extra root attributes for the step
        file; ``after_frames(step, value)`` runs once that step's recording has
        stopped, before the file closes (see ``_acquire_and_save_step``).
        ``measurement_attrs`` are the same extra root attributes for every
        step file (the operator's scan metadata). Unlike ``step_attrs`` they
        are allowed in continuous recording; they may not replace a camera or
        per-step key.
        The first step's ``.verification.json`` also lists the measurement's
        parameters (``step_parameters``), written by a storage worker.
        ``standing_motor`` is the motor's position (``position_mm``, mm) for
        that list when nothing moves the motor; it is not saved in the files.
        """
        if not self.camera.is_connected:
            raise RuntimeError("Cannot execute scan: Camera is disconnected.")
        for name, count in (("num_steps", num_steps), ("num_frames", num_frames), ("start_step", start_step)):
            try:
                if isinstance(count, (bool, np.bool_)):
                    raise TypeError
                operator.index(count)
            except TypeError as exc:
                raise ValueError(f"{name} must be an integer.") from exc
        num_steps, num_frames, start_step = map(operator.index, (num_steps, num_frames, start_step))
        if num_steps < 1 or num_frames < 1:
            raise ValueError("num_steps and num_frames must be >= 1.")
        if not 0 <= start_step < num_steps:
            raise ValueError("start_step must be within the scan grid.")
        try:
            coordinates = (start_value, step_size, start_value + (num_steps - 1) * step_size)
            if not all(math.isfinite(value) for value in coordinates):
                raise ValueError("Scan coordinates must be finite, including the final setpoint.")
        except (TypeError, OverflowError) as exc:
            raise ValueError("Scan coordinates must be finite numeric values without overflow.") from exc
        if continuous and (step_attrs is not None or after_frames is not None):
            raise ValueError("Per-step actuator metadata requires gated (non-continuous) recording.")
        if measurement_attrs:
            # Refuse bad keys before anything moves or records; camera keys are
            # checked again when each file is created.
            if not all(isinstance(key, str) and key for key in measurement_attrs):
                raise ValueError("Measurement metadata keys must be non-empty strings.")
            reserved = sorted(set(measurement_attrs) & RESERVED_FILE_ATTRS)
            if reserved:
                raise ValueError(f"Measurement metadata may not replace camera attributes: {reserved}")
        run_storage_dir = self.storage_dir
        run_id = run_id or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")

        from .capture_pipeline import BufferedCamera, ClosedFilePipeline, FileVerificationError
        self.last_scan_pipeline = {}

        # Keep the original camera identity and the established setpoint/file
        # boundary. Only SDK retrieval, hashing and closed-file work move apart.
        with self._operation("SCANNING"), self._camera_lock:
            storage = ClosedFilePipeline()
            continuous_source = None
            last_output = run_storage_dir / f"{sanitize_filename_component(experiment_name)}_{sanitize_filename_component(run_id)}_unassigned"
            try:
                try:
                    storage.start(abort_check)
                except AcquisitionAborted:
                    return
                for step in range(start_step, num_steps):
                    if abort_check is not None and abort_check():
                        break
                    try:
                        storage.wait_for_slot(abort_check)
                    except AcquisitionAborted:
                        break
                    if continuous_source is not None:
                        continuous_source.check_error()
                    value = start_value + step * step_size
                    if on_step_start is not None:
                        try:
                            on_step_start(step, value)
                        except AcquisitionAborted:
                            break
                    extra_attrs = step_attrs(step, value) if step_attrs is not None else None
                    if measurement_attrs:
                        clashes = sorted(set(measurement_attrs) & set(extra_attrs or {}))
                        if clashes:
                            raise ValueError(f"Measurement metadata may not replace step attributes: {clashes}")
                        extra_attrs = {**measurement_attrs, **(extra_attrs or {})}
                    step_after_frames = (
                        (lambda step=step, value=value: after_frames(step, value))
                        if after_frames is not None else None
                    )
                    if continuous and continuous_source is None:
                        continuous_source = BufferedCamera(self.camera, (num_steps-start_step)*num_frames, 4,
                            self.writer_queue_byte_budget, self.writer_memory_reserve_bytes, storage.collect,
                            continuous=True, preview=preview)
                    source = continuous_source if continuous else BufferedCamera(self.camera, num_frames, 4,
                        self.writer_queue_byte_budget, self.writer_memory_reserve_bytes, storage.collect,
                        preview=preview)
                    # Reuse exactly the existing writer and schema. Its one-batch
                    # queue shares the configured byte limit with the SDK reader.
                    writer = CameraScanManager(source, run_storage_dir, compression=self.compression,
                                               writer_queue_byte_budget=self.writer_queue_byte_budget,
                                               writer_memory_reserve_bytes=self.writer_memory_reserve_bytes,
                                               recovery_journals=self._recovery_journals)
                    try:
                        started_at = time.perf_counter()
                        filepath, latest_frame = writer._acquire_and_save_step(
                            experiment_name, step, param_name, value, num_frames,
                            run_id=run_id, batch_size=4, queue_batches=1,
                            abort_check=abort_check, source=source,
                            scan_plan={"scan_num_steps": num_steps, "scan_start_value": start_value, "scan_step_size": step_size},
                            extra_attrs=extra_attrs, after_frames=step_after_frames,
                        )
                        last_output = filepath
                        try:
                            manifest = source.finish_manifest()
                            storage.submit(filepath, manifest, acquisition={"started_at": started_at,
                                "capture_and_save_s": time.perf_counter() - started_at,
                                "writer": writer.last_step_timing, "reader": source.summary()},
                                describe={"program_version": PROGRAM_VERSION, "standing_motor": standing_motor}
                                if step == 0 else None)
                        except FileVerificationError:
                            raise
                        except Exception as exc:
                            # The step file is already published under its final
                            # name but was never queued for sync and re-read. This
                            # must end the measurement, not offer Continue: that
                            # would record this step a second time. The pipeline
                            # is not trusted after this, so the error path does
                            # not wait on a file that may never have been queued.
                            storage.failed = True
                            raise FileVerificationError(
                                f"Step file {filepath.name} was saved but could not be queued "
                                f"for verification: {exc}") from exc
                    except AcquisitionAborted:
                        break
                    finally:
                        if not continuous:
                            source.close()
                        self.last_step_timing = {**writer.last_step_timing, "reader": source.summary()}
                    yield step, value, filepath, latest_frame
                # The GUI's existing finished signal occurs only after all
                # completed steps are durable and pixel/frame-ID checks pass.
                if continuous_source is not None:
                    # STOP between files must end SDK retrieval immediately,
                    # before waiting for outstanding closed-file checks.
                    continuous_source.close()
                    self._preserve_pending(continuous_source, last_output, "Unassigned recording tail at scan end")
                storage.finish()
                self.last_scan_pipeline = {"files_verified": storage.completed,
                                           "max_pending_files": storage.peak_pending,
                                           "batch_size": 4, "compression": self.compression or "none",
                                           "continuous_recording": continuous, "start_step": start_step,
                                           **storage.durable_summary()}
            finally:
                active_error = sys.exc_info()[1]
                try:
                    if continuous_source is not None:
                        continuous_source.close()
                        self._preserve_pending(continuous_source, last_output, active_error or "Unassigned recording tail")
                except BaseException as cleanup:
                    raise combine_errors(active_error, cleanup, "recording-tail recovery failed")
                finally:
                    try:
                        if isinstance(active_error, Exception):
                            # A camera or writer error: finish checking the step
                            # files that were already closed, as STOP does, so
                            # they end VERIFIED (or FAILED), not UNVERIFIED. The
                            # camera recording is closed above, and in a motor
                            # scan the stage is stationary while recording.
                            storage.finish_after_error()
                    except Exception as drain_error:
                        raise combine_errors(active_error, drain_error,
                                             "verifying the already-closed step files failed")
                    finally:
                        storage.close()
