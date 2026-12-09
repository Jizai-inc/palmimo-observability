"""Failure isolation: telemetry code must never change what the robot does."""

import functools
import logging
from collections.abc import Callable

_logger = logging.getLogger("palmimo_observability")


def never_raises[**P, R](func: Callable[P, R]) -> Callable[P, R | None]:
    """Run a telemetry helper; on any error, log it at DEBUG and return ``None``.

    Use it on code that only *records* things. Never wrap the SDK call being
    observed with it: that call's own exceptions must reach the caller unchanged.
    """

    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R | None:
        try:
            return func(*args, **kwargs)
        except Exception:  # noqa: BLE001 - isolation is the point
            _logger.debug("palmimo_observability: %s failed", func.__qualname__, exc_info=True)
            return None

    return wrapper
