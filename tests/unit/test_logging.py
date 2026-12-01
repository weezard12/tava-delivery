"""Logging: what a record may hold, and the log book the log screen reads.

An exception is kept as its type and where it happened. Its text never is: a database error's
text holds the SQL parameters, which are customer details.
"""

import io
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

from teva_delivery.core.logbook import LogBook
from teva_delivery.core.logging import (
    BOOK,
    configure_logging,
    describe_exception,
    exception_text,
    request_id,
    store,
)

SECRET = "דנה לוי, רחוב הרצל 1"


def integrity_error() -> IntegrityError:
    engine = sa.create_engine("sqlite://")
    rows = sa.Table("rows", sa.MetaData(), sa.Column("key", sa.String, unique=True))
    rows.metadata.create_all(engine)
    with pytest.raises(IntegrityError) as raised, engine.begin() as connection:
        connection.execute(rows.insert(), [{"key": SECRET}, {"key": SECRET}])
    engine.dispose()
    assert SECRET in str(raised.value)  # SQLAlchemy's own text has the parameters
    return raised.value


def test_a_database_error_is_described_by_the_schema_only() -> None:
    description = describe_exception(integrity_error())
    assert description["type"] == "sqlalchemy.exc.IntegrityError"
    assert description["database"] == {
        "driver_error": "sqlite3.IntegrityError",
        "sqlite_error": "SQLITE_CONSTRAINT_UNIQUE",
        "message": "UNIQUE constraint failed: rows.key",
    }
    assert description["frames"][-1]["file"].startswith("sqlalchemy/")
    assert SECRET not in json.dumps(description, ensure_ascii=False)
    assert SECRET not in exception_text(description)


class DriverError(Exception):
    def __init__(self, sqlstate: str, primary: str) -> None:
        super().__init__(f"{primary}\nDETAIL: Key (phone)=({SECRET}) already exists.")
        self.sqlstate = sqlstate
        self.diag = SimpleNamespace(
            message_primary=primary,
            table_name="orders",
            column_name=None,
            constraint_name="uq_orders_phone",
            datatype_name="",
        )


@pytest.mark.parametrize(
    ("sqlstate", "primary", "kept"),
    [
        ("23505", 'duplicate key value violates unique constraint "uq_orders_phone"', True),
        ("22001", "value too long for type character varying(30)", True),
        # Other messages can quote a value.
        ("22P02", f'invalid input syntax for type integer: "{SECRET}"', False),
    ],
)
def test_a_postgresql_error_keeps_its_state_and_safe_messages(
    sqlstate: str, primary: str, kept: bool
) -> None:
    error = sa.exc.DBAPIError("INSERT …", {"phone": SECRET}, DriverError(sqlstate, primary))
    database = describe_exception(error)["database"]
    assert database["sqlstate"] == sqlstate
    assert (database["table"], database["constraint"]) == ("orders", "uq_orders_phone")
    assert "column" not in database and "datatype" not in database
    assert ("message" in database) is kept
    assert SECRET not in json.dumps(database, ensure_ascii=False)


def test_our_codes_and_the_cause_are_kept() -> None:
    from teva_delivery.domain.errors import ProviderError

    try:
        try:
            raise ValueError(SECRET)
        except ValueError as inner:
            raise ProviderError("konimbo_unavailable", sent=False) from inner
    except ProviderError as error:
        description = describe_exception(error)
    assert description["code"] == "konimbo_unavailable"
    assert description["cause"]["type"] == "ValueError"
    assert "code" not in description["cause"]
    assert SECRET not in json.dumps(description, ensure_ascii=False)


def into(book: LogBook, name: str) -> logging.Logger:
    """A logger of its own that writes only to ``book``."""
    logger = logging.getLogger(f"tests.book.{name}")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.handlers = [book]
    return logger


def log_failure(logger: logging.Logger) -> None:
    try:
        raise RuntimeError(SECRET)
    except RuntimeError:
        logger.exception("It failed", extra={"event": {"order": "123"}})


def test_text_and_json_logs_never_hold_an_exception_text() -> None:
    logger = logging.getLogger("teva_delivery.test")
    for log_format in ("text", "json"):
        handler = configure_logging("INFO", log_format)
        stream = io.StringIO()
        handler.setStream(stream)  # type: ignore[attr-defined]
        log_failure(logger)
        text = stream.getvalue()
        assert "RuntimeError" in text and "log_failure" in text and '"order": "123"' in text
        assert SECRET not in text
    configure_logging("WARNING", "text")


def test_the_book_keeps_records_across_a_restart(tmp_path: Path) -> None:
    logger = logging.getLogger("teva_delivery.test")
    book = LogBook(tmp_path / "logs")
    configure_logging("INFO", "text", book)
    assert logging.getLogger("uvicorn.error").handlers[-1] is book
    token, mode = request_id.set("req-1"), store.set("safe")
    try:
        logger.info("first")
        log_failure(logger)
    finally:
        request_id.reset(token)
        store.reset(mode)
    logger.warning("third")

    again = LogBook(tmp_path / "logs")
    configure_logging("INFO", "text", again)
    assert book._file is None  # replaced and closed
    logger.info("fourth")
    server = logging.getLogger("uvicorn.error")
    server.setLevel(logging.INFO)  # as Uvicorn sets it in production
    server.info("Application startup complete.")
    server.error("Exception in ASGI application\n")  # the service logged it already
    entries, more = again.read()
    assert [entry["message"] for entry in entries] == [
        "Application startup complete.",
        "fourth",
        "third",
        "It failed",
        "first",
    ]
    assert [entry["id"] for entry in entries] == [5, 4, 3, 2, 1]
    failed = entries[3]
    assert (failed["request_id"], failed["store"], failed["level"]) == ("req-1", "safe", "ERROR")
    assert failed["exception"]["frames"][-1]["function"] == "log_failure"
    assert SECRET not in (tmp_path / "logs" / "teva-delivery.jsonl").read_text()
    assert not more
    configure_logging("WARNING", "text")
    assert not any(handler.get_name() == BOOK for handler in logger.parent.handlers)  # type: ignore[union-attr]


def test_reading_the_book() -> None:
    book = LogBook(None)
    assert not book.kept_in_files
    logger = into(book, "reading")
    for index in range(5):
        logger.info("info %d", index, extra={"request_id": f"req-{index}"})
        logger.error("error %d", index)
    errors, more = book.read(level="ERROR", limit=3)
    assert [entry["message"] for entry in errors] == ["error 4", "error 3", "error 2"]
    assert more
    older, more = book.read(level="ERROR", before=errors[-1]["id"], limit=3)
    assert [entry["message"] for entry in older] == ["error 1", "error 0"]
    assert not more
    assert [entry["message"] for entry in book.read(request="req-2")[0]] == ["info 2"]
    assert [entry["message"] for entry in book.read(search="INFO 3")[0]] == ["info 3"]
    assert len(book.read(level="WARNING")[0]) == 5


def test_the_book_rotates_its_files(tmp_path: Path) -> None:
    book = LogBook(tmp_path, memory=3, file_bytes=400, files=3)
    logger = into(book, "rotation")
    for index in range(20):
        logger.info("entry %d", index)
    book.close()
    names = sorted(path.name for path in tmp_path.iterdir())
    assert names == ["teva-delivery.1.jsonl", "teva-delivery.2.jsonl", "teva-delivery.jsonl"]
    assert sum(path.stat().st_size for path in tmp_path.iterdir()) <= 3 * 400
    again = LogBook(tmp_path, memory=3, file_bytes=400, files=3)
    entries, _ = again.read()
    assert [entry["message"] for entry in entries] == ["entry 19", "entry 18", "entry 17"]
    again.close()


def test_a_folder_that_cannot_be_written_keeps_the_book_in_memory(tmp_path: Path) -> None:
    blocked = tmp_path / "file"
    blocked.write_text("not a folder")
    book = LogBook(blocked / "logs")
    assert not book.kept_in_files
    logger = into(book, "memory")
    logger.warning("kept")
    assert book.read()[0][0]["message"] == "kept"
