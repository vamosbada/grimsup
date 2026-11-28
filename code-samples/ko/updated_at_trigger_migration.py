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
    # ① 컬럼. server_default 는 **INSERT 용**이다 (새 메시지가 값을 갖게).
    #    갱신은 ④ 트리거가 맡는다 — onupdate= 를 쓰지 않는 이유는 모델 파일 주석 참고.
    #
    #    nullable=False 를 지금 바로 걸 수 있는 이유: server_default 가 있으면
    #    Postgres 가 기존 행을 그 값으로 채우면서 컬럼을 만든다. default 없이
    #    NOT NULL 을 걸면 기존 행이 채울 값이 없어 마이그레이션이 실패한다.
    op.add_column(
        "messages",
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )

    # ② 백필. ① 때문에 기존 행의 updated_at 이 전부 "마이그레이션을 돌린 시각"으로
    #    같아진다. 그대로 두면 배포 직후 첫 폴링에서 **방 전체가 "방금 변경됨"** 으로
    #    잡혀 통째로 내려온다. 원래 시각인 sent_at 으로 되돌린다.
    op.execute("UPDATE messages SET updated_at = sent_at")

    # ③ 인덱스. 기존 ix_messages_room_id_sent_at 은 sent_at 으로 정렬된 색인이라
    #    updated_at 범위 조건에 쓸 수 없다 (인덱스는 선두 컬럼부터 순서대로 매칭된다).
    #    컬럼 순서는 **등치가 앞, 범위가 뒤** — room_id 로 확 좁힌 뒤 그 안에서 자른다.
    #    3초마다 도는 쿼리라 seq scan 이 돌면 바로 체감된다.
    op.create_index(
        "ix_messages_room_updated", "messages", ["room_id", "updated_at"]
    )

    # ④ 트리거. **updated_at 을 실제로 갱신하는 주체**다.
    #
    #    왜 앱(onupdate)이 아니라 DB 인가: onupdate 는 SQLAlchemy 가 UPDATE 문을
    #    조립할 때 컬럼을 끼워 넣는 기능이라, ORM 을 안 거치는 UPDATE 에서는 작동하지
    #    않는다. `UPDATE messages SET deleted_at = now()` 를
    #    직접 치면 사진은 지워졌는데 updated_at 이 안 움직여서 **에러 없이 전파만
    #    실패한다.**
    #
    #    ⚠️ 이 트리거는 messages 의 UPDATE 에만 반응한다. 리액션은 message_reactions
    #       에 INSERT/DELETE 되므로 발동할 대상이 없다 → 서비스 코드가 부모를 명시적으로
    #       touch 해서 UPDATE 를 **유발**해야 하고, 값을 채우는 건 그때 이 트리거가 한다.
    #       (두 층이다. 앞이 없으면 뒤가 아예 안 돈다)
    #
    #    📌 **같은 트리거가 models/message.py 끝에도 있다** (create_all 용 — pytest 는
    #       마이그레이션을 안 돌린다). 합치지 말 것: 마이그레이션은 *그 시점의 스냅샷*
    #       이라, 상수를 공유하면 나중에 트리거를 고칠 때 과거 마이그레이션의 의미가
    #       소급해서 바뀐다. 트리거를 바꾸려면 **새 마이그레이션 + 모델 쪽 동시 수정**.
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
    # 만든 역순으로 되돌린다. 트리거가 함수에 의존하므로 트리거를 먼저 지운다 —
    # 반대로 하면 "다른 객체가 이 함수를 쓰고 있다" 로 거절당한다.
    op.execute("DROP TRIGGER IF EXISTS trg_messages_updated_at ON messages")
    op.execute("DROP FUNCTION IF EXISTS set_messages_updated_at()")
    op.drop_index("ix_messages_room_updated", table_name="messages")
    op.drop_column("messages", "updated_at")
