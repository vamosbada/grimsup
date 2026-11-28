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
# With `__name__` it becomes "gallery.service", and when the file is later split or moved the name
# changes with it. Then **the condition used to filter the logs breaks silently.**
# With the prefix unified as `grimsup.*`, "only our code's logs" can be picked at once
# (because the only place they mix with other logs — uvicorn·sqlalchemy·botocore — is stdout).
logger = logging.getLogger("grimsup.gallery")

# How often an empty poll is kept. At 10, 90% goes down to DEBUG.
#
# Why itertools.count: it is implemented in C, so it is atomic under the GIL. With a plain integer and
# `+= 1`, the value can drift when threads overlap (FastAPI's sync handlers run in a
# thread pool), and although accuracy does not matter much since this is sampling, **there is no reason
# to leave code that breaks**.
#
# ⚠️ The counter is separate per process. With several workers each one picks 1/10, so the overall ratio
#    stays the same but the starting points differ — it does not affect the statistics.
EMPTY_POLL_SAMPLE_RATE = 10
_empty_poll_seq = count()

# … (omitted) …


# The query looks back from the cursor **by this much**.
#
# Reason: PostgreSQL's now() returns the time the transaction **started** (not the commit time).
#       So the value stamped in updated_at and the moment the row actually becomes visible do not line up.
#
#           12:00:00  transaction starts → 00 is stamped in updated_at
#           12:00:01  poll → not committed yet, so not visible. The cursor advances to 01
#           12:00:03  commit → visible now. But the value is still 00
#           12:00:04  poll "give me after 01" → 00 > 01 is false → **dropped forever**
#
#       The DB does not store "when it became visible" anywhere. The only material the filter can
#       look at is the updated_at value, and that holds the earlier time.
#       What triggers it is not the start time but **the duration** — if a transaction is long enough
#       to skip one poll, that row is missed permanently, and **since no error is raised** it is not detected either.
#
# Cost: the same change is received several times. The frontend merge is assignment (overwrite with =), so it is
#       idempotent and the result does not change. 🔴 If the merge is changed to an accumulating operation (+=), this safeguard collapses.
#       There is almost no cost either — the index jumps straight to the start of the range, so the number of rows scanned
#       equals **the actual number of changes**, not the width of the time window. With 0 changes it is 0 rows, whether 5 seconds or 30.
#
# 🔴 The margin has to be larger than the poll interval (POLL_MS 3 seconds). The problem condition is a transaction
#    skipping one poll, so covering that needs more than the interval. **If the poll interval is raised, raise this too.**
#
# ⚠️ 5 seconds is **an unmeasured estimate**. The actual distribution of transaction durations has not been measured yet —
#    it will be readjusted after logging (loguru) is attached. If it is deleted because it looks like a magic number
#    with no basis, the silent loss comes back, so do not delete this comment.
SAFE_MARGIN = timedelta(seconds=5)


def get_changes(
    db: Session, room: Room, user: User, since: datetime | None
) -> tuple[list[Message], dict[int, list[tuple[str, int, bool]]], datetime]:
    """The messages that **changed** in one room. This is the second channel of polling.

    It sits next to get_messages because **why the cursor conventions differ** shows here.

        get_messages   a stream that needs order      →  (sent_at, id) tuple cursor
        get_changes    a set where order is meaningless →  timestamp cursor

    The tuple cursor **cannot** be reused here. `after=publicId` takes that message as the reference
    point, and when a reaction is added to the reference message, that row's updated_at moves —
    **the cursor moves by itself.** sent_at is immutable, so it could be a reference point, but
    updated_at cannot. And no tie-break is needed here either: this is not drawn on screen in
    order but is a set that is found by publicId and overwritten, so order itself has no meaning.

    🔴 **`deleted_at IS NULL` is not applied.** If it is, deleted rows drop out of the response,
       and then the frontend cannot tell "did not come" from "was deleted" — it gets no grounds
       to remove it from the list. Deleted rows are sent too, and the router marks them as tombstones.
       ⚠️ This is a place that collides with *"the deleted_at filter in one entry point only"*.
          It was split into two channels **knowing that it collides** (entry·pagination keep
          filtering in get_messages).

    Why cursor is taken **from the DB**: what stamps updated_at is now() in the DB trigger.
    If it were made with datetime.now() in the app (Fly), the two values being compared would be clocks of different machines.
    This keeps "the time is made by the side that stamps it".

    As a bonus, the property that now() is **the transaction start time** works in the safe direction here —
    cursor becomes "the moment the query started", so changes committed during the query stay behind the cursor and
    are caught on the next poll. If the time were stamped after the query finished, that interval would disappear whole.

    The return is **values only** (building the dict is the router's job — the same rule as get_reactions).
    """
    # Stamped **before** the query. The reason is in the docstring above.
    cursor: datetime = db.query(func.now()).scalar()

    # No since = "I will look only from now on" (entering the room). There is nothing to query and only the cursor is needed.
    # 🔴 This path exists so that the frontend cannot make a cursor from the browser clock —
    #    if the phone clock is ahead of the server, the changes in that interval are missed permanently, and again no error is raised.
    #    **The cursor is always a value issued by the server, nothing else.**
    if since is None:
        # Cursor issued on entering the room. This is logged too — how many times a room is opened is the denominator of the polling statistics.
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
        # The order has no meaning (it is a set), but fixing it makes debugging and tests easier.
        .order_by(Message.updated_at, Message.id)
        .all()
    )

    # Reactions are asked only for the live ones. Deleted rows go out as tombstones, so they need no emoji,
    # and they are going to disappear from the screen anyway, so counting them is waste.
    alive_ids = [m.id for m in messages if m.deleted_at is None]
    reactions = get_reactions(db, alive_ids, user.id)

    # Observability — **these four numbers are the material for deciding the move to SSE and for readjusting SAFE_MARGIN.**
    #    🔴 Once this moves to SSE, polling statistics **can never be produced again.** They have to be planted now.
    #
    #    margin_hits: the count caught thanks to the margin (5 seconds). That is, the ones that came along even though their time is before since.
    #      The query is not run twice — it can be counted from the result already fetched, so **the extra cost is 0**.
    #      If it stays at 0 the margin can be reduced, and if it is caught often, that is evidence the margin **is actually
    #      preventing loss**. This is where "an unmeasured estimate of 5 seconds" turns into a number.
    #
    #    cursor_age_ms: how old the client's cursor is. If polling is falling behind, this grows
    margin_hits = sum(1 for m in messages if m.updated_at <= since)
    empty = len(messages) == 0

    # 🔴 **Empty polls are sampled**. Otherwise 10 connected users pile up 12,000 lines per hour,
    #    and during an incident one ERROR has to be found in there — the signal is buried in noise.
    #
    #    **Performance is statistics, so looking at a part is enough; audit is individual
    #    events, so not one may be missing.** The only information an empty poll gives is "what % was empty", and
    #    that comes out from looking at 1/10 (the same way an opinion poll does not ask the whole nation).
    #
    #    ⚠️ A poll that **had** changes is always kept — it is rare, and that is the real signal.
    #    ⚠️ Keeping `sample_rate` alongside matters. Without it, a later aggregation
    #       counts it wrongly as "there were 10 empty polls" (it is really 10 lines standing for 100).
    sampled = empty and next(_empty_poll_seq) % EMPTY_POLL_SAMPLE_RATE != 0
    logger.log(
        # Lines left out of the sample are not thrown away either; they go down to DEBUG — when digging in, lowering the
        # threshold shows all of them. If the log is not made at all, that option disappears.
        logging.DEBUG if sampled else logging.INFO,
        "changes_polled",
        extra={
            "room_id": room.id,
            "user_id": user.id,
            "change_count": len(messages),
            # The size of the polling waste. This ratio is "how much polling spins for nothing".
            "empty": empty,
            "margin_hits": margin_hits,
            "cursor_age_ms": round((cursor - since).total_seconds() * 1000, 1),
            # How many polls this one line stands for. A line that had changes is 1 (= only itself).
            "sample_rate": EMPTY_POLL_SAMPLE_RATE if empty else 1,
        },
    )

    return messages, reactions, cursor
