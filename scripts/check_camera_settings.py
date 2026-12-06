"""Read-only check of the pco.edge settings the SDK applies on connect.

Run with the camera connected and NO other program (CamWare, the lab GUI)
using it:

    .\.venv\Scripts\python.exe scripts\check_camera_settings.py   (from LabSoftware\)

Opening pco.Camera() resets the camera to its firmware defaults. The lab
GUI does exactly the same on every connect. After that, this script only
reads settings and changes nothing.
"""

import pco

with pco.Camera(interface="USB 3.0") as cam:
    print("Camera:", cam.camera_name, "serial", cam.camera_serial)
    print()
    print("Settings right after connect (firmware defaults):")
    config = cam.configuration
    for key, value in config.items():
        print(f"  {key:15s} {value}")
    print()
    # The SDK lists "noise filter" only when the camera supports it.
    if "noise filter" not in config:
        print("This camera has no noise filter, so nothing alters the pixels.")
