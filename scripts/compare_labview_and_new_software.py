"""Compare plain-HHG data recorded with LabVIEW and with the new software.

Easiest: double-click run_parity_check.bat (repo root), or run this script
with no arguments. It asks for the folder with all LabVIEW measurements and
the folder with all new-software measurements (one subfolder per block; names
with "dark" or "bg" are dark blocks), finds the recording order from the file
times, runs every comparison and opens report.html in the browser. Cancel one
of the two questions if that program has no data yet: the report then shows
the raw look of what is there. Darks alone work too. The list of
measurements to take is PARITY_CHECK_MEASUREMENTS.txt (repo root); the full
procedure is docs/software_parity_verification.md. The data are only read.

    python scripts/compare_labview_and_new_software.py
    python scripts/compare_labview_and_new_software.py --labview D:/parity/LabVIEW --new "D:/parity/New software"
    python scripts/compare_labview_and_new_software.py D:/parity/manifest.csv      (hand-written block list)

Exit code: 0 overall PASS, 1 error, 2 DIFFERENT or FAIL, 3 INCONCLUSIVE or NOT COMPARED.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
import webbrowser

REPO_ROOT = Path(__file__).resolve().parents[1]
# Prefer this checkout even if an older editable install points elsewhere.
sys.path.insert(0, str(REPO_ROOT / "src"))

from hhg_control.camera.analysis.software_parity import (  # noqa: E402
    DIFFERENT,
    FAIL,
    PASS,
    LabviewImageKind,
    ParityOptions,
    load_tolerances,
    run_parity_comparison,
    write_manifest_template,
)
from hhg_control.camera.analysis.software_parity_folders import run_folder_comparison  # noqa: E402

EXIT_CODES = {PASS: 0, DIFFERENT: 2, FAIL: 2}
MEASUREMENT_LIST = REPO_ROOT / "PARITY_CHECK_MEASUREMENTS.txt"
_qt_app = None  # the dialog's QApplication must stay alive while it is shown


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Compare plain-HHG output of LabVIEW and the new software, block by block. "
                    "With no folders and no manifest, asks for the two folders.")
    parser.add_argument("manifest", type=Path, nargs="?",
                        help="Optional CSV listing the blocks: order,software,kind,path[,expected_frames,notes].")
    parser.add_argument("--labview", type=Path, metavar="FOLDER",
                        help="Folder with all LabVIEW measurements (one subfolder per block).")
    parser.add_argument("--new", type=Path, metavar="FOLDER",
                        help="Folder with all new-software measurements (one subfolder per block).")
    parser.add_argument("--write-template", type=Path, metavar="CSV",
                        help="Write an example manifest to CSV and stop (never overwrites).")
    parser.add_argument("--output", type=Path,
                        help="Report folder (must be new or empty). Default: parity_report_<UTC time> next to "
                             "the two folders, or next to the manifest.")
    parser.add_argument("--open", action="store_true",
                        help="Open report.html when done (always done when the folders were asked for).")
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


def ask_for_folder(title: str, start: Path | None = None) -> Path | None:
    """Ask for a folder in a dialog window; type the path instead if no window can open.

    Returns None when the user cancels.
    """
    global _qt_app
    print(f"{title} ...")
    try:
        from PyQt6.QtWidgets import QApplication, QFileDialog
    except ImportError:
        text = input("  Paste the folder path and press Enter: ").strip().strip('"').strip("'")
        return Path(text) if text else None
    _qt_app = QApplication.instance() or QApplication([])
    chosen = QFileDialog.getExistingDirectory(None, title, str(start or ""))
    return Path(chosen) if chosen else None


def open_report(path: Path) -> None:
    """Open the HTML report in the default browser."""
    webbrowser.open(Path(path).resolve().as_uri())


def main(argv: list[str] | None = None, ask=ask_for_folder, show=open_report) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.write_template is not None:
            written = write_manifest_template(args.write_template)
            print(f"Wrote manifest template: {written.resolve()}")
            return 0
        if args.manifest is not None and (args.labview is not None or args.new is not None):
            print("[ERROR] Give either a manifest or the two folders, not both.", file=sys.stderr)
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
        asked = False
        if args.manifest is not None:
            results = run_parity_comparison(args.manifest, args.output, options)
        else:
            labview, new = args.labview, args.new
            if labview is None or new is None:
                asked = True
                print("LabVIEW vs new software: plain-HHG parity check")
                print(f"Measurement list: {MEASUREMENT_LIST}")
            if labview is None:
                labview = ask("LabVIEW measurements folder (Cancel if there are none yet)",
                              None if new is None else new.parent)
                print(f"  LabVIEW: {labview or 'none'}")
            if new is None:
                new = ask("New-software measurements folder (Cancel if there are none yet)",
                          None if labview is None else labview.parent)
                print(f"  New software: {new or 'none'}")
            if labview is None and new is None:
                print("No folder chosen; nothing done.")
                return 1
            results = run_folder_comparison(labview, new, args.output, options)
    except Exception as exc:
        print(f"[ERROR] Parity comparison failed: {exc}", file=sys.stderr)
        return 1
    print(f"All outputs (report, figures, numbers): {results['output_dir']}")
    if asked or args.open:
        show(Path(results["report_html"]))
    return EXIT_CODES.get(results["overall"], 3)


if __name__ == "__main__":
    raise SystemExit(main())
