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
- Do not launch subagents or multi-agent workflows without asking first: the
  student's plan budget is tight.
- Read targeted files rather than whole folders.
