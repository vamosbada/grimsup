# ── models/audit_log.py ──

"""AuditLog model — **who did what**.

## Why a table and not stdout logs

Not all logs are the same. A different purpose means a different place to store them.

    performance·error logs   "why is the system slow"   statistics, so the trend survives losing some   → stdout(Fly)
    audit log                "who saw this"             **that one row is the evidence**, so it cannot be lost   → this table

Performance logs can be sampled, audit cannot. That difference decides where they are stored.
What comes with keeping it in a table: retention happens by itself, it goes into the `pg_dump` backup, it can be
queried with SQL (you can ask **"who opened this room"**), and there is no need to look into the Fly log
retention period either.

## What it solves

The developer **can see every parent-teacher conversation.** And that cannot be prevented —
they own the DB, so even with roles split they can just go in with psql.

    ❌ block them from seeing      →  impossible
    ✅ seeing leaves a trace       →  possible

This is the basis for writing *"The developer can technically access it, but access leaves a record"* in
the policy, and … (omitted)

## 🔴 append-only — no UPDATE·DELETE code is written

With one person operating, **the audited person is the owner of the log**, so complete integrity is impossible in principle.
If I own the DB, I can delete this table too. Preventing that completely means sending it to an external log
service I cannot touch, and that is too much for this scale.

→ The realistic line is **"cannot be deleted by mistake or on impulse"**. The app has no path that deletes at all
  (INSERT only), and it is included in the backup. It can still be deleted with psql, and
  **leaving it with that limit known** is better than not knowing and thinking it is "safe".

## What is not recorded

Conversation content, photos and student names are **not recorded.** What stays here is only the fact of "saw it", and
"what was seen" is already held by the original data. Copying the content would put the retention and disposal rules
on this table as well.
"""
from datetime import datetime

from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from database import Base

# … (omitted) …


class AuditLog(Base):
    __tablename__ = "audit_logs"
    __table_args__ = (
        # There are two query axes, so two indexes. They cannot be merged — an index is matched **from the leading
        # column**, so (actor_id, created_at) cannot serve a room_id condition.
        Index("ix_audit_logs_actor_created", "actor_id", "created_at"),
        # 🔴 This is the path actually used — the way to answer when a parent asks "who looked at our room".
        Index("ix_audit_logs_room_created", "room_id", "created_at"),
    )

    # BigInteger — polling is not recorded, but room views pile up for years. The int limit is not a concern.
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)

    # 🔴 **If deleting the actor makes the record disappear, it is not an audit log.**
    #    A structure where "only the traces of the deleted person vanish" goes directly against the purpose of auditing.
    actor_id: Mapped[int] = mapped_column(Integer)

    action: Mapped[str] = mapped_column(String(40))

    # 🔴 SET NULL — even if the room is gone, **the fact of "saw it" has to stay.**
    #    With CASCADE, the moment a room is deleted, who looked at that room is gone entirely.
    #    (Same call as SET NULL on Message.student_id — the label is emptied but the record stays)
    room_id: Mapped[int | None] = mapped_column(
        ForeignKey("rooms.id", ondelete="SET NULL"), nullable=True
    )

    # --- Target · guardian — for now only consent.* rows fill these ---
    # target_user_id   : who the record is about = the child's **account** id (users.id)
    # guardian_user_id : id of the guardian who consented (users.id)
    #
    # 🔴 Why **only the value**, with no FK: a child's account is actually deleted on withdrawal (a legal guardian's deletion request · Article 36).
    #    RESTRICT would block the deletion, and SET NULL would leave only a blank. As a value, after the account is gone it
    #    stays as **a number nobody can identify** — the same conclusion as the principle above of not recording names.
    #    The cost: the DB does not check "is this an existing person". Only the approval code writes these columns and no user
    #    input comes in, so it is kept at the same level as the action string (the app is responsible).
    # Why not the student row id (students.id): the student row stays after graduation, so the name could be found again.
    # No index: approval records are a few dozen rows a year. When a query appears, then.
    target_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    guardian_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # timezone=True — Fly (UTC) and local (KST) differ. Without the label, the reader mistakes it for their own
    # time zone (same reason as the Room.created_at comment).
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

# Why the logger name is fixed to "grimsup.gallery":
# With `__name__` it becomes "gallery.service", and later, splitting or moving the file changes the name
# with it. Then **the condition used to filter the logs breaks silently.**
# With the `grimsup.*` prefix unified, "only our code's logs" can be picked at once
# (because stdout is the only place they mix with others' logs — uvicorn·sqlalchemy·botocore).
logger = logging.getLogger("grimsup.gallery")

# … (omitted) …


def record_room_open(db: Session, room: Room, user: User) -> None:
    """Record a room **view** in the audit log.

    ## Why only director

    The subject of auditing is *"the person who cannot be blocked"*. A parent opening **their own room** is their own
    data, so its audit value is 0, and recording it only adds rows.
    `director` **can legitimately open every room and there is no way to
    prevent that** — even with roles split, owning the DB means they can just go in with psql.
    → So instead of "block them from seeing", it goes with **"seeing leaves a trace"**.

    Side effect: when a parent asks *"who looked at our room"*, their own records are not mixed in, so
    the answer is clean.

    ## Why here and not get_owned_room

    `get_owned_room` is the entry point for **permission**, not for **viewing**. Put there,
    a row piles up on every 3-second poll and it becomes tens of thousands of rows a day — that is not "who saw it" but noise.
    → **The first fetch with no cursor** (mode=first) is the moment of "opened the room and actually received the conversation".

    ## 🔴 If it fails, the request fails too

    The reason the audit log exists is **"it is recorded without exception"**, and a path that silently skips it
    breaks that premise entirely. So it is not wrapped in try/except —
    if recording fails it is a 500, and **"viewed without a record"** cannot happen.
    It is the same DB, so in a situation where auditing would fail, the query itself would already have failed as well.

    ⚠️ It is append-only. A function that UPDATEs/DELETEs this table is **not written**
       (see the explanation of the limit in the model docstring).
    """
    if user.role != "director":
        return

    db.add(
        AuditLog(actor_id=user.id, action=ACTION_ROOM_OPEN, room_id=room.id)
    )
    db.commit()

    # Recorded in the table and in stdout too — not duplication, the uses differ.
    # The table is for **retention·query** (1 year, SQL), stdout is for **watching in real time** (watching it flow by in fly logs).
    logger.info(
        "audit", extra={"action": ACTION_ROOM_OPEN, "actor_id": user.id, "room_id": room.id}
    )
