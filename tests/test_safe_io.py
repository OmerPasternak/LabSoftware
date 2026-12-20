"""Long-path handling used by every data write (``hhg_control.safe_io``)."""

import os
from pathlib import Path

import pytest

from hhg_control.safe_io import filesystem_path


@pytest.mark.skipif(os.name != "nt", reason="Windows path syntax")
def test_windows_filesystem_paths_support_unc_and_existing_prefixes(tmp_path):
    absolute = filesystem_path(tmp_path / ".." / tmp_path.name / "manifest.json")
    assert str(absolute).startswith("\\\\?\\")
    assert ".." not in absolute.parts
    assert filesystem_path(absolute) == absolute
    assert str(filesystem_path(Path(r"\\server\share\manifest.json"))) == r"\\?\UNC\server\share\manifest.json"
