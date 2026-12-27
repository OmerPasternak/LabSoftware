"""Mock-only acceptance of the acquisition path used by the measurement button."""

import json
import threading
from queue import Queue

import h5py
import numpy as np
import pytest
from hhg_control.safe_io import filesystem_path

from hhg_control.drivers.base_camera import TriggerMode
from tests.fakes.camera import MockPcoCamera
from hhg_control.sequencer import capture_pipeline as pipeline
from hhg_control.sequencer.scan_manager import AcquisitionAborted, AcquisitionBackpressure, CameraScanManager, _Timings


@pytest.fixture
def camera():
    cam = MockPcoCamera()
    cam.connect()
    cam.set_roi((0, 1072, 64, 1088))
    cam.set_exposure_time(0.001)
    yield cam
    cam.close()


def save_source(camera, folder, *, frames=19, batch=4, poll=lambda: None):
    """Build a tiny production file/reference pair without spawning a camera."""
    source = pipeline.BufferedCamera(camera, frames, batch, 512 * 2**20, 0, poll)
    manager = CameraScanManager(source, folder)
    try:
        path, last = manager._acquire_and_save_step("source", 0, "Delay (fs)", 1.0, frames,
            run_id="test", batch_size=batch, queue_batches=1, abort_check=None, source=source)
        return path, source.finish_manifest(), last
    finally:
        source.close()


def test_measurement_scan_uses_reader_and_finishes_all_checks(camera, tmp_path):
    """Normal GUI sequencer completion means every step is synced and verified."""
    camera.set_trigger_mode(TriggerMode.EXTERNAL_EXPOSURE_START)
    manager = CameraScanManager(camera, tmp_path)
    starts, reader_threads = [], []
    original = camera.iter_frames

    def observed(*args, **kwargs):
        assert len(starts) == len(reader_threads) + 1
        reader_threads.append(threading.current_thread().name)
        yield from original(*args, **kwargs)

    camera.iter_frames = observed
    rows = list(manager.execute_scan("production", "Delay (fs)", 1.0, 0.5, 2, 9,
                                    on_step_start=lambda step, _: starts.append(step)))
    assert starts == [0, 1]
    assert reader_threads == ["camera-sdk-reader"] * 2
    assert manager.camera is camera and manager.state == "IDLE"
    assert manager.last_scan_pipeline["files_verified"] == 2
    assert manager.last_step_timing["reader"]["reader_stopped"]
    for step, _, path, preview in rows:
        record = json.loads(filesystem_path(path.with_suffix(".verification.json")).read_text())
        assert record["status"] == "VERIFIED"
        assert record["frames_verified"] == 9 and record["pixels_equal_source"]
        assert record["external_trigger_accounting"] == "NOT_TESTED"
        with h5py.File(filesystem_path(path)) as h5:
            assert h5.attrs["trigger_mode"] == TriggerMode.EXTERNAL_EXPOSURE_START.value
            assert h5.attrs["scan_step_index"] == step
            assert h5.attrs["schema_version"] == "2.0"
            assert h5["images"].compression is None
            assert np.array_equal(preview, h5["images"][-1])
    assert not list(tmp_path.rglob("*.partial"))


@pytest.mark.parametrize("file_frames", [1, 3, 4, 9])
def test_continuous_measurement_slices_one_iterator_without_frame_loss(camera, tmp_path, file_frames):
    calls = []
    original = camera.iter_frames
    def counted(*args, **kwargs):
        calls.append(args[0])
        yield from original(*args, **kwargs)
    camera.iter_frames = counted
    manager = CameraScanManager(camera, tmp_path)
    rows = list(manager.execute_scan("continuous", "metadata", 0, 1, 3, file_frames, continuous=True))
    assert calls == [3 * file_frames]
    identifiers = []
    for _, _, path, last in rows:
        record = json.loads(filesystem_path(path.with_suffix(".verification.json")).read_text())
        assert record["status"] == "VERIFIED" and record["frames_verified"] == file_frames
        with h5py.File(filesystem_path(path)) as h5:
            assert len(h5["images"]) == file_frames
            identifiers.extend(json.loads(item)["frame_id"] for item in h5["frame_metadata/json"])
            assert np.array_equal(last, h5["images"][-1])
    assert identifiers == list(range(identifiers[0], identifiers[0] + 3 * file_frames))
    assert manager.last_scan_pipeline["continuous_recording"]
    assert not any(t.name == "camera-sdk-reader" for t in threading.enumerate())


def test_stop_between_continuous_files_closes_reader_before_finishing_checks(camera, tmp_path, monkeypatch):
    stop = threading.Event()
    manager = CameraScanManager(camera, tmp_path)
    original_finish = pipeline.ClosedFilePipeline.finish
    def observed_finish(workers):
        assert not any(t.name == "camera-sdk-reader" for t in threading.enumerate())
        original_finish(workers)
    monkeypatch.setattr(pipeline.ClosedFilePipeline, "finish", observed_finish)
    iterator = manager.execute_scan("continuous_stop", "metadata", 0, 1, 3, 9,
                                    continuous=True, abort_check=stop.is_set)
    first = next(iterator)
    stop.set()
    assert list(iterator) == []
    assert len(list(tmp_path.rglob("*.h5"))) == 1
    assert json.loads(filesystem_path(first[2].with_suffix(".verification.json")).read_text())["status"] == "VERIFIED"


def test_continuous_resume_preserves_step_numbers_and_does_not_overwrite(camera, tmp_path):
    manager = CameraScanManager(camera, tmp_path)
    first = list(manager.execute_scan("resume", "metadata", 10, 2, 3, 5,
                                     start_step=1, run_id="same", continuous=True))
    second = list(manager.execute_scan("resume", "metadata", 10, 2, 3, 5,
                                      start_step=1, run_id="same", continuous=True))
    assert [row[0] for row in first] == [1, 2]
    assert [row[1] for row in first] == [12, 14]
    assert {row[2] for row in first}.isdisjoint(row[2] for row in second)
    assert len(list(tmp_path.rglob("*.h5"))) == 4


def test_continuous_reader_rejects_cross_file_frame_id_gap(camera, tmp_path):
    original = camera.iter_frames
    def skipped(*args, **kwargs):
        for index, (images, metadata) in enumerate(original(*args, **kwargs)):
            if index == 1:
                metadata[0]["frame_id"] += 1
            yield images, metadata
    camera.iter_frames = skipped
    manager = CameraScanManager(camera, tmp_path)
    with pytest.raises(RuntimeError, match="frame-ID gap"):
        list(manager.execute_scan("gap", "metadata", 0, 1, 3, 4, continuous=True))
    assert manager.state == "IDLE"
    assert not any(t.name == "camera-sdk-reader" for t in threading.enumerate())


@pytest.mark.parametrize("read_frames", [1, 3, 11, 30])
def test_pixel_checks_cover_read_and_source_block_boundaries(camera, tmp_path, read_frames):
    path, manifest, _ = save_source(camera, tmp_path)
    checked = pipeline.verify_file(path, manifest, read_bytes=read_frames * 64 * 16 * 2)
    assert checked["frames_verified"] == 19
    assert checked["pixels_equal_source"] and checked["consecutive_frame_ids"]


@pytest.mark.parametrize("damage", ["pixels", "ids", "settings", "manifest"])
def test_every_integrity_failure_is_detected(camera, tmp_path, damage):
    path, manifest, _ = save_source(camera, tmp_path)
    if damage == "manifest":
        lines = filesystem_path(manifest).read_text().splitlines()
        filesystem_path(manifest).write_text("\n".join(lines[:-1]) + "\n")
    else:
        with h5py.File(filesystem_path(path), "r+") as h5:
            if damage == "pixels":
                h5["images"][8, 1, 2] ^= np.uint16(1)
            elif damage == "ids":
                meta = json.loads(h5["frame_metadata/json"][6])
                meta["frame_id"] += 1
                h5["frame_metadata/json"][6] = json.dumps(meta)
            else:
                h5.attrs["trigger_mode"] = "wrong trigger"
    with pytest.raises(ValueError):
        pipeline.verify_file(path, manifest)


def test_spawned_verifier_rejects_corruption_and_preserves_data(camera, tmp_path):
    path, manifest, _ = save_source(camera, tmp_path)
    with h5py.File(filesystem_path(path), "r+") as h5:
        h5["images"][1, 0, 0] ^= np.uint16(1)
    workers = pipeline.ClosedFilePipeline()
    try:
        workers.start()
        workers.submit(path, manifest)
        with pytest.raises(RuntimeError, match="pixels differ"):
            workers.finish()
    finally:
        workers.close()
    assert filesystem_path(path).exists() and filesystem_path(manifest).exists()
    assert json.loads(filesystem_path(path.with_suffix(".verification.json")).read_text())["status"] == "FAILED"
    assert not workers.sync.is_alive() and not workers.verify.is_alive()


def test_sync_failure_never_reports_success(camera, tmp_path):
    path, manifest, _ = save_source(camera, tmp_path)
    manifest.unlink()
    workers = pipeline.ClosedFilePipeline()
    try:
        workers.start()
        workers.submit(path, manifest)
        with pytest.raises(RuntimeError, match="sync/pixel verification failed"):
            workers.finish()
    finally:
        workers.close()
    assert json.loads(filesystem_path(path.with_suffix(".verification.json")).read_text())["status"] == "FAILED"
    assert filesystem_path(path).exists()


def test_dead_worker_cannot_leave_a_silent_infinite_wait():
    workers = pipeline.ClosedFilePipeline()
    try:
        workers.start()
        workers.sync.terminate()
        workers.sync.join(timeout=5)
        with pytest.raises(pipeline.FileVerificationError, match="exited unexpectedly"):
            workers.collect()
        assert workers.failed  # after a storage failure the error path must not wait on it
        workers.finish_after_error()
    finally:
        workers.close()


def test_durable_scan_rate_uses_final_sync_not_verification_completion():
    """Controlled timestamps cover file transitions without real sleep timing."""
    workers = pipeline.ClosedFilePipeline()
    workers.results.close()
    workers.results = Queue()
    tasks = [
        {"path": "first", "timeout_s": 120, "synced_at": 110.0,
         "acquisition": {"started_at": 100.0, "writer": {"written_frames": 40}}},
        {"path": "second", "timeout_s": 120, "synced_at": 120.0,
         "acquisition": {"started_at": 115.0, "writer": {"written_frames": 60}}},
    ]
    try:
        for task in tasks:
            workers.pending[task["path"]] = task
            workers.results.put(("synced", task))
        workers.collect()
        for task in tasks:
            workers.results.put(("verified", {**task, "verified_at": 999.0}))
        workers.collect()
        assert workers.completed == 2
        assert workers.durable_summary() == {
            "frames_synced": 100, "durable_elapsed_s": 20.0, "durable_fps": 5.0}
    finally:
        # The in-memory results control has no OS queue handle to close.
        workers.results.close = lambda: None
        workers.close()


def test_reader_queue_stops_unpausable_camera_instead_of_dropping(camera, monkeypatch):
    monkeypatch.setattr(type(camera), "can_pause_acquisition", property(lambda self: False))
    source = pipeline.BufferedCamera(camera, 100, 4, 3 * 4 * 64 * 16 * 2, 0, lambda: None)
    try:
        source.reader.start()
        assert source.done.wait(timeout=5)
        assert isinstance(source.error, AcquisitionBackpressure)
        assert source.full_events == 1
        assert source.peak_batches <= source.capacity == 2
    finally:
        source.close()
    assert not source.reader.is_alive()


def test_reader_advances_while_source_hash_is_blocked(camera, tmp_path, monkeypatch):
    hashing, release, camera_done = threading.Event(), threading.Event(), threading.Event()
    original_hash, original_frames = pipeline.hashlib.sha256, camera.iter_frames

    def counted(*args, **kwargs):
        try:
            yield from original_frames(*args, **kwargs)
        finally:
            camera_done.set()

    def gated_hash(*args, **kwargs):
        hashing.set()
        if not release.wait(timeout=10):
            raise TimeoutError("Test hash gate was not released")
        return original_hash(*args, **kwargs)

    camera.iter_frames = counted
    monkeypatch.setattr(pipeline.hashlib, "sha256", gated_hash)
    errors = []

    def run():
        try:
            save_source(camera, tmp_path, frames=20)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert hashing.wait(timeout=5)
        assert camera_done.wait(timeout=5), "Source hashing blocked SDK retrieval"
    finally:
        release.set()
        thread.join(timeout=10)
    assert not thread.is_alive() and errors == []


def test_reader_owns_reusable_driver_pixels_before_reading_ahead(camera, tmp_path):
    """A driver reusing one array cannot alter a batch already queued for hashing."""
    original = camera.iter_frames
    source_images = []

    def reusable(*args, **kwargs):
        buffer = None
        for images, metadata in original(*args, **kwargs):
            if buffer is None or buffer.shape != images.shape:
                buffer = np.empty_like(images)
            buffer[:] = images
            source_images.append(images.copy())
            yield buffer, metadata

    camera.iter_frames = reusable
    path, manifest, _ = save_source(camera, tmp_path, frames=20)
    with h5py.File(filesystem_path(path)) as h5:
        assert np.array_equal(h5["images"][:], np.concatenate(source_images))
    assert pipeline.verify_file(path, manifest)["pixels_equal_source"]


def test_production_pipeline_keeps_long_path_support(camera, tmp_path):
    """Sidecar sync and spawned readback use the same extended paths as HDF5."""
    folder = tmp_path / ("measurement_" * 8) / ("scan_" * 16)
    manager = CameraScanManager(camera, folder)
    rows = list(manager.execute_scan("long_path", "setpoint", 0, 1, 1, 4))
    path = rows[0][2]
    from hhg_control.safe_io import filesystem_path
    checked = json.loads(filesystem_path(path.with_suffix(".verification.json")).read_text())
    assert checked["status"] == "VERIFIED"


def test_short_step_with_large_configured_budget_still_works_on_development_pc(camera, monkeypatch):
    monkeypatch.setattr(pipeline, "available_physical_memory_bytes", lambda: 4 * 2**30)
    source = pipeline.BufferedCamera(camera, 4, 4, 16 * 2**30, 16 * 2**30, lambda: None)
    assert not source.expanded
    assert source.capacity_bytes == 4 * 64 * 16 * 2
    source.close()


GIB = 2**30


def test_expanded_reader_memory_reserve_is_enforced_before_recording(camera, monkeypatch):
    """A queue above the small size is planned only from memory above the reserve."""
    monkeypatch.setattr(pipeline, "available_physical_memory_bytes", lambda: 3 * GIB)
    source = pipeline.BufferedCamera(camera, 1_000_000, 4, 4 * GIB, 2 * GIB, lambda: None)
    assert source.expanded
    assert GIB // 2 < source.capacity_bytes < GIB
    assert source.capacity_bytes + source.reserve + source.working_bytes <= source.available_before
    source.close()


def test_recording_is_refused_when_not_even_a_small_queue_fits(camera, monkeypatch):
    monkeypatch.setattr(pipeline, "available_physical_memory_bytes", lambda: int(0.4 * GIB))
    with pytest.raises(MemoryError, match="preflight"):
        pipeline.BufferedCamera(camera, 1_000_000, 4, GIB, GIB, lambda: None)


@pytest.mark.parametrize("free_gib, expanded, least_gib, most_gib", [
    (40.0, True, 10.34, 10.35),   # room for all 1001 frames: the whole recording, as before
    (24.18, True, 7.5, 7.9),      # lab PC, 2026-12-27: this was refused ("needs 26.63 GiB")
    (16.9, False, 0.4, 0.5),      # hardly anything above the reserve: small queue
    (6.0, False, 0.4, 0.5),       # below the reserve: small queue
])
def test_full_sensor_recording_plans_a_queue_that_fits(camera, monkeypatch, free_gib, expanded,
                                                       least_gib, most_gib):
    """1001 full-sensor frames (10.3 GiB) with the GUI's 16 GiB budget and reserve."""
    monkeypatch.setattr(pipeline, "available_physical_memory_bytes", lambda: int(free_gib * GIB))
    camera.set_roi((0, 0, 2560, 2160))
    source = pipeline.BufferedCamera(camera, 1001, 4, 16 * GIB, 16 * GIB, lambda: None)
    assert source.expanded is expanded
    assert least_gib < source.capacity_bytes / GIB < most_gib
    summary = source.summary()
    assert summary["capacity_bytes"] == source.capacity_bytes
    assert summary["wanted_capacity_bytes"] == 251 * 4 * 2560 * 2160 * 2
    assert summary["available_memory_before_bytes"] == int(free_gib * GIB)
    source.close()


BATCH_BYTES = 4 * 64 * 16 * 2  # one batch of the camera fixture


def _little_memory(monkeypatch, *, above_reserve_batches, reserve, other_use=lambda: 0):
    """Simulate a PC whose free memory falls as batches are queued.

    Returns the list that must hold the source under test. ``other_use`` adds
    bytes taken by something else, such as Windows' disk cache.
    """
    sources = []
    start = reserve + above_reserve_batches * BATCH_BYTES

    def available():
        held = (sources[0].retrieved - sources[0].delivered) // 4 if sources else 0
        return start - held * BATCH_BYTES - other_use()

    monkeypatch.setattr(pipeline, "SMALL_QUEUE_BYTES", 3 * BATCH_BYTES)
    monkeypatch.setattr(pipeline, "available_physical_memory_bytes", available)
    return sources


def _kept_frames(camera):
    """Record a copy of every frame the simulated camera returns."""
    original, kept = camera.iter_frames, []

    def recorded(*args, **kwargs):
        for images, metadata in original(*args, **kwargs):
            kept.append(images.copy())
            yield images, metadata

    camera.iter_frames = recorded
    return kept


def _save(source, folder, frames):
    return CameraScanManager(source, folder)._acquire_and_save_step(
        "memory", 0, "Delay (fs)", 1.0, frames, run_id="test", batch_size=4, queue_batches=1,
        abort_check=None, source=source)


def test_reduced_queue_fills_up_and_every_frame_is_saved(camera, tmp_path, monkeypatch):
    """A slow disk fills the reduced queue; with no other memory use the reserve is not reached."""
    sources = _little_memory(monkeypatch, above_reserve_batches=20, reserve=GIB)
    kept = _kept_frames(camera)
    source = pipeline.BufferedCamera(camera, 160, 4, GIB, GIB, lambda: None)
    sources.append(source)
    assert source.expanded and 3 < source.capacity < 40  # 40 batches would hold the whole recording
    original = pipeline._metadata_digest

    def slow(metadata):
        if source.delivered == 0:
            for _ in range(5000):  # the disk stalls until the camera has filled the queue
                if source.full_events:
                    break
                threading.Event().wait(0.001)
        return original(metadata)

    monkeypatch.setattr(pipeline, "_metadata_digest", slow)
    try:
        path, _ = _save(source, tmp_path, 160)
        manifest = source.finish_manifest()
    finally:
        source.close()
    assert source.peak_batches == source.capacity  # it really was full
    with h5py.File(filesystem_path(path)) as h5:
        assert h5.attrs["complete"]
        assert np.array_equal(h5["images"][:], np.concatenate(kept))
    assert pipeline.verify_file(path, manifest)["pixels_equal_source"]


def test_reserve_does_not_stop_a_recording_that_keeps_up(camera, tmp_path, monkeypatch):
    """Windows' disk cache takes the memory above the reserve; the backlog is short."""
    sources = _little_memory(monkeypatch, above_reserve_batches=20, reserve=GIB,
                             other_use=lambda: 25 * BATCH_BYTES if sources and sources[0].retrieved > 20 else 0)
    kept = _kept_frames(camera)
    original = camera.iter_frames

    def in_step(*args, **kwargs):
        for batch in original(*args, **kwargs):
            for _ in range(5000):  # the camera is slower than the disk
                if not source.pending.qsize():
                    break
                threading.Event().wait(0.001)
            yield batch

    camera.iter_frames = in_step
    source = pipeline.BufferedCamera(camera, 80, 4, GIB, GIB, lambda: None)
    sources.append(source)
    assert source.expanded
    try:
        path, _ = _save(source, tmp_path, 80)
    finally:
        source.close()
    assert source.min_available < source.reserve
    with h5py.File(filesystem_path(path)) as h5:
        assert np.array_equal(h5["images"][:], np.concatenate(kept))


def test_reserve_still_stops_a_long_backlog(camera, monkeypatch):
    """Nothing is written and memory runs out: stop with a reason, before the reserve is used."""
    sources = _little_memory(monkeypatch, above_reserve_batches=20, reserve=GIB,
                             other_use=lambda: 8 * BATCH_BYTES if sources and sources[0].retrieved > 8 else 0)
    source = pipeline.BufferedCamera(camera, 160, 4, GIB, GIB, lambda: None)
    sources.append(source)
    try:
        source.reader.start()
        assert source.done.wait(timeout=5)
        assert isinstance(source.error, AcquisitionBackpressure)
        assert "RAM reserve" in str(source.error) and "reduced from" in str(source.error)
        assert source.pending.qsize() < source.capacity
    finally:
        source.close()


def test_reduced_queue_overflow_keeps_every_returned_frame(camera, tmp_path, monkeypatch):
    """A real camera cannot wait: the recording stops with an error and loses nothing silently."""
    from tests.test_acquisition_recovery import recovered_records
    monkeypatch.setattr(type(camera), "can_pause_acquisition", property(lambda self: False))
    sources = _little_memory(monkeypatch, above_reserve_batches=20, reserve=GIB)
    kept = _kept_frames(camera)
    source = pipeline.BufferedCamera(camera, 160, 4, GIB, GIB, lambda: None)
    sources.append(source)
    original = pipeline._metadata_digest

    def stalled(metadata):
        source.done.wait(timeout=5)  # the disk does not recover until the camera has stopped
        return original(metadata)

    monkeypatch.setattr(pipeline, "_metadata_digest", stalled)
    try:
        with pytest.raises(RuntimeError, match="queue filled.*reduced from"):
            _save(source, tmp_path, 160)
    finally:
        source.close()
    assert not list(tmp_path.rglob("*.h5"))  # never published as a complete file
    returned = np.concatenate(kept)
    assert len(returned) < 160
    with h5py.File(filesystem_path(next(tmp_path.rglob("*.h5.partial")))) as h5:
        saved = h5["images"][:int(h5.attrs["frames_written"])]
    recovered = [pixels.reshape(-1, 16, 64) for pixels, _, _ in recovered_records(tmp_path)]
    everything = np.concatenate([saved, *recovered])
    assert np.array_equal(everything, returned)


def test_stop_before_scan_starts_does_not_start_camera_or_publish_files(camera, tmp_path):
    def unexpected(*args, **kwargs):
        raise AssertionError("An already stopped scan started the camera")
    camera.iter_frames = unexpected
    manager = CameraScanManager(camera, tmp_path)
    assert list(manager.execute_scan("stop", "setpoint", 0, 1, 1, 20, abort_check=lambda: True)) == []
    assert manager.state == "IDLE" and not list(tmp_path.iterdir())


def test_stop_before_reader_start_never_sends_sdk_commands(camera, tmp_path):
    def unexpected(*args, **kwargs):
        raise AssertionError("An already stopped reader started the camera")
    camera.iter_frames = unexpected
    source = pipeline.BufferedCamera(camera, 4, 4, 512 * 2**20, 0, lambda: None)
    source.prepare_manifest(tmp_path / "stop.h5", {
        "num_frames": 4, "camera_serial": "MOCK", "roi_bounds": camera.get_roi(), "exposure_time_s": .001,
        "trigger_mode": "auto sequence", "readout_mode": "ROLLING_SHUTTER", "scan_step_index": 0})
    try:
        with pytest.raises(AcquisitionAborted):
            next(source.iter_frames(4, stop_check=lambda: True))
        assert source.reader.ident is None
    finally:
        source.close()


def test_stop_retains_partial_and_releases_camera_owner(camera, tmp_path):
    stop = threading.Event()
    original = camera.iter_frames

    def interrupted(*args, **kwargs):
        for images, metadata in original(*args, **kwargs):
            stop.set()
            yield images, metadata

    camera.iter_frames = interrupted
    manager = CameraScanManager(camera, tmp_path)
    assert list(manager.execute_scan("stop", "setpoint", 0, 1, 2, 100, abort_check=stop.is_set)) == []
    assert manager.state == "IDLE" and camera.is_connected
    assert len(list(tmp_path.rglob("*.h5.partial"))) == 1
    assert not list(tmp_path.rglob("*.h5"))
    assert not any(t.name == "camera-sdk-reader" for t in threading.enumerate())


def test_long_run_timing_history_is_bounded_without_losing_totals():
    values = _Timings()
    for _ in range(10_000):
        values.append(1.0)
    assert len(values.samples) == 4096
    assert values.total == 10_000.0 and values.maximum == 1.0


def test_gui_measurement_button_waits_for_verified_completion(qtbot, camera, tmp_path, monkeypatch):
    from hhg_control.ui.camera.camera_panel import CameraMainWindow
    from PyQt6.QtWidgets import QMessageBox
    from tests.fakes.window import connect_window, record_without_motor
    def unexpected_warning(*args):
        pytest.fail(f"Unexpected GUI warning: {args[1:]}")
    monkeypatch.setattr(QMessageBox, "warning", unexpected_warning)
    window = CameraMainWindow()
    qtbot.addWidget(window)
    connect_window(qtbot, window, camera)
    record_without_motor(window)
    window.txt_storage_dir.setText(str(tmp_path))
    window.scan_manager.set_storage_dir(tmp_path)
    for widget, value in zip((window.spn_roi_x0, window.spn_roi_y0,
                              window.spn_roi_x1, window.spn_roi_y1), camera.get_roi()):
        widget.setValue(value)
    assert window.scan_manager.writer_queue_byte_budget == 16 * 2**30
    assert not hasattr(window, "spn_writer_buffer_gib")
    window.spn_frames.setValue(9)
    window.spn_num_steps.setValue(2)
    qtbot.waitUntil(lambda: not window._configuration_busy(), timeout=5000)
    window._toggle_measurement_scan()
    qtbot.waitUntil(lambda: window.active_scan_task is None, timeout=15000)
    assert "[SCAN COMPLETE][PHYSICAL]" in window.txt_activity_log.toPlainText()
    assert window.scan_manager.last_scan_pipeline["files_verified"] == 2
    assert window.scan_manager.last_scan_pipeline["continuous_recording"]
    rate = window.scan_manager.last_scan_pipeline["durable_fps"]
    assert rate > 0
    assert f"[MEASUREMENT COMPLETE] Durable FPS: {rate:.1f}" in window.txt_activity_log.toPlainText()
    records = list(tmp_path.rglob("*.verification.json"))
    assert len(records) == 2
    assert all(json.loads(filesystem_path(p).read_text())["status"] == "VERIFIED" for p in records)
    window.close()


@pytest.mark.parametrize("field,value", [("camera_time_str", "changed"), ("exposure_s", 0.9), ("raw_meta", {"nested": [1,2]})])
def test_verification_detects_scientific_metadata_corruption(camera, tmp_path, field, value):
    path, manifest, _ = save_source(camera, tmp_path, frames=5)
    assert pipeline.verify_file(path, manifest, read_bytes=1)["metadata_equal_source"]
    with h5py.File(filesystem_path(path), "r+") as h5:
        record = json.loads(h5["frame_metadata/json"][0]); record[field] = value
        h5["frame_metadata/json"][0] = json.dumps(record)
    with pytest.raises(ValueError, match="frame metadata differs"):
        pipeline.verify_file(path, manifest, read_bytes=1)


@pytest.mark.parametrize("plan", [dict(num_steps=1.5), dict(num_frames=1.5), dict(start_step=0.1), dict(start_value=float("nan")), dict(step_size=float("inf")), dict(start_value=1e308, step_size=1e308, num_steps=3)])
def test_scan_plan_rejects_before_any_side_effect(camera, tmp_path, monkeypatch, plan):
    events = []
    monkeypatch.setattr(pipeline.ClosedFilePipeline, "start", lambda *_: events.append("worker"))
    manager = CameraScanManager(camera, tmp_path)
    args = dict(experiment_name="invalid", param_name="delay", start_value=0, step_size=1, num_steps=2, num_frames=2)
    args.update(plan)
    with pytest.raises(ValueError):
        list(manager.execute_scan(**args, on_step_start=lambda *_: events.append("callback")))
    assert events == [] and list(tmp_path.iterdir()) == []



def test_run_destination_is_frozen_before_step_callbacks(camera,tmp_path):
    folder=tmp_path/'original';other=tmp_path/'changed'
    manager=CameraScanManager(camera,folder)
    def callback(step,value):
        if step==1:manager.set_storage_dir(other)
    rows=list(manager.execute_scan('destination','delay',0,1,2,2,on_step_start=callback))
    assert all(path.parent==folder for _,_,path,_ in rows)
    assert not list(other.glob('*.h5'))


def test_metadata_reference_allows_equivalent_json_serialization(camera,tmp_path):
    path,manifest,_=save_source(camera,tmp_path,frames=3)
    with h5py.File(filesystem_path(path),'r+') as h5:
        records=h5['frame_metadata/json']
        records[0]=json.dumps(json.loads(records[0]),indent=2,sort_keys=False)
    assert pipeline.verify_file(path,manifest)['metadata_equal_source']


@pytest.mark.parametrize("press_stop", [False, True], ids=["wait", "press_stop"])
@pytest.mark.parametrize("with_motor", [False, True], ids=["camera_only", "motor_scan"])
def test_window_shows_a_full_buffer_at_once_and_keeps_every_image(qtbot, camera, tmp_path, monkeypatch,
                                                                  with_motor, press_stop):
    """The disk hangs: the error is visible before the disk recovers, and nothing is lost.

    Pressing STOP while the rest is saved must not hide the error either.
    """
    from hhg_control.gui.camera import camera_panel
    from PyQt6.QtWidgets import QMessageBox
    from tests.fakes.window import allow_motor_scan, connect_window, record_without_motor
    from tests.test_acquisition_recovery import recovered_records
    dialogs = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: dialogs.append(args[2]))
    monkeypatch.setattr(camera_panel, "APPLICATION_WRITER_QUEUE_GIB", 6 * BATCH_BYTES / GIB)
    monkeypatch.setattr(type(camera), "can_pause_acquisition", property(lambda self: False))
    kept = _kept_frames(camera)
    disk_works, original_write = threading.Event(), CameraScanManager._write_batch

    def hanging_write(*args):
        assert disk_works.wait(timeout=30)
        return original_write(*args)

    monkeypatch.setattr(CameraScanManager, "_write_batch", hanging_write)
    window = camera_panel.CameraMainWindow()
    qtbot.addWidget(window)
    connect_window(qtbot, window, camera)
    if with_motor:
        allow_motor_scan(monkeypatch, window)
    else:
        record_without_motor(window)
    window.txt_storage_dir.setText(str(tmp_path))
    window.scan_manager.set_storage_dir(tmp_path)
    for widget, value in zip((window.spn_roi_x0, window.spn_roi_y0,
                              window.spn_roi_x1, window.spn_roi_y1), camera.get_roi()):
        widget.setValue(value)
    window.spn_frames.setValue(100)
    window.spn_num_steps.setValue(1)
    qtbot.waitUntil(lambda: not window._configuration_busy(), timeout=5000)
    window._toggle_measurement_scan()
    try:
        qtbot.waitUntil(lambda: "[ERROR] Recording stopped" in window.txt_activity_log.toPlainText(), timeout=10000)
        assert window.active_scan_task is not None and not dialogs  # the disk still hangs
        assert "queue filled" in window.txt_activity_log.toPlainText()
        assert "Recording stopped" in window.lbl_system_status.text()
        if press_stop:
            task = window.active_scan_task
            window._toggle_measurement_scan()
            assert task.is_abort_requested
    finally:
        disk_works.set()
    qtbot.waitUntil(lambda: window.active_scan_task is None, timeout=15000)
    assert len(dialogs) == 1 and "queue filled" in dialogs[0] and "Buffer:" in dialogs[0]
    assert window.txt_activity_log.toPlainText().count("[ERROR] Recording stopped") == 1
    assert "[SCAN COMPLETE]" not in window.txt_activity_log.toPlainText()
    assert window.lbl_system_status.text() == "Status: Scan Error"
    assert not list(tmp_path.rglob("*.h5"))
    returned = np.concatenate(kept)
    assert 0 < len(returned) < 100
    partial = next(tmp_path.rglob("*.h5.partial"))
    with h5py.File(filesystem_path(partial)) as h5:
        assert not h5.attrs["complete"]
        saved = h5["images"][:int(h5.attrs["frames_written"])]
    recovered = [pixels.reshape(-1, 16, 64) for pixels, _, _ in recovered_records(partial.parent)]
    assert np.array_equal(np.concatenate([saved, *recovered]), returned)


def test_stop_button_is_not_reported_as_a_recording_error(camera, tmp_path):
    from hhg_control.camera.sequencer.measurement_preview import MeasurementPreview
    stop, preview, original = threading.Event(), MeasurementPreview(), camera.iter_frames

    stopped_by_reader = []

    def stopping(num_frames, batch_size, stop_check):
        """Like a driver that reports STOP as an exception from inside its wait."""
        yield next(iter(original(num_frames, batch_size=batch_size)))
        stop.set()
        for _ in range(5000):
            if stop_check():
                stopped_by_reader.append(True)
                raise AcquisitionAborted("driver stopped")
            threading.Event().wait(0.001)

    camera.iter_frames = stopping
    manager = CameraScanManager(camera, tmp_path)
    list(manager.execute_scan("stop", "setpoint", 0, 1, 1, 400, abort_check=stop.is_set, preview=preview,
                              continuous=True))
    assert stopped_by_reader  # the reader did end with an exception
    assert preview.last_error is None and preview.take_error() is None
