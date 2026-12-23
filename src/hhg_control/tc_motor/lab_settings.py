"""Lab TC motor settings shared by every program: one place, no per-window copies.

* ``LAB_PROFILE_PATH``: the reviewed safety profile for the lab's LTA-HS on
  COM21 (between 0 and 40 mm, 5 mm/s, 20 mm/s²). Every physical connection that may move
  the stage loads it through ``load_lab_profile()``; the driver additionally
  enforces the 0–40 mm hard travel limit in code.
* ``MOTOR_SETTLE_S``: the stable hold after arrival is confirmed, for every
  TC motor move (GUI moves, acceptance tests, camera scans, benchmarks). Code
  that does not pass ``settle_s`` reads this value when it runs; a different
  hold must be passed explicitly as ``settle_s=...``. It is deliberately not a
  GUI setting: change it only here, from the settle-time test (camera window,
  Tests, tab "Motor settle"; hhg_control.scan.settle_test).
"""

from __future__ import annotations

from pathlib import Path

LAB_MOTOR_PORT = "COM21"
LAB_MOTOR_AXIS = 1
LAB_PROFILE_PATH = Path(__file__).resolve().parent / "profiles" / "TC_motor_LTA-HS_COM21_profile.json"

# Seconds. Single source for every TC motor move. 0.0 from the settle-time test of
# 2026-12-01 (settle_test_20261201T153907.json): after the driver's arrival check
# (two agreeing READY readbacks), 30 moves of 1/10/100 um each read ~31 positions
# over 2 s and none moved by even one encoder count (35 nm), so any hold is pure
# dead time. The encoder cannot see vibration of parts mounted beyond it.
MOTOR_SETTLE_S = 0.0


def load_lab_profile():
    """Load and validate the reviewed lab safety profile (raises if missing or invalid)."""
    from hhg_control.tc_motor.drivers.smc100 import SafetyProfile

    if not LAB_PROFILE_PATH.is_file():
        raise FileNotFoundError(f"Lab TC motor safety profile not found: {LAB_PROFILE_PATH}")
    return SafetyProfile.from_json(LAB_PROFILE_PATH)
