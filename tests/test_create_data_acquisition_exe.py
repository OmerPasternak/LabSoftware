"""scripts/create_data_acquisition_exe.py: copy only the windowless camera and analysis launchers."""
import importlib.util
from pathlib import Path
import struct

import pytest

from hhg_control.project_paths import project_root

SCRIPT = project_root() / "scripts" / "create_data_acquisition_exe.py"
spec = importlib.util.spec_from_file_location("create_data_acquisition_exe", SCRIPT)
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)


def fake_exe(subsystem: int) -> bytes:
    """Smallest byte layout exe_subsystem reads: DOS header pointer, PE signature, subsystem."""
    data = bytearray(0x200)
    struct.pack_into("<I", data, 0x3C, 0x80)
    data[0x80:0x84] = b"PE\0\0"
    struct.pack_into("<H", data, 0x80 + 24 + 68, subsystem)
    return bytes(data)


def checkout(tmp_path: Path, subsystem: int | None, launchers=("hhg-camera.exe",)) -> Path:
    scripts = tmp_path / ".venv" / "Scripts"
    scripts.mkdir(parents=True)
    if subsystem is not None:
        for name in launchers:
            (scripts / name).write_bytes(fake_exe(subsystem))
    return tmp_path


def test_data_analysis_copies_the_analysis_launcher(tmp_path):
    root = checkout(tmp_path, subsystem=2, launchers=("hhg-analysis.exe",))
    target = tool.create(root, "Data Analysis.exe")
    assert target == root / "Data Analysis.exe"
    assert target.read_bytes() == (root / ".venv/Scripts/hhg-analysis.exe").read_bytes()


def test_main_makes_both_programs(tmp_path):
    root = checkout(tmp_path, subsystem=2, launchers=("hhg-camera.exe", "hhg-analysis.exe"))
    assert tool.main(root) == 0
    assert (root / "Data acquisition.exe").read_bytes() == fake_exe(2)
    assert (root / "Data Analysis.exe").read_bytes() == fake_exe(2)


def test_main_reports_a_missing_launcher_and_still_makes_the_other(tmp_path, capsys):
    root = checkout(tmp_path, subsystem=2, launchers=("hhg-camera.exe",))
    assert tool.main(root) == 1
    assert (root / "Data acquisition.exe").is_file()
    assert not (root / "Data Analysis.exe").exists()
    assert "hhg-analysis.exe does not exist" in capsys.readouterr().err


def test_copies_the_windowless_launcher(tmp_path):
    root = checkout(tmp_path, subsystem=2)
    target = tool.create(root)
    assert target == root / "Data acquisition.exe"
    assert target.read_bytes() == (root / ".venv/Scripts/hhg-camera.exe").read_bytes()


def test_refuses_the_old_console_launcher(tmp_path):
    root = checkout(tmp_path, subsystem=3)
    with pytest.raises(RuntimeError, match="still the console version"):
        tool.create(root)
    assert not (root / "Data acquisition.exe").exists()


def test_explains_a_missing_install(tmp_path):
    root = checkout(tmp_path, subsystem=None)
    with pytest.raises(RuntimeError, match="pip install -e"):
        tool.create(root)


def test_replaces_an_older_copy(tmp_path):
    root = checkout(tmp_path, subsystem=2)
    (root / "Data acquisition.exe").write_bytes(b"old")
    tool.create(root)
    assert (root / "Data acquisition.exe").read_bytes() == fake_exe(2)


def test_rejects_a_file_that_is_not_a_program(tmp_path):
    path = tmp_path / "x.exe"
    path.write_bytes(bytes(0x200))
    with pytest.raises(ValueError, match="not a Windows program"):
        tool.exe_subsystem(path)


def test_generated_exe_is_never_committed():
    ignored = (project_root() / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "/Data acquisition.exe" in ignored
    assert "/Data Analysis.exe" in ignored
