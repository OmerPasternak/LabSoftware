@AGENTS.md

## Claude Code specifics

- Start sessions in this folder (`LabSoftware/`), so this file, `.claude/rules/`
  and `.claude/skills/` load.
- Path-scoped rules in `.claude/rules/` load when you touch matching files; keep
  them short and in sync with `AGENTS.md`.
- Do not launch subagents or multi-agent workflows without asking first: the
  student's plan budget is tight.
- Read targeted files rather than whole folders.
