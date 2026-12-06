@AGENTS.md

## Claude Code specifics

- Sessions may start here or in the parent folder; both see the same settings,
  rules, skills, agents and auto-memory. That needs three per-PC links, which
  git does not carry (recreate them on a new PC, from the parent folder):
  ```powershell
  New-Item -ItemType Junction -Path LabSoftware\.claude\skills -Target "$PWD\LabSoftware\.agents\skills"
  New-Item -ItemType Junction -Path .claude -Target "$PWD\LabSoftware\.claude"
  Set-Content -Encoding utf8 CLAUDE.md '@LabSoftware/CLAUDE.md'
  ```
  `.claude/settings.local.json` (also untracked) points auto-memory at one
  shared folder.
- Path-scoped rules in `.claude/rules/` load when you touch matching files; keep
  them short and in sync with `AGENTS.md`.
- Read targeted files rather than whole folders.

## Coding cycle: explain → code → verify

Every request that changes code follows these three steps.

1. **Explain** (main session). Before editing: what you understood, the plan,
   the files you will touch and the risks. Keep it to about three lines for small
   edits. Go ahead right away, except stop for the student's OK when the change
   touches hardware behaviour, limits, the saved data format, or is hard to undo.
2. **Code** (main session). Make the edits yourself. Do not delegate coding.
3. **Verify** (subagents):
   1. Run `python .claude/hooks/safety_review_gate.py status` first (instant).
   2. **In parallel**, in one message: `test-runner` on the tests relevant to the
      change, and, only if the gate lists files that NEED REVIEW,
      `lab-safety-reviewer` on those files. Both are read-only, so neither waits
      for the other.
   3. Fix every failure and blocking finding. Run the gate's `mark` only after a
      finished `lab-safety-reviewer` run whose blocking findings are fixed; if a
      fix rewrote logic rather than a line or two, re-run the reviewer on those
      files first.
   4. `test-runner`: the full suite, before the commit. If step 3 changed
      nothing, this can run in step 2 instead of the targeted tests.
   5. Finish with a short report: what was tested, what was not (e.g. Python 3.10,
      real hardware), and a lab checklist when hardware behaviour changed.

   In every step, batch independent tool calls (file reads, searches, git
   queries) into one message instead of running them one after another.

Documentation-only changes skip step 3, apart from a checked diff.

### Subagents and budget

- `test-runner` (Haiku) and `code-scout` (Haiku) need no permission. The only
  agents that run at the same time are `test-runner` and `lab-safety-reviewer` in
  verify step 2, plus `code-scout` alongside main-session reading. Use `code-scout` only for searches across many files or when the student
  asks; normal reading stays in the main session so the student can follow it.
- `lab-safety-reviewer` (Sonnet) runs only when the gate requires it or the
  student asks: never "just to be sure". A PreToolUse hook blocks `git commit`
  while triggering files are unreviewed. If the student explicitly says to skip
  it, run `mark --note "skipped by the student"`.
- Ask first, with a cost estimate, for anything else: other parallel agents,
  any other agent type, Workflows, or agents that write code.
