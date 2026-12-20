"""Tests for bounded analysis, atomic storage, and serialized live acquisition."""

import json
import threading
import time

import h5py
import numpy as np
import pytest

import hhg_control.sequencer.scan_manager as scan_manager_module

from hhg_control.analysis.correlation import StreamingPixelG2, compute_g2_map
from hhg_control.analysis.hdf5_io import iter_scan_step_frames
from hhg_control.drivers.mock_camera import MockPcoCamera
from hhg_control.sequencer.scan_manager import (
    AcquisitionAborted,
    AcquisitionBackpressure,
    CameraScanManager,
    DEFAULT_WRITER_QUEUE_BYTES,
    _frame_chunk_shape,
    _writer_queue_batches,
    sanitize_filename_component,
)


def _small_camera() -> MockPcoCamera:
    camera = MockPcoCamera()
    camera.connect()
    camera.set_roi((800, 980, 1056, 1180))
    return camera


def _hold_first_write_until_camera_ran_ahead(camera, manager_class, batches_ahead):
    """Return a manager subclass whose first write waits for the camera to run ahead.

    The producer records the queue depth after each put, and asks the camera for
    the next batch only after the previous put. So once the camera has delivered
    ``batches_ahead + 1`` batches while the writer holds the first one, at least
    ``batches_ahead - 1`` batches were queued at once. An Event pins this on any
    machine; a fixed sleep did not.
    """
    ran_ahead = threading.Event()
    delivered = []
    original_acquire = camera.acquire_frames

    def counted_acquire(num_frames):
        result = original_acquire(num_frames)
        delivered.append(num_frames)
        if len(delivered) >= batches_ahead + 1:
            ran_ahead.set()
        return result

    camera.acquire_frames = counted_acquire

    class HeldWriter(manager_class):
        def _write_batch(self, image_dset, metadata_dset, start, images, metadata):
            if start == 0 and not ran_ahead.wait(timeout=10):
                raise TimeoutError("The camera did not run ahead of the held writer.")
            super()._write_batch(image_dset, metadata_dset, start, images, metadata)

    return HeldWriter


def test_streaming_g2_matches_array_implementation():
    rng = np.random.default_rng(4)
    frames = rng.integers(1, 1000, size=(7, 12, 9), dtype=np.uint16)
    accumulator = StreamingPixelG2()
    accumulator.update(frames[:3])
    accumulator.update(frames[3:])
    streamed, mean_intensity = accumulator.finalize()
    assert np.allclose(streamed, compute_g2_map(frames))
    assert np.allclose(mean_intensity, frames.mean(axis=0))


def test_atomic_hdf5_schema_metadata_and_no_overwrite(tmp_path):
    camera = _small_camera()
    manager = CameraScanManager(camera, tmp_path)
    first, _ = manager.acquire_and_save_step(
        "unsafe:/name?", 0, "delay_mm", 1.0, 5, run_id="run-1", batch_size=2
    )
    second, _ = manager.acquire_and_save_step(
        "unsafe:/name?", 0, "delay_mm", 1.0, 2, run_id="run-1", batch_size=1
    )
    assert first != second
    assert first.exists() and second.exists()
    assert not list(tmp_path.glob("*.partial"))
    assert sanitize_filename_component("../CON") == "_CON"

    with h5py.File(first, "r") as h5f:
        assert h5f.attrs["schema_version"] == "2.0"
        assert bool(h5f.attrs["complete"])
        assert len(h5f["frame_metadata/json"]) == 5
        assert np.prod(h5f["images"].chunks) * 2 <= 1024 * 1024
        assert h5f["images"].compression is None
        assert h5f.attrs["storage_compression"] == "none"
        assert h5f["images"].attrs["dimension_order"] == "[frame, y, x]"
        assert h5f.attrs["frames_written"] == 5
        first_frame_metadata = json.loads(h5f["frame_metadata/json"][0])
        assert first_frame_metadata["timestamp_source"] == "simulated_host_clock"

    batches = list(iter_scan_step_frames(first, batch_size=2))
    assert [batch.shape[0] for batch in batches] == [2, 2, 1]
    with h5py.File(first, "r") as h5f:
        ids = [json.loads(item)["frame_id"] for item in h5f["frame_metadata/json"]]
    assert ids == sorted(set(ids))
    camera.close()


def test_mock_scan_saves_more_than_ten_thousand_frames_in_batches(tmp_path, monkeypatch):
    """A long mock step is fully written without buffering its frames together."""
    monkeypatch.setattr("hhg_control.drivers.mock_camera.time.sleep", lambda _: None)
    camera = MockPcoCamera()
    camera.connect()
    camera.set_roi((0, 1072, 64, 1088))
    manager = CameraScanManager(camera, tmp_path)
    frame_count = 10_001
    try:
        path, last_frame = manager.acquire_and_save_step(
            "long_step", 0, "setpoint", 1.0, frame_count, batch_size=256,
        )
        assert last_frame.shape == (16, 64)
        assert not list(tmp_path.glob("*.partial"))
        with h5py.File(path, "r") as h5f:
            assert bool(h5f.attrs["complete"])
            assert h5f.attrs["frames_written"] == frame_count
            assert h5f["images"].shape == (frame_count, 16, 64)
            assert h5f["frame_metadata/json"].shape == (frame_count,)
    finally:
        camera.close()


def test_abort_retains_partial_file(tmp_path):
    camera = _small_camera()
    manager = CameraScanManager(camera, tmp_path)
    with pytest.raises(AcquisitionAborted):
        manager.acquire_and_save_step(
            "abort", 0, "delay_mm", 0.0, 8, run_id="run", abort_check=lambda: True
        )
    partials = list(tmp_path.glob("*.h5.partial"))
    assert len(partials) == 1
    assert manager.state == "IDLE"
    camera.close()


def test_serialized_mock_live_lifecycle(tmp_path):
    camera = _small_camera()
    manager = CameraScanManager(camera, tmp_path)
    manager.start_live()
    assert manager.state == "LIVE"
    frame, metadata = manager.acquire_live_frame()
    assert frame.shape == (200, 256)
    assert metadata["simulated"] is True
    with pytest.raises(RuntimeError, match="busy"):
        manager.acquire_and_save_step("busy", 0, "x", 0.0, 1)
    manager.stop_live()
    assert manager.state == "IDLE"
    camera.close()


def test_bounded_writer_queue_fails_instead_of_silently_losing_frames(tmp_path):
    """A slow disk must stop capture and leave a visible partial step."""
    class SlowWriter(CameraScanManager):
        def _write_batch(self, image_dset, metadata_dset, start, images, metadata):
            time.sleep(0.2)
            super()._write_batch(image_dset, metadata_dset, start, images, metadata)

    class UnpausableCamera(MockPcoCamera):
        @property
        def can_pause_acquisition(self):
            return False

    camera = UnpausableCamera()
    camera.connect()
    camera.set_roi((800, 980, 1056, 1180))
    manager = SlowWriter(camera, tmp_path)
    with pytest.raises(AcquisitionBackpressure, match="queue filled"):
        manager.acquire_and_save_step(
            "backpressure", 0, "delay_mm", 0.0, 20,
            batch_size=1, queue_batches=1,
        )
    partials = list(tmp_path.glob("*.h5.partial"))
    assert len(partials) == 1
    with h5py.File(partials[0], "r") as h5f:
        assert not h5f.attrs["complete"]
        assert h5f.attrs["frames_written"] < 20
    assert manager.state == "IDLE"
    camera.close()


def test_automatic_writer_queue_absorbs_finite_stall(tmp_path):
    """The default byte-bounded queue absorbs a finite writer pause."""
    from scripts.stress_camera_storage import ReplayCamera

    camera = ReplayCamera(width=960, height=128, batch_size=4, pattern="noise")
    camera.connect()
    # The writer pauses (finitely) until six batches have arrived behind it.
    manager = _hold_first_write_until_camera_ran_ahead(camera, CameraScanManager, 6)(camera, tmp_path)
    path, _ = manager.acquire_and_save_step(
        "finite_stall", 0, "delay_mm", 0.0, 80, batch_size=4,
    )
    with h5py.File(path) as h5f:
        assert bool(h5f.attrs["complete"])
        assert h5f.attrs["writer_queue_capacity_frames"] == 80
        assert h5f.attrs["writer_queue_max_batches_used"] > 4
    camera.close()


def test_automatic_writer_queue_is_bounded_by_bytes():
    batches = _writer_queue_batches(
        num_frames=10_000, batch_size=16, height=128, width=2560,
    )
    batch_bytes = 16 * 128 * 2560 * 2
    capacity_bytes = batches * batch_bytes
    assert capacity_bytes <= DEFAULT_WRITER_QUEUE_BYTES
    assert capacity_bytes > DEFAULT_WRITER_QUEUE_BYTES - batch_bytes


def test_expanded_writer_queue_refuses_to_consume_the_memory_reserve(tmp_path, monkeypatch):
    """A large configured backlog must fail before starting when RAM is insufficient."""
    from scripts.stress_camera_storage import ReplayCamera

    camera = ReplayCamera(width=2560, height=128, batch_size=16, pattern="noise")
    camera.connect()
    manager = CameraScanManager(
        camera, tmp_path,
        writer_queue_byte_budget=1 * 2**30,
        writer_memory_reserve_bytes=1 * 2**30,
    )
    monkeypatch.setattr(
        scan_manager_module, "available_physical_memory_bytes", lambda: int(1.25 * 2**30)
    )
    with pytest.raises(MemoryError, match="preflight failed"):
        manager.acquire_and_save_step(
            "ram_preflight", 0, "x", 0.0, 1000, batch_size=16,
        )
    assert not list(tmp_path.glob("*.partial"))
    camera.close()


def test_owned_camera_batches_skip_the_redundant_writer_copy(tmp_path):
    """The PCO-style ownership contract removes one full image-batch copy."""
    from scripts.stress_camera_storage import ReplayCamera

    class OwnedReplay(ReplayCamera):
        @property
        def yields_owned_batches(self):
            return True

    owned = OwnedReplay(width=16, height=8, batch_size=2, pattern="noise")
    owned.connect()
    owned_manager = CameraScanManager(owned, tmp_path / "owned")
    owned_manager.acquire_and_save_step("owned", 0, "x", 0.0, 4, batch_size=2)
    assert owned_manager.last_step_timing["producer_copied_image_bytes"] == 0
    owned.close()

    reusable = ReplayCamera(width=16, height=8, batch_size=2, pattern="noise")
    reusable.connect()
    reusable_manager = CameraScanManager(reusable, tmp_path / "reusable")
    reusable_manager.acquire_and_save_step("reusable", 0, "x", 0.0, 4, batch_size=2)
    assert reusable_manager.last_step_timing["producer_copied_image_bytes"] == 4 * 16 * 8 * 2
    reusable.close()


def test_large_queue_bridges_a_finite_writer_stall_for_unpausable_source(tmp_path):
    """A finite RAM backlog keeps a physical-style source from hitting backpressure."""
    from scripts.stress_camera_storage import ReplayCamera

    class UnpausableReplay(ReplayCamera):
        @property
        def can_pause_acquisition(self):
            return False

    camera = UnpausableReplay(width=64, height=16, batch_size=1, pattern="noise")
    camera.connect()
    # The writer stalls (finitely) until eleven batches have arrived behind it.
    manager = _hold_first_write_until_camera_ran_ahead(camera, CameraScanManager, 11)(camera, tmp_path)
    path, _ = manager.acquire_and_save_step(
        "ram_bridge", 0, "x", 0.0, 20, batch_size=1, queue_batches=20,
    )
    with h5py.File(path) as h5f:
        assert bool(h5f.attrs["complete"])
        assert int(h5f.attrs["frames_written"]) == 20
        assert int(h5f.attrs["writer_queue_max_batches_used"]) >= 10
    camera.close()


def test_acquisition_waits_for_hdf5_dataset_initialization(tmp_path, monkeypatch):
    """Slow file setup must not consume the live frame queue's small buffer."""
    from scripts.benchmark_capture_pipeline import PacedReplayCamera

    original_create_dataset = h5py.Group.create_dataset

    def delayed_create_dataset(group, name, *args, **kwargs):
        if name == "images":
            time.sleep(0.2)
        return original_create_dataset(group, name, *args, **kwargs)

    monkeypatch.setattr(h5py.Group, "create_dataset", delayed_create_dataset)
    camera = PacedReplayCamera(width=16, height=8, batch_size=1, fps=100.0)
    camera.connect()
    manager = CameraScanManager(camera, tmp_path)
    path, _ = manager.acquire_and_save_step(
        "slow_startup", 0, "delay_mm", 0.0, 20,
        batch_size=1, queue_batches=1,
    )
    with h5py.File(path) as h5f:
        assert bool(h5f.attrs["complete"])
        assert h5f.attrs["frames_written"] == 20
    camera.close()


def test_mock_waits_for_slow_writer_without_unbounded_queue(tmp_path):
    """Synthetic capture may slow down to storage speed without losing frames."""
    class SlowWriter(CameraScanManager):
        def _write_batch(self, image_dset, metadata_dset, start, images, metadata):
            time.sleep(0.08)
            super()._write_batch(image_dset, metadata_dset, start, images, metadata)

    camera = _small_camera()
    manager = SlowWriter(camera, tmp_path)
    path, _ = manager.acquire_and_save_step(
        "slow_mock", 0, "delay_mm", 0.0, 8,
        batch_size=1, queue_batches=1,
    )
    with h5py.File(path) as h5f:
        assert h5f.attrs["complete"]
        assert h5f.attrs["frames_written"] == 8
    camera.close()


@pytest.mark.parametrize("height,width", [(2160, 2560), (1072, 2144), (56, 2560)])
def test_uncompressed_chunks_fit_frame_without_padding(height, width):
    """Chunk allocation must not inflate large full-sensor scans."""
    _, rows, cols = _frame_chunk_shape(height, width)
    assert height % rows == 0
    assert width % cols == 0
    assert rows * cols * 2 <= 1024 * 1024


def test_camera_can_capture_while_writer_is_busy(tmp_path):
    """The camera producer advances before a blocked HDF5 write completes."""
    writing = threading.Event()
    release = threading.Event()
    second_capture = threading.Event()

    class GatedWriter(CameraScanManager):
        def _write_batch(self, image_dset, metadata_dset, start, images, metadata):
            if start == 0:
                writing.set()
                if not release.wait(timeout=10):
                    raise TimeoutError("Test writer was not released.")
            super()._write_batch(image_dset, metadata_dset, start, images, metadata)

    class CountedCamera(MockPcoCamera):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def acquire_frames(self, num_frames):
            self.calls += 1
            if self.calls > 1:
                second_capture.set()
            return super().acquire_frames(num_frames)

    camera = CountedCamera()
    camera.connect()
    camera.set_roi((800, 980, 1056, 1180))
    manager = GatedWriter(camera, tmp_path)
    errors = []

    def run():
        try:
            manager.acquire_and_save_step(
                "overlap", 0, "x", 0.0, 4, batch_size=1, queue_batches=4
            )
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert writing.wait(timeout=3)
        assert second_capture.wait(timeout=5), "Camera capture did not overlap the blocked write"
    finally:
        release.set()
        thread.join(timeout=12)
        camera.close()
    assert not thread.is_alive()
    assert errors == []


def test_writer_error_retains_incomplete_step(tmp_path):
    """Disk write errors must not produce a completed scan file."""
    class BrokenWriter(CameraScanManager):
        def _write_batch(self, image_dset, metadata_dset, start, images, metadata):
            raise OSError("simulated disk failure")

    camera = _small_camera()
    manager = BrokenWriter(camera, tmp_path)
    with pytest.raises(RuntimeError, match="writer failed"):
        manager.acquire_and_save_step("disk_error", 0, "x", 0.0, 3)
    assert not list(tmp_path.glob("*.h5"))
    assert len(list(tmp_path.glob("*.h5.partial"))) == 1
    assert manager.state == "IDLE"
    camera.close()


def test_optional_gzip_remains_matlab_readable(tmp_path):
    """Existing gzip files and new uncompressed files share one HDF5 schema."""
    camera = _small_camera()
    manager = CameraScanManager(camera, tmp_path, compression="gzip")
    path, _ = manager.acquire_and_save_step("compressed", 0, "x", 0.0, 2)
    with h5py.File(path, "r") as h5f:
        assert h5f["images"].compression == "gzip"
        assert h5f.attrs["storage_compression"] == "gzip"
        assert h5f["images"].shape == (2, 200, 256)
    camera.close()



def test_direct_writer_snapshots_nested_metadata_and_partial_progress(tmp_path, monkeypatch):
    camera = _small_camera()
    gate, changed = threading.Event(), threading.Event()
    shared = {"frame_id": 42, "nested": {"values": [42]}}
    def frames(*args, **kwargs):
        yield np.full((1, 200, 256), 42, dtype=np.uint16), [shared]
        assert gate.wait(3)
        shared["frame_id"] = 43; shared["nested"]["values"][0] = 43
        changed.set()
        yield np.full((1, 200, 256), 43, dtype=np.uint16), [shared]
    camera.iter_frames = frames
    manager = CameraScanManager(camera, tmp_path)
    original = manager._write_batch
    calls = []
    def write(images, metadata, start, pixels, records):
        calls.append(start)
        if start == 0:
            gate.set(); assert changed.wait(3)
            original(images, metadata, start, pixels, records)
        else:
            raise OSError("late batch failure")
    monkeypatch.setattr(manager, "_write_batch", write)
    try:
        with pytest.raises(RuntimeError, match="writer failed"):
            manager.acquire_and_save_step("partial", 0, "delay", 0, 2, batch_size=1)
        partial = next(tmp_path.glob("*.h5.partial"))
        with h5py.File(partial) as h5:
            assert not h5.attrs["complete"] and h5.attrs["frames_written"] == 1
            record = json.loads(h5["frame_metadata/json"][0])
            assert record["frame_id"] == record["nested"]["values"][0] == 42
            assert np.all(h5["images"][0] == 42)
    finally:
        gate.set(); changed.set(); camera.close()


@pytest.mark.parametrize('completed,half_pair',[(1,False),(5,False),(1,True)])
def test_later_writer_failure_counts_only_completed_pairs(tmp_path,monkeypatch,completed,half_pair):
    camera=_small_camera()
    def frames(*args,**kwargs):
        for index in range(completed+1):
            yield np.full((1,200,256),index,dtype=np.uint16),[{'frame_id':42+index}]
    camera.iter_frames=frames
    manager=CameraScanManager(camera,tmp_path);original=manager._write_batch
    def write(images,metadata,start,pixels,records):
        if start==completed:
            if half_pair: images[start:start+1]=pixels
            raise OSError('injected later/half-pair write error')
        original(images,metadata,start,pixels,records)
    monkeypatch.setattr(manager,'_write_batch',write)
    try:
        with pytest.raises(RuntimeError,match='writer failed'):
            manager.acquire_and_save_step('recover',0,'delay',0,completed+1,batch_size=1)
        with h5py.File(next(tmp_path.glob('*.h5.partial'))) as h5:
            assert not h5.attrs['complete'] and h5.attrs['frames_written']==completed
            assert [json.loads(record)['frame_id'] for record in h5['frame_metadata/json'][:completed]]==list(range(42,42+completed))
            np.testing.assert_array_equal(h5['images'][:completed,0,0],np.arange(completed))
            assert h5['frame_metadata/json'][completed] in (b'','')
    finally: camera.close()
