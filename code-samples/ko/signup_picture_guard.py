# JWT 토큰 생성/검증 + 로그인 사용자 DB 처리
import logging

from jose import jwt
from datetime import datetime, timedelta, timezone

from fastapi import Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from config import settings
from models.audit_log import ACTION_IDENTITY_ABSORB, ACTION_IDENTITY_LINK, AuditLog
from models.comment import Comment
from models.message import Message
from models.post import Post
from models.post_media import PostMedia
from models.review import Review
from models.room import Room
from models.student import Student
from models.student_parent import StudentParent
from models.user import User
from models.user_identity import UserIdentity

logger = logging.getLogger("grimsup.auth")

# … (중략) …

# 프사 URL 을 여기까지만 받는다 (인시던트).
#
# 🔴 **이 상수의 목적은 길이 제한이 아니라 "가입이 실패하지 않게" 하는 것이다.**
#    컬럼을 Text 로 바꿨으니 이제 길어서 INSERT 가 깨지는 일은 없다. 그런데도
#    가드를 두는 이유는 따로다 — **프사는 장식인데 그것 때문에 계정 생성이 막혔다.**
#    아이 그림을 보러 온 학부모가 프로필 사진 URL 때문에 문 앞에서 튕긴 것이다.
#    장식 필드는 어떤 값이 와도 **본체(가입)를 못 막아야 한다.**
#
#    그래서 방어가 두 겹이다:
#      ① 컬럼 Text     — 구글이 얼마를 주든 DB 가 안 터진다
#      ② 이 가드       — 그래도 비상식적으로 길면 버리고(None) 넘어간다
#    ①만 있으면 "그럼 10만 자가 오면?" 이 남고, ②만 있으면 상한을 잘못 잡는 순간
#    다시 오늘이 된다.
#
# 2000 인 근거: 실제로 터진 값이 1,132자였다. 그 두 배가 조금 안 되는 자리에
# 여유를 두되, 이 이상은 URL 이 아니라 뭔가 잘못된 값으로 본다.
# ⚠️ 숫자를 바꿀 일이 생기면 **여기만** 고친다 — DB 는 안 건드려도 된다.
MAX_PICTURE_LEN = 2000


def _safe_picture(url: str | None) -> str | None:
    """프사 URL 이 상한을 넘으면 **버린다**(None). 절대 예외를 던지지 않는다.

    None 을 돌려줘도 화면은 멀쩡하다 — `HeaderAvatar`·`Header` 둘 다
    picture 가 없으면 기본 실루엣으로 빠지게 돼 있다. 즉 **최악이 "프사가 안 보임"**
    이고, 그건 "가입이 안 됨" 과 비교할 값이 아니다.

    🔴 조용히 버리지 않고 **로그를 남긴다** — 프사가 안 나오는 사람이 생겼을 때
       "왜 저 사람만" 을 답할 수 있어야 한다. URL 자체는 안 남긴다(길고, 개인 자원이라).
       길이만 남겨도 "상한이 현실과 안 맞는다" 는 판단에 충분하다.
    """
    if url and len(url) > MAX_PICTURE_LEN:
        logger.warning(
            "picture_too_long", extra={"length": len(url), "limit": MAX_PICTURE_LEN}
        )
        return None
    return url
