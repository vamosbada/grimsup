# ── models/audit_log.py ──

"""AuditLog 모델 — **누가 무엇을 했는지**.

## 왜 stdout 로그가 아니라 표인가

로그라고 다 같은 게 아니다. 목적이 다르면 저장 위치도 갈린다.

    성능·에러 로그   "시스템이 왜 느린가"   통계라 일부 잃어도 추세가 남는다   → stdout(Fly)
    감사 로그        "누가 이걸 봤나"       **그 한 건이 증거**라 못 잃는다     → 이 표

성능 로그는 샘플링해도 되지만 감사는 안 된다. 그 차이가 저장 위치를 가른다.
표에 두면 따라오는 것: 보관이 저절로 되고, `pg_dump` 백업에 함께 들어가고, SQL 로
조회되며(**"이 방을 누가 열었나"** 를 물어볼 수 있다), Fly 로그 보관 기간을 조사할
필요도 없어진다.

## 무엇을 푸는가

개발자는 **모든 학부모-선생님 대화를 볼 수 있다.** 그리고 그건 막을 수가 없다 —
DB 를 소유하니까 role 을 나눠도 psql 로 들어가면 그만이다.

    ❌ 못 보게 막는다      →  불가능
    ✅ 보면 흔적이 남는다   →  가능

이게 방침에 *"개발자가 기술적으로 접근할 수 있으나 접근 시 기록이 남습니다"* 를 쓸
근거이자, … (중략)

## 🔴 append-only — UPDATE·DELETE 코드를 만들지 않는다

1인 운영에서는 **감사 대상자가 곧 로그 소유자**라 완전한 무결성이 원리적으로 불가능하다.
내가 DB 주인이면 이 표도 지울 수 있다. 완전히 막으려면 내가 못 건드리는 외부 로그
서비스로 보내야 하는데 그건 이 규모에 과하다.

→ 현실적 한계선은 **"실수나 충동으로는 못 지우는"** 수준이다. 앱에 지우는 경로를 아예
  안 만들고(INSERT 만), 백업에 포함시킨다. psql 로는 여전히 지울 수 있고,
  **그 한계를 아는 상태로 두는 것**이 모르고 "안전하다" 고 여기는 것보다 낫다.

## 남기지 않는 것

대화 내용·사진·학생 이름은 **안 남긴다.** 여기 남는 건 "봤다" 는 사실뿐이고,
"무엇을 봤나" 는 원래 데이터가 이미 들고 있다. 내용을 복사하면 보관기간·파기 규정이
이 표에도 그대로 걸린다.
"""
from datetime import datetime

from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from database import Base

# … (중략) …


class AuditLog(Base):
    __tablename__ = "audit_logs"
    __table_args__ = (
        # 조회 축이 둘이라 색인도 둘이다. 하나로 못 합친다 — 인덱스는 **선두 컬럼부터**
        # 매칭되므로 (actor_id, created_at) 으로는 room_id 조건을 탈 수 없다.
        Index("ix_audit_logs_actor_created", "actor_id", "created_at"),
        # 🔴 이쪽이 실사용 경로다 — 학부모가 "누가 우리 방을 봤나요" 라고 물었을 때 답하는 길.
        Index("ix_audit_logs_room_created", "room_id", "created_at"),
    )

    # BigInteger — 폴링은 안 남기지만 방 열람이 몇 년 쌓인다. int 상한을 안 본다.
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)

    # 🔴 **행위자를 지웠다고 기록이 사라지면 감사 로그가 아니다.**
    #    "지운 사람의 흔적만 없어지는" 구조는 감사의 목적과 정면으로 어긋난다.
    actor_id: Mapped[int] = mapped_column(Integer)

    action: Mapped[str] = mapped_column(String(40))

    # 🔴 SET NULL — 방이 사라져도 **"봤다" 는 사실은 남아야 한다.**
    #    CASCADE 면 방을 지우는 순간 그 방을 누가 봤는지가 통째로 없어진다.
    #    (Message.student_id 의 SET NULL 과 같은 판단 — 표시는 비우되 기록은 남긴다)
    room_id: Mapped[int | None] = mapped_column(
        ForeignKey("rooms.id", ondelete="SET NULL"), nullable=True
    )

    # --- 대상 · 보호자 — 지금은 consent.* 줄만 채운다 ---
    # target_user_id   : 누구에 대한 기록인가 = 아이 **계정** id (users.id)
    # guardian_user_id : 동의한 보호자 id (users.id)
    #
    # 🔴 FK 없이 **값만** 두는 이유: 아이 계정은 탈퇴 때 실제로 지운다 (법정대리인 삭제 요구 · 제36조).
    #    RESTRICT 면 못 지우고, SET NULL 이면 빈칸만 남는다. 값으로 두면 계정이 사라진 뒤
    #    **누군지 알 수 없는 번호**로 남는다 — 이름을 안 남기는 위 원칙과 같은 결론.
    #    대가: DB 가 "있는 사람인지" 를 검사하지 않는다. 이 칸은 승인 코드만 쓰고 사용자 입력이
    #    안 들어와서 action 문자열과 같은 수준(앱이 책임)으로 둔다.
    # 학생 줄 id(students.id) 가 아닌 이유: 학생 줄은 졸업 후에도 남아 이름을 다시 찾을 수 있다.
    # 인덱스 없음: 승인 기록은 1년에 몇십 줄. 조회가 생기면 그때.
    target_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    guardian_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # timezone=True — Fly(UTC)와 로컬(KST)이 다르다. 라벨이 없으면 보는 쪽이 제 시간대로
    # 착각한다 (Room.created_at 주석과 같은 이유).
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    def __repr__(self) -> str:
        return (
            f"<AuditLog actor_id={self.actor_id} "
            f"action={self.action} room_id={self.room_id}>"
        )


# ── gallery/service.py ──

import logging
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from itertools import count

from fastapi import Depends, HTTPException
from PIL import UnidentifiedImageError
from PIL.Image import DecompressionBombError
from sqlalchemy import and_, func, or_, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, aliased

from auth.deps import get_current_user
from community.schemas import is_giphy_url
from database import get_db
from models.audit_log import ACTION_ROOM_OPEN, AuditLog
from models.message import Message
from models.message_reaction import MessageReaction
from models.room import Room
from models.room_read import RoomRead
from models.student import Student
from models.student_parent import StudentParent
from models.user import User
from storage import upload_photo

# 로거 이름을 "grimsup.gallery" 로 고정하는 이유:
# `__name__` 을 쓰면 "gallery.service" 가 되는데, 나중에 파일을 쪼개거나 옮기면 이름이
# 따라 바뀐다. 그러면 **로그를 걸러 보던 조건이 조용히 깨진다.**
# `grimsup.*` 로 접두사를 통일하면 "우리 코드 로그만" 을 한 번에 고를 수 있다
# (남의 로그 — uvicorn·sqlalchemy·botocore — 와 섞이는 곳이 stdout 하나뿐이므로).
logger = logging.getLogger("grimsup.gallery")

# … (중략) …


def record_room_open(db: Session, room: Room, user: User) -> None:
    """방 **열람**을 감사 로그에 남긴다.

    ## 왜 director 만인가

    감사의 대상은 *"막을 수 없는 사람"* 이다. 학부모가 **자기 방**을 여는 건 자기
    데이터라 감사 가치가 0 이고, 남기면 행 수만 는다.
    `director` 는 **모든 방을 정당하게 열 수 있고 그걸 막을 방법이
    없다** — role 을 나눠도 DB 를 소유하면 psql 로 들어가면 그만이다.
    → 그래서 "못 보게 막는다" 대신 **"보면 흔적이 남는다"** 로 간다.

    부수 효과: 학부모가 *"누가 우리 방을 봤나요"* 라고 물었을 때 본인 기록이 안 섞여서
    답이 깔끔해진다.

    ## 왜 get_owned_room 이 아니라 여기인가

    `get_owned_room` 은 **권한** 진입점이지 **열람** 진입점이 아니다. 거기 심으면
    3초 폴링마다 한 행씩 쌓여서 하루 수만 행이 된다 — 그건 "누가 봤나" 가 아니라 소음이다.
    → **커서 없는 첫 조회**(mode=first)가 "방을 열어 대화를 실제로 받아간" 시점이다.

    ## 🔴 실패하면 요청도 실패한다

    감사 로그의 존재 이유가 **"예외 없이 남는다"** 인데, 조용히 빠지는 경로를 만들면
    그 전제가 통째로 깨진다. 그래서 try/except 로 감싸지 않는다 —
    기록에 실패하면 500 이 나고, **"기록 없이 본 것"** 이 성립하지 않는다.
    같은 DB 라 감사가 실패할 상황이면 조회 자체도 이미 실패했을 상태이기도 하다.

    ⚠️ append-only 다. 이 표를 UPDATE/DELETE 하는 함수는 **만들지 않는다**
       (모델 docstring 의 한계 설명 참고).
    """
    if user.role != "director":
        return

    db.add(
        AuditLog(actor_id=user.id, action=ACTION_ROOM_OPEN, room_id=room.id)
    )
    db.commit()

    # 표에도 남기고 stdout 에도 남긴다 — 중복이 아니라 용도가 다르다.
    # 표는 **보관·조회**(1년, SQL), stdout 은 **실시간 관찰**(fly logs 로 흐르는 걸 본다).
    logger.info(
        "audit", extra={"action": ACTION_ROOM_OPEN, "actor_id": user.id, "room_id": room.id}
    )
