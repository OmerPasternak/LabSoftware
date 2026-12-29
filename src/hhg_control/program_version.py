"""Which version of this program is running: the short git commit of its checkout."""

from __future__ import annotations

from pathlib import Path

from .project_paths import project_root

UNKNOWN = "unknown"


def read_program_version(root: Path | None = None) -> str:
    """Return the first 7 characters of the checked-out commit, or ``"unknown"``.

    Reads git's own small text files instead of starting git, which the lab PC
    may not have on its PATH (GitHub Desktop brings its own). Edits that were
    never committed cannot be seen here. Never raises: a measurement must not
    depend on it.
    """
    try:
        git = (root or project_root()) / ".git"
        if git.is_file():  # a linked worktree: "gitdir: <folder>"
            git = (git.parent / git.read_text(encoding="utf-8").partition(":")[2].strip()).resolve()
        common = git
        if (git / "commondir").is_file():
            common = (git / (git / "commondir").read_text(encoding="utf-8").strip()).resolve()
        head = (git / "HEAD").read_text(encoding="utf-8").strip()
        if head.startswith("ref:"):
            name = head[4:].strip()
            loose = [folder / name for folder in (git, common) if (folder / name).is_file()]
            if loose:
                head = loose[0].read_text(encoding="utf-8").strip()
            else:
                packed = (common / "packed-refs").read_text(encoding="utf-8").splitlines()
                head = next(line.split()[0] for line in packed if line.endswith(" " + name))
        return head[:7] if len(head) >= 40 and all(c in "0123456789abcdef" for c in head) else UNKNOWN
    except (OSError, RuntimeError, ValueError, StopIteration):
        return UNKNOWN


# Read once when the program starts: a "git pull" while it runs does not change the running code.
PROGRAM_VERSION = read_program_version()
