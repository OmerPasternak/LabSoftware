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
trigger never require a review.

Which checkout: `status` and `mark` act on the git checkout that contains the
current folder (a git worktree counts as its own checkout), or on the checkout
holding this script when the current folder is not inside one. The `hook`
always judges this script's checkout (as it always has) and the checkout
around the hook's working folder, and in addition every checkout that a
`cd` / `pushd` / `Set-Location` or `git -C` in the command points a
`git commit` at, so a commit made in a git worktree is gated too. Reading the
command can only add checkouts, never remove one, so a command it misreads
is never checked less than before.

The record lives in that checkout's own git folder (`.git/` for a normal
checkout, `.git/worktrees/<name>/` for a worktree) and is not committed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

# The checkout holding this script: the fallback when no other can be found.
REPO = Path(__file__).resolve().parents[2]
MARKER_NAME = "claude-safety-review.json"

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
# A git commit anywhere in a shell command. Over-matching (e.g. inside quotes,
# `commit-tree`, `--commit`, `alias.ci=commit`) is the safe direction. Not
# matched: `--no-commit` (an option that means "do not commit") and "commit"
# inside a path or file name (`notes/commit.txt`, `C:\logs\commit`).
COMMIT = re.compile(
    r"\bgit(?:\.exe)?\b(?P<options>[^;&|\n]*?)(?<!no-)(?<![/\\.:])\bcommit\b(?![./\\])",
    re.IGNORECASE,
)
# A folder change at the start of a shell segment.
CHANGE_DIR = re.compile(
    r"(?:^|[;&|\n(]\s*)(?:cd|pushd|chdir|Set-Location|Push-Location|sl)\s+(?:/d\s+|-(?:Literal)?Path\s+)?"
    r"(?P<path>\"[^\"]*\"|'[^']*'|[^\s;&|)]+)",
    re.IGNORECASE,
)
GIT_DASH_C = re.compile(r"(?:^|\s)-C\s+(?P<path>\"[^\"]*\"|'[^']*'|[^\s;&|]+)")


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout


def toplevel(folder: Path) -> Path | None:
    """The git checkout (normal or worktree) containing ``folder``, or None."""
    try:
        if not folder.is_dir():
            return None
        out = git(folder, "rev-parse", "--show-toplevel").strip()
    except (OSError, subprocess.CalledProcessError):
        return None
    return Path(out) if out else None


def marker_path(repo: Path) -> Path:
    """Review record in the checkout's own git folder (a worktree has its own)."""
    return Path(git(repo, "rev-parse", "--absolute-git-dir").strip()) / MARKER_NAME


def changed_paths(repo: Path, staged_only: bool) -> list[str]:
    def names(*args: str) -> set[str]:
        return {n for n in git(repo, *args, "-z").split("\0") if n}

    if staged_only:
        return sorted(names("diff", "--cached", "--name-only", "--no-renames"))
    found = names("diff", "HEAD", "--name-only", "--no-renames")
    found |= names("ls-files", "--others", "--exclude-standard")
    return sorted(found)


def changed_lines(repo: Path, path: str, staged_only: bool) -> list[str]:
    args = ["diff", "--cached"] if staged_only else ["diff", "HEAD"]
    return git(repo, *args, "-U0", "--", path).splitlines()


def is_test(path: str) -> bool:
    return path.startswith("tests/") or "/tests/" in path


def reason_for(repo: Path, path: str, staged_only: bool) -> str | None:
    if path.startswith(NEVER):
        return None
    if is_test(path):
        if any(WEAKENED_TEST.search(line) for line in changed_lines(repo, path, staged_only)):
            return "test assertion removed or skip added"
        return None
    if path.startswith(ALWAYS):
        return "hardware, acquisition or safety-config path"
    if path in KEYWORD_FILES:
        lines = [l for l in changed_lines(repo, path, staged_only)
                 if l[:1] in "+-" and l[:3] not in ("+++", "---")]
        if any(HARDWARE_WORDS.search(l) for l in lines):
            return "GUI change touching hardware calls or limits"
    return None


def triggers(repo: Path, staged_only: bool) -> dict[str, str]:
    found = {}
    for path in changed_paths(repo, staged_only):
        reason = reason_for(repo, path, staged_only)
        if reason:
            found[path] = reason
    return found


def content_hash(repo: Path, path: str) -> str:
    file = repo / path
    return hashlib.sha256(file.read_bytes()).hexdigest() if file.is_file() else "deleted"


def unreviewed(repo: Path, found: dict[str, str]) -> dict[str, str]:
    try:
        reviewed = json.loads(marker_path(repo).read_text(encoding="utf-8")).get("files", {})
    except (OSError, ValueError):
        reviewed = {}
    return {p: r for p, r in found.items() if reviewed.get(p) != content_hash(repo, p)}


def current_repo() -> Path:
    """Checkout for `status` / `mark`: the one around the current folder."""
    return toplevel(Path.cwd()) or REPO


def shell_path(raw: str, base: Path, windows: bool = os.name == "nt") -> Path | None:
    """Folder named by a shell word, relative to ``base``; None if not literal.

    Strips quotes, expands ``~``, and on Windows maps Git Bash drive paths
    (``/c/Users``) to ``C:/Users``. Words with variables or command
    substitution (``$``, ``%``, backtick) cannot be resolved here.
    """
    word = raw.strip()
    if len(word) >= 2 and word[0] == word[-1] and word[0] in "\"'":
        word = word[1:-1]
    if not word or any(ch in word for ch in "$%`"):
        return None
    word = os.path.expanduser(word)
    drive = re.match(r"^/([A-Za-z])(/|$)", word)
    if windows and drive:
        word = f"{drive.group(1).upper()}:/{word[3:]}"
    path = Path(word)
    return path if path.is_absolute() else base / path


def commit_repos(command: str, cwd: Path | None) -> list[Path]:
    """Checkouts to judge for a shell command that contains ``git commit``.

    Always this script's checkout and the one around the hook's folder, as
    before worktree support. Added to them: the checkout each ``git ...
    commit`` runs in, found by walking the command in order (each ``cd``-style
    word moves the current folder; each ``-C`` applies on top). Folders that
    cannot be resolved are skipped: the two fixed checkouts are judged anyway,
    so a misread command is never checked less than before.
    """
    repos: list[Path] = []

    def add(folder: Path | None) -> None:
        top = toplevel(folder) if folder is not None else None
        if top is not None and top not in repos:
            repos.append(top)

    repos.append(REPO)
    add(cwd)
    events = sorted(
        [(m.start(), "cd", m) for m in CHANGE_DIR.finditer(command)]
        + [(m.start(), "commit", m) for m in COMMIT.finditer(command)],
        key=lambda event: event[0],
    )
    current = cwd
    for _, kind, match in events:
        if kind == "cd":
            current = shell_path(match.group("path"), current) if current is not None else None
            continue
        target = current
        for dash_c in GIT_DASH_C.finditer(match.group("options")):
            target = shell_path(dash_c.group("path"), target) if target is not None else None
        add(target)
    return repos


def cmd_status() -> int:
    repo = current_repo()
    found = triggers(repo, staged_only=False)
    print(f"Checkout: {repo}")
    if not found:
        print("No change needs a safety review.")
        return 0
    pending = unreviewed(repo, found)
    for path, reason in found.items():
        state = "NEEDS REVIEW" if path in pending else "reviewed"
        print(f"{state:12s} {path}  ({reason})")
    return 0


def cmd_mark(note: str) -> int:
    repo = current_repo()
    found = triggers(repo, staged_only=False)
    marker = marker_path(repo)
    try:
        record = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        record = {"files": {}}
    record["files"].update({p: content_hash(repo, p) for p in found})
    record["last"] = {"when": datetime.now().isoformat(timespec="seconds"), "note": note, "paths": sorted(found)}
    marker.write_text(json.dumps(record, indent=2), encoding="utf-8")
    print(f"Recorded review of {len(found)} file(s) in {repo}.")
    return 0


def cmd_hook() -> int:
    try:
        # utf-8-sig: tolerate a byte-order mark (PowerShell 5.1 adds one when piping).
        raw = sys.stdin.buffer.read().decode("utf-8-sig")
        data = json.loads(raw)
        command = data.get("tool_input", {}).get("command", "")
        if not COMMIT.search(command):
            return 0
        cwd = Path(data["cwd"]) if data.get("cwd") else None
        # Always judge everything uncommitted: `git commit <paths>`, -a, -o and -i
        # can all commit content that was never staged.
        pending = {
            repo: found
            for repo in commit_repos(command, cwd)
            if (found := unreviewed(repo, triggers(repo, staged_only=False)))
        }
    except Exception as exc:  # fail closed
        return deny(f"The safety-review gate failed ({exc!r}). Tell the student; "
                    "do not commit until the gate works again.")
    if not pending:
        return 0
    listing = "; ".join(
        f"{p} ({r}) in {repo}" for repo, found in pending.items() for p, r in found.items()
    )
    reason = (
        "Safety review required before this commit: " + listing + ". Run the "
        "lab-safety-reviewer subagent on these files, fix any blocking finding, then "
        "run `python .claude/hooks/safety_review_gate.py mark` from inside that "
        "checkout and commit again. If the student explicitly says to skip the "
        "review, mark with --note \"skipped by the student\"."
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
