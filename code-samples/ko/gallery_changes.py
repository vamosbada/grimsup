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

# 빈 폴링을 몇 번에 한 번 남길지. 10 이면 90% 를 DEBUG 로 내린다.
#
# itertools.count 를 쓰는 이유: C 로 구현돼 있어 GIL 아래에서 원자적이다. 일반 정수를
# `+= 1` 하면 스레드가 겹칠 때 값이 어긋날 수 있는데(FastAPI 의 sync 핸들러는
# 스레드풀에서 돈다), 어차피 샘플링이라 정확도가 중요하진 않아도 **깨지는 코드를
# 남길 이유는 없다**.
#
# ⚠️ 프로세스마다 카운터가 따로다. 워커가 여럿이면 각자 1/10 을 뽑으므로 전체 비율은
#    그대로지만 시작점이 다르다 — 통계에는 영향이 없다.
EMPTY_POLL_SAMPLE_RATE = 10
_empty_poll_seq = count()

# … (중략) …


# 커서에서 이만큼 **빼고** 조회한다.
#
# 이유: PostgreSQL 의 now() 는 트랜잭션이 **시작된** 시각을 돌려준다 (커밋 시각이 아니다).
#       그래서 updated_at 에 찍힌 값과 그 행이 실제로 조회 가능해진 시점이 어긋난다.
#
#           12:00:00  트랜잭션 시작 → updated_at 에 00 이 찍힘
#           12:00:01  폴링 → 아직 커밋 전이라 안 보임. 커서는 01 로 전진
#           12:00:03  커밋 → 이제 보인다. 그런데 값은 여전히 00
#           12:00:04  폴링 "01 이후 줘" → 00 > 01 이 거짓 → **영영 탈락**
#
#       DB 는 "언제 보이기 시작했는지" 를 어디에도 저장하지 않는다. 필터가 볼 수 있는
#       재료는 updated_at 값 하나뿐이고, 거기엔 이른 시각이 들어 있다.
#       터지는 조건은 시작 시점이 아니라 **소요 시간**이다 — 트랜잭션이 폴링 하나를
#       건너뛸 만큼 길면 그 행은 영구히 누락되고, **에러가 나지 않아** 탐지도 안 된다.
#
# 대가: 같은 변경을 여러 번 받는다. 프론트 병합이 값 지정(= 로 덮어쓰기)이라 멱등이므로
#       결과가 바뀌지 않는다. 🔴 병합을 누적 연산(+=)으로 바꾸면 이 안전장치가 무너진다.
#       비용도 거의 없다 — 인덱스가 범위 시작점으로 바로 점프하므로 스캔하는 행 수는
#       시간 폭이 아니라 **실제 변경 건수**와 같다. 변경이 0건이면 5초든 30초든 0행이다.
#
# 🔴 마진은 폴링 간격(POLL_MS 3초)보다 커야 한다. 트랜잭션이 폴링 하나를 건너뛰는 게
#    문제 조건이므로 그걸 덮으려면 간격보다 커야 한다. **폴링 간격을 올리면 여기도 올릴 것.**
#
# ⚠️ 5초는 **미측정 추정치**다. 실제 트랜잭션 소요 분포를 아직 안 재봤다 —
#    로깅(loguru) 붙인 뒤 재조정한다. 근거 없는 매직 넘버로 보여 지우면 조용한 누락이
#    되돌아오므로, 이 주석을 지우지 말 것.
SAFE_MARGIN = timedelta(seconds=5)


def get_changes(
    db: Session, room: Room, user: User, since: datetime | None
) -> tuple[list[Message], dict[int, list[tuple[str, int, bool]]], datetime]:
    """방 하나에서 **바뀐** 메시지들. 폴링의 두 번째 통로다.

    get_messages 와 나란히 두는 이유는 **커서 규약이 왜 다른지**가 여기서 보이기 때문이다.

        get_messages   순서가 필요한 스트림   →  (sent_at, id) 튜플 커서
        get_changes    순서가 무의미한 집합   →  타임스탬프 커서

    튜플 커서를 여기 재사용할 수 **없다.** `after=publicId` 는 그 메시지를 기준점으로
    삼는데, 기준 메시지에 리액션이 붙으면 그 행의 updated_at 이 움직인다 —
    **커서가 스스로 이동한다.** sent_at 은 불변이라 기준점이 될 수 있었지만
    updated_at 은 안 된다. 그리고 여기엔 tie-break 도 필요 없다: 화면에 순서대로
    그리는 게 아니라 publicId 로 찾아 덮어쓰는 집합이라 순서 자체가 의미가 없다.

    🔴 **`deleted_at IS NULL` 을 걸지 않는다.** 걸면 지워진 행이 응답에서 빠지고,
       그러면 프론트는 "안 온 것" 과 "삭제된 것" 을 구별할 수 없다 — 목록에서 지울
       근거를 못 받는다. 지워진 행도 실어 보내고 라우터가 tombstone 으로 표시한다.
       ⚠️ 이건 *"deleted_at 필터는 진입점 한 곳에만"* 과 부딪히는 자리다.
          **부딪히는 걸 알고** 두 통로로 나눈 것이다 (진입·페이지네이션은 get_messages
          에서 계속 거른다).

    cursor 를 **DB 에서** 받는 이유: updated_at 을 찍는 건 DB 트리거의 now() 다.
    앱(Fly)에서 datetime.now() 로 만들면 비교하는 두 값이 서로 다른 머신의 시계가 된다.
    "시각은 그걸 찍는 쪽이 만든다" 를 지킨다.

    덤으로 now() 가 **트랜잭션 시작 시각**이라는 성질이 여기서는 안전한 방향으로 작동한다 —
    cursor 가 "조회를 시작한 시점" 이 되므로, 조회하는 동안 커밋된 변경은 커서 뒤에 남아
    다음 폴링에 잡힌다. 조회가 끝난 뒤 시각을 찍으면 그 구간이 통째로 사라진다.

    반환은 **값만** 이다 (dict 조립은 라우터 몫 — get_reactions 와 같은 규칙).
    """
    # 조회보다 **먼저** 찍는다. 위 docstring 의 이유.
    cursor: datetime = db.query(func.now()).scalar()

    # since 가 없으면 = "지금 이후만 보겠다" (방 진입). 조회할 게 없고 커서만 필요하다.
    # 🔴 프론트가 브라우저 시각으로 커서를 만들지 못하게 하려고 이 경로를 둔다 —
    #    폰 시계가 서버보다 앞서 있으면 그 구간의 변경을 영구히 놓치고, 역시 에러가 안 난다.
    #    **커서는 항상 서버가 발급한 값만 쓴다.**
    if since is None:
        # 방 진입 시 커서 발급. 이것도 남긴다 — 방을 몇 번 여는지가 폴링 통계의 분모다.
        logger.info(
            "changes_cursor_issued", extra={"room_id": room.id, "user_id": user.id}
        )
        return [], {}, cursor

    messages = (
        db.query(Message)
        .filter(
            Message.room_id == room.id,
            Message.updated_at > since - SAFE_MARGIN,
        )
        # 순서는 의미가 없지만(집합이다) 고정해두면 디버깅과 테스트가 편하다.
        .order_by(Message.updated_at, Message.id)
        .all()
    )

    # 살아있는 것만 리액션을 묻는다. 지워진 행은 tombstone 으로 나가므로 이모지가 필요 없고,
    # 애초에 화면에서 사라질 대상이라 집계가 낭비다.
    alive_ids = [m.id for m in messages if m.deleted_at is None]
    reactions = get_reactions(db, alive_ids, user.id)

    # 관측 — **이 네 숫자가 SSE 전환 판단과 SAFE_MARGIN 재조정의 재료다.**
    #    🔴 SSE 로 넘어가면 폴링 통계를 **영영 만들 수 없다.** 지금 심어야 한다.
    #
    #    margin_hits: 마진(5초) 덕분에 잡힌 건수. 즉 since 이전 시각인데도 딸려 온 것들.
    #      쿼리를 두 번 돌지 않는다 — 이미 받아온 결과에서 세면 되므로 **추가 비용 0**.
    #      계속 0 이면 마진을 줄여도 되고, 자주 잡히면 마진이 **실제로 누락을 막고 있다**는
    #      증거다. "미측정 추정치 5초" 를 숫자로 바꾸는 자리.
    #
    #    cursor_age_ms: 클라이언트 커서가 얼마나 오래됐나. 폴링이 밀리고 있으면 이게 커진다
    margin_hits = sum(1 for m in messages if m.updated_at <= since)
    empty = len(messages) == 0

    # 🔴 **빈 폴링은 샘플링한다**. 안 그러면 접속자 10명에 시간당 12,000줄이
    #    쌓이고, 장애 때 그 안에서 ERROR 하나를 찾아야 한다 — 신호가 소음에 묻힌다.
    #
    #    **성능은 통계라 일부만 봐도 되고, 감사는 개별
    #    사건이라 하나도 빠지면 안 된다.** 빈 폴링에서 얻는 정보는 "몇 %가 비었나" 하나뿐이고
    #    그건 1/10 만 봐도 나온다 (여론조사가 전 국민에게 안 묻는 것과 같다).
    #
    #    ⚠️ 변경이 **있었던** 폴링은 항상 남긴다 — 드물고, 그게 진짜 신호다.
    #    ⚠️ `sample_rate` 를 함께 남기는 게 중요하다. 없으면 나중에 집계할 때
    #       "빈 폴링이 10번이었다" 로 잘못 세게 된다 (실제로는 100번을 대표하는 10줄).
    sampled = empty and next(_empty_poll_seq) % EMPTY_POLL_SAMPLE_RATE != 0
    logger.log(
        # 샘플에서 빠진 줄도 버리지 않고 DEBUG 로 내린다 — 파고들 때 문턱만 낮추면
        # 전부 보인다. 로그를 아예 안 만들면 그 선택지가 사라진다.
        logging.DEBUG if sampled else logging.INFO,
        "changes_polled",
        extra={
            "room_id": room.id,
            "user_id": user.id,
            "change_count": len(messages),
            # 폴링 낭비의 크기. 이 비율이 곧 "폴링이 얼마나 헛도는가" 다.
            "empty": empty,
            "margin_hits": margin_hits,
            "cursor_age_ms": round((cursor - since).total_seconds() * 1000, 1),
            # 이 한 줄이 몇 번을 대표하는가. 변경이 있었던 줄은 1(=자기 자신만).
            "sample_rate": EMPTY_POLL_SAMPLE_RATE if empty else 1,
        },
    )

    return messages, reactions, cursor
