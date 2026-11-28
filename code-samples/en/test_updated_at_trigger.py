import threading
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from auth.service import create_token
from conftest import build_user
from gallery.service import mark_read
from main import app
from models.audit_log import AuditLog
from models.message import Message
from models.message_reaction import MessageReaction
from models.room import Room
from models.room_read import RoomRead
from models.student import Student
from models.student_parent import StudentParent
from models.user import User


@pytest.fixture
def client():
    # A new client per test — prevents contamination from a shared cookie jar (same reason as test_admin)
    return TestClient(app, follow_redirects=False)


def make_user(db, **overrides) -> User:
    fields = dict(
        email="parent@example.com",
        name="김지민 어머니",
        provider="google",
        provider_id="uid-parent",
        role="parent",
        status="active",
    )
    fields.update(overrides)
    user = build_user(**fields)  # provider/provider_id are attached as an identity
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def login_as(client, user: User) -> None:
    client.cookies.set("access_token", create_token({"sub": str(user.public_id)}))


def make_room(db, guardian: User, *student_names: str) -> Room:
    """Room + students + links at once. Imitates the state the approval transaction creates."""
    room = Room(guardian_id=guardian.id)
    db.add(room)
    for name in student_names:
        student = Student(name=name)
        db.add(student)
        db.flush()
        db.add(StudentParent(student_id=student.id, user_id=guardian.id))
    db.commit()
    db.refresh(room)
    return room


@pytest.fixture
def director(db, client) -> User:
    """Creates the state of **being logged in** as the teacher (same pattern as test_admin)."""
    user = make_user(
        db,
        email="director@example.com",
        provider_id="uid-director",
        name="선생님",
        role="director",
    )
    login_as(client, user)
    return user


# … (omitted) …

# Cursor tests only mean something when the order is fixed. Left to server_default=func.now(),
# the rows inside one transaction **all get the same time** (PostgreSQL now() = transaction
# start time), so the result differs on every run → sent_at is spread out and set directly.
BASE_TIME = datetime(2026, 8, 9, 10, 0, tzinfo=timezone.utc)


def make_message(
    db,
    room: Room,
    sender: User,
    *,
    body: str = "메시지",
    minutes: int = 0,
    deleted: bool = False,
) -> Message:
    message = Message(
        room_id=room.id,
        sender_id=sender.id,
        type="text",
        body=body,
        sent_at=BASE_TIME + timedelta(minutes=minutes),
        # 🔴 updated_at is **set in the past** too. Left to server_default(now()),
        #    "now" goes in, and because /changes scans from the cursor minus SAFE_MARGIN (5 seconds),
        #    **it is caught as "just changed" the moment it is created.** Then "empty array when nothing changed"
        #    cannot be verified. The trigger fires only on UPDATE, so on INSERT the given value is used.
        updated_at=BASE_TIME + timedelta(minutes=minutes),
        deleted_at=BASE_TIME if deleted else None,
    )
    db.add(message)
    db.commit()
    db.refresh(message)
    return message


# … (omitted) …


def test_updated_at_rises_on_bulk_update(db, client, director):
    """updated_at rises on a bulk UPDATE (a path that does not go through session flush) too.

    ⚠️ **This test cannot tell "trigger or onupdate" apart.** SQLAlchemy inserts
       onupdate into Query.update() as well, so both pass.
       Reproducing the real reason the trigger was chosen (= a path with no SQLAlchemy at all) needs raw
       SQL, and that falls under the ORM-only rule and needs approval.

       → **That check was done directly with psql**:
         `UPDATE messages SET body = body WHERE id = ...` was run on the Docker PG, and
         updated_at was seen jumping from sent_at (8/13) → 8/22.
         What stays here goes only as far as **a regression guard that the app path is not broken**.
    """
    parent = make_user(db)
    room = make_room(db, parent, "김지민")
    message = make_message(db, room, director, body="원본")
    before = message.updated_at

    db.query(Message).filter(Message.id == message.id).update(
        {"body": "고침"}, synchronize_session=False
    )
    db.commit()
    db.refresh(message)

    assert message.updated_at > before
