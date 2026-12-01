"""Read-only comparison of the VISA and native (pySerial) serial paths.

Both transports use the same SMC100Motor driver, framing, pacing, bounded re-ask
and validation; only the host serial layer differs. Blocks alternate
VISA, serial, VISA, serial, ... so slow drifts affect both equally. Each block
opens an inspection-only session (no profile: motion is impossible), polls
TS/TP at a fixed minimum interval, records telemetry, and releases the port.
"""

import time

from .drivers.base import MotorError
from .drivers.smc100 import SMC100Motor, telemetry_delta, telemetry_snapshot

TRANSPORT_COMPARE = "transport_comparison"
COMPARE_DEFAULTS = {"block_s": 120.0, "blocks_per_transport": 2, "poll_s": 0.05}
TRANSPORTS = ("visa", "serial")


def _default_motor_factory(resource: str, axis: int, transport: str) -> SMC100Motor:
    return SMC100Motor(resource, axis=axis, profile=None, transport=transport)


def _close_quietly(motor) -> str | None:
    """Release the inspection port; return an error message instead of raising."""
    try:
        if motor.is_connected:
            if motor.can_release_inspection_session:
                motor._release_port_unverified()
            else:
                motor.close()
    except Exception as error:  # Reported per block; the next block still runs.
        return str(error)
    return None


def run_transport_comparison(options: dict, cancel, report: dict, progress, *, motor_factory=None,
                             checkpoint=lambda: None) -> None:
    """Alternate read-only polling blocks on VISA and native serial and summarise them."""
    opts = {**COMPARE_DEFAULTS, **(options or {})}
    resource, axis = opts["resource"], int(opts["axis"])
    block_s, poll_s = float(opts["block_s"]), float(opts["poll_s"])
    blocks = int(opts["blocks_per_transport"])
    if not 0.1 <= block_s <= 3600 or not 0.0 <= poll_s <= 10 or not 1 <= blocks <= 20:
        raise ValueError("Comparison needs 0.1–3600 s blocks, a 0–10 s poll interval and 1–20 blocks per transport.")
    factory = motor_factory or _default_motor_factory
    report["comparison"] = {"resource": resource, "axis": axis, "block_s": block_s, "poll_s": poll_s,
                            "blocks_per_transport": blocks, "blocks": []}
    for index in range(blocks * len(TRANSPORTS)):
        if cancel.is_set():
            raise MotorError("Transport comparison cancelled.")
        transport = TRANSPORTS[index % len(TRANSPORTS)]
        progress(f"Transport comparison: block {index + 1}/{blocks * len(TRANSPORTS)} on {transport}.")
        block = {"transport": transport, "pairs": 0, "error": None}
        report["comparison"]["blocks"].append(block)
        motor = factory(resource, axis, transport)
        try:
            motor.connect()
            before = telemetry_snapshot(motor.telemetry)
            started = time.monotonic()
            deadline = started + block_s
            while time.monotonic() < deadline and not cancel.is_set():
                tick = time.monotonic()
                status = motor.persistent_status()
                if status.is_moving or status.error_code:
                    raise MotorError(f"Comparison requires a stationary, fault-free controller; got {status.state}.")
                block["pairs"] += 1
                delay = min(poll_s - (time.monotonic() - tick), deadline - time.monotonic())
                if delay > 0:
                    cancel.wait(delay)
            block["duration_s"] = time.monotonic() - started
            block["telemetry"] = telemetry_delta(motor.telemetry, before)
        except Exception as error:
            block["error"] = str(error)
            block["telemetry"] = telemetry_snapshot(getattr(motor, "telemetry", {}))
        finally:
            block["close_error"] = _close_quietly(motor)
        checkpoint()
    summary = {}
    for transport in TRANSPORTS:
        rows = [b for b in report["comparison"]["blocks"] if b["transport"] == transport]
        queries = sum(b["telemetry"].get("queries", 0) for b in rows)
        rejected = sum(b["telemetry"].get("rejected_replies", 0) for b in rows)
        seconds = sum(b["telemetry"].get("query_s", 0.0) for b in rows)
        summary[transport] = {
            "blocks": len(rows), "failed_blocks": sum(1 for b in rows if b["error"]),
            "pairs": sum(b["pairs"] for b in rows), "queries": queries, "rejected_replies": rejected,
            "unrecovered_queries": sum(b["telemetry"].get("unrecovered_queries", 0) for b in rows),
            "rejected_per_1000_queries": 1000 * rejected / queries if queries else None,
            "mean_query_s": seconds / queries if queries else None,
        }
    report["comparison"]["summary"] = summary
    progress("Transport comparison: " + "; ".join(
        f"{name}: {row['pairs']} pairs, {row['rejected_replies']} rejected "
        f"({(row['rejected_per_1000_queries'] or 0):.1f}/1000), {row['failed_blocks']} failed blocks"
        for name, row in summary.items()) + ".")
    if any(row["failed_blocks"] for row in summary.values()):
        raise MotorError("Transport comparison finished with failed blocks; see the report.")
