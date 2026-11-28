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


# … (omitted) …


def mark_read(db: Session, post: Post, user: User) -> None:
    """One "read" row. If it already exists, **nothing happens** — a refresh or a revisit does not raise the view count.

    Checking with SELECT and then INSERTing means that when the same person opens it in two tabs at once, both see "none" and
    both INSERT → the second one is a 500 from a PK violation. PostgreSQL's ON CONFLICT DO NOTHING makes that decision
    atomically in the DB, so there is no race. (It is the ORM's insert construct, not raw SQL)
    """
    db.execute(
        pg_insert(PostRead)
        .values(post_id=post.id, user_id=user.id)
        .on_conflict_do_nothing(index_elements=["post_id", "user_id"])
    )
    # My notifications on this post are marked read too (header badge). A new-post alert or a reaction alert — opening the same post settles it.
    # Same commit, so there is no half state of "read, but the badge stays".
    db.query(Notification).filter(
        Notification.user_id == user.id,
        Notification.post_id == post.id,
        Notification.read_at.is_(None),
    ).update({Notification.read_at: func.now()}, synchronize_session=False)
    db.commit()


# The numbers of one post — the default for a post nobody read · reacted to · commented on. A post missing from post_counts gets this (dict.get).
NO_COUNTS: dict = {"read": 0, "comments": 0, "reactions": {}}


def post_counts(db: Session, posts: list[Post]) -> dict[int, dict]:
    """Three numbers for several posts — {post.id: {"read": number of readers, "comments": number of comments, "reactions": {emoji: how many people}}}.

    This grew out of read_counts, which only counted views. When reactions and comment counts went onto the list cards (the teacher's request),
    it was gathered into one function so the detail and edit responses get the same shape.

    **One query per table, 3 in total.** Counting with all three tables in one JOIN multiplies the rows
    (3 readers × 2 comments = 6 rows → the numbers are wrong). Counting per post is N+1 (same reason as gallery list_rooms).
    Comments go through _alive_comments — deleted comments are not counted (the deleted_at filter lives in that one place).
    Reactions do not count removed rows (emoji NULL) — same rule as reaction_summary.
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


# … (omitted) …


# ──────────────────────────────────────────────────────────────────────
# Block 3-3. Reactions — one emoji on a post
# ──────────────────────────────────────────────────────────────────────
#
# One table, post_reactions (models/post_reaction.py). One per person — the composite PK enforces it.
# "Pressing the same one again removes it" is decided by the screen (PostReactions.tsx), which calls DELETE.
# The server only knows two things: "make it this one" (set) and "take it off" (remove).


def reaction_summary(db: Session, post: Post, user: User) -> tuple[dict[str, int], str | None]:
    """Exactly the shape the screen receives — ({emoji: how many people}, the emoji I put or None).
    An emoji nobody put is not in the dict (the screen treats it as 0).
    Removed rows (emoji NULL) are not counted. mine is simply None when it is NULL, so there is nothing to filter separately."""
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
    """Set my reaction to this emoji. Return value = **is this the first one on this post** (the router decides from it whether to send a push).

    Two steps — the same starting point as mark_read, with one more step:
      1. Try the insert first (ON CONFLICT DO NOTHING). If it goes in, RETURNING gives the row back → first
      2. If it did not go in (the row already exists), only fill in/change the emoji → no push
         Changing, and **removing and adding again**, both come here — because removing does not delete the row (remove_reaction).
         So turning it off and on still pushes only the first time
    Why it does not SELECT first is the same as mark_read — two quick presses both see "none" and
    both INSERT → the second one is a PK violation 500 (same shape as #4). Step 1 is decided atomically by the DB.

    Why not a single ON CONFLICT DO UPDATE: it does not tell you whether it inserted or updated.
    (The xmax trick that tells them apart is a PostgreSQL internal column, so it is not used)
    """
    inserted = db.execute(
        pg_insert(PostReaction)
        .values(post_id=post.id, user_id=user.id, emoji=emoji)
        .on_conflict_do_nothing(index_elements=["post_id", "user_id"])
        .returning(PostReaction.post_id)
    ).first()

    if inserted is None:
        # Rows are never deleted (remove = NULL), so there is always a row to change here. If the same person presses add and remove
        # at once, whichever commits later stays — it is one person's two buttons and that is enough, so it is not guarded further.
        db.query(PostReaction).filter(
            PostReaction.post_id == post.id, PostReaction.user_id == user.id
        ).update({"emoji": emoji})

    db.commit()
    return inserted is not None


def remove_reaction(db: Session, post: Post, user: User) -> None:
    """Remove my reaction = only empty the emoji (NULL). **The row is not deleted** — the row is the memory of "reacted before", so
    adding again is no longer the first time → one push only (emoji comment in models/post_reaction.py).
    Nothing there is not an error — pressed twice, or from two tabs, the result is the single "none"."""
    db.query(PostReaction).filter(
        PostReaction.post_id == post.id, PostReaction.user_id == user.id
    ).update({"emoji": None})
    db.commit()
