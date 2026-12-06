"""Command-line entry for the read-only pixel-mismatch diagnosis.

Run ``python -m scripts.diagnose_pixel_mismatch PATH [PATH ...] [--report diagnosis.json]``.
The implementation (and the documentation of every verdict) lives in
``hhg_control.camera.analysis.pixel_diagnosis``, which the camera window also uses.
"""

from hhg_control.camera.analysis.pixel_diagnosis import main

if __name__ == "__main__":
    raise SystemExit(main())
