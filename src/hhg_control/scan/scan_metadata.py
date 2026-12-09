"""Operator-entered scan metadata: the LabVIEW "Scan metadata" box.

Free text typed before a measurement (gas cells, laser, MCP, slit, filter and
comments), with the same names as the LabVIEW front panel. It is saved twice:

* as root attributes ``meta_<key>`` (plus ``scan_metadata_version``) in every
  step ``.h5`` file. MATLAB: ``h5readatt(file, '/', 'meta_cell_1')``;
* as a plain-text ``scan_metadata.txt`` in the measurement folder, for a quick
  look in any text editor.

Values are stored as typed, except that outer whitespace is trimmed and line
endings become ``\\n``. No units are parsed or checked. This metadata never
touches ``/images`` or ``frame_metadata``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping

from hhg_control.safe_io import filesystem_path

SCAN_METADATA_VERSION = "1.0"
SIDECAR_NAME = "scan_metadata.txt"
ATTR_PREFIX = "meta_"


@dataclass(frozen=True)
class MetadataField:
    """One operator field: ``key`` names the attribute, ``label`` is the LabVIEW name."""

    key: str
    label: str
    multiline: bool = False

    @property
    def attribute(self) -> str:
        """Root attribute name in every step file, e.g. ``meta_cell_1``."""
        return ATTR_PREFIX + self.key


# LabVIEW order: left column top to bottom, then the right column.
SCAN_METADATA_FIELDS: tuple[MetadataField, ...] = (
    MetadataField("cell_1", "Cell 1"),
    MetadataField("cell_2_nozzle", "Cell 2 (nozzle)"),
    MetadataField("int_cell", "Int Cell"),
    MetadataField("laser_power", "Laser power"),
    MetadataField("laser_rep_rate", "Laser Rep rate"),
    MetadataField("mcp_voltage", "MCP voltage"),
    MetadataField("slit", "slit"),
    MetadataField("filter", "Filter"),
    MetadataField("comments", "Comments", multiline=True),
)
FIELD_KEYS: tuple[str, ...] = tuple(field.key for field in SCAN_METADATA_FIELDS)


def clean_scan_metadata(values: Mapping[str, str]) -> dict[str, str]:
    """Return every field, in LabVIEW order, as trimmed text ("" if missing).

    Raises ``ValueError`` for an unknown key or a NUL character (HDF5 strings
    cannot hold one) and ``TypeError`` for a value that is not text.
    """
    unknown = sorted(set(values) - set(FIELD_KEYS))
    if unknown:
        raise ValueError(f"Unknown scan metadata fields: {unknown}")
    cleaned: dict[str, str] = {}
    for key in FIELD_KEYS:
        text = values.get(key, "")
        if not isinstance(text, str):
            raise TypeError(f"Scan metadata field {key!r} must be text, not {type(text).__name__}.")
        text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
        if "\x00" in text:
            raise ValueError(f"Scan metadata field {key!r} contains a NUL character.")
        try:
            text.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError(f"Scan metadata field {key!r} cannot be saved as UTF-8 text.") from exc
        cleaned[key] = text
    return cleaned


def scan_metadata_attrs(values: Mapping[str, str]) -> dict[str, str]:
    """Root attributes for every step file: ``scan_metadata_version`` and ``meta_<key>``."""
    cleaned = clean_scan_metadata(values)
    attrs = {"scan_metadata_version": SCAN_METADATA_VERSION}
    attrs.update({ATTR_PREFIX + key: text for key, text in cleaned.items()})
    return attrs


def format_scan_metadata(values: Mapping[str, str], *, measurement: str = "", run_id: str = "",
                         written_utc: str | None = None) -> str:
    """Human-readable text for ``scan_metadata.txt`` (labels as in LabVIEW)."""
    cleaned = clean_scan_metadata(values)
    written_utc = written_utc or datetime.now(timezone.utc).isoformat(timespec="seconds")
    width = max(len(field.label) for field in SCAN_METADATA_FIELDS) + 3
    lines = [
        "Scan metadata",
        "The same values are stored as meta_* attributes in every .h5 step file of this folder.",
        "",
        f"{'Measurement:':<{width}}{measurement}",
        f"{'Run ID:':<{width}}{run_id}",
        f"{'Written (UTC):':<{width}}{written_utc}",
        f"{'Version:':<{width}}{SCAN_METADATA_VERSION}",
        "",
    ]
    for field in SCAN_METADATA_FIELDS:
        text = cleaned[field.key]
        if field.multiline:
            lines.append(f"{field.label}:")
            lines.extend(f"  {line}" for line in text.split("\n")) if text else lines.append("  ")
        else:
            lines.append(f"{field.label + ':':<{width}}{text}")
    return "\n".join(lines) + "\n"


def write_scan_metadata_sidecar(folder: Path | str, values: Mapping[str, str], *,
                                run_id: str = "") -> Path:
    """Write ``<folder>/scan_metadata.txt`` once, for a new measurement folder.

    The text is written to a temporary file and renamed, so a reader never sees
    half a file. An existing sidecar is never overwritten (``FileExistsError``):
    a continued measurement keeps the file written when it started.
    """
    folder = Path(folder)
    target = folder / SIDECAR_NAME
    if filesystem_path(target).exists():
        raise FileExistsError(f"{target} already exists; scan metadata is written once per measurement.")
    text = format_scan_metadata(values, measurement=folder.name, run_id=run_id)
    temporary = folder / (SIDECAR_NAME + ".partial")
    try:
        with open(filesystem_path(temporary), "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(filesystem_path(temporary), filesystem_path(target))
    finally:
        # Only a failed write leaves the temporary file behind.
        try:
            filesystem_path(temporary).unlink(missing_ok=True)
        except OSError:
            pass
    return target
