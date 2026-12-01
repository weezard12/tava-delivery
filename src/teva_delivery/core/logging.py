"""Process-wide logging: plain text for people or JSON lines for log collectors.

Every record carries the ID of the request it belongs to, so one packing action can be
followed through the service log and matched with the ``X-Request-ID`` response header, and
the mode whose work wrote it (``store``: konimbo, safe, mock or demo).

An exception is logged as its type and where it was raised (file, line, function and that
line of code), never as its text: the text of a database error holds the SQL parameters, and
a provider's error its answer, that is, customer details. A database error adds what names
only the schema (the driver's error, the SQLSTATE, the table, column and constraint).
"""

import json
import logging
import re
import sys
import traceback
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from .logbook import LogBook

LOGGER = "teva_delivery"
STREAM = "teva_delivery"
BOOK = "teva_delivery.book"

request_id: ContextVar[str | None] = ContextVar("request_id", default=None)
store: ContextVar[str | None] = ContextVar("store", default=None)

# Our own error codes (ProviderError, ServiceError) are safe to log; any other text is not.
SAFE_CODE = re.compile(r"[a-z][a-z0-9_]{1,63}")
# SQLite's messages that name only the schema.
SQLITE_MESSAGE = re.compile(
    r"(UNIQUE|NOT NULL|CHECK|FOREIGN KEY) constraint failed(: [\w.,\s]{1,300})?"
    r"|database is locked|no such (table|column): [\w.]{1,120}"
)
# PostgreSQL errors whose primary message names only schema objects and types, never a value.
SAFE_SQLSTATES = frozenset(
    {"22001", "23502", "23503", "23505", "23514", "40001", "40P01", "55P03", "57014"}
)
FRAMES = 15
CAUSES = 3


def describe_exception(error: BaseException, depth: int = 0) -> dict[str, Any]:
    """What can be logged of an exception: its type, our code, the schema-only facts of a
    database error and its frames, with the exception that caused it."""
    entry: dict[str, Any] = {"type": _qualified(type(error))}
    code = getattr(error, "code", None)
    if isinstance(code, str) and SAFE_CODE.fullmatch(code):
        entry["code"] = code
    if database := _database_detail(error):
        entry["database"] = database
    entry["frames"] = [
        {
            "file": _short(frame.filename),
            "line": frame.lineno,
            "function": frame.name,
            "code": (frame.line or "")[:200],
        }
        for frame in traceback.extract_tb(error.__traceback__)[-FRAMES:]
    ]
    cause = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
    if cause is not None and depth < CAUSES:
        entry["cause"] = describe_exception(cause, depth + 1)
    return entry


def exception_text(description: dict[str, Any]) -> str:
    """The description as a traceback-like text for the plain-text log."""
    facts = [f"code={description['code']}"] if "code" in description else []
    facts += [f"{key}={value}" for key, value in description.get("database", {}).items()]
    lines = [description["type"] + (f" ({', '.join(facts)})" if facts else "")]
    for frame in description["frames"]:
        lines.append(f'  File "{frame["file"]}", line {frame["line"]}, in {frame["function"]}')
        if frame["code"]:
            lines.append(f"    {frame['code']}")
    if cause := description.get("cause"):
        lines.append("Caused by: " + exception_text(cause))
    return "\n".join(lines)


def _qualified(kind: type) -> str:
    module = kind.__module__
    return kind.__qualname__ if module == "builtins" else f"{module}.{kind.__qualname__}"


def _short(path: str) -> str:
    for marker in ("/site-packages/", "/src/"):
        if marker in path:
            return path.rsplit(marker, 1)[1]
    return path.rsplit("/", 1)[-1]


def _database_detail(error: BaseException) -> dict[str, str]:
    original = getattr(error, "orig", None)  # SQLAlchemy's DBAPIError wraps the driver's
    if not isinstance(original, BaseException):
        return {}
    detail = {"driver_error": _qualified(type(original))}
    sqlstate = getattr(original, "sqlstate", None)
    if isinstance(sqlstate, str):
        detail["sqlstate"] = sqlstate
    diag = getattr(original, "diag", None)
    for name in ("table_name", "column_name", "constraint_name", "datatype_name"):
        value = getattr(diag, name, None)
        if isinstance(value, str) and value:
            detail[name.removesuffix("_name")] = value[:120]
    primary = getattr(diag, "message_primary", None)
    if sqlstate in SAFE_SQLSTATES and isinstance(primary, str):
        detail["message"] = primary[:300]
    sqlite_name = getattr(original, "sqlite_errorname", None)
    if isinstance(sqlite_name, str):
        detail["sqlite_error"] = sqlite_name
        text = original.args[0] if original.args else None
        if isinstance(text, str) and SQLITE_MESSAGE.fullmatch(text):
            detail["message"] = text
    return detail


class RequestIdFilter(logging.Filter):
    """Tag records with the current request and mode, unless the caller passed them."""

    def filter(self, record: logging.LogRecord) -> bool:
        if getattr(record, "request_id", None) is None:
            record.request_id = request_id.get()
        if getattr(record, "store", None) is None:
            record.store = store.get()
        return True


class NotTwice(logging.Filter):
    """Uvicorn logs again an error the service already logged ("Unhandled error on ..."),
    without its request: the log book keeps the service's line only."""

    def filter(self, record: logging.LogRecord) -> bool:
        return not (
            record.name.startswith("uvicorn")
            and str(record.msg).startswith("Exception in ASGI application")
        )


class TextFormatter(logging.Formatter):
    """One line per record (time, level, message, event, request), and an exception's
    description below it. Built here, not from ``record.exc_text``: another handler may have
    cached the full traceback, with the exception's text, there."""

    def format(self, record: logging.LogRecord) -> str:
        text = f"{self.formatTime(record)} {record.levelname} {record.getMessage()}"
        if isinstance(event := getattr(record, "event", None), dict):
            text += " " + json.dumps(event, ensure_ascii=False, default=str)
        if current := getattr(record, "request_id", None):
            text += f" request={current}"
        if record.exc_info and record.exc_info[1] is not None:
            text += "\n" + exception_text(describe_exception(record.exc_info[1]))
        return text


class JsonFormatter(logging.Formatter):
    """One JSON object per line. Structured ``extra={"event": {...}}`` is kept as is."""

    def format(self, record: logging.LogRecord) -> str:
        return json.dumps(record_entry(record), ensure_ascii=False, default=str)


def record_entry(record: logging.LogRecord) -> dict[str, Any]:
    """A record as the JSON log and the log book keep it."""
    entry: dict[str, Any] = {
        "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
        "level": record.levelname,
        "logger": record.name,
        "message": record.getMessage()[:1000],
    }
    if current := getattr(record, "request_id", None):
        entry["request_id"] = current
    if mode := getattr(record, "store", None):
        entry["store"] = mode
    for key in ("event", "http"):
        if isinstance(value := getattr(record, key, None), dict):
            entry[key] = value
    if record.exc_info and record.exc_info[1] is not None:
        entry["exception"] = describe_exception(record.exc_info[1])
    return entry


def configure_logging(
    level: str = "INFO",
    log_format: Literal["text", "json"] = "text",
    book: LogBook | None = None,
) -> logging.Handler:
    """Send service logs to stderr, which the container runtime collects, and to ``book``
    (the log screen's), when one is given.

    Uvicorn does not log the service's own loggers by default. Calling this again
    replaces the handlers, so the last app created decides the format, level and book.
    """
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter() if log_format == "json" else TextFormatter())
    handler.addFilter(RequestIdFilter())
    handler.set_name(STREAM)

    logger = logging.getLogger(LOGGER)
    _replace_handler(logger, STREAM, handler)
    logger.setLevel(level)
    logger.propagate = False

    # httpx logs every request URL at INFO, and Konimbo's token travels in the URL.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)

    # Uvicorn's own lines go through the same handler: in the same format, and its
    # "Exception in ASGI application" without the exception's text.
    uvicorn = logging.getLogger("uvicorn")
    for existing in list(uvicorn.handlers):
        uvicorn.removeHandler(existing)
    uvicorn.addHandler(handler)

    if book is not None:
        book.addFilter(RequestIdFilter())
        book.addFilter(NotTwice())
    # The log screen shows the service's records and Uvicorn's (start, stop, its errors).
    _replace_handler(logger, BOOK, book)
    _replace_handler(logging.getLogger("uvicorn.error"), BOOK, book)
    return handler


def _replace_handler(logger: logging.Logger, name: str, handler: logging.Handler | None) -> None:
    for existing in list(logger.handlers):
        if existing.get_name() == name:
            logger.removeHandler(existing)
            if existing is not handler and name == BOOK:
                existing.close()
    if handler is not None:
        logger.addHandler(handler)
