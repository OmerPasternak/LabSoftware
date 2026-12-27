"""A bounded, optional display handoff that never waits for the GUI."""

from threading import Lock


class MeasurementPreview:
    """Offer an owned raw frame by reference; copy only on the display thread.

    There is at most one pending frame. SDK retrieval never copies pixels,
    renders, waits for acknowledgement, or calls user/Qt code here. Busy or
    contended display offers are skipped; acquisition frames are never skipped.
    """

    def __init__(self):
        self._lock = Lock()
        self._pending = None
        self.last_error = None  # why the camera reader failed; stays set
        self._error_shown = False

    def offer(self, images, metadata):
        """Retain the newest frame of an owned batch if the slot is available."""
        if self._pending is not None or not self._lock.acquire(blocking=False):
            return
        try:
            if self._pending is None:
                self._pending = (images[-1], metadata[-1])
        finally:
            self._lock.release()

    def report_error(self, error):
        """Leave the reason the camera reader stopped, for the display thread.

        The measurement itself ends later: images still in memory are saved
        first, which can take long on the slow disk that caused the error.
        """
        self.last_error = str(error)
        self._error_shown = False  # a benchmark uses one object for several runs

    def take_error(self):
        """Return the reported reason once, or None (display thread only)."""
        if self.last_error is None or self._error_shown:
            return None
        self._error_shown = True
        return self.last_error

    def take(self):
        """Detach display pixels/metadata while keeping new offers suppressed."""
        import copy
        with self._lock:
            pending = self._pending
            if pending is None:
                return None
            try:
                return pending[0].copy(), copy.deepcopy(pending[1])
            finally:
                self._pending = None
