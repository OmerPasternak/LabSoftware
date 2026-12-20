"""Disk stress test: scan-like writing past the drive's cache, with read-back checks.

The plain disk speed test (``disk_speed.py``) writes one file as fast as it
can. This test writes the same amount the way a scan does: one file per scan
step (by default 5000 frames at the current ROI), each written in HDF5-writer
batch chunks, fsync'ed, closed, then read back and compared byte for byte.
Files are kept until the end so the drive really fills (an SSD's fast cache
shrinks as it fills); then only the files this test created are deleted, also
on stop or error.

Writing is flat out, not paced at the camera rate, so it is harder on the
drive than a real scan. Read-back right after writing may be served from the
Windows file cache, exactly like a scan's verification.

Pass: every file verified, no error, and the **slowest** full-size file (open,
write and fsync) at least ``required_mb_s``; the GUI uses 1.5 x the camera's free-running data
rate at the current width (~447 MB/s at 2560 px). One slow file fails it,
because a dip, not only the average, can overflow the camera buffer.

No camera or motor is used. MB = 10^6 bytes, GiB = 2^30 bytes. The report is
one JSON file, ``disk_stress_<time>.json`` in ``<data root>/disk_speed_tests``
(it never counts as a disk speed result for the triggered ROI test).
"""

from __future__ import annotations

import os
import shutil
import struct
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

import numpy as np

from hhg_control.safe_io import filesystem_path

from .disk_speed import (
    MB, REQUIRED_MARGIN, DiskSpeedRefused, _ram_or_none, _summary, camera_data_rates, disk_test_folder,
    drive_of, writer_chunk_bytes,
)
from .report_json import write_report

REPORT_PREFIX = "disk_stress_"
SCRATCH_FOLDER_PREFIX = "disk_stress_scratch_"
STEP_FILE_PATTERN = "step_{:05d}.tmp"
DEFAULT_STEP_FRAMES = 5000
MIN_STEP_BYTES = 64 * 2**20
MAX_STEP_BYTES = 4 * 2**30
MIN_FREE_MARGIN_BYTES = 10 * 2**30
FREE_MARGIN_FRACTION = 0.05
_HEADER = struct.Struct("<QQ")  # file index, chunk index: makes every chunk on the drive unique


def step_file_bytes(roi: tuple[int, int, int, int], frames: int = DEFAULT_STEP_FRAMES) -> int:
    """Bytes of one scan-step file: ``frames`` uint16 frames at ``roi``, kept within 64 MiB–4 GiB."""
    frame = (roi[2] - roi[0]) * (roi[3] - roi[1]) * 2
    return int(min(MAX_STEP_BYTES, max(MIN_STEP_BYTES, frames * frame)))


def required_rate_mb_s(roi: tuple[int, int, int, int]) -> float:
    """Pass threshold in MB/s: 1.5 x the free-running (fastest) camera data rate at the ROI's width."""
    free_running = camera_data_rates(roi)[-1]["data_mb_s"]
    return REQUIRED_MARGIN * free_running


def free_space_margin_bytes(total_drive_bytes: int) -> int:
    """Space the test always leaves free: the larger of 10 GiB and 5 % of the drive."""
    return max(MIN_FREE_MARGIN_BYTES, int(FREE_MARGIN_FRACTION * total_drive_bytes))


def _write_file(path: Path, file_index: int, size: int, buffer: bytearray, abort: Callable[[], bool],
                created: list[Path] | None = None) -> tuple:
    """Write ``size`` bytes of unique chunks to a new file and fsync it; return (written, fsync_s, aborted).

    The file is added to ``created`` only once this call has created it, so
    cleanup can never delete a file the test did not make.
    """
    descriptor = os.open(filesystem_path(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0))
    if created is not None:
        created.append(path)
    written, fsync_s = 0, 0.0
    try:
        chunk_index = 0
        while written < size:
            if abort():
                return written, fsync_s, True
            _HEADER.pack_into(buffer, 0, file_index, chunk_index)
            view = memoryview(buffer)[:min(len(buffer), size - written)]
            while view:
                view = view[os.write(descriptor, view):]
            written += min(len(buffer), size - written)
            chunk_index += 1
        started = time.perf_counter()
        os.fsync(descriptor)
        fsync_s = time.perf_counter() - started
    finally:
        os.close(descriptor)
    return written, fsync_s, False


def _verify_file(path: Path, file_index: int, size: int, buffer: bytearray,
                 abort: Callable[[], bool] = lambda: False) -> bool | None:
    """Read the file back and compare every byte with what was written; None if stopped first."""
    expected = bytearray(buffer)
    got = bytearray(len(buffer))
    checked, chunk_index = 0, 0
    with open(filesystem_path(path), "rb", buffering=0) as handle:
        while checked < size:
            if abort():
                return None
            want = min(len(buffer), size - checked)
            _HEADER.pack_into(expected, 0, file_index, chunk_index)
            view, filled = memoryview(got)[:want], 0
            while filled < want:
                count = handle.readinto(view[filled:])
                if not count:
                    return False  # file shorter than written
                filled += count
            if view != memoryview(expected)[:want]:
                return False
            checked += want
            chunk_index += 1
        return handle.read(1) == b""  # and not longer


def run_disk_stress_test(
    root: Path | str,
    total_bytes: int,
    *,
    roi: tuple[int, int, int, int],
    step_bytes: int | None = None,
    chunk_bytes: int | None = None,
    required_mb_s: float | None = None,
    abort_check: Optional[Callable[[], bool]] = None,
    progress: Optional[Callable[[str], None]] = None,
) -> dict:
    """Write ``total_bytes`` as scan-step files under ``<root>/disk_speed_tests``; return the report.

    ``roi`` (x0, y0, x1, y1, pixels) sets the default step-file size (5000
    frames), the write chunk (one HDF5 writer batch) and the default pass
    threshold (``required_rate_mb_s``). Raises DiskSpeedRefused before writing
    if the size does not fit while leaving max(10 GiB, 5 % of the drive) free.
    A stop or an error still writes the report (``state`` "stopped"/"error")
    and deletes every file this test created, and only those.
    """
    if total_bytes < 1:
        raise DiskSpeedRefused("The test size must be positive.")
    abort = abort_check or (lambda: False)
    say = progress or (lambda _text: None)
    step = int(step_bytes or step_file_bytes(roi))
    chunk = int(chunk_bytes or writer_chunk_bytes(roi))
    if step < 1 or chunk < _HEADER.size:
        raise DiskSpeedRefused(f"The step size must be positive and the chunk at least {_HEADER.size} bytes.")
    required = float(required_mb_s if required_mb_s is not None else required_rate_mb_s(roi))
    folder = disk_test_folder(root)
    filesystem_path(folder).mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(filesystem_path(folder))
    margin = free_space_margin_bytes(usage.total)
    if total_bytes + margin > usage.free:
        raise DiskSpeedRefused(
            f"The test needs {total_bytes / 2**30:.1f} GiB and keeps {margin / 2**30:.0f} GiB free; only "
            f"{usage.free / 2**30:.1f} GiB is free on {drive_of(folder)}.")

    stamp = datetime.now()
    scratch = folder / f"{SCRATCH_FOLDER_PREFIX}{stamp:%Y%m%d_%H%M%S}_{os.getpid()}"
    buffer = bytearray(np.random.default_rng().bytes(chunk))  # incompressible data
    created: list[Path] = []
    samples: list[dict] = []
    state, error = "complete", None
    written = 0
    scratch_created = False
    delete_errors: list[str] = []
    started = time.perf_counter()
    try:
        try:
            filesystem_path(scratch).mkdir()  # new folder only: never write into an existing one
            scratch_created = True
            while written < total_bytes:
                if abort():
                    state = "stopped"
                    break
                index = len(samples)
                size = min(step, total_bytes - written)
                path = scratch / STEP_FILE_PATTERN.format(index)
                t0 = time.perf_counter()
                done, fsync_s, aborted = _write_file(path, index, size, buffer, abort, created)
                write_s = max(time.perf_counter() - t0, 1e-9)
                if aborted:
                    written += done
                    state = "stopped"
                    break
                t1 = time.perf_counter()
                verified = _verify_file(path, index, size, buffer, abort)
                read_s = max(time.perf_counter() - t1, 1e-9)
                if verified is None:
                    written += size
                    state = "stopped"
                    break
                samples.append({
                    "index": index, "file": path.name, "start_bytes": written, "end_bytes": written + size,
                    "bytes": size, "t_end_s": time.perf_counter() - started, "seconds": write_s,
                    "fsync_s": fsync_s, "mb_s": size / write_s / MB, "read_s": read_s,
                    "read_mb_s": size / read_s / MB, "verified": verified,
                })
                written += size
                say(f"Stress test: {written / 2**30:.1f} of {total_bytes / 2**30:.1f} GiB, file {index}: "
                    f"{samples[-1]['mb_s']:.0f} MB/s write, {'verified' if verified else 'MISMATCH'}")
                if not verified:
                    state, error = "error", f"read-back mismatch in {path.name}"
                    break
        except Exception as exc:
            state, error = "error", f"{type(exc).__name__}: {exc}"
    finally:  # also on KeyboardInterrupt: delete only the files and folder this test created
        for path in created:
            try:
                os.remove(filesystem_path(path))
            except FileNotFoundError:
                pass
            except OSError as exc:
                delete_errors.append(f"{path.name}: {type(exc).__name__}: {exc}")
        if scratch_created:
            try:
                os.rmdir(filesystem_path(scratch))  # only our own folder, and only once empty
            except OSError as exc:
                delete_errors.append(f"{scratch.name}: {type(exc).__name__}: {exc}")
    wall_s = time.perf_counter() - started

    write_time = sum(s["seconds"] for s in samples)
    if samples:
        summary = _summary(samples, sum(s["bytes"] for s in samples), write_time)
        # A short last file (the remainder) is timed mostly by fsync latency, so the
        # pass rule uses full-size files; a run of only one file uses that file.
        judged = [s for s in samples if s["bytes"] == step] or samples
        slowest = min(judged, key=lambda s: s["mb_s"])
        summary.update({
            "min_file_mb_s": slowest["mb_s"], "slowest_file": slowest["file"],
            "slowest_file_at_gib": slowest["start_bytes"] / 2**30, "files_judged": len(judged),
            "files_below_required": sum(s["mb_s"] < required for s in judged),
            "max_fsync_s": max(s["fsync_s"] for s in samples),
            "average_read_mb_s": sum(s["bytes"] for s in samples) / sum(s["read_s"] for s in samples) / MB
            if sum(s["read_s"] for s in samples) > 0 else None,
        })
    else:
        summary = {"bytes_written": written, "duration_s": 0.0, "average_mb_s": None, "sustained_mb_s": None,
                   "sustained_window": "", "peak_interval_mb_s": None, "cache_knee_gib": None,
                   "min_file_mb_s": None, "slowest_file": None, "slowest_file_at_gib": None, "files_judged": 0,
                   "files_below_required": None, "max_fsync_s": None, "average_read_mb_s": None}
    all_verified = bool(samples) and all(s["verified"] for s in samples)
    passed = bool(state == "complete" and all_verified and summary["min_file_mb_s"] is not None
                  and summary["min_file_mb_s"] >= required)
    ram = _ram_or_none()
    summary.update({"files_written": len(samples), "all_verified": all_verified, "wall_s": wall_s,
                    "required_mb_s": required, "passed": passed,
                    "larger_than_ram": None if ram is None else bool(summary["bytes_written"] > ram),
                    "scratch_deleted": not delete_errors, "scratch_delete_errors": delete_errors})
    comparisons = []
    for case in camera_data_rates(roi):
        worst = summary["min_file_mb_s"]
        comparisons.append({**case, "margin_at_slowest_file": worst / case["data_mb_s"] if worst else None})
    report = {
        "test": "disk_stress", "report_version": 1, "state": state, "error": error,
        "written": datetime.now().isoformat(timespec="seconds"),
        "settings": {"folder": str(folder), "drive": drive_of(folder), "planned_bytes": int(total_bytes),
                     "step_bytes": step, "chunk_bytes": chunk, "roi": list(roi), "required_mb_s": required,
                     "required_margin": REQUIRED_MARGIN, "kept_free_bytes": margin,
                     "free_bytes_at_start": int(usage.free), "drive_total_bytes": int(usage.total),
                     "installed_ram_bytes": ram, "scratch_folder": str(scratch),
                     "pacing": "flat out (harder than a scan)"},
        "summary": summary,
        "camera_comparison": comparisons,
        "samples": samples,
    }
    report["report_file"] = str(write_report(folder / f"{REPORT_PREFIX}{stamp:%Y%m%d_%H%M%S}.json", report))
    return report


def format_stress_report(report: dict) -> str:
    """Short result text for the dialog and log."""
    summary = report["summary"]
    verdict = "PASS" if summary.get("passed") else "FAIL"
    if report["state"] == "error":
        head = f"Stress test {verdict}: {report['error']}"
    elif report["state"] == "stopped":
        head = f"Stress test stopped ({verdict})"
    else:
        head = f"Stress test {verdict}"
    lines = [head]
    if summary.get("larger_than_ram") is False:
        lines.append("  Smaller than installed RAM: Windows' cache hides the drive, so this says little about it.")
    if summary.get("min_file_mb_s") is not None:
        lines.append(
            f"  {summary['files_written']} files, {summary['bytes_written'] / 2**30:.1f} GiB; slowest full-size file "
            f"{summary['min_file_mb_s']:.0f} MB/s ({summary['slowest_file']} at {summary['slowest_file_at_gib']:.0f} "
            f"GiB), required {summary['required_mb_s']:.0f} MB/s; {summary['files_below_required']} below.")
        lines.append(
            f"  Write average {summary['average_mb_s']:.0f}, sustained (last half) {summary['sustained_mb_s']:.0f} "
            f"MB/s; longest fsync {summary['max_fsync_s']:.2f} s; all verified: {summary['all_verified']}.")
    if not summary.get("scratch_deleted"):
        lines.append(f"Test files NOT all deleted in {report['settings']['scratch_folder']}: "
                     f"{'; '.join(summary['scratch_delete_errors'])}")
    lines.append(f"Report: {report.get('report_file')}")
    return "\n".join(lines)
