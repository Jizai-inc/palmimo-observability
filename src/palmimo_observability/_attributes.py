"""Names the library emits, re-exported from the generated :mod:`._semconv`, plus constants that are not names.

The names are generated from ``model/`` into :mod:`._semconv` and re-exported here. What stays
in this file is not a name in the registry: the instrumentation scope, values the library puts
into attributes that upstream defines, and constants the registry has no field for.
"""

from typing import Final

from ._semconv import *  # noqa: F403

SCOPE_NAME: Final = "palmimo_observability"

EXCEPTION_TYPE: Final = "exception.type"


class ErrorType:
    """Low-cardinality ``error.type`` values for failures that are not exceptions."""

    UNKNOWN_TOOL: Final = "unknown_tool"
    INVALID_ARGUMENTS: Final = "invalid_arguments"
    TOOL_ERROR: Final = "tool_error"
    CANCELLED: Final = "cancelled"
    UNREACHED: Final = "unreached"  # a servo read whose request reached no servo
    OVERLOAD_TRIP: Final = "overload_trip"
    RAIL_TRIP: Final = "rail_trip"


FACADE_SPAN_PREFIX: Final = "palmimo."

# Values the library puts into attributes that upstream defines: its enums cannot be extended.
GEN_AI_OPERATION_EXECUTE_TOOL: Final = "execute_tool"
GEN_AI_TOOL_TYPE_FUNCTION: Final = "function"
HW_TYPE_SERVO: Final = "servo"
HW_ID_NECK: Final = "neck"

# Bucket boundaries for |present current|, in the servo's raw units (the overload guard's scale).
SERVO_CURRENT_BUCKETS: Final = (25, 50, 100, 200, 300, 500, 750, 1000, 1250, 1500, 2000)
