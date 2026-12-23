# palmimo-observability

## Overview

OpenTelemetry instrumentation for the Palmimo SDK. It records what the robot does — motions, agent tool calls, safety events, servo faults and servo health metrics. By default it writes OTLP JSON Lines files on the robot itself, with no Collector, network or cloud service. Apps can instead send to an OpenTelemetry Collector running on the robot, which decides where the data goes.

- [Overview](#overview)
- [Code Structure](#code-structure)
- [Development Setup](#development-setup)
  - [Prerequisites](#prerequisites)
  - [Code Style](#code-style)
  - [Getting Started](#getting-started)
  - [Running Tests](#running-tests)
  - [Releasing](#releasing)
  - [Testing on the Robot](#testing-on-the-robot)
  - [Adding a Name](#adding-a-name)
- [Usage](#usage)
  - [Quick Start](#quick-start)
  - [Destinations](#destinations)
  - [Collector on the Robot](#collector-on-the-robot)
  - [Instrumented Classes](#instrumented-classes)
  - [Custom Spans and Events](#custom-spans-and-events)
- [What Is Recorded](#what-is-recorded)
- [Privacy](#privacy)
- [Design Rules](#design-rules)

## Code Structure

| Module | Purpose |
| --- | --- |
| `facade.py` | `InstrumentedPalmimo`: spans for robot methods, plus safety and connection events |
| `tools.py` | `InstrumentedToolSet`: one span per agent tool call |
| `driver.py` | `InstrumentedDynamixelDriver` and the `ServoDriverTelemetry` mixin: servo fault events |
| `api.py` | `span()`, `record_span()`, `@traced` and `emit_app_event()` for your own code |
| `sdk.py` | `configure()` and the destinations `LocalFiles` and `DeviceCollector` |
| `_observer.py` | Turns per-frame robot state changes into events |
| `_attributes.py` | Every span name, event name and attribute key; re-exports `_semconv.py` |
| `_semconv.py` | The names, generated from `model/` (do not edit) |
| `model/` | The telemetry the library emits, declared as a [Weaver](https://github.com/open-telemetry/weaver) registry |

Importing the package depends only on the OpenTelemetry API. Creating an instrumentation class lazily loads the optional SDK to configure telemetry; function helpers alone never configure providers.

## Development Setup

### Prerequisites

- Python 3.12+
- [uv](https://docs.astral.sh/uv/)

### Code Style

- **Formatting and linting:** [ruff](https://docs.astral.sh/ruff/), configured in `pyproject.toml`
- **Pre-commit hooks:** run ruff and basic file checks on every commit

### Getting Started

1. Clone the repository:

   ```bash
   git clone git@github.com:Jizai-inc/palmimo-observability.git
   cd palmimo-observability
   ```

2. Install dependencies, including the `sdk` extra used by the tests:

   ```bash
   uv sync --extra sdk
   ```

3. Install the pre-commit hooks:

   ```bash
   uv run pre-commit install
   ```

   To run them on every file: `uv run pre-commit run --all-files`

### Running Tests

```bash
uv run --extra sdk pytest
```

The tests use a fake servo bus, so no robot is needed.

Tests marked `collector` run the real Collector with `tests/collector/config.yaml`, the robot's default pipeline writing to a temporary folder. They are skipped by default. Download a Collector of the version the Palmimo image ships (0.166.0 today) from the [releases page](https://github.com/open-telemetry/opentelemetry-collector-releases/releases): `otelcol-k8s`, as on the robot, on Linux; `otelcol-contrib` on a Mac, where `otelcol-k8s` has no build. Then:

```bash
OTELCOL_BIN=/path/to/otelcol-contrib uv run --extra sdk pytest -m collector
```

They use `127.0.0.1:4318` and `127.0.0.1:13133`, so stop any other Collector first.

### Releasing

Open a PR that bumps the version in `pyproject.toml` and updates `uv.lock`, then merge it after CI passes. Publish a GitHub Release with the tag `v<version>`: `publish.yml` builds the package, publishes to TestPyPI, runs the smoke test, then waits for approval in the `pypi` environment before publishing the same artifacts to PyPI. Pre-releases stop after the TestPyPI smoke test.

Package releases use `v*` tags and are separate from telemetry schema releases (`schema-v*`).

### Testing on the Robot

Tests marked `hardware` need a real robot and are skipped by default. Copy the repo to the robot, put the robot on the floor, then run on the robot:

```bash
uv run --extra sdk --with "palmimo-sdk[hardware]==0.1.6" pytest -m hardware
```

| Option | Adds |
| --- | --- |
| `--walk` | Walking forward (needs about 30 cm of clear floor) |
| `--display` | Face display check |
| `--speaker` | Speaker check |
| `--robot-port` | Servo bus port, if it is not found automatically |

The telemetry files from the run are kept; their folder is printed at the end.

For checks a person has to do (watching the motions, pulling a cable), record a session and keep the files:

```bash
uv run --extra sdk --with "palmimo-sdk[hardware]==0.1.6" python scripts/record_session.py --hold 30
```

### Adding a Name

Every name the library emits is declared in `model/`, a [Weaver](https://github.com/open-telemetry/weaver) registry. The constants in `_semconv.py`, the tables under [What Is Recorded](#what-is-recorded) and `model/TYPES.md` are generated from it.

1. Declare the attribute, span, event or metric in the YAML under `model/`. If its name is outside the prefixes and names in `model/reserved.json`, add it there too. Brief texts become the README tables; an event or metric also needs `annotations.python` with the constant's `name` and `member_of`.
2. Run `scripts/generate_semconv.sh` and commit what it changes.
3. Use the generated constant, through `_attributes`, where the library emits the name.
4. Add a test that makes the library emit it.

The script needs Weaver 0.29.0 and fails on any other version. Install the pinned, SHA-256-verified binary (Linux x86_64 or macOS arm64), or point `WEAVER` at an existing installation:

```bash
scripts/get_weaver.sh .venv/bin
WEAVER="$PWD/.venv/bin/weaver" scripts/generate_semconv.sh
```

Weaver fetches the upstream registries listed in `model/manifest.yaml` on every run, so it needs network access.

`scripts/check_live_telemetry.py` holds what the library really emits against the registry. It starts Weaver's live-check, sends it the whole test suite and one smoke session, and exits 1 with one line per reason if anything emitted differs from `model/`, a declared name was never emitted, or a signal produced no samples. The rules are in `.weaver.toml` and `policies/live_check/`; the names it holds to the registry are in `model/reserved.json`, and every name `model/` declares must be listed there. It takes about a minute and a half.

```bash
WEAVER=/path/to/weaver uv run --extra sdk python scripts/check_live_telemetry.py --report live-check.json
```

CI checks tests, lint, registry validity, generated files, live telemetry and coverage. It also requires a `schemas/<version>` file, with the manifest's `schema_url`, for the manifest's version, and rejects changes to `model/` when the manifest still names an existing `schema-v<version>` tag; bump `schema_url` in `model/manifest.yaml` before changing a released schema (additions: minor; removals or changes: major, or minor during 0.x). PRs show name and type changes in one comment; fork and Dependabot PRs use the job summary. To prepare a schema release, add `schemas/<version>`, regenerate, commit, then push `git tag schema-v<version>` with `git push origin schema-v<version>`. The tag must match the manifest and sit on `main`. CI attaches the packaged registry and schema file to a draft GitHub Release (a rerun reuses the draft); a maintainer publishes it. Once a tag exists, every change under `model/` needs a version bump, a corrected description included.

### Smoke Test

`scripts/smoke_session.py` records one short session (connect, an app event, a `nod` tool call, a short `run()`, disconnect) through the real file exporters. It then reads `traces.jsonl`, `logs.jsonl` and `metrics.jsonl` back, prints every span, event and metric, and exits 1 if an expected span, event or servo metric is missing or a record is outside the session's trace.

```bash
uv run --extra sdk python scripts/smoke_session.py                      # fake servo bus
uv run --extra sdk python scripts/smoke_session.py --port /dev/ttyUSB0  # on the robot
uv run --extra sdk python scripts/smoke_session.py --collector /var/log/palmimo/telemetry  # through the Collector
```

Output goes to a new temporary folder unless you pass `--output-dir`. With `--collector DIR` it sends through the robot's Collector and checks the files the Collector writes in `DIR`: only this run's records, plus the `host.name` the Collector adds. On the robot it only moves the neck.

## Usage

### Quick Start

Install with the `sdk` extra to send telemetry to the robot's Collector:

```bash
uv add "palmimo-observability[sdk]"
```

```python
from palmimo_observability import InstrumentedDynamixelDriver, InstrumentedPalmimo

robot = InstrumentedPalmimo(driver=InstrumentedDynamixelDriver(port="/dev/ttyUSB0"))
robot.connect()
robot.forward()
robot.run(steps=120)
robot.disconnect()
```

Creating an instrumentation class without provider arguments automatically installs global providers once,
sending to `DeviceCollector()`. If a global tracer provider already exists, no automatic setup runs. Existing global logger
and meter providers are preserved during setup. Providing any provider argument also skips automatic setup for that class. Without the `sdk`
extra, automatic setup logs once at DEBUG and instrumentation remains a no-op.

The first setup in a process, automatic or `configure()`, ends with `gc.freeze()`, so a full garbage collection no longer walks the objects alive at startup and pauses the control loop for much less. An object alive at that point that later becomes part of a garbage cycle is never freed, together with what it then references, including objects created later; call `gc.unfreeze()` to undo the freeze.

`service.name` comes from an explicit `service_name`, then `resource_attributes["service.name"]`,
then `PALMIMO_SERVICE_NAME` (Portal sets this to the
application id `<namespace>.<name>`), then `unknown_service:<script name>` from `sys.argv[0]`. If no script
name is available, the SDK's executable-name fallback is used. Function helpers such as `span()` and
`emit_app_event()` never trigger setup themselves.

### Destinations

`configure(to=...)` decides where telemetry goes. Pass one destination or a list; every record goes to each.

```python
from palmimo_observability.sdk import DeviceCollector, LocalFiles, configure

configure(service_name="my-robot-app")  # DeviceCollector()
configure(service_name="my-robot-app", to=LocalFiles(output_dir="./telemetry"))
configure(service_name="my-robot-app", to=DeviceCollector())  # the robot's Collector
```

| Destination | Writes | Options |
| --- | --- | --- |
| `LocalFiles` | `traces.jsonl`, `logs.jsonl`, `metrics.jsonl`, written by your app | `output_dir` (default `$XDG_STATE_HOME/palmimo/telemetry`, usually `~/.local/state/palmimo/telemetry`), `metrics_export_interval_s` (default `60`) |
| `DeviceCollector` (default) | OTLP/HTTP to the Collector at `127.0.0.1:4318`; the Collector decides where it goes | `metrics_export_interval_s` (default `15`) |

On a robot, send to `DeviceCollector()` only. The Collector already writes local files when Portal's Local destination is on, and every destination you add keeps its own copy of the metric aggregation on the control thread: on a Raspberry Pi 5, each one adds about 0.8 ms to every servo sweep (90 measurements). `LocalFiles` is for running without a robot, against a simulator or a dummy driver; a list of destinations is meant for tests.

`DeviceCollector` has no address option, and `OTEL_EXPORTER_OTLP_*_ENDPOINT` cannot redirect it: an app only says that it sends to the robot's Collector. If the Collector is down, each batch is retried for up to 2 seconds and then dropped. The robot keeps running, and `shutdown()` still returns promptly. DeviceCollector export failures log at WARNING once per process, then at DEBUG across all signals and destinations. Exporters created by your application are unaffected.

Both destinations send histograms as deltas, so each data point's min / max cover one export interval (`DeviceCollector`: 15 seconds, `LocalFiles`: 60). Counters and gauges are cumulative; a gauge keeps reporting its last value. A reader of your own needs the histogram delta preference too (`preferred_temporality={Histogram: AggregationTemporality.DELTA}`), or min / max cover the whole run.

| `configure()` option | Default | Description |
| --- | --- | --- |
| `service_name` | `None` | Application name; falls back to `resource_attributes["service.name"]`, then `PALMIMO_SERVICE_NAME`, then `unknown_service:<script name>` |
| `service_version` | `None` | Your application's version |
| `environment` | `None` | For example `dev` or `demo` |
| `to` | `DeviceCollector()` | One destination or a list |
| `resource_attributes` | `None` | Extra attributes on every record |
| `set_global` | `None` | Also install as the global OpenTelemetry providers, only if none are set yet (a warning is logged when one already is). `None` means `True` when `service_name` is given, `False` otherwise |

When configuring explicitly, call `telemetry.shutdown()` before exit so buffered records are written. Automatically created providers flush at process exit.

Without the globals installed (`set_global=False`, or no `service_name`), pass the providers to each class and helper yourself, for example `InstrumentedPalmimo(tracer_provider=telemetry.tracer_provider, logger_provider=telemetry.logger_provider)` and `InstrumentedDynamixelDriver(port=..., logger_provider=telemetry.logger_provider, meter_provider=telemetry.meter_provider)`.

If your application already sets up OpenTelemetry, skip `configure()`. Everything uses your global providers.

### Collector on the Robot

The Palmimo image installs the upstream `otelcol-k8s` release as the `palmimo-otelcol` systemd service, on every robot, from platform 11 on. A robot that already runs an older image gets it with the platform update in Palmimo Portal.

| What | Where |
| --- | --- |
| Receives | OTLP/HTTP on `127.0.0.1:4318` (loopback only) |
| Adds | `host.name` and `os.type` on every record. Host metrics only when "Device metrics" is turned on in Palmimo Portal (off by default) |
| Writes | `/var/log/palmimo/telemetry/{traces,logs,metrics}.jsonl`, rotated at 32 MB with 8 backups kept up to 14 days (about 0.9 GB at most) |
| Config | `/usr/lib/palmimo/otelcol/config.yaml` by default; once you save telemetry settings in Palmimo Portal, it writes `/var/lib/palmimo/otelcol/config.yaml`, which then takes over |
| Health | `curl 127.0.0.1:13133` |
| Logs | `journalctl -u palmimo-otelcol` |
| Limits | `Nice=10`, `CPUQuota=25%`, `MemoryMax=320M` |

With "Device metrics" on, the Collector adds metrics this library does not declare: `system.*` (CPU, memory, load, filesystem, network, paging, processes, uptime, as chosen in the Portal) and `hw.temperature` for the board's sensors. The latter has the same name as this library's servo temperature gauge but carries `hw.id`, `hw.name`, `hw.parent` and `hw.sensor_location` instead of `hw.type`; filter on `hw.type = servo` to get the servos alone.

The telemetry folder belongs to the `palmimo-otelcol` group (mode `0750`), and the robot's `user` account is in that group.

Where telemetry goes off the robot (an OTLP/HTTP endpoint or more local files) is set in Palmimo Portal, Settings › Telemetry.

### Instrumented Classes

Each class is a drop-in subclass of the SDK class. It takes the same arguments plus `tracer_provider=`, `logger_provider=` and/or `meter_provider=`.

`InstrumentedPalmimo` also closes an open `palmimo.motion` span when the process ends without `disconnect()`: at normal exit (`atexit`), and on SIGTERM, where it flushes for up to 3 seconds and then lets SIGTERM kill the process as it would have. It installs the SIGTERM handler only if SIGTERM still has its default action, so your own handler always wins. Pass `handle_sigterm=False` to opt out.

| Class | Replaces | Adds |
| --- | --- | --- |
| `InstrumentedPalmimo` | `Palmimo` | Spans and safety events |
| `InstrumentedToolSet` | `AgentToolSet` | Tool call spans |
| `InstrumentedDynamixelDriver` | `DynamixelDriver` | Servo fault events and servo metrics |

For agent tool calls:

```python
from palmimo_observability import InstrumentedToolSet

tools = InstrumentedToolSet(robot)
result = await tools.call("nod", {}, tool_call_id="call_123")
```

For another `ServoDriver`, such as a simulator, list the mixin first:

```python
from palmimo_observability import ServoDriverTelemetry


class InstrumentedSimulator(ServoDriverTelemetry, MySimulatorDriver):
    pass
```

### Custom Spans and Events

```python
from opentelemetry.trace import SpanKind
from palmimo_observability import emit_app_event, span, traced

with span("palmimo.stt.transcribe", kind=SpanKind.CLIENT, attributes={"palmimo.stt.model": "whisper-small"}):
    text = transcribe(audio)


@traced("palmimo.cv.detect")
async def detect(frame): ...


emit_app_event("palmimo.app.state_changed", attributes={"palmimo.app.state": "listening"})
```

| Helper | Records |
| --- | --- |
| `span()` | A span with the attributes you pass, and whether it completed, failed or was cancelled |
| `record_span()` | An already-finished interval, recorded as a completed child of the current span if one is active |
| `@traced` | The same, for every call. Default name: `palmimo.app.<function name>`. Works on `async def` |
| `emit_app_event()` | An event linked to the current span. `severity` is `"info"`, `"warn"` or `"error"` |

Pass `start_time` to `span()` when work is still in progress but began earlier. Use `record_span()` when you already have both timestamps. Both helpers take Unix epoch nanoseconds, as returned by `time.time_ns()`.

```python
from palmimo_observability import record_span, span

record_span("palmimo.app.utterance", start_time=speech_start_ns, end_time=speech_end_ns)

with span("palmimo.app.response", start_time=speech_end_ns):
    play_first_audio()
```

Attribute values must be strings, booleans, numbers or lists of one of those. Other values are dropped.

Names starting with a namespace the library uses itself (such as `palmimo.hardware.`, `palmimo.motion.` or `execute_tool`) are reserved; the list is in `model/reserved.json`. Outside those, name your spans, events and attributes as you like: lowercase words joined by `.` and `_`.

## What Is Recorded

**Spans**

<!-- weaver {kind: "spans", items: .registry.spans} -->
| Span | When |
| --- | --- |
| `execute_tool {gen_ai.tool.name}`, `execute_tool` | Each agent tool call |
| `palmimo.motion` | One per motion (`palmimo.motion.name`: `forward`, `wave`, `nod`, …), from its first frame to its end. However many `run()` calls step it, it is one span. Idle gets none. |
| `palmimo.{palmimo.operation.name}` | `connect`, `disconnect`, `wake`, `sleep`, `return_to_neutral`, `perform_dance`, `play_realtime`, `play_keyframes`, `set_expression`, `say`; `limp` while a `limp()` block is active |
<!-- endweaver -->

Each span has `palmimo.outcome`, for example `completed`, `failed` or `cancelled`. A `palmimo.motion` span can also end `replaced` (another motion took over), `tripped` (an overload or rail guard stopped it; status ERROR), `disconnected`, or `aborted` (the process exited or got SIGTERM mid-motion). `palmimo.motion.resumed=true` marks a span that restarts the same motion right after a cancel.

`run()` has no span of its own: one span per 67 ms `run()` call made up 97% of all spans.

**Events**

<!-- weaver {kind: "events", items: [.registry.events[] | select(.annotations.palmimo.signal != "span_event")]} -->
| Event | When |
| --- | --- |
| `palmimo.gaze.target_set` | `look()` sets a new head target (at most once per second) |
| `palmimo.hardware.communication_failed` | A servo bus read raises, or its request reaches no servo (`error.type` `unreached`, as with a loose cable); at most once every 5 seconds per read operation |
| `palmimo.hardware.connection_changed` | The robot connects, fails to connect or disconnects |
| `palmimo.hardware.error_detected` | A servo's error bits change |
| `palmimo.hardware.incident_recorded` | The SDK writes an incident file. Motion name, previous and next describe the fast row of the largest single-axis current, in the dump's lower-case motion names. |
| `palmimo.hardware.limp_changed` | A `limp()` block starts or ends |
| `palmimo.hardware.motor_silent` | A servo stops answering (at most once every 5 seconds per servo; `palmimo.driver.silence_count` counts how often it went silent since the last event) |
| `palmimo.hardware.neck_lock_changed` | The neck lock engages or releases |
| `palmimo.hardware.overload_trip` | A leg overload guard stops a motion |
| `palmimo.hardware.rail_trip` | A power rail guard stops a motion |
| `palmimo.hardware.thermal_transition` | The neck thermal state changes |
| `palmimo.motion.changed` | The current motion changes |
| `palmimo.motion.run_failed` | `run()` or `step()` raised (other than `MotionCancelled`), including while idle. Once at the first failure, then at most once every 10 seconds while it keeps failing, with `palmimo.motion.failure_count`; a new `error.type` emits at once |
| `palmimo.motion.run_recovered` | The first successful frame after `run_failed`: total `palmimo.motion.failure_count` and `palmimo.motion.failure_duration_s` |
| `palmimo.motion.thermal_refused` | `nod()`, `head_shake()` or `look()` is refused because the neck is hot (at most once per second per method; `palmimo.motion.suppressed_refusals` counts the refusals dropped in between) |
<!-- endweaver -->

**Span events**

<!-- weaver {kind: "span_events", items: [.registry.events[] | select(.annotations.palmimo.signal == "span_event")]} -->
| Span event | When |
| --- | --- |
| `palmimo.motion.cancel_requested` | `cancel()` is called; added to the open `palmimo.motion` span and to a `perform_dance` / `play_*` span |
| `palmimo.motion.overload_trip` | A leg overload guard stops a motion; added to the open `palmimo.motion` span |
| `palmimo.motion.rail_trip` | A power rail guard stops a motion; added to the open `palmimo.motion` span |
| `palmimo.tool.cancel_requested` | `cancel_running()` stops the tool call that holds the robot; added to its `execute_tool` span |
<!-- endweaver -->

Driver events from a frame join that frame's motion span.

**Metrics**

<!-- weaver {kind: "metrics", items: .registry.metrics} -->
| Metric | Type | Unit | Attributes | Value |
| --- | --- | --- | --- | --- |
| `hw.errors` | Counter | `{error}` | `error.type`, `hw.id`, `hw.type` | Error bits newly set, for example `error.type=Overload` |
| `hw.temperature` | Gauge | `Cel` | `hw.id`, `hw.type` | Temperature in °C |
| `hw.voltage` | Gauge | `V` | `hw.id`, `hw.type` | Input voltage in V |
| `palmimo.driver.read_failures` | Counter | `{failure}` | `error.type`, `palmimo.driver.operation` | Failed servo bus reads, every one (the event is rate-limited, the counter is not) |
| `palmimo.servo.current` | Histogram | `{raw}` | `hw.id`, `hw.type` | Present current magnitude per export interval, in the servo's raw units (the overload guard's scale) |
| `palmimo.servo.goal_position` | Gauge | `deg` | `hw.id`, `hw.type` | Goal position, in degrees from the servo's neutral tick, same coordinates as palmimo.servo.position. The value the driver was last told to write (clamped to the safe range; before a wave arm's smoothing filter), set at the time of the measured reading. The last reading, kept after reads stop (disconnect, torque off, a silent servo). |
| `palmimo.servo.position` | Gauge | `deg` | `hw.id`, `hw.type` | Measured position, in degrees from the servo's neutral tick: (tick - 2048) * 360 / 4096. The servo's own coordinates: the sign of a joint's direction differs between left and right legs. The last reading, kept after reads stop (disconnect, torque off, a silent servo). |
| `palmimo.servo.position_difference` | Histogram | `deg` | `hw.id`, `hw.type`, `palmimo.motion.name`, `palmimo.servo.direction` | Magnitude of goal minus measured position per export interval, in degrees: a stuck or lagging joint. Not recorded for a servo whose torque is off or that reports a hardware error. Large on an axis whose gain was lowered (after an overload guard's soft return, or a failed cleanup after limp). |
| `palmimo.servo.pwm` | Histogram | `%` | `hw.id`, `hw.type` | Output PWM magnitude per export interval, in percent of full scale: a load indicator. Per interval (15 seconds with DeviceCollector). Only emitted with a servo driver whose reads return pwm (palmimo-sdk with velocity/pwm in ServoTelemetry). |
| `palmimo.servo.trajectory_difference` | Histogram | `deg` | `hw.id`, `hw.type`, `palmimo.motion.name`, `palmimo.servo.direction` | Magnitude of Position_Trajectory minus measured position per export interval, in degrees. Measures the servo's tracking error without the intentional lag of its motion profile. Uses the same recording conditions as palmimo.servo.position_difference and requires a Position_Trajectory reading for the servo. Recording this metric requires an SDK (palmimo-sdk later than 0.2.0) or driver that supplies ServoTelemetry.position_trajectory, so it is absent with older SDKs unless the driver supplies that field. With Profile_Velocity set to 0, the servo has no motion profile and Position_Trajectory immediately equals the written goal, so the two metrics are equal, except on an axis whose goal the driver smooths before writing (the wave arms): position_difference compares with the requested goal and so also includes that smoothing. Much of the error is proportional to speed and load. Compare accuracy and wear over time for the same motion, servo, and gain. Large on an axis whose gain was lowered (after an overload guard's soft return, for example). |
| `palmimo.servo.velocity` | Histogram | `deg/s` | `hw.id`, `hw.type` | Measured angular speed magnitude per export interval, in degrees per second; the direction is dropped, as for current. Per interval (15 seconds with DeviceCollector). Only emitted with a servo driver whose reads return velocity (palmimo-sdk with velocity/pwm in ServoTelemetry). |
| `palmimo.servo.voltage` | Histogram | `V` | `hw.id`, `hw.type` | Input voltage per export interval, in V. The hw.voltage gauge reports the last reading. |
<!-- endweaver -->

Values come from the reads the SDK's safety guards already make, and only while `step()` runs. When the robot is idle, gauges keep reporting the last reading. With `LocalFiles`, each `palmimo.servo.current` line covers its own export interval (60 seconds by default), so its `max` shows spikes between exports. With `DeviceCollector` each histogram data point covers its 15-second interval. A servo that has never answered has no value; once it has, its gauges keep the last value after a disconnect, torque off or silence, and each gauge is set at most once per second per servo (histograms record every read). `palmimo.hardware.incident_recorded` carries the trigger's time from the dump header, while its trace is the operation that noticed the dump. On SIGTERM, `InstrumentedPalmimo` also flushes the providers of its `InstrumentedDynamixelDriver`; a driver instrumented without the facade is not flushed on SIGTERM.

`configure()` also sends the WARNING and above records of the loggers named in `forward_loggers` (default `("palmimo_sdk",)`; children included) as logs without an event name. Your own loggers are not sent unless you name them, because their messages can hold what a user said or showed: `configure(forward_loggers=("palmimo_sdk", "my_app.camera"))`. WARNING records with the same logger and format string are sent at most once every 4 seconds; ERROR and above, the first three, then one a second; the next record sent carries `palmimo.sdk.suppressed_logs`, the number dropped. The body is the formatted message with directories cut (a path keeps its last component, a URL its host and last component; a directory name may hold spaces, the last component is cut at its first space), and file locations are file names only. A logged exception adds `exception.type`, `exception.message` and `exception.stacktrace` (Python's standard traceback text, no variable values, paths shortened to `palmimo_sdk/robot.py` for installed packages and to the file name elsewhere). `Telemetry.shutdown()` stops it, a later `configure()` takes it over, and `configure(forward_loggers=())` sends none.

## Privacy

Never recorded automatically:

- Exception messages and stack traces of spans and events (only the exception class name); the exception message and traceback of a log record from a logger named in `configure(forward_loggers=...)` are sent, with paths cut (see above), until you stop it with `forward_loggers=()`
- Tool arguments and results
- Function arguments and return values
- Spoken text and file contents (only an incident file's name)

To record an exception message deliberately, use the span from `span()`:

```python
with span("palmimo.app.parse") as s:
    try:
        parse(frame)
    except ValueError as exc:
        s.record_exception(exc)
        raise
```

## Design Rules

- **No extra servo reads.** Events come from values the SDK already reads.
- **Telemetry never breaks the robot.** Errors inside the library, including a span processor in your own provider failing when a span starts or ends, are logged at DEBUG and ignored. Results and exceptions from the SDK reach your code unchanged.
- **Instrumentation classes declare telemetry.** Without provider arguments, creating a class automatically configures `DeviceCollector()` once if no global tracer provider exists. Existing globals are never replaced. Function helpers never trigger setup, and explicit `configure()` installs globals when given a `service_name` or `set_global=True`.
