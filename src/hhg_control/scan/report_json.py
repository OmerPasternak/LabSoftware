"""Write test reports as one MATLAB-readable JSON file (``jsondecode``).

NaN and infinity are not valid JSON, so they become ``null`` (MATLAB: ``[]``).
Lists of dicts with identical keys decode to MATLAB struct arrays; callers
keep every row's keys the same. The file is written to a temporary name and
then renamed, so a reader never sees half a report. Existing reports are
never overwritten: a numbered name is used instead.
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Any

import numpy as np

from hhg_control.safe_io import filesystem_path, unique_output


def json_ready(value: Any) -> Any:
    """Return ``value`` with NaN/inf as None, NumPy scalars as Python, paths and tuples as JSON types."""
    if isinstance(value, dict):
        return {str(key): json_ready(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_ready(item) for item in value]
    if isinstance(value, np.ndarray):
        return json_ready(value.tolist())
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, Path):
        return str(value)
    return value


def write_report(path: Path | str, report: dict) -> Path:
    """Write ``report`` to ``path`` (or a numbered free name next to it); return the path used."""
    path = unique_output(Path(path))
    text = json.dumps(json_ready(report), indent=1, allow_nan=False, default=str)
    temporary = path.with_name(path.name + ".tmp")
    with filesystem_path(temporary).open("x", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(filesystem_path(temporary), filesystem_path(path))
    return path
