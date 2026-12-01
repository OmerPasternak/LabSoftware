"""Offline self-check of the SMC100 bad-reply re-ask logic, runnable from the GUI.

Every case drives the real ``SMC100Motor`` and ``FramedSerialTransport`` code
through an in-memory serial line that replays the lab's captured corrupt
replies. Nothing here opens a port or touches hardware.
"""

import time

from .drivers.base import MotorError, MotorLimits
from .drivers.serial_framing import FramedSerialTransport
from .drivers.smc100 import SafetyProfile, SMC100Motor
from .sequencer import MotorSequencer

# Verbatim lab captures (motor_serial_evidence.md): reply-start framing slips.
LAB_BAD = {
    "TS": bytes.fromhex("B1 D5 05 82 82 82 9A 9A 6A 0A"),
    "TP": bytes.fromhex("91 15 15 CA 72 CA CA CA CA BA 6A 0A"),
    "TE": bytes.fromhex("99 15 6A 0A"),
    "VE": bytes.fromhex("4C D5 05 82 6A 0A"),
}
_VERSION = "SMC - Controller-driver version SELFTEST"
_REPLIES = {"VE": _VERSION, "ZX?": "LTA-HS", "TS": "000033", "TP": "2", "TE": "@",
            "SU?": "0.0001", "VA?": "1", "AC?": "2", "SL?": "0", "SR?": "10",
            "BA?": "0", "BH?": "0"}


class _ScriptedLine(FramedSerialTransport):
    """In-memory READY SMC100 whose replies can be swapped for lab corruption."""

    QUERY_GAP_S = 0.0
    POLL_INTERVAL_S = 0.002
    FIRST_POLL_DELAY_S = 0.002
    DRAIN_QUIET_S = 0.01
    DRAIN_LIMIT_S = 0.2

    def __init__(self):
        super().__init__("COM99")
        self.bad: dict[str, int] = {}
        self.noisy = False
        self.corrupt_every = 0
        self.writes: list[str] = []
        self.replies = dict(_REPLIES)
        self._buffer = bytearray()
        self._status_reads = 0

    def open(self) -> None:
        self._session = True

    def close(self) -> None:
        self._session = None

    def _available(self) -> int:
        if self.noisy:
            self._buffer.extend(b"\x99")
        return len(self._buffer)

    def _read_count(self, count: int, remaining_ms: int) -> bytes:
        chunk = bytes(self._buffer[:count])
        del self._buffer[:count]
        return chunk

    def write(self, command: str) -> None:
        self.writes.append(command)
        self._last_write_at = time.monotonic()
        cmd = command[1:]
        if cmd.startswith("PA"):
            self.replies["TP"] = cmd[2:]
            return
        if cmd.startswith("VA") and cmd != "VA?":
            self.replies["VA?"] = cmd[2:]
            return
        if cmd == "ST":
            return
        if self.corrupt_every and cmd in ("TS", "TP"):
            self._status_reads += 1
            if self._status_reads % self.corrupt_every == 0:
                self.bad[cmd] = self.bad.get(cmd, 0) + 1
        if self.bad.get(cmd, 0):
            self.bad[cmd] -= 1
            self._buffer.extend(LAB_BAD[cmd])
            if self.noisy is None:
                self.noisy = True
            return
        self._buffer.extend(f"1{cmd[:2]}{self.replies[cmd]}\r\n".encode("ascii"))


def _driver(*, profiled=False):
    line = _ScriptedLine()
    profile = (SafetyProfile(MotorLimits(1, 9, 1, 2, 2), _VERSION, "LTA-HS", 0.0001, 0.1, True, True, True)
               if profiled else None)
    return SMC100Motor("COM99", profile=profile, transport_factory=lambda: line), line


def _case_single(command):
    def run():
        driver, line = _driver()
        driver.connect()
        line.writes.clear()
        line.bad[command] = 1
        status = driver.persistent_status()
        expected = ["1TS", "1TS", "1TP"] if command == "TS" else ["1TS", "1TP", "1TP"]
        ok = (status.state_code == "33" and line.writes == expected
              and driver.reply_recovery_count == 1 and not driver.communication_uncertain)
        return ok, f"writes={line.writes}, recoveries={driver.reply_recovery_count}"
    return run


def _case_connect():
    driver, line = _driver()
    line.bad.update({"VE": 1, "TE": 2, "TS": 1})
    driver.connect()
    ok = driver.reply_recovery_count == 3 and not driver.communication_uncertain
    return ok, f"recoveries={driver.reply_recovery_count}"


def _case_te_after_move():
    driver, line = _driver(profiled=True)
    driver.connect()
    line.writes.clear()
    original = line.write

    def write(command):
        if command.startswith("1PA"):
            line.bad["TE"] = 1
        original(command)

    line.write = write
    driver.move_to(3)
    moves = [w for w in line.writes if w.startswith("1PA")]
    ok = len(moves) == 1 and line.writes[-2:] == ["1TE", "1TE"] and not driver.communication_uncertain
    return ok, f"PA writes={len(moves)}, tail={line.writes[-2:]}"


def _case_repeated_latch():
    driver, line = _driver()
    driver.connect()
    line.writes.clear()
    line.bad["TS"] = SMC100Motor.QUERY_ATTEMPTS
    try:
        driver.persistent_status()
    except MotorError:
        pass
    else:
        return False, "repeated bad replies were accepted"
    ok = driver.communication_uncertain and line.writes == ["1TS"] * SMC100Motor.QUERY_ATTEMPTS
    return ok, f"writes={len(line.writes)}, uncertain={driver.communication_uncertain}"


def _case_noisy_latch():
    driver, line = _driver()
    driver.connect()
    line.writes.clear()
    line.bad["TS"] = 1
    line.noisy = None  # Becomes continuous noise after the bad reply.
    try:
        driver.persistent_status()
    except MotorError as error:
        ok = "did not go quiet" in str(error) and line.writes == ["1TS"] and driver.communication_uncertain
        return ok, str(error).splitlines()[0][:120]
    return False, "noisy line was accepted"


def _case_scan():
    driver, line = _driver(profiled=True)
    driver.connect()
    line.corrupt_every = 3
    seq = MotorSequencer(driver, poll_interval_s=0.01)
    reached = [seq.move_to(target, timeout_s=5).position_mm for target in (3, 4, 5)]
    moves = len([w for w in line.writes if w.startswith("1PA")])
    ok = reached == [3, 4, 5] and moves == 3 and driver.reply_recovery_count >= 3
    return ok, f"reached={reached}, PA writes={moves}, recoveries={driver.reply_recovery_count}"


CASES = (
    ("Corrupt TS re-asked", _case_single("TS")),
    ("Corrupt TP re-asked", _case_single("TP")),
    ("Connect survives corrupt VE/TE/TS", _case_connect),
    ("Corrupt TE after move never resends PA", _case_te_after_move),
    ("Four bad replies in a row latch the session", _case_repeated_latch),
    ("Noisy line latches without re-asking", _case_noisy_latch),
    ("Three-target scan with every 3rd reply corrupt", _case_scan),
)


def run_recovery_selftest(cancel) -> list[dict]:
    """Run every case; return per-case results. Raises if any case fails."""
    results = []
    for name, case in CASES:
        if cancel.is_set():
            raise MotorError("Recovery self-check cancelled.")
        try:
            passed, detail = case()
        except Exception as error:
            passed, detail = False, f"{type(error).__name__}: {error}"
        results.append({"case": name, "passed": bool(passed), "detail": detail})
    return results
