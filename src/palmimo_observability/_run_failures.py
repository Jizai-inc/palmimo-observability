"""Turns a run of identical ``run()`` / ``step()`` failures into a few events instead of one per frame.

A loose servo cable makes every frame fail, about 15 times a second, until someone fixes it.
One event per failure would be ~4,500 identical records for a 5-minute outage. Instead:

* the first failure emits ``palmimo.motion.run_failed`` at once (``failure_count`` 1);
* while it keeps failing, at most one ``run_failed`` per interval, carrying how many failed in it;
* a different ``error.type`` is new information: it emits at once (after flushing the old count);
* the first success emits ``palmimo.motion.run_recovered`` with the total and the duration.

Summing ``failure_count`` over ``run_failed`` gives every failure up to the last summary;
``run_recovered`` carries the full total. Only the thread driving the robot calls this.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Final

from opentelemetry._logs import Logger

from . import _attributes as attrs
from ._attributes import Event
from ._events import Severity, emit_event
from ._safety import never_raises

# While run() keeps failing: at most one run_failed event per interval.
RUN_FAILED_EVENT_MIN_INTERVAL_S: Final = 10.0


class RunFailures:
    def __init__(
        self,
        logger: Logger,
        interval_s: float = RUN_FAILED_EVENT_MIN_INTERVAL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._logger = logger
        self._interval_s = interval_s
        self._clock = clock
        self._error_type: str | None = None  # None: not failing
        self._started = 0.0
        self._last_event = 0.0
        self._total = 0
        self._pending = 0  # failures since the last run_failed event

    @property
    def failing(self) -> bool:
        return self._error_type is not None

    @never_raises
    def failure(self, error_type: str) -> None:
        now = self._clock()
        if self._error_type is None:
            self._error_type, self._started, self._total = error_type, now, 0
        elif error_type != self._error_type:
            self._flush()
            self._error_type = error_type
        else:
            self._total += 1
            self._pending += 1
            if now - self._last_event >= self._interval_s:
                self._flush()
            return
        self._total += 1
        self._pending = 1
        self._flush()

    @never_raises
    def success(self) -> None:
        if self._error_type is None:
            return
        emit_event(
            self._logger,
            Event.RUN_RECOVERED,
            Severity.INFO,
            {
                attrs.ERROR_TYPE: self._error_type,
                attrs.PALMIMO_MOTION_FAILURE_COUNT: self._total,
                attrs.PALMIMO_MOTION_FAILURE_DURATION: round(self._clock() - self._started, 3),
            },
        )
        self._error_type, self._total, self._pending = None, 0, 0

    def _flush(self) -> None:
        if self._pending == 0:
            return
        emit_event(
            self._logger,
            Event.RUN_FAILED,
            Severity.ERROR,
            {attrs.ERROR_TYPE: self._error_type, attrs.PALMIMO_MOTION_FAILURE_COUNT: self._pending},
        )
        self._pending = 0
        self._last_event = self._clock()
