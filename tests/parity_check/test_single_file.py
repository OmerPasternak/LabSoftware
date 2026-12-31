"""The one zip with everything: exact copies, earlier reports, and never at the cost of the report itself."""

from __future__ import annotations

import json
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from parity_check import single_file
from parity_check import software_parity as parity
from parity_check import software_parity_parts as parts
from tests.parity_check.test_software_parity import _find, _run, _session
from tests.parity_check.test_software_parity_tc import STEP_MM, _new_scan

PLAN = [("labview", "dark"), ("new", "dark")]


@pytest.fixture(autouse=True)
def readings(tmp_path_factory, monkeypatch) -> Path:
    """An empty folder for the camera readings, so that this PC's real ones do not get into the tests."""
    folder = tmp_path_factory.mktemp("readings")
    monkeypatch.setattr(single_file, "FOLDER", folder)
    return folder


def _darks(tmp_path: Path) -> list:
    _session(tmp_path, plan=PLAN)
    return _find((tmp_path / "dark_01_labview", parity.LABVIEW), (tmp_path / "dark_02_new", parity.NEW))


def _report(folder: Path, **results) -> Path:
    """A small finished report folder."""
    (folder / "figures").mkdir(parents=True)
    (folder / "figures" / "a.png").write_bytes(b"png")
    (folder / "report.md").write_text(f"# {folder.name}", encoding="utf-8")
    if results:
        (folder / "results.json").write_text(json.dumps(results), encoding="utf-8")
    return folder


def _contents(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as archive:
        assert archive.testzip() is None
        names = archive.namelist()
        assert len(names) == len(set(names)) and names[0] == "START_HERE.md"
        return {name: archive.read(name) for name in names}


def test_a_report_gets_one_file_with_exact_copies_of_all_the_others(tmp_path, readings):
    recordings = _darks(tmp_path)
    status = tmp_path / "dark_02_new" / "step_0000.verification.json"
    status.write_text('{"parameters": {"camera": {"exposure_ms": 1.0}}}', encoding="utf-8")
    (readings / "camera_settings.txt").write_text("Exposure  1 ms\n", encoding="utf-8")
    said: list[str] = []
    results = parts.run_part("dark", recordings, log=said.append)
    folder = Path(results["output_dir"])
    target = folder / f"ALL_IN_ONE_{folder.name}.zip"
    assert said[-1] == f"Everything in this one file: {target}"
    others = {path.relative_to(folder).as_posix(): path.read_bytes()
              for path in folder.rglob("*") if path.is_file() and path != target}
    assert {"report.md", "report.html", "results.json", "raw_look.h5"} < set(others)
    assert any(name.startswith("figures/") for name in others)
    found = _contents(target)
    start = found.pop("START_HERE.md").decode("utf-8")
    assert found.pop(f"{folder.name}/recording_settings/02_{status.name}") == status.read_bytes()
    assert found.pop("camera_settings/camera_settings.txt") == (readings / "camera_settings.txt").read_bytes()
    assert found == {f"{folder.name}/{name}": data for name, data in others.items()}
    assert f"| `{folder.name}` | {results['overall']}" in start and "Exposure  1 ms" in start
    assert f"`{folder.name}/results.json`" in start


def test_nothing_else_changes(tmp_path, monkeypatch):
    """The same files as without the single file, and a result without new entries."""
    recordings = _darks(tmp_path)
    with_it = parts.run_part("dark", recordings, output_dir=tmp_path / "with", log=lambda *_: None)
    monkeypatch.setattr(parts, "add_single_file", lambda *_: None)
    without = parts.run_part("dark", recordings, output_dir=tmp_path / "without", log=lambda *_: None)
    assert set(with_it) == set(without)
    names = [{path.relative_to(tmp_path / side).as_posix() for path in (tmp_path / side).rglob("*")}
             for side in ("with", "without")]
    assert names[0] - names[1] == {"ALL_IN_ONE_with.zip"} and not names[1] - names[0]
    for name in ("results.json", "raw_look.h5"):
        assert (tmp_path / "with" / name).read_bytes() == (tmp_path / "without" / name).read_bytes()


def test_a_scan_recorded_downwards_still_gives_the_settings_of_its_first_step(tmp_path):
    """The report lists a scan's files by motor position; only the first step's status file has the settings."""
    scan = _new_scan(tmp_path / "scan", 3, step_mm=-STEP_MM)
    for path in scan.glob("*.h5"):
        path.with_suffix(".verification.json").write_text(path.stem, encoding="utf-8")
    results = parts.run_part("tc-scan", _find((scan, parity.NEW)), log=lambda *_: None)
    folder = Path(results["output_dir"])
    found = _contents(folder / f"ALL_IN_ONE_{folder.name}.zip")
    settings = {name: data for name, data in found.items() if "/recording_settings/" in name}
    assert settings == {f"{folder.name}/recording_settings/01_file_0000.verification.json": b"file_0000"}


def test_the_manifest_route_has_it_too(tmp_path):
    output = Path(_run(_session(tmp_path, plan=PLAN), tmp_path)["output_dir"])
    assert f"{output.name}/report.md" in _contents(output / f"ALL_IN_ONE_{output.name}.zip")


def test_earlier_reports_are_inside_newest_first(tmp_path):
    old = _report(tmp_path / "old", overall="PASS", scope="darks only", checks=[])
    (old / "ALL_IN_ONE_old.zip").write_bytes(b"not copied again")
    same_name = _report(tmp_path / "elsewhere" / "new", overall="PASS", checks=[])
    new = _report(tmp_path / "new", overall="DIFFERENT", checks=[
        {"check": "Hot pixels", "verdict": "DIFFERENT", "detail": "779 and 129"},
        {"check": "Image size", "verdict": "PASS", "detail": "the same"}])
    found = _contents(single_file.write_single_file(new, [tmp_path / "deleted", old, same_name]))
    start = found.pop("START_HERE.md").decode("utf-8")
    assert set(found) == {f"{folder}/{name}" for folder in ("new", "new_", "old")
                          for name in ("report.md", "results.json", "figures/a.png")}
    assert found["new_/report.md"] == (same_name / "report.md").read_bytes()
    assert start.index("| `new` | DIFFERENT |") < start.index("| `new_` | PASS |") < start.index("| `old` | PASS (darks only) |")
    assert "- **DIFFERENT** Hot pixels: 779 and 129" in start and "Image size" not in start
    assert f"no longer there: `{tmp_path / 'deleted'}`" in start


def test_a_problem_with_it_never_costs_the_report(tmp_path, monkeypatch):
    def full(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(single_file.zipfile.ZipFile, "write", full)
    said: list[str] = []
    results = parts.run_part("dark", _darks(tmp_path), log=said.append)
    folder = Path(results["output_dir"])
    assert results["overall"] and Path(results["report_html"]).is_file()
    assert "disk full" in said[-1] and "The report itself is complete" in said[-1]
    assert not list(folder.glob("ALL_IN_ONE_*"))  # nothing half-written


def test_it_never_overwrites(tmp_path):
    folder = _report(tmp_path / "report")
    first = single_file.write_single_file(folder)
    before = first.read_bytes()
    with pytest.raises(FileExistsError):
        single_file.write_single_file(folder)
    assert first.read_bytes() == before


def test_stop_pressed_while_it_is_written_keeps_the_finished_result(tmp_path):
    def stopped(_text):
        raise RuntimeError("Stop")

    assert single_file.add_single_file(_report(tmp_path / "report"), log=stopped).is_file()


def test_the_newest_file_of_a_window_holds_all_its_reports(qtbot, monkeypatch, tmp_path):
    from parity_check import window as module

    monkeypatch.setattr(module.ParityWindow, "show_report", lambda self, path: None)
    window = module.ParityWindow()
    qtbot.addWidget(window)
    recordings = _darks(tmp_path)
    folders = []
    for part in ("dark", "trigger"):
        box = window.boxes[part]
        for item in recordings:
            box.lists[item.software].add_paths([str(item.path)])
        window.start(part)
        qtbot.waitUntil(lambda: window.task is None, timeout=60_000)
        assert box.report is not None, window.txt_log.toPlainText()
        folders.append(box.report.parent)
    newest = folders[1] / f"ALL_IN_ONE_{folders[1].name}.zip"
    assert str(newest) in window.txt_log.toPlainText()  # the window shows where it is
    assert {f"{folder.name}/report.md" for folder in folders} <= set(_contents(newest))
    first = _contents(folders[0] / f"ALL_IN_ONE_{folders[0].name}.zip")
    assert not any(name.startswith(folders[1].name) for name in first)


def test_the_timing_check_starts_as_a_plain_script(tmp_path):
    """Double-clicked, only its own folder is on Python's path; it must still find single_file."""
    folder = Path(parity.__file__).parent
    code = f"import sys; sys.path[0] = {str(folder)!r}; import image_timing"
    done = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
