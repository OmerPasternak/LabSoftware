---
paths:
  - "**/src/hhg_control/tc_motor/**"
  - "**/src/hhg_control/scan/**"
---

# TC motor (LTA-HS on SMC100CC, COM21)

- Hard travel is 0–40 mm (`HARD_TRAVEL_MM`, `drivers/smc100.py`); the lab
  profile `profiles/TC_motor_LTA-HS_COM21_profile.json` allows targets between 0 and
  40 mm, not 0 or 40 themselves. Never
  widen either beyond what the student has confirmed physically: on 2026-11-30 a
  near-full-stroke profile jammed the stage at about 45 mm.
- Every physical connection uses `lab_settings.load_lab_profile()`; the settle
  time is `lab_settings.MOTOR_SETTLE_S`. One source each, no GUI fields or
  per-window copies.
- A failed `PA` (move) is never retried automatically, and `ST` (stop) is never
  re-sent blindly. Read-only queries may be re-asked within a session (a
  bounded number of tries) because corrupt replies come from a UART framing slip
  on the first reply character.
- A fault or malformed reply latches motion off until the operator resumes.
  Keep one worker owning serial I/O, bounded deadlines, raw-byte evidence and
  cleanup on every exit.
- Keep native controller position separate from verified mm in reports and
  motion decisions.
- Keep motor changes inside `tc_motor/` unless a shared integration change is
  required.
- Details: `tc_motor/docs/motor_smc100.md` (operator guide),
  `motor_serial_evidence.md` (fault diagnosis), `motor_development_handoff.md`.
