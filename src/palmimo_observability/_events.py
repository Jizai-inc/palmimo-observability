"""Named events: log records with a top-level ``EventName``."""

import time
from collections.abc import Mapping
from enum import Enum
from typing import Any

from opentelemetry._logs import Logger, SeverityNumber
from opentelemetry.context import Context

from ._safety import never_raises


class Severity(Enum):
    INFO = SeverityNumber.INFO
    WARN = SeverityNumber.WARN
    ERROR = SeverityNumber.ERROR


@never_raises
def emit_event(
    logger: Logger,
    name: str,
    severity: Severity,
    attributes: Mapping[str, Any] | None = None,
    *,
    timestamp_ns: int | None = None,
    context: Context | None = None,
) -> None:
    """Emit one event. ``None`` attribute values are dropped; the timestamp is always set.

    *timestamp_ns* and *context* default to now and the current context; pass them for an event that is
    emitted later than the thing it reports.

    The SDK leaves ``timeUnixNano`` empty unless a timestamp is passed explicitly.
    The record joins the current span's trace automatically when one is active.
    """
    logger.emit(
        timestamp=time.time_ns() if timestamp_ns is None else timestamp_ns,
        context=context,
        event_name=name,
        severity_number=severity.value,
        severity_text=severity.name,
        attributes={k: v for k, v in (attributes or {}).items() if v is not None},
    )
