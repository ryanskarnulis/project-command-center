"""Agent conversation persistence: threads and their user/assistant turns.

The only write path for ``conversations`` / ``conversation_messages`` (routes
and any future tool are peers calling in here). Messages are immutable once
appended; soft delete is conversation-level only. The loop itself lives in
``app/ai/loop.py`` — this module persists what it consumed and produced.

A thread a delegate caller opens (conductor's, #582) is marked ``delegated``:
PCC's chat list leaves it out, and only a delegate may post to it, because a
confirm card waiting there is gated on the delegate's run and nowhere else.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import structlog
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.ai import context_budget
from app.ai.loop import DELEGATE_ACTORS, AgentRunResult
from app.db.models import Conversation, ConversationMessage, ConversationRole, utcnow
from app.services import activity
from app.services.common import active, deleted, restore, soft_delete

logger = structlog.get_logger(__name__)

# Auto-titles derived from the first user message are cut here, on a word
# boundary where one exists.
MAX_DERIVED_TITLE_LENGTH = 60

# What a person is told when they post to a delegate's thread (#582).
DELEGATED_THREAD_REFUSAL = (
    "Conductor opened this thread for one of its asks, so only conductor can "
    "reply in it. Answer through conductor, or start a new chat here."
)


class DelegatedThreadError(ValueError):
    """A post to a delegate's thread by anyone but a delegate (#582)."""

    def __init__(self) -> None:
        super().__init__(DELEGATED_THREAD_REFUSAL)


def check_can_post(conversation: Conversation, actor: str | None) -> None:
    """Refuse a post to a delegate's thread unless ``actor`` is a delegate.

    A person's own threads take posts from anyone, as before."""
    if conversation.delegated and actor not in DELEGATE_ACTORS:
        raise DelegatedThreadError()


def list_conversations(db: Session, *, limit: int = 50, offset: int = 0) -> Sequence[Conversation]:
    """A window of active conversations, most recently touched first.

    PCC's own chat list: a delegate's threads (#582) are left out.

    The ordering is total (``updated_at`` desc, then ``id`` desc), so
    successive ``offset`` windows over an unchanged list have no duplicates
    and no gaps. A new turn bumps a conversation's ``updated_at`` and reorders
    the list, so a paging client should re-read from ``offset=0`` after a
    write rather than stitching a stale window onto a fresh page.
    """
    return (
        db.execute(
            active(Conversation)
            .where(Conversation.delegated.is_(False))
            .order_by(Conversation.updated_at.desc(), Conversation.id.desc())
            .limit(limit)
            .offset(offset)
        )
        .scalars()
        .all()
    )


def get_conversation(db: Session, conversation_id: int) -> Conversation | None:
    return db.execute(
        active(Conversation).where(Conversation.id == conversation_id)
    ).scalar_one_or_none()


def get_deleted_conversation(db: Session, conversation_id: int) -> Conversation | None:
    """A conversation currently in the trash, or None if it is live or unknown."""
    return db.execute(
        deleted(Conversation).where(Conversation.id == conversation_id)
    ).scalar_one_or_none()


def create_conversation(
    db: Session, *, title: str | None = None, actor: str | None = None
) -> Conversation:
    """A new thread; a delegate ``actor`` (#582) opens it ``delegated`` and
    is stamped on its audit row. Any other actor opens a person's thread."""
    delegate = actor if actor in DELEGATE_ACTORS else None
    conversation = Conversation(title=title, delegated=delegate is not None)
    db.add(conversation)
    db.flush()
    db.refresh(conversation)
    token = activity.current_actor.set(delegate) if delegate is not None else None
    try:
        activity.record_event(
            db,
            project_id=None,
            entity_type="conversation",
            entity_id=conversation.id,
            action="created",
            summary=(f'Conversation "{title}" started' if title else "Conversation started"),
        )
    finally:
        if token is not None:
            activity.current_actor.reset(token)
    return conversation


def soft_delete_conversation(db: Session, conversation: Conversation) -> None:
    """Trash a conversation (messages ride along; nothing is hard-deleted)."""
    soft_delete(conversation)
    db.flush()
    activity.record_event(
        db,
        project_id=None,
        entity_type="conversation",
        entity_id=conversation.id,
        action="deleted",
        summary=f'Conversation "{conversation.title or conversation.id}" deleted',
    )


def restore_conversation(db: Session, conversation: Conversation) -> None:
    """Bring a trashed conversation back (the inverse of ``soft_delete_conversation``).

    This is what makes the phone's swipe-to-delete recoverable: the row is
    deleted immediately and the undo bar calls this within its five seconds.
    Messages were never touched by the delete, so nothing else moves.
    """
    restore(conversation)
    db.flush()
    activity.record_event(
        db,
        project_id=None,
        entity_type="conversation",
        entity_id=conversation.id,
        action="restored",
        summary=f'Conversation "{conversation.title or conversation.id}" restored',
    )


def rename_conversation(db: Session, conversation: Conversation, title: str) -> None:
    """Give a conversation a user-chosen title, replacing the derived one.

    ``updated_at`` is deliberately held still: the list is ordered by recency of
    *conversation*, and renaming a week-old thread should not float it to the
    top as though something had been said in it. The timestamp mixin's
    ``onupdate`` would bump it on this UPDATE, so the current value is written
    back explicitly — a column present in SET is not defaulted.
    """
    if conversation.title == title:
        return
    previous = conversation.title
    conversation.title = title
    flag_modified(conversation, "updated_at")
    db.flush()
    activity.record_event(
        db,
        project_id=None,
        entity_type="conversation",
        entity_id=conversation.id,
        action="renamed",
        summary=f'Conversation "{previous or conversation.id}" renamed to "{title}"',
    )


def list_messages(
    db: Session,
    conversation_id: int,
    *,
    limit: int | None = None,
    before_id: int | None = None,
) -> Sequence[ConversationMessage]:
    """A window of a conversation's messages, oldest first.

    Unbounded by default (callers that want the whole thread say so by
    omitting ``limit``). With ``limit``, the window is the *newest* ``limit``
    messages — chat reads the tail first — still returned oldest-first so the
    caller can render it directly. ``before_id`` pages backwards from a known
    message: only messages older than it are considered. Ids are monotonic and
    messages immutable, so successive pages have no duplicates and no gaps
    even while the conversation grows.
    """
    query = select(ConversationMessage).where(
        ConversationMessage.conversation_id == conversation_id
    )
    if before_id is not None:
        query = query.where(ConversationMessage.id < before_id)
    if limit is None:
        return db.execute(query.order_by(ConversationMessage.id)).scalars().all()
    newest_first = (
        db.execute(query.order_by(ConversationMessage.id.desc()).limit(limit)).scalars().all()
    )
    return list(reversed(newest_first))


def count_messages(db: Session, conversation_id: int) -> int:
    """How many messages the conversation holds in total, across all pages."""
    return int(
        db.execute(
            select(func.count())
            .select_from(ConversationMessage)
            .where(ConversationMessage.conversation_id == conversation_id)
        ).scalar_one()
    )


def has_messages_before(db: Session, conversation_id: int, message_id: int) -> bool:
    """Whether an older message than ``message_id`` exists in the thread."""
    return (
        db.execute(
            select(ConversationMessage.id)
            .where(ConversationMessage.conversation_id == conversation_id)
            .where(ConversationMessage.id < message_id)
            .limit(1)
        ).scalar_one_or_none()
        is not None
    )


def history_for_loop(db: Session, conversation_id: int) -> list[dict[str, Any]]:
    """Prior turns for ``AgentLoop.run(history=…)``, as data for its recall.

    The loop never replays these as chat turns (#418): ``app/ai/recall.py``
    turns them into what came before the run — the record of what earlier
    runs' tools did, the user's earlier words, and the last exchange. So an
    assistant turn carries its stored ``tool_calls`` beside its text, and one
    that ended without a reply (a limit stop where nothing could be said, a
    failure, a Stop) is kept for what its calls did, with ``content`` ``None``.

    **Bounded** (#244): the newest coherent window that fits
    ``context_budget.history_token_budget()``, read from at most
    ``HISTORY_SCAN_LIMIT`` rows; recall caps each of its parts again.
    """
    turns: list[dict[str, Any]] = []
    for message in list_messages(db, conversation_id, limit=context_budget.HISTORY_SCAN_LIMIT):
        turn: dict[str, Any] = {"role": message.role.value, "content": message.content}
        if message.tool_calls:
            turn["tool_calls"] = message.tool_calls
        turns.append(turn)
    return context_budget.fit_history(turns, budget_tokens=context_budget.history_token_budget())


def find_exchange(
    db: Session, conversation_id: int, idempotency_key: str
) -> tuple[ConversationMessage, ConversationMessage | None] | None:
    """The exchange a delegate's ``Idempotency-Key`` opened on this thread (#502).

    ``None`` when the key is new here. Otherwise the user turn that carries it
    and the assistant turn that answered it — the next message, since runs on
    a thread are serialized — or ``None`` for that answer when the exchange
    never finished (the process died mid-run).
    """
    asked = db.execute(
        select(ConversationMessage)
        .where(ConversationMessage.conversation_id == conversation_id)
        .where(ConversationMessage.idempotency_key == idempotency_key)
        .order_by(ConversationMessage.id)
        .limit(1)
    ).scalar_one_or_none()
    if asked is None:
        return None
    following = db.execute(
        select(ConversationMessage)
        .where(ConversationMessage.conversation_id == conversation_id)
        .where(ConversationMessage.id > asked.id)
        .order_by(ConversationMessage.id)
        .limit(1)
    ).scalar_one_or_none()
    if following is None or following.role != ConversationRole.assistant:
        return asked, None
    return asked, following


def append_user_message(
    db: Session,
    conversation: Conversation,
    content: str,
    idempotency_key: str | None = None,
    *,
    context: dict[str, Any] | None = None,
    mode: str | None = None,
    actor: str | None = None,
) -> ConversationMessage:
    """Store one user turn; an untitled conversation is titled from it.

    ``context`` and ``mode`` are a delegate-api v1.2 caller's (#527), kept
    with the turn for audit. ``actor`` is who posts: on a delegate's thread
    anyone but a delegate raises :class:`DelegatedThreadError` (#582)."""
    check_can_post(conversation, actor)
    if conversation.title is None:
        conversation.title = _derive_title(content)
    message = ConversationMessage(
        conversation_id=conversation.id,
        role=ConversationRole.user,
        content=content,
        idempotency_key=idempotency_key,
        context=context,
        mode=mode,
    )
    conversation.updated_at = utcnow()
    db.add(message)
    db.flush()
    db.refresh(message)
    logger.info(
        "conversation_user_message",
        conversation_id=conversation.id,
        message_id=message.id,
    )
    return message


def append_assistant_message(
    db: Session, conversation: Conversation, run: AgentRunResult
) -> ConversationMessage:
    """Store the loop's outcome as one assistant turn."""
    message = ConversationMessage(
        conversation_id=conversation.id,
        role=ConversationRole.assistant,
        content=run.reply,
        tool_calls=([record.model_dump() for record in run.tool_calls] if run.tool_calls else None),
        stop_reason=run.stop_reason,
        answer=run.answer,
    )
    conversation.updated_at = utcnow()
    db.add(message)
    db.flush()
    db.refresh(message)
    logger.info(
        "conversation_assistant_message",
        conversation_id=conversation.id,
        message_id=message.id,
        stop_reason=run.stop_reason,
        tool_calls=len(run.tool_calls),
    )
    return message


def _derive_title(content: str) -> str:
    """First user message, cut to a title on a word boundary."""
    first_line = content.strip().splitlines()[0]
    if len(first_line) <= MAX_DERIVED_TITLE_LENGTH:
        return first_line
    cut = first_line[: MAX_DERIVED_TITLE_LENGTH + 1]
    head, _, _ = cut.rpartition(" ")
    return (head or cut[:MAX_DERIVED_TITLE_LENGTH]).rstrip() + "…"
