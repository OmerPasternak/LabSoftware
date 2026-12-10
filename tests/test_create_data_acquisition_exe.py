"""scripts/create_data_acquisition_exe.py: copy only the windowless camera launcher."""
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


def checkout(tmp_path: Path, subsystem: int | None) -> Path:
    scripts = tmp_path / ".venv" / "Scripts"
    scripts.mkdir(parents=True)
    if subsystem is not None:
        (scripts / "hhg-camera.exe").write_bytes(fake_exe(subsystem))
    return tmp_path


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
