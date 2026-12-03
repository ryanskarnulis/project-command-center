"""The state block: what the agent is shown about today and the data, every run (#412).

The only per-run context used to be ``Today's date is YYYY-MM-DD.`` in the
system prompt — no weekday, no picture of the data — so most tool-using runs
opened with a lookup (``list_projects → create_task`` the commonest pair), ids
were guessed, and "next Friday" landed on a Saturday. Chess fixed the same
class of miss with a code-built state block every turn (``planner_state``):
code does the arithmetic, the model reads the answer.

The block is built once at the start of a run and goes at the head of the
current user message — after the system prompt and tool schemas, which stay
byte-identical across runs and days so the server's prompt cache keeps them —
and is never saved into history: the conversation stores what the user typed,
and the next run gets a fresh block. It is labelled as of the start of the run,
so a reader knows the agent's own writes after that are not in it.

Building it never costs the run: a snapshot query that fails is logged and the
block falls back to the calendar alone.

A reply the user spoke over (#561) gets a line of its own: how much of it
they heard, and the start of what they didn't, quoted as data (:func:`cut_off_line`).
The reply's text is the stored one (:func:`heard_of`), never the client's.

A question the user was asked and has not answered (#420,
:mod:`app.ai.clarification`) closes the block, after its candidates are
checked against live rows (:func:`still_open`).
"""

from __future__ import annotations

import calendar
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import structlog

from sqlalchemy import select

from app.ai import clarification
from app.ai.clarification import OpenQuestion
from app.db.models import Task
from app.schemas.tasks import TaskRead
from app.services import dashboard
from app.services.dashboard import AgentSnapshot
from app.tools import runtime

logger = structlog.get_logger(__name__)

# Lanes listed by name and id; past this the rest is a count and a pointer to
# ``list_projects``, so a big roster can't crowd the window.
MAX_ROSTER = 25
# Project names are unbounded; one is cut to this many characters here so the
# block's size is bounded by these two numbers alone.
MAX_NAME_CHARS = 60

# A reply the user spoke over (#561): the end of what they heard, the start of
# what they didn't, and the line's share. The prefix and the two clips bound
# the line; the rest is its fixed words.
HEARD_TAIL_CHARS = 80
UNHEARD_CHARS = 240
HEARD_MAX_CHARS = HEARD_TAIL_CHARS + UNHEARD_CHARS + 180
CUT_OFF_PREFIX = "Your last reply was cut off: the user spoke over it"

_HEADER = "[State at the start of this run — written by the app, not the user]"
_FOOTER = "[End of state]"


@dataclass(frozen=True)
class Heard:
    """The last reply, cut off when the user spoke over it (#561): its text
    and how many of its characters (UTF-16 units, as the browser counts)
    played first; ``None`` when the browser couldn't tell."""

    reply: str
    heard_chars: int | None


def day(when: date) -> str:
    """``Wednesday 2026-10-21``: the weekday is what date math needs."""
    return f"{calendar.day_name[when.weekday()]} {when.isoformat()}"


def calendar_lines(today: date) -> list[str]:
    """Today, then the next date of every weekday (tomorrow first, marked),
    then the end of the month.

    One line per weekday name, keyed by the name: "push it to Thursday" is a
    lookup of ``Next Thursday``, never today. The line used to be the rest of
    this week (to Sunday), which on a Friday left today as the only Friday in
    the block (#484). The seven days then sat in a ``Tomorrow`` line and a
    ``Coming days`` list, and the same ask set today or tomorrow on Tuesday,
    Wednesday, Thursday and Saturday (#506); only Monday had a line of its own,
    ``Next Monday``, and Monday passed."""
    month_end = today.replace(day=calendar.monthrange(today.year, today.month)[1])
    week = [today + timedelta(days=offset) for offset in range(1, 8)]
    return [
        f"Today: {day(today)}",
        *(
            f"Next {calendar.day_name[when.weekday()]}: {when.isoformat()}"
            + (" (tomorrow)" if offset == 0 else "")
            for offset, when in enumerate(week)
        ),
        f"End of this month: {day(month_end)}",
    ]


def render(
    today: date,
    snapshot: AgentSnapshot | None,
    question: OpenQuestion | None = None,
    heard: Heard | None = None,
) -> str:
    """The block's text. ``snapshot`` ``None`` (the query failed) leaves the
    calendar alone, rather than a roster that reads as "no projects".
    ``question`` is an open question already checked live. ``heard`` is the
    last reply when the user spoke over it (#561)."""
    lines = [_HEADER, *calendar_lines(today)]
    if snapshot is not None:
        if snapshot.roster:
            lines.append("Open projects (id · name · open tasks · overdue):")
            for entry in snapshot.roster[:MAX_ROSTER]:
                lines.append(
                    f"- {entry.project_id} · {_clip(entry.name)} · {entry.open_count} open"
                    f" · {entry.overdue_count} overdue"
                )
            hidden = len(snapshot.roster) - MAX_ROSTER
            if hidden > 0:
                lines.append(f"- …and {hidden} more (list_projects has them all)")
        else:
            lines.append("Open projects: none yet.")
        lines.append(
            f"Open tasks: {snapshot.overdue} overdue, {snapshot.due_today} due today, "
            f"{snapshot.blocked} blocked."
        )
    if heard is not None:
        lines.append(cut_off_line(heard))
    if question is not None:
        lines += clarification.render(question)
    lines.append(_FOOTER)
    return "\n".join(lines)


def utf16_len(text: str) -> int:
    """``text``'s length in UTF-16 code units: the browser's ``length``."""
    return len(text.encode("utf-16-le")) // 2


def utf16_index(text: str, units: int) -> int:
    """The index in ``text`` where ``units`` UTF-16 code units (the browser's
    characters) end; past the end is the end."""
    seen = 0
    for index, char in enumerate(text):
        if seen >= units:
            return index
        seen += 2 if ord(char) > 0xFFFF else 1
    return len(text)


def split_heard(heard: Heard) -> tuple[str, str] | None:
    """What was heard and what wasn't, flattened, cut at a word: the cut
    is an estimate from playback time, so a half-heard word counts as not
    heard. ``None`` when how much played is unknown."""
    if heard.heard_chars is None:
        return None
    at = utf16_index(heard.reply, heard.heard_chars)
    if 0 < at < len(heard.reply) and not heard.reply[at].isspace():
        space = max(heard.reply.rfind(" ", 0, at), heard.reply.rfind("\n", 0, at))
        at = space + 1 if space >= 0 else 0
    return " ".join(heard.reply[:at].split()), " ".join(heard.reply[at:].split())


def cut_off_line(heard: Heard) -> str:
    """The state block's line for a reply the user spoke over (#561): how
    much of it they heard, and what they didn't, quoted as data (capped)."""
    parts = split_heard(heard)
    if parts is None:
        return f"{CUT_OFF_PREFIX} partway; how much of it they heard is unknown."
    said, unsaid = parts
    if not unsaid:
        return f"{CUT_OFF_PREFIX} at its very end; they heard all of it."
    if len(unsaid) > UNHEARD_CHARS:
        unsaid = unsaid[: UNHEARD_CHARS - 1] + "…"
    if not said:
        return (
            f"{CUT_OFF_PREFIX} before any of it played; they heard none of it "
            f'(your words, not heard: "{unsaid}").'
        )
    if len(said) > HEARD_TAIL_CHARS:
        said = "…" + said[-(HEARD_TAIL_CHARS - 1) :]
    return (
        f'{CUT_OFF_PREFIX}. They heard up to "{said}" and not the rest '
        f'(your words, not heard: "{unsaid}").'
    )


def heard_of(
    history: Sequence[dict[str, Any]], total_chars: int, heard_chars: int | None
) -> Heard | None:
    """The cut-off reply for a client's report (#561): the text is the last
    stored turn's, never the client's. The report counts the characters of the
    reply the voice client spoke; when the last stored turn isn't an assistant
    reply of exactly that length (a typed message in between, another thread's
    reply, a reply with no words), it describes something else and would
    mislead, so it is dropped."""
    last = history[-1] if history else None
    reply = last.get("content") if last is not None and last["role"] == "assistant" else None
    if not isinstance(reply, str) or not reply:
        return None
    if utf16_len(reply) != total_chars:
        logger.info("agent_heard_mismatch", total_chars=total_chars, reply_chars=utf16_len(reply))
        return None
    return Heard(reply, heard_chars)


def _clip(name: str) -> str:
    flat = " ".join(name.split())
    return flat if len(flat) <= MAX_NAME_CHARS else flat[: MAX_NAME_CHARS - 1] + "…"


def build(today: date, question: OpenQuestion | None = None, heard: Heard | None = None) -> str:
    """The block for a run starting ``today``, read on its own read-only session
    (the tools' factory, so tests' and evals' databases apply). ``question``
    must already have passed :func:`still_open`; ``heard`` comes from
    :func:`heard_of`."""
    snapshot: AgentSnapshot | None = None
    try:
        with runtime.session_factory() as db:
            snapshot = dashboard.get_agent_snapshot(db, today)
    except Exception as exc:
        logger.warning("agent_state_block_failed", error=str(exc), error_type=type(exc).__name__)
    return render(today, snapshot, question, heard)


def still_open(found: tuple[OpenQuestion | None, str]) -> tuple[OpenQuestion | None, str]:
    """``found`` (:func:`clarification.from_history`) if its question's
    candidates are all still active and unchanged, else ``None`` and why
    (:func:`clarification.staleness`). A query that fails drops the question:
    an unchecked choice could be one that is gone."""
    question, closed = found
    if question is None:
        return None, closed
    ids = [candidate.id for candidate in question.candidates]
    try:
        with runtime.session_factory() as db:
            tasks = db.scalars(
                select(Task).where(Task.id.in_(ids), Task.deleted_at.is_(None))
            ).all()
            live = {
                task.id: TaskRead.model_validate(task).model_dump(mode="json")["updated_at"]
                for task in tasks
            }
    except Exception as exc:
        logger.warning(
            "agent_open_question_check_failed", error=str(exc), error_type=type(exc).__name__
        )
        return None, "check_failed"
    reason = clarification.staleness(question, live)
    return (None, reason) if reason else (question, "")


def with_state(block: str, user_message: str, *sections: str | None) -> str:
    """The planner's opening user turn: the block, then each section that has
    something — the gather's possible matches (#415), what came before the run
    (#418) — then the ask, last, nearest the model's answer."""
    return "\n\n".join([block, *(part for part in sections if part), user_message])
