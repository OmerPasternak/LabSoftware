"""Where the TC motor stood in every recording, for the parity report and ``results.json``.

New software: a recording that moved the motor has the motor's own readback in
its ``.h5`` files. One that did not move it has the position in the first
step's ``.verification.json`` (files since 2026-12-29). LabVIEW's files do not
say where the motor stood, so there is nothing to compare automatically: the
report shows the new software's position for comparison with LabVIEW's panel.

Positions in mm. Nothing here changes a verdict.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Sequence

from hhg_control.camera.analysis.hdf5_io import get_scan_metadata
from hhg_control.safe_io import filesystem_path

from .software_parity import LABVIEW, SOFTWARE_NAMES, BlockSummary

LABVIEW_NOTE = "not in LabVIEW's files"


def _number(value: Any) -> float | None:
    """A finite position in mm, or None."""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _from_status_file(path: Path) -> dict[str, Any]:
    """The motor entry of a step file's ``.verification.json``, or {} without one."""
    try:
        text = filesystem_path(path.with_suffix(".verification.json")).read_text(encoding="utf-8")
        motor = json.loads(text)["parameters"]["motor"]
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    return motor if isinstance(motor, dict) else {}


def _new_position(files: Sequence[str]) -> dict[str, Any]:
    """Motor position of one new-software recording, from its files in step order."""
    readbacks = [_number(get_scan_metadata(path).get("motor_position_before_acquisition_mm")) for path in files]
    known = [value for value in readbacks if value is not None]
    if known:
        return {"position_mm": known[0], "last_position_mm": known[-1], "moved_by_program": True,
                "from": "the motor's readback in the .h5 file"}
    motor = _from_status_file(Path(files[0])) if files else {}
    position = _number(motor.get("position_mm"))
    if position is not None:
        return {"position_mm": position, "last_position_mm": position, "moved_by_program": False,
                "from": "the first .verification.json"}
    return {"position_mm": None, "last_position_mm": None, "moved_by_program": False,
            "from": str(motor.get("note") or "not saved: this recording did not move the motor")}


def motor_positions(summaries: Sequence[BlockSummary]) -> list[dict[str, Any]]:
    """One entry per recording; ``position_mm`` is None where it is not known."""
    result = []
    for summary in summaries:
        block = summary.block
        found = ({"position_mm": None, "last_position_mm": None, "moved_by_program": None, "from": LABVIEW_NOTE}
                 if block.software == LABVIEW else _new_position(summary.files))
        result.append({"recording": block.path.name, "program": SOFTWARE_NAMES[block.software],
                       "kind": block.kind, "order": block.order, **found})
    return result


def motor_lines(positions: Sequence[dict[str, Any]]) -> list[str]:
    """The report's "Motor position" section (Markdown)."""
    lines = ["## Motor position", "",
             "LabVIEW does not save it. Compare it with **Current TCS position** on LabVIEW's panel: "
             "harmonics recorded at different positions can differ.", "",
             "| Program | Recording | TC motor (mm) | Moved by the program | From |",
             "| --- | --- | --- | --- | --- |"]
    for item in positions:
        first, last = item["position_mm"], item["last_position_mm"]
        shown = "-" if first is None else f"{first:.4f}" if abs(last - first) < 5e-5 else f"{first:.4f} to {last:.4f}"
        moved = {True: "yes", False: "no", None: "-"}[item["moved_by_program"]]
        lines.append(f"| {item['program']} | {item['recording'].replace('|', '/')} | {shown} | {moved} | "
                     f"{item['from'].replace('|', '/')} |")
    return lines + [""]
