"""What did LabVIEW set in the camera? Reads it back: delay, exposure, trigger, ROI, noise filter.

LabVIEW's files do not hold the trigger delay, the exposure or the noise
filter. The camera keeps its settings while it stays switched on, so they can
be read after LabVIEW was closed:

1. Record with LabVIEW, then close LabVIEW. Leave the camera on and do not open the new software.
2. Double-click ``read_camera_settings.bat`` and answer 1 (LabVIEW).

The new software does not need this: the settings it recorded with are in its
``.h5`` files and in the report. Answer 2 reads what it left in the camera after
closing, which is something else (100 ms exposure, for example).

Whether these are really LabVIEW's settings shows in the ROI line: LabVIEW may
reset the camera when it closes. If the ROI is the one set in LabVIEW, so are
the delay and the exposure. If it is the whole sensor, the camera was reset.

This only asks the camera: it changes no setting, starts no recording and
moves nothing. It does not use ``pco.Camera``, because that resets the camera
to its defaults on opening. It cannot measure when the exposure really opens;
that needs an oscilloscope on the camera's exposure output.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

FOLDER = Path(__file__).resolve().parent
sys.path[:0] = [str(FOLDER.parent / "src")]  # this checkout's hhg_control
PROGRAMS = {"1": ("labview", "LabVIEW"), "2": ("new", "New software")}
NOT_AVAILABLE = "not available"
NEW_NOTE = ("The new software was read after it closed. The exposure is then back at 100 ms, and the ROI and the trigger\n"
            "may be back at the camera's own. The settings it recorded with are in its .h5 files and in the report\n"
            "(\"Camera settings\"), so lines that differ here do not mean that the recordings differ.")
FILTER_NOTE = ("The noise filter is ON: the camera changes pixels before they are saved. Open the new software, press GO,\n"
               "close it, and record with LabVIEW again.")
_TO_MS = {"ns": 1e-6, "us": 1e-3, "ms": 1.0}
_SHUTTER = {1: "rolling", 2: "global", 4: "global reset"}


def _time(value: int, unit: str) -> str:
    return f"{value * _TO_MS[unit]:.6g} ms"


def _nanoseconds(value: float) -> str:
    return f"{value / 1000:.6g} µs"


def read_settings(sdk: Any) -> dict[str, str]:
    """Ask an opened camera for its settings; what it cannot tell is "not available". Calls only ``get_...``."""
    settings: dict[str, str] = {}

    def ask(names: tuple[str, ...], question: Callable[[], tuple[str, ...]]) -> None:
        try:
            answers = question()
        except Exception:  # the SDK raises for everything this camera model does not have
            answers = (NOT_AVAILABLE,) * len(names)
        settings.update(zip(names, answers))

    def times():
        found = sdk.get_delay_exposure_time()
        return _time(found["delay"], found["delay timebase"]), _time(found["exposure"], found["exposure timebase"])

    def timing():
        found = sdk.get_image_timing()
        return (_nanoseconds(found["trigger delay s"] * 1e9 + found["trigger delay ns"]),
                _nanoseconds(found["trigger system delay ns"]), _nanoseconds(found["trigger system jitter ns"]))

    def roi():
        found = sdk.get_roi()
        return f"X {found['x0']} to {found['x1']}", f"Y {found['y0']} to {found['y1']}"

    def binning():
        found = sdk.get_binning()
        return (f"{found['binning x']} x {found['binning y']}",)

    ask(("Camera",), lambda: (sdk.get_camera_name()["camera name"],))
    ask(("Delay after the trigger", "Exposure"), times)
    ask(("Trigger delay, as the camera reports it", "Camera's own trigger delay", "Camera's own trigger jitter"), timing)
    ask(("Trigger mode",), lambda: (sdk.get_trigger_mode()["trigger mode"],))
    ask(("Acquire mode",), lambda: (sdk.get_acquire_mode()["acquire mode"],))
    ask(("ROI X (counted from 1)", "ROI Y (counted from 1)"), roi)
    ask(("Shutter",), lambda: (_SHUTTER.get(sdk.get_camera_setup()["setup"][0], "unknown"),))
    ask(("Pixel rate",), lambda: (f"{sdk.get_pixel_rate()['pixel rate'] / 1e6:g} MHz",))
    ask(("Timestamp in the image",), lambda: (sdk.get_timestamp_mode()["timestamp mode"],))
    ask(("Noise filter",), lambda: (sdk.get_noise_filter_mode()["noise filter mode"],))
    ask(("Binning",), binning)
    try:
        lines = sdk.get_hwio_signal_count()["hwio signal count"]
    except Exception:
        lines = 0
    for number in range(lines):
        try:
            name = next(name for name in sdk.get_hwio_signal_descriptor(number)["signal name"] if name)
        except Exception:
            name = f"line {number + 1}"

        def line(number=number):
            found = sdk.get_hwio_signal(number)
            return (f"{found['enabled']}, {found['polarity']}, filter {found['filter']}",)

        ask((f"Connector: {name}",), line)
    return settings


def read_camera() -> dict[str, str]:
    """Open the lab's camera without resetting it, read its settings and close it again."""
    from hhg_control.camera.drivers.camera_defaults import DEFAULT_CAMERA_SERIAL
    from pco.loader import shared_library_loader  # vendor SDK, only on the lab PC
    from pco.sdk import Sdk

    shared_library_loader.increment()
    try:
        sdk = Sdk()
        if sdk.open_camera_sn(interface="USB 3.0", serialnumber=int(DEFAULT_CAMERA_SERIAL))["error"]:
            raise RuntimeError("The camera does not answer. Close LabVIEW and the new software, and check that the "
                               "camera is switched on.")
        try:
            return read_settings(sdk)
        finally:
            sdk.close_camera()
    finally:
        shared_library_loader.decrement()


def comparison_lines(readings: dict[str, dict[str, Any]]) -> list[str]:
    """The readings next to each other; lines that differ are marked with ``<--``."""
    names = [(key, title) for key, title in PROGRAMS.values() if key in readings]
    labels = list(dict.fromkeys(label for key, _ in names for label in readings[key]["settings"]))
    table = [["", *(title for _, title in names)], ["read at", *(readings[key]["read_at"] for key, _ in names)]]
    table += [[label, *(readings[key]["settings"].get(label, NOT_AVAILABLE) for key, _ in names)] for label in labels]
    widths = [max(len(row[column]) for row in table) for column in range(len(table[0]))]
    lines = []
    for number, row in enumerate(table):
        text = "  ".join(cell.ljust(width) for cell, width in zip(row, widths))
        lines.append((text + ("  <-- differs" if number > 1 and len(set(row[1:])) > 1 else "")).rstrip())
    return lines


def main(ask: Callable[[str], str] = input, read: Callable[[], dict[str, str]] = read_camera,
         folder: Path = FOLDER) -> int:
    print("Reads the camera's settings. Nothing is changed. Close LabVIEW and the new software first.\n")
    answer = ask("Which program did you use last?  1 = LabVIEW, 2 = new software: ").strip()
    if answer not in PROGRAMS:
        print("Please answer 1 or 2.", file=sys.stderr)
        return 1
    key, title = PROGRAMS[answer]
    try:
        settings = read()
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    reading = {"read_at": datetime.now().strftime("%Y-%m-%d %H:%M"), "settings": settings}
    (folder / f"camera_settings_{key}.json").write_text(json.dumps(reading, indent=2, ensure_ascii=False), encoding="utf-8")
    readings = {}
    for name, _ in PROGRAMS.values():
        saved = folder / f"camera_settings_{name}.json"
        if saved.is_file():
            readings[name] = json.loads(saved.read_text(encoding="utf-8"))
    text = "\n".join(comparison_lines(readings))
    if "new" in readings:
        text += "\n\n" + NEW_NOTE
    (folder / "camera_settings.txt").write_text(text + "\n", encoding="utf-8")
    print("\n" + text)
    if settings.get("Noise filter", "off") not in ("off", NOT_AVAILABLE):
        print("\n" + FILTER_NOTE)
    if key == "labview":
        print(f"\nCheck the ROI: if it is the one you set in {title}, the delay and exposure are {title}'s too."
              "\nIf it is the whole sensor (2560 x 2160), the camera was reset and this says nothing about that program.")
    print(f"\nSaved in {folder / 'camera_settings.txt'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
