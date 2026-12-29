"""The parity report and results.json say where the TC motor stood."""

from __future__ import annotations

import json
from pathlib import Path

import h5py

from parity_check import software_parity as parity
from parity_check.software_parity_motor import LABVIEW_NOTE, motor_lines, motor_positions
from tests.parity_check.test_software_parity import _run, _session

PLAN = [("labview", "dark"), ("new", "dark")]


def _new_file(tmp_path: Path) -> Path:
    return tmp_path / "dark_02_new" / "step_0000.h5"


def _compared(tmp_path: Path) -> tuple[dict, str]:
    """results.json and report.md of the session in ``tmp_path``."""
    _run(tmp_path / "manifest.csv", tmp_path)
    report = tmp_path / "report"
    return (json.loads((report / "results.json").read_text(encoding="utf-8")),
            (report / "report.md").read_text(encoding="utf-8"))


def test_position_of_a_recording_that_moved_the_motor(tmp_path):
    _session(tmp_path, plan=PLAN)
    with h5py.File(_new_file(tmp_path), "r+") as h5:
        h5.attrs["motor_position_before_acquisition_mm"] = 26.70003
    stored, report = _compared(tmp_path)
    assert next(iter(stored)) == "motor_position"  # the first thing in the file
    labview, new = stored["motor_position"]
    assert labview["program"] == "LabVIEW" and labview["position_mm"] is None and labview["from"] == LABVIEW_NOTE
    assert new["position_mm"] == 26.70003 and new["moved_by_program"] is True
    assert "| New software | dark_02_new | 26.7000 | yes |" in report
    assert report.index("## Motor position") < report.index("## Raw look") < report.index("## Checks")


def test_position_of_a_recording_that_did_not_move_it_comes_from_the_json(tmp_path):
    _session(tmp_path, plan=PLAN)
    _new_file(tmp_path).with_suffix(".verification.json").write_text(json.dumps(
        {"status": "VERIFIED", "parameters": {"motor": {"position_mm": 30.0, "moved_by_program": False}}}),
        encoding="utf-8")
    stored, report = _compared(tmp_path)
    assert stored["motor_position"][1]["position_mm"] == 30.0
    assert stored["motor_position"][1]["moved_by_program"] is False
    assert "| New software | dark_02_new | 30.0000 | no |" in report


def test_unknown_position_is_said_and_changes_no_verdict(tmp_path):
    """Older recordings, a motor that was not connected, and unreadable status files."""
    _session(tmp_path, plan=PLAN)
    stored, report = _compared(tmp_path)
    assert stored["motor_position"][1]["position_mm"] is None
    assert "| New software | dark_02_new | - | no | not saved: this recording did not move the motor |" in report
    assert not any("motor" in check["check"].lower() for check in stored["checks"])
    status = _new_file(tmp_path).with_suffix(".verification.json")
    block = parity.Block(2, parity.NEW, parity.DARK, status.parent)
    summary = parity.summarize_block(block, parity.ParityOptions())
    for text, said in (('{"parameters": {"motor": {"position_mm": null, "note": "TC motor not connected"}}}',
                        "TC motor not connected"),
                       ('{"parameters": {"error": "x"}}', "not saved"), ("not json", "not saved")):
        status.write_text(text, encoding="utf-8")
        [found] = motor_positions([summary])
        assert found["position_mm"] is None and said in found["from"]


def test_a_scan_shows_its_first_and_last_position():
    lines = motor_lines([{"recording": "scan", "program": "New software", "position_mm": 26.7,
                          "last_position_mm": 26.799, "moved_by_program": True, "from": "file"}])
    assert "| New software | scan | 26.7000 to 26.7990 | yes | file |" in lines
