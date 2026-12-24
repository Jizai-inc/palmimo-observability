<!-- Generated from this registry by scripts/generate_semconv.sh. Do not edit. -->
# Declared types

One row per name. Pull request comments show the change in this file, because `weaver registry diff` does not report types, enum values, units or attribute changes.

| Kind | Name | Span kind | Type or instrument | Unit | Enum values | Attributes |
| --- | --- | --- | --- | --- | --- | --- |
| attribute | `hw.temperature` |  | double |  |  |  |
| attribute | `palmimo.connection.state` |  | enum |  | connected, failed, disconnected |  |
| attribute | `palmimo.driver.failure_count` |  | int |  |  |  |
| attribute | `palmimo.driver.operation` |  | string |  |  |  |
| attribute | `palmimo.driver.silence_count` |  | int |  |  |  |
| attribute | `palmimo.gaze.pitch` |  | double |  |  |  |
| attribute | `palmimo.gaze.pitch_deg` |  | double |  |  |  |
| attribute | `palmimo.gaze.suppressed_updates` |  | int |  |  |  |
| attribute | `palmimo.gaze.yaw` |  | double |  |  |  |
| attribute | `palmimo.gaze.yaw_deg` |  | double |  |  |  |
| attribute | `palmimo.hardware.error_bits` |  | int |  |  |  |
| attribute | `palmimo.hardware.error_bits.previous` |  | int |  |  |  |
| attribute | `palmimo.hardware.error_names` |  | string[] |  |  |  |
| attribute | `palmimo.hardware.preexisting` |  | boolean |  |  |  |
| attribute | `palmimo.incident.current_max` |  | int |  |  |  |
| attribute | `palmimo.incident.current_max_motor` |  | string |  |  |  |
| attribute | `palmimo.incident.current_total_max` |  | int |  |  |  |
| attribute | `palmimo.incident.file` |  | string |  |  |  |
| attribute | `palmimo.incident.motion_next` |  | string |  |  |  |
| attribute | `palmimo.incident.schema` |  | string |  |  |  |
| attribute | `palmimo.incident.trigger` |  | string[] |  |  |  |
| attribute | `palmimo.incident.truncated` |  | boolean |  |  |  |
| attribute | `palmimo.incident.voltage_min` |  | double |  |  |  |
| attribute | `palmimo.joints` |  | string[] |  |  |  |
| attribute | `palmimo.limp.active` |  | boolean |  |  |  |
| attribute | `palmimo.motion.failure_count` |  | int |  |  |  |
| attribute | `palmimo.motion.failure_duration_s` |  | double |  |  |  |
| attribute | `palmimo.motion.name` |  | string |  |  |  |
| attribute | `palmimo.motion.previous` |  | string |  |  |  |
| attribute | `palmimo.motion.resumed` |  | boolean |  |  |  |
| attribute | `palmimo.motion.suppressed_refusals` |  | int |  |  |  |
| attribute | `palmimo.neck.lock_active` |  | boolean |  |  |  |
| attribute | `palmimo.neck.thermal_state` |  | string |  |  |  |
| attribute | `palmimo.operation.name` |  | enum |  | connect, disconnect, wake, sleep, return_to_neutral, perform_dance, play_realtime, play_keyframes, set_expression, say, limp, nod, head_shake, look |  |
| attribute | `palmimo.outcome` |  | enum |  | completed, cancelled, rejected, failed, aborted, skipped, replaced, tripped, disconnected |  |
| attribute | `palmimo.overload.channel` |  | string |  |  |  |
| attribute | `palmimo.overload.current_raw` |  | int |  |  |  |
| attribute | `palmimo.overload.samples` |  | int |  |  |  |
| attribute | `palmimo.overload.threshold_raw` |  | int |  |  |  |
| attribute | `palmimo.rail.samples` |  | int |  |  |  |
| attribute | `palmimo.rail.threshold` |  | double |  |  |  |
| attribute | `palmimo.rail.voltage` |  | double |  |  |  |
| attribute | `palmimo.sdk.suppressed_logs` |  | int |  |  |  |
| attribute | `palmimo.sdk.version` |  | string |  |  |  |
| attribute | `palmimo.servo.bus_connected` |  | boolean |  |  |  |
| attribute | `palmimo.servo.direction` |  | enum |  | positive, negative |  |
| attribute | `palmimo.state.previous` |  | string |  |  |  |
| attribute | `palmimo.tool.drives_servos` |  | boolean |  |  |  |
| attribute | `palmimo.tool.long_running` |  | boolean |  |  |  |
| attribute | `palmimo.tool.result.is_error` |  | boolean |  |  |  |
| span | `execute_tool {gen_ai.tool.name} | execute_tool` | internal |  |  |  | error.type (recommended), gen_ai.operation.name (required), gen_ai.tool.call.id (recommended), gen_ai.tool.name (required), gen_ai.tool.type (required), palmimo.outcome (required), palmimo.servo.bus_connected (required), palmimo.tool.drives_servos (recommended), palmimo.tool.long_running (recommended), palmimo.tool.result.is_error (recommended) |
| span | `palmimo.motion` | internal |  |  |  | error.type (recommended), palmimo.motion.name (required), palmimo.motion.resumed (recommended), palmimo.outcome (required), palmimo.servo.bus_connected (required) |
| span | `palmimo.{palmimo.operation.name}` | internal |  |  |  | error.type (recommended), palmimo.motion.name (recommended), palmimo.operation.name (required), palmimo.outcome (required), palmimo.servo.bus_connected (required) |
| event | `palmimo.gaze.target_set` |  |  |  |  | palmimo.gaze.pitch (recommended), palmimo.gaze.pitch_deg (recommended), palmimo.gaze.suppressed_updates (recommended), palmimo.gaze.yaw (recommended), palmimo.gaze.yaw_deg (recommended) |
| event | `palmimo.hardware.communication_failed` |  |  |  |  | error.type (required), palmimo.driver.failure_count (required), palmimo.driver.operation (required) |
| event | `palmimo.hardware.connection_changed` |  |  |  |  | error.type (recommended), palmimo.connection.state (required) |
| event | `palmimo.hardware.error_detected` |  |  |  |  | hw.id (required), hw.type (required), palmimo.hardware.error_bits (required), palmimo.hardware.error_bits.previous (recommended), palmimo.hardware.error_names (recommended), palmimo.hardware.preexisting (recommended) |
| event | `palmimo.hardware.incident_recorded` |  |  |  |  | palmimo.hardware.error_names (recommended), palmimo.incident.current_max (recommended), palmimo.incident.current_max_motor (recommended), palmimo.incident.current_total_max (recommended), palmimo.incident.file (required), palmimo.incident.motion_next (recommended), palmimo.incident.schema (recommended), palmimo.incident.trigger (recommended), palmimo.incident.truncated (recommended), palmimo.incident.voltage_min (recommended), palmimo.motion.name (recommended), palmimo.motion.previous (recommended) |
| event | `palmimo.hardware.limp_changed` |  |  |  |  | palmimo.joints (required), palmimo.limp.active (required) |
| event | `palmimo.hardware.motor_silent` |  |  |  |  | hw.id (required), hw.type (required), palmimo.driver.operation (required), palmimo.driver.silence_count (required) |
| event | `palmimo.hardware.neck_lock_changed` |  |  |  |  | hw.id (required), palmimo.neck.lock_active (required) |
| event | `palmimo.hardware.overload_trip` |  |  |  |  | hw.id (required), hw.type (required), palmimo.motion.name (recommended), palmimo.overload.channel (required), palmimo.overload.current_raw (required), palmimo.overload.samples (required), palmimo.overload.threshold_raw (required) |
| event | `palmimo.hardware.rail_trip` |  |  |  |  | hw.id (required), hw.type (required), palmimo.motion.name (recommended), palmimo.rail.samples (required), palmimo.rail.threshold (required), palmimo.rail.voltage (required) |
| event | `palmimo.hardware.thermal_transition` |  |  |  |  | hw.id (required), hw.state (required), hw.temperature (recommended), hw.type (required), palmimo.neck.lock_active (required), palmimo.state.previous (required) |
| event | `palmimo.motion.changed` |  |  |  |  | palmimo.motion.name (required), palmimo.motion.previous (required) |
| event | `palmimo.motion.run_failed` |  |  |  |  | error.type (required), palmimo.motion.failure_count (required) |
| event | `palmimo.motion.run_recovered` |  |  |  |  | error.type (required), palmimo.motion.failure_count (required), palmimo.motion.failure_duration_s (required) |
| event | `palmimo.motion.thermal_refused` |  |  |  |  | palmimo.motion.suppressed_refusals (recommended), palmimo.neck.lock_active (required), palmimo.neck.thermal_state (required), palmimo.operation.name (required) |
| span_event | `palmimo.motion.cancel_requested` |  |  |  |  |  |
| span_event | `palmimo.motion.overload_trip` |  |  |  |  | hw.id (required), hw.type (required), palmimo.motion.name (recommended), palmimo.overload.channel (required), palmimo.overload.current_raw (required), palmimo.overload.samples (required), palmimo.overload.threshold_raw (required) |
| span_event | `palmimo.motion.rail_trip` |  |  |  |  | hw.id (required), hw.type (required), palmimo.motion.name (recommended), palmimo.rail.samples (required), palmimo.rail.threshold (required), palmimo.rail.voltage (required) |
| span_event | `palmimo.tool.cancel_requested` |  |  |  |  |  |
| metric | `hw.errors` |  | counter | {error} |  | error.type (required), hw.id (required), hw.type (required) |
| metric | `hw.temperature` |  | gauge | Cel |  | hw.id (required), hw.type (required) |
| metric | `hw.voltage` |  | gauge | V |  | hw.id (required), hw.type (required) |
| metric | `palmimo.driver.read_failures` |  | counter | {failure} |  | error.type (required), palmimo.driver.operation (required) |
| metric | `palmimo.servo.current` |  | histogram | {raw} |  | hw.id (required), hw.type (required) |
| metric | `palmimo.servo.goal_position` |  | gauge | deg |  | hw.id (required), hw.type (required) |
| metric | `palmimo.servo.position` |  | gauge | deg |  | hw.id (required), hw.type (required) |
| metric | `palmimo.servo.position_difference` |  | histogram | deg |  | hw.id (required), hw.type (required), palmimo.motion.name (recommended), palmimo.servo.direction (required) |
| metric | `palmimo.servo.pwm` |  | histogram | % |  | hw.id (required), hw.type (required) |
| metric | `palmimo.servo.trajectory_difference` |  | histogram | deg |  | hw.id (required), hw.type (required), palmimo.motion.name (recommended), palmimo.servo.direction (required) |
| metric | `palmimo.servo.velocity` |  | histogram | deg/s |  | hw.id (required), hw.type (required) |
| metric | `palmimo.servo.voltage` |  | histogram | V |  | hw.id (required), hw.type (required) |
| attribute_group | `palmimo.resource` |  |  |  |  | deployment.environment.name (recommended), palmimo.sdk.version (recommended), service.instance.id (recommended), service.name (required), service.version (recommended), telemetry.sdk.language (recommended), telemetry.sdk.name (recommended), telemetry.sdk.version (recommended) |
| attribute_group | `palmimo.span_event` |  |  |  |  | hw.id (recommended), hw.type (recommended), palmimo.motion.name (recommended), palmimo.overload.channel (recommended), palmimo.overload.current_raw (recommended), palmimo.overload.samples (recommended), palmimo.overload.threshold_raw (recommended), palmimo.rail.samples (recommended), palmimo.rail.threshold (recommended), palmimo.rail.voltage (recommended) |
