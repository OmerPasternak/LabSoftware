"""PCO binary (BCD) in-image timestamp: decode for analysis.

With the binary timestamp on, the pco.edge overwrites the first 14 pixels of
row 0 of every image with BCD digits, two per pixel (tens in the high nibble,
ones in the low nibble of the pixel's low byte):

    pixel 0-3   image counter, 8 digits (most significant first)
    pixel 4-5   year (e.g. 20, 26)
    pixel 6-10  month, day, hour, minute, second
    pixel 11-13 microseconds, 6 digits

These pixels are part of the raw payload and are saved unchanged. Analysis
decodes them from a copy read back from the saved file; nothing here writes to
an acquired frame. Times are returned as integer microseconds since
2000-01-01 (camera clock), so frame intervals keep 1 µs resolution.

The layout follows the PCO timestamp description; it must be confirmed on the
lab camera (the triggered ROI report states which time source it used).
"""

from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np

TIMESTAMP_PIXELS = 14
EPOCH = datetime(2000, 1, 1)


def decode_bcd_timestamp(pixels) -> tuple[int, int] | None:
    """Decode ``(counter, time_us)`` from the first 14 pixels of row 0, or None.

    Returns None when the values are not valid BCD or not a valid date (for
    example when the timestamp is off and row 0 holds ordinary image data).
    Accepts the digits in the low byte or, if every low byte is zero, the high
    byte (MSB-aligned data). The input is only read.
    """
    values = [int(v) for v in np.asarray(pixels).ravel()[:TIMESTAMP_PIXELS]]
    if len(values) < TIMESTAMP_PIXELS:
        return None
    if all(v < 256 for v in values):
        octets = values
    elif all(v & 0xFF == 0 for v in values):
        octets = [v >> 8 for v in values]
    else:
        return None
    numbers = []
    for octet in octets:
        high, low = octet >> 4, octet & 0x0F
        if high > 9 or low > 9:
            return None
        numbers.append(high * 10 + low)
    counter = numbers[0] * 10**6 + numbers[1] * 10**4 + numbers[2] * 100 + numbers[3]
    year = numbers[4] * 100 + numbers[5]
    microsecond = numbers[11] * 10**4 + numbers[12] * 100 + numbers[13]
    try:
        stamp = datetime(year, numbers[6], numbers[7], numbers[8], numbers[9], numbers[10])
    except ValueError:
        return None
    return counter, (stamp - EPOCH) // timedelta(microseconds=1) + microsecond
