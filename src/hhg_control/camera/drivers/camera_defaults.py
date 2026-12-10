"""Project defaults for the lab's fixed pco.edge camera.

``REQUIRED_CAMERA_SETTINGS`` is the single place that states which camera
settings the lab wants. Every ``connect()`` (including the reconnect after a
shutter-mode reboot) applies them, reads them back, and refuses to connect if
the camera reports anything else. Saved scan files record what was read back.
Do not copy these values into windows, scripts or tests: import this table.
"""

DEFAULT_CAMERA_SERIAL = "61008541"
DISCONNECT_EXPOSURE_S = 0.1

# Keys and spelling follow ``pco.Camera.configuration`` (pco 2.2.1).
REQUIRED_CAMERA_SETTINGS: dict = {
    # "binary": the camera writes a BCD timestamp into the first 14 pixels of
    # image row 0 (columns 0-13). This deliberately overwrites those 14 pixels
    # in every frame; it is wanted (per-frame camera time) and is recorded in
    # every saved file. Allowed SDK values: "off", "binary", "binary & ascii",
    # "ascii".
    "timestamp": "binary",
    # "off": no noise filter and no hot-pixel correction, which would change raw
    # pixel values. Only applied and checked when the camera lists "noise
    # filter" in its configuration (the SDK lists it only if the camera supports
    # it). Allowed SDK values: "off", "on", "on & hot pixel correction".
    "noise filter": "off",
    # Pixel rate in Hz. None = do not force it: the camera keeps its own default
    # (and the driver keeps each shutter mode's rate across reboots). Always read
    # back and recorded. Put a number here (a rate from the camera description)
    # to pin it at every connect.
    "pixel rate": None,
}

NOISE_FILTER_NOT_SUPPORTED = "not supported"


def find_setting_mismatches(configuration: dict) -> list[str]:
    """Return one message per required setting that ``configuration`` violates.

    ``configuration`` is a camera readback (``get_camera_configuration()``).
    A setting wanted as ``None`` is not checked. "noise filter" is skipped when
    the camera does not list it; every other wanted setting must be present.
    """
    problems = []
    for key, wanted in REQUIRED_CAMERA_SETTINGS.items():
        if wanted is None:
            continue
        if key not in configuration:
            if key == "noise filter":
                continue
            problems.append(f"camera setting {key!r}: wanted {wanted!r}, camera did not report it")
        elif configuration[key] != wanted:
            problems.append(
                f"camera setting {key!r}: wanted {wanted!r}, camera reports {configuration[key]!r}")
    return problems


def timestamp_pixels_description(timestamp_mode: str) -> str:
    """Say which image pixels the camera timestamp overwrites (for saved files)."""
    if timestamp_mode == "off":
        return "none"
    if timestamp_mode == "binary":
        return "row 0, columns 0-13: camera BCD timestamp"
    return (f"row 0: camera timestamp overlay (mode {timestamp_mode!r}); "
            "binary part in columns 0-13 when present")


def describe_camera_configuration(configuration: dict) -> dict:
    """Return the root attributes a scan file stores for a camera readback.

    Keys: ``camera_configuration_json`` (full readback), ``camera_timestamp_mode``,
    ``camera_noise_filter`` ("not supported" when the camera lacks it),
    ``camera_pixel_rate_hz`` (float, NaN if unreported) and
    ``camera_timestamp_pixels``.
    """
    import json
    if not configuration:
        return {"camera_configuration_json": "{}", "camera_timestamp_mode": "unknown",
                "camera_noise_filter": "unknown", "camera_pixel_rate_hz": float("nan"),
                "camera_timestamp_pixels": "unknown"}
    timestamp = str(configuration.get("timestamp", "unknown"))
    rate = configuration.get("pixel rate")
    return {
        "camera_configuration_json": json.dumps(configuration, sort_keys=True),
        "camera_timestamp_mode": timestamp,
        "camera_noise_filter": str(configuration.get("noise filter", NOISE_FILTER_NOT_SUPPORTED)),
        "camera_pixel_rate_hz": float(rate) if rate is not None else float("nan"),
        "camera_timestamp_pixels": timestamp_pixels_description(timestamp),
    }
