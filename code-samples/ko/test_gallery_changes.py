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
    # 테스트마다 새 client — cookie jar 공유로 인한 오염 방지 (test_admin 과 동일 이유)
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
    user = build_user(**fields)  # provider/provider_id 는 identity 로 붙는다
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def login_as(client, user: User) -> None:
    client.cookies.set("access_token", create_token({"sub": str(user.public_id)}))


def make_room(db, guardian: User, *student_names: str) -> Room:
    """방 + 학생 + 연결을 한 번에. 승인 트랜잭션이 만드는 상태를 흉내낸다."""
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
    """선생님으로 **로그인된 상태**를 만든다 (test_admin 과 같은 패턴)."""
    user = make_user(
        db,
        email="director@example.com",
        provider_id="uid-director",
        name="선생님",
        role="director",
    )
    login_as(client, user)
    return user


# … (중략) …

# 커서 테스트는 순서가 고정돼야 의미가 있다. server_default=func.now() 에 맡기면
# 한 트랜잭션 안의 행들이 **전부 같은 시각**으로 박혀서(PostgreSQL now() = 트랜잭션
# 시작 시각) 실행할 때마다 결과가 달라진다 → sent_at 을 직접 벌려서 넣는다.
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
        # 🔴 updated_at 도 **과거로 박는다**. server_default(now())에 맡기면
        #    "지금" 이 들어가는데, /changes 가 커서에서 SAFE_MARGIN(5초)을 빼고 훑기 때문에
        #    **만들자마자 "방금 변경됨" 으로 잡힌다.** 그러면 "변경이 없으면 빈 배열" 을
        #    검증할 수가 없다. 트리거는 UPDATE 에만 걸리므로 INSERT 시엔 직접 지정된다.
        updated_at=BASE_TIME + timedelta(minutes=minutes),
        deleted_at=BASE_TIME if deleted else None,
    )
    db.add(message)
    db.commit()
    db.refresh(message)
    return message


def make_messages(db, room: Room, sender: User, count: int) -> list[Message]:
    """m0, m1, ... 를 1분 간격으로. 인덱스가 곧 시간 순서다."""
    return [
        make_message(db, room, sender, body=f"m{i}", minutes=i) for i in range(count)
    ]


# … (중략) …


# ============================================================
# ⑨ GET /rooms/{id}/changes — 증분 동기화
#
# 검증하는 설계:
#   왜 있나  : ② messages 의 커서가 sent_at 기준이라 **INSERT 만** 잡는다.
#              삭제(soft = UPDATE)와 리액션은 영원히 안 걸린다
#   tombstone: 지워진 것도 **실어 보낸다.** 응답에서 빼면 클라이언트가
#              "안 온 것" 과 "삭제된 것" 을 구별할 수 없다
#   커서 발급 : since 생략 = "지금 이후만" → 변경 0건 + 서버 시각.
#              브라우저가 시각을 만들면 폰 시계 오차만큼이 조용한 사각지대가 된다
#   타임존   : offset 없는 시각은 **400** (naive vs aware 비교는 500 이 난다)
#   헛 이벤트 : 실제로 안 바뀌었으면 전파하지 않는다 (같은 이모지 재클릭 · 없는 것 제거)
#   권한     : get_owned_room 을 그대로 타므로 남의 방은 404
# ============================================================

def get_changes(client, room: Room, since: str | None = None):
    """응답 본문을 그대로 돌려준다. since 를 안 주면 커서 발급 경로.

    🔴 **params= 로 넘긴다. f-string 으로 URL 을 조립하지 않는다**.
       쿼리스트링에서 `+` 는 **공백**을 뜻해서, ISO 시각의 `+00:00` 이 ` 00:00` 으로
       도착한다 → 파싱 실패 422. 실제 앱은 encodeURIComponent 를 쓰고 있어 안 걸리는데,
       테스트 헬퍼만 손으로 붙였다가 여기서 걸렸다.
    """
    res = client.get(
        f"/rooms/{room.public_id}/changes",
        params=None if since is None else {"since": since},
    )
    assert res.status_code == 200, res.text
    return res.json()


def past_cursor() -> str:
    """BASE_TIME 직후 — make_message 로 만든 것들보다 **뒤**, 지금보다는 한참 앞.

    이걸 since 로 주면 "테스트가 시작된 뒤의 변경만" 을 보게 된다.
    """
    return (BASE_TIME + timedelta(days=1)).isoformat()


# ── 커서 발급 · 입력 검증 ────────────────────────────────────

def test_changes_without_since_issues_cursor(db, client, director):
    """🔴 since 를 생략하면 **변경 0건 + 서버 시각**. 방 진입 때 쓰는 경로다.

    이게 있어야 프론트가 `new Date()` 로 커서를 만들지 않는다 — 폰 시계가 서버보다
    앞서 있으면 그 구간의 변경을 영구히 놓치고, **에러가 안 나서 아무도 모른다.**
    """
    parent = make_user(db)
    room = make_room(db, parent, "김지민")
    make_message(db, room, director, body="이미 있던 것")
    login_as(client, parent)

    body = get_changes(client, room)

    assert body["changes"] == []
    # 커서에 offset 이 붙어 있어야 한다 — 그대로 되돌려 보내면 통과해야 하므로
    assert datetime.fromisoformat(body["cursor"]).tzinfo is not None


def test_returned_cursor_is_accepted_back(db, client, director):
    """서버가 준 커서를 그대로 되돌려 보내면 통과한다 (왕복 계약)."""
    parent = make_user(db)
    room = make_room(db, parent, "김지민")
    login_as(client, parent)

    first = get_changes(client, room)
    second = get_changes(client, room, first["cursor"])

    assert second["changes"] == []


def test_naive_since_is_400(db, client, director):
    """🔴 offset 없는 시각은 **400**. 500 이 아니다.

    naive datetime 은 aware 인 updated_at 과 비교하는 순간 TypeError → 500 이 된다.
    "UTC 로 간주하고 넘어가기" 는 기각했다 — 9시간 어긋난 채 **조용히** 도는 쪽이
    500 보다 나쁘다. 여기 걸린다는 건 프론트가 커서를 직접 만들었다는 신호다.
    """
    parent = make_user(db)
    room = make_room(db, parent, "김지민")
    login_as(client, parent)

    res = client.get(f"/rooms/{room.public_id}/changes?since=2026-08-22T14:32:07")

    assert res.status_code == 400


def test_no_change_returns_empty(db, client, director):
    """아무것도 안 건드리면 빈 배열. 폴링이 대부분의 시간에 받는 응답이다."""
    parent = make_user(db)
    room = make_room(db, parent, "김지민")
    make_messages(db, room, director, 3)
    login_as(client, parent)

    assert get_changes(client, room, past_cursor())["changes"] == []


# ── 권한 ────────────────────────────────────────────────────

def test_changes_in_other_room_gets_404(db, client, director):
    """🔴 IDOR — 새 통로도 get_owned_room 을 그대로 탄다."""
    mine = make_user(db)
    other = make_user(db, email="other@example.com", provider_id="uid-other")
    make_room(db, mine, "김지민")
    other_room = make_room(db, other, "이서준")
    make_message(db, other_room, director, body="남의 집")
    login_as(client, mine)

    res = client.get(f"/rooms/{other_room.public_id}/changes")

    assert res.status_code == 404


# ── 삭제 → tombstone ────────────────────────────────────────

def test_deleted_message_comes_as_tombstone(db, client, director):
    """🔴 지운 메시지는 **표식으로** 온다 — 이게 이 통로를 만든 이유의 절반이다.

    ② messages 는 deleted_at IS NULL 로 걸러서 **응답에서 아예 빠진다.** 그러면
    프론트는 "안 온 것" 과 "삭제된 것" 을 구별할 수 없어 목록에서 지울 근거가 없다.
    """
    parent = make_user(db)
    room = make_room(db, parent, "김지민")
    message = make_message(db, room, parent, body="지울 것")
    login_as(client, parent)

    assert client.delete(f"/messages/{message.public_id}").status_code == 204

    changes = get_changes(client, room, past_cursor())["changes"]

    assert changes == [{"publicId": str(message.public_id), "deleted": True}]


def test_tombstone_carries_nothing_else(db, client, director):
    """🔴 tombstone 에 reactions·thumbUrl 이 없다.

    전체 dict 를 만들면 `_thumb_url` 이 **죽은 사진에 presigned URL 을 발급**하려 들고,
    파일이 이미 정리됐으면 500 이 난다. 화면에서 뺄 때 나머지 정보는 쓸 데도 없다.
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
    """🔴 답장 연쇄 — 원본을 지우면 **답장도** 상대 화면에서 사라져야 한다.

    `_soft_delete_with_replies` 가 둘 다 UPDATE 하므로 트리거가 양쪽 updated_at 을
    올린다. 한쪽만 전파되면 인용 대상이 없는 답장이 화면에 남는다.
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


# ── 리액션 → 부모 touch ─────────────────────────────────────

def test_reaction_propagates_with_counts(db, client, director):
    """🔴 리액션이 **상대에게** 전파된다 — 이 통로를 만든 이유의 나머지 절반.

    message_reactions 에는 시각 칸이 아예 없어서(복합 PK + emoji 뿐) 그 표를 시간순으로
    훑는 게 **원천적으로 불가능**하다. 그래서 서비스 코드가 부모 message 를 touch 해
    UPDATE 를 유발하고, 값은 트리거가 채운다. 그 두 층이 다 살아 있어야 이게 통과한다.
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
    """`mine` 은 **보는 사람 기준**이다. 학부모가 누른 것을 선생님이 보면 mine=False."""
    parent = make_user(db)
    room = make_room(db, parent, "김지민")
    message = make_message(db, room, director, body="사진 대신")

    login_as(client, parent)
    client.post(f"/messages/{message.public_id}/reactions", json={"emoji": "👍"})

    login_as(client, director)
    (change,) = get_changes(client, room, past_cursor())["changes"]

    assert change["reactions"] == [{"emoji": "👍", "count": 1, "mine": False}]


# … (중략) …
