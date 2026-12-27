"""Compare data recorded with LabVIEW and with the new software.

Easiest: double-click run_parity_check.bat (this folder), or run this script
with no arguments. A window opens with five boxes: Dark, HHG, TC dark, TC scan
and External trigger. Add recordings (LabVIEW: the .txt or .tcs header), press
Compare, and the report opens in the browser. File names do not matter. What to record: PARITY_CHECK_MEASUREMENTS.txt; details:
software_parity_verification.md. The data are only read.

Without the window (each path is a folder or any file of a recording):

    python parity_check/compare_labview_and_new_software.py --part hhg --labview D:/a D:/b --new D:/c
        --labview-dark D:/d --new-dark D:/e
    python parity_check/compare_labview_and_new_software.py D:/parity/manifest.csv      (hand-written block list)

Exit code: 0 overall PASS, 1 error, 2 DIFFERENT or FAIL, 3 INCONCLUSIVE or NOT COMPARED.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
import webbrowser

REPO_ROOT = Path(__file__).resolve().parents[1]
# Prefer this checkout even if an older editable install points elsewhere.
sys.path[:0] = [str(REPO_ROOT / "src"), str(REPO_ROOT)]

from parity_check.software_parity import (  # noqa: E402
    DIFFERENT,
    FAIL,
    LABVIEW,
    NEW,
    PASS,
    LabviewImageKind,
    ParityOptions,
    load_tolerances,
    run_parity_comparison,
    write_manifest_template,
)
from parity_check.software_parity_parts import (  # noqa: E402
    PART_TITLES,
    PART_TRIGGER,
    find_recordings,
    interrupted_folders,
    run_part,
)

EXIT_CODES = {PASS: 0, DIFFERENT: 2, FAIL: 2}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Compare LabVIEW and new-software recordings. With no arguments, opens a window.")
    parser.add_argument("manifest", type=Path, nargs="?",
                        help="Optional CSV listing the blocks: order,software,kind,path[,expected_frames,notes].")
    parser.add_argument("--part", choices=tuple(PART_TITLES), help="What the recordings are.")
    for option, what in (("--labview", "LabVIEW recordings"), ("--new", "new-software recordings"),
                         ("--labview-dark", "LabVIEW darks to subtract (hhg, tc-scan)"),
                         ("--new-dark", "new-software darks to subtract (hhg, tc-scan)")):
        parser.add_argument(option, type=Path, nargs="+", default=[], metavar="PATH",
                            help=f"Folder(s) or file(s) of the {what}.")
    parser.add_argument("--write-template", type=Path, metavar="CSV",
                        help="Write an example manifest to CSV and stop (never overwrites).")
    parser.add_argument("--output", type=Path,
                        help="Report folder (must be new or empty). Default: a new parity_report_... folder next "
                             "to the data.")
    parser.add_argument("--open", action="store_true", help="Open report.html when done.")
    parser.add_argument("--labview-image", default="single", metavar="KIND",
                        help="What one LabVIEW image holds: single (default), sum:N or mean:N images.")
    parser.add_argument("--labview-shape", type=int, nargs=2, metavar=("WIDTH", "HEIGHT"),
                        help="LabVIEW image size in pixels, if neither the header nor the new software gives it.")
    parser.add_argument("--labview-start", type=int, nargs=2, metavar=("X", "Y"),
                        help="LabVIEW's first camera pixel, counted from 1. Default: the same as the new software's "
                             "when the sizes agree, otherwise X 1 and centred in Y; checked with the darks.")
    parser.add_argument("--trigger-rate", type=float, metavar="HZ",
                        help="External trigger rate for --part trigger (default 1000).")
    parser.add_argument("--rows", type=int, nargs=2, metavar=("START", "STOP"),
                        help="Zero-based, half-open rows summed into each spectrum, counted from the first "
                             "compared row (default: all but row 0).")
    parser.add_argument("--harmonics", type=Path,
                        help="Reviewed harmonic windows for plain HHG (JSON from scripts/mark_harmonic_limits.py). "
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


def open_window() -> int:
    """Open the point-and-click window (needs PyQt6)."""
    from parity_check.window import main as window_main

    return window_main()


def main(argv: list[str] | None = None, window=open_window) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        return window()
    args = build_parser().parse_args(argv)
    try:
        if args.write_template is not None:
            written = write_manifest_template(args.write_template)
            print(f"Wrote manifest template: {written.resolve()}")
            return 0
        if (args.manifest is None) == (args.part is None):
            print("[ERROR] Give --part with --labview and/or --new, or a manifest, or nothing for the window.",
                  file=sys.stderr)
            return 1
        options = ParityOptions(
            labview_image=LabviewImageKind.parse(args.labview_image),
            labview_shape=tuple(args.labview_shape) if args.labview_shape else None,
            labview_start=tuple(args.labview_start) if args.labview_start else None,
            trigger_rate_hz=args.trigger_rate if args.part == PART_TRIGGER else None,
            rows=tuple(args.rows) if args.rows else None,
            harmonics_path=args.harmonics,
            saturation_adu=args.saturation_adu,
            tolerances=load_tolerances(args.tolerances),
            drift_model=not args.no_drift_model,
            batch_size=max(1, args.batch_size),
            make_figures=not args.no_figures,
        )
        if args.manifest is not None:
            results = run_parity_comparison(args.manifest, args.output, options)
        else:
            for folder in [folder for path in (*args.new, *args.new_dark) for folder in interrupted_folders(path)]:
                print(f"Skipped {folder}: only interrupted .h5.partial files.")

            def found(paths: list[Path], software: str) -> list:
                return [recording for path in paths for recording in find_recordings(path, software)]

            results = run_part(args.part, found(args.labview, LABVIEW) + found(args.new, NEW),
                               found(args.labview_dark, LABVIEW) + found(args.new_dark, NEW), args.output, options)
    except Exception as exc:
        print(f"[ERROR] Comparison failed: {exc}", file=sys.stderr)
        return 1
    print(f"All outputs (report, figures, numbers): {results['output_dir']}")
    if args.open:
        webbrowser.open(Path(results["report_html"]).resolve().as_uri())
    return EXIT_CODES.get(results["overall"], 3)


if __name__ == "__main__":
    raise SystemExit(main())
