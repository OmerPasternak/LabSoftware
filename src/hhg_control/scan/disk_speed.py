"""Disk speed test (plan B3): sustained write speed of the data drive.

Writes one scratch file in chunks the size of one HDF5 writer batch (4 frames
at the current ROI), calls ``fsync`` every ``fsync_every_bytes`` and logs MB/s
per interval. Windows first absorbs writes in RAM, so the early intervals look
fast; once the cache is full the rate drops to what the disk sustains. The
default size, 2 x installed RAM, makes that knee visible. Sustained speed is
the rate over the last half of the run (bytes / time, fsync included).

Only the test's own scratch file is touched: it is created exclusively (never
an existing file) and deleted when the test ends, also on stop or error. No
camera or motor is used. MB = 10^6 bytes throughout, like the camera data
rates (~298 MB/s at 2560 px full width, free-running Global Shutter).

The report (one JSON file, ``disk_speed_<time>.json`` in
``<data root>/disk_speed_tests``) compares the sustained speed with the camera
data rate of the current window: triggered at 1000 Hz and 500 Hz (every pulse
caught) and free-running at the datasheet row rate. 1.5x margin is required.
"""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

import numpy as np

from hhg_control.safe_io import filesystem_path

from .report_json import write_report
from .roi_speed import DATASHEET_ROWS_PER_S, PULSE_RATES_HZ

DISK_TEST_FOLDER = "disk_speed_tests"
SCRATCH_PREFIX = "disk_speed_scratch_"
REPORT_PREFIX = "disk_speed_"
DEFAULT_FSYNC_EVERY_BYTES = 512 * 2**20
WRITER_BATCH_FRAMES = 4  # frames per HDF5 writer batch in CameraScanManager.execute_scan
MIN_CHUNK_BYTES = 64 * 2**10
MAX_CHUNK_BYTES = 64 * 2**20
REQUIRED_MARGIN = 1.5
MB = 1e6


class DiskSpeedRefused(ValueError):
    """The disk test cannot start (for example not enough free space); nothing was written."""


def installed_physical_memory_bytes() -> int:
    """Installed physical RAM in bytes (Windows memory-status API, ``sysconf`` elsewhere)."""
    if os.name == "nt":
        class MemoryStatus(ctypes.Structure):
            _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong),
                        *[(name, ctypes.c_ulonglong) for name in
                          ("total_phys", "avail_phys", "total_page", "avail_page",
                           "total_virtual", "avail_virtual", "avail_extended")]]
        status = MemoryStatus()
        status.length = ctypes.sizeof(status)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            raise OSError("Could not read installed physical memory.")
        return int(status.total_phys)
    return int(os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE"))


def disk_test_folder(root: Path | str) -> Path:
    """Folder for disk-test reports and the scratch file: ``<root>/disk_speed_tests``."""
    return Path(root) / DISK_TEST_FOLDER


def drive_of(path: Path | str) -> str:
    """Drive (or UNC share) a path is on, e.g. ``D:\\``; used to match reports to a data folder."""
    return Path(os.path.abspath(path)).anchor.upper()


def writer_chunk_bytes(roi: tuple[int, int, int, int]) -> int:
    """Bytes of one HDF5 writer batch (4 uint16 frames) at ``roi``, kept within 64 KiB–64 MiB."""
    frame = (roi[2] - roi[0]) * (roi[3] - roi[1]) * 2
    return int(min(MAX_CHUNK_BYTES, max(MIN_CHUNK_BYTES, WRITER_BATCH_FRAMES * frame)))


def camera_data_rates(roi: tuple[int, int, int, int]) -> list[dict]:
    """Camera data rates (MB/s) for the ROI: triggered at each pulse rate, and free-running."""
    width, rows = roi[2] - roi[0], roi[3] - roi[1]
    frame = width * rows * 2
    cases = [(f"triggered {rate:g} Hz, every pulse", rate) for rate in sorted(PULSE_RATES_HZ, reverse=True)]
    cases.append(("free-running, datasheet row rate", DATASHEET_ROWS_PER_S / rows))
    return [{"mode": label, "frames_per_s": fps, "width_px": width, "rows": rows,
             "data_mb_s": frame * fps / MB} for label, fps in cases]


def default_test_bytes(folder: Path | str, *, ram_bytes: int | None = None) -> dict:
    """Default size: 2 x installed RAM, capped at free space minus a safety margin.

    The margin is the larger of 10 GiB and 5 % of the drive. Returns the size
    and the numbers it came from, for the confirmation dialog.
    """
    folder = Path(folder)
    probe = folder if folder.exists() else next((p for p in folder.parents if p.exists()), folder)
    usage = shutil.disk_usage(filesystem_path(probe))
    ram = installed_physical_memory_bytes() if ram_bytes is None else int(ram_bytes)
    margin = max(10 * 2**30, int(0.05 * usage.total))
    wanted = 2 * ram
    allowed = max(0, usage.free - margin)
    return {"total_bytes": int(min(wanted, allowed)), "wanted_bytes": int(wanted), "ram_bytes": ram,
            "free_bytes": int(usage.free), "margin_bytes": int(margin), "capped": allowed < wanted}


def _summary(samples: list[dict], written: int, elapsed: float) -> dict:
    """Average, sustained (last half) and peak interval rates; knee = start of the sustained regime."""
    half = written / 2
    tail = [s for s in samples if s["start_bytes"] >= half] or samples[-1:]
    tail_bytes = sum(s["bytes"] for s in tail)
    tail_s = sum(s["seconds"] for s in tail)
    sustained = tail_bytes / tail_s / MB if tail_s > 0 else float("nan")
    knee = None
    for index, sample in enumerate(samples):
        if all(later["mb_s"] <= 1.25 * sustained for later in samples[index:]):
            knee = sample["start_bytes"] / 2**30
            break
    return {"bytes_written": written, "duration_s": elapsed,
            "average_mb_s": written / elapsed / MB if elapsed > 0 else float("nan"),
            "sustained_mb_s": sustained, "sustained_window": "last half of the bytes written (fsync included)",
            "peak_interval_mb_s": max((s["mb_s"] for s in samples if s["mb_s"] == s["mb_s"]), default=float("nan")),
            "cache_knee_gib": knee}


def run_disk_speed_test(
    root: Path | str,
    total_bytes: int,
    *,
    roi: tuple[int, int, int, int],
    chunk_bytes: int | None = None,
    fsync_every_bytes: int = DEFAULT_FSYNC_EVERY_BYTES,
    abort_check: Optional[Callable[[], bool]] = None,
    progress: Optional[Callable[[str], None]] = None,
) -> dict:
    """Measure sustained write speed in ``<root>/disk_speed_tests``; return the report.

    ``total_bytes`` is the scratch-file size; ``roi`` (x0, y0, x1, y1) sets
    the chunk size and the camera data rates compared against. Raises
    DiskSpeedRefused before writing if the size does not fit with 1 GiB to
    spare. A stop or a write error still writes the report (``state``
    "stopped"/"error") and deletes the scratch file; the report records
    whether deletion succeeded.
    """
    if total_bytes < 1 or fsync_every_bytes < 1:
        raise DiskSpeedRefused("The test size and fsync interval must be positive.")
    abort = abort_check or (lambda: False)
    say = progress or (lambda _text: None)
    folder = disk_test_folder(root)
    filesystem_path(folder).mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(filesystem_path(folder)).free
    if total_bytes + 2**30 > free:
        raise DiskSpeedRefused(f"The test needs {total_bytes / 2**30:.1f} GiB plus 1 GiB spare; only "
                               f"{free / 2**30:.1f} GiB is free on {drive_of(folder)}.")
    chunk = int(chunk_bytes or writer_chunk_bytes(roi))
    stamp = datetime.now()
    scratch = folder / f"{SCRATCH_PREFIX}{stamp:%Y%m%d_%H%M%S}_{os.getpid()}.tmp"
    buffer = memoryview(np.random.default_rng().bytes(chunk))  # incompressible data
    samples: list[dict] = []
    state, error = "complete", None
    written = 0
    elapsed = 0.0
    created = deleted = False
    delete_error = None
    descriptor = None
    try:
        descriptor = os.open(filesystem_path(scratch), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0))
        created = True
        started = time.perf_counter()
        interval_start, interval_bytes_start = started, 0
        while written < total_bytes:
            if abort():
                state = "stopped"
                break
            view = buffer[:min(chunk, total_bytes - written)]
            while view:
                view = view[os.write(descriptor, view):]
            written += min(chunk, total_bytes - written)
            if written - interval_bytes_start >= fsync_every_bytes or written == total_bytes:
                sync_started = time.perf_counter()
                os.fsync(descriptor)
                now = time.perf_counter()
                seconds = now - interval_start
                samples.append({"index": len(samples), "start_bytes": interval_bytes_start, "end_bytes": written,
                                "bytes": written - interval_bytes_start, "t_end_s": now - started,
                                "seconds": seconds, "fsync_s": now - sync_started,
                                "mb_s": (written - interval_bytes_start) / seconds / MB if seconds > 0 else float("nan")})
                say(f"Disk test: {written / 2**30:.1f} of {total_bytes / 2**30:.1f} GiB, "
                    f"{samples[-1]['mb_s'] or 0:.0f} MB/s in the last interval")
                interval_start, interval_bytes_start = now, written
        elapsed = time.perf_counter() - started
    except Exception as exc:
        state, error = "error", f"{type(exc).__name__}: {exc}"
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError as exc:
                delete_error = f"close failed: {exc}"
        if created:  # delete only the file this test created
            try:
                os.remove(filesystem_path(scratch))
                deleted = True
            except OSError as exc:
                delete_error = f"{type(exc).__name__}: {exc}"
    summary = _summary(samples, written, elapsed) if samples else {
        "bytes_written": written, "duration_s": elapsed, "average_mb_s": None, "sustained_mb_s": None,
        "sustained_window": "", "peak_interval_mb_s": None, "cache_knee_gib": None}
    sustained = summary["sustained_mb_s"]
    comparisons = []
    for case in camera_data_rates(roi):
        margin = sustained / case["data_mb_s"] if sustained and case["data_mb_s"] > 0 else None
        comparisons.append({**case, "margin": margin,
                            "meets_required_margin": bool(margin is not None and margin >= REQUIRED_MARGIN)})
    report = {
        "test": "disk_speed", "report_version": 1, "state": state, "error": error,
        "written": datetime.now().isoformat(timespec="seconds"),
        "settings": {"folder": str(folder), "drive": drive_of(folder), "planned_bytes": int(total_bytes),
                     "chunk_bytes": chunk, "fsync_every_bytes": int(fsync_every_bytes), "roi": list(roi),
                     "installed_ram_bytes": _ram_or_none(), "required_margin": REQUIRED_MARGIN,
                     "scratch_file": str(scratch)},
        "summary": {**summary, "scratch_deleted": deleted or not created, "scratch_delete_error": delete_error},
        "camera_comparison": comparisons,
        "samples": samples,
    }
    report["report_file"] = str(write_report(folder / f"{REPORT_PREFIX}{stamp:%Y%m%d_%H%M%S}.json", report))
    return report


def _ram_or_none() -> int | None:
    try:
        return installed_physical_memory_bytes()
    except (OSError, ValueError, AttributeError):
        return None


def latest_disk_report(root: Path | str, *, drive: str | None = None) -> dict | None:
    """Newest finished disk-test report under ``<root>/disk_speed_tests`` (optionally on ``drive``).

    Only reports with state "complete" and a sustained speed count. Returns the
    decoded report with ``report_file`` set, or None.
    """
    folder = disk_test_folder(root)
    if not filesystem_path(folder).exists():
        return None
    for path in sorted(folder.glob(f"{REPORT_PREFIX}*.json"), reverse=True):
        try:
            report = json.loads(filesystem_path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if report.get("test") != "disk_speed" or report.get("state") != "complete":
            continue
        if not (report.get("summary") or {}).get("sustained_mb_s"):
            continue
        if drive is not None and report.get("settings", {}).get("drive", "").upper() != drive.upper():
            continue
        report["report_file"] = str(path)
        return report
    return None


def format_disk_report(report: dict) -> str:
    """Short result text for the dialog and log."""
    summary = report["summary"]
    if report["state"] == "error":
        head = f"Disk test failed: {report['error']}"
    else:
        sustained = summary.get("sustained_mb_s")
        head = (f"Disk test {report['state']}: sustained {sustained:.0f} MB/s" if sustained else
                f"Disk test {report['state']}: too little data for a sustained figure")
        if summary.get("average_mb_s"):
            head += (f" (average {summary['average_mb_s']:.0f}, peak {summary['peak_interval_mb_s']:.0f} MB/s, "
                     f"{summary['bytes_written'] / 2**30:.1f} GiB)")
    lines = [head]
    for case in report.get("camera_comparison", []):
        if case["margin"] is not None:
            verdict = "OK" if case["meets_required_margin"] else "NOT ENOUGH"
            lines.append(f"  {case['mode']}: {case['data_mb_s']:.0f} MB/s -> margin {case['margin']:.2f}x ({verdict})")
    if not summary.get("scratch_deleted"):
        lines.append(f"Scratch file NOT deleted: {report['settings']['scratch_file']} "
                     f"({summary.get('scratch_delete_error')})")
    lines.append(f"Report: {report.get('report_file')}")
    return "\n".join(lines)
