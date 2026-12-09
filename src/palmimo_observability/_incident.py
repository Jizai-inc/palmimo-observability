"""``palmimo.hardware.incident_recorded``: read the flight recorder's dump off the control thread and report it.

A dump holds up to about 240 fast rows and 36 context rows, too much to parse inside ``step()``. The
reporter takes the time and span context at the moment the path changed, parses on a worker thread, and
emits the event with that time and context. Every pending event is published exactly once: by its
worker, or by :meth:`IncidentReporter.drain` without a summary when the worker is too slow.
"""

from __future__ import annotations

import json
import threading
import time
import weakref
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Final

from opentelemetry import context as otel_context
from opentelemetry._logs import Logger
from palmimo_sdk import describe_hardware_error

from . import _attributes as attrs
from ._attributes import Event
from ._events import Severity, emit_event
from ._safety import never_raises

# The flight recorder's incident format this module knows how to read.
INCIDENT_SCHEMA: Final = "palmimo-incident/1"

# Longest drain() waits for dumps still being read, however long its caller allows.
DRAIN_TIMEOUT_S: Final = 2.0


@dataclass(eq=False)
class _Report:
    path: Path
    timestamp_ns: int
    context: otel_context.Context
    published: bool = False
    thread: threading.Thread | None = field(default=None, repr=False)


_reporters: weakref.WeakSet[IncidentReporter] = weakref.WeakSet()


def drain_all(timeout_s: float) -> None:
    """Wait for the dumps every reporter is still reading, before the providers they emit into are closed."""
    for reporter in list(_reporters):
        reporter.drain(timeout_s)


class IncidentReporter:
    """Emits one ``palmimo.hardware.incident_recorded`` event per dump, with the dump's summary when it can be read."""

    def __init__(self, logger: Logger) -> None:
        self._logger = logger
        self._lock = threading.RLock()
        self._pending: set[_Report] = set()  # reports not yet published: the only state shared with workers
        _reporters.add(self)

    @never_raises
    def report(self, path: Path, *, wait: bool = False) -> None:
        """Call on the thread that noticed the new dump: its time and current span context go on the event.

        *wait* reads the dump on the calling thread instead of a worker: for callers already off the control
        loop (``connect()`` and ``disconnect()``), where the event must exist before they return.
        """
        report = _Report(path, time.time_ns(), otel_context.get_current())
        if wait:
            self._read_and_publish(report)
            return
        with self._lock:
            self._pending.add(report)
        worker = threading.Thread(target=self._read_and_publish, args=(report,), name="palmimo-incident", daemon=True)
        report.thread = worker  # before start(): drain() must find it as soon as the worker can run
        try:
            worker.start()
        except Exception:  # noqa: BLE001 - no thread to read with: the event still goes out
            self._publish(report, {}, report.timestamp_ns)

    @never_raises
    def drain(self, timeout_s: float) -> None:
        """Wait up to *timeout_s* (and :data:`DRAIN_TIMEOUT_S`) for workers; publish what is left without a summary."""
        deadline = time.monotonic() + min(timeout_s, DRAIN_TIMEOUT_S)
        with self._lock:
            waiting = list(self._pending)
        for report in waiting:
            if report.thread is not None and report.thread.is_alive():
                report.thread.join(max(0.0, deadline - time.monotonic()))
        for report in waiting:
            self._publish(report, {}, report.timestamp_ns)

    def _read_and_publish(self, report: _Report) -> None:
        try:
            dump = read_dump(report.path)
        except Exception:  # noqa: BLE001 - the event still goes out, with the file name only
            dump = Dump({}, None)
        self._publish(report, dump.attributes, dump.timestamp_ns or report.timestamp_ns)

    def _publish(self, report: _Report, attributes: dict[str, Any], timestamp_ns: int) -> None:
        with self._lock:
            if report.published:
                return
            report.published = True
            self._pending.discard(report)
        emit_event(
            self._logger,
            Event.INCIDENT_RECORDED,
            Severity.ERROR,
            {attrs.PALMIMO_INCIDENT_FILE: report.path.name, **attributes},  # never the full path
            timestamp_ns=timestamp_ns,
            context=report.context,
        )


@dataclass(frozen=True)
class Dump:
    attributes: dict[str, Any]
    timestamp_ns: int | None  # the trigger's wall-clock time, from the header; None when not readable


def _header_time_ns(header: Mapping[str, Any]) -> int | None:
    try:
        return int(datetime.fromisoformat(str(header["ts"])).timestamp() * 1_000_000_000)
    except (KeyError, ValueError, OverflowError, OSError):
        return None


def read_dump(path: Path) -> Dump:
    """A dump's attributes: the header's, plus the summary when every row parses. Empty when unreadable."""
    try:
        with path.open(encoding="utf-8") as stream:
            header = json.loads(stream.readline())
            if not isinstance(header, dict) or header.get("schema") != INCIDENT_SCHEMA:
                other = str(header.get("schema")) if isinstance(header, dict) else None
                return Dump({attrs.PALMIMO_INCIDENT_SCHEMA: other}, None)
            result = _header_attributes(header)
            try:
                rows = [json.loads(line) for line in stream if line.strip()]
                result.update(_summary_attributes(rows))
            except (ValueError, TypeError, AttributeError, KeyError):
                pass  # a damaged row: keep the header's facts, claim nothing about the window
            return Dump(result, _header_time_ns(header))
    except (OSError, ValueError):
        return Dump({}, None)


def _header_attributes(header: Mapping[str, Any]) -> dict[str, Any]:
    bits = header.get("trigger_bits") or {}
    names = sorted({name for value in bits.values() for name in describe_hardware_error(int(value)).split(",")} - {"-"})
    return {
        attrs.PALMIMO_INCIDENT_SCHEMA: INCIDENT_SCHEMA,
        attrs.PALMIMO_INCIDENT_TRIGGER: [str(motor) for motor in header.get("trigger", [])],
        attrs.PALMIMO_HARDWARE_ERROR_NAMES: names,
        attrs.PALMIMO_INCIDENT_TRUNCATED: bool(header.get("truncated", False)),
    }


def _number(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError(f"not a number: {value!r}")
    return value


def _summary_attributes(rows: list[Any]) -> dict[str, Any]:
    """Summary over the fast rows only (the context rows are 1 Hz and carry the neck as well).

    A row of the wrong shape raises, and the caller drops the whole summary.
    """
    fast = [row for row in rows if isinstance(row, dict) and row.get("kind") == "sample" and row.get("tier") == "fast"]
    axes_of = [row["axes"] for row in fast]
    motions = [str(row["motion"]) for row in fast]
    names = {name for axes in axes_of for name in axes}
    result: dict[str, Any] = {}

    best_current, best_motor, best_current_index = None, None, None
    best_voltage = None
    best_total = None
    for index, axes in enumerate(axes_of):
        currents = {name: _number(axes[name].get("current")) for name in axes}
        for name, value in currents.items():
            if value is not None and (best_current is None or abs(value) > best_current):
                best_current, best_motor, best_current_index = abs(value), name, index
        for sample in axes.values():
            volts = _number(sample.get("voltage"))
            if volts is not None and (best_voltage is None or volts < best_voltage):
                best_voltage = volts
        if names and set(currents) == names and None not in currents.values():
            total = sum(abs(v) for v in currents.values())  # type: ignore[arg-type]
            if best_total is None or total > best_total:
                best_total = total

    if best_current is not None and best_current_index is not None:
        # The motion is read at the single-axis peak, not the total's: a row with a missing axis has no total.
        peak = motions[best_current_index]
        result[attrs.PALMIMO_INCIDENT_CURRENT_MAX] = int(best_current)
        result[attrs.PALMIMO_INCIDENT_CURRENT_MAX_MOTOR] = best_motor
        result[attrs.PALMIMO_MOTION_NAME] = peak
        result[attrs.PALMIMO_MOTION_PREVIOUS] = next(
            (m for m in reversed(motions[:best_current_index]) if m != peak), None
        )
        result[attrs.PALMIMO_INCIDENT_MOTION_NEXT] = next(
            (m for m in motions[best_current_index + 1 :] if m != peak), None
        )
    if best_voltage is not None:
        result[attrs.PALMIMO_INCIDENT_VOLTAGE_MIN] = float(best_voltage)
    if best_total is not None:
        result[attrs.PALMIMO_INCIDENT_CURRENT_TOTAL_MAX] = int(best_total)
    return result
