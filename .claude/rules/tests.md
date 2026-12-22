---
paths:
  - "**/tests/**"
  - "**/src/hhg_control/tc_motor/tests/**"
---

# Offline tests (must pass on a clean Windows CI runner)

- CI installs only `.[test]`: no `pco`, no pyvisa, no hardware. Patch the module
  attribute the code uses, and also stub SDK imports, distribution-version
  lookups and device discovery reached by the test.
- Fake instruments live in `tests/fakes/`. The root `conftest.py` blocks `pco`,
  pyvisa and pyserial for every test, because the program only knows the real
  instruments: never remove or bypass it.
- Never assume `tmp_path` or the checkout is on C: (GitHub's runner uses D:).
  Mock drive identity and free space; keep real writes small and in temp
  folders.
- Synchronize threads with explicit events and bounded waits; release gates and
  join workers in `finally`.
- No strict `elapsed >= sleep` asserts: use a controlled clock or a justified
  tolerance. Python 3.10 on CI has failed by about 1 ms.
- Never skip a test or weaken a production check to get green.
- Full history: `docs/ci_lessons.md`.
