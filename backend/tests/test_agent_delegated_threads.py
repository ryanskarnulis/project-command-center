"""A delegate's threads (#582): kept out of PCC's chat list, closed to the person.

Conductor opens a thread per ask and may keep it while a confirm card waits.
The thread is marked ``delegated`` at creation: the list leaves it out, and a
post from anyone but a delegate is a 409 before anything is stored, replayed
or redeemed, so PCC's chat can't run a gated call past its confirmation.
Conductor's own flow (create, post, confirm, delete) is unchanged.
"""

from __future__ import annotations

from collections.abc import Generator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.ai import confirmation
from app.ai.loop import AgentLoop
from app.api import routes_agent
from app.db.models import ActivityEvent, ConversationMessage, Project
from app.main import app
from app.services import conversations as conversations_service
from app.tools import runtime
from tests.scripted_provider import ScriptedProvider, text_turn, tool_calls_turn

DELEGATE = {"X-Agent-Actor": "agent:conductor"}
REFUSAL = conversations_service.DELEGATED_THREAD_REFUSAL


@pytest.fixture
def tool_db(
    test_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> Generator[sessionmaker[Session], None, None]:
    factory: sessionmaker[Session] = sessionmaker(
        autocommit=False, autoflush=False, bind=test_engine
    )
    monkeypatch.setattr(runtime, "session_factory", factory)
    confirmation.reset()
    yield factory
    confirmation.reset()


def _use_loop(provider: ScriptedProvider) -> None:
    app.dependency_overrides[routes_agent.get_agent_loop] = lambda: AgentLoop(provider)


def _thread(client: TestClient, headers: dict[str, str] | None = None) -> dict[str, Any]:
    response = client.post("/api/agent/conversations", json={}, headers=headers or {})
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


def _post(
    client: TestClient,
    conversation_id: int,
    content: str,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    response: httpx.Response = client.post(
        f"/api/agent/conversations/{conversation_id}/messages",
        json={"content": content},
        headers=headers or {},
    )
    return response


def _kitchen(client: TestClient) -> int:
    project_id = int(client.post("/api/projects", json={"name": "Kitchen"}).json()["id"])
    response = client.post("/api/tasks", json={"title": "Mop", "project_id": project_id})
    assert response.status_code == 201, response.text
    return project_id


def _alive(db: Session, project_id: int) -> bool:
    db.expire_all()
    project = db.get(Project, project_id)
    return project is not None and project.deleted_at is None


def _messages(db: Session, conversation_id: int) -> int:
    db.expire_all()
    return conversations_service.count_messages(db, conversation_id)


# --- marking and the list -----------------------------------------------------


def test_a_delegate_thread_is_marked_and_left_out_of_the_list(client: TestClient) -> None:
    mine = _thread(client)
    conductors = _thread(client, DELEGATE)

    assert mine["delegated"] is False
    assert conductors["delegated"] is True
    listed = client.get("/api/agent/conversations").json()
    assert [row["id"] for row in listed] == [mine["id"]]


def test_an_unrecognized_actor_opens_a_persons_thread(client: TestClient) -> None:
    thread = _thread(client, {"X-Agent-Actor": "agent:someone-else"})

    assert thread["delegated"] is False
    assert [row["id"] for row in client.get("/api/agent/conversations").json()] == [thread["id"]]


def test_a_delegate_thread_still_reads_by_id(client: TestClient) -> None:
    thread = _thread(client, DELEGATE)

    response = client.get(f"/api/agent/conversations/{thread['id']}")

    assert response.status_code == 200
    assert response.json()["delegated"] is True


def test_the_created_event_names_the_delegate(client: TestClient, db_session: Session) -> None:
    mine = _thread(client)
    conductors = _thread(client, DELEGATE)

    rows = db_session.execute(
        select(ActivityEvent.entity_id, ActivityEvent.actor).where(
            ActivityEvent.entity_type == "conversation"
        )
    ).all()
    actors = {entity_id: actor for entity_id, actor in rows}
    assert actors == {mine["id"]: None, conductors["id"]: "agent:conductor"}


# --- the person can't post ------------------------------------------------------


def test_the_person_cant_post_to_a_delegate_thread(
    client: TestClient, db_session: Session
) -> None:
    _use_loop(ScriptedProvider([]))  # the model must not be called
    thread = _thread(client, DELEGATE)

    response = _post(client, thread["id"], "trash the Kitchen project")

    assert response.status_code == 409
    assert response.json() == {"detail": REFUSAL}
    assert _messages(db_session, thread["id"]) == 0


def test_a_person_cant_redeem_a_delegate_token_and_it_stays_open(
    client: TestClient, tool_db: sessionmaker[Session], db_session: Session
) -> None:
    project_id = _kitchen(client)
    _use_loop(ScriptedProvider([tool_calls_turn(("trash_project", {"project_id": project_id}))]))
    thread = _thread(client, DELEGATE)
    asked = _post(client, thread["id"], "trash the Kitchen project", DELEGATE)
    token = asked.json()["assistant_message"]["confirm_required"]["token"]
    _use_loop(ScriptedProvider([]))

    refused = _post(client, thread["id"], "yes", {"Confirm-Token": token})

    assert refused.status_code == 409
    assert refused.json() == {"detail": REFUSAL}
    assert _alive(db_session, project_id)
    # The token wasn't spent: conductor's yes still runs the call.
    confirmed = _post(client, thread["id"], "yes", {**DELEGATE, "Confirm-Token": token})
    assert confirmed.status_code == 200, confirmed.text
    assert not _alive(db_session, project_id)


def test_a_person_cant_replay_a_delegate_exchange(client: TestClient) -> None:
    _use_loop(ScriptedProvider([text_turn("Nothing to do.")]))
    thread = _thread(client, DELEGATE)
    key = {"Idempotency-Key": "ask-1"}
    assert _post(client, thread["id"], "what's due?", {**DELEGATE, **key}).status_code == 200

    response = _post(client, thread["id"], "what's due?", key)

    assert response.status_code == 409
    assert response.json() == {"detail": REFUSAL}


def test_the_service_refuses_a_post_without_a_delegate(db_session: Session) -> None:
    thread = conversations_service.create_conversation(db_session, actor="agent:conductor")

    with pytest.raises(conversations_service.DelegatedThreadError):
        conversations_service.append_user_message(db_session, thread, "trash it")
    with pytest.raises(conversations_service.DelegatedThreadError):
        conversations_service.append_user_message(
            db_session, thread, "trash it", actor="agent:loop"
        )
    assert db_session.scalars(select(ConversationMessage)).all() == []


# --- conductor's flow is unchanged ------------------------------------------------


def test_conductor_creates_posts_confirms_and_deletes_its_thread(
    client: TestClient, tool_db: sessionmaker[Session], db_session: Session
) -> None:
    project_id = _kitchen(client)
    _use_loop(ScriptedProvider([tool_calls_turn(("trash_project", {"project_id": project_id}))]))
    thread = _thread(client, DELEGATE)

    asked = _post(client, thread["id"], "trash the Kitchen project", DELEGATE)
    assert asked.status_code == 200, asked.text
    token = asked.json()["assistant_message"]["confirm_required"]["token"]
    _use_loop(ScriptedProvider([]))
    confirmed = _post(client, thread["id"], "yes", {**DELEGATE, "Confirm-Token": token})
    assert confirmed.status_code == 200, confirmed.text
    assert not _alive(db_session, project_id)

    deleted = client.delete(f"/api/agent/conversations/{thread['id']}", headers=DELEGATE)
    assert deleted.status_code == 204
    assert client.get(f"/api/agent/conversations/{thread['id']}").status_code == 404


def test_a_persons_thread_takes_posts_from_anyone(client: TestClient) -> None:
    _use_loop(ScriptedProvider([text_turn("Hi."), text_turn("Hi again.")]))
    thread = _thread(client)

    assert _post(client, thread["id"], "hello").status_code == 200
    assert _post(client, thread["id"], "hello", DELEGATE).status_code == 200
