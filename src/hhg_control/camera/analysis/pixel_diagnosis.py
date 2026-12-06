"""Diagnose why a saved scan step failed pixel verification. Read-only.

Use it from the camera window (Tests, "Saved data" tab), or on the lab PC::

    python -m scripts.diagnose_pixel_mismatch PATH [PATH ...] [--report diagnosis.json]

PATH is a step ``.h5`` file, or a folder that is searched (recursively) for
steps whose ``.verification.json`` says FAILED. Each step needs its
``.pixels.sha256.jsonl`` source fingerprints (written beside it during
acquisition). Nothing in the data folder is modified; ``--report`` writes a
JSON summary wherever you point it.

What it does for every step:

1. Re-hashes every fingerprinted block and lists the blocks that differ.
2. Reads each differing block a second time from a fresh file handle. A
   different hash on the second read means reads are not stable (disk,
   cable or RAM read path).
3. For each frame of a differing block, it checks whether:
   * the frame is an exact copy of another frame in the file (DUPLICATE_FRAMES:
     something wrote another camera frame into that memory, a software race);
   * whole rows equal the same rows of exactly one neighbouring frame
     (TORN_ROWS: a partial overwrite, also a software/buffer race);
   * isolated pixels lie outside the whole range the same pixel shows in the
     neighbouring frames, and one flipped bit would bring them back inside
     (BIT_FLIP candidates). Using the neighbours' range rather than their
     average keeps free-running data, where frames with and without a laser
     pulse alternate, from raising false alarms. If flipping those bits
     back reproduces the original fingerprint, the cause is proven
     (BIT_FLIPS_CONFIRMED: a RAM or storage hardware fault).
4. Gives one verdict per step and the next action.

Verdicts: READ_UNSTABLE, MATCHES_SOURCE (the file is fine now; the original
check read it wrongly), BIT_FLIPS_CONFIRMED, DUPLICATE_FRAMES, TORN_ROWS,
BIT_FLIPS_LIKELY, UNEXPLAINED.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

import h5py
import numpy as np

NEIGHBOURS = 8          # frames on each side compared for copies, torn rows and the reference
MAX_FLIP_FIXES = 4096   # bit-flip candidates tried when testing the confirmation hypothesis

ADVICE = {
    "READ_UNSTABLE": "Reads of the same bytes disagree. Test the drive (chkdsk / vendor tool) and the RAM "
                     "(Windows Memory Diagnostic or MemTest86); move data to another drive and repeat.",
    "MATCHES_SOURCE": "The saved file now matches the camera's fingerprints: the data are fine and the original "
                      "check read them wrongly (a transient read error). Watch for repeats; test the drive if it recurs.",
    "BIT_FLIPS_CONFIRMED": "Flipping the listed bits back reproduces the camera's fingerprint: single-bit hardware "
                           "errors in RAM or storage. Run a memory test (MemTest86) and a drive test; the software "
                           "path is not at fault.",
    "DUPLICATE_FRAMES": "Saved frames are exact copies of other frames: another frame's pixels were written into "
                        "this batch's memory after it was fingerprinted. This is a software buffer race; send this "
                        "report so the acquisition code can be fixed.",
    "TORN_ROWS": "Some rows were copied from a neighbouring frame: a partial overwrite of the batch in memory. "
                 "This is a software buffer race; send this report so the acquisition code can be fixed.",
    "BIT_FLIPS_LIKELY": "Isolated pixels look like single flipped bits, but flipping them back did not reproduce "
                        "the fingerprint exactly. Hardware is the most likely cause; run memory and drive tests.",
    "UNEXPLAINED": "No known pattern. Send this report together with the step file and its .pixels.sha256.jsonl.",
}


def find_steps(path: Path) -> list[Path]:
    """Return step files: the given .h5, or every step in a folder whose verification FAILED."""
    if path.is_file() and path.suffix.lower() == ".h5":
        return [path]
    if path.is_dir():
        steps = []
        for sidecar in sorted(path.rglob("*.verification.json")):
            try:
                status = json.loads(sidecar.read_text(encoding="utf-8")).get("status")
            except (OSError, ValueError):
                continue
            step = sidecar.with_name(sidecar.name[: -len(".verification.json")] + ".h5")
            if status == "FAILED" and step.is_file():
                steps.append(step)
        return steps
    raise FileNotFoundError(f"Not a step .h5 file or a folder: {path}")


def read_manifest(step: Path) -> tuple[dict, list[dict]]:
    manifest = step.with_suffix(".pixels.sha256.jsonl")
    if not manifest.is_file():
        raise FileNotFoundError(f"Source fingerprints not found: {manifest}")
    with manifest.open(encoding="utf-8") as handle:
        header = json.loads(next(handle))
        blocks = [json.loads(line) for line in handle if line.strip()]
    return header, blocks


def _block_hash(pixels: np.ndarray) -> str:
    return hashlib.sha256(memoryview(np.ascontiguousarray(pixels, dtype="<u2")).cast("B")).hexdigest()


def read_block(step: Path, start: int, stop: int) -> np.ndarray:
    """Read frames [start, stop) through a fresh file handle (no shared cache object)."""
    with h5py.File(step, "r") as h5:
        return np.asarray(h5["images"][start:stop], dtype="<u2")


def _frame_hashes(images, chunk: int) -> list[str]:
    hashes = []
    for start in range(0, len(images), chunk):
        stack = np.asarray(images[start:start + chunk], dtype="<u2")
        hashes += [hashlib.sha256(frame.tobytes()).hexdigest() for frame in stack]
    return hashes


def _bit_flip_fix(value: int, low: float, high: float) -> int | None:
    """Return the bit whose flip brings ``value`` inside [low, high], if exactly one does."""
    hits = [bit for bit in range(16) if low <= float(value ^ (1 << bit)) <= high]
    return hits[0] if len(hits) == 1 else None


def analyze_frame(index: int, frame: np.ndarray, neighbours: dict[int, np.ndarray]) -> dict[str, Any]:
    """Compare one suspect frame with nearby good frames: torn rows and bit-flip candidates.

    The reference for each pixel is the range (min to max) of the same pixel in
    the neighbouring frames, not their median. In free-running mode the frames
    are not synchronised to the laser: with a short exposure some frames hold a
    pulse and some do not, so a pixel legitimately jumps between a dark and a
    bright level. Only values outside the whole neighbour range, by more than
    the margin below, are suspects; a candidate needs exactly one flipped bit
    (bit 8 or higher, >= 256 ADU) that puts it back inside that range.
    """
    result: dict[str, Any] = {"frame": index, "torn_rows": [], "bit_flip_candidates": []}
    if not neighbours:
        return result
    for row in range(frame.shape[0]):
        matches = [j for j, other in neighbours.items() if np.array_equal(frame[row], other[row])]
        if len(matches) == 1:  # equal to exactly one other frame: copied, not a constant row
            result["torn_rows"].append({"row": row, "copied_from_frame": matches[0]})
    stack = np.stack(list(neighbours.values())).astype(np.float64)
    low, high = stack.min(axis=0), stack.max(axis=0)
    spread = high - low
    # Dark-noise scale from the quietest half of the pixels (robust to bright, flickering signal).
    noise = max(1.0, float(np.median(spread[spread <= np.median(spread)])) / 4)
    margin = np.maximum(256.0, 8 * noise + 0.25 * spread)
    value = frame.astype(np.float64)
    suspects = np.nonzero((value > high + margin) | (value < low - margin))
    for y, x in zip(*suspects):
        tolerance = 4 * noise + 0.1 * spread[y, x]
        bit = _bit_flip_fix(int(frame[y, x]), low[y, x] - tolerance, high[y, x] + tolerance)
        if bit is not None and bit >= 8:
            result["bit_flip_candidates"].append({
                "y": int(y), "x": int(x), "saved": int(frame[y, x]), "bit": bit,
                "neighbour_range": [int(low[y, x]), int(high[y, x])]})
    result["suspect_pixels"] = int(len(suspects[0]))
    return result


def confirm_bit_flips(block: np.ndarray, candidates: list[tuple[int, int, int, int]], source_sha256: str):
    """Return the candidate flips whose reversal reproduces the source fingerprint exactly, or None.

    Natural signal fluctuations can create false candidates, so this tries all
    of them, then every subset of whole frames, then each candidate alone.
    Only an exact SHA-256 match counts as proof.
    """
    if not candidates:
        return None

    def reproduces(subset) -> bool:
        fixed = block.copy()
        for offset, y, x, bit in subset:
            fixed[offset, y, x] ^= np.uint16(1 << bit)
        return _block_hash(fixed) == source_sha256

    candidates = candidates[:MAX_FLIP_FIXES]
    if reproduces(candidates):
        return candidates
    frames = sorted({c[0] for c in candidates})
    if len(frames) <= 8:
        for mask in range(1, 2 ** len(frames)):
            chosen = {frames[i] for i in range(len(frames)) if mask >> i & 1}
            subset = [c for c in candidates if c[0] in chosen]
            if len(subset) < len(candidates) and reproduces(subset):
                return subset
    for candidate in candidates[:512]:
        if reproduces([candidate]):
            return [candidate]
    return None


def diagnose_step(step: Path) -> dict[str, Any]:
    """Return the per-step diagnosis (see the module docstring)."""
    header, blocks = read_manifest(step)
    sidecar = step.with_suffix(".verification.json")
    report: dict[str, Any] = {"file": str(step), "verification_sidecar": None, "mismatched_blocks": []}
    if sidecar.is_file():
        try:
            record = json.loads(sidecar.read_text(encoding="utf-8"))
            report["verification_sidecar"] = {"status": record.get("status"),
                                              "error_tail": str(record.get("error", ""))[-300:]}
        except (OSError, ValueError):
            report["verification_sidecar"] = {"status": "unreadable"}
    with h5py.File(step, "r") as h5:
        images = h5["images"]
        report["attributes"] = {key: (h5.attrs[key].tolist() if hasattr(h5.attrs[key], "tolist") else h5.attrs[key])
                                for key in ("complete", "frames_written", "roi_bounds", "storage_compression",
                                            "camera_yields_owned_batches", "writer_queue_capacity_frames",
                                            "trigger_mode", "exposure_time_s") if key in h5.attrs}
        report["frames"] = int(images.shape[0])
        if list(images.shape) != header["shape"]:
            report["verdict"] = "UNEXPLAINED"
            report["note"] = f"Saved shape {list(images.shape)} differs from source {header['shape']}."
            report["advice"] = ADVICE["UNEXPLAINED"]
            return report
        frame_bytes = int(np.prod(images.shape[1:])) * 2
        chunk = max(1, (64 * 2**20) // frame_bytes)
        bad = []
        for block in blocks:
            start, stop = block["start"], block["start"] + block["frames"]
            if _block_hash(images[start:stop]) != block["sha256"]:
                bad.append(block)
        hashes = _frame_hashes(images, chunk) if bad else []
    if not bad:
        report["verdict"] = "MATCHES_SOURCE"
        report["advice"] = ADVICE["MATCHES_SOURCE"]
        return report

    frames_total = report["frames"]
    verdicts = []
    for block in bad:
        start, stop = block["start"], block["start"] + block["frames"]
        first_read = read_block(step, start, stop)
        second_read = read_block(step, start, stop)
        entry: dict[str, Any] = {"frames": [start, stop], "source_first_id": block.get("first_id"),
                                 "source_last_id": block.get("last_id"),
                                 "stable_reads": bool(np.array_equal(first_read, second_read)), "frame_checks": []}
        if not entry["stable_reads"]:
            verdicts.append("READ_UNSTABLE")
            report["mismatched_blocks"].append(entry)
            continue
        lo, hi = max(0, start - NEIGHBOURS), min(frames_total, stop + NEIGHBOURS)
        nearby = read_block(step, lo, hi)
        neighbours = {j: nearby[j - lo] for j in range(lo, hi) if not start <= j < stop}
        candidates: list[tuple[int, int, int, int]] = []  # (frame offset, y, x, bit)
        for offset in range(stop - start):
            index = start + offset
            check = analyze_frame(index, first_read[offset], neighbours)
            duplicates = [j for j, digest in enumerate(hashes) if j != index and digest == hashes[index]]
            check["exact_copy_of_frames"] = duplicates
            candidates += [(offset, c["y"], c["x"], c["bit"]) for c in check["bit_flip_candidates"]]
            check["torn_row_count"] = len(check["torn_rows"])
            check["torn_rows"] = check["torn_rows"][:20]
            check["bit_flip_candidate_count"] = len(check["bit_flip_candidates"])
            check["bit_flip_candidates"] = check["bit_flip_candidates"][:20]
            entry["frame_checks"].append(check)
        proven = confirm_bit_flips(first_read, candidates, block["sha256"])
        entry["flip_back_reproduces_source"] = proven is not None
        if proven is not None:
            entry["proven_flips"] = [{"frame": start + o, "y": y, "x": x, "bit": b} for o, y, x, b in proven]
        checks = entry["frame_checks"]
        if entry["flip_back_reproduces_source"]:
            verdicts.append("BIT_FLIPS_CONFIRMED")
        elif any(c["exact_copy_of_frames"] for c in checks):
            verdicts.append("DUPLICATE_FRAMES")
        elif any(c["torn_row_count"] for c in checks):
            verdicts.append("TORN_ROWS")
        elif any(c["bit_flip_candidate_count"] for c in checks):
            verdicts.append("BIT_FLIPS_LIKELY")
        else:
            verdicts.append("UNEXPLAINED")
        report["mismatched_blocks"].append(entry)
    priority = ["READ_UNSTABLE", "BIT_FLIPS_CONFIRMED", "DUPLICATE_FRAMES", "TORN_ROWS", "BIT_FLIPS_LIKELY",
                "UNEXPLAINED"]
    report["verdict"] = min(verdicts, key=priority.index)
    report["advice"] = ADVICE[report["verdict"]]
    return report


def format_report(report: dict[str, Any]) -> str:
    """Human-readable lines for one step's diagnosis."""
    lines = [report["file"]]
    mode = report.get("attributes", {}).get("trigger_mode")
    if mode:
        lines.append(f"  Recorded with trigger mode: {'free-running' if mode == 'auto sequence' else mode}")
    lines.append(f"  Verdict: {report['verdict']}")
    if report.get("error"):
        lines.append(f"  Could not finish: {report['error']}")
    for block in report["mismatched_blocks"]:
        lines.append(f"  Frames {block['frames'][0]}-{block['frames'][1] - 1}: stable reads {block['stable_reads']}, "
                     f"flip-back reproduces source {block.get('flip_back_reproduces_source')}")
        for check in block.get("frame_checks", []):
            lines.append(f"    frame {check['frame']}: copy of {check['exact_copy_of_frames'] or 'none'}, "
                         f"torn rows {check['torn_row_count']}, "
                         f"bit-flip candidates {check['bit_flip_candidate_count']}")
    lines.append(f"  Next: {report['advice']}")
    return "\n".join(lines)


def format_reports(reports: list[dict[str, Any]]) -> str:
    """Summary line plus every step's diagnosis (for the GUI's Saved data tab)."""
    if not reports:
        return "No steps with FAILED pixel verification were found in this folder."
    verdicts = sorted({r["verdict"] for r in reports})
    head = f"{len(reports)} failed step(s) checked; verdicts: {', '.join(verdicts)}"
    return "\n\n".join([head] + [format_report(r) for r in reports])


def _print(report: dict[str, Any]) -> None:
    print("\n" + format_report(report))


def diagnose_folder(path: Path | str) -> list[dict[str, Any]]:
    """Diagnose every FAILED step under ``path`` (or the one step file); errors become UNEXPLAINED."""
    reports = []
    for step in find_steps(Path(path)):
        try:
            reports.append(diagnose_step(step))
        except Exception as exc:
            reports.append({"file": str(step), "verdict": "UNEXPLAINED", "mismatched_blocks": [],
                            "error": f"{type(exc).__name__}: {exc}", "advice": ADVICE["UNEXPLAINED"]})
    return reports


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("paths", nargs="+", type=Path, help="step .h5 files or folders to search")
    parser.add_argument("--report", type=Path, help="write the full diagnosis as JSON to this path")
    args = parser.parse_args(argv)
    reports = [report for path in args.paths for report in diagnose_folder(path)]
    if not reports:
        print("No failed step files found.")
        return 1
    for report in reports:
        _print(report)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(reports, indent=2, default=str), encoding="utf-8")
        print(f"\nReport written to {args.report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
