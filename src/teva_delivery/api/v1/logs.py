"""The log screen: the service's recent log records, for admins (``core/logbook.py``).

A record holds codes, IDs, counts and where an error happened, never customer details, so
an admin can read it and send it on when something fails.
"""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel

from ...core.logbook import LogBook
from ..dependencies import Admin

router = APIRouter()


class LogsView(BaseModel):
    entries: list[dict[str, Any]]
    # Older entries match too: ask again with ``before`` set to the last entry's id.
    more: bool
    # The records are kept in files too, so they outlive a restart.
    kept_in_files: bool


@router.get("/logs")
def logs(
    request: Request,
    actor: Admin,
    level: Literal["INFO", "WARNING", "ERROR"] = "INFO",
    before: Annotated[int | None, Query(ge=1)] = None,
    request_id: Annotated[str | None, Query(pattern=r"^[A-Za-z0-9._-]{1,64}$")] = None,
    search: Annotated[str | None, Query(max_length=100)] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> LogsView:
    book: LogBook = request.app.state.logbook
    entries, more = book.read(
        level=level, before=before, request=request_id, search=search or None, limit=limit
    )
    return LogsView(entries=entries, more=more, kept_in_files=book.kept_in_files)
