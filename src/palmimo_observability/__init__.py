"""OpenTelemetry instrumentation for the Palmimo SDK.

Importing this package depends only on the OpenTelemetry API. Instrumentation
classes automatically configure the robot's Collector when the optional
``[sdk]`` extra is installed and no global tracer provider exists. Function helpers
only use existing providers. Explicit setup lives in :mod:`palmimo_observability.sdk`.
"""

from ._version import __version__
from .api import emit_app_event, record_span, span, traced
from .driver import InstrumentedDynamixelDriver, ServoDriverTelemetry
from .facade import InstrumentedPalmimo
from .tools import InstrumentedToolSet

__all__ = [
    "InstrumentedDynamixelDriver",
    "InstrumentedPalmimo",
    "InstrumentedToolSet",
    "ServoDriverTelemetry",
    "__version__",
    "emit_app_event",
    "record_span",
    "span",
    "traced",
]
