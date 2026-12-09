"""Forwards chosen loggers' WARNING and above (by default ``palmimo_sdk``) to OTel logs, through the logs API only.

Not the OTel SDK's ``LoggingHandler`` (deprecated, and it would pull the SDK in here). An exporter's own
failures are logged under ``opentelemetry.*``, so as long as that logger is not one of the chosen ones,
sending a record can never produce another record for this handler.
"""

from __future__ import annotations

import logging
import re
import threading
import time
import traceback
from collections import OrderedDict
from collections.abc import Sequence
from typing import Any, Final

from opentelemetry._logs import Logger, LoggerProvider, SeverityNumber

from . import _attributes as attrs
from ._otel import get_event_logger

SDK_LOGGER_NAME: Final = "palmimo_sdk"

# The same logger and format string repeats while a fault lasts (a failing bus read at 30 Hz). Under the
# SDK's own 5 s re-log interval, so timing jitter does not drop a warning the SDK repeats every 5 s.
LOG_MIN_INTERVAL_S: Final = 4.0

# ERROR and above: the first few of a kind are all news, then one a second. A consumer that raises on every
# camera frame would otherwise send every one of them.
ERROR_BURST: Final = 3
ERROR_MIN_INTERVAL_S: Final = 1.0

# Keys kept for thinning, per level class. A format string is a constant of the code that logs it, so a
# handful of keys is normal; the cap only stops one built per record (an f-string) from growing without
# bound. The least recently used key is forgotten first and starts afresh if it comes back.
MAX_THINNING_KEYS: Final = 256

# Either a URL (scheme://authority/path) or an absolute path (/..., ~/...). A URL keeps its host and last
# component; a path keeps its last component. The URL alternative comes first so the path one never sees it.
# A path starts at a "/" at the start of the text or after a space, quote, bracket, "=", ":", "," or ";", and
# runs over every non-space character. A space continues it only when the next word holds a "/" and does not
# start a new path (up to four such words: "/home/Alice Smith/My Documents/x"), so prose after a path stays.
_PATH_START = r"(?<![^\s\"'=:(\[{<,;])"
_PATH_BODY = r"/\S+(?: (?!/|~/)(?=\S*/)\S+){0,4}"
_TOKEN = re.compile(
    rf"(?<![\w.~-])file://(?P<file>{_PATH_BODY})"
    r"|(?<![\w.~-])(?P<url>[A-Za-z][A-Za-z0-9+.-]*://[^\s/'\"<>()\[\]{},;]*(?:/[^\s/'\"<>()\[\]{},;]+)*)"
    rf"|{_PATH_START}(?P<path>~?{_PATH_BODY})"
)
_URL_HEAD = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://[^/\s]*)(.*)")
_TRAILING_PUNCTUATION = "'\")]}>,.;:!?"
_PACKAGE_PATH = re.compile(r"(?:site|dist)-packages/(.+)")
_FRAME_FILE = re.compile(r'File "([^"]+)"')


def _cut_path(path: str) -> str:
    core = path.rstrip(_TRAILING_PUNCTUATION)
    tail = path[len(core) :]
    name = core.rstrip("/").rsplit("/", 1)[-1]
    return name + tail if name else path


def _cut(match: re.Match[str]) -> str:
    if match["file"] is not None:  # a file URL is a file system path with a scheme in front
        cut = _cut_path(match["file"])
        return match[0] if cut == match["file"] else f"file://.../{cut}"
    if match["url"] is None:
        return _cut_path(match["path"])
    head = _URL_HEAD.match(match["url"])
    assert head is not None  # the URL alternative starts with the same prefix
    segments = [part for part in head[2].split("/") if part]
    return head[0] if len(segments) <= 1 else f"{head[1]}/.../{segments[-1]}"


def strip_paths(text: str) -> str:
    """Cut every path in *text* to its last component and every URL to host and last component.

    A ``file://`` URL is cut like a path and keeps only its scheme (``file://.../dump.jsonl``).

    Limits: text glued to a path without a space is taken as part of it, and the last component is cut at its
    first space, so a final directory name like ``My Documents`` keeps its first word.
    """
    return _TOKEN.sub(_cut, text)


def _short_frame_file(match: re.Match[str]) -> str:
    path = match[1].replace("\\", "/")
    package = _PACKAGE_PATH.search(path)
    return f'File "{package[1] if package else path.rsplit("/", 1)[-1]}"'


def format_stacktrace(exc_info: tuple[Any, Any, Any]) -> str:
    """Python's own traceback text with every path shortened: ``palmimo_sdk/robot.py`` for an installed package,
    a bare file name otherwise, and the message and source lines cut like any other text."""
    lines = traceback.format_exception(*exc_info, limit=-30)  # a recursion error has thousands of frames
    return strip_paths(_FRAME_FILE.sub(_short_frame_file, "".join(lines)))


def _exception_type(exc: BaseException) -> str:
    module = type(exc).__module__
    name = type(exc).__qualname__
    return name if module == "builtins" else f"{module}.{name}"


def _severity(levelno: int) -> SeverityNumber:
    if levelno >= logging.CRITICAL:
        return SeverityNumber.FATAL
    if levelno >= logging.ERROR:
        return SeverityNumber.ERROR
    return SeverityNumber.WARN


def _state(states: OrderedDict[str, list[float]], key: str, initial: list[float]) -> list[float]:
    """The thinning state of *key*, created from *initial*; at most :data:`MAX_THINNING_KEYS` are kept."""
    if key in states:
        states.move_to_end(key)
        return states[key]
    states[key] = initial
    if len(states) > MAX_THINNING_KEYS:
        states.popitem(last=False)
    return initial


class SdkLogForwarder(logging.Handler):
    """Sends the chosen loggers' records as OTel logs without an event name (an event is a named record).

    The message is the formatted text with directories removed. A logged exception adds the standard
    ``exception.*`` attributes, its stack trace with shortened paths. File names are never full paths.
    """

    def __init__(self, logger_provider: LoggerProvider, logger_names: Sequence[str]) -> None:
        super().__init__(level=logging.WARNING)
        self.logger_names = tuple(logger_names)
        self._seen = f"_palmimo_forwarded_{id(self)}"  # a record reaches this handler once per chosen ancestor
        self._logger: Logger = get_event_logger(logger_provider)
        self._thinning_lock = threading.Lock()
        # key -> [time of the last one sent, dropped since]
        self._warnings: OrderedDict[str, list[float]] = OrderedDict()
        # key -> [sent so far, time of the last one sent, dropped since]
        self._errors: OrderedDict[str, list[float]] = OrderedDict()
        self._stopped = threading.Event()

    def emit(self, record: logging.LogRecord) -> None:
        if self._stopped.is_set() or getattr(record, self._seen, False):
            return
        setattr(record, self._seen, True)
        try:
            self._console_fallback(record)
            admitted = self._admit(record)
            if admitted is None:
                return
            dropped = admitted
            attributes: dict[str, Any] = {
                "code.file.path": record.filename,
                "code.function.name": record.funcName,
                "code.line.number": record.lineno,
            }
            if dropped:
                attributes[attrs.PALMIMO_SDK_SUPPRESSED_LOGS] = dropped
            if record.exc_info and record.exc_info[1] is not None:
                attributes["exception.type"] = _exception_type(record.exc_info[1])
                attributes["exception.message"] = strip_paths(str(record.exc_info[1]))
                attributes["exception.stacktrace"] = format_stacktrace(record.exc_info)
            self._logger.emit(
                severity_number=_severity(record.levelno),
                severity_text=record.levelname,
                body=strip_paths(record.getMessage()),
                attributes=attributes,
                timestamp=int(record.created * 1_000_000_000),
            )
        except Exception:  # noqa: BLE001 - logging must never break the robot's control loop
            self.handleError(record)

    def _console_fallback(self, record: logging.LogRecord) -> None:
        """Print to stderr as :data:`logging.lastResort` would have, had this handler not been attached.

        ``Logger.callHandlers`` uses lastResort only when no handler at all took the record; ours counts as one.
        Every record is handed over, thinned or not: the console was never thinned.
        """
        last_resort = logging.lastResort
        if last_resort is None or record.levelno < last_resort.level:
            return
        # Not logging.getLogger(): it takes the module lock, and this runs under the handler's lock, while
        # dictConfig() and shutdown take the two in the opposite order. A plain dict read takes none.
        found = logging.Logger.manager.loggerDict.get(record.name)
        logger: logging.Logger | None = found if isinstance(found, logging.Logger) else logging.root
        while logger is not None:
            if any(not isinstance(handler, SdkLogForwarder) for handler in logger.handlers):
                return
            logger = logger.parent if logger.propagate else None
        last_resort.handle(record)

    def _admit(self, record: logging.LogRecord) -> int | None:
        """None: drop it. Otherwise the number dropped since the last one sent."""
        key = f"{record.name}\0{record.msg}"
        now = time.monotonic()
        with self._thinning_lock:
            if record.levelno < logging.ERROR:
                warning = _state(self._warnings, key, [-LOG_MIN_INTERVAL_S, 0])
                if now - warning[0] < LOG_MIN_INTERVAL_S:
                    warning[1] += 1
                    return None
                dropped, warning[0], warning[1] = int(warning[1]), now, 0
                return dropped
            error = _state(self._errors, key, [0, now, 0])
            if error[0] < ERROR_BURST:
                error[0] += 1
                error[1] = now
                return 0
            if now - error[1] < ERROR_MIN_INTERVAL_S:
                error[2] += 1
                return None
            dropped, error[1], error[2] = int(error[2]), now, 0
            return dropped

    def close(self) -> None:
        # Handler.handle() holds this lock for the whole emit(): taking it waits out a record in flight, so the
        # provider is not shut down under it. Released before super().close(), which takes the logging module
        # lock: the handler lock is never held while taking that one.
        self.acquire()
        try:
            self._stopped.set()
        finally:
            self.release()
        super().close()


_lock = threading.Lock()
_installed: SdkLogForwarder | None = None


def install(logger_provider: LoggerProvider, logger_names: Sequence[str] = (SDK_LOGGER_NAME,)) -> SdkLogForwarder:
    """Forward *logger_names* to *logger_provider*, replacing any earlier forwarder: one handler, no record twice."""
    global _installed
    forwarder = SdkLogForwarder(logger_provider, logger_names)
    with _lock:
        if _installed is not None:
            _remove(_installed)
        for name in forwarder.logger_names:
            logging.getLogger(name).addHandler(forwarder)
        _installed = forwarder
    return forwarder


def detach() -> None:
    """Stop forwarding to whichever provider the last :func:`install` chose."""
    global _installed
    with _lock:
        if _installed is not None:
            _remove(_installed)
            _installed = None


def uninstall(forwarder: SdkLogForwarder) -> None:
    """Stop forwarding to *forwarder*'s provider. A no-op when a later :func:`install` replaced it."""
    global _installed
    with _lock:
        _remove(forwarder)
        if _installed is forwarder:
            _installed = None


def _remove(forwarder: SdkLogForwarder) -> None:
    for name in forwarder.logger_names:
        logging.getLogger(name).removeHandler(forwarder)
    forwarder.close()
