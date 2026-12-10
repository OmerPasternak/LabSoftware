"""Strict-JSON conversion for per-frame camera metadata (MATLAB ``jsondecode`` safe).

Python's ``json.dumps`` writes ``NaN``/``Infinity`` for non-finite floats, which
is not JSON and which MATLAB rejects. These helpers never alter pixel data; they
only change how metadata values are represented as text.

Mapping (``to_strict_json``):
    dict -> object (keys via ``str``); list/tuple/set -> array;
    numpy scalar -> Python int/float/bool; numpy array -> nested list;
    bytes/bytearray -> lowercase hex string; datetime/date/time -> ISO 8601 string;
    Path -> str; NaN/+-Infinity -> null; int/float/bool/str/None unchanged;
    anything else -> ``repr(value)`` string (nothing is dropped).
"""

from __future__ import annotations

import datetime as _dt
import json
import math
from pathlib import PurePath
from typing import Any

import numpy as np


def to_strict_json(value: Any) -> Any:
    """Return a copy of ``value`` made only of strict-JSON types (see module doc)."""
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, np.generic):
        return to_strict_json(value.item())
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, np.ndarray):
        return to_strict_json(value.tolist())
    if isinstance(value, dict):
        return {str(key): to_strict_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [to_strict_json(item) for item in value]
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex()
    if isinstance(value, (_dt.datetime, _dt.date, _dt.time)):
        return value.isoformat()
    if isinstance(value, PurePath):
        return str(value)
    return repr(value)


def strict_dumps(value: Any, **kwargs: Any) -> str:
    """``json.dumps`` of ``to_strict_json(value)``; never emits NaN or Infinity."""
    return json.dumps(to_strict_json(value), allow_nan=False, **kwargs)
