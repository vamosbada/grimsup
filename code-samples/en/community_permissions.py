"""Community — permission checks + reading, writing and pinning posts (the router is router.py).

Four tabs:
  notice  notices for parents    only parents read · only the teacher writes
  news    Grimsup news           everyone logged in reads · only the teacher writes
  works   show my drawing        students, parents and the teacher read and write
  talk    things I want to say   students, parents and the teacher read and write · private posts
Who does what is decided by the three tables below (READ_ROLES · WRITE_ROLES · COMMENT_ROLES).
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
# Block 1. Permission checks
# ──────────────────────────────────────────────────────────────────────

# tab → roles that can read. This is a **whitelist** (same reason as get_gallery_user in gallery/service.py —
# when a role or a tab is added, it stays blocked unless it is written here. A blacklist would open it).
#
# **Every tab requires status=active.** pending has the same permissions as not signed up.
#   news was left readable to pending ("anyone can check it"), and that was reversed a day later — the community
#   rule becomes the single "active only", and comment permission ("whoever can read the post") follows the same line.
READ_ROLES: dict[str, frozenset[str]] = {
    "notice": frozenset({"parent", "director"}),
    "news": frozenset({"guest", "student", "parent", "director"}),
    # guests cannot even look
    "works": frozenset({"student", "parent", "director"}),
    "talk": frozenset({"student", "parent", "director"}),
}

# tab → roles that can write a post. Why it is separate from READ_ROLES: **who reads ≠ who writes** —
# news is read by guests too, but only the teacher writes it. Same whitelist, so a tab or role missing from the table is blocked.
WRITE_ROLES: dict[str, frozenset[str]] = {
    "notice": frozenset({"director"}),
    "news": frozenset({"director"}),
    "works": frozenset({"student", "parent", "director"}),
    "talk": frozenset({"student", "parent", "director"}),
}

# roles that can write in any tab — for the photo endpoint (/uploads). **Computed from WRITE_ROLES**:
# written separately, it gets missed when the write table changes (same reason as the trouble from having two push tab-name tables).
_ANY_WRITE_ROLES: frozenset[str] = frozenset().union(*WRITE_ROLES.values())

def require_tab(tab: str) -> str:
    """Whether the tab string from the URL is a known tab. If not, **400**.

    Why 400: this is **input the user sent**, so bad input = 400 is right.
    In contrast, when branching on the tab of a post taken from the DB, it is just looked up with READ_ROLES[post.tab] —
    an unknown value is KeyError → 500 (fail-loud). That is not input but **data the code cannot branch on**,
    the same stance as the else of messages.type. Add a tab and extend only this, and it dies loudly in development and gets caught.
    """
    if tab not in READ_ROLES:
        raise HTTPException(status_code=400, detail="알 수 없는 게시판입니다")
    return tab


def can_read(user: User, tab: str) -> bool:
    """May this person read this tab. The router calls it **inside** the handler —
    the list is judged by ?tab= and a single post by the tab of the post taken from the DB, so it cannot be bound as a dependency (Depends).
    """
    # both role and status — with role alone, a parent awaiting approval (parent+pending) passes (same reason as the gallery).
    return user.status == "active" and user.role in READ_ROLES[tab]


def can_view_post(user: User, post: Post) -> bool:
    """May this person see **this one post**. can_read looks at the "tab", this looks at the "post".

    talk private post = only the author + the teacher. **Not parents either** — including a private post their child wrote.

    **Every** path that handles a single post (open · read · comments · reactions · delete) calls this function.
    The paths are not split by tab (all four tabs use the same /posts/{id}) and are independent of each other,
    so blocking only one means the next door (e.g. /comments) is hit directly. The decision is here, one place — if the rule changes, only here.
    is_private can be True only in talk (schemas.PostCreate gives 422 for other tabs) — the tab is not checked separately.
    Zero queries — it only looks at fields of the post already fetched.
    """
    # ① if the tab is not visible, done (a guest on a talk post)
    if not can_read(user, post.tab):
        return False
    # ② not a private post, so it is visible — every non-private post ends here and behaves exactly as now
    if not post.is_private:
        return True
    # ③ private post — only the teacher or the author. The parent of the child who wrote it is also False here
    return user.role == "director" or post.author_id == user.id


def can_write(user: User, tab: str) -> bool:
    """May this person write a post in this tab. Same shape as can_read.

    Why a function and not a dependency (Depends): the tab is inside the **request body**, so it can only be judged after the body is read.
    tab has already been filtered to known values by schemas.PostCreate — a KeyError here means the table is missing an entry (fail-loud).
    """
    return user.status == "active" and user.role in WRITE_ROLES[tab]


def get_community_uploader(user: User = Depends(get_current_user)) -> User:
    """Gate for the photo endpoint — passes **anyone who can write a post in any tab**. Otherwise 403.

    A photo is uploaded **first and separately** from the post, so at this moment it is unknown which tab's post it will go into.
    So it cannot be blocked per tab, and is blocked by "is there at least one tab this person can write in".
    If a student tries to put an uploaded photo into a notice post, saving the post (can_write) blocks it,
    and using a photo key someone else uploaded is blocked by _claim_media checking the uploader — nothing leaks.
    """
    if user.status == "active" and user.role in _ANY_WRITE_ROLES:
        return user
    raise HTTPException(status_code=403, detail="사진을 올릴 수 없습니다")


def get_community_director(user: User = Depends(get_current_user)) -> User:
    """Teacher-only gate — only director + active. Otherwise **403**.
    Used now by: seeing who read · editing a post · pinning.

    The name used to be `get_community_writer`. Once writing moved out to the per-tab can_write,
       everything left was "teacher only", so keeping writer reads as "parents pass too".
    Why a dependency: for these, the answer is the single "teacher" **regardless of tab**, so it finishes before the handler from the request alone.
    Several paths use the same rule with one Depends line — with an if inside the handler, missing one opens it silently.
    Why 403: the community is in the menu, so there is nothing to hide (same call as the gallery, unlike admin's 404).
    """
    if user.role == "director" and user.status == "active":
        return user
    raise HTTPException(status_code=403, detail="선생님만 할 수 있습니다")
