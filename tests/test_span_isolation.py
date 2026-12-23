"""MF2: a failing span pipeline never changes what the robot does.

The OTel SDK does not catch span processor errors, so an app-supplied provider can raise
when a span starts or ends. Every entry point that wraps robot work in a span must still
run that work and hand back the SDK's own result or exception.
"""

import ast
import threading
from pathlib import Path
from typing import Literal

import pytest
from opentelemetry.sdk.trace import ReadableSpan, Span, SpanProcessor, TracerProvider
from palmimo_sdk import MotionCancelled, Palmimo

import palmimo_observability
from palmimo_observability import InstrumentedPalmimo, InstrumentedToolSet, record_span, span, traced

from .fakes import FakeDriver

Phase = Literal["start", "end"]


class ProcessorError(RuntimeError):
    pass


class FailingProcessor(SpanProcessor):
    def __init__(self, phase: Phase) -> None:
        self.phase = phase

    def on_start(self, span: Span, parent_context: object = None) -> None:
        if self.phase == "start":
            raise ProcessorError("on_start")

    def on_end(self, span: ReadableSpan) -> None:
        if self.phase == "end":
            raise ProcessorError("on_end")


@pytest.fixture(params=["start", "end"])
def broken_provider(request: pytest.FixtureRequest) -> TracerProvider:
    provider = TracerProvider()
    provider.add_span_processor(FailingProcessor(request.param))
    return provider


def test_connect_and_disconnect_still_cut_torque(broken_provider: TracerProvider) -> None:
    driver = FakeDriver()
    robot = InstrumentedPalmimo(driver=driver, tracer_provider=broken_provider)

    robot.connect()
    assert driver.is_connected
    robot.disconnect()
    assert not driver.is_connected  # driver.disconnect() is what turns torque off


def test_run_returns_and_cancel_reaches_the_caller(broken_provider: TracerProvider) -> None:
    robot = InstrumentedPalmimo(tracer_provider=broken_provider)
    robot.wave()
    robot.run(steps=3)

    robot.forward()
    threading.Timer(0.2, robot.cancel).start()  # from another thread, as AgentToolSet does
    with pytest.raises(MotionCancelled):
        robot.run(seconds=5)


def test_limp_block_runs_and_its_exception_wins(broken_provider: TracerProvider) -> None:
    robot = InstrumentedPalmimo(driver=FakeDriver(), tracer_provider=broken_provider)
    ran = []
    with robot, pytest.raises(KeyError), robot.limp(["leg_1_yaw"]):
        ran.append(True)
        raise KeyError("app error")
    assert ran == [True]


@pytest.mark.asyncio
async def test_tool_call_returns_its_result(broken_provider: TracerProvider) -> None:
    tools = InstrumentedToolSet(Palmimo(), tracer_provider=broken_provider)
    result = await tools.call("wake_up", {})
    assert not result.is_error
    assert not tools._spans_in_line


def test_app_span_and_traced_pass_results_and_errors_through(broken_provider: TracerProvider) -> None:
    with span("palmimo.app.ok", tracer_provider=broken_provider) as s:
        s.set_attribute("k", 1)  # usable even when the span could not start

    with pytest.raises(ValueError, match="app error"), span("palmimo.app.fail", tracer_provider=broken_provider):
        raise ValueError("app error")

    @traced(tracer_provider=broken_provider)
    def double(x: int) -> int:
        return x * 2

    assert double(21) == 42


def test_record_span_does_not_raise_with_a_broken_provider(broken_provider: TracerProvider) -> None:
    assert record_span("palmimo.app.interval", start_time=1, end_time=2, tracer_provider=broken_provider) is None


def test_every_span_starts_through_isolated_span() -> None:
    """A direct start_as_current_span / start_span skips the isolation above."""
    package = Path(palmimo_observability.__file__).parent
    offenders = []
    for path in sorted(package.rglob("*.py")):
        if path.name == "_spans.py":
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Attribute) and node.attr in {"start_as_current_span", "start_span", "use_span"}:
                offenders.append(f"{path.name}:{node.lineno} .{node.attr}")
    assert not offenders, (
        f"Start spans with _spans.isolated_span(tracer, name, ...) instead: {offenders}. "
        "The OTel SDK lets span processor errors escape, which would break the robot call being traced."
    )
