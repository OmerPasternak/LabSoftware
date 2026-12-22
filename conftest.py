"""Keep every offline test away from the real instruments.

``None`` in ``sys.modules`` makes ``import`` fail as if the package were not
installed (as on CI), so no test, and no worker thread that outlives its test,
can open the camera or COM21 on a PC where the SDKs and instruments are present.
This runs before any test module is imported. Tests that need an SDK install
their own stub. Do not weaken it: the program itself only knows real instruments.
"""

import sys

for _instrument_library in ("pco", "pyvisa", "serial"):
    sys.modules[_instrument_library] = None
