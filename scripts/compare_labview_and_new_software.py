"""Compare plain-HHG data recorded with LabVIEW and with the new software.

Reads the blocks listed in a manifest (CSV, recording order), compares the two
programs and writes a report folder (report.md, results.json, figures/).
The saved data are only read. Lab procedure and how to read the verdicts:
docs/software_parity_verification.md.

    python scripts/compare_labview_and_new_software.py --write-template D:/parity/manifest.csv
    python scripts/compare_labview_and_new_software.py D:/parity/manifest.csv

Exit code: 0 overall PASS, 1 error, 2 DIFFERENT, 3 INCONCLUSIVE.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

# Prefer this checkout even if an older editable install points elsewhere.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from hhg_control.camera.analysis.software_parity import (  # noqa: E402
    DIFFERENT,
    PASS,
    LabviewImageKind,
    ParityOptions,
    load_tolerances,
    run_parity_comparison,
    write_manifest_template,
)

EXIT_CODES = {PASS: 0, DIFFERENT: 2}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Compare plain-HHG output of LabVIEW and the new software, block by block.")
    parser.add_argument("manifest", type=Path, nargs="?",
                        help="CSV listing the blocks: order,software,kind,path[,expected_frames,notes].")
    parser.add_argument("--write-template", type=Path, metavar="CSV",
                        help="Write an example manifest to CSV and stop (never overwrites).")
    parser.add_argument("--output", type=Path,
                        help="Report folder (must be new or empty). Default: parity_report_<UTC time> next to the manifest.")
    parser.add_argument("--labview-image", default="single", metavar="KIND",
                        help="What one LabVIEW image holds: single (default), sum:N or mean:N frames.")
    parser.add_argument("--labview-shape", type=int, nargs=2, metavar=("WIDTH", "HEIGHT"),
                        help="LabVIEW image size in pixels, if the .txt header cannot be read.")
    parser.add_argument("--rows", type=int, nargs=2, metavar=("START", "STOP"),
                        help="Zero-based, half-open rows summed into each spectrum (default: all but row 0).")
    parser.add_argument("--harmonics", type=Path,
                        help="Reviewed harmonic windows (JSON from scripts/mark_harmonic_limits.py). "
                             "Default: detect peaks automatically.")
    parser.add_argument("--saturation-adu", type=float, default=65535.0,
                        help="Pixel value counted as saturated (default 65535).")
    parser.add_argument("--tolerances", type=Path,
                        help="JSON overriding acceptance limits, e.g. {\"harmonic_yield_adu\": 0.03}.")
    parser.add_argument("--no-drift-model", action="store_true",
                        help="Compare plain block means instead of removing a linear drift.")
    parser.add_argument("--no-figures", action="store_true", help="Skip the PNG figures.")
    parser.add_argument("--batch-size", type=int, default=16, help="HDF5 frames read at once (default 16).")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.write_template is not None:
            written = write_manifest_template(args.write_template)
            print(f"Wrote manifest template: {written.resolve()}")
            return 0
        if args.manifest is None:
            print("[ERROR] Give a manifest CSV (or --write-template).", file=sys.stderr)
            return 1
        options = ParityOptions(
            labview_image=LabviewImageKind.parse(args.labview_image),
            labview_shape=tuple(args.labview_shape) if args.labview_shape else None,
            rows=tuple(args.rows) if args.rows else None,
            harmonics_path=args.harmonics,
            saturation_adu=args.saturation_adu,
            tolerances=load_tolerances(args.tolerances),
            drift_model=not args.no_drift_model,
            batch_size=max(1, args.batch_size),
            make_figures=not args.no_figures,
        )
        results = run_parity_comparison(args.manifest, args.output, options)
    except Exception as exc:
        print(f"[ERROR] Parity comparison failed: {exc}", file=sys.stderr)
        return 1
    return EXIT_CODES.get(results["overall"], 3)


if __name__ == "__main__":
    raise SystemExit(main())
