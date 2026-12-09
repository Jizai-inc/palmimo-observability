"""Rate limiting for events that a hardware or caller fault can repeat many times a second."""

import threading
import time


class Throttle:
    """At most one event per *interval_s* per key; counts the calls dropped in between. Thread-safe."""

    def __init__(self, interval_s: float) -> None:
        self._interval_s = interval_s
        self._lock = threading.Lock()
        self._last: dict[str, float] = {}
        self._dropped: dict[str, int] = {}

    def admit(self, key: str = "") -> int | None:
        """None: drop this call. Otherwise: the number of calls dropped since the last admitted one."""
        now = time.monotonic()
        with self._lock:
            last = self._last.get(key)
            if last is not None and now - last < self._interval_s:
                self._dropped[key] = self._dropped.get(key, 0) + 1
                return None
            self._last[key] = now
            return self._dropped.pop(key, 0)

    def clear(self) -> None:
        """Forget every key, e.g. on reconnect: the next call for each is admitted."""
        with self._lock:
            self._last.clear()
            self._dropped.clear()
