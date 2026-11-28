# JWT token creation/verification + DB handling of the logged-in user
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

# … (omitted) …

# Profile picture URLs are accepted only up to here (incident).
#
# 🔴 **The purpose of this constant is not to limit length but to keep "signup from failing".**
#    The column is now Text, so an INSERT no longer breaks because it is long. The guard
#    is still there for a different reason — **the picture is decoration, and it blocked account creation.**
#    A parent who came to see their child's drawings was turned away at the door by a profile picture URL.
#    A decorative field, whatever value arrives, **must not be able to block the main thing (signup).**
#
#    So there are two layers of defense:
#      ① Text column   — whatever Google sends, the DB does not break
#      ② this guard    — if it is still absurdly long, drop it (None) and move on
#    With only ①, "then what if 100,000 characters arrive?" remains, and with only ②, the moment the limit is set wrong
#    it is today again.
#
# Why 2000: the value that actually broke was 1,132 characters. It leaves room at a little under twice that,
# and anything beyond is treated not as a URL but as a value that went wrong somewhere.
# ⚠️ If the number ever has to change, fix it **only here** — the DB does not need to be touched.
MAX_PICTURE_LEN = 2000


def _safe_picture(url: str | None) -> str | None:
    """If the profile picture URL is over the limit, **drop it** (None). It never raises.

    Returning None leaves the screen fine — both `HeaderAvatar` and `Header`
    fall back to the default silhouette when there is no picture. So **the worst case is "the picture does not show"**,
    and that is not comparable to "signup does not work".

    🔴 It is not dropped silently, it **leaves a log** — when someone's picture does not show,
       "why only that person" has to be answerable. The URL itself is not logged (it is long, and a personal resource).
       The length alone is enough to judge "the limit does not match reality".
    """
    if url and len(url) > MAX_PICTURE_LEN:
        logger.warning(
            "picture_too_long", extra={"length": len(url), "limit": MAX_PICTURE_LEN}
        )
        return None
    return url
