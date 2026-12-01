"""Lab TC motor settings shared by every program: one place, no per-window copies.

* ``LAB_PROFILE_PATH``: the reviewed safety profile for the lab's LTA-HS on
  COM21 (0.1–40 mm, 5 mm/s, 20 mm/s²). Every physical connection that may move
  the stage loads it through ``load_lab_profile()``; the driver additionally
  enforces the 0–40 mm hard travel limit in code.
* ``SCAN_SETTLE_S``: the stable hold after arrival is confirmed and before a
  scan step is recorded. It is deliberately not a GUI setting: replace this one
  value with the result of the settle-time test (camera window, Tests, button 3;
  hhg_control.scan.settle_test).
"""

from __future__ import annotations

from pathlib import Path

LAB_MOTOR_PORT = "COM21"
LAB_MOTOR_AXIS = 1
LAB_PROFILE_PATH = Path(__file__).resolve().parent / "profiles" / "TC_motor_LTA-HS_COM21_profile.json"

# Seconds. Single source for every scan; to be replaced by the settle-time test result.
SCAN_SETTLE_S = 0.2


def load_lab_profile():
    """Load and validate the reviewed lab safety profile (raises if missing or invalid)."""
    from hhg_control.tc_motor.drivers.smc100 import SafetyProfile

    if not LAB_PROFILE_PATH.is_file():
        raise FileNotFoundError(f"Lab TC motor safety profile not found: {LAB_PROFILE_PATH}")
    return SafetyProfile.from_json(LAB_PROFILE_PATH)
