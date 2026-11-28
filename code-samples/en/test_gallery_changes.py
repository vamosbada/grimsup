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


def make_messages(db, room: Room, sender: User, count: int) -> list[Message]:
    """m0, m1, ... at 1-minute intervals. The index is the time order."""
    return [
        make_message(db, room, sender, body=f"m{i}", minutes=i) for i in range(count)
    ]


# … (omitted) …


# ============================================================
# ⑨ GET /rooms/{id}/changes — incremental sync
#
# The design being verified:
#   Why it exists : the cursor of ② messages is based on sent_at, so it catches **INSERT only**.
#                   Deletes (soft = UPDATE) and reactions are never caught
#   tombstone     : deleted ones are **sent too.** If they are left out of the response, the client
#                   cannot tell "did not come" from "was deleted"
#   Cursor issue  : since omitted = "only from now on" → 0 changes + server time.
#                   If the browser makes the time, the phone clock's error becomes a silent blind spot
#   Time zone     : a time with no offset is **400** (comparing naive vs aware gives a 500)
#   Empty events  : if nothing actually changed, nothing is propagated (re-clicking the same emoji · removing one that is not there)
#   Permission    : it goes through get_owned_room as is, so someone else's room is 404
# ============================================================

def get_changes(client, room: Room, since: str | None = None):
    """Returns the response body as is. Without since, it is the cursor issue path.

    🔴 **Passed with params=. The URL is not assembled with an f-string**.
       In a query string `+` means **a space**, so the `+00:00` of an ISO time arrives
       as ` 00:00` → parse failure 422. The real app uses encodeURIComponent and is not hit by this,
       but only the test helper was glued by hand and got caught here.
    """
    res = client.get(
        f"/rooms/{room.public_id}/changes",
        params=None if since is None else {"since": since},
    )
    assert res.status_code == 200, res.text
    return res.json()


def past_cursor() -> str:
    """Right after BASE_TIME — **after** the ones made with make_message, and well before now.

    Given as since, this shows "only the changes after the test started".
    """
    return (BASE_TIME + timedelta(days=1)).isoformat()


# ── Cursor issue · input validation ──────────────────────────

def test_changes_without_since_issues_cursor(db, client, director):
    """🔴 With since omitted, **0 changes + server time**. This is the path used when entering a room.

    Only with this does the frontend not make a cursor with `new Date()` — if the phone clock is
    ahead of the server, the changes in that interval are missed permanently, and **no error is raised, so nobody knows.**
    """
    parent = make_user(db)
    room = make_room(db, parent, "김지민")
    make_message(db, room, director, body="이미 있던 것")
    login_as(client, parent)

    body = get_changes(client, room)

    assert body["changes"] == []
    # The cursor has to carry an offset — because sending it back as is has to pass
    assert datetime.fromisoformat(body["cursor"]).tzinfo is not None


def test_returned_cursor_is_accepted_back(db, client, director):
    """Sending back the cursor the server gave, as is, passes (round-trip contract)."""
    parent = make_user(db)
    room = make_room(db, parent, "김지민")
    login_as(client, parent)

    first = get_changes(client, room)
    second = get_changes(client, room, first["cursor"])

    assert second["changes"] == []


def test_naive_since_is_400(db, client, director):
    """🔴 A time with no offset is **400**. Not 500.

    A naive datetime becomes TypeError → 500 the moment it is compared with updated_at, which is aware.
    "Treat it as UTC and move on" was rejected — running **silently** 9 hours off is
    worse than a 500. Being caught here is a signal that the frontend made the cursor itself.
    """
    parent = make_user(db)
    room = make_room(db, parent, "김지민")
    login_as(client, parent)

    res = client.get(f"/rooms/{room.public_id}/changes?since=2026-08-22T14:32:07")

    assert res.status_code == 400


def test_no_change_returns_empty(db, client, director):
    """If nothing is touched, an empty array. This is the response polling gets most of the time."""
    parent = make_user(db)
    room = make_room(db, parent, "김지민")
    make_messages(db, room, director, 3)
    login_as(client, parent)

    assert get_changes(client, room, past_cursor())["changes"] == []


# ── Permission ──────────────────────────────────────────────

def test_changes_in_other_room_gets_404(db, client, director):
    """🔴 IDOR — the new channel also goes through get_owned_room as is."""
    mine = make_user(db)
    other = make_user(db, email="other@example.com", provider_id="uid-other")
    make_room(db, mine, "김지민")
    other_room = make_room(db, other, "이서준")
    make_message(db, other_room, director, body="남의 집")
    login_as(client, mine)

    res = client.get(f"/rooms/{other_room.public_id}/changes")

    assert res.status_code == 404


# ── Delete → tombstone ──────────────────────────────────────

def test_deleted_message_comes_as_tombstone(db, client, director):
    """🔴 A deleted message comes **as a marker** — this is half the reason this channel was made.

    ② messages filters with deleted_at IS NULL, so it **drops out of the response entirely.** Then
    the frontend cannot tell "did not come" from "was deleted" and has no grounds to remove it from the list.
    """
    parent = make_user(db)
    room = make_room(db, parent, "김지민")
    message = make_message(db, room, parent, body="지울 것")
    login_as(client, parent)

    assert client.delete(f"/messages/{message.public_id}").status_code == 204

    changes = get_changes(client, room, past_cursor())["changes"]

    assert changes == [{"publicId": str(message.public_id), "deleted": True}]


def test_tombstone_carries_nothing_else(db, client, director):
    """🔴 A tombstone has no reactions·thumbUrl.

    If the full dict is built, `_thumb_url` tries to **issue a presigned URL for a dead photo**,
    and if the file has already been cleaned up it gives a 500. When removing it from the screen, the rest of the information has no use anyway.
    """
    parent = make_user(db)
    room = make_room(db, parent, "김지민")
    message = make_message(db, room, parent, body="지울 것")
    login_as(client, parent)
    client.post(f"/messages/{message.public_id}/reactions", json={"emoji": "❤️"})
    client.delete(f"/messages/{message.public_id}")

    (change,) = get_changes(client, room, past_cursor())["changes"]

    assert set(change) == {"publicId", "deleted"}


def test_deleting_original_tombstones_the_reply(db, client, director):
    """🔴 Reply chain — when the original is deleted, **the reply too** has to disappear from the other side's screen.

    `_soft_delete_with_replies` UPDATEs both, so the trigger raises updated_at on both
    sides. If only one side is propagated, a reply with nothing to quote stays on the screen.
    """
    parent = make_user(db)
    room = make_room(db, parent, "김지민")
    original = make_message(db, room, parent, body="원본", minutes=0)
    reply = make_message(db, room, parent, body="답장", minutes=1)
    reply.reply_to_id = original.id
    db.commit()
    login_as(client, parent)

    client.delete(f"/messages/{original.public_id}")

    changes = get_changes(client, room, past_cursor())["changes"]
    tombstoned = {c["publicId"] for c in changes if c["deleted"]}

    assert tombstoned == {str(original.public_id), str(reply.public_id)}


# ── Reaction → touch the parent ─────────────────────────────

def test_reaction_propagates_with_counts(db, client, director):
    """🔴 A reaction is propagated **to the other side** — the other half of the reason this channel was made.

    message_reactions has no time column at all (only a composite PK + emoji), so scanning that table
    in time order is **impossible at the root**. So the service code touches the parent message to
    cause an UPDATE, and the trigger fills the value. Both layers have to be alive for this to pass.
    """
    parent = make_user(db)
    room = make_room(db, parent, "김지민")
    message = make_message(db, room, director, body="사진 대신")
    login_as(client, parent)

    client.post(f"/messages/{message.public_id}/reactions", json={"emoji": "❤️"})

    (change,) = get_changes(client, room, past_cursor())["changes"]

    assert change["publicId"] == str(message.public_id)
    assert change["deleted"] is False
    assert change["reactions"] == [{"emoji": "❤️", "count": 1, "mine": True}]


def test_mine_is_per_viewer_in_changes(db, client, director):
    """`mine` is **relative to the viewer**. When the teacher looks at what a parent pressed, mine=False."""
    parent = make_user(db)
    room = make_room(db, parent, "김지민")
    message = make_message(db, room, director, body="사진 대신")

    login_as(client, parent)
    client.post(f"/messages/{message.public_id}/reactions", json={"emoji": "👍"})

    login_as(client, director)
    (change,) = get_changes(client, room, past_cursor())["changes"]

    assert change["reactions"] == [{"emoji": "👍", "count": 1, "mine": False}]


# … (omitted) …
