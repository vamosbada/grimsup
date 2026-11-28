"""add messages updated_at with trigger

Revision ID: c1c3192ec6f0
Revises: 4eb435e958e9
Create Date: 2026-08-22 17:13:43.540289

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c1c3192ec6f0'
down_revision: Union[str, Sequence[str], None] = '4eb435e958e9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # ① The column. server_default is **for INSERT** (so that a new message has a value).
    #    Updating is the job of the ④ trigger — for why onupdate= is not used, see the comment in the model file.
    #
    #    Why nullable=False can be set right now: with a server_default,
    #    Postgres creates the column while filling existing rows with that value. Setting
    #    NOT NULL without a default fails the migration, because existing rows have no value to fill in.
    op.add_column(
        "messages",
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )

    # ② Backfill. Because of ①, updated_at on every existing row becomes the same
    #    "time the migration ran". Left like that, on the first poll right after deploy **the whole room** is
    #    caught as **"just changed"** and comes down in full. It is put back to the original time, sent_at.
    op.execute("UPDATE messages SET updated_at = sent_at")

    # ③ Index. The existing ix_messages_room_id_sent_at is an index sorted by sent_at, so
    #    it cannot be used for an updated_at range condition (an index is matched in order from the leading column).
    #    The column order is **equality first, range after** — narrow hard with room_id, then cut inside that.
    #    This query runs every 3 seconds, so if a seq scan runs it is felt right away.
    op.create_index(
        "ix_messages_room_updated", "messages", ["room_id", "updated_at"]
    )

    # ④ Trigger. This is **what actually updates updated_at**.
    #
    #    Why the DB and not the app (onupdate): onupdate is a feature where SQLAlchemy inserts the
    #    column when it builds the UPDATE statement, so it does not work on an UPDATE that does not go through
    #    the ORM. If `UPDATE messages SET deleted_at = now()` is
    #    typed in directly, the photo is deleted but updated_at does not move, so **only the propagation
    #    fails, with no error.**
    #
    #    ⚠️ This trigger reacts only to UPDATE on messages. Reactions are INSERTed/DELETEd in
    #       message_reactions, so there is nothing for it to fire on → the service code has to explicitly
    #       touch the parent to **cause** an UPDATE, and filling the value is then done by this trigger.
    #       (Two layers. Without the first, the second never runs at all)
    #
    #    📌 **The same trigger is also at the end of models/message.py** (for create_all — pytest does
    #       not run migrations). Do not merge them: a migration is *a snapshot of that moment*,
    #       so if a constant is shared, fixing the trigger later changes the meaning of the past
    #       migration retroactively. To change the trigger: **a new migration + the model side at the same time**.
    op.execute(
        """
        CREATE FUNCTION set_messages_updated_at() RETURNS trigger AS $$
        BEGIN
          NEW.updated_at = now();
          RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_messages_updated_at
        BEFORE UPDATE ON messages
        FOR EACH ROW EXECUTE FUNCTION set_messages_updated_at();
        """
    )


def downgrade() -> None:
    """Downgrade schema."""
    # Undo in the reverse order of creation. The trigger depends on the function, so the trigger is dropped first —
    # the other way round it is refused with "another object is using this function".
    op.execute("DROP TRIGGER IF EXISTS trg_messages_updated_at ON messages")
    op.execute("DROP FUNCTION IF EXISTS set_messages_updated_at()")
    op.drop_index("ix_messages_room_updated", table_name="messages")
    op.drop_column("messages", "updated_at")
