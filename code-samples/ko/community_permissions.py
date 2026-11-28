"""커뮤니티 — 권한 판정 + 글 조회·작성·고정 (라우터는 router.py).

탭 넷:
  notice  학부모 공지          학부모만 읽음 · 선생님만 씀
  news    그림숲 소식          로그인한 사람 전부 읽음 · 선생님만 씀
  works   내 그림 자랑         학생·학부모·선생님 읽고 씀
  talk    하고 싶은 이야기     학생·학부모·선생님 읽고 씀 · 비밀글
누가 무엇을 하는지는 아래 표 셋(READ_ROLES · WRITE_ROLES · COMMENT_ROLES)이 정한다.
"""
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


# ──────────────────────────────────────────────────────────────────────
# 블록 1. 권한 판정
# ──────────────────────────────────────────────────────────────────────

# 탭 → 읽을 수 있는 role. **화이트리스트**다 (gallery/service.py get_gallery_user 와 같은 이유 —
# role 이나 탭이 늘어도 여기 적지 않으면 자동으로 막힌다. 블랙리스트면 자동으로 열린다).
#
# **모든 탭이 status=active 를 요구한다.** pending 은 미가입과 권한이 같다.
#   news 를 pending 도 읽게 뒀는데("누구나 확인"), 하루 만에 뒤집었다 — 커뮤니티 규칙이
#   "active 만" 하나로 단순해지고, 댓글 권한("글을 읽을 수 있는 사람")도 같은 선을 탄다.
READ_ROLES: dict[str, frozenset[str]] = {
    "notice": frozenset({"parent", "director"}),
    "news": frozenset({"guest", "student", "parent", "director"}),
    # 게스트는 구경도 ✗
    "works": frozenset({"student", "parent", "director"}),
    "talk": frozenset({"student", "parent", "director"}),
}

# 탭 → 글을 쓸 수 있는 role. READ_ROLES 와 따로 두는 이유: **읽는 사람 ≠ 쓰는 사람** —
# 소식은 게스트까지 읽지만 쓰는 건 선생님뿐이다. 같은 화이트리스트라 표에 없는 탭·role 은 자동으로 막힌다.
WRITE_ROLES: dict[str, frozenset[str]] = {
    "notice": frozenset({"director"}),
    "news": frozenset({"director"}),
    "works": frozenset({"student", "parent", "director"}),
    "talk": frozenset({"student", "parent", "director"}),
}

# 어느 탭에든 쓸 수 있는 role — 사진 창구(/uploads)용. **WRITE_ROLES 에서 계산**한다:
# 따로 적으면 쓰기표를 고칠 때 여기를 빠뜨린다 (push 탭 이름 표가 둘이라 생긴 일과 같은 이유).
_ANY_WRITE_ROLES: frozenset[str] = frozenset().union(*WRITE_ROLES.values())

def require_tab(tab: str) -> str:
    """URL 로 온 tab 글자가 아는 탭인지. 아니면 **400**.

    400 인 이유: 이건 **사용자가 보낸 입력**이라 잘못된 입력 = 400 이 맞다.
    반대로 DB 에서 꺼낸 글의 tab 을 가를 때는 READ_ROLES[post.tab] 로 그냥 꺼낸다 —
    모르는 값이면 KeyError → 500 (fail-loud). 그건 입력이 아니라 **코드가 못 가르는 데이터**라
    messages.type 의 else 와 같은 태도다. 탭을 추가하고 여기만 늘리면 개발 중에 크게 죽어서 잡힌다.
    """
    if tab not in READ_ROLES:
        raise HTTPException(status_code=400, detail="알 수 없는 게시판입니다")
    return tab


def can_read(user: User, tab: str) -> bool:
    """이 사람이 이 탭을 읽어도 되나. 라우터가 핸들러 **안에서** 부른다 —
    목록은 ?tab= 로, 글 하나는 DB 에서 꺼낸 글의 tab 으로 판정하므로 의존성(Depends)으로 못 묶는다.
    """
    # role 과 status 둘 다 — role 만 보면 승인 대기 학부모(parent+pending)가 통과한다 (갤러리와 같은 이유).
    return user.status == "active" and user.role in READ_ROLES[tab]


def can_view_post(user: User, post: Post) -> bool:
    """이 사람이 **이 글 하나**를 봐도 되나. can_read 는 "탭" 을, 이건 "글" 을 본다.

    talk 비밀글 = 쓴 사람 + 선생님만. **부모도 ✗** — 아이가 쓴 비밀글 포함.

    글 하나를 다루는 통로 **전부**(열기 · 읽음 · 댓글 · 반응 · 삭제)가 이 함수를 부른다.
    통로는 탭별로 나뉘어 있지 않고(네 탭이 같은 /posts/{id} 를 쓴다) 서로 독립이라,
    한 곳만 막으면 다른 문(예: /comments)을 바로 쳐서 들어온다. 판단은 여기 한 곳 — 규칙이 바뀌면 여기만.
    is_private 는 talk 에서만 True 가 될 수 있다 (schemas.PostCreate 가 다른 탭은 422) — 탭을 따로 안 본다.
    쿼리 0 — 이미 꺼낸 post 의 칸만 본다.
    """
    # ① 탭부터 못 보면 끝 (게스트가 talk 글)
    if not can_read(user, post.tab):
        return False
    # ② 비밀글이 아니면 볼 수 있다 — 비밀글 아닌 글은 전부 여기서 끝나서 지금과 똑같이 동작한다
    if not post.is_private:
        return True
    # ③ 비밀글 — 선생님이거나 쓴 본인만. 쓴 아이의 부모도 여기서 False
    return user.role == "director" or post.author_id == user.id


def can_write(user: User, tab: str) -> bool:
    """이 사람이 이 탭에 글을 써도 되나. can_read 와 같은 모양.

    의존성(Depends)이 아니라 함수인 이유: 탭이 **요청 본문** 안에 있어서 본문을 읽은 뒤에야 판정할 수 있다.
    tab 은 schemas.PostCreate 가 이미 아는 값으로 걸렀다 — 여기서 KeyError 면 표를 빠뜨린 것 (fail-loud).
    """
    return user.status == "active" and user.role in WRITE_ROLES[tab]


def get_community_uploader(user: User = Depends(get_current_user)) -> User:
    """사진 창구 관문 — **어느 탭에든 글을 쓸 수 있는 사람**이면 통과. 아니면 403.

    사진은 글보다 **먼저, 따로** 올라와서 이 순간엔 어느 탭 글에 들어갈지 모른다.
    그래서 탭별로 못 막고 "쓸 수 있는 탭이 하나라도 있나" 로 막는다.
    학생이 올린 사진을 공지 글에 넣으려 해도 글 저장(can_write)에서 막히고,
    남이 올린 사진 key 를 가져다 쓰는 건 _claim_media 가 올린 사람을 확인해 막는다 — 새는 곳 없음.
    """
    if user.status == "active" and user.role in _ANY_WRITE_ROLES:
        return user
    raise HTTPException(status_code=403, detail="사진을 올릴 수 없습니다")


def get_community_director(user: User = Depends(get_current_user)) -> User:
    """선생님 전용 관문 — director + active 만. 아니면 **403**.
    지금 쓰는 곳: 읽은 사람 보기 · 글 수정 · 고정.

    이름이 `get_community_writer` 였다. 글쓰기가 탭별 can_write 로 빠지고 나니
       남은 일이 전부 "선생님만" 이라, writer 로 두면 "학부모도 통과하겠지" 로 읽힌다.
    의존성인 이유: 이 일들은 **탭과 무관하게** 답이 "선생님" 하나라 요청만 보고 핸들러 전에 끝난다.
    여러 통로가 Depends 한 줄로 같은 규칙을 쓴다 — 핸들러 안 if 문이면 하나 빠뜨렸을 때 조용히 열린다.
    403 인 이유: 커뮤니티는 메뉴에 있어 숨길 게 없다 (갤러리와 같은 판단, admin 의 404 와 다름).
    """
    if user.role == "director" and user.status == "active":
        return user
    raise HTTPException(status_code=403, detail="선생님만 할 수 있습니다")
