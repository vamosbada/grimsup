import logging
import re
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import BackgroundTasks, Depends, HTTPException
from sqlalchemy import func, select, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Query, Session

from PIL import UnidentifiedImageError
from PIL.Image import DecompressionBombError

from auth.deps import get_current_user
from models.comment import Comment
from models.notification import Notification
from models.post import Post
from models.post_media import PostMedia
from models.post_reaction import PostReaction
from models.post_read import PostRead
from models.student import Student
from models.user import User
from push.service import send_push
from storage import presign, upload_post_image

logger = logging.getLogger("grimsup.community")


# … (중략) …


def mark_read(db: Session, post: Post, user: User) -> None:
    """"읽었다" 한 줄. 이미 있으면 **아무 일도 안 한다** — 새로고침·재방문에 조회수가 안 는다.

    SELECT 로 있는지 보고 INSERT 하면 같은 사람이 두 탭에서 동시에 열 때 둘 다 "없다" 를 보고
    둘 다 INSERT → 두 번째가 PK 위반으로 500. PostgreSQL 의 ON CONFLICT DO NOTHING 은 그 판정을
    DB 가 원자적으로 하므로 경쟁이 없다. (ORM 의 insert 구성이지 날 SQL 이 아니다)
    """
    db.execute(
        pg_insert(PostRead)
        .values(post_id=post.id, user_id=user.id)
        .on_conflict_do_nothing(index_elements=["post_id", "user_id"])
    )
    # 이 글에 걸린 내 알림도 읽음 (헤더 뱃지). 새 글 알림이든 반응 알림이든 같은 글을 열면 끝난 것.
    # 같은 커밋이라 "읽었는데 뱃지는 남는" 반쪽 상태가 없다.
    db.query(Notification).filter(
        Notification.user_id == user.id,
        Notification.post_id == post.id,
        Notification.read_at.is_(None),
    ).update({Notification.read_at: func.now()}, synchronize_session=False)
    db.commit()


# 글 하나의 숫자들 — 아무도 안 읽고 · 안 달고 · 안 쓴 글의 기본값. post_counts 에 없는 글은 이걸로 (dict.get).
NO_COUNTS: dict = {"read": 0, "comments": 0, "reactions": {}}


def post_counts(db: Session, posts: list[Post]) -> dict[int, dict]:
    """글 여러 개의 숫자 셋 — {post.id: {"read": 읽은 사람 수, "comments": 댓글 수, "reactions": {이모지: 몇 명}}}.

    조회수만 세던 read_counts 를 키웠다. 목록 카드에 표정·댓글 수를 띄우면서 (선생님 요청)
    상세·수정 응답도 같은 모양을 받게 하려고 함수 하나로 모았다.

    표마다 **쿼리 1회씩, 모두 3회.** 세 표를 한 번에 JOIN 해서 세면 줄이 곱해진다
    (읽은 사람 3 × 댓글 2 = 6줄 → 숫자가 틀린다). 글마다 세면 N+1 (gallery list_rooms 와 같은 이유).
    댓글은 _alive_comments 를 거친다 — 지운 댓글은 안 센다 (deleted_at 필터는 거기 한 곳).
    반응은 뗀 줄(emoji NULL)을 안 센다 — reaction_summary 와 같은 규칙.
    """
    ids = [p.id for p in posts]
    if not ids:
        return {}
    out: dict[int, dict] = {i: {"read": 0, "comments": 0, "reactions": {}} for i in ids}

    reads = (
        db.query(PostRead.post_id, func.count())
        .filter(PostRead.post_id.in_(ids))
        .group_by(PostRead.post_id)
        .all()
    )
    for post_id, n in reads:
        out[post_id]["read"] = n

    comments = (
        _alive_comments(db)
        .with_entities(Comment.post_id, func.count())
        .filter(Comment.post_id.in_(ids))
        .group_by(Comment.post_id)
        .all()
    )
    for post_id, n in comments:
        out[post_id]["comments"] = n

    reactions = (
        db.query(PostReaction.post_id, PostReaction.emoji, func.count())
        .filter(PostReaction.post_id.in_(ids), PostReaction.emoji.isnot(None))
        .group_by(PostReaction.post_id, PostReaction.emoji)
        .all()
    )
    for post_id, emoji, n in reactions:
        out[post_id]["reactions"][emoji] = n

    return out


# … (중략) …


# ──────────────────────────────────────────────────────────────────────
# 블록 3-3. 반응 — 글에 이모지 하나
# ──────────────────────────────────────────────────────────────────────
#
# post_reactions 한 표 (models/post_reaction.py). 한 사람당 하나 — 복합 PK 가 강제한다.
# "같은 걸 다시 누르면 떼진다" 는 화면(PostReactions.tsx)이 판단해서 DELETE 를 부른다.
# 서버는 "이걸로 해줘"(set) 와 "떼줘"(remove) 두 가지만 안다.


def reaction_summary(db: Session, post: Post, user: User) -> tuple[dict[str, int], str | None]:
    """화면이 받는 모양 그대로 — ({이모지: 몇 명}, 내가 단 이모지 또는 None).
    아무도 안 단 이모지는 dict 에 없다 (화면이 0 으로 본다).
    뗀 줄(emoji NULL)은 세지 않는다. mine 은 NULL 이면 그대로 None 이라 따로 거를 게 없다."""
    rows = (
        db.query(PostReaction.emoji, func.count())
        .filter(PostReaction.post_id == post.id, PostReaction.emoji.isnot(None))
        .group_by(PostReaction.emoji)
        .all()
    )
    mine = db.scalar(
        select(PostReaction.emoji).where(
            PostReaction.post_id == post.id, PostReaction.user_id == user.id
        )
    )
    return {emoji: n for emoji, n in rows}, mine


def set_reaction(db: Session, post: Post, user: User, emoji: str) -> bool:
    """내 반응을 이 이모지로. 돌려주는 값 = **이 글에 처음 단 것인가** (푸시를 보낼지 라우터가 이걸로 정한다).

    두 단계 — mark_read 와 같은 출발점에 한 단계가 더 붙는다:
      1. 일단 넣어본다 (ON CONFLICT DO NOTHING). 들어가면 RETURNING 으로 줄이 돌아온다 → 처음
      2. 안 들어갔으면(줄이 이미 있다) 이모지만 채운다/바꾼다 → 푸시 ✗
         바꾸기도, **뗐다가 다시 달기**도 여기로 온다 — 떼기가 줄을 안 지우기 때문 (remove_reaction).
         그래서 껐다 켰다 해도 푸시는 처음 한 번뿐
    SELECT 로 먼저 보지 않는 이유는 mark_read 와 같다 — 두 번 빠르게 누르면 둘 다 "없다" 를 보고
    둘 다 INSERT → 두 번째가 PK 위반 500 (#4 와 같은 모양). 1단계는 DB 가 원자적으로 판정한다.

    ON CONFLICT DO UPDATE 한 번으로 안 하는 이유: 그건 넣었는지 바꿨는지 구분해서 돌려주지 않는다.
    (구분하는 xmax 꼼수는 PostgreSQL 내부 컬럼이라 쓰지 않는다)
    """
    inserted = db.execute(
        pg_insert(PostReaction)
        .values(post_id=post.id, user_id=user.id, emoji=emoji)
        .on_conflict_do_nothing(index_elements=["post_id", "user_id"])
        .returning(PostReaction.post_id)
    ).first()

    if inserted is None:
        # 줄은 지워지지 않으니(떼기 = NULL) 여기서 바꿀 줄은 항상 있다. 같은 사람이 동시에 달기·떼기를
        # 누르면 나중에 커밋된 쪽이 남는다 — 한 사람의 버튼 두 개라 그걸로 충분해서 따로 막지 않는다.
        db.query(PostReaction).filter(
            PostReaction.post_id == post.id, PostReaction.user_id == user.id
        ).update({"emoji": emoji})

    db.commit()
    return inserted is not None


def remove_reaction(db: Session, post: Post, user: User) -> None:
    """내 반응 떼기 = 이모지만 비운다(NULL). **줄은 지우지 않는다** — 줄이 "단 적 있다" 는 기억이라
    다시 달아도 처음이 아니게 된다 → 푸시 한 번 (models/post_reaction.py emoji 주석).
    없어도 에러가 아니다 — 두 번 눌러도, 두 탭에서 눌러도 결과는 "없음" 하나."""
    db.query(PostReaction).filter(
        PostReaction.post_id == post.id, PostReaction.user_id == user.id
    ).update({"emoji": None})
    db.commit()
