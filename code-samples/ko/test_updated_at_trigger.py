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


# … (중략) …


def test_updated_at_rises_on_bulk_update(db, client, director):
    """벌크 UPDATE(세션 flush 를 안 거치는 경로)에서도 updated_at 이 오른다.

    ⚠️ **이 테스트는 "트리거냐 onupdate 냐" 를 구분하지 못한다.** SQLAlchemy 는
       Query.update() 에도 onupdate 를 끼워 넣기 때문에 둘 다 통과한다.
       트리거를 고른 진짜 이유(= SQLAlchemy 가 아예 없는 경로)를 재현하려면 raw SQL 이
       필요한데, 그건 ORM only 규칙에 걸려 승인 사항이다.

       → **그 검증은 psql 로 직접 했다**:
         `UPDATE messages SET body = body WHERE id = ...` 를 Docker PG 에서 실행했고
         updated_at 이 sent_at(8/13) → 8/22 로 튀는 것을 눈으로 확인했다.
         여기 남는 것은 **앱 경로가 안 깨졌다는 회귀 방어**까지다.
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
