"""Decide when a commit needs the lab-safety-reviewer subagent, and enforce it.

The review should run when a change could break a hard rule (raw data,
hardware commands, physical limits, test integrity), and not otherwise. This
script makes that decision deterministic, so it does not depend on the model's
judgment:

    python .claude/hooks/safety_review_gate.py status   # what triggers, is it reviewed?
    python .claude/hooks/safety_review_gate.py mark     # record a finished review
    python .claude/hooks/safety_review_gate.py mark --note "skipped by the student"
    python .claude/hooks/safety_review_gate.py hook     # PreToolUse hook (stdin JSON)

A review is recorded per file content: once the triggering files are reviewed
(`mark`), commits pass until one of those files changes again. Files that do not
trigger never require a review. The record lives in .git/ and is not committed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
MARKER = REPO / ".git" / "claude-safety-review.json"

# Any change to these paths triggers a review (tests and docs folders excepted).
ALWAYS = (
    "src/hhg_control/camera/drivers/",
    "src/hhg_control/camera/sequencer/",
    "src/hhg_control/scan/",
    "src/hhg_control/tc_motor/",
    "src/hhg_control/gui/camera/workers.py",
    "src/hhg_control/gui/camera/motor_axis.py",
    "src/hhg_control/gui/camera/scan_phase_tests.py",
    "src/hhg_control/safe_io.py",
    "src/hhg_control/drivers/",
    "src/hhg_control/sequencer/",
    "docs/raw_data_integrity_policy.md",
    "docs/hdf5_camera_schema.md",
    ".claude/settings.json",
    ".claude/hooks/",
    ".claude/agents/lab-safety-reviewer.md",
) + tuple(
    f"scripts/{name}.py"
    for name in (
        "external_trigger_trial", "lab_computer_acceptance", "test_external_capture",
        "stress_camera_storage", "pco_filemode_trial", "capture_diagnostics",
        "storage_diagnostics", "complete_pipeline_trial", "rolling_pipeline_trial",
        "benchmark_capture_pipeline", "check_camera_settings",
    )
)
ALWAYS += (
    ".claude/rules/",
    "src/hhg_control/ui/",
    "application tests/",
    ".github/workflows/",
    "pyproject.toml",
    "AGENTS.md",
    "CLAUDE.md",
)
# Docs never trigger. Tests (including tc_motor/tests) go through WEAKENED_TEST.
NEVER = ("src/hhg_control/tc_motor/docs/",)

# GUI window: only changed lines that touch hardware calls, limits or saving trigger.
KEYWORD_FILES = ("src/hhg_control/gui/camera/camera_panel.py",)
HARDWARE_WORDS = re.compile(
    r"move_to|\bhome\(|\bstop\(|set_exposure|acquire|record|connect\(|"
    r"HARD_TRAVEL|limit|profile|SETTLE|pco\.|serial|visa|trigger|shutter|stage|"
    r"astype|dtype|clip|fsync|h5py|create_dataset",
    re.IGNORECASE,
)
# Tests: removing an assertion, a raises-check or a tolerance, or adding a skip.
WEAKENED_TEST = re.compile(
    r"^-(?!--).*(\bassert\b|pytest\.raises|approx|\btol)"
    r"|^\+(?!\+\+).*(skip|xfail|importorskip)"
)


def git(*args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(REPO), *args], capture_output=True, text=True, check=True
    ).stdout


def changed_paths(staged_only: bool) -> list[str]:
    def names(*args: str) -> set[str]:
        return {n for n in git(*args, "-z").split("\0") if n}

    if staged_only:
        return sorted(names("diff", "--cached", "--name-only", "--no-renames"))
    found = names("diff", "HEAD", "--name-only", "--no-renames")
    found |= names("ls-files", "--others", "--exclude-standard")
    return sorted(found)


def changed_lines(path: str, staged_only: bool) -> list[str]:
    args = ["diff", "--cached"] if staged_only else ["diff", "HEAD"]
    return git(*args, "-U0", "--", path).splitlines()


def is_test(path: str) -> bool:
    return path.startswith("tests/") or "/tests/" in path


def reason_for(path: str, staged_only: bool) -> str | None:
    if path.startswith(NEVER):
        return None
    if is_test(path):
        if any(WEAKENED_TEST.search(line) for line in changed_lines(path, staged_only)):
            return "test assertion removed or skip added"
        return None
    if path.startswith(ALWAYS):
        return "hardware, acquisition or safety-config path"
    if path in KEYWORD_FILES:
        lines = [l for l in changed_lines(path, staged_only) if l[:1] in "+-" and l[:3] not in ("+++", "---")]
        if any(HARDWARE_WORDS.search(l) for l in lines):
            return "GUI change touching hardware calls or limits"
    return None


def triggers(staged_only: bool) -> dict[str, str]:
    found = {}
    for path in changed_paths(staged_only):
        reason = reason_for(path, staged_only)
        if reason:
            found[path] = reason
    return found


def content_hash(path: str) -> str:
    file = REPO / path
    return hashlib.sha256(file.read_bytes()).hexdigest() if file.is_file() else "deleted"


def unreviewed(found: dict[str, str]) -> dict[str, str]:
    try:
        reviewed = json.loads(MARKER.read_text(encoding="utf-8")).get("files", {})
    except (OSError, ValueError):
        reviewed = {}
    return {p: r for p, r in found.items() if reviewed.get(p) != content_hash(p)}


def cmd_status() -> int:
    found = triggers(staged_only=False)
    if not found:
        print("No change needs a safety review.")
        return 0
    pending = unreviewed(found)
    for path, reason in found.items():
        state = "NEEDS REVIEW" if path in pending else "reviewed"
        print(f"{state:12s} {path}  ({reason})")
    return 0


def cmd_mark(note: str) -> int:
    found = triggers(staged_only=False)
    try:
        record = json.loads(MARKER.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        record = {"files": {}}
    record["files"].update({p: content_hash(p) for p in found})
    record["last"] = {"when": datetime.now().isoformat(timespec="seconds"), "note": note, "paths": sorted(found)}
    MARKER.write_text(json.dumps(record, indent=2), encoding="utf-8")
    print(f"Recorded review of {len(found)} file(s).")
    return 0


def cmd_hook() -> int:
    try:
        # utf-8-sig: tolerate a byte-order mark (PowerShell 5.1 adds one when piping).
        raw = sys.stdin.buffer.read().decode("utf-8-sig")
        command = json.loads(raw).get("tool_input", {}).get("command", "")
        # Over-matching (e.g. "git commit" inside quotes) is the safe direction.
        if not re.search(r"\bgit(?:\.exe)?\b[^;&|\n]*?\bcommit\b", command):
            return 0
        # Always judge everything uncommitted: `git commit <paths>`, -a, -o and -i
        # can all commit content that was never staged.
        pending = unreviewed(triggers(staged_only=False))
    except Exception as exc:  # fail closed
        return deny(f"The safety-review gate failed ({exc!r}). Tell the student; "
                    "do not commit until the gate works again.")
    if not pending:
        return 0
    listing = "; ".join(f"{p} ({r})" for p, r in pending.items())
    reason = (
        "Safety review required before this commit: " + listing + ". Run the "
        "lab-safety-reviewer subagent on these files, fix any blocking finding, then "
        "run `python .claude/hooks/safety_review_gate.py mark` and commit again. If "
        "the student explicitly says to skip the review, mark with "
        "--note \"skipped by the student\"."
    )
    return deny(reason)


def deny(reason: str) -> int:
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason,
    }}))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=["status", "mark", "hook"])
    parser.add_argument("--note", default="reviewed by lab-safety-reviewer")
    args = parser.parse_args()
    if args.action == "status":
        return cmd_status()
    if args.action == "mark":
        return cmd_mark(args.note)
    return cmd_hook()


if __name__ == "__main__":
    sys.exit(main())
