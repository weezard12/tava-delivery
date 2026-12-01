"""The log book: the service's recent log records, for an admin to read on the log screen.

It keeps what the service logs (``core/logging.py`` decides what a record may hold: codes,
IDs, counts and an exception's type and frames, never customer details or an error's text).
The newest records are in memory; every record is also appended to JSON-lines files in
``<data_dir>/logs`` (rotated by size), so the screen still shows what happened before a
restart. When the folder cannot be written, the book keeps the records in memory only.
"""

import contextlib
import json
import logging
from collections import deque
from pathlib import Path
from typing import Any, TextIO

from .logging import BOOK, record_entry

FILE = "teva-delivery"
MEMORY = 5000
FILE_BYTES = 2_000_000
FILES = 5
LEVELS = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40, "CRITICAL": 50}


class LogBook(logging.Handler):
    def __init__(
        self,
        directory: Path | None,
        *,
        memory: int = MEMORY,
        file_bytes: int = FILE_BYTES,
        files: int = FILES,
    ) -> None:
        super().__init__(logging.INFO)
        self.set_name(BOOK)
        self.file_bytes = file_bytes
        # The current file first, then the older ones.
        self._paths = (
            [
                directory / (f"{FILE}.jsonl" if index == 0 else f"{FILE}.{index}.jsonl")
                for index in range(max(files, 1))
            ]
            if directory is not None
            else []
        )
        self._entries: deque[dict[str, Any]] = deque(maxlen=memory)
        self._next = 1
        self._file: TextIO | None = None
        self._size = 0
        if directory is not None:
            try:
                directory.mkdir(parents=True, exist_ok=True)
                self._load()
                self._open()
            except OSError:
                self._file = None

    @property
    def kept_in_files(self) -> bool:
        return self._file is not None

    def _load(self) -> None:
        """Read back what the files hold, oldest first, so the screen survives a restart."""
        for path in reversed(self._paths):
            if not path.exists():
                continue
            with path.open(encoding="utf-8", errors="replace") as source:
                for line in source:
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(entry, dict) and isinstance(entry.get("id"), int):
                        self._entries.append(entry)
                        self._next = max(self._next, entry["id"] + 1)

    def _open(self) -> TextIO:
        self._file = self._paths[0].open("a", encoding="utf-8")
        self._size = self._paths[0].stat().st_size
        return self._file

    def _rotate(self) -> TextIO:
        self._close_file()
        self._paths[-1].unlink(missing_ok=True)
        for older, newer in reversed(list(zip(self._paths[1:], self._paths[:-1], strict=True))):
            if newer.exists():
                newer.rename(older)
        return self._open()

    def emit(self, record: logging.LogRecord) -> None:
        # logging.Handler.handle holds self.lock around this call.
        try:
            entry = {"id": self._next, **record_entry(record)}
            line = json.dumps(entry, ensure_ascii=False, default=str) + "\n"
        except Exception:  # noqa: BLE001 - logging must never break the code that logs
            self.handleError(record)
            return
        self._next += 1
        self._entries.append(entry)
        if (target := self._file) is None:
            return
        size = len(line.encode("utf-8"))
        try:
            if self._size and self._size + size > self.file_bytes:
                target = self._rotate()
            target.write(line)
            target.flush()
            self._size += size
        except OSError:
            # The disk is full or gone: keep the records in memory only.
            self._close_file()

    def read(
        self,
        *,
        level: str = "INFO",
        before: int | None = None,
        request: str | None = None,
        search: str | None = None,
        limit: int = 200,
    ) -> tuple[list[dict[str, Any]], bool]:
        """The newest entries first, at ``level`` or above, older than the entry ``before``.
        Returns the entries and whether older ones match too."""
        floor = LEVELS.get(level.upper(), 20)
        needle = search.casefold() if search else None
        self.acquire()
        try:
            entries = list(self._entries)
        finally:
            self.release()
        found: list[dict[str, Any]] = []
        for entry in reversed(entries):
            if before is not None and entry["id"] >= before:
                continue
            if LEVELS.get(str(entry.get("level")), 0) < floor:
                continue
            if request and entry.get("request_id") != request:
                continue
            if needle and needle not in json.dumps(entry, ensure_ascii=False).casefold():
                continue
            if len(found) == limit:
                return found, True
            found.append(entry)
        return found, False

    def _close_file(self) -> None:
        if self._file is not None:
            with contextlib.suppress(OSError):
                self._file.close()
            self._file = None

    def close(self) -> None:
        self.acquire()
        try:
            self._close_file()
        finally:
            self.release()
        super().close()
