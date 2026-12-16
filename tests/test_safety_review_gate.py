"""The safety-review gate judges the checkout a commit actually runs in.

Builds a throwaway git repository with one linked worktree in ``tmp_path``
(no network, no hardware) and drives the gate's status/mark/hook functions:
- in a worktree, ``status`` and ``mark`` work and the review record lives in
  that worktree's own git folder;
- the commit hook follows ``cd`` and ``git -C`` to the checkout being
  committed, so a worktree commit is gated;
- the hook always still checks the checkouts it checked before (its own and
  the hook folder's), so no misread command is checked less than before;
- a normal checkout keeps its record in ``.git/`` exactly as before.
"""

import importlib.util
import io
import json
import subprocess
from pathlib import Path

import pytest

GATE_FILE = Path(__file__).resolve().parents[1] / ".claude" / "hooks" / "safety_review_gate.py"
GATED = "src/hhg_control/scan/plan.py"


def _git(folder, *args):
    subprocess.run(["git", "-C", str(folder), "-c", "user.name=gate-test",
                    "-c", "user.email=gate-test@example.invalid",
                    "-c", "commit.gpgsign=false", *args],
                   check=True, capture_output=True, text=True)


@pytest.fixture
def gate(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("safety_review_gate_under_test", GATE_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # CI keeps tmp_path inside the project checkout; stop git from finding
    # that outer repository, so "outside" below is really outside any checkout.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    main = tmp_path / "main"
    (main / "src/hhg_control/scan").mkdir(parents=True)
    (main / GATED).write_text("STEP_MM = 0.1\n", encoding="utf-8")
    _git(main, "init", "-q")
    _git(main, "add", "-A")
    _git(main, "commit", "-q", "-m", "initial")
    worktree = tmp_path / "worktree"
    _git(main, "worktree", "add", "-q", "-b", "side", str(worktree))
    # The script's own checkout is the last-resort fallback; point it here.
    monkeypatch.setattr(module, "REPO", main)
    return module, main, worktree


def _hook(module, monkeypatch, capsys, cwd, command):
    """Run the PreToolUse hook; True if it denies the command."""
    capsys.readouterr()
    payload = json.dumps({"cwd": str(cwd), "tool_input": {"command": command}}).encode()
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(payload)))
    assert module.cmd_hook() == 0
    out = capsys.readouterr().out.strip()
    return bool(out) and json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"


def _edit(checkout):
    (checkout / GATED).write_text("STEP_MM = 0.2\n", encoding="utf-8")


def test_status_and_mark_work_inside_a_worktree(gate, monkeypatch, capsys):
    module, main, worktree = gate
    _edit(worktree)
    monkeypatch.chdir(worktree)
    module.cmd_status()
    assert f"NEEDS REVIEW {GATED}" in capsys.readouterr().out
    module.cmd_mark("reviewed in test")
    git_dir = Path(subprocess.run(["git", "-C", str(worktree), "rev-parse", "--absolute-git-dir"],
                                  check=True, capture_output=True, text=True).stdout.strip())
    assert (git_dir / module.MARKER_NAME).is_file()  # the worktree's own git folder
    assert not (main / ".git" / module.MARKER_NAME).exists()  # main checkout untouched
    module.cmd_status()
    assert f"reviewed     {GATED}" in capsys.readouterr().out


@pytest.mark.parametrize("where, command", [
    ("main", 'cd "{worktree}" && git commit -m step'),
    ("main", 'git -C "{worktree}" commit -m step'),
    ("worktree", "git commit -m step"),
    ("main", "Set-Location -Path '{worktree}'; git commit -m step"),
])
def test_commit_hook_gates_the_worktree_being_committed(gate, monkeypatch, capsys, where, command):
    module, main, worktree = gate
    _edit(worktree)
    cwd = main if where == "main" else worktree
    command = command.format(worktree=worktree)
    assert _hook(module, monkeypatch, capsys, cwd, command)  # unreviewed: blocked
    monkeypatch.chdir(worktree)
    module.cmd_mark("reviewed in test")
    assert not _hook(module, monkeypatch, capsys, cwd, command)  # reviewed: allowed
    (worktree / GATED).write_text("STEP_MM = 0.3\n", encoding="utf-8")
    assert _hook(module, monkeypatch, capsys, cwd, command)  # changed after review: blocked again


def test_main_checkout_is_still_checked_when_committing_elsewhere(gate, monkeypatch, capsys):
    """Unreviewed main-checkout work blocks, as before worktree support."""
    module, main, worktree = gate
    _edit(main)
    assert _hook(module, monkeypatch, capsys, main, f'cd "{worktree}" && git commit -m step')
    assert _hook(module, monkeypatch, capsys, main, "git commit -m step")


@pytest.mark.parametrize("command", [
    "(cd ../worktree && git status); git commit -a -m step",  # subshell
    "pushd ../worktree; git status; popd; git commit -a -m step",
    "Push-Location ../worktree; Pop-Location; git commit -a -m step",
    "cd ../worktree || true; cd ../main; git commit -a -m step",
    'echo "cd ../worktree"; git commit -a -m step',
    "git -C ../worktree -C ../main commit -a -m step",  # two -C
    "git -C commit-wt commit -a -m step",  # 'commit' inside a path
    "GIT_DIR=../main/.git GIT_WORK_TREE=../main git commit -a -m step",
    "GIT.EXE commit -a -m step",
])
def test_misread_commands_still_check_the_main_checkout(gate, monkeypatch, capsys, command):
    """Whatever the command does, unreviewed work where the old gate looked blocks."""
    module, main, worktree = gate
    _edit(main)
    assert _hook(module, monkeypatch, capsys, worktree, command)


@pytest.mark.parametrize("command", [
    "git revert --no-commit HEAD",
    "git merge --NO-COMMIT side",
    "git cherry-pick -x --no-commit side",
    "git add notes/commit.txt",
    "git add commit.txt",
    r"git -C C:\logs\commit status",
    "git -C C:/logs/commit-graph log",
    "git status",
])
def test_commands_that_do_not_commit_pass(gate, monkeypatch, capsys, command):
    """The word "commit" in an option or a path is not a commit."""
    module, main, _ = gate
    _edit(main)
    assert not _hook(module, monkeypatch, capsys, main, command)


@pytest.mark.parametrize("command", [
    "git commit -m step",
    "git revert --no-commit HEAD && git commit -m step",
    "git revert --commit HEAD",
    "git commit-tree HEAD^{tree} -m step",
    'git "commit" -m step',
    "git -c alias.ci=commit ci -m step",
    "git -C C:/logs/commit commit -m step",
    "git.exe Commit -m step",
])
def test_real_commits_are_still_gated(gate, monkeypatch, capsys, command):
    module, main, _ = gate
    _edit(main)
    assert _hook(module, monkeypatch, capsys, main, command)


def test_missing_hook_folder_still_checks_the_script_checkout(gate, monkeypatch, capsys):
    module, main, _ = gate
    _edit(main)
    capsys.readouterr()
    payload = json.dumps({"tool_input": {"command": "git commit -m step"}}).encode()
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(payload)))
    module.cmd_hook()
    assert '"deny"' in capsys.readouterr().out


def test_a_gate_failure_blocks_the_commit(gate, monkeypatch, capsys):
    module, main, _ = gate

    def broken(*args, **kwargs):
        raise OSError("git not found")

    monkeypatch.setattr(module, "git", broken)
    assert _hook(module, monkeypatch, capsys, main, "git commit -m step")


def test_normal_checkout_keeps_its_record_in_dot_git(gate, monkeypatch, capsys):
    module, main, _ = gate
    _edit(main)
    monkeypatch.chdir(main)
    assert _hook(module, monkeypatch, capsys, main, "git commit -m step")
    module.cmd_mark("reviewed in test")
    assert (main / ".git" / module.MARKER_NAME).is_file()  # same place as before worktree support
    assert not _hook(module, monkeypatch, capsys, main, "git commit -m step")


def test_unresolvable_targets_still_check_the_usual_checkouts(gate, monkeypatch, capsys, tmp_path):
    module, main, worktree = gate
    _edit(worktree)
    # A variable or a missing folder cannot be followed: the hook folder is still checked.
    assert _hook(module, monkeypatch, capsys, worktree, 'cd "$TARGET" && git commit -m step')
    assert _hook(module, monkeypatch, capsys, worktree, f'cd "{tmp_path / "missing"}" && git commit')
    # Outside any checkout, the script's own checkout is checked, as before.
    _edit(main)
    outside = tmp_path / "outside"
    outside.mkdir()
    assert _hook(module, monkeypatch, capsys, outside, "git commit -m step")


def test_shell_paths_map_git_bash_drives_and_refuse_variables(gate):
    module, main, _ = gate
    assert module.shell_path('"/c/Users/lab"', main, windows=True) == Path("C:/Users/lab")
    assert module.shell_path("sub dir", main, windows=False) == main / "sub dir"
    assert module.shell_path("'$HOME/x'", main) is None
    assert module.shell_path("%USERPROFILE%", main) is None
