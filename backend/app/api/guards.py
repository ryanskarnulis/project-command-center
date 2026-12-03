from __future__ import annotations

from collections.abc import Callable
from typing import TypeVar

from fastapi import HTTPException, status

RowT = TypeVar("RowT")


def trashed_row_or_error(
    trashed: RowT | None,
    active_lookup: Callable[[], object | None],
    *,
    conflict_detail: str,
    absent_detail: str,
) -> RowT:
    """Resolve a purge target, distinguishing "not trashed yet" from "gone".

    Purge only ever touches rows already in trash. When the trashed lookup comes
    back empty, an *active* row with the same id means the caller skipped the
    soft-delete step (409, ``conflict_detail``); no row at all is a plain 404
    (``absent_detail``). ``active_lookup`` is a callable so the second query only
    runs on the error path.
    """
    if trashed is not None:
        return trashed
    if active_lookup() is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=conflict_detail)
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=absent_detail)
