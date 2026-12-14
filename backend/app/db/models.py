from __future__ import annotations

import enum
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    CheckConstraint,
    Connection,
    ForeignKey,
    Index,
    String,
    event,
    func,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from app.db import fts


class Base(DeclarativeBase):
    pass


def utcnow() -> datetime:
    """Timezone-aware UTC now — the app's single timestamp representation.

    ``func.now()`` writes naive strings on SQLite while the soft-delete/review
    stamps were already aware; mixing the two shapes made serialized JSON
    ambiguous (JS parses the naive form as local time). All Python-side writes go
    through this. ``server_default=func.now()`` stays on the columns purely so
    the DDL is unchanged (no migration); the ORM default always wins on insert.
    """
    return datetime.now(UTC)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(default=utcnow, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        default=utcnow, onupdate=utcnow, server_default=func.now()
    )


class SoftDeleteMixin:
    deleted_at: Mapped[datetime | None] = mapped_column(default=None)


class TaskWorkflowStatus(enum.StrEnum):
    open = "open"
    in_progress = "in_progress"
    done = "done"


class TaskPriority(enum.StrEnum):
    low = "low"
    medium = "medium"
    high = "high"
    urgent = "urgent"


class Project(Base, TimestampMixin, SoftDeleteMixin):
    __tablename__ = "projects"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    description: Mapped[str | None] = mapped_column(default=None)
    system_key: Mapped[str | None] = mapped_column(default=None, unique=True)
    # Closed = archived-but-visible-on-request: hidden from the board and
    # pickers, tasks untouched, reversible anytime (unlike the trash).
    closed_at: Mapped[datetime | None] = mapped_column(default=None)
    # Manual board/sidebar position; ties broken by id so new projects
    # (sort_order 0 until first reorder) keep creation order.
    sort_order: Mapped[int] = mapped_column(default=0, server_default="0")

    tasks: Mapped[list[Task]] = relationship(
        back_populates="project", foreign_keys="Task.project_id"
    )

    @property
    def is_protected(self) -> bool:
        return self.system_key is not None


class Task(Base, TimestampMixin, SoftDeleteMixin):
    __tablename__ = "tasks"
    # Read-path indexes (Sprint 29 hardening). Profiled against the real service
    # queries, not the raw column list, to avoid dead write-overhead:
    #   * ``deleted_at`` serves the active-task list and search
    #     (``deleted_at IS NULL``) plus the trash queries'
    #     ``deleted_at IS NOT NULL`` scan.
    #   * ``project_id``, ``parent_task_id``, ``recurrence_id`` each back a
    #     frequent equality filter (project scoping, subtree/children fetch,
    #     recurrence-series lookup) with no shared leading column, so each gets
    #     its own single-column index.
    # ``workflow_status`` is intentionally NOT indexed: it is never a SQL filter
    # (effective status is rolled up in Python), so an index on it would only add
    # write cost. Add one here if a SQL ``WHERE workflow_status`` ever lands.
    __table_args__ = (
        Index("ix_tasks_deleted_at", "deleted_at"),
        Index("ix_tasks_project_id", "project_id"),
        Index("ix_tasks_parent_task_id", "parent_task_id"),
        Index("ix_tasks_recurrence_id", "recurrence_id"),
        # A recurring series holds at most ONE live occurrence per due date. The
        # service layer guards this (task_recurrence.find_live_occurrence_on), but
        # the invariant is load-bearing enough to belong in the schema: the paths
        # that can breach it — a re-completion racing a skip, or restoring a
        # trashed occurrence whose date a replacement has taken — are exactly the
        # ones an application-level check gets wrong. Partial, so soft-deleted
        # history (the whole point of the trash) and non-recurring tasks are
        # exempt.
        Index(
            "uq_tasks_active_occurrence",
            "recurrence_id",
            "due_date",
            unique=True,
            sqlite_where=text("recurrence_id IS NOT NULL AND deleted_at IS NULL"),
            postgresql_where=text("recurrence_id IS NOT NULL AND deleted_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    # NOT NULL: every task is filed. The service layer has coerced a missing
    # project to General since Sprint 6/7 (``tasks._default_project_id``); the
    # column stopped being nullable in 93bfbc8f40ab so unfiled is unrepresentable
    # rather than merely unlikely. No ``default`` — callers go through the
    # service layer, which always resolves one.
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"))
    # Self-referential nesting (Sprint 7 task-model slice). A null parent is a
    # top-level task; cycle prevention (no A->B->A) lives in services/tasks.py,
    # not the DB. Soft-deleting a parent cascade-soft-deletes its subtree.
    parent_task_id: Mapped[int | None] = mapped_column(ForeignKey("tasks.id"), default=None)
    title: Mapped[str]
    description: Mapped[str | None] = mapped_column(default=None)
    workflow_status: Mapped[TaskWorkflowStatus] = mapped_column(default=TaskWorkflowStatus.open)
    priority: Mapped[TaskPriority] = mapped_column(default=TaskPriority.medium)
    due_date: Mapped[date | None] = mapped_column(default=None)
    # Day-plan snooze (Focus page "defer"). The scheduler skips this task while
    # deferred_until is after the plan's target date; nothing else reads it.
    # Null = not deferred.
    deferred_until: Mapped[date | None] = mapped_column(default=None)
    # Rough effort estimate (Sprint 7 task-model slice). Stored as whole minutes;
    # the UI maps it to human labels. Feeds future scheduling/kanban (not built).
    estimated_minutes: Mapped[int | None] = mapped_column(default=None)
    # What the work actually took, in whole minutes (issue #318). Written only
    # by ``services.tasks.mark_done`` when the completing caller timed it (the
    # mobile Focus clock); null = never timed. Kept across a reopen — it still
    # describes effort spent — and overwritten by the next timed completion.
    # Never copied onto a recurrence's next occurrence.
    actual_minutes: Mapped[int | None] = mapped_column(default=None)
    # Recurrence (Sprint 9L). ``repeat_interval`` is a JSON blob shaped
    # ``{"unit": "day"|"week"|"month", "every": 1-12}`` (null = non-recurring);
    # JSON avoids integer-drift on month math. ``recurrence_id`` is a shared
    # UUID chaining a series so "edit all future" and "skip" can target the
    # right rows without a join table. Both are pure persistence — the
    # next-occurrence logic lives in services/tasks.py.
    repeat_interval: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    recurrence_id: Mapped[str | None] = mapped_column(String(36), default=None)
    # Set when a task is cascade-soft-deleted because its PROJECT was deleted
    # (services/projects.soft_delete_project). Lets restore_project bring back
    # exactly the set it removed — not tasks the user trashed independently.
    # Cleared when the task is restored. Null = trashed on its own (or active).
    deleted_with_project_id: Mapped[int | None] = mapped_column(
        ForeignKey("projects.id"), default=None
    )
    # Set when a task is cascade-soft-deleted because an ANCESTOR task was
    # trashed (services/tasks.soft_delete_task). Holds the id of the root the
    # user/agent actually trashed — flat, not one level up — so
    # ``task_trash.restore_task_subtree`` can bring back exactly the set that one
    # delete removed and leave descendants that were already in the trash
    # beforehand where they are. Cleared on any restore. Null = trashed on its
    # own (or active).
    #
    # Deliberately a plain Integer, not a ForeignKey: purging destroys rows, and
    # an FK would either block or cascade in ways the purge traversal (which is
    # project-scoped, see ``task_trash._deleted_subtree_depth_first``) doesn't
    # control. Standing in for the missing FK, ``task_trash.purge_task`` clears
    # this marker on every surviving row that names a row it destroys: ids are
    # plain rowids and get recycled, so a marker outliving its root would later
    # match an unrelated new task and pull foreign trash into that task's subtree
    # restore (issue #251).
    deleted_with_task_id: Mapped[int | None] = mapped_column(default=None)
    # Set when this occurrence was SKIPPED (services/task_recurrence.skip_occurrence)
    # rather than trashed normally. Both paths set ``deleted_at``; only this marker
    # tells them apart, and ``restore_task`` branches on it: a skip restores by
    # rolling the series back to this date, an ordinary delete restores in place.
    # Cleared on restore. Null = ordinary soft delete (or active).
    skipped_at: Mapped[datetime | None] = mapped_column(default=None)
    # Set when un-skipping this row's occurrence made it obsolete (issue #457).
    # Restoring a skipped occurrence whose series already has a live successor
    # rewinds that successor onto the skipped date instead of reviving this row,
    # whose checklist the skip had already cloned forward. The original
    # occurrence and its trashed subtree stay soft-deleted (no hard deletes),
    # stamped with this so they leave the Tasks trash and refuse a restore that
    # would duplicate the series. Only the un-skip's own Undo clears it. Null =
    # an ordinary row.
    superseded_at: Mapped[datetime | None] = mapped_column(default=None)

    project: Mapped[Project | None] = relationship(
        back_populates="tasks", foreign_keys=[project_id]
    )
    parent: Mapped[Task | None] = relationship(back_populates="subtasks", remote_side=[id])
    subtasks: Mapped[list[Task]] = relationship(back_populates="parent")


class TaskDependency(Base, TimestampMixin, SoftDeleteMixin):
    """A 'must finish first' edge between tasks (Sprint 7 task-model slice).

    ``task_id depends_on depends_on_task_id`` means the depended-on task must be
    workflow-``done`` before this task can be completed; a task is "blocked" (a
    derived state, computed in Python — there is no ``blocked`` status column)
    while any of its dependencies is unfinished. Blocking gates completion, not
    starting: a blocked task may still be moved to ``in_progress``. Cycle prevention (no A->B->A) lives in
    ``services/task_dependencies.py``, never in the DB. The partial unique index
    keeps one active edge per ordered pair while allowing a soft-deleted edge to be
    re-added later (mirrors the inbox ``input_hash`` index).
    """

    __tablename__ = "task_dependencies"
    __table_args__ = (
        Index(
            "uq_task_dependencies_active_edge",
            "task_id",
            "depends_on_task_id",
            unique=True,
            sqlite_where=text("deleted_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"))
    depends_on_task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"))


class FocusPlanEntry(Base, TimestampMixin, SoftDeleteMixin):
    """One stored decision about one day's Focus plan (issue #319).

    The plan itself stays derived; these rows are an overlay the packer honours
    (``services/focus.py``, design in ``docs/focus-day-plan.md``). Five kinds,
    told apart by which columns are set:

    * floating pin — ``task_id`` set, ``start_minute`` null: the task is in the
      day ahead of the ranked list, ordered by ``position``;
    * timed pin — ``task_id`` and ``start_minute`` set: a fixed block of the
      task's own estimate;
    * commitment — ``task_id`` null; ``title``, ``start_minute`` and
      ``duration_minutes`` set: a fixed block that is not a task (a meeting).
      With ``repeat_interval`` set it is a **series** (#376): it recurs from
      ``plan_date`` on, read per day, never materialised ahead of time;
      ``stop_date`` (#428) ends it: the series has no occurrence on or after
      that day, and the days before it keep theirs;
    * skip — ``series_id`` set and nothing else: that series' occurrence on
      ``plan_date`` is skipped. Removing the skip brings the occurrence back;
    * override (#428) — ``series_id`` plus a full ``title``, ``start_minute``
      and ``duration_minutes``: that series' occurrence on ``plan_date`` happens
      as this row says instead. Removing it restores the usual occurrence.

    ``start_minute`` is minutes after midnight on ``plan_date``. A purge of the
    pinned task takes its entries with it (``task_trash.purge_task``).
    """

    __tablename__ = "focus_plan_entries"
    __table_args__ = (
        # One live pin per task per day; soft-deleted history is exempt so a
        # removed pin can be re-added (same shape as the dependency edge index).
        Index(
            "uq_focus_plan_entries_live_pin",
            "plan_date",
            "task_id",
            unique=True,
            sqlite_where=text("task_id IS NOT NULL AND deleted_at IS NULL"),
        ),
        # One live skip or override per occurrence (#376, #428): a day is
        # either skipped or edited, never both. A removed one is history.
        Index(
            "uq_focus_plan_entries_live_skip",
            "series_id",
            "plan_date",
            unique=True,
            sqlite_where=text("series_id IS NOT NULL AND deleted_at IS NULL"),
        ),
        CheckConstraint(
            "(task_id IS NOT NULL AND series_id IS NULL AND title IS NULL"
            " AND duration_minutes IS NULL AND repeat_interval IS NULL)"
            " OR (task_id IS NULL AND series_id IS NULL AND title IS NOT NULL"
            " AND start_minute IS NOT NULL AND duration_minutes IS NOT NULL)"
            " OR (series_id IS NOT NULL AND task_id IS NULL AND title IS NULL"
            " AND start_minute IS NULL AND duration_minutes IS NULL"
            " AND repeat_interval IS NULL)"
            " OR (series_id IS NOT NULL AND task_id IS NULL AND title IS NOT NULL"
            " AND start_minute IS NOT NULL AND duration_minutes IS NOT NULL"
            " AND repeat_interval IS NULL)",
            name="ck_focus_plan_entries_kind",
        ),
        # Only a series ends, and only after its first occurrence: a stop on or
        # before ``plan_date`` would leave no occurrence at all (#428).
        CheckConstraint(
            "stop_date IS NULL OR (repeat_interval IS NOT NULL AND stop_date > plan_date)",
            name="ck_focus_plan_entries_stop_date",
        ),
        CheckConstraint(
            "start_minute IS NULL OR (start_minute >= 0 AND start_minute < 1440)",
            name="ck_focus_plan_entries_start_minute",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    plan_date: Mapped[date] = mapped_column(index=True)
    task_id: Mapped[int | None] = mapped_column(ForeignKey("tasks.id"), default=None, index=True)
    title: Mapped[str | None] = mapped_column(default=None)
    start_minute: Mapped[int | None] = mapped_column(default=None)
    duration_minutes: Mapped[int | None] = mapped_column(default=None)
    position: Mapped[int] = mapped_column(default=0, server_default="0")
    # A commitment series' cadence, the task shape ``{"unit": "day"|"week"|
    # "month", "every": 1-12}`` (#376). Null = a one-day commitment (or not a
    # commitment). ``none_as_null`` so a Python None is SQL NULL, never JSON
    # ``null``, which the kind check would read as "set".
    repeat_interval: Mapped[dict[str, Any] | None] = mapped_column(
        JSON(none_as_null=True), default=None
    )
    # A series' end (#428): the first day it no longer occurs. Null = it
    # repeats for good. Set only on a series, and always after its first day.
    stop_date: Mapped[date | None] = mapped_column(default=None)
    # A skip's or an override's series: the commitment series whose
    # ``plan_date`` occurrence this row skips or edits (#376, #428). Null on
    # every other kind.
    series_id: Mapped[int | None] = mapped_column(
        ForeignKey("focus_plan_entries.id", name="fk_focus_plan_entries_series_id"),
        default=None,
    )


class FocusSession(Base, TimestampMixin, SoftDeleteMixin):
    """One block worked on during one day's Focus session (issue #374).

    The mobile Focus page's running clock and its log of finished blocks, kept
    here so they survive a reload and a device switch. Deliberately not columns
    on ``focus_plan_entries``: those rows are decisions about the day, these are
    a record of what the day cost. Two kinds, told apart by ``finished_at``:

    * the **clock** — ``finished_at`` null. At most one live row in the whole
      table (a person works one block at a time). ``leg_started_at`` set means
      running, null means paused; ``accumulated_ms`` is what earlier legs banked.
    * a **finished block** — ``finished_at`` set, with the ``minutes`` it was
      booked at and the ``planned_minutes`` estimate it was laid out with. One
      live row per task per day.

    Soft-deleted when the clock is cleared or a finish is undone. A purge of the
    task takes its rows with it (``task_trash.purge_task``).
    """

    __tablename__ = "focus_sessions"
    __table_args__ = (
        # One live clock, globally: ``(finished_at IS NULL)`` is the constant 1
        # on every row the WHERE admits, so a second live clock collides.
        Index(
            "uq_focus_sessions_live_clock",
            text("(finished_at IS NULL)"),
            unique=True,
            sqlite_where=text("finished_at IS NULL AND deleted_at IS NULL"),
        ),
        # One live finished block per task per day; a re-finish updates it.
        Index(
            "uq_focus_sessions_finished_block",
            "plan_date",
            "task_id",
            unique=True,
            sqlite_where=text("finished_at IS NOT NULL AND deleted_at IS NULL"),
        ),
        CheckConstraint(
            "(finished_at IS NULL AND minutes IS NULL AND planned_minutes IS NULL)"
            " OR (finished_at IS NOT NULL AND leg_started_at IS NULL"
            " AND minutes IS NOT NULL AND planned_minutes IS NOT NULL)",
            name="ck_focus_sessions_kind",
        ),
        CheckConstraint(
            "accumulated_ms >= 0 AND (minutes IS NULL OR minutes >= 0)"
            " AND (planned_minutes IS NULL OR planned_minutes >= 0)",
            name="ck_focus_sessions_non_negative",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    plan_date: Mapped[date] = mapped_column(index=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), index=True)
    leg_started_at: Mapped[datetime | None] = mapped_column(default=None)
    accumulated_ms: Mapped[int] = mapped_column(default=0, server_default="0")
    finished_at: Mapped[datetime | None] = mapped_column(default=None)
    minutes: Mapped[int | None] = mapped_column(default=None)
    planned_minutes: Mapped[int | None] = mapped_column(default=None)


class ConversationRole(enum.StrEnum):
    user = "user"
    assistant = "assistant"


class Conversation(Base, TimestampMixin, SoftDeleteMixin):
    """One chat thread with the in-app agent (Phase 2 loop epic, slice 2).

    Soft delete is conversation-level only: messages are immutable children
    that ride along with their conversation (no per-message delete).
    ``delegated`` marks a thread a delegate caller opened (#582).
    ``updated_at`` is touched on every appended message so the conversation
    list can order by recency.
    """

    __tablename__ = "conversations"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Auto-derived from the first user message when not provided explicitly.
    title: Mapped[str | None] = mapped_column(default=None)
    # Opened by a delegate caller (conductor) for its asks (#582): left out of
    # PCC's chat list, and only a delegate may post to it, so a confirm card
    # waiting there can't be run past the gate from PCC's chat.
    delegated: Mapped[bool] = mapped_column(default=False, server_default="0")

    messages: Mapped[list[ConversationMessage]] = relationship(
        back_populates="conversation", order_by="ConversationMessage.id"
    )


class ConversationMessage(Base, TimestampMixin):
    """One user or assistant turn in a conversation.

    The assistant turn persists the loop's outcome denormalized: ``content``
    is the reply text (null when the run stopped without one), ``tool_calls``
    is the list of dispatched tool calls with arguments and result/error
    (shape: ``app/ai/loop.py::ToolCallRecord``), ``stop_reason`` is the loop's
    termination cause. Stored here rather than recomputed from
    ``activity_events`` because the audit log records only mutations — reads
    (search, list_tasks) never land there — and carries neither arguments nor
    results; ``activity_events`` remains the audit source of truth for what
    changed. No ``deleted_at``: messages are immutable once written and share
    their conversation's soft-delete fate.
    """

    __tablename__ = "conversation_messages"
    __table_args__ = (
        Index("ix_conversation_messages_idempotency", "conversation_id", "idempotency_key"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey("conversations.id"), index=True)
    role: Mapped[ConversationRole]
    content: Mapped[str | None] = mapped_column(default=None)
    tool_calls: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, default=None)
    stop_reason: Mapped[str | None] = mapped_column(default=None)
    # The delegate's ``Idempotency-Key`` for the exchange this user turn opened
    # (delegate-api v1.1, #502). A retry under it replays the stored answer.
    idempotency_key: Mapped[str | None] = mapped_column(String(128), default=None)
    # What a v1.2 caller sent beside the words (#527): ``context`` (entity refs
    # and saved facts) and ``mode`` (``"read"``), kept with the user turn for
    # audit. History replays the words only.
    context: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    mode: Mapped[str | None] = mapped_column(String(16), default=None)
    # A read's answer for the person, on the assistant turn of an agent
    # caller's run that changed nothing (delegate-api v1.3, conductor#241): ``{text,
    # spoken, untrusted}``. Stored so a retried exchange replays it.
    answer: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)

    conversation: Mapped[Conversation] = relationship(back_populates="messages")


class ActivityEvent(Base, TimestampMixin):
    """Append-only audit log of project/task lifecycle changes (Sprint 6).

    Deliberately NOT soft-deletable (no ``deleted_at``): an audit trail is never
    user-edited. This is the one documented exception to the soft-delete rule in
    CLAUDE.md. ``created_at`` is the event time; ``project_id`` is indexed for the
    per-project activity feed query.
    """

    __tablename__ = "activity_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int | None] = mapped_column(
        ForeignKey("projects.id"), index=True, default=None
    )
    entity_type: Mapped[str]  # "project" | "task"
    entity_id: Mapped[int]
    # "created" | "updated" | "completed" | "deleted" (soft, restorable) |
    # "purged" (permanent). A "purged" row outlives the entity it names, so its
    # ``entity_id`` no longer resolves and its ``project_id`` is NULL when the
    # project itself was purged — the summary carries the name snapshot.
    action: Mapped[str]
    summary: Mapped[str]  # human-readable, e.g. 'Task "Fix VPN" created'
    # Who caused the event: NULL = the user (all pre-agent rows stay correct
    # without a backfill); agents stamp an identifier, e.g. "agent:mcp".
    actor: Mapped[str | None] = mapped_column(default=None)


# Word-search indexes (#444): the FTS5 virtual tables and their sync triggers
# aren't ORM tables, so ``create_all`` (tests, evals) builds them through these
# hooks; the Alembic migration builds them for real databases. See app.db.fts.
def _run_on_sqlite(statements: tuple[str, ...]) -> Callable[..., None]:
    def listener(_target: object, connection: Connection, **_kw: Any) -> None:
        if connection.dialect.name == "sqlite":
            for statement in statements:
                connection.exec_driver_sql(statement)

    return listener


event.listen(Base.metadata, "after_create", _run_on_sqlite(fts.CREATE_STATEMENTS))
event.listen(Base.metadata, "before_drop", _run_on_sqlite(fts.DROP_STATEMENTS))
