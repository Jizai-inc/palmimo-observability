"""Close open ``palmimo.motion`` spans when the process ends without ``disconnect()``.

A span is exported only when it ends, so a 10-minute walk would vanish if the app stopped
mid-walk. Two exits are covered:

* normal interpreter exit (script ends, ``sys.exit``, unhandled exception): an ``atexit`` hook;
* ``SIGTERM`` (``systemctl stop``, ``kill``): Python's default is to die without running
  ``atexit``, so a handler closes the spans, flushes, then re-delivers SIGTERM with the default
  action. The process still dies exactly as it would have: no ``SystemExit``, no ``finally``
  blocks, no change to what the robot does.

The SIGTERM handler is installed only from the main thread and only while SIGTERM still has its
default action: an application that handles SIGTERM itself is left alone (its handler's own
exit path then reaches the ``atexit`` hook). ``kill -9`` and power loss cannot be covered.
"""

from __future__ import annotations

import atexit
import os
import signal
import threading
import time
import weakref
from typing import Final, Protocol

from opentelemetry import metrics

from ._safety import never_raises

# How long the SIGTERM handler waits for exporters before letting the process die.
SIGTERM_FLUSH_TIMEOUT_MS: Final = 3_000


class _Closable(Protocol):
    def _obs_abort_open_spans(self) -> None: ...
    def _obs_flush(self, timeout_millis: int) -> None: ...


_robots: weakref.WeakSet[_Closable] = weakref.WeakSet()
_lock = threading.Lock()
_atexit_registered = False
_sigterm_installed = False
_closed_providers: weakref.WeakSet[object] = weakref.WeakSet()


def mark_closed(provider: object) -> None:
    """Record that the application shut *provider* down: the exit flush must not flush it again."""
    _closed_providers.add(provider)


def is_closed(provider: object) -> bool:
    return provider in _closed_providers


def register(robot: _Closable, *, handle_sigterm: bool) -> None:
    global _atexit_registered, _sigterm_installed
    with _lock:
        _robots.add(robot)
        if not _atexit_registered:
            atexit.register(_on_exit)
            _atexit_registered = True
        if handle_sigterm and not _sigterm_installed:
            _sigterm_installed = _install_sigterm_handler()


def _install_sigterm_handler() -> bool:
    if threading.current_thread() is not threading.main_thread():
        return False  # signal.signal() only works there
    try:
        if signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL:
            return False
        signal.signal(signal.SIGTERM, _on_sigterm)
    except (ValueError, OSError):  # embedded interpreters, restricted platforms
        return False
    return True


def _on_exit() -> None:
    deadline = time.monotonic() + SIGTERM_FLUSH_TIMEOUT_MS / 1000
    robots = list(_robots)
    for robot in robots:
        _abort(robot)
    for robot in robots:
        remaining_millis = max(0, int((deadline - time.monotonic()) * 1000))
        if not remaining_millis:
            break
        _flush(robot, remaining_millis)
    remaining_millis = max(0, int((deadline - time.monotonic()) * 1000))
    if remaining_millis:
        _flush_metrics(remaining_millis)


def _on_sigterm(signum: int, _frame: object) -> None:
    # The handler interrupts the main thread between bytecodes, possibly while it holds a lock the flush needs
    # (a metric being recorded): flushing here would wait on itself. A thread waits for the lock instead,
    # and the join bounds the wait.
    worker = threading.Thread(target=_on_exit, name="palmimo-sigterm-flush", daemon=True)
    try:
        worker.start()
        worker.join(SIGTERM_FLUSH_TIMEOUT_MS / 1000 + 0.5)
    finally:
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)  # die as SIGTERM would have, exit status included


@never_raises
def _abort(robot: _Closable) -> None:
    robot._obs_abort_open_spans()


@never_raises
def _flush(robot: _Closable, timeout_millis: int) -> None:
    robot._obs_flush(timeout_millis)


@never_raises
def _flush_metrics(timeout_millis: int) -> None:
    provider = metrics.get_meter_provider()
    force_flush = getattr(provider, "force_flush", None)
    if callable(force_flush) and not is_closed(provider):
        force_flush(timeout_millis)
